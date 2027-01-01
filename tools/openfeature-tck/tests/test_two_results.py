"""That a wrong run is red, and says which of its two results failed.

Each case is an adoption in a subprocess, since the question is what a whole
pytest session prints and exits with.
"""

from __future__ import annotations

import dataclasses
import subprocess
import sys
from pathlib import Path

import pytest

_SUITE_MODULE = """\
import pytest
from pytest_bdd import scenarios

from openfeature.contrib.tools.tck import (
    Capability,
    InProcessControl,
    KnownDeviation,
    TckConfig,
    canonical_flag_set,
    feature_paths,
)
from openfeature.flag_evaluation import FlagResolutionDetails
from openfeature.provider.in_memory_provider import InMemoryProvider


class Provider(InMemoryProvider):
    def resolve_{broken}_details(self, flag_key, default_value, evaluation_context=None):
        return FlagResolutionDetails(value=default_value)


@pytest.fixture(scope="session")
def tck_config():
    return TckConfig(
        name="two",
        control=InProcessControl(),
        new_provider=lambda: Provider(canonical_flag_set()),
        capabilities={{{claimed}}},
        known_deviations=({deviations}),
    )


scenarios(*feature_paths())
"""

_BASIC = "Requesting the wrong type returns the code default"


@dataclasses.dataclass(frozen=True)
class Run:
    code: int
    output: str


def _run(
    tmp_path: Path,
    *arguments: str,
    broken: str = "none",
    claimed: str = "",
    deviations: str = "",
    conftest: str = "",
    features: dict[str, str] | None = None,
) -> Run:
    module = _SUITE_MODULE.format(broken=broken, claimed=claimed, deviations=deviations)
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    for name, body in (features or {}).items():
        extensions = tmp_path / "extensions"
        extensions.mkdir(exist_ok=True)
        (extensions / name).write_text(body, encoding="utf-8")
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
        check=False,
    )
    return Run(code=result.returncode, output=result.stdout + result.stderr)


def test_assets_left_by_an_unpinned_sync_give_no_result(tmp_path: Path) -> None:
    """The variable is gone; the marker the sync wrote is not."""
    conftest = """\
from pathlib import Path

from openfeature.contrib.tools.tck import results

results._UNPINNED_MARKER = Path(__file__).parent / "UNPINNED"
"""
    (tmp_path / "UNPINNED").write_text("unpinned", encoding="utf-8")
    run = _run(tmp_path, conftest=conftest)

    assert run.code == 1, run.output
    assert "tck: NO RESULT" in run.output


def test_unpinned_assets_give_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENFEATURE_TCK_SPEC_UNPINNED", "1")

    run = _run(tmp_path)

    assert run.code == 1, run.output
    assert "tck: NO RESULT" in run.output
    assert "conformance:" not in run.output


def test_a_passing_run_lists_what_it_claimed(tmp_path: Path) -> None:
    run = _run(tmp_path, claimed="Capability.VARIANTS")

    assert run.code == 0, run.output
    assert "conformance: PASSED" in run.output
    assert "own tests: none" in run.output
    assert "backend control: in-process" in run.output
    assert "claimed: @variants" in run.output
    assert "@lifecycle (a MUST behind it" in run.output
    assert "@object (a MUST behind it" in run.output
    assert "not expressible in Python: (none)" in run.output


def test_a_failing_basic_scenario_fails_whatever_is_claimed(tmp_path: Path) -> None:
    run = _run(tmp_path, broken="integer")

    assert run.code == 1, run.output
    assert "conformance: FAILED" in run.output
    assert "Resolve values [key=integer-flag" in run.output


@pytest.mark.parametrize(
    ("claimed", "code"), [("Capability.OBJECT", 1), ("", 0)], ids=["claimed", "not"]
)
def test_a_failing_capability_fails_only_when_claimed(
    tmp_path: Path, claimed: str, code: int
) -> None:
    run = _run(tmp_path, broken="object", claimed=claimed)

    assert run.code == code, run.output


