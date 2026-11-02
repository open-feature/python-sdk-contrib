"""Steps that put a provider under test, and the ones that talk to it directly."""

from __future__ import annotations

import concurrent.futures
import contextlib
import threading
import time
from collections.abc import Callable

from pytest_bdd import given, parsers, then, when

from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.provider import FeatureProvider

from ..control import serve_configuration
from ..state import LifecycleRecord, TckState

__all__ = [
    "a_provider_with_configuration",
    "a_stable_provider",
    "an_unavailable_provider",
    "the_provider_is_initialized_again",
    "the_provider_is_shut_down",
    "the_provider_metadata_name_should_not_be_empty",
    "the_shutdown_should_have_completed_within",
]


@given(parsers.re(r"^an? stable provider$"))
def a_stable_provider(tck_state: TckState) -> None:
    """Register the provider under test against the running, seeded backend.

    It has to be ``set_provider_and_wait``: plain ``api.set_provider``
    initialises on a worker thread and returns long before the provider is up, so
    the first evaluation of every scenario answers ``PROVIDER_NOT_READY`` -- a
    TCK defect that reads exactly like a provider that cannot resolve anything.
    """
    config = tck_state.config
    provider = config.new_provider()
    if provider is None:
        msg = "TckConfig.new_provider returned None"
        raise AssertionError(msg)
    _observe_metadata_name(tck_state, provider)

    # Before registering, so that teardown releases a provider that failed to
    # become ready as well: the SDK holds it under the domain either way.
    tck_state.provider = provider
    try:
        _call_within(
            lambda: api.set_provider_and_wait(provider, config.domain),
            config.ready_timeout,
        )
    except _GaveUpError:
        msg = (
            f"the provider did not become ready within {config.ready_timeout}s. The backend "
            f"is up and seeded at this point, so either initialisation is genuinely hanging "
            f"or TckConfig.ready_timeout is too short"
        )
        raise AssertionError(msg) from None
    except Exception as exc:
        msg = (
            f"registering the provider raised {exc!r}. The backend is up and seeded "
            f"at this point, so this is a genuine initialisation failure rather than "
            f"the unavailable-backend case"
        )
        raise AssertionError(msg) from exc

    tck_state.client = api.get_client(config.domain)


@given(parsers.re(r"^an? unavailable provider$"))
def an_unavailable_provider(tck_state: TckState) -> None:
    """Register a provider pointed at a backend that does not exist.

    Neither a failed initialisation nor a raised exception during registration
    is a failure here: what the contract requires is that the provider settles
    into an observable error state promptly, which the scenario asserts through
    the event and the client status. The step returns without waiting for that,
    so a scenario evaluates against the settled provider only after awaiting the
    error event.
    """
    config = tck_state.config

    if config.new_unavailable_provider is None:
        msg = (
            "TckConfig.new_unavailable_provider is None but an @unavailable scenario "
            "ran. This is a test-configuration bug rather than a provider defect: the "
            "suite declared Capability.UNAVAILABLE_INIT without supplying a provider "
            "that cannot reach its backend. Remove that capability, or supply the factory"
        )
        raise AssertionError(msg)

    provider = config.new_unavailable_provider()
    if provider is None:
        msg = "TckConfig.new_unavailable_provider returned None"
        raise AssertionError(msg)
    _observe_metadata_name(tck_state, provider)

    # Without waiting, unlike the stable provider. A scenario bounds how long the
    # failure may take ("within 10000ms"), and that bound measures something only
    # if it starts before the failure: registering and waiting would let a slow
    # provider fail at its leisure and then have the error replayed to the
    # handler at once. The SDK initialises on a daemon thread, so a provider that
    # never settles fails the scenario's own step rather than hanging the run.
    #
    # The SDK turns a raising initialize into PROVIDER_ERROR; the suppression is
    # for a provider that raises out of registration itself, which must not take
    # the scenario down either.
    with contextlib.suppress(Exception):
        api.set_provider(provider, config.domain)

    tck_state.provider = provider
    tck_state.client = api.get_client(config.domain)


@given(
    parsers.re(
        r"^an? (?P<flavour>stable|unavailable) provider with "
        r'"(?P<configuration>[^"]*)" configuration$'
    )
)
def a_provider_with_configuration(
    tck_state: TckState, flavour: str, configuration: str
) -> None:
    """Register the provider against one of the backend's own named configurations.

    One step rather than two, because the order was the whole difficulty: the
    backend has to be serving that configuration before the provider connects to
    it, and a scenario that said so in a separate ``Given`` could put it after
    "a stable provider" and watch the provider connect to the wrong flags. Here
    it cannot.

    The name is the backend's own -- see :func:`~.control.serve_configuration` --
    so this is for extension scenarios. A canonical scenario names no
    configuration: the baseline every control serves is what it is written
    against.
    """
    serve_configuration(tck_state.config.control, configuration)
    if flavour == "stable":
        a_stable_provider(tck_state)
    else:
        an_unavailable_provider(tck_state)


@when("the provider is shut down")
def the_provider_is_shut_down(tck_state: TckState) -> None:
    """Call the provider's own ``shutdown``, directly.

    Not through the SDK, which would test the registry's bookkeeping as much as
    the provider. Calling it on the instance is also what lets a scenario call it
    twice, the registry calling it only once per registration.

    The registry is not told, so the client still points at the same instance and
    an evaluation after "the provider is initialized again" reaches the very
    object that was shut down and brought back. When the scenario ends the
    provider is replaced, so the SDK shuts it down once more -- a second call,
    which requirement 2.5.3 makes harmless.
    """
    _record_lifecycle_call(tck_state, "shutdown", tck_state.require_provider().shutdown)


