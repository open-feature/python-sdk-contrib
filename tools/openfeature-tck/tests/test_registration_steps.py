"""How the registration steps treat a provider that is slow, or that times out.

The unreachable-provider scenarios bound how long the failure may take, so the
step that registers the provider must not wait for it. And a provider may raise
``TimeoutError`` itself, which is its failure and not the suite giving up.
"""

from __future__ import annotations

import threading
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
from openfeature.contrib.tools.tck.steps.event_steps import (
    an_event_handler,
    the_client_should_be_in_state,
    the_event_handler_should_have_been_executed_within,
)
from openfeature.contrib.tools.tck.steps.flag_steps import (
    no_exception_should_have_been_thrown,
)
from openfeature.contrib.tools.tck.steps.provider_steps import (
    a_stable_provider,
    an_unavailable_provider,
    the_provider_is_shut_down,
)
from openfeature.evaluation_context import EvaluationContext
from openfeature.provider import FeatureProvider
from openfeature.provider.in_memory_provider import InMemoryProvider


class _FailingProvider(InMemoryProvider):
    """A provider whose ``initialize`` fails once ``release`` is set, or after a while."""

    def __init__(self, error: Exception, delay: float = 0.0) -> None:
        super().__init__(canonical_flag_set())
        self.error = error
        self.delay = delay
        self.release = threading.Event()

    def initialize(self, evaluation_context: EvaluationContext) -> None:
        self.release.wait(self.delay)
        raise self.error


class _ShutdownTimesOut(InMemoryProvider):
    def shutdown(self) -> None:
        msg = "close timed out"
        raise TimeoutError(msg)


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
    states: list[TckState] = []

    def build(provider: FeatureProvider) -> TckState:
        config = TckConfig(
            name="registration-steps",
            control=_NoControl(),
            new_provider=lambda: provider,
            new_unavailable_provider=lambda: provider,
            capabilities={Capability.EVENTS, Capability.UNAVAILABLE_INIT},
        )
        states.append(TckState(config=config))
        return states[-1]

    yield build
    for state in states:
        state.teardown()
    api.shutdown()
    api.clear_providers()


def test_a_slow_failure_is_measured_by_the_scenarios_own_bound(
    state_for: State,
) -> None:
    provider = _FailingProvider(RuntimeError("unreachable"), delay=2.0)
    state = state_for(provider)

    an_unavailable_provider(state)
    an_event_handler(state, "error")
    with pytest.raises(AssertionError, match=r"timed out after 0\.2s"):
        the_event_handler_should_have_been_executed_within(state, "error", "200")

    provider.release.set()
    the_event_handler_should_have_been_executed_within(state, "error", "5000")
    the_client_should_be_in_state(state, "error")


def test_an_unavailable_provider_may_raise_timeout_error(state_for: State) -> None:
    state = state_for(_FailingProvider(TimeoutError("connect timed out")))

    an_unavailable_provider(state)
    an_event_handler(state, "error")
    the_event_handler_should_have_been_executed_within(state, "error", "5000")


def test_a_stable_providers_timeout_error_is_reported_as_its_own(
    state_for: State,
) -> None:
    state = state_for(_FailingProvider(TimeoutError("connect timed out")))

    with pytest.raises(AssertionError, match=r"raised TimeoutError.*connect timed out"):
        a_stable_provider(state)


def test_a_timeout_error_from_shutdown_is_not_reported_as_a_hang(
    state_for: State,
) -> None:
    state = state_for(_ShutdownTimesOut(canonical_flag_set()))
    a_stable_provider(state)
    the_provider_is_shut_down(state)

    with pytest.raises(AssertionError, match="close timed out"):
        no_exception_should_have_been_thrown(state)
