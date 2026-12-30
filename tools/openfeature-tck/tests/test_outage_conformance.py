"""Run the conformance suite against a provider with a backend that can go away.

The outage, client-state, unreachable-provider and lifecycle scenarios are gated
on capabilities the other self-tests cannot claim: an in-memory provider has no
connection to lose. Without this suite their steps would first run in a
containerised adoption, where a fault in one reads as a provider defect.

The backend here is an object in the same process, so no container is involved.
"""

from __future__ import annotations

import pytest
from pytest_bdd import scenarios

from openfeature.contrib.tools.tck import (
    BackendType,
    Capability,
    ControllableInMemoryProvider,
    InProcessControl,
    TckConfig,
    canonical_flag_set,
    feature_paths,
)
from openfeature.evaluation_context import EvaluationContext
from openfeature.event import ProviderEventDetails
from openfeature.exception import ProviderNotReadyError
from openfeature.provider import FeatureProvider


class _Backend:
    """Something to be connected to, and to lose."""

    def __init__(self, up: bool = True) -> None:
        self.up = up
        self.connected: list[_ConnectedProvider] = []


class _ConnectedProvider(ControllableInMemoryProvider):
    """The controllable provider, holding a connection to a :class:`_Backend`.

    Its flags come from the backend, so a provider that cannot reach one has
    none and answers every evaluation with the code default.
    """

    def __init__(self, backend: _Backend) -> None:
        super().__init__(canonical_flag_set() if backend.up else {})
        self._backend = backend

    def initialize(self, evaluation_context: EvaluationContext) -> None:
        if not self._backend.up:
            msg = "the backend is unreachable"
            raise ProviderNotReadyError(msg)
        self._backend.connected.append(self)

    def shutdown(self) -> None:
        if self in self._backend.connected:
            self._backend.connected.remove(self)


class _OutageControl(InProcessControl):
    """In-process control over a backend that can be cut off and restored."""

    def __init__(self) -> None:
        super().__init__()
        self.backend = _Backend()

    @property
    def backend_type(self) -> BackendType:
        return "in-process"

    def new_provider(self) -> FeatureProvider:
        self._current = _ConnectedProvider(self.backend)
        return self._current

    def prepare_scenario(self) -> None:
        super().prepare_scenario()
        self.backend = _Backend()

    def disconnect(self) -> None:
        self.backend.up = False
        for provider in self.backend.connected:
            provider.emit_provider_stale(ProviderEventDetails())

    def reconnect(self) -> None:
        self.backend.up = True
        for provider in self.backend.connected:
            provider.emit_provider_ready(ProviderEventDetails())


@pytest.fixture(scope="session")
def tck_config() -> TckConfig:
    """Declare what having a connection adds, and what the in-memory set supports."""
    control = _OutageControl()
    return TckConfig(
        name="outage",
        control=control,
        new_provider=control.new_provider,
        new_unavailable_provider=lambda: _ConnectedProvider(_Backend(up=False)),
        capabilities={
            Capability.EVENTS,
            Capability.LIFECYCLE,
            Capability.REINITIALIZATION,
            Capability.STALE,
            Capability.UNAVAILABLE_INIT,
        },
    )


scenarios(*feature_paths())
