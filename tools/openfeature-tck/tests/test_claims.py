"""What a run does with the default claims: the basics run and nothing else."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from openfeature.contrib.tools.tck.canonical import canonical_capabilities

_SUITE_MODULE = """\
import pytest
from pytest_bdd import scenarios

from openfeature.contrib.tools.tck import InProcessControl, TckConfig, feature_paths


@pytest.fixture(scope="session")
def tck_config():
    control = InProcessControl()
    return TckConfig(
        name="defaults", control=control, new_provider=control.new_provider
    )


scenarios(*feature_paths())
"""


def test_with_nothing_claimed_exactly_the_basics_run(tmp_path: Path) -> None:
    (tmp_path / "test_defaults.py").write_text(_SUITE_MODULE, encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-rs",
            "-q",
            "-p",
            "no:cacheprovider",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    scenarios = canonical_capabilities().values()
    basics = sum(1 for tags in scenarios if not tags)
    gated = len(scenarios) - basics
    assert result.returncode == 0, result.stdout
    assert f"{basics} passed, {gated} skipped" in result.stdout
    not_claimed = sum(
        int(line.split("[")[1].split("]")[0])
        for line in result.stdout.splitlines()
        if line.startswith("SKIPPED") and "not claimed: @" in line
    )
    assert not_claimed == gated
