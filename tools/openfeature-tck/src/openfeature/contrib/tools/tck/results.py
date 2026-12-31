"""The results of a session: conformance and own tests, for every suite.

This notes what became of every scenario, applies :mod:`~.verdict` to each suite
when the session ends, prints both results with what the suite claimed, and fails
the command unless every suite passed.

**A suite** is every test module sharing one ``TckConfig.name``. A module is
looked at once it collected a canonical scenario, or ran an extension one against
a ``tck_config``. Collected is what counts, so scenarios deselected or removed
afterwards did not run, a whole module's included. A module is only not looked at
if it never came to be collected: ``pytest.skip(allow_module_level=True)``,
``collect_ignore``.

**One name, one ``tck_config``.** Modules may share a definition, and are then one
suite. Two definitions giving the same name would be read as one too, each
filling the other's gaps, so that gives no result.

**An extension file that does not load** was left out by
:func:`~.extensions.feature_paths`, and fails the own tests of the suite whose
module asked for it. One no suite picked up -- ``feature_paths()`` called from a
helper module -- fails the run all the same, in a ``--collect-only`` run too.

**No result** is given, and the command fails, when a run cannot be trusted or
never got going: the backend or ``tck_config`` could not be set up, the
canonical scenarios cannot be read, or the assets are not checked against the
spec revision they are pinned to. The other run-integrity checks, over the tags
the scenarios carry, stop the session at collection.

Under pytest-xdist each worker runs a share of the scenarios, so the workers hand
what they saw to the controller and it does the judging.
"""

from __future__ import annotations

import inspect
import os
import typing
import unittest
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from pathlib import Path

import pytest

from .canonical import ScenarioKey, canonical_capabilities, describe
from .capability import Capability
from .config import KnownDeviation, TckConfig
from .control import backend_type_of
from .emitter import ReportEmitter
from .extensions import (
    is_canonical,
    noted_extensions,
    unloadable_extensions,
    uri_for,
)
from .verdict import (
    MUST_BEHIND,
    Outcome,
    OwnResult,
    Phase,
    Verdict,
    judge,
    outcome_of,
)

__all__ = ["PLUGIN_NAME", "ResultsPlugin"]

PLUGIN_NAME = "openfeature-tck-results"

_WORKER_OUTPUT = "openfeature_tck_results"

_UNPINNED_ENV = "OPENFEATURE_TCK_SPEC_UNPINNED"
"""What has the asset sync copy from the spec checkout whatever the pin says."""

_UNPINNED_MARKER = Path(__file__).parent / "UNPINNED"
"""What such a sync leaves beside the assets, so that a later run without the
variable still knows."""

_MAX_LISTED = 10
"""How many scenarios a list names before summarising."""

_CAPABILITY_SKIPS = ("not claimed", "not expressible")
"""How the reasons the capability gate skips with begin; the tag selection's
skips read otherwise."""

_CHECKABLE_EXITS = (
    pytest.ExitCode.OK,
    pytest.ExitCode.TESTS_FAILED,
    pytest.ExitCode.INTERRUPTED,
    pytest.ExitCode.NO_TESTS_COLLECTED,
)
"""The outcomes of a session that got as far as collecting tests.

A misconfigured or crashed one prints nothing and is already red.
"""

_PASSING_EXITS = (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED)

_SEVERITY = (
    Outcome.FAILED,
    Outcome.PASSED,
    Outcome.NOT_CLAIMED,
    Outcome.SKIPPED,
    Outcome.NOT_RUN,
)
"""Which outcome speaks for a scenario that two modules of a suite collected."""


@dataclass(frozen=True)
class _Claims:
    """What a suite says about itself, in a form a worker can hand over."""

    claimed: tuple[str, ...]
    control: str
    deviations: tuple[tuple[str, str | None, str | None, str | None], ...]

    @classmethod
    def of(cls, config: TckConfig) -> _Claims:
        return cls(
            claimed=tuple(sorted(c.value for c in config.capabilities)),
            control=backend_type_of(config.control),
            deviations=tuple(
                (
                    d.summary,
                    d.issue,
                    None if d.capability is None else d.capability.value,
                    d.scenario,
                )
                for d in config.known_deviations
            ),
        )

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset(Capability(value) for value in self.claimed)

    @property
    def known_deviations(self) -> tuple[KnownDeviation, ...]:
        return tuple(
            KnownDeviation(
                summary=summary,
                issue=issue,
                capability=None if capability is None else Capability(capability),
                scenario=scenario,
            )
            for summary, issue, capability, scenario in self.deviations
        )


