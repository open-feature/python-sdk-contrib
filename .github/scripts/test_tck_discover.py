"""Tests for ``tck_discover.py``: ``python3 -m unittest discover -s .github/scripts``."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import tck_discover

FLAGD = "providers/openfeature-provider-flagd"
OFREP = "providers/openfeature-provider-ofrep"
PLAIN = "providers/openfeature-provider-env-var"


def write(root: Path, path: str, text: str = "") -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")


class Case(unittest.TestCase):
    """A repository with two providers that have a suite, and one that has none."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for provider in (FLAGD, OFREP):
            write(self.root, f"{provider}/pyproject.toml")
            write(self.root, f"{provider}/tests/tck/test_suite.py")
        write(self.root, f"{PLAIN}/pyproject.toml")

    def selected(self, *changed: str) -> list[str]:
        return [p.name for p in tck_discover.select(self.root, list(changed))]

    def run_main(self, *arguments: str) -> str:
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}),
            contextlib.redirect_stdout(output),
        ):
            tck_discover.main(["--root", str(self.root), *arguments])
        return output.getvalue()


BOTH = ["openfeature-provider-flagd", "openfeature-provider-ofrep"]


class Selection(Case):
    def test_a_change_in_one_provider_runs_that_one(self) -> None:
        self.assertEqual(
            self.selected(f"{FLAGD}/src/x.py"), ["openfeature-provider-flagd"]
        )

    def test_a_readme_in_a_providers_own_folder_runs_it(self) -> None:
        self.assertEqual(
            self.selected(f"{OFREP}/README.md"), ["openfeature-provider-ofrep"]
        )

    def test_a_change_in_the_tck_runs_every_suite(self) -> None:
        self.assertEqual(self.selected("tools/openfeature-tck/src/x.py"), BOTH)
        self.assertEqual(self.selected("tools/openfeature-tck/spec"), BOTH)

    def test_the_lock_the_workflow_and_the_submodules_run_every_suite(self) -> None:
        for path in ("uv.lock", ".github/workflows/build.yml", ".gitmodules"):
            with self.subTest(path=path):
                self.assertEqual(self.selected(path), BOTH)

    def test_documentation_outside_the_providers_runs_nothing(self) -> None:
        self.assertEqual(
            self.selected(
                "README.md",
                "CONTRIBUTING.md",
                "providers/README.md",
                "tools/openfeature-tck/README.md",
                "tools/openfeature-tck/LICENSE",
            ),
            [],
        )

    def test_a_hook_or_a_provider_without_a_suite_runs_nothing(self) -> None:
        self.assertEqual(
            self.selected("hooks/openfeature-hooks-x/src/x.py", f"{PLAIN}/src/x.py"),
            [],
        )

    def test_a_provider_that_is_gone_runs_every_suite(self) -> None:
        """Deleted or renamed: what depended on it can no longer be read."""
        self.assertEqual(
            self.selected("providers/openfeature-provider-gone/src/x.py"), BOTH
        )

    def test_a_file_beside_the_provider_folders_runs_every_suite(self) -> None:
        self.assertEqual(self.selected("providers/conftest.py"), BOTH)

    def test_a_suite_that_points_into_another_provider_runs_with_it(self) -> None:
        write(
            self.root,
            f"{OFREP}/tests/tck/conftest.py",
            'COMPOSE = "../../openfeature-provider-flagd/docker-compose.yaml"\n',
        )
        self.assertEqual(self.selected(f"{FLAGD}/docker-compose.yaml"), BOTH)

    def test_a_helper_elsewhere_under_tests_counts(self) -> None:
        write(
            self.root,
            f"{OFREP}/tests/stack.py",
            'COMPOSE = "../openfeature-provider-flagd/docker-compose.yaml"\n',
        )
        self.assertEqual(self.selected(f"{FLAGD}/docker-compose.yaml"), BOTH)

    def test_a_declared_dependency_is_followed_through(self) -> None:
        write(
            self.root,
            f"{OFREP}/pyproject.toml",
            'dependencies = ["openfeature-provider-env-var"]\n',
        )
        self.assertEqual(
            self.selected(f"{PLAIN}/src/x.py"), ["openfeature-provider-ofrep"]
        )

    def test_a_longer_name_is_not_a_mention(self) -> None:
        write(
            self.root,
            f"{OFREP}/pyproject.toml",
            'dependencies = ["openfeature-provider-flagd-extra"]\n',
        )
        self.assertEqual(
            self.selected(f"{FLAGD}/src/x.py"), ["openfeature-provider-flagd"]
        )


