"""That a scenario's provider is replaced, and shut down, when the scenario ends."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator

import pytest

from openfeature import api
from openfeature.contrib.tools.tck import (
    BackendType,
    Capability,
    TckConfig,
    TckState,
    canonical_flag_set,
)
from openfeature.contrib.tools.tck.steps.provider_steps import a_stable_provider
from openfeature.evaluation_context import EvaluationContext
from openfeature.provider import FeatureProvider
from openfeature.provider.in_memory_provider import InMemoryProvider
from openfeature.provider.no_op_provider import NoOpProvider


class _Provider(InMemoryProvider):
    def __init__(self, shutdown_takes: float = 0.0, fails: bool = False) -> None:
        super().__init__(canonical_flag_set())
        self.shutdown_takes = shutdown_takes
        self.fails = fails
        self.release = threading.Event()
        self.shutdowns = 0

    def initialize(self, evaluation_context: EvaluationContext) -> None:
        if self.fails:
            msg = "no backend"
            raise RuntimeError(msg)

    def shutdown(self) -> None:
        self.release.wait(self.shutdown_takes)
        self.shutdowns += 1


class _NoControl:
    @property
    def description(self) -> str:
        return "nothing"

    @property
    def backend_type(self) -> BackendType:
        return "in-process"

    def prepare_scenario(self) -> None: ...

    def change_flag(self) -> None: ...


State = Callable[[FeatureProvider], TckState]


@pytest.fixture
def state_for() -> Iterator[State]:
    def build(provider: FeatureProvider) -> TckState:
        return TckState(
            config=TckConfig(
                name="scenario-teardown",
                control=_NoControl(),
                new_provider=lambda: provider,
                capabilities={Capability.EVENTS},
                ready_timeout=1.0,
            )
        )

    yield build
    api.shutdown()
    api.clear_providers()


def _registered(state: TckState) -> FeatureProvider:
    return api.get_client(state.config.domain).provider


def test_the_provider_is_shut_down_by_the_time_teardown_returns(
    state_for: State,
) -> None:
    provider = _Provider(shutdown_takes=0.2)
    state = state_for(provider)
    a_stable_provider(state)

    state.teardown()

    assert provider.shutdowns == 1
    assert isinstance(_registered(state), NoOpProvider)
    assert "shutdown" not in vars(provider)


def test_a_provider_that_failed_to_become_ready_is_replaced_too(
    state_for: State,
) -> None:
    provider = _Provider(fails=True)
    state = state_for(provider)
    with pytest.raises(AssertionError, match="no backend"):
        a_stable_provider(state)

    state.teardown()

    assert provider.shutdowns == 1
    assert isinstance(_registered(state), NoOpProvider)


def test_a_hanging_shutdown_is_given_up_on(state_for: State) -> None:
    provider = _Provider(shutdown_takes=30.0)
    state = state_for(provider)
    a_stable_provider(state)

    started = time.monotonic()
    with pytest.warns(UserWarning, match="shutdown did not return"):
        state.teardown()
    took = time.monotonic() - started
    provider.release.set()

    assert took < 10.0
    assert isinstance(_registered(state), NoOpProvider)