class ResultsPlugin:
    """Notes what each module ran, and judges it when the session ends."""

    def __init__(self, config: pytest.Config, reports: ReportEmitter) -> None:
        self._config = config
        self._reports = reports
        self._items: list[tuple[pytest.Item, bool, ScenarioKey, str]] = []
        """Every scenario collected, whatever happens to it afterwards, whether
        it is canonical, and where the ``tck_config`` it would get is defined.

        Items rather than node ids, which pytest-xdist may still rename.
        """
        self._from_workers: dict[str, tuple[bool, ScenarioKey, str]] = {}
        self._phases: dict[str, list[Phase]] = {}
        self._failed_attempts: set[str] = set()
        """Nodes of which some attempt raised, reported or not."""
        self._gated: dict[str, str] = {}
        """Node to the reason the gate skipped it."""
        self._suites: dict[str, tuple[str, str]] = {}
        """Node to its ``TckConfig.name`` and to where its ``tck_config`` is defined."""
        self._claims: dict[str, _Claims] = {}
        self._definitions: list[tuple[object, str]] = []
        """Each ``tck_config`` value set up in this process, and its definition."""
        self._no_result: list[str] = []
        """Why the whole run has no result."""
        self._unconfigured: dict[str, str] = {}
        """Node to why its ``tck_config`` could not be had."""
        self._conflicting: set[str] = set()
        """Suite names configured with different claims."""
        self._unloadable: dict[str, set[str]] = {}
        """The modules that picked up each extension file that does not load.

        Several, where they share one ``extensions`` folder.
        """
        self._noted: dict[str, str] = {}
        """Every such file noted anywhere, and the module that asked for it."""
        self._stopped = False
        """Whether ``-x`` or ``--maxfail`` stopped the run."""
        self._report: list[tuple[str, dict[str, bool]]] = []

    def bind(self, node_id: str, config: TckConfig) -> None:
        definition = next(
            (where for value, where in self._definitions if value is config), ""
        )
        self._suites[node_id] = (config.name, definition)
        self._claim(config.name, _Claims.of(config))
        self._reports.configure(config)

    def _claim(self, name: str, claims: _Claims) -> None:
        """Keep what a suite says about itself, which has to be one thing."""
        if self._claims.setdefault(name, claims) != claims:
            self._conflicting.add(name)

    def without_config(self, node_id: str, reason: str) -> None:
        """A scenario's ``tck_config`` could not be had."""
        self._unconfigured[node_id] = reason

    def gate_skipped(self, node_id: str, reason: str) -> None:
        self._gated[node_id] = reason

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(
        self,
        fixturedef: pytest.FixtureDef[typing.Any],
        request: pytest.FixtureRequest,
    ) -> Generator[None, object, object]:
        value = yield
        if fixturedef.argname == "tck_config":
            where = _definition(self._config.rootpath, fixturedef, request)
            self._definitions.append((value, where))
        return value

    def pytest_itemcollected(self, item: pytest.Item) -> None:
        described = _scenario_of(item)
        if described is None:
            return
        source = _config_source(self._config.rootpath, item)
        self._items.append((item, *described, source))
        for path, why in unloadable_extensions(item.path).items():
            label = _unloadable_label(path, why)
            self._unloadable.setdefault(label, set()).add(_module(item.nodeid))

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item, call: pytest.CallInfo[None]
    ) -> Generator[None, object, object]:
        """Note every attempt that raised, from what it raised.

        The reports are not enough: a retry plugin may never log the attempt it
        repeats, or log it as something else, and a hook may rewrite a report.
        A wrapper, since a hook that returns a report of its own would keep a
        plain implementation from being called at all.
        """
        if call.excinfo is not None and not _not_run(call.excinfo):
            self._failed_attempts.add(item.nodeid)
        return (yield)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self._phases.setdefault(report.nodeid, []).append(
            Phase(
                when=str(report.when),
                outcome=str(report.outcome),
                expected_failure=hasattr(report, "wasxfail"),
            )
        )

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: typing.Any) -> None:
        """Take over what a pytest-xdist worker saw."""
        seen = getattr(node, "workeroutput", {}).get(_WORKER_OUTPUT)
        if seen is None:
            return
        collected, gated, suites, claims, without, unloadable, failed, noted = seen
        unconfigured, conflicting = without
        self._unconfigured.update(unconfigured)
        self._conflicting.update(conflicting)
        self._noted.update(noted)
        for label, asked_by in unloadable.items():
            self._unloadable.setdefault(label, set()).update(asked_by)
        self._failed_attempts.update(failed)
        for node_id, (canonical, (uri, name, row), source) in collected.items():
            self._from_workers[node_id] = (
                canonical,
                (uri, name, tuple(map(tuple, row))),
                source,
            )
        self._gated.update(gated)
        for node_id, (name, definition) in suites.items():
            self._suites[node_id] = (name, definition)
        for name, (claimed, control, deviations) in claims.items():
            self._claim(
                name,
                _Claims(tuple(claimed), control, tuple(map(tuple, deviations))),
            )

    def _note_unloadable(self) -> None:
        for module, path, why in noted_extensions():
            self._noted[_unloadable_label(path, why)] = str(module.name)

    def _report_unpicked(self) -> bool:
        """Say which files no suite picked up; whether there were none."""
        unpicked = sorted(set(self._noted) - set(self._unloadable))
        for label in unpicked:
            self._say(
                f"tck: {label} (asked for by {self._noted[label]}, which no "
                f"suite collected: call feature_paths() from the test module)",
                red=True,
            )
        return not unpicked

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        self._note_unloadable()
        worker_output = getattr(session.config, "workeroutput", None)
        if worker_output is not None:
            worker_output[_WORKER_OUTPUT] = (
                self._collected(),
                self._gated,
                self._suites,
                {
                    name: (c.claimed, c.control, c.deviations)
                    for name, c in self._claims.items()
                },
                (self._unconfigured, list(self._conflicting)),
                self._unloadable,
                list(self._failed_attempts),
                self._noted,
            )
            return
        if session.exitstatus not in _CHECKABLE_EXITS or any(
            session.config.getoption(option, False)
            for option in ("setuponly", "setupplan")
        ):
            return
        if session.config.getoption("collectonly", False):
            # Nothing ran, so there is nothing to judge but whether it all loads.
            for label in sorted(self._unloadable):
                self._say(f"tck: {label}", red=True)
                session.exitstatus = pytest.ExitCode.TESTS_FAILED
            if not self._report_unpicked():
                session.exitstatus = pytest.ExitCode.TESTS_FAILED
            return
        self._stopped = _stopped_at_maxfail(session)
        if session.exitstatus == pytest.ExitCode.INTERRUPTED and not self._stopped:
            self._without_result("the run was interrupted before it finished")
        passed = self._report_results()
        passed = self._report_unpicked() and passed
        if not passed and session.exitstatus in _PASSING_EXITS:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(
        self, terminalreporter: pytest.TerminalReporter
    ) -> None:
        if not self._report:
            return
        terminalreporter.write_sep("=", "OpenFeature TCK")
        for line, markup in self._report:
            terminalreporter.write_line(line, **markup)

    # -- judging --------------------------------------------------------------

    def _collected(self) -> dict[str, tuple[bool, ScenarioKey, str]]:
        """The scenarios of this session, by the node id they end up with."""
        return self._from_workers | {
            item.nodeid: (canonical, key, source)
            for item, canonical, key, source in self._items
        }

    def _without_result(self, reason: str) -> None:
        if reason not in self._no_result:
            self._no_result.append(reason)

    def _by_suite(self) -> dict[str, list[tuple[str, bool, ScenarioKey]]]:
        """The scenarios of each suite; see the module's definition of one."""
        collected = self._collected()
        suite_of = self._suite_of(collected)
        # A module of the adopter's own scenarios alone counts too, so that
        # skipping or deselecting all of it does not drop it without a word.
        suites: dict[str, list[tuple[str, bool, ScenarioKey]]] = {
            suite_of(node_id): []
            for node_id, (canonical, _, source) in collected.items()
            if canonical or source
        }
        for name, _ in self._suites.values():
            suites.setdefault(name, [])
        for node_id, (canonical, key, _) in collected.items():
            if suite_of(node_id) in suites:
                suites[suite_of(node_id)].append((node_id, canonical, key))
        return suites

    def _suite_of(
        self, collected: dict[str, tuple[bool, ScenarioKey, str]]
    ) -> typing.Callable[[str], str]:
        """Which suite a node belongs to.

        Its binding says, or that of another scenario of its module. A module of
        own scenarios alone that never got as far as a binding goes with the
        suite of the same ``tck_config`` definition; failing that it is, like
        any other module, a suite of its own.
        """
        names = {_module(node_id): name for node_id, (name, _) in self._suites.items()}
        with_canonical = {
            _module(node_id)
            for node_id, (canonical, _, _) in collected.items()
            if canonical
        }
        by_source: dict[str, set[str]] = {}
        for node_id, (canonical, _, source) in collected.items():
            module = _module(node_id)
            if source and (canonical or module in names):
                by_source.setdefault(source, set()).add(names.get(module, module))

        def suite_of(node_id: str) -> str:
            if node_id in self._suites:
                return self._suites[node_id][0]
            module = _module(node_id)
            if module in names:
                return names[module]
            found = by_source.get(collected[node_id][2], set())
            if module not in with_canonical and len(found) == 1:
                return next(iter(found))
            return module

        return suite_of

    def _report_results(self) -> bool:
        """Judge every suite, write the report, and say whether all passed."""
        suites = self._by_suite()
        if not suites:
            return True

        try:
            scenarios = canonical_capabilities()
        except Exception as error:  # a check that cannot be made gives no result
            scenarios = {}
            self._without_result(f"the canonical scenarios cannot be read: {error!r}")
        else:
            if not scenarios:
                self._without_result("no canonical scenario can be found to check")
        if os.environ.get(_UNPINNED_ENV) or _UNPINNED_MARKER.exists():
            self._without_result(
                f"the assets were synced with {_UNPINNED_ENV} set, so they are not "
                f"checked against the spec revision they are pinned to; sync "
                f"again without it"
            )

        without = self._suites_without_result(suites)
        self._say_no_result(without)
        passed = not self._no_result and not without
        if not suites.keys() <= self._claims.keys():
            self._reports.remove_all()
        for name, members in sorted(suites.items()):
            has_result = not self._no_result and name not in without
            verdict = self._judge_suite(name, members, scenarios)
            self._write_suite(name, self._claims.get(name), verdict, has_result)
            published = self._publish(name, members, verdict, has_result)
            passed = verdict.passed and published and passed
        return passed

    def _say_no_result(self, without: dict[str, list[str]]) -> None:
        reasons = [
            *self._no_result,
            *(f"[{name}] {why}" for name in sorted(without) for why in without[name]),
        ]
        if reasons:
            self._say("tck: NO RESULT, so this run failed:", red=True)
        for reason in reasons:
            self._say(f"  - {reason}", red=True)

    def _suites_without_result(
        self, suites: dict[str, list[tuple[str, bool, ScenarioKey]]]
    ) -> dict[str, list[str]]:
        """Why each suite that has no result of its own has none.

        One broken configuration is not allowed to hide what the others did.
        """
        without: dict[str, dict[str, None]] = {}
        for name, members in suites.items():
            for node_id, _, _ in members:
                if node_id in self._unconfigured:
                    reason = self._unconfigured[node_id]
                    without.setdefault(name, {})[reason] = None
        for name, reason in self._shared_names():
            without.setdefault(name, {})[reason] = None
        for name in self._conflicting:
            without.setdefault(name, {})[
                "it was configured with different claims, so one configuration "
                "could fill the gaps of another. Give each a name of its own"
            ] = None
        return {name: list(reasons) for name, reasons in without.items()}

    def _shared_names(self) -> Iterable[tuple[str, str]]:
        """Suite names that more than one ``tck_config`` definition gave, and why
        that leaves them without a result."""
        definitions: dict[str, set[str]] = {}
        for name, definition in self._suites.values():
            definitions.setdefault(name, set()).add(definition)
        for name, found in sorted(definitions.items()):
            if len(found) > 1:
                yield (
                    name,
                    f"{len(found)} different tck_config fixtures give their suite "
                    f"the name {name!r}, so one could fill the gaps of another. Give "
                    f"each configuration a name of its own: {', '.join(sorted(found))}",
                )

    def _publish(
        self,
        name: str,
        members: list[tuple[str, bool, ScenarioKey]],
        verdict: Verdict,
        has_result: bool,
    ) -> bool:
        """Write the suite's report, or remove an old one; whether that went well."""
        complete = has_result and not verdict.not_run and not verdict.untested
        conformance = "passed" if verdict.conformance_passed else "failed"
        done, message = self._reports.publish(
            name,
            [node_id for node_id, _, _ in members],
            conformance if complete else None,
            verdict.stale_deviations,
        )
        if message:
            self._say(message, red=not done)
        return done

    def _judge_suite(
        self,
        name: str,
        members: list[tuple[str, bool, ScenarioKey]],
        scenarios: typing.Mapping[ScenarioKey, frozenset[Capability]],
    ) -> Verdict:
        claims = self._claims.get(name)
        claimed = frozenset[Capability]() if claims is None else claims.capabilities
        canonical: dict[ScenarioKey, Outcome] = {}
        modules = {_module(node_id) for node_id, _, _ in members}
        own: dict[str, Outcome] = {
            label: Outcome.FAILED
            for label, asked_by in self._unloadable.items()
            if asked_by & modules
        }
        for node_id, is_canonical_scenario, key in members:
            reason = self._gated.get(node_id, "")
            result = outcome_of(
                self._phases.get(node_id, []),
                bool(reason),
                node_id in self._failed_attempts,
            )
            if is_canonical_scenario:
                canonical[key] = _worst(result, canonical.get(key))
                continue
            if result is Outcome.NOT_CLAIMED and not reason.startswith(
                _CAPABILITY_SKIPS
            ):
                result = Outcome.NOT_RUN  # left out by the tag selection
            label = describe(key)
            own[label] = _worst(result, own.get(label))

        return judge(
            claimed,
            scenarios,
            canonical,
            own,
            () if claims is None else claims.known_deviations,
        )

    def _write_suite(
        self, name: str, claims: _Claims | None, verdict: Verdict, has_result: bool
    ) -> None:
        self._say(f"tck [{name}]", bold=True)
        if has_result:
            self._say_result("conformance", verdict.conformance_passed)
            own = verdict.own_result
            if own in (OwnResult.PASSED, OwnResult.FAILED):
                self._say_result("own tests", own is OwnResult.PASSED)
            else:
                self._say(f"  own tests: {own.value}", yellow=own is OwnResult.NOT_RUN)
        self._write_claims(claims)

        if not has_result:
            self._say("  NO RESULT, see above", red=True)
            return
        for deviation in verdict.stale_deviations:
            self._say(
                f"  WARNING: the basic scenario {deviation.scenario!r} passed, and "
                f"a known deviation still names it. Remove the entry: "
                f"{deviation.summary!r}",
                yellow=True,
            )
        self._say_list("failed", [describe(k) for k in verdict.failed])
        self._say_list("did not run", [describe(k) for k in verdict.not_run])
        self._say_list(
            "claimed, and no canonical scenario of it ran",
            [c.tag for c in verdict.untested],
        )
        self._say_list("own tests failed", verdict.own_with(Outcome.FAILED))
        if verdict.own_result is OwnResult.FAILED:
            self._say_list(
                "own tests not reached, -x or --maxfail stopped the run"
                if self._stopped
                else "own tests the filter or tag selection left out",
                verdict.own_with(Outcome.NOT_RUN),
            )
        self._say_list(
            "own tests skipped as not claimed",
            verdict.own_with(Outcome.NOT_CLAIMED),
            red=False,
        )
        self._say_list(
            "own tests skipped by a marker or a skip of their own",
            verdict.own_with(Outcome.SKIPPED),
            red=False,
        )

    def _write_claims(self, claims: _Claims | None) -> None:
        if claims is None:
            self._say("  claimed: unknown, no tck_config was set up")
            return
        claimed = claims.capabilities
        not_claimed = [
            c.tag
            + (f" (a MUST behind it: {MUST_BEHIND[c]})" if c in MUST_BEHIND else "")
            for c in sorted(Capability, key=lambda c: c.tag)
            if c not in claimed and not c.reserved and not c.inexpressible
        ]
        inexpressible = sorted(c.tag for c in Capability if c.inexpressible)
        self._say(f"  backend control: {claims.control}")
        self._say(f"  claimed: {' '.join(sorted(c.tag for c in claimed)) or '(none)'}")
        self._say(f"  not claimed: {', '.join(not_claimed) or '(none)'}")
        self._say(f"  not expressible in Python: {' '.join(inexpressible) or '(none)'}")
        for deviation in claims.known_deviations:
            about = (
                deviation.capability.tag
                if deviation.capability is not None
                else repr(deviation.scenario)
            )
            issue = f" ({deviation.issue})" if deviation.issue else ""
            self._say(f"  known deviation, {about}: {deviation.summary}{issue}")

    def _say(self, line: str, **markup: bool) -> None:
        self._report.append((line, markup))

    def _say_result(self, what: str, passed: bool) -> None:
        self._say(
            f"  {what}: {'PASSED' if passed else 'FAILED'}",
            green=passed,
            red=not passed,
        )

    def _say_list(self, what: str, entries: list[str], red: bool = True) -> None:
        if not entries:
            return
        self._say(f"  {what} ({len(entries)}):", red=red)
        for entry in entries[:_MAX_LISTED]:
            self._say(f"    - {entry}")
        if len(entries) > _MAX_LISTED:
            self._say(f"    ... and {len(entries) - _MAX_LISTED} more")


