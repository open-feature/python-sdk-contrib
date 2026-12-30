"""When a run passes: Appendix F's rule, as functions of what happened.

A run has two results. **Conformance** fails when a basic scenario failed or did
not run, when a scenario whose capabilities are all claimed failed or did not
run, or when a claimed capability had no canonical scenario that ran. **Own
tests**, the adopter's extension scenarios, fail when one of them failed, when a
file of theirs does not load or has none, or when a filter or tag selection
matched none of them. Own tests of which none ran are never shown as passed.

Nothing here reads a session, so the rule can be tested directly.
"""

from __future__ import annotations

import typing
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum

from .canonical import ScenarioKey
from .capability import Capability
from .config import KnownDeviation

__all__ = [
    "MUST_BEHIND",
    "Outcome",
    "OwnResult",
    "Phase",
    "Verdict",
    "judge",
    "outcome_of",
]

MUST_BEHIND: Mapping[Capability, str] = {
    Capability.LIFECYCLE: "2.8.2 and 2.8.3 for a provider that defines initialize",
    Capability.UNAVAILABLE_INIT: "2.8.3, the error case",
    Capability.OBJECT: "2.2.2.1 for a typed language",
}
"""Capabilities with a ``MUST`` of the specification behind them, marked when
they are not claimed. Which ones is Appendix F's to say."""


class Outcome(Enum):
    """What became of one scenario."""

    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "did not run"
    """Never reached: deselected, removed, or left out by a tag selection."""
    SKIPPED = "skipped"
    """Reached, and skipped by something other than the capability gate."""
    NOT_CLAIMED = "not claimed"
    """Skipped by the capability gate, for an unclaimed or inexpressible one."""


class OwnResult(Enum):
    """The result of a suite's own tests."""

    NONE = "none"
    PASSED = "PASSED"
    FAILED = "FAILED"
    NOT_RUN = "NOT RUN"
    """None ran, and nothing about that fails: the capability gate or a marker
    of the adopter's own skipped them."""


@dataclass(frozen=True)
class Phase:
    """One report pytest made of a scenario: a phase of one attempt."""

    when: str
    outcome: str
    expected_failure: bool = False
    """The report carries ``wasxfail``."""


def outcome_of(
    phases: Sequence[Phase], gated: bool, failed_attempt: bool = False
) -> Outcome:
    """Reduce everything known about a scenario to what became of it.

    **A failure stays a failure.** An attempt that raised, whether or not it was
    ever reported; any reported outcome other than passed or skipped, which is
    how a failing hook and a retried attempt show; and an expected failure that
    did fail: each makes the scenario failed, whatever was reported afterwards.

    :param failed_attempt: some attempt of it raised, as seen where no retry and
        no report rewrite can take it back.
    """
    if failed_attempt or any(
        phase.outcome not in ("passed", "skipped") for phase in phases
    ):
        return Outcome.FAILED
    if any(
        phase.when == "call" and phase.outcome == "skipped" and phase.expected_failure
        for phase in phases
    ):
        return Outcome.FAILED
    if gated:
        return Outcome.NOT_CLAIMED
    if any(phase.when == "call" and phase.outcome == "passed" for phase in phases):
        return Outcome.PASSED
    if any(phase.outcome == "skipped" for phase in phases):
        return Outcome.SKIPPED
    return Outcome.NOT_RUN


@dataclass(frozen=True)
class Verdict:
    """The two results of one suite, and what led to them."""

    failed: Sequence[ScenarioKey] = ()
    not_run: Sequence[ScenarioKey] = ()
    untested: Sequence[Capability] = ()
    """Claimed capabilities of which no canonical scenario ran."""
    own: Mapping[str, Outcome] = field(default_factory=dict)
    stale_deviations: Sequence[KnownDeviation] = ()
    """Deviations naming a basic scenario that passed: to be removed."""

    @property
    def conformance_passed(self) -> bool:
        return not (self.failed or self.not_run or self.untested)

    @property
    def own_result(self) -> OwnResult:
        results = set(self.own.values())
        if not results:
            return OwnResult.NONE
        if Outcome.FAILED in results:
            return OwnResult.FAILED
        if Outcome.PASSED in results:
            return OwnResult.PASSED
        # A scenario the gate or a marker skipped shows the selection matched.
        if results & {Outcome.NOT_CLAIMED, Outcome.SKIPPED}:
            return OwnResult.NOT_RUN
        return OwnResult.FAILED

    def own_with(self, outcome: Outcome) -> list[str]:
        return sorted(label for label, result in self.own.items() if result is outcome)

    @property
    def passed(self) -> bool:
        return self.conformance_passed and self.own_result is not OwnResult.FAILED


def judge(
    claimed: typing.AbstractSet[Capability],
    scenarios: Mapping[ScenarioKey, frozenset[Capability]],
    canonical: Mapping[ScenarioKey, Outcome],
    own: Mapping[str, Outcome] | None = None,
    deviations: Sequence[KnownDeviation] = (),
) -> Verdict:
    """Apply the rule to one suite.

    :param claimed: the capabilities the suite claims.
    :param scenarios: every canonical scenario and the capabilities gating it.
    :param canonical: what became of the canonical ones that were seen; one
        missing here did not run.
    :param own: the extension scenarios, by label.
    :param deviations: the suite's known deviations, which change nothing and
        are only checked for having gone stale.
    """
    failed: list[ScenarioKey] = []
    not_run: list[ScenarioKey] = []
    ran: set[Capability] = set()
    for key, needed in scenarios.items():
        result = canonical.get(key, Outcome.NOT_RUN)
        if result in (Outcome.PASSED, Outcome.FAILED):
            ran |= needed
        if result is Outcome.FAILED:
            failed.append(key)
        # A scenario left out is a partial run whether it is claimed or not;
        # the gate's skip is the one answer an unclaimed one may give.
        elif result in (Outcome.NOT_RUN, Outcome.SKIPPED) or (
            needed <= claimed and result is not Outcome.PASSED
        ):
            not_run.append(key)

    return Verdict(
        failed=sorted(failed),
        not_run=sorted(not_run),
        untested=sorted(set(claimed) - ran, key=lambda c: c.tag),
        own=dict(own or {}),
        stale_deviations=tuple(
            deviation
            for deviation in deviations
            if deviation.scenario is not None
            and _passed(deviation.scenario, scenarios, canonical)
        ),
    )


def _passed(
    name: str,
    scenarios: Mapping[ScenarioKey, frozenset[Capability]],
    canonical: Mapping[ScenarioKey, Outcome],
) -> bool:
    """Whether every row of a basic scenario passed."""
    rows = [key for key, needed in scenarios.items() if key[1] == name and not needed]
    return bool(rows) and all(canonical.get(key) is Outcome.PASSED for key in rows)
