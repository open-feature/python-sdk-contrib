"""Fail a session in which a suite did not execute every canonical scenario.

**A scenario counts as run** if it was called and passed or failed, expected
failures included, or if the capability gate skipped it: it was asked, and the
skip says why not. Any other skip does not count -- an adopter's own marker, a
``pytest.skip`` from a fixture or a control -- and neither does a scenario that
was never selected. A scenario whose setup failed has already failed the run and
is not reported a second time.

**A suite** is every test module sharing one ``TckConfig.name``. A module is
looked at once it collected a canonical scenario, or ran an extension one against
a ``tck_config``. Collected is what counts, so scenarios a ``conftest.py`` takes
out afterwards are still missed. A module is not looked at if all of it was
deselected, through ``-k``, ``-m`` or ``--deselect``, or if it never came to be
collected: ``pytest.skip(allow_module_level=True)``, ``collect_ignore``.

**One name, one ``tck_config``.** Modules may share a definition, and are then one
suite. Two definitions giving the same name would be read as one too, each
filling the other's gaps, so that fails the run.

Under pytest-xdist each worker runs a share of the scenarios, so the workers hand
what they saw to the controller and it does the check.
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Generator, Iterable
from pathlib import Path

import pytest

from .canonical import (
    PARTIAL_ENV,
    ScenarioKey,
    canonical_scenarios,
    describe,
    missing_canonical,
    partial_run_allowed,
)
from .config import TckConfig
from .extensions import is_canonical, uri_for

__all__ = ["PLUGIN_NAME", "CompletenessCheck"]

PLUGIN_NAME = "openfeature-tck-completeness"

_WORKER_OUTPUT = "openfeature_tck_completeness"

_MAX_MISSING = 10
"""How many missing scenarios a failure names before summarising."""

_CHECKABLE_EXITS = (
    pytest.ExitCode.OK,
    pytest.ExitCode.TESTS_FAILED,
    pytest.ExitCode.NO_TESTS_COLLECTED,
)
"""The outcomes of a session that got as far as running tests.

