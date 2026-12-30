"""Tests for ``tck_verify.py``: ``python3 -m unittest discover -s .github/scripts``."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import tck_verify

ACTION = Path(__file__).parent.parent / "actions" / "tck-suite" / "action.yml"


def case(classname: str, child: str = "") -> str:
    return f'<testcase classname="{classname}" name="t">{child}</testcase>'


class Verify(unittest.TestCase):
    """A provider whose suite has two modules."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        folder = self.root / "tests" / "tck"
        folder.mkdir(parents=True)
        for name in ("conftest.py", "test_rpc.py", "test_in_process.py"):
            (folder / name).write_text("", encoding="utf-8")
        self.results = self.root / "results.xml"

    def problems(self, *cases: str) -> list[str]:
        self.results.write_text(
            f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>",
            encoding="utf-8",
        )
        return tck_verify.problems(self.root, self.results)

    def test_every_module_ran(self) -> None:
        self.assertEqual(
            self.problems(
                case("tests.tck.test_rpc"),
                case("providers.x.tests.tck.test_in_process.TestInProcess"),
            ),
            [],
        )

    def test_a_module_that_was_never_collected(self) -> None:
        [problem] = self.problems(case("tests.tck.test_rpc"))
        self.assertIn("tests/tck/test_in_process.py", problem)

    def test_a_module_of_which_everything_was_skipped(self) -> None:
        # What a module-level skip leaves in the XML, and an all-skipped suite.
        [problem] = self.problems(
            case("tests.tck.test_rpc"),
            case("tests.tck.test_in_process", "<skipped/>"),
        )
        self.assertIn("tests/tck/test_in_process.py", problem)

    def test_a_longer_name_is_another_module(self) -> None:
        [problem] = self.problems(
            case("tests.tck.test_rpc"), case("tests.tck.test_in_process_two")
        )
        self.assertIn("tests/tck/test_in_process.py", problem)

    def test_no_results_and_no_modules(self) -> None:
        [problem] = tck_verify.problems(self.root, self.results)
        self.assertIn("left no results", problem)
        [problem] = tck_verify.problems(self.root / "nowhere", self.results)
        self.assertIn("no test module", problem)

    def test_the_exit_code(self) -> None:
        self.problems(case("tests.tck.test_rpc"))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = tck_verify.main(
                ["--provider", str(self.root), "--results", str(self.results)]
            )
        self.assertEqual(code, 1)
        self.assertIn("::error::tck:", output.getvalue())

    def test_the_action_checks_the_results_it_has_pytest_write(self) -> None:
        action = ACTION.read_text(encoding="utf-8")
        self.assertIn("PYTEST_ADDOPTS: --junitxml=", action)
        self.assertIn("scripts/tck_verify.py", action)


if __name__ == "__main__":
    unittest.main()