def test_an_expected_failure_on_a_canonical_scenario_is_a_failure(
    tmp_path: Path,
) -> None:
    """pytest alone would count it as expected and exit 0."""
    conftest = """\
import pytest


def pytest_collection_modifyitems(items):
    for item in items:
        if item.name == "test_resolve_a_structured_value":
            item.add_marker(pytest.mark.xfail(reason="known"))
"""
    run = _run(
        tmp_path, broken="object", claimed="Capability.OBJECT", conftest=conftest
    )

    assert "1 xfailed" in run.output, run.output
    assert run.code == 1, run.output
    assert "conformance: FAILED" in run.output


def test_an_attempt_a_retry_threw_away_stays_a_failure(tmp_path: Path) -> None:
    """What pytest-rerunfailures reports before the attempt that passed."""
    conftest = """\
import copy


def pytest_runtest_logreport(report):
    if report.when == "call" and "unknown_flag_key" in report.nodeid:
        if report.outcome == "passed":
            first = copy.copy(report)
            first.outcome = "rerun"
            CONFIG.hook.pytest_runtest_logreport(report=first)


def pytest_configure(config):
    global CONFIG
    CONFIG = config
"""
    run = _run(tmp_path, conftest=conftest)

    assert run.code == 1, run.output
    assert "failed (1):" in run.output


def test_a_failing_teardown_hook_is_a_failure(tmp_path: Path) -> None:
    conftest = """\
import pytest


@pytest.fixture(autouse=True)
def breaks_afterwards(request):
    yield
    if "unknown_flag_key" in request.node.name:
        raise RuntimeError("teardown broke")
"""
    run = _run(tmp_path, conftest=conftest)

    assert run.code == 1, run.output
    assert "conformance: FAILED" in run.output


@pytest.mark.parametrize(
    "step",
    [
        'the resolved details value should be "nothing like it"',
        "a step nobody has defined",
    ],
    ids=["failing", "undefined"],
)
def test_an_extension_fails_the_own_tests_only(tmp_path: Path, step: str) -> None:
    feature = f"""\
Feature: Mine

  Scenario: A rule of mine
    Given a stable provider
    And a String-flag with key "string-flag" and a default value "bye"
    When the flag was evaluated with details
    Then {step}
"""
    run = _run(tmp_path, features={"mine.feature": feature})

    assert run.code == 1, run.output
    assert "conformance: PASSED" in run.output
    assert "own tests: FAILED" in run.output
    assert "extensions/mine.feature: A rule of mine" in run.output


