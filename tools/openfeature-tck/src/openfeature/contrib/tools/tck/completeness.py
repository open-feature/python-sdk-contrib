"""Fail a session in which a suite did not execute every canonical scenario.

**A scenario counts as run** if it was called and passed or failed, expected
failures included, or if the capability gate skipped it: it was asked, and the
skip says why not. Any other skip does not count -- an adopter's own marker, a
``pytest.skip`` from a fixture or a control -- and neither does a scenario that
was never selected. A scenario whose setup failed has already failed the run and
is not reported a second time.

**A suite** is every test module sharing one ``TckConfig.name``. A module is
looked at once it collected a canonical scenario, or ran an extension one against
a ``tck_config``.

Under pytest-xdist each worker runs a share of the scenarios, so the workers hand
what they saw to the controller and it does the check.
"""

from __future__ import annotations

import typing
from collections.abc import Iterable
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
        self._collected: dict[str, ScenarioKey] = {}
        self._gate_skipped: set[str] = set()
        self._ran: set[str] = set()
        self._suite_names: dict[str, str] = {}
        """Module to ``TckConfig.name``, for the modules that resolved one."""
        self._report: list[str] = []

    def bind(self, node_id: str, suite_name: str) -> None:
        self._suite_names[_module(node_id)] = suite_name

    def gate_skipped(self, node_id: str) -> None:
        self._gate_skipped.add(node_id)

    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        for item in items:
            key = _canonical_key(item)
            if key is not None:
                self._collected[item.nodeid] = key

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
        collected, ran, suite_names = seen
        for node_id, (uri, name, row) in collected.items():
            self._collected[node_id] = (uri, name, tuple(map(tuple, row)))
        self._ran.update(ran)
        self._suite_names.update(suite_names)

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        worker_output = getattr(session.config, "workeroutput", None)
        if worker_output is not None:
            worker_output[_WORKER_OUTPUT] = (
                self._collected,
                list(self._ran),
                self._suite_names,
            )
            return
        if session.exitstatus not in _CHECKABLE_EXITS or any(
            session.config.getoption(option, False)
            for option in ("collectonly", "setuponly", "setupplan")
        ):
            return

        problems = list(self._problems())
        if not problems:
            return
        self._report = [line for problem in problems for line in problem]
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

    def _problems(self) -> Iterable[list[str]]:
        """What is wrong with each suite of the session, as lines to print."""
        executed: dict[str, set[ScenarioKey]] = {}
        modules = {_module(node_id) for node_id in self._collected}
        for module in modules | set(self._suite_names):
            executed.setdefault(self._suite_names.get(module, module), set())
        for node_id in self._ran & set(self._collected):
            module = _module(node_id)
            suite = self._suite_names.get(module, module)
            executed[suite].add(self._collected[node_id])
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
