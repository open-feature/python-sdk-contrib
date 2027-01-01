#!/usr/bin/env python3
"""Check from outside that every suite module of a conformance run ran.

pytest cannot report a module it never collected: one that skips itself with
``pytest.skip(allow_module_level=True)``, one ``collect_ignore`` names, or one
the ``test-tck`` task does not point at. The run passes on the others. So this
reads the run's JUnit XML against the files: every test module under the
provider's ``tests/tck`` has a test that ran.

Standard library only, like its sibling ``tck_discover.py``.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# pytest's default ``python_files``.
_MODULES = ("test_*.py", "*_test.py")


def say(line: str) -> None:
    """A line of the job's log, where ``::error::`` becomes an annotation."""
    sys.stdout.write(line + "\n")


def suite_modules(provider: Path) -> list[Path]:
    """The test modules of the provider's conformance suite."""
    folder = provider / "tests" / "tck"
    return sorted({f for pattern in _MODULES for f in folder.rglob(pattern)})


def ran(results: Path) -> list[str]:
    """The dotted class name of every test that ran, wrapped in dots."""
    return [
        f".{case.get('classname', '')}."
        for case in ET.parse(results).getroot().iter("testcase")  # noqa: S314
        if case.find("skipped") is None
    ]


def problems(provider: Path, results: Path) -> list[str]:
    """What is wrong with the run, one line each; empty where nothing is."""
    modules = suite_modules(provider)
    if not modules:
        return ["there is no test module under tests/tck"]
    if not results.is_file():
        return [f"the run left no results at {results}"]
    names = ran(results)
    found = []
    for module in modules:
        relative = module.relative_to(provider)
        # The end of the class name, since pytest names it from its rootdir.
        dotted = f".{'.'.join(relative.with_suffix('').parts)}."
        if not any(dotted in name for name in names):
            found.append(
                f"no test of {relative.as_posix()} ran, so the suite has no "
                f"result for it"
            )
    return found


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--provider", type=Path, default=Path.cwd())
    parser.add_argument("--results", type=Path, required=True, help="JUnit XML")
    options = parser.parse_args(arguments)

    found = problems(options.provider.resolve(), options.results)
    for problem in found:
        say(f"::error::tck: {problem}")
    if not found:
        say("tck: every suite module ran")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