class Matrices(Case):
    def test_the_marker_makes_a_suite_blocking(self) -> None:
        write(self.root, f"{FLAGD}/.tck-blocking")
        self.assertEqual(
            tck_discover.matrix(self.root, tck_discover.suites(self.root)),
            {
                "blocking": [{"name": "flagd", "path": FLAGD}],
                "informing": [{"name": "ofrep", "path": OFREP}],
            },
        )

    def test_a_push_runs_every_suite(self) -> None:
        output = self.run_main("--event", "push")
        self.assertIn('"name":"flagd"', output)
        self.assertIn('"name":"ofrep"', output)

    def test_no_providers_give_two_empty_lists(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            self.root = Path(empty)
            output = self.run_main("--event", "push")
        self.assertIn("blocking=[]\ninforming=[]", output)

    def test_the_lists_go_to_the_step_output(self) -> None:
        target = self.root / "output"
        with (
            mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(target)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            tck_discover.main(["--root", str(self.root), "--changed", "README.md"])
        self.assertEqual(target.read_text(), "blocking=[]\ninforming=[]\n")


class Markers(Case):
    def test_a_marker_without_a_suite_fails(self) -> None:
        write(self.root, f"{PLAIN}/.tck-blocking")
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}),
            contextlib.redirect_stdout(output),
        ):
            code = tck_discover.main(["--root", str(self.root), "--event", "push"])

        self.assertEqual(code, 1)
        self.assertIn(f"::error::tck: {PLAIN} has .tck-blocking", output.getvalue())
        self.assertNotIn("blocking=", output.getvalue())

    def test_a_marker_beside_a_suite_does_not(self) -> None:
        write(self.root, f"{FLAGD}/.tck-blocking")
        with (
            mock.patch.dict(os.environ, {"GITHUB_OUTPUT": ""}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = tck_discover.main(["--root", str(self.root), "--event", "push"])

        self.assertEqual(code, 0)


class AgainstGit(Case):
    def git(self, *arguments: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        return subprocess.run(  # noqa: S603
            ["git", *identity, "-c", "commit.gpgsign=false", *arguments],  # noqa: S607
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def pull_request(self, base: str, head: str) -> str:
        return self.run_main("--event", "pull_request", "--base", base, "--head", head)

    def test_only_what_the_head_added_counts(self) -> None:
        """A base that moved on since the branch left it adds nothing."""
        self.git("init", "-q")
        start = self.commit()
        write(self.root, f"{FLAGD}/src/x.py")
        head = self.commit()
        self.git("checkout", "-q", start)
        write(self.root, "uv.lock")
        base = self.commit()

        output = self.pull_request(base, head)

        self.assertIn('"name":"flagd"', output)
        self.assertNotIn('"name":"ofrep"', output)

    def test_a_renamed_provider_runs_every_suite(self) -> None:
        self.git("init", "-q")
        write(self.root, f"{PLAIN}/src/x.py", "content that git can follow\n" * 9)
        base = self.commit()
        (self.root / PLAIN).rename(self.root / "providers/openfeature-provider-new")
        head = self.commit()

        output = self.pull_request(base, head)

        self.assertIn('"name":"flagd"', output)
        self.assertIn('"name":"ofrep"', output)

    def test_a_file_moved_out_of_a_provider_still_counts_for_it(self) -> None:
        self.git("init", "-q")
        write(self.root, f"{FLAGD}/src/x.py", "content that git can follow\n" * 9)
        base = self.commit()
        (self.root / PLAIN / "src").mkdir()
        (self.root / FLAGD / "src" / "x.py").rename(self.root / PLAIN / "src" / "x.py")
        head = self.commit()

        self.assertIn('"name":"flagd"', self.pull_request(base, head))

    def test_an_unknown_base_runs_every_suite_and_says_so(self) -> None:
        self.git("init", "-q")
        head = self.commit()

        output = self.pull_request("0" * 40, head)

        self.assertIn("::warning::tck: cannot tell what changed", output)
        self.assertIn('"name":"flagd"', output)
        self.assertIn('"name":"ofrep"', output)

    def test_a_missing_base_runs_every_suite(self) -> None:
        output = self.pull_request("", "")

        self.assertIn("::warning::", output)
        self.assertIn('"name":"ofrep"', output)


if __name__ == "__main__":
    unittest.main()
