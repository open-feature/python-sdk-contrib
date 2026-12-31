import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from openfeature import api
from openfeature.contrib.provider.flagd import FlagdProvider
from openfeature.contrib.provider.flagd.config import Config
from openfeature.contrib.provider.flagd.resolvers.process.connector.file_watcher import (
    FileWatcher,
)
from openfeature.contrib.provider.flagd.resolvers.process.flags import Flag, FlagStore


def create_client(provider: FlagdProvider):
    api.set_provider(provider)
    return api.get_client()


@pytest.mark.parametrize(
    "file_name",
    [
        "basic-flag.json",
        "basic-flag-without-default.json",
        "basic-flag.yaml",
    ],
)
def test_file_load(file_name: str):
    emit_provider_configuration_changed = Mock()
    emit_provider_ready = Mock()
    emit_provider_error = Mock()
    flag_store = FlagStore(emit_provider_configuration_changed)
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "./flags/"))
    file_watcher = FileWatcher(
        Config(
            offline_flag_source_path=f"{path}/{file_name}",
        ),
        flag_store,
        emit_provider_ready,
        emit_provider_error,
    )
    file_watcher.initialize(None)

    flag = flag_store.get_flag("basic-flag")

    assert flag is not None
    assert isinstance(flag, Flag)

    flag_set_metadata = flag_store.flag_set_metadata

    assert flag_set_metadata is not None
    assert isinstance(flag_set_metadata, dict)
    assert len(flag_set_metadata) == 0


def test_file_load_metadata():
    emit_provider_configuration_changed = Mock()
    emit_provider_ready = Mock()
    emit_provider_error = Mock()
    flag_store = FlagStore(emit_provider_configuration_changed)
    path = os.path.abspath(os.path.join(os.path.dirname(__file__), "./flags/"))
    file_watcher = FileWatcher(
        Config(
            offline_flag_source_path=f"{path}/basic-flag-set-metadata.json",
        ),
        flag_store,
        emit_provider_ready,
        emit_provider_error,
    )
    file_watcher.initialize(None)

    flag_set_metadata = flag_store.flag_set_metadata

    assert flag_set_metadata is not None
    assert isinstance(flag_set_metadata, dict)
    assert len(flag_set_metadata) == 4
    assert flag_set_metadata["string"] == "a"
    assert flag_set_metadata["integer"] == 1
    assert flag_set_metadata["float"] == 1.2
    assert flag_set_metadata["bool"]


def test_file_recovers_after_it_was_gone(tmp_path: Path):
    content = (Path(__file__).parent / "flags" / "basic-flag.json").read_text()
    path = tmp_path / "flags.json"
    path.write_text(content)
    emit_provider_ready = Mock()
    emit_provider_error = Mock()
    file_watcher = FileWatcher(
        Config(offline_flag_source_path=str(path)),
        Mock(),
        emit_provider_ready,
        emit_provider_error,
    )
    file_watcher.safe_load_data()

    path.unlink()
    file_watcher.safe_load_data()

    emit_provider_error.assert_called_once()
    emit_provider_ready.assert_not_called()

    path.write_text(content)
    # only a file newer than the one last read is read again
    later = file_watcher.last_modified + 1
    os.utime(path, (later, later))
    file_watcher.safe_load_data()

    emit_provider_ready.assert_called_once()
