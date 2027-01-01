"""The OpenFeature provider conformance suite, run against flagd's file resolver.

File mode reads the ruleset off the disk and evaluates it with
``openfeature-flagd-core``, as in-process does, and notices a change by polling
the file. The testbed's launchpad writes that file into the mounted flags
directory, so the control API drives this suite like the other two.
"""

from __future__ import annotations

import typing
from pathlib import Path

import pytest
from pytest_bdd import scenarios

from openfeature.contrib.provider.flagd import FlagdProvider
from openfeature.contrib.provider.flagd.config import ResolverType
from openfeature.contrib.tools.tck import (
    Capability,
    RunningBackend,
    TckConfig,
    feature_paths,
)
from openfeature.provider import FeatureProvider
from tests.tck.suite import EVENT_TIMEOUT, EXCLUDED_TAGS, INTEGRAL_FLOAT_DEVIATION

# Each claim was run against the suite; the README has the current result.
#
# Not claimed:
#
#   NUMERIC_COERCION
#     As in-process: an integral float requested as an integer is refused. See
#     INTEGRAL_FLOAT_DEVIATION.
#
#   REINITIALIZATION
#     The resolver does read the file again, but whether a flagd provider should
#     be initialized again is open in open-feature/flagd#2048.
#
#   STALE, UNAVAILABLE_INIT
#     A file has no connection to lose or to fail to open, and Appendix F leaves
#     both unclaimed for a provider without a backend.
FILE_CAPABILITIES = frozenset(
    {
        Capability.EVENTS,
        Capability.CONFIGURATION_CHANGE,
        Capability.OBJECT,
        Capability.VARIANTS,
        Capability.DISABLED_FLAGS,
        Capability.TARGETING,
        Capability.STANDARD_REASONS,
        Capability.LIFECYCLE,
        Capability.STRING_TYPING,
        Capability.FULLY_TYPED_VALUES,
        Capability.LARGE_INTEGERS,
    }
)

FILE_EXCLUDED_TAGS = (*EXCLUDED_TAGS, "@customCert", "@reconnect")
"""``@customCert`` and ``@reconnect`` are about the connection to flagd, which
this resolver never opens."""

OUTAGE_SCENARIOS = frozenset(
    {
        "Provider events chain ready -> error -> ready",
        "Provider events chain ready -> stale -> error -> ready",
        "Provider events chain ready -> stale -> ready",
    }
)
"""Extension scenarios that need an outage and carry no tag to say so: stopping
flagd leaves the file on disk, so a file resolver sees none."""

FLAG_FILE = "allFlags.json"

POLL_INTERVAL_MS = 3000
"""How often the watcher looks at the file, which the provider takes from
``deadline_ms``. It notes the modification time only after loading, which takes
most of a second, so at the default of 500 ms it loads the file a second time
while starting and sends a change event around ``PROVIDER_READY``."""


@pytest.fixture(autouse=True)
def _skip_outage_scenarios(request: pytest.FixtureRequest) -> None:
    scenario = getattr(request.function, "__scenario__", None)
    if scenario is not None and scenario.name in OUTAGE_SCENARIOS:
        pytest.skip("a file resolver sees no outage when flagd stops")


@pytest.fixture(scope="session")
def tck_config(
    tck_backend: RunningBackend,
    flags_dir: Path,
    provider_options: dict[str, typing.Any],
) -> TckConfig:
    """The whole of this adoption's wiring."""

    def new_provider() -> FeatureProvider:
        options = dict(provider_options)
        # A selector names one of the testbed's flag files, which this resolver
        # reads in place of the combined one.
        selector = options.pop("selector", None)
        flag_file = Path(selector).name if selector else FLAG_FILE
        defaults: dict[str, typing.Any] = {
            "resolver_type": ResolverType.FILE,
            "offline_flag_source_path": str(flags_dir / flag_file),
            "deadline_ms": POLL_INTERVAL_MS,
        }
        return FlagdProvider(**{**defaults, **options})

    return TckConfig(
        name="flagd-file",
        control=tck_backend.control,
        new_provider=new_provider,
        capabilities=FILE_CAPABILITIES,
        include_tags=("@file",),
        exclude_tags=FILE_EXCLUDED_TAGS,
        known_deviations=(INTEGRAL_FLOAT_DEVIATION,),
        event_timeout=EVENT_TIMEOUT,
    )


scenarios(*feature_paths())
