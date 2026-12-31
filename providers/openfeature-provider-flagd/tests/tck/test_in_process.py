"""The OpenFeature provider conformance suite, run against flagd's in-process resolver.

In-process syncs the whole ruleset over flagd's sync API and evaluates locally,
so unlike RPC the type-checking, the variant selection and the reason all come
from ``openfeature-flagd-core`` in this process rather than from the server --
which is why this is a separate suite rather than a parametrisation of the RPC
one.
"""

from __future__ import annotations

import typing

import pytest
from pytest_bdd import scenarios

from openfeature.contrib.provider.flagd.config import ResolverType
from openfeature.contrib.tools.tck import (
    Capability,
    KnownDeviation,
    RunningBackend,
    TckConfig,
    feature_paths,
)
from tests.tck.suite import IN_PROCESS_PORT, ResolverSuite, build_config

# Each claim was run against the suite; the README has the current result.
#
# Not claimed:
#
#   NUMERIC_COERCION
#     Lossy requests are refused and an integer widens to a float, but an
#     integral float requested as an integer is refused too, where flagd's
#     coercion contract requires 10. See KNOWN_DEVIATIONS.
#
#   REINITIALIZATION
#     After shutdown and initialize the resolver answers from the flags it kept in
#     memory and receives no further changes, so the scenario would pass without
#     the provider having reconnected: open-feature/flagd#2048.
IN_PROCESS_CAPABILITIES = frozenset(
    {
        Capability.EVENTS,
        Capability.STALE,
        Capability.CONFIGURATION_CHANGE,
        Capability.OBJECT,
        Capability.VARIANTS,
        Capability.DISABLED_FLAGS,
        Capability.TARGETING,
        Capability.UNAVAILABLE_INIT,
        Capability.STANDARD_REASONS,
        Capability.LIFECYCLE,
        Capability.STRING_TYPING,
        Capability.FULLY_TYPED_VALUES,
        Capability.LARGE_INTEGERS,
    }
)

KNOWN_DEVIATIONS = (
    KnownDeviation.tracked(
        capability=Capability.NUMERIC_COERCION,
        issue="https://github.com/open-feature/python-sdk-contrib/issues/402",
        summary=(
            "An integral float such as 10.0 requested as an integer resolves to "
            "the code default with TYPE_MISMATCH, where flagd's numeric coercion "
            "contract requires 10. The in-process evaluator accepts only an int."
        ),
    ),
)

IN_PROCESS_SUITE = ResolverSuite(
    name="flagd-in-process",
    resolver_type=ResolverType.IN_PROCESS,
    tag="@in-process",
    backend_port=IN_PROCESS_PORT,
    capabilities=IN_PROCESS_CAPABILITIES,
    known_deviations=KNOWN_DEVIATIONS,
    # In-process transfers and applies the whole ruleset before reporting ready,
    # so it needs more headroom than RPC.
    ready_timeout=60.0,
)


@pytest.fixture(scope="session")
def tck_config(
    tck_backend: RunningBackend,
    closed_port: int,
    provider_options: dict[str, typing.Any],
) -> TckConfig:
    """The whole of this adoption's wiring."""
    return build_config(IN_PROCESS_SUITE, tck_backend, closed_port, provider_options)


scenarios(*feature_paths())
