"""Session fixtures for the OFREP conformance suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from openfeature.contrib.tools.tck import BackendControl, ComposeBackend, RunningBackend

OFREP_PORT = 8016
"""flagd's OFREP HTTP port, and the one port this provider connects to.

The launchpad's control port is exposed by the harness and must not be listed
here.
"""


@pytest.fixture(scope="session")
def compose_backend() -> ComposeBackend:
    """The stack under test, for the TCK's ``tck_backend`` fixture.

    The Compose file is this package's own: the flagd adoption uses
    flagd-testbed's, from the submodule. So moving the submodule pin does not
    move the image here. It also publishes flagd's two resolver ports, which
    nothing here declares.

    The path is absolute so that pytest run from the repository root works too;
    a relative one resolves against the working directory.
    """
    return ComposeBackend(
        compose_file=Path(__file__).parent / "docker-compose.yaml",
        backend_ports=[OFREP_PORT],
    )


@pytest.fixture(scope="session")
def ofrep_base_url(tck_backend: RunningBackend) -> str:
    """The origin flagd serves OFREP on, resolved once the stack is up.

    A fixture rather than a constant the suite module reads, because the mapped
    host port does not exist until the stack has started. The provider appends
    ``ofrep/v1/evaluate/flags/{key}`` itself (``ofrep/__init__.py:115-119``), so
    this is the bare origin.
    """
    endpoint = tck_backend.endpoint
    return f"http://{endpoint.host}:{endpoint.port(OFREP_PORT)}"


@pytest.fixture(scope="session")
def ofrep_control(tck_backend: RunningBackend) -> BackendControl:
    """The control API client, used exactly as the harness provides it.

    Deliberately unwrapped, and do not add a wait here. This backend's
    ``/start`` can return before the reseeded flags are actually served, so it
    is tempting to poll the OFREP endpoint until they are -- but that made this
    suite's results incomparable with every other adoption run against the same
    backend: this one read a clean floor while the others bounced, and the
    difference was the wait rather than the provider. The defect is
    open-feature/flagd-testbed#394 and belongs there.

    So repeat a red run before blaming the provider: the race moves between
    scenarios, a real defect does not.
    """
    return tck_backend.control
