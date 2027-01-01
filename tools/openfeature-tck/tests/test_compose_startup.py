"""That ``ComposeBackend.startup_timeout`` bounds bringing the stack up.

A script stands in for ``docker compose``, so no Docker is needed.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from openfeature.contrib.tools.tck import (
    ComposeBackend,
    ControlApiError,
    compose,
    run_compose_backend,
)

_HANGS = """\
import subprocess, sys, time
if "up" in sys.argv:
    print("waiting for backend", flush=True)
    # A child holding the output open, as the Compose plugin does.
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
    time.sleep(20)
"""

_FAILS = """\
import sys
if "up" in sys.argv:
    print("no such image: backend")
    sys.exit(3)
"""


_BUILDS_SLOWLY = """\
import pathlib, sys, time
built = pathlib.Path("built")
if "build" in sys.argv:
    time.sleep(2)
    built.touch()
if "up" in sys.argv and not built.exists():
    time.sleep(20)  # up building the image itself
"""


class _Stack:
    def __init__(self, directory: Path, script: str) -> None:
        (directory / "fake_compose.py").write_text(script, encoding="utf-8")
        self.context = str(directory)
        self.compose_command_property = [sys.executable, "fake_compose.py"]
        self.stopped = False

    def start(self) -> None:
        subprocess.run(  # noqa: S603
            [*self.compose_command_property, "up", "--wait"],
            cwd=self.context,
            check=True,
        )

    def stop(self) -> None:
        self.stopped = True


def _start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, script: str, timeout: float
) -> tuple[_Stack, float]:
    stack = _Stack(tmp_path, script)
    monkeypatch.setattr(compose, "_docker_compose", lambda _file: stack)
    compose_file = tmp_path / "docker-compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    backend = ComposeBackend(
        compose_file=compose_file, backend_ports=[8013], startup_timeout=timeout
    )
    started = time.monotonic()
    with pytest.raises(ControlApiError) as raised:
        next(run_compose_backend(backend))
    took = time.monotonic() - started
    stack.message = str(raised.value)  # type: ignore[attr-defined]
    return stack, took


def test_a_stack_that_never_comes_up_is_given_up_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stack, took = _start(monkeypatch, tmp_path, _HANGS, timeout=1.0)

    assert took < 10.0
    assert stack.stopped
    message = stack.message  # type: ignore[attr-defined]
    assert "did not come up within 1s" in message
    assert "waiting for backend" in message


def test_a_stack_that_fails_to_start_says_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stack, _took = _start(monkeypatch, tmp_path, _FAILS, timeout=30.0)

    assert stack.stopped
    message = stack.message  # type: ignore[attr-defined]
    assert "exit code 3" in message
    assert "no such image: backend" in message


def test_building_an_image_is_not_counted(tmp_path: Path) -> None:
    stack = _Stack(tmp_path, _BUILDS_SLOWLY)

    compose._compose_up(stack, 1.0)

    assert (tmp_path / "built").exists()
