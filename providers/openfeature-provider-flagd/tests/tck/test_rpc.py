"""The OpenFeature provider conformance suite, run against flagd's RPC resolver.

RPC asks flagd to evaluate each flag over gRPC and maps the response onto typed
resolution details, so what is under test here is that mapping plus the
lifecycle the evaluation stream drives.
"""

from __future__ import annotations

import typing

import pytest
from pytest_bdd import scenarios

from openfeature.contrib.provider.flagd.config import ResolverType
from openfeature.contrib.tools.tck import (
    Capability,
    RunningBackend,
    TckConfig,
    feature_paths,
)
from tests.tck.suite import RPC_PORT, ResolverSuite, build_config

# Each claim was run against the suite; the README has the current result.
#
# Not claimed:
#
#   REINITIALIZATION
#     The scenario fails: the second initialize() raises "Cannot invoke RPC on
#     closed channel!", since shutdown() closes the channel and nothing rebuilds
#     it. No known deviation: requirement 2.5.2 does not require reuse.
RPC_CAPABILITIES = frozenset(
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
        Capability.NUMERIC_COERCION,
        Capability.STRING_TYPING,
        Capability.FULLY_TYPED_VALUES,
        Capability.LARGE_INTEGERS,
    }
)

RPC_SUITE = ResolverSuite(
    name="flagd-rpc",
    resolver_type=ResolverType.RPC,
    tag="@rpc",
    backend_port=RPC_PORT,
    capabilities=RPC_CAPABILITIES,
    # RPC holds no ruleset of its own: it is ready as soon as the evaluation
    # stream is up, so it needs less headroom than in-process.
    ready_timeout=30.0,
)


@pytest.fixture(scope="session")
def tck_config(
    tck_backend: RunningBackend,
    closed_port: int,
    provider_options: dict[str, typing.Any],
) -> TckConfig:
    """The whole of this adoption's wiring."""
    return build_config(RPC_SUITE, tck_backend, closed_port, provider_options)


scenarios(*feature_paths())