def _worst(one: Outcome, other: Outcome | None) -> Outcome:
    if other is None:
        return one
    return min(one, other, key=_SEVERITY.index)


def _unloadable_label(path: Path, why: str) -> str:
    return f"{uri_for(path)} {why}"


def _stopped_at_maxfail(session: pytest.Session) -> bool:
    """Whether ``-x`` or ``--maxfail`` stopped the run, which pytest-xdist
    reports as an interruption. Its scenarios are judged like any other's."""
    maxfail = session.config.getoption("maxfail", 0)
    return bool(maxfail) and session.testsfailed >= maxfail


def _not_run(excinfo: pytest.ExceptionInfo[BaseException]) -> bool:
    """Whether an exception says the scenario was not run, rather than failed."""
    if excinfo.errisinstance((pytest.skip.Exception, unittest.SkipTest)):
        return True
    # What `xfail(run=False)` raises.
    return excinfo.errisinstance(pytest.xfail.Exception) and str(
        excinfo.value
    ).startswith("[NOTRUN]")


def _config_source(root: Path, item: pytest.Item) -> str:
    """Where the ``tck_config`` a scenario would get is defined; empty for none.

    Looked up at collection, since a scenario that is skipped or deselected never
    asks for it. pytest has no public call for this.
    """
    found = item.session._fixturemanager.getfixturedefs("tck_config", item)
    return _source_line(root, found[-1]) if found else ""


