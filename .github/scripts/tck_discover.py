#!/usr/bin/env python3
"""Find the providers with a conformance suite, and say which ones this run tests.

A provider has a suite when it has a ``tests/tck`` folder, and its job blocks
when it has an empty ``.tck-blocking`` file beside its ``pyproject.toml``. Two
JSON lists come out, ``blocking`` and ``informing``, one for each matrix job in
``build.yml``.

On a pull request a suite runs when a file in its provider's folder changed, or
in a provider folder it depends on. Anything changed outside the provider and
hook folders, documentation aside, runs every suite. So does a change to a
provider folder that is no longer there, since what used it cannot be told, and
so does everything that is not a pull request, or a pull request whose changes
cannot be determined.

A ``.tck-blocking`` file in a provider with no ``tests/tck`` fails the script:
the job it marks as blocking would not exist, and nothing else would say so.

Standard library only: it runs before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

NAME_PREFIX = "openfeature-provider-"
MARKER = ".tck-blocking"
_COMPONENT_ROOTS = ("providers", "hooks")
_DOCUMENTATION_NAMES = {"LICENSE", "CODEOWNERS"}
_DEPENDENCY_SUFFIXES = {".py", ".toml", ".yaml", ".yml"}


def say(line: str) -> None:
    """A line of the job's log, where ``::warning::`` becomes an annotation."""
    sys.stdout.write(line + "\n")


def suites(root: Path) -> list[Path]:
    """The provider folders that have a conformance suite."""
    return sorted(
        folder.parent.parent
        for folder in root.glob("providers/*/tests/tck")
        if folder.is_dir()
    )


def orphaned_markers(root: Path) -> list[Path]:
    """The providers marked as blocking that have no suite to block with."""
    return sorted(
        marker.parent
        for marker in root.glob(f"providers/*/{MARKER}")
        if not (marker.parent / "tests" / "tck").is_dir()
    )


def depends_on(provider: Path) -> set[str]:
    """The provider folders this one's suite needs, its own included.

    Read off what names another provider folder: ``pyproject.toml``, which lists
    dependencies, and the files under ``tests``, which point at Compose files and
    the like by path. A mention is enough, since running a suite too often costs
    minutes and too seldom costs the check.
    """
    providers = provider.parent
    others = sorted(p.name for p in providers.iterdir() if p.is_dir())
    needed: set[str] = set()
    pending = [provider.name]
    while pending:
        name = pending.pop()
        if name in needed:
            continue
        needed.add(name)
        folder = providers / name
        files = [folder / "pyproject.toml"]
        files += sorted((folder / "tests").rglob("*"))
        text = "\n".join(
            file.read_text(encoding="utf-8", errors="replace")
            for file in files
            if file.suffix in _DEPENDENCY_SUFFIXES and file.is_file()
        )
        pending += [
            other
            for other in others
            if re.search(rf"(?<![\w-]){re.escape(other)}(?![\w-])", text)
        ]
    return needed


def is_documentation(path: PurePosixPath) -> bool:
    return path.suffix == ".md" or path.name in _DOCUMENTATION_NAMES


def select(root: Path, changed: list[str] | None) -> list[Path]:
    """The suites to run for these changed files, or all of them for ``None``."""
    found = suites(root)
    if changed is None:
        return found

    touched: set[str] = set()
    for name in changed:
        path = PurePosixPath(name)
        parts = path.parts
        if len(parts) > 2 and parts[0] in _COMPONENT_ROOTS:
            if parts[0] == "providers":
                if not (root / "providers" / parts[1]).is_dir():
                    return found
                touched.add(parts[1])
        elif not is_documentation(path):
            return found
    return [provider for provider in found if depends_on(provider) & touched]


def changed_files(root: Path, event: str, base: str, head: str) -> list[str] | None:
    """What a pull request changes against its own base, or ``None`` for "run all"."""
    if event != "pull_request":
        say(f"tck: {event or 'no'} event, running every suite")
        return None
    if not base or not head:
        say("::warning::tck: no base or head commit, running every suite")
        return None
    # Three dots: what the head added since it left the base, whichever branch
    # that is. No renames, so that a file moved out of a folder names both ends.
    command = ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}"]
    result = subprocess.run(  # noqa: S603
        command, cwd=root, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        say(
            f"::warning::tck: cannot tell what changed, running every suite: "
            f"{' '.join(result.stderr.split())}"
        )
        return None
    return [name for name in result.stdout.split("\0") if name]


def matrix(root: Path, selected: list[Path]) -> dict[str, list[dict[str, str]]]:
    """Split the selected suites into the two jobs' matrices."""
    lists: dict[str, list[dict[str, str]]] = {"blocking": [], "informing": []}
    for provider in selected:
        kind = "blocking" if (provider / MARKER).is_file() else "informing"
        lists[kind].append(
            {
                "name": provider.name.removeprefix(NAME_PREFIX),
                "path": provider.relative_to(root).as_posix(),
            }
        )
    return lists


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--event", default="", help="the GitHub event name")
    parser.add_argument("--base", default="", help="the pull request's base commit")
    parser.add_argument("--head", default="", help="the pull request's head commit")
    parser.add_argument(
        "--changed",
        nargs="*",
        help="changed files, instead of asking git: for trying a case by hand",
    )
    options = parser.parse_args(arguments)

    root = options.root.resolve()
    orphans = orphaned_markers(root)
    for provider in orphans:
        say(
            f"::error::tck: {provider.relative_to(root).as_posix()} has {MARKER} "
            f"but no tests/tck, so the blocking job it asks for would not exist"
        )
    if orphans:
        return 1
    changed = options.changed
    if changed is None:
        changed = changed_files(root, options.event, options.base, options.head)
    lines = [
        f"{kind}={json.dumps(entries, separators=(',', ':'))}"
        for kind, entries in matrix(root, select(root, changed)).items()
    ]
    say("\n".join(lines))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
