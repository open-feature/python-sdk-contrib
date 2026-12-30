"""That a run which left canonical scenarios out fails, and says which."""

from __future__ import annotations

import dataclasses
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from openfeature.contrib.tools.tck.canonical import (
    PARTIAL_ENV,
    canonical_scenarios,
    missing_canonical,
    partial_run_allowed,
)

_SUITE_MODULE = """\
import pytest
from pytest_bdd import scenarios

from openfeature.contrib.tools.tck import (
    Capability,
    InProcessControl,
    TckConfig,
    feature_paths,
)


@pytest.fixture(scope="session")
def tck_config():
    control = InProcessControl()
    return TckConfig(
        name="partial",
        control=control,
        new_provider=control.new_provider,
        capabilities={Capability.EVENTS, Capability.OBJECT},
    )


scenarios(*feature_paths())
"""

_ONE = "test_an_unknown_flag_key_returns_the_code_default"
_COUNT = len(canonical_scenarios())


@dataclasses.dataclass(frozen=True)
class Run:
    code: int
    output: str


def _run(
    tmp_path: Path,
    *arguments: str,
    conftest: str = "",
    module: str = _SUITE_MODULE,
    partial: bool = False,
) -> Run:
    (tmp_path / "test_partial.py").write_text(module, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    environment = dict(os.environ)
    environment.pop(PARTIAL_ENV, None)
    if partial:
        environment[PARTIAL_ENV] = "1"
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            str(tmp_path),
            *arguments,
        ],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    return Run(code=result.returncode, output=result.stdout + result.stderr)


def test_a_whole_run_passes_the_check(tmp_path: Path) -> None:
    run = _run(tmp_path)

    assert "did not run" not in run.output
    assert "cannot be checked" not in run.output


def test_a_filtered_run_fails(tmp_path: Path) -> None:
    run = _run(tmp_path, "-k", _ONE)

    assert run.code == 1, run.output
    assert f"{_COUNT - 1} of {_COUNT} canonical scenarios did not run" in run.output


def test_a_partial_run_that_says_so_is_not_failed(tmp_path: Path) -> None:
    run = _run(tmp_path, "-k", _ONE, partial=True)

    assert run.code == 0, run.output
    assert "canonical scenarios did not run" in run.output
    assert f"{PARTIAL_ENV} is set" in run.output


@pytest.mark.parametrize(
    "mark",
    [
        'pytest.mark.skip(reason="not today")',
        'pytest.mark.xfail(reason="not today", run=False)',
    ],
)
def test_an_adopters_own_skip_does_not_count(tmp_path: Path, mark: str) -> None:
    conftest = f"""\
import pytest


def pytest_collection_modifyitems(items):
    for item in items:
        if item.name == "{_ONE}":
            item.add_marker({mark})
"""
    run = _run(tmp_path, conftest=conftest)

    assert f"1 of {_COUNT} canonical scenarios did not run" in run.output
    assert "An unknown flag key returns the code default" in run.output


def test_a_skip_from_a_fixture_does_not_count(tmp_path: Path) -> None:
    module = _SUITE_MODULE.replace(
        "    control = InProcessControl()\n",
        '    pytest.skip("no backend today")\n',
    )
    run = _run(tmp_path, module=module)

    assert run.code == 1, run.output
    assert "canonical scenarios did not run" in run.output


def test_a_skipped_module_does_not_count(tmp_path: Path) -> None:
    module = _SUITE_MODULE + '\npytestmark = pytest.mark.skip(reason="not today")\n'
    run = _run(tmp_path, module=module)

    assert run.code == 1, run.output
    assert f"{_COUNT} of {_COUNT} canonical scenarios did not run" in run.output


