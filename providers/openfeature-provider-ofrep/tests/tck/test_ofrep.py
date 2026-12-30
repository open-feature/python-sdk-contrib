"""The OpenFeature provider conformance suite, run against the OFREP provider.

OFREP is the vendor-neutral remote evaluation protocol, so what is under test
here is a pure mapping: one HTTP request per evaluation, and the translation of
its JSON response -- or its error status -- into typed resolution details. There
is no cache, no stream and no local ruleset.

The backend is flagd, which serves OFREP on port 8016 alongside its own
protocols, driven through the same launchpad control API and seeded with the
same canonical flag set as the flagd conformance suites -- so a difference in
the results is a difference an application would see when it switches provider.
"""

from __future__ import annotations

import pytest
from pytest_bdd import scenarios

from openfeature.contrib.provider.ofrep import OFREPProvider
from openfeature.contrib.tools.tck import (
    BackendControl,
    Capability,
    KnownDeviation,
    TckConfig,
    feature_paths,
)
from openfeature.provider import FeatureProvider

TIMEOUT_SECONDS = 10.0
"""Bounds a single OFREP request.

Generous, because every scenario is preceded by a control-API ``/start`` that
restarts the flagd process. It is the only timing knob this provider has
(``ofrep/__init__.py:52``).
"""

# Each claim was run against the suite; the README has the current result.
#
# Not claimed:
#
#   NUMERIC_COERCION
#     The provider admits a value only on an exact type match, so an integer
#     flag requested as a float is a TYPE_MISMATCH where the rule widens it. No
#     known deviation: nothing requires this provider to coerce.
#
#   DISABLED_FLAGS
#     A defect, recorded below: flagd answers a disabled flag with a reason and
#     no variant, and the provider indexes `data["variant"]` unconditionally.
#
#   LIFECYCLE, REINITIALIZATION
#     The provider is stateless: `initialize` is the inherited no-op, so there
#     is no initialisation to observe, and the re-initialization scenario
#     inherits @lifecycle from its feature.
#
#   EVENTS, STALE, CONFIGURATION_CHANGE
#     It emits no events: every evaluation is one HTTP request.
#
#   UNAVAILABLE_INIT
#     A provider pointed at a closed port still becomes ready, since nothing
#     contacts the backend before the first evaluation.
CAPABILITIES = frozenset(
    {
        Capability.OBJECT,
        Capability.VARIANTS,
        Capability.STRING_TYPING,
        Capability.FULLY_TYPED_VALUES,
        Capability.TARGETING,
        Capability.STANDARD_REASONS,
        Capability.LARGE_INTEGERS,
    }
)

KNOWN_DEVIATIONS = (
    KnownDeviation.tracked(
        capability=Capability.DISABLED_FLAGS,
        issue="https://github.com/open-feature/python-sdk-contrib/issues/418",
        summary=(
            "A disabled flag resolves as an error rather than to the code "
            "default: the response carries no variant, which the specification "
            "types as optional and the provider requires."
        ),
    ),
)


@pytest.fixture(scope="session")
def tck_config(
    ofrep_base_url: str,
    ofrep_control: BackendControl,
) -> TckConfig:
    """Wire the provider up to the running testbed.

    Both fixtures come from ``tests/tck/conftest.py`` and both resolve after the
    TCK has started the stack, which is when the mapped host port exists.
    """
    base_url = ofrep_base_url

    def new_provider() -> FeatureProvider:
        return OFREPProvider(base_url, timeout=TIMEOUT_SECONDS)

    return TckConfig(
        name="ofrep",
        control=ofrep_control,
        new_provider=new_provider,
        capabilities=CAPABILITIES,
        known_deviations=KNOWN_DEVIATIONS,
    )


scenarios(*feature_paths())