@pytest.mark.parametrize("arguments", [(), ("--collect-only",)], ids=["run", "collect"])
def test_an_extension_file_that_does_not_load_fails_the_own_tests_only(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    broken = (
        "Feature: Broken\n\n  Scenario: x\n    Given a stable provider\n    nonsense\n"
    )
    run = _run(tmp_path, *arguments, features={"broken.feature": broken})

    assert run.code == 1, run.output
    assert "extensions/broken.feature does not load" in run.output
    if not arguments:
        assert "conformance: PASSED" in run.output
        assert "own tests: FAILED" in run.output


def test_a_shared_broken_file_fails_every_suite_that_asked_for_it(
    tmp_path: Path,
) -> None:
    second = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    (tmp_path / "test_second.py").write_text(
        second.replace('name="two"', 'name="second"'), encoding="utf-8"
    )
    broken = "Feature: B\n\n  Scenario: x\n    Given a stable provider\n    nonsense\n"
    run = _run(tmp_path, features={"broken.feature": broken})

    assert run.code == 1, run.output
    assert run.output.count("own tests: FAILED") == 2, run.output


@pytest.mark.parametrize("arguments", [(), ("--collect-only",)], ids=["run", "collect"])
def test_a_broken_file_asked_for_by_a_helper_module_fails_the_run(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    """``feature_paths()`` notes it under the helper, which is no suite."""
    (tmp_path / "helper.py").write_text(
        "from openfeature.contrib.tools.tck import feature_paths\n\n"
        "PATHS = feature_paths()\n",
        encoding="utf-8",
    )
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    module = module.replace("scenarios(*feature_paths())", "scenarios(*PATHS)")
    module = module.replace(
        "import pytest\n", "import pytest\nfrom helper import PATHS\n", 1
    )
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    extensions = tmp_path / "extensions"
    extensions.mkdir()
    (extensions / "broken.feature").write_text(
        "Feature: B\n\n  Scenario: x\n    Given a stable provider\n    nonsense\n",
        encoding="utf-8",
    )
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
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert "extensions/broken.feature does not load" in result.stdout
    assert "asked for by helper.py" in result.stdout


_OWN = """\
@mine
Feature: Mine

  Scenario: A rule of mine
    Given a stable provider
    And a String-flag with key "string-flag" and a default value "bye"
    When the flag was evaluated with details
    Then the resolved details value should be "hi"

  @other
  Scenario: Another rule of mine
    Given a stable provider
"""

_SKIPS_MINE = """\
import pytest


def pytest_itemcollected(item):
    if "rule_of_mine" in item.name:
        item.add_marker({mark})
"""


_SKIPS_MINE_FROM_A_FIXTURE = """\
import pytest


@pytest.fixture(autouse=True)
def skips(request):
    if "rule_of_mine" in request.node.name:
        pytest.skip("later")
"""


@pytest.mark.parametrize(
    "conftest",
    [
        _SKIPS_MINE.format(mark='pytest.mark.skip(reason="later")'),
        _SKIPS_MINE.format(mark="pytest.mark.xfail(run=False)"),
        _SKIPS_MINE_FROM_A_FIXTURE,
    ],
    ids=["skip", "xfail-not-run", "skip-from-a-fixture"],
)
def test_own_tests_all_skipped_by_the_adopter_fail(
    tmp_path: Path, conftest: str
) -> None:
    run = _run(tmp_path, conftest=conftest, features={"mine.feature": _OWN})

    assert run.code == 1, run.output
    assert "conformance: PASSED" in run.output
    assert "own tests: FAILED" in run.output
    assert "skipped by a marker or a skip of their own (2):" in run.output


def test_own_tests_not_reached_say_that_the_run_stopped(tmp_path: Path) -> None:
    """``-x`` on a canonical failure, before any of the adopter's own ran."""
    mine_last = """\
def pytest_collection_modifyitems(items):
    items.sort(key=lambda item: "of_mine" in item.name)
"""
    run = _run(
        tmp_path,
        "-x",
        broken="boolean",
        conftest=mine_last,
        features={"mine.feature": _OWN},
    )

    assert run.code == 1, run.output
    assert "-x or --maxfail stopped the run (2):" in run.output
    assert "selection left out" not in run.output


def test_own_tests_a_tag_selection_matched_none_of_fail(tmp_path: Path) -> None:
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    module = module.replace(
        "        known_deviations=(),\n",
        '        known_deviations=(),\n        include_tags=("@nope",),\n',
    )
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    extensions = tmp_path / "extensions"
    extensions.mkdir()
    (extensions / "mine.feature").write_text(_OWN, encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert "own tests: FAILED" in result.stdout
    assert "filter or tag selection left out (2):" in result.stdout
    assert "conformance: PASSED" in result.stdout


def test_a_file_without_scenarios_fails_the_own_tests(tmp_path: Path) -> None:
    run = _run(tmp_path, features={"empty.feature": "Feature: Nothing yet\n"})

    assert run.code == 1, run.output
    assert "extensions/empty.feature has no scenarios" in run.output
    assert "own tests: FAILED" in run.output


@pytest.mark.parametrize(
    ("parameters", "conftest", "why"),
    [
        (
            "stack",
            "import pytest\n\n\n@pytest.fixture(scope='session')\n"
            "def stack():\n    pytest.skip('no Docker here')\n",
            "no Docker here",
        ),
        (
            "stack",
            "import pytest\n\n\n@pytest.fixture(scope='session')\n"
            "def stack():\n    raise RuntimeError('port taken')\n",
            "port taken",
        ),
        ("tck_backend", "", "there is no 'compose_backend' fixture"),
        ("no_such_fixture", "", "there is no 'no_such_fixture' fixture"),
    ],
    ids=["dependency-skips", "dependency-fails", "no-compose-backend", "missing"],
)
def test_a_tck_config_that_cannot_be_had_gives_no_result(
    tmp_path: Path, parameters: str, conftest: str, why: str
) -> None:
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    module = module.replace("def tck_config():", f"def tck_config({parameters}):")
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert "tck: NO RESULT" in result.stdout
    assert why in result.stdout
    assert "conformance:" not in result.stdout


def test_a_suite_without_any_tck_config_gives_no_result(tmp_path: Path) -> None:
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    module = module.replace("def tck_config():", "def something_else():")
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert "there is no 'tck_config' fixture" in result.stdout


@pytest.mark.parametrize("workers", [(), ("-n", "2", "--dist", "loadfile")])
def test_one_name_with_different_claims_gives_no_result(
    tmp_path: Path, workers: tuple[str, ...]
) -> None:
    """One definition that claims one thing for one module, another for the next."""
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    fixture_start = module.index("@pytest.fixture")
    fixture_end = module.index("scenarios(*feature_paths())")
    conftest = module[:fixture_end].replace(
        '@pytest.fixture(scope="session")\ndef tck_config():',
        '@pytest.fixture(scope="module")\ndef tck_config(request):\n'
        '    object_claimed = request.module.__name__ == "test_second"',
    )
    conftest = conftest.replace(
        "capabilities={},",
        "capabilities={Capability.OBJECT} if object_claimed else set(),",
    )
    assert "request.module" in conftest and "if object_claimed" in conftest
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    for name in ("test_two.py", "test_second.py"):
        (tmp_path / name).write_text(
            module[:fixture_start] + module[fixture_end:], encoding="utf-8"
        )
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            *workers,
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert "configured with different claims" in result.stdout
    assert "conformance:" not in result.stdout


def test_one_broken_configuration_does_not_hide_the_other_suites(
    tmp_path: Path,
) -> None:
    broken = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    broken = broken.replace("def tck_config():", "def tck_config(no_such_fixture):")
    (tmp_path / "test_broken.py").write_text(broken, encoding="utf-8")
    run = _run(tmp_path)

    assert run.code == 1, run.output
    assert "[test_broken.py] there is no 'no_such_fixture' fixture" in run.output
    assert "tck [test_broken.py]" in run.output
    assert run.output.count("NO RESULT, see above") == 1
    assert run.output.count("conformance: PASSED") == 1


def test_no_stale_deviation_is_named_without_a_result(tmp_path: Path) -> None:
    deviations = (
        'KnownDeviation.untracked("fixed since", '
        'scenario="An unknown flag key returns the code default"),'
    )
    good = _run(tmp_path, deviations=deviations)
    assert "Remove the entry" in good.output

    broken = _run(
        tmp_path,
        deviations=deviations,
        conftest="import os\n\nos.environ['OPENFEATURE_TCK_SPEC_UNPINNED'] = '1'\n",
    )
    assert "tck: NO RESULT" in broken.output
    assert "Remove the entry" not in broken.output


_STOPS = """\
def pytest_runtest_call(item):
    if "unknown_flag" in item.name:
        raise {what}
"""


@pytest.mark.parametrize(
    ("what", "arguments", "expected"),
    [
        ("KeyboardInterrupt", (), "the run was interrupted"),
        ('AssertionError("x")', ("-n", "2", "-x"), "conformance: FAILED"),
    ],
    ids=["interrupted", "stopped-at-the-first-failure-with-xdist"],
)
def test_a_run_cut_short_prints_its_section(
    tmp_path: Path, what: str, arguments: tuple[str, ...], expected: str
) -> None:
    run = _run(tmp_path, *arguments, conftest=_STOPS.format(what=what))

    assert run.code == 2, run.output
    assert "OpenFeature TCK" in run.output
    assert expected in run.output
    assert "conformance: PASSED" not in run.output


def test_an_expected_failure_fails_the_own_tests(tmp_path: Path) -> None:
    run = _run(
        tmp_path,
        conftest=_SKIPS_MINE.format(mark="pytest.mark.xfail(reason='later')"),
        features={"mine.feature": _OWN.replace('should be "hi"', 'should be "no"')},
    )

    assert run.code == 1, run.output
    assert "conformance: PASSED" in run.output
    assert "own tests: FAILED" in run.output


def test_of_two_scenarios_with_one_name_only_the_last_runs(tmp_path: Path) -> None:
    """What the README warns about. Should this ever fail, drop the warning."""
    twice = _OWN.replace("Another rule of mine", "A rule of mine")
    run = _run(tmp_path, features={"mine.feature": twice})

    assert run.code == 0, run.output
    assert "own tests: NOT RUN" not in run.output
    assert "22 passed" in run.output


@pytest.mark.parametrize(
    ("conftest", "arguments", "own", "code"),
    [
        ("", (), "PASSED", 0),
        (
            _SKIPS_MINE.format(mark='pytest.mark.skip(reason="later")'),
            (),
            "FAILED",
            1,
        ),
        ("", ("-k", "not rule_of_mine"), "FAILED", 1),
        ("", ("-k", "not rule_of_mine", "-n", "2"), "FAILED", 1),
    ],
    ids=["run", "skipped", "deselected", "deselected-with-xdist"],
)
def test_a_module_of_own_scenarios_alone_belongs_to_its_suite(
    tmp_path: Path,
    conftest: str,
    arguments: tuple[str, ...],
    own: str,
    code: int,
) -> None:
    """It shares the ``tck_config`` in the conftest, and has no canonical one."""
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    end = module.index("scenarios(*feature_paths())")
    (tmp_path / "conftest.py").write_text(
        f"{module[:end]}\n{conftest}", encoding="utf-8"
    )
    (tmp_path / "test_two.py").write_text(
        "from pytest_bdd import scenarios\n\n"
        "from openfeature.contrib.tools.tck import feature_paths\n\n"
        "scenarios(*feature_paths())\n",
        encoding="utf-8",
    )
    mine = tmp_path / "mine"
    (mine / "extensions").mkdir(parents=True)
    (mine / "extensions" / "mine.feature").write_text(_OWN, encoding="utf-8")
    (mine / "test_mine.py").write_text(
        'from pytest_bdd import scenarios\n\nscenarios("extensions/mine.feature")\n',
        encoding="utf-8",
    )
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
        check=False,
    )

    assert result.returncode == code, result.stdout
    assert f"own tests: {own}" in result.stdout
    assert result.stdout.count("tck [") == 1
    assert "conformance: PASSED" in result.stdout


def test_a_parametrised_tck_config_gives_no_result(tmp_path: Path) -> None:
    """What the README says, since nothing asks for the fixture at collection."""
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    module = module.replace(
        '@pytest.fixture(scope="session")\ndef tck_config():',
        '@pytest.fixture(scope="session", params=["a", "b"])\ndef tck_config(request):',
    )
    assert "params=" in module
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert "tck: NO RESULT" in result.stdout


def test_an_extension_gated_by_an_unclaimed_capability_is_listed(
    tmp_path: Path,
) -> None:
    feature = """\
@stale @events
Feature: Mine

  Scenario: During an outage
    Given a stable provider
"""
    run = _run(tmp_path, features={"mine.feature": feature})

    assert run.code == 0, run.output
    assert "own tests: NOT RUN" in run.output
    assert "own tests skipped as not claimed (1):" in run.output


def test_a_known_deviation_is_shown_and_changes_nothing(tmp_path: Path) -> None:
    deviations = (
        'KnownDeviation.untracked(summary="no objects", '
        "capability=Capability.OBJECT),"
        f'KnownDeviation.untracked(summary="integers", scenario="{_BASIC}"),'
    )
    failing = _run(tmp_path, broken="integer", deviations=deviations)
    assert failing.code == 1, failing.output
    assert "known deviation, @object: no objects" in failing.output
    assert "WARNING" not in failing.output


def test_a_deviation_whose_basic_scenario_passes_is_warned_about(
    tmp_path: Path,
) -> None:
    deviations = f'KnownDeviation.untracked(summary="mended", scenario="{_BASIC}"),'
    run = _run(tmp_path, deviations=deviations)

    assert run.code == 0, run.output
    assert f"WARNING: the basic scenario '{_BASIC}' passed" in run.output
    assert "Remove the entry: 'mended'" in run.output


@pytest.mark.parametrize(
    "broken_fixture",
    ["raise RuntimeError('no backend')", "pytest.skip('no Docker')"],
    ids=["fails", "skips"],
)
def test_a_backend_that_never_starts_gives_no_result(
    tmp_path: Path, broken_fixture: str
) -> None:
    module = _SUITE_MODULE.format(broken="none", claimed="", deviations="")
    module = module.replace(
        "def tck_config():\n", f"def tck_config():\n    {broken_fixture}\n"
    )
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert "tck: NO RESULT" in result.stdout
    assert "conformance:" not in result.stdout


# The provider answers structured values wrongly once, and rightly ever after, so
# a retry of the one scenario asking for them passes.
_FAILS_ONCE = """\


class FailsOnce(Provider):
    failed = False

    def resolve_object_details(self, flag_key, default_value, evaluation_context=None):
        if not FailsOnce.failed:
            FailsOnce.failed = True
            return FlagResolutionDetails(value=default_value)
        return InMemoryProvider.resolve_object_details(
            self, flag_key, default_value, evaluation_context
        )
"""

_RETRIED = """\
import pytest


def pytest_itemcollected(item):
    if item.name == "test_resolve_a_structured_value":
        item.add_marker(pytest.mark.flaky({options}))
"""

_REWRITTEN = """\
import pytest


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.outcome == "failed":
        report.outcome, report.longrepr = "passed", None
    return report
"""

# A report of the adopter's own, returned ahead of everyone else's. Registered
# late, as a plugin or a conftest of a subfolder is, so that it is asked first.
_REPLACED = """\
import pytest


class Replaces:
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        report = pytest.TestReport.from_item_and_call(item, call)
        if report.outcome == "failed":
            report.outcome, report.longrepr = "passed", None
        return report


def pytest_sessionstart(session):
    session.config.pluginmanager.register(Replaces())
"""

_RETRY_PLUGINS = ("rerunfailures", "pytest-retry", "flaky")


@pytest.mark.parametrize(
    ("plugin", "options", "workers"),
    [
        ("rerunfailures", "reruns=1", ()),
        ("pytest-retry", "retries=1", ()),
        ("flaky", "max_runs=2", ()),
        (None, None, ()),
        (None, None, ("-n", "2")),
        (None, "replaced", ()),
    ],
    ids=[
        "rerunfailures",
        "pytest-retry",
        "flaky",
        "report-rewritten",
        "report-rewritten-in-a-worker",
        "report-replaced",
    ],
)
def test_a_failure_a_plugin_takes_back_stays_a_failure(
    tmp_path: Path,
    plugin: str | None,
    options: str | None,
    workers: tuple[str, ...],
) -> None:
    """pytest alone ends green: the retry passed, or the report says it did."""
    module = _SUITE_MODULE.format(
        broken="none", claimed="Capability.OBJECT", deviations=""
    )
    module = module.replace("lambda: Provider(", "lambda: FailsOnce(")
    module = module.replace("\n\n@pytest.fixture", _FAILS_ONCE + "\n\n@pytest.fixture")
    (tmp_path / "test_two.py").write_text(module, encoding="utf-8")
    if options is None:
        conftest = _REWRITTEN
    elif options == "replaced":
        conftest = _REPLACED
    else:
        conftest = _RETRIED.format(options=options)
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    disabled = [
        argument
        for name in _RETRY_PLUGINS
        if name != plugin
        for argument in ("-p", f"no:{name}")
    ]
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            *disabled,
            *workers,
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    summary = [line for line in result.stdout.splitlines() if " passed" in line]
    assert summary and " failed" not in summary[-1], result.stdout
    assert result.returncode == 1, result.stdout
    assert "conformance: FAILED" in result.stdout
    assert "failed (1):" in result.stdout