def test_modules_sharing_one_configuration_are_one_suite(tmp_path: Path) -> None:
    """Each runs a part, and together they run the whole set."""
    shared, _scenarios_call = _SUITE_MODULE.split("scenarios(*feature_paths())")
    part = """\
from pytest_bdd import scenarios

from openfeature.contrib.tools.tck import canonical_root

files = sorted(canonical_root().glob("*.feature"))
scenarios(*(str(path) for path in files[{part}]))
"""
    (tmp_path / "test_second.py").write_text(part.format(part="1::2"), encoding="utf-8")
    run = _run(tmp_path, conftest=shared, module=part.format(part="0::2"))

    assert "did not run" not in run.output, run.output
    assert "different tck_config fixtures" not in run.output, run.output


def test_scenarios_a_nested_conftest_removes_are_missed(tmp_path: Path) -> None:
    """Removed without a word, after they were collected."""
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "conftest.py").write_text(
        """\
def pytest_collection_modifyitems(items):
    items[:] = [item for item in items if "nested" not in item.nodeid]
""",
        encoding="utf-8",
    )
    (nested / "test_nested.py").write_text(
        _SUITE_MODULE.replace('"partial"', '"nested"'), encoding="utf-8"
    )
    run = _run(tmp_path)

    assert run.code == 1, run.output
    assert f"{_COUNT} of {_COUNT} canonical scenarios did not run" in run.output


def test_a_module_deselected_as_a_whole_is_missed(tmp_path: Path) -> None:
    """``-k`` for a test of one's own leaves the whole suite out."""
    (tmp_path / "test_own.py").write_text(
        "def test_something_of_ones_own():\n    pass\n", encoding="utf-8"
    )
    run = _run(tmp_path, "-k", "something_of_ones_own")

    assert run.code == 1, run.output
    assert f"{_COUNT} of {_COUNT} canonical scenarios did not run" in run.output


def test_one_of_two_suites_deselected_is_missed(tmp_path: Path) -> None:
    """As ``--deselect tests/tck/test_in_process.py`` leaves only RPC to run."""
    (tmp_path / "test_second.py").write_text(
        _SUITE_MODULE.replace('"partial"', '"second"'), encoding="utf-8"
    )
    run = _run(tmp_path, "--deselect", "test_second.py")

    assert run.code == 1, run.output
    # Nothing of it ran, so no tck_config named the suite: the module does.
    assert re.search(rf"tck \[\S*test_second\.py\]: {_COUNT} of {_COUNT}", run.output)
    assert "tck [partial]" not in run.output


def _two_suites(tmp_path: Path, *arguments: str) -> Run:
    """Two adoptions calling themselves the same; one leaves a scenario out."""
    (tmp_path / "test_second.py").write_text(_SUITE_MODULE, encoding="utf-8")
    conftest = f"""\
import pytest


def pytest_collection_modifyitems(items):
    for item in items:
        if item.nodeid.endswith("test_second.py::{_ONE}"):
            item.add_marker(pytest.mark.skip(reason="not today"))
"""
    return _run(tmp_path, *arguments, conftest=conftest)


def test_two_configurations_cannot_share_a_name(tmp_path: Path) -> None:
    """Grouped by name, one suite's run would cover for the other's skip."""
    run = _two_suites(tmp_path)

    assert run.code == 1, run.output
    assert "tck [partial]: 2 different tck_config fixtures" in run.output
    assert "test_partial.py:" in run.output
    assert "test_second.py:" in run.output


def test_a_partial_run_does_not_excuse_a_shared_name(tmp_path: Path) -> None:
    module = _SUITE_MODULE
    (tmp_path / "test_second.py").write_text(module, encoding="utf-8")
    run = _run(tmp_path, "-k", _ONE, partial=True)

    assert run.code == 1, run.output
    assert "different tck_config fixtures" in run.output


