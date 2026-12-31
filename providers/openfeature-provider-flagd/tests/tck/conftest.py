"""One testbed stack, declared rather than wired, and shared by all three suites.

One flagd process serves both resolver ports -- 8013 for RPC, 8015 for sync --
and the launchpad writes the flag file the file resolver reads, so one stack and
one ``HttpControl`` serve every suite.

The README of this package has the current result.
"""

from __future__ import annotations

import re
import shutil
import socket
import typing
from pathlib import Path

import pytest

from openfeature.contrib.tools.tck import ComposeBackend, RunningBackend
from tests.tck.steps import *  # noqa: F403
from tests.tck.suite import (
    ENVOY_FORBIDDEN_PORT,
    ENVOY_SERVICE,
    IN_PROCESS_PORT,
    RPC_PORT,
    TESTBED,
)

EXTENSIONS = TESTBED / "tck-extensions"

CONFIG_TAG = "@ext-config"
"""The extension feature that needs no backend and has steps of its own:
``tests/test_config_feature.py`` runs it in the default build."""


def pytest_configure(config: pytest.Config) -> None:
    """Copy flagd-testbed's TCK extensions to ``extensions/`` beside the suites.

    The TCK runs extension scenarios from a directory of that name beside the
    test module, and identifies them by the path below it. Their tags are
    registered as markers, as the TCK registers its own.
    """
    if not EXTENSIONS.is_dir():
        msg = f"{EXTENSIONS} is missing: run `git submodule update --init`"
        raise pytest.UsageError(msg)
    target = Path(__file__).parent / "extensions"
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir()
    tags: set[str] = set()
    for feature in EXTENSIONS.glob("*.feature"):
        text = feature.read_text(encoding="utf-8")
        if CONFIG_TAG in text.partition("Feature:")[0].split():
            continue
        shutil.copy(feature, target)
        for line in text.splitlines():
            if line.strip().startswith("@"):
                tags.update(re.findall(r"@([\w-]+)", line))
    for tag in sorted(tags):
        config.addinivalue_line("markers", f"{tag}: flagd-testbed extension tag")


@pytest.fixture(scope="session")
def flags_dir(tmp_path_factory: pytest.TempPathFactory) -> typing.Iterator[Path]:
    """The host directory the testbed's Compose file mounts at ``/flags``.

    The launchpad writes ``allFlags.json`` and the ``selector-`` flag files
    there. Named to Compose through ``FLAGS_DIR``, which otherwise defaults to
    the submodule's own directory.
    """
    directory = tmp_path_factory.mktemp("flags")
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("FLAGS_DIR", str(directory))
        yield directory


@pytest.fixture(scope="session")
def compose_backend(flags_dir: Path) -> ComposeBackend:
    """The stack under test, for the TCK's ``tck_backend`` fixture.

    flagd-testbed's own Compose file, so the image follows the submodule pin,
    with the envoy sidecar the ``@forbidden`` scenario connects through. Both
    resolver ports are declared because the suites share this stack.
    """
    return ComposeBackend(
        compose_file=TESTBED / "docker-compose.yaml",
        backend_service="flagd",
        backend_ports=[RPC_PORT, IN_PROCESS_PORT],
        additional_ports={ENVOY_SERVICE: [ENVOY_FORBIDDEN_PORT]},
    )


@pytest.fixture(scope="session")
def provider_options() -> dict[str, typing.Any]:
    """Provider options the current extension scenario set; see ``suite.build_config``."""
    return {}


@pytest.fixture(autouse=True)
def _clear_provider_options(
    provider_options: dict[str, typing.Any],
) -> typing.Iterator[None]:
    yield
    provider_options.clear()


@pytest.fixture(scope="session")
def closed_port(tck_backend: RunningBackend) -> int:
    """A port on localhost with nothing listening, for the ``@unavailable`` scenarios.

    Discovered by binding and releasing rather than hard-coded, because the
    stack's own host ports are mapped dynamically and a fixed number could
    collide with one; depending on ``tck_backend`` orders this after the stack
    has taken its ports.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
