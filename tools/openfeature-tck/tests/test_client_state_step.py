"""That the client-state step waits for the state, within the ready timeout."""

from __future__ import annotations

import threading
from collections.abc import Iterator

import pytest

from openfeature import api
from openfeature.contrib.tools.tck import (
    BackendType,
    Capability,
    TckConfig,
    TckState,
    canonical_flag_set,
)
from openfeature.contrib.tools.tck.steps.event_steps import (
    the_client_should_be_in_state,
)
from openfeature.contrib.tools.tck.steps.provider_steps import a_stable_provider
from openfeature.event import ProviderEventDetails
from openfeature.provider.in_memory_provider import InMemoryProvider


class _NoControl:
    @property
    def description(self) -> str:
        return "nothing"

    @property
    def backend_type(self) -> BackendType:
        return "in-process"

    def prepare_scenario(self) -> None: ...

    def change_flag(self) -> None: ...


@pytest.fixture
def provider() -> InMemoryProvider:
    return InMemoryProvider(canonical_flag_set())


@pytest.fixture
def state(provider: InMemoryProvider) -> Iterator[TckState]:
    state = TckState(
        config=TckConfig(
            name="client-state-step",
            control=_NoControl(),
            new_provider=lambda: provider,
            capabilities={Capability.EVENTS},
            ready_timeout=1.0,
        )
    )
    a_stable_provider(state)
    yield state
    state.teardown()
    api.shutdown()
    api.clear_providers()


def test_a_provider_briefly_in_another_state_is_waited_for(
    state: TckState, provider: InMemoryProvider
) -> None:
    provider.emit_provider_stale(ProviderEventDetails())
    recovery = threading.Timer(
        0.2, provider.emit_provider_ready, [ProviderEventDetails()]
    )
    recovery.start()
    try:
        the_client_should_be_in_state(state, "ready")
    finally:
        recovery.join()


def test_a_state_never_reached_fails_after_the_ready_timeout(state: TckState) -> None:
    with pytest.raises(AssertionError, match=r"expected .*STALE within 1\.0s"):
        the_client_should_be_in_state(state, "stale")