def test_two_fixtures_from_one_factory_are_two_definitions(tmp_path: Path) -> None:
    """One source line, two configurations: the module tells them apart."""
    factory = """\
import pytest

from openfeature.contrib.tools.tck import Capability, InProcessControl, TckConfig


def make(capabilities):
    @pytest.fixture(scope="session")
    def tck_config():
        control = InProcessControl()
        return TckConfig(
            name="partial",
            control=control,
            new_provider=control.new_provider,
            capabilities=capabilities,
        )

    return tck_config
"""
    (tmp_path / "factory.py").write_text(factory, encoding="utf-8")
    module = """\
from factory import make
from pytest_bdd import scenarios

from openfeature.contrib.tools.tck import Capability, feature_paths

tck_config = make({Capability.EVENTS})
scenarios(*feature_paths())
"""
    (tmp_path / "test_second.py").write_text(module, encoding="utf-8")
    run = _run(tmp_path, module=module)

    assert "different tck_config fixtures" in run.output, run.output


def test_one_fixture_imported_into_two_modules_is_one_suite(tmp_path: Path) -> None:
    """Sharing by import is sharing, though pytest makes two fixtures of it."""
    definition, _scenarios_call = _SUITE_MODULE.split("scenarios(*feature_paths())")
    (tmp_path / "shared_config.py").write_text(definition, encoding="utf-8")
    module = """\
from pytest_bdd import scenarios
from shared_config import tck_config  # noqa: F401

from openfeature.contrib.tools.tck import feature_paths

scenarios(*feature_paths())
"""
    (tmp_path / "test_second.py").write_text(module, encoding="utf-8")
    run = _run(tmp_path, module=module)

    assert "different tck_config fixtures" not in run.output, run.output
    assert "did not run" not in run.output, run.output


def test_a_check_that_cannot_be_made_fails_the_run(tmp_path: Path) -> None:
    conftest = """\
from openfeature.contrib.tools.tck import completeness

completeness.canonical_scenarios = frozenset
"""
    run = _run(tmp_path, "-k", _ONE, conftest=conftest)

    assert run.code == 1, run.output
    assert "cannot be checked" in run.output


# Under `loadgroup` pytest-xdist before 3.9 renames the node id of every grouped
# item to `...@group`, after collection, and the workers report by that.
# Marked as collected, so that xdist sees the groups whatever its version.
_GROUPED = """\
import pytest


def pytest_itemcollected(item):
    item.add_marker(pytest.mark.xdist_group(f"group-{len(item.name) % 3}"))
"""


@pytest.mark.parametrize(
    ("distribution", "conftest"),
    [(("-n", "2"), ""), (("-n", "2", "--dist", "loadgroup"), _GROUPED)],
    ids=["load", "loadgroup"],
)
def test_workers_are_checked_together(
    tmp_path: Path, distribution: tuple[str, ...], conftest: str
) -> None:
    whole = _run(tmp_path, *distribution, conftest=conftest)
    filtered = _run(tmp_path, *distribution, "-k", _ONE, conftest=conftest)

    assert "did not run" not in whole.output, whole.output
    assert (
        f"{_COUNT - 1} of {_COUNT} canonical scenarios did not run" in filtered.output
    ), filtered.output


def test_node_ids_renamed_after_collection_are_followed(tmp_path: Path) -> None:
    """What pytest-xdist 3.8 does to a grouped item, without the workers."""
    conftest = """\
import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    for item in items:
        item._nodeid = f"{item.nodeid}@group"
"""
    run = _run(tmp_path, conftest=conftest)

    assert "did not run" not in run.output, run.output


def test_every_outline_row_is_its_own_scenario() -> None:
    rows = [key for key in canonical_scenarios() if key[2]]

    assert rows
    assert missing_canonical(canonical_scenarios()) == []
    assert missing_canonical(canonical_scenarios() - {rows[0]}) == [rows[0]]


@pytest.mark.parametrize(
    ("value", "allowed"),
    [("1", True), ("true", True), ("", False), ("0", False), ("no", False)],
)
def test_the_acknowledgement(value: str, allowed: bool) -> None:
    assert partial_run_allowed({PARTIAL_ENV: value}) is allowed
