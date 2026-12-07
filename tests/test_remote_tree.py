from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from syncengine.models import FileEntry
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.protocols import (
    FileEntriesManagerProtocol,
    SpinnerFactoryProtocol,
    StorageNotFoundError,
)
from syncengine.remote_tree import RemoteTreeService
from syncengine.scanner import DirectoryScanner


def _service(manager):
    client = Mock()
    manager_factory = Mock(return_value=manager)
    service = RemoteTreeService(client, manager_factory)
    return service, client, manager_factory


def test_scan_pair_resolves_folder_and_scans_destination_files() -> None:
    manager = Mock(spec=FileEntriesManagerProtocol)
    manager.find_folder_by_name.return_value = FileEntry(4, "folder", "remote")
    file_entry = FileEntry(9, "file", "a.txt", file_size=5, hash="hash")
    manager.get_all_recursive.return_value = [(file_entry, "a.txt")]
    service, client, manager_factory = _service(manager)
    spinner_factory = Mock(spec=SpinnerFactoryProtocol)
    spinner_factory.create_spinner.return_value = nullcontext()
    pair = SyncPair(
        source=Path("/source"),
        destination="/remote",
        sync_mode=SyncMode.TWO_WAY,
        storage_id=7,
    )

    result = service.scan_pair(pair, DirectoryScanner(), spinner_factory)

    assert result.complete
    assert [file.relative_path for file in result.files] == ["a.txt"]
    manager_factory.assert_called_once_with(client, 7)
    manager.find_folder_by_name.assert_called_once_with("remote")
    manager.get_all_recursive.assert_called_once_with(folder_id=4, path_prefix="")


def test_scan_pair_preserves_folder_lookup_failure() -> None:
    manager = Mock(spec=FileEntriesManagerProtocol)
    manager.find_folder_by_name.side_effect = StorageNotFoundError("listing failed")
    service, _, _ = _service(manager)
    spinner_factory = Mock(spec=SpinnerFactoryProtocol)
    spinner_factory.create_spinner.return_value = nullcontext()
    pair = SyncPair(Path("/source"), "/remote", SyncMode.TWO_WAY)

    result = service.scan_pair(pair, DirectoryScanner(), spinner_factory)

    assert not result.complete
    assert result.files == []
    assert result.issues[0].path == Path(pair.destination)
    assert str(result.issues[0].error) == "listing failed"


def test_scan_pair_surfaces_unexpected_lookup_errors() -> None:
    manager = Mock(spec=FileEntriesManagerProtocol)
    manager.find_folder_by_name.side_effect = RuntimeError("provider bug")
    service, _, _ = _service(manager)
    spinner_factory = Mock(spec=SpinnerFactoryProtocol)
    spinner_factory.create_spinner.return_value = nullcontext()
    pair = SyncPair(Path("/source"), "/remote", SyncMode.TWO_WAY)

    with pytest.raises(RuntimeError, match="provider bug"):
        service.scan_pair(pair, DirectoryScanner(), spinner_factory)


def test_setup_pair_destination_creates_after_not_found() -> None:
    manager = Mock(spec=FileEntriesManagerProtocol)
    manager.find_folder_by_name.side_effect = StorageNotFoundError("missing")
    service, client, _ = _service(manager)
    client.create_folder.return_value = {"status": "success", "id": 12}
    pair = SyncPair(Path("/source"), "/remote", SyncMode.TWO_WAY)

    folder_id = service.setup_pair_destination(pair, manager, dry_run=False)

    assert folder_id == 12
    client.create_folder.side_effect = RuntimeError("provider bug")
    with pytest.raises(RuntimeError, match="provider bug"):
        service.setup_pair_destination(pair, manager, dry_run=False)


def test_get_file_set_indexes_files_and_marks_listing_failure() -> None:
    manager = Mock(spec=FileEntriesManagerProtocol)
    file_entry = FileEntry(9, "file", "a.txt", file_size=5)
    folder_entry = FileEntry(10, "folder", "nested")
    manager.get_all_recursive.return_value = [
        (file_entry, "a.txt"),
        (folder_entry, "nested"),
    ]
    service, _, _ = _service(manager)
    pair = SyncPair(Path("/source"), "/remote", SyncMode.SOURCE_TO_DESTINATION)

    result = service.get_file_set(pair, manager, 4)

    assert result.complete
    assert result.paths == {"a.txt"}
    assert result.entry_ids == {"a.txt": 9}
    assert result.sizes == {"a.txt": 5}

    manager.get_all_recursive.side_effect = StorageNotFoundError("listing failed")
    failed = service.get_file_set(pair, manager, 4)

    assert not failed.complete
    assert failed.paths == set()

    manager.get_all_recursive.side_effect = RuntimeError("provider bug")
    with pytest.raises(RuntimeError, match="provider bug"):
        service.get_file_set(pair, manager, 4)