def _definition(
    root: Path,
    fixturedef: pytest.FixtureDef[typing.Any],
    request: pytest.FixtureRequest,
) -> str:
    """Where a ``tck_config`` is defined, the same in every worker process.

    By its source line, so that one fixture imported into several modules is one
    definition. A closure or a parametrised fixture makes a different
    configuration from the same line, so those say which one they are.
    """
    where = _source_line(root, fixturedef)
    if fixturedef.params is not None:
        where += f" [{request.param_index}]"  # type: ignore[attr-defined]
    return where


def _scenario_of(item: pytest.Item) -> tuple[bool, ScenarioKey] | None:
    """Whether a collected node is a scenario of the TCK's, and which."""
    scenario = getattr(getattr(item, "function", None), "__scenario__", None)
    filename = getattr(getattr(scenario, "feature", None), "filename", None)
    if scenario is None or not filename:
        return None
    path = Path(str(filename))
    uri = uri_for(path)
    if uri is None:
        return None
    params = getattr(getattr(item, "callspec", None), "params", {})
    row = params.get("_pytest_bdd_example", {})
    return is_canonical(path), (uri, str(scenario.name), tuple(row.items()))


def _module(node_id: str) -> str:
    return node_id.partition("::")[0]


def _source_line(root: Path, fixturedef: pytest.FixtureDef[typing.Any]) -> str:
    """The line a fixture's function is defined on, and for a closure which one."""
    function = inspect.unwrap(fixturedef.func)
    code = getattr(function, "__func__", function).__code__
    path = Path(code.co_filename)
    if path.is_relative_to(root):
        path = path.relative_to(root)
    where = f"{path.as_posix()}:{code.co_firstlineno}"
    if code.co_freevars:
        where += f" for {fixturedef.baseid or '.'}"
    return where