An interrupted or misconfigured one is already red, and listing what it did not
get to would bury why.
"""


class CompletenessCheck:
    """Notes what each module ran, and checks it when the session ends."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config
        self._items: list[tuple[pytest.Item, ScenarioKey]] = []
        """Every canonical scenario collected, whatever happens to it afterwards."""
        self._deselected: set[int] = set()
        """``id()`` of the items deselected; pytest-xdist renames node ids."""
        self._from_workers: dict[str, ScenarioKey] = {}
        self._gate_skipped: set[str] = set()
        self._ran: set[str] = set()
        self._suites: dict[str, tuple[str, str]] = {}
        """Node to its ``TckConfig.name`` and to where its ``tck_config`` is defined."""
        self._definitions: list[tuple[object, str]] = []
        """Each ``tck_config`` value set up in this process, and its definition."""
        self._report: list[str] = []

    def bind(self, node_id: str, config: TckConfig) -> None:
        definition = next(
            (where for value, where in self._definitions if value is config), ""
        )
        self._suites[node_id] = (config.name, definition)

    def gate_skipped(self, node_id: str) -> None:
        self._gate_skipped.add(node_id)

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
        key = _canonical_key(item)
        if key is not None:
            self._items.append((item, key))

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self._deselected.update(map(id, items))

    def _collected(self) -> dict[str, ScenarioKey]:
        """The canonical scenarios of this session, by the node id they end up with."""
        return self._from_workers | {
            item.nodeid: key
            for item, key in self._items
            if id(item) not in self._deselected
        }

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call":
            ran = not report.skipped or hasattr(report, "wasxfail")
        elif report.when == "setup":
            ran = report.failed or (
                report.skipped and report.nodeid in self._gate_skipped
            )
        else:
            return
        if ran:
            self._ran.add(report.nodeid)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: typing.Any) -> None:
        """Take over what a pytest-xdist worker saw."""
        seen = getattr(node, "workeroutput", {}).get(_WORKER_OUTPUT)
        if seen is None:
            return
        collected, ran, suites = seen
        for node_id, (uri, name, row) in collected.items():
            self._from_workers[node_id] = (uri, name, tuple(map(tuple, row)))
        self._ran.update(ran)
        for node_id, (name, definition) in suites.items():
            self._suites[node_id] = (name, definition)

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        worker_output = getattr(session.config, "workeroutput", None)
        if worker_output is not None:
            worker_output[_WORKER_OUTPUT] = (
                self._collected(),
                list(self._ran),
                self._suites,
            )
            return
        if session.exitstatus not in _CHECKABLE_EXITS or any(
            session.config.getoption(option, False)
            for option in ("collectonly", "setuponly", "setupplan")
        ):
            return

        shared = list(self._shared_names())
        problems = list(self._problems())
        self._report = [line for problem in shared + problems for line in problem]
        if shared:
            # A mistake in the suite's wiring rather than a partial run.
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if not problems:
            return
        if partial_run_allowed():
            self._report.append(
                f"{PARTIAL_ENV} is set, so the run is not failed for it"
            )
            return
        self._report.append(
            f"To filter anyway while working on one scenario, set {PARTIAL_ENV}=1 "
            f"and accept that the run is not a conformance run"
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(
        self, terminalreporter: pytest.TerminalReporter
    ) -> None:
        if not self._report:
            return
        terminalreporter.write_sep("=", "TCK completeness")
        for line in self._report:
            terminalreporter.write_line(line)

    def _shared_names(self) -> Iterable[list[str]]:
        """Suite names that more than one ``tck_config`` definition gave."""
        definitions: dict[str, set[str]] = {}
        for name, definition in self._suites.values():
            definitions.setdefault(name, set()).add(definition)
        for name, found in sorted(definitions.items()):
            if len(found) > 1:
                yield [
                    f"tck [{name}]: {len(found)} different tck_config fixtures give "
                    f"their suite this name, so one could fill the gaps of another. "
                    f"Give each configuration a name of its own:"
                ] + [f"  - {definition}" for definition in sorted(found)]

    def _problems(self) -> Iterable[list[str]]:
        """What is wrong with each suite of the session, as lines to print."""
        names = {_module(node_id): name for node_id, (name, _) in self._suites.items()}

        def suite_of(node_id: str) -> str:
            if node_id in self._suites:
                return self._suites[node_id][0]
            return names.get(_module(node_id), _module(node_id))

        collected = self._collected()
        executed: dict[str, set[ScenarioKey]] = {
            suite_of(node_id): set() for node_id in [*collected, *self._suites]
        }
        for node_id in self._ran & set(collected):
            executed[suite_of(node_id)].add(collected[node_id])
        if not executed:
            return

        try:
            expected = canonical_scenarios()
        except Exception as error:  # reported: a check that cannot run fails
            yield [_cannot_check(repr(error))]
            return
        if not expected:
            yield [_cannot_check("none were found")]
            return

        for suite, keys in sorted(executed.items()):
            missing = missing_canonical(keys)
            if not missing:
                continue
            lines = [
                f"tck [{suite}]: {len(missing)} of {len(expected)} canonical "
                f"scenarios did not run, so this is not a conformance run. The "
                f"canonical set is fixed by the specification; decline the "
                f"capabilities your provider does not have through TckConfig, "
                f"which reports their scenarios as skipped with the reason"
            ]
            lines += [f"  - {describe(key)}" for key in missing[:_MAX_MISSING]]
            if len(missing) > _MAX_MISSING:
                lines.append(f"  ... and {len(missing) - _MAX_MISSING} more")
            yield lines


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
    function = inspect.unwrap(fixturedef.func)
    code = getattr(function, "__func__", function).__code__
    path = Path(code.co_filename)
    if path.is_relative_to(root):
        path = path.relative_to(root)
    where = f"{path.as_posix()}:{code.co_firstlineno}"
    if code.co_freevars:
        where += f" for {fixturedef.baseid or '.'}"
    if fixturedef.params is not None:
        where += f" [{request.param_index}]"  # type: ignore[attr-defined]
    return where


def _cannot_check(why: str) -> str:
    return (
        f"tck: could not read the packaged canonical scenarios ({why}), so "
        f"whether they all ran cannot be checked"
    )


def _canonical_key(item: pytest.Item) -> ScenarioKey | None:
    """What a collected node is in the canonical set, or ``None`` if it is not."""
    scenario = getattr(getattr(item, "function", None), "__scenario__", None)
    filename = getattr(getattr(scenario, "feature", None), "filename", None)
    if scenario is None or not filename:
        return None
    path = Path(str(filename))
    if not is_canonical(path):
        return None
    params = getattr(getattr(item, "callspec", None), "params", {})
    row = params.get("_pytest_bdd_example", {})
    return (str(uri_for(path)), str(scenario.name), tuple(row.items()))


def _module(node_id: str) -> str:
    return node_id.partition("::")[0]
