"""That an adopter's step cannot quietly take the place of a canonical one."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_SUITE_MODULE = """\\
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
        name="override",
        control=control,
        new_provider=control.new_provider,
        capabilities={Capability.STANDARD_REASONS},
    )


scenarios(*feature_paths())
"""

# The canonical wording, asserting nothing.
_CONFTEST_MODULE = """\\
from pytest_bdd import parsers, then


@then(parsers.re(r'^the reason should be "(?P<expected>[^"]*)"$'))
def anything_goes(expected):
    pass
"""


def test_a_redefined_canonical_step_fails_the_scenario(tmp_path: Path) -> None:
    (tmp_path / "test_override.py").write_text(_SUITE_MODULE, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(_CONFTEST_MODULE, encoding="utf-8")

    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rf",
            "-p",
            "no:cacheprovider",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0, result.stdout
    assert "test_an_unknown_flag_reports_an_error" in result.stdout
    assert "instead of the TCK's own definition" in result.stdout
    assert "conftest.anything_goes" in result.stdout