@when("the provider is initialized again")
def the_provider_is_initialized_again(tck_state: TckState) -> None:
    """Call the provider's own ``initialize`` after it was shut down.

    With the scenario's evaluation context, or an empty one if it supplies none,
    as the SDK would with none set. Direct for the same reason as the shutdown
    step: re-registering through the SDK would create a new registration around
    the same instance, and what is under test is that the instance itself
    reverts to an initialisable state.
    """
    provider = tck_state.require_provider()
    context = tck_state.evaluation_context or EvaluationContext()
    _record_lifecycle_call(
        tck_state, "initialize", lambda: provider.initialize(context)
    )


@then(parsers.re(r"^the shutdown should have completed within (?P<millis>\d+)ms$"))
def the_shutdown_should_have_completed_within(tck_state: TckState, millis: str) -> None:
    """Bound the most recent shutdown.

    The scenario using this runs against a backend that will never answer, so
    what it asserts is that shutdown returns rather than waiting for a graceful
    close that cannot happen. A shutdown that was given up on because it
    outlasted ``TckConfig.ready_timeout`` fails here too: its recorded duration
    is however long the suite waited before moving on.
    """
    record = tck_state.require_shutdown()
    bound = int(millis) / 1000.0
    if record.duration > bound:
        msg = (
            f"shutdown took {record.duration * 1000:.0f}ms, expected it to complete within "
            f"{millis}ms. A shutdown that waits on a backend that is gone hangs the host "
            f"application's own shutdown"
        )
        raise AssertionError(msg)


@then("the provider metadata name should not be empty")
def the_provider_metadata_name_should_not_be_empty(tck_state: TckState) -> None:
    """Assert the provider identifies itself (requirement 2.1.1).

    Asked of the provider rather than of ``api.get_provider_metadata``, which
    would answer for whatever the registry holds under the domain.
    """
    provider = tck_state.require_provider()
    try:
        metadata = provider.get_metadata()
    except Exception as exc:
        msg = f"get_metadata raised {exc!r}: the provider cannot say what it is"
        raise AssertionError(msg) from exc

    name = getattr(metadata, "name", None)
    if not isinstance(name, str) or not name.strip():
        msg = (
            f"the provider metadata name is {name!r}, expected a non-empty string. A "
            f"conformance report keyed on the name cannot be attributed without one"
        )
        raise AssertionError(msg)


def _observe_metadata_name(tck_state: TckState, provider: FeatureProvider) -> None:
    """Note what the provider calls itself, for the conformance report.

    Before registration rather than after, so that a provider which fails to
    initialise -- the ``@unavailable`` case, and any genuine failure -- is still
    identified in the report by its own name. Metadata is a pure accessor by
    contract, but a provider that raises from it must not take the scenario down
    with it: the name is for a report, and no scenario asserts on it.
    """
    with contextlib.suppress(Exception):
        name = provider.get_metadata().name
        if name:
            tck_state.provider_name = name


def _record_lifecycle_call(
    tck_state: TckState, operation: str, call: Callable[[], object]
) -> None:
    """Make one direct lifecycle call and record how it went, raising nothing.

    An exception is recorded rather than propagated because "no exception should
    have been thrown" is a step of its own. Only ``Exception`` is caught: a
    ``KeyboardInterrupt`` recorded as "shutdown raised" would carry the run on
    past the thing the operator interrupted.

    A call that outlasts ``TckConfig.ready_timeout`` is given up on and recorded
    as a ``TimeoutError`` with the time waited, so a hanging shutdown fails its
    scenario with a message rather than hanging the session.
    """
    started = time.perf_counter()
    raised: BaseException | None = None
    try:
        _call_within(call, tck_state.config.ready_timeout)
    except _GaveUpError:
        raised = TimeoutError(
            f"{operation} did not return within {tck_state.config.ready_timeout}s"
        )
    except Exception as exc:  # recorded here, asserted on by its own step
        raised = exc
    duration = time.perf_counter() - started
    tck_state.lifecycle.append(
        LifecycleRecord(operation=operation, duration=duration, raised=raised)
    )


class _GaveUpError(TimeoutError):
    """The suite stopped waiting.

    A class of its own because a provider may raise ``TimeoutError`` itself, and
    promptly: that is its failure, not a call that never returned.
    """


def _call_within(call: Callable[[], object], timeout: float) -> None:
    """Make a call into the provider, giving up if it has not returned in time.

    Neither ``api.set_provider_and_wait`` nor a provider's own ``shutdown`` has a
    timeout of its own, so one that hangs talking to its backend would hang the
    whole session. Running it on a worker thread bounds it.

    The worker is deliberately not cancelled on timeout -- Python cannot
    interrupt a thread blocked in a socket call -- so it is left to finish or die
    with the process. Acceptable because a timeout already means the scenario is
    failing. It is a daemon thread rather than an executor's, because both an
    executor's shutdown and interpreter exit join executor workers.
    """
    future: concurrent.futures.Future[object] = concurrent.futures.Future()

    def run() -> None:
        try:
            future.set_result(call())
        except BaseException as exc:  # handed to the caller, not swallowed
            future.set_exception(exc)

    threading.Thread(target=run, name="tck-provider-call", daemon=True).start()
    done, _pending = concurrent.futures.wait([future], timeout=timeout)
    if not done:
        raise _GaveUpError
    future.result()
