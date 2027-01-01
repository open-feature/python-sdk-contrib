"""When a run passes, tested directly on the rule."""

from __future__ import annotations

import pytest

from openfeature.contrib.tools.tck import Capability, KnownDeviation
from openfeature.contrib.tools.tck.canonical import ScenarioKey
from openfeature.contrib.tools.tck.verdict import (
    Outcome,
    OwnResult,
    Phase,
    Verdict,
    judge,
    outcome_of,
)

BASIC: ScenarioKey = ("gherkin/a.feature", "A basic", ())
OBJECT: ScenarioKey = ("gherkin/a.feature", "An object", ())
STALE: ScenarioKey = ("gherkin/a.feature", "Stale", ())
SCENARIOS = {
    BASIC: frozenset[Capability](),
    OBJECT: frozenset({Capability.OBJECT}),
    STALE: frozenset({Capability.EVENTS, Capability.STALE}),
}
ALL_PASSED = {
    BASIC: Outcome.PASSED,
    OBJECT: Outcome.NOT_CLAIMED,
    STALE: Outcome.NOT_CLAIMED,
}


def _phase(when: str, outcome: str = "passed", xfail: bool = False) -> Phase:
    return Phase(when, outcome, xfail)


@pytest.mark.parametrize(
    ("phases", "gated", "outcome"),
    [
        ([_phase("setup"), _phase("call"), _phase("teardown")], False, Outcome.PASSED),
        ([_phase("setup", "failed")], False, Outcome.FAILED),
        (
            [_phase("setup"), _phase("call"), _phase("teardown", "failed")],
            False,
            Outcome.FAILED,
        ),
        (
            [_phase("call", "rerun"), _phase("setup"), _phase("call")],
            False,
            Outcome.FAILED,
        ),
        ([_phase("setup"), _phase("call", "skipped", True)], False, Outcome.FAILED),
        # xfail(run=False), and a skip of the adopter's own.
        ([_phase("setup", "skipped", True)], False, Outcome.SKIPPED),
        ([_phase("setup", "skipped")], False, Outcome.SKIPPED),
        ([_phase("setup"), _phase("call", "skipped")], False, Outcome.SKIPPED),
        ([_phase("setup", "skipped")], True, Outcome.NOT_CLAIMED),
        ([], False, Outcome.NOT_RUN),
        # An expected failure that passed did pass.
        ([_phase("setup"), _phase("call", "passed", True)], False, Outcome.PASSED),
    ],
)
def test_what_became_of_a_scenario(
    phases: list[Phase], gated: bool, outcome: Outcome
) -> None:
    assert outcome_of(phases, gated) is outcome


def _judge(
    claimed: set[Capability] | None = None,
    own: dict[str, Outcome] | None = None,
    deviations: tuple[KnownDeviation, ...] = (),
    **changed: Outcome,
) -> Verdict:
    keys = {"basic": BASIC, "object": OBJECT, "stale": STALE}
    outcomes = ALL_PASSED | {keys[name]: result for name, result in changed.items()}
    return judge(claimed or set(), SCENARIOS, outcomes, own, deviations)


def test_the_basics_passing_and_nothing_claimed_passes() -> None:
    assert _judge().passed


@pytest.mark.parametrize("result", [Outcome.FAILED, Outcome.NOT_RUN])
def test_a_basic_scenario_has_to_run_and_pass(result: Outcome) -> None:
    assert not _judge(basic=result).conformance_passed
    assert not _judge({Capability.OBJECT}, basic=result).conformance_passed


@pytest.mark.parametrize(
    "result", [Outcome.FAILED, Outcome.NOT_RUN, Outcome.NOT_CLAIMED]
)
def test_a_claimed_scenario_has_to_run_and_pass(result: Outcome) -> None:
    verdict = _judge({Capability.OBJECT}, object=result)

    assert not verdict.conformance_passed


def test_an_unclaimed_scenario_left_out_by_a_filter_fails_too() -> None:
    """A partial run never passes; only the gate's skip accounts for it."""
    assert list(_judge(object=Outcome.NOT_RUN).not_run) == [OBJECT]


def test_a_claim_without_a_scenario_that_ran_fails() -> None:
    verdict = _judge({Capability.STALE}, stale=Outcome.NOT_CLAIMED)

    assert list(verdict.untested) == [Capability.STALE]
    assert not verdict.conformance_passed


def test_own_tests_are_their_own_result() -> None:
    verdict = _judge(
        own={"extensions/x": Outcome.FAILED, "extensions/y": Outcome.PASSED}
    )

    assert verdict.conformance_passed
    assert verdict.own_with(Outcome.FAILED) == ["extensions/x"]
    assert verdict.own_result is OwnResult.FAILED
    assert not verdict.passed


def test_a_deviation_changes_nothing_and_goes_stale_when_its_scenario_passes() -> None:
    deviation = KnownDeviation.untracked(summary="a gap", scenario="A basic")

    passing = _judge(deviations=(deviation,))
    assert passing.passed
    assert list(passing.stale_deviations) == [deviation]

    failing = _judge(deviations=(deviation,), basic=Outcome.FAILED)
    assert not failing.passed
    assert not failing.stale_deviations


@pytest.mark.parametrize(
    ("own", "result"),
    [
        ((), OwnResult.NONE),
        ((Outcome.PASSED, Outcome.SKIPPED), OwnResult.PASSED),
        ((Outcome.NOT_CLAIMED,), OwnResult.NOT_RUN),
        ((Outcome.NOT_CLAIMED, Outcome.NOT_RUN), OwnResult.NOT_RUN),
        ((Outcome.SKIPPED,), OwnResult.FAILED),
        ((Outcome.SKIPPED, Outcome.NOT_CLAIMED), OwnResult.NOT_RUN),
        ((Outcome.NOT_RUN,), OwnResult.FAILED),
    ],
)
def test_own_tests_of_which_none_ran_are_never_passed(
    own: tuple[Outcome, ...], result: OwnResult
) -> None:
    verdict = _judge(own={str(index): value for index, value in enumerate(own)})

    assert verdict.own_result is result
