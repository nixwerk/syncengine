"""Executable checks for the documented public workflows."""

from pathlib import Path

from benchmarks.test_utils import LocalStorageClient, create_entries_manager_factory
from syncengine import SyncEngine, SyncMode, SyncPair
from syncengine.protocols import DefaultOutputHandler


def test_quickstart_source_backup_workflow(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "readme.txt").write_text("hello from syncengine")
    storage_root = tmp_path / "storage"
    client = LocalStorageClient(storage_root)

    engine = SyncEngine(
        client=client,
        entries_manager_factory=create_entries_manager_factory(client),
        output=DefaultOutputHandler(quiet=True),
    )
    pair = SyncPair(
        source=source,
        destination="",
        sync_mode=SyncMode.SOURCE_BACKUP,
    )

    stats = engine.sync_pair(pair)

    assert stats["uploads"] == 1
    assert stats["errors"] == 0
    assert (storage_root / "readme.txt").read_text() == "hello from syncengine"
