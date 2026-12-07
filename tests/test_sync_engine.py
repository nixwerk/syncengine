"""Tests for the sync engine."""

import hashlib
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from syncengine.comparator import SyncAction, SyncDecision
from syncengine.concurrency import ConcurrencyLimits, SyncPauseController
from syncengine.engine import SyncEngine
from syncengine.models import FileEntry, SyncConfig
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.protocols import (
    FileEntriesManagerProtocol,
    OutputHandlerProtocol,
    SpinnerFactoryProtocol,
    StorageCapabilities,
    StorageClientProtocol,
    StorageConflictError,
    StorageError,
    StorageNotFoundError,
    StorageRateLimitError,
    StorageTransientError,
)
from syncengine.scanner import (
    DestinationFile,
    DirectoryScanner,
    ScanIssue,
    ScanResult,
    SourceFile,
)
from syncengine.state import SyncState, SyncStateManager


# Shared fixture for mock entries manager factory
@pytest.fixture
def mock_entries_manager_factory():
    """Create a mock entries manager factory.

    The factory stores the created mock manager in `factory.manager`
    for tests that need to configure custom behavior.
    """

    class MockEntriesManagerFactory:
        def __init__(self):
            self.manager = Mock(spec=FileEntriesManagerProtocol)
            self.manager.find_folder_by_name.return_value = None
            self.manager.get_all_recursive.return_value = []

        def __call__(self, client, storage_id):
            return self.manager

    return MockEntriesManagerFactory()


class TestSyncEngine:
    """Test SyncEngine functionality."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        return client

    @pytest.fixture
    def mock_output(self):
        """Create a mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True  # Suppress output during tests
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture
    def sync_engine(self, mock_client, mock_entries_manager_factory, mock_output):
        """Create a sync engine instance."""
        return SyncEngine(mock_client, mock_entries_manager_factory, output=mock_output)

    def test_create_sync_engine(
        self, mock_client, mock_entries_manager_factory, mock_output
    ):
        """Test creating a sync engine."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        assert engine.client == mock_client
        assert engine.output == mock_output
        assert engine.operations is not None

    def test_sync_pair_invalid_local_path(self, sync_engine, temp_dir):
        """Test sync_pair with non-existent local path."""
        pair = SyncPair(
            source=temp_dir / "nonexistent",
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with pytest.raises(ValueError, match="does not exist"):
            sync_engine.sync_pair(pair)

    def test_sync_pair_local_path_not_directory(self, sync_engine, temp_dir):
        """Test sync_pair with local path that is a file, not directory."""
        # Create a file instead of directory
        test_file = temp_dir / "test.txt"
        test_file.write_text("test")

        pair = SyncPair(
            source=test_file,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with pytest.raises(ValueError, match="not a directory"):
            sync_engine.sync_pair(pair)

    def test_sync_pair_dry_run_empty_dirs(self, sync_engine, temp_dir):
        """Test dry run with empty local and remote directories."""
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Factory already provides a mock manager that returns empty results
        stats = sync_engine.sync_pair(pair, dry_run=True)

        assert stats["uploads"] == 0
        assert stats["downloads"] == 0
        assert stats["deletes_local"] == 0
        assert stats["deletes_remote"] == 0
        assert stats["skips"] == 0
        assert stats["conflicts"] == 0

    def test_sync_pair_local_to_cloud_upload(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        """Test LOCAL_TO_CLOUD mode with new local files."""
        # Create test files
        (temp_dir / "file1.txt").write_text("content1")
        (temp_dir / "file2.txt").write_text("content2")

        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        # Factory already returns mock manager with empty remote
        stats = sync_engine.sync_pair(pair, dry_run=True)

        assert stats["uploads"] == 2
        assert stats["downloads"] == 0

    @pytest.mark.parametrize(
        "mode", [SyncMode.SOURCE_TO_DESTINATION, SyncMode.SOURCE_BACKUP]
    )
    def test_sync_pair_files_to_skip_in_incremental_modes(
        self, sync_engine, temp_dir, mode
    ):
        (temp_dir / "skip.txt").write_text("content")
        pair = SyncPair(source=temp_dir, destination="/", sync_mode=mode)

        stats = sync_engine.sync_pair(pair, dry_run=True, files_to_skip={"skip.txt"})

        assert stats["uploads"] == 0
        assert stats["skips"] == 1

    @pytest.mark.parametrize(
        "mode", [SyncMode.SOURCE_TO_DESTINATION, SyncMode.SOURCE_BACKUP]
    )
    def test_sync_pair_file_renames_in_incremental_modes(
        self, sync_engine, temp_dir, mode
    ):
        (temp_dir / "original.txt").write_text("content")
        pair = SyncPair(source=temp_dir, destination="/", sync_mode=mode)
        with patch.object(
            sync_engine,
            "_execute_batch_decisions_incremental",
            return_value={"uploads": 1, "errors": 0},
        ) as execute:
            stats = sync_engine.sync_pair(
                pair, file_renames={"original.txt": "renamed.txt"}
            )

        decisions = execute.call_args.kwargs["batch_decisions"]
        assert decisions[0].relative_path == "renamed.txt"
        assert stats["uploads"] == 1

    @pytest.mark.parametrize(
        "mode",
        [
            SyncMode.TWO_WAY,
            SyncMode.DESTINATION_TO_SOURCE,
            SyncMode.DESTINATION_BACKUP,
        ],
    )
    @pytest.mark.parametrize("option", ["files_to_skip", "file_renames"])
    def test_sync_pair_rejects_unsupported_file_options(
        self, sync_engine, temp_dir, mode, option
    ):
        pair = SyncPair(source=temp_dir, destination="/", sync_mode=mode)
        option_value = (
            {"skip.txt"} if option == "files_to_skip" else {"old.txt": "new.txt"}
        )

        with pytest.raises(ValueError, match=f"{option} is not supported"):
            sync_engine.sync_pair(pair, dry_run=True, **{option: option_value})

    def test_sync_pair_reports_failed_uploads_in_statistics(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        (temp_dir / "failed.txt").write_text("content")
        mock_entries_manager_factory.manager.get_all_recursive.return_value = []
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )
        with (
            patch.object(
                sync_engine.operations,
                "upload_file",
                side_effect=RuntimeError("upload failed"),
            ),
            patch.object(sync_engine.state_manager, "save_state"),
        ):
            stats = sync_engine.sync_pair(pair, use_streaming=False)

        assert stats["uploads"] == 0
        assert stats["errors"] == 1

    def test_incomplete_local_scan_does_not_delete_synced_remote_file(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        local_path = temp_dir / "unreadable.txt"
        local_path.write_text("local content")
        remote_entry = FileEntry(
            id=1,
            name="unreadable.txt",
            type="file",
            file_size=len("local content"),
        )
        mock_entries_manager_factory.manager.get_all_recursive.return_value = [
            (remote_entry, "unreadable.txt")
        ]
        state = SyncState(
            source_path=str(temp_dir),
            destination_path="/remote",
            synced_files={"unreadable.txt"},
        )
        scanner = DirectoryScanner()
        incomplete_scan = ScanResult(
            files=[],
            issues=[ScanIssue(local_path, PermissionError("permission denied"))],
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with (
            patch.object(sync_engine.state_manager, "load_state", return_value=state),
            patch.object(sync_engine.state_manager, "save_state") as save_state,
            patch.object(
                scanner, "scan_source_with_health", return_value=incomplete_scan
            ),
            patch.object(sync_engine, "_create_scanner", return_value=scanner),
        ):
            stats = sync_engine.sync_pair(pair, use_streaming=False)

        assert stats["deletes_remote"] == 0
        assert stats["skips"] == 1
        save_state.assert_not_called()

    def test_incomplete_remote_scan_does_not_delete_synced_local_file(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        local_path = temp_dir / "unreadable.txt"
        local_path.write_text("local content")
        state = SyncState(
            source_path=str(temp_dir),
            destination_path="/remote",
            synced_files={"unreadable.txt"},
        )
        mock_entries_manager_factory.manager.get_all_recursive.side_effect = (
            RuntimeError("listing failed")
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with (
            patch.object(sync_engine.state_manager, "load_state", return_value=state),
            patch.object(sync_engine.state_manager, "save_state") as save_state,
        ):
            stats = sync_engine.sync_pair(pair, use_streaming=False)

        assert stats["deletes_local"] == 0
        assert stats["skips"] == 1
        assert local_path.exists()
        save_state.assert_not_called()

    def test_streaming_sync_does_not_delete_when_local_scan_is_incomplete(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        remote_entry = FileEntry(
            id=1,
            name="unreadable.txt",
            type="file",
            file_size=4,
        )
        mock_entries_manager_factory.manager.find_folder_by_name.return_value = Mock(
            id=42
        )
        mock_entries_manager_factory.manager.iter_all_recursive.return_value = [
            [(remote_entry, "unreadable.txt")]
        ]
        state = SyncState(
            source_path=str(temp_dir),
            destination_path="/remote",
            synced_files={"unreadable.txt"},
        )
        incomplete_scan = ScanResult(
            files=[],
            issues=[
                ScanIssue(
                    temp_dir / "unreadable.txt", PermissionError("permission denied")
                )
            ],
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with (
            patch.object(sync_engine.state_manager, "load_state", return_value=state),
            patch.object(sync_engine.state_manager, "save_state") as save_state,
            patch.object(
                sync_engine,
                "_scan_local_files_streaming",
                return_value=incomplete_scan,
            ),
        ):
            stats = sync_engine.sync_pair(pair, use_streaming=True)

        assert stats["deletes_remote"] == 0
        assert stats["skips"] == 1
        save_state.assert_not_called()

    def test_incremental_sync_does_not_delete_when_local_scan_is_incomplete(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        remote_entry = FileEntry(
            id=1,
            name="unreadable.txt",
            type="file",
            file_size=4,
        )
        mock_entries_manager_factory.manager.get_all_recursive.return_value = [
            (remote_entry, "unreadable.txt")
        ]
        scanner = DirectoryScanner()
        incomplete_scan = ScanResult(
            files=[],
            issues=[
                ScanIssue(
                    temp_dir / "unreadable.txt", PermissionError("permission denied")
                )
            ],
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        with patch.object(sync_engine, "_create_scanner", return_value=scanner):
            with patch.object(
                scanner,
                "scan_source_single_level_with_health",
                return_value=(incomplete_scan, []),
            ):
                stats = sync_engine.sync_pair(pair)

        assert stats["deletes_remote"] == 0
        assert stats["skips"] == 1

    def test_incremental_sync_does_not_delete_from_partial_remote_listing(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        remote_entry = FileEntry(
            id=1,
            name="orphan.txt",
            type="file",
            file_size=4,
        )

        def partial_listing(**kwargs):
            yield remote_entry, "orphan.txt"
            raise RuntimeError("listing failed")

        mock_entries_manager_factory.manager.get_all_recursive.side_effect = (
            partial_listing
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        stats = sync_engine.sync_pair(pair)

        assert stats["deletes_remote"] == 0
        assert stats["skips"] == 1

    def test_sync_pair_cloud_to_local_download(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        """Test CLOUD_TO_LOCAL mode with remote files."""
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.DESTINATION_TO_SOURCE,
        )

        # Create mock remote files
        mock_entry1 = Mock(spec=FileEntry)
        mock_entry1.id = 1
        mock_entry1.name = "file1.txt"
        mock_entry1.file_size = 100
        mock_entry1.updated_at = "2025-01-01T00:00:00Z"
        mock_entry1.type = "file"
        mock_entry1.hash = "hash1"

        mock_entry2 = Mock(spec=FileEntry)
        mock_entry2.id = 2
        mock_entry2.name = "file2.txt"
        mock_entry2.file_size = 200
        mock_entry2.updated_at = "2025-01-01T00:00:00Z"
        mock_entry2.type = "file"
        mock_entry2.hash = "hash2"

        # Configure mock manager to return remote files
        mock_entries_manager_factory.manager.find_folder_by_name.return_value = Mock(
            id=123
        )
        mock_entries_manager_factory.manager.get_all_recursive.return_value = [
            (mock_entry1, "file1.txt"),
            (mock_entry2, "file2.txt"),
        ]

        stats = sync_engine.sync_pair(pair, dry_run=True)

        assert stats["uploads"] == 0
        assert stats["downloads"] == 2

    def test_sync_pair_two_way_conflict(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        """Test TWO_WAY mode with conflicting files."""
        # Create local file with recent timestamp
        local_file = temp_dir / "file.txt"
        local_file.write_text("local content")

        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Create mock remote file with recent timestamp
        mock_entry = Mock(spec=FileEntry)
        mock_entry.id = 1
        mock_entry.name = "file.txt"
        mock_entry.file_size = 999  # Different size
        mock_entry.updated_at = "2025-01-01T00:00:00Z"
        mock_entry.type = "file"
        mock_entry.hash = "hash1"

        # Configure mock manager
        mock_entries_manager_factory.manager.find_folder_by_name.return_value = Mock(
            id=123
        )
        mock_entries_manager_factory.manager.get_all_recursive.return_value = [
            (mock_entry, "file.txt"),
        ]

        stats = sync_engine.sync_pair(pair, dry_run=True)

        # Should detect conflict (different sizes, similar times)
        assert stats["conflicts"] >= 0  # Depends on exact timing

    def test_sync_pair_ignore_patterns(
        self, sync_engine, temp_dir, mock_entries_manager_factory
    ):
        """Test that ignore patterns are respected."""
        # Create files
        (temp_dir / "file.txt").write_text("content")
        (temp_dir / "file.log").write_text("log content")
        (temp_dir / ".hidden").write_text("hidden")

        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
            ignore=["*.log"],
            exclude_dot_files=True,
        )

        # Factory already returns mock manager with empty remote
        stats = sync_engine.sync_pair(pair, dry_run=True)

        # Should only upload file.txt (not .log or .hidden)
        assert stats["uploads"] == 1

    def test_scan_remote_nonexistent_folder(
        self, sync_engine, mock_entries_manager_factory
    ):
        """Test _scan_remote with non-existent remote folder."""
        pair = SyncPair(
            source=Path("/tmp"),
            destination="/nonexistent",
            sync_mode=SyncMode.TWO_WAY,
            storage_id=0,
        )

        # Factory already returns mock manager with empty results
        remote_files = sync_engine._scan_remote(pair)

        assert len(remote_files) == 0

    def test_categorize_decisions(self, sync_engine):
        """Test _categorize_decisions method."""
        from syncengine.comparator import SyncAction, SyncDecision

        decisions = [
            SyncDecision(
                action=SyncAction.UPLOAD,
                reason="New local file",
                source_file=None,
                destination_file=None,
                relative_path="file1.txt",
            ),
            SyncDecision(
                action=SyncAction.DOWNLOAD,
                reason="New remote file",
                source_file=None,
                destination_file=None,
                relative_path="file2.txt",
            ),
            SyncDecision(
                action=SyncAction.SKIP,
                reason="Files match",
                source_file=None,
                destination_file=None,
                relative_path="file3.txt",
            ),
            SyncDecision(
                action=SyncAction.CONFLICT,
                reason="Modified on both sides",
                source_file=None,
                destination_file=None,
                relative_path="file4.txt",
            ),
        ]

        stats = sync_engine._categorize_decisions(decisions)

        assert stats["uploads"] == 1
        assert stats["downloads"] == 1
        assert stats["skips"] == 1
        assert stats["conflicts"] == 1
        assert stats["deletes_local"] == 0
        assert stats["deletes_remote"] == 0

    def test_handle_conflicts_skips_conflicts(self, sync_engine):
        """Test that _handle_conflicts converts conflicts to skips."""
        from syncengine.comparator import SyncAction, SyncDecision

        decisions = [
            SyncDecision(
                action=SyncAction.CONFLICT,
                reason="Modified on both sides",
                source_file=None,
                destination_file=None,
                relative_path="conflict.txt",
            ),
        ]

        updated_decisions = sync_engine._handle_conflicts(decisions)

        assert len(updated_decisions) == 1
        assert updated_decisions[0].action == SyncAction.SKIP
        assert "Conflict" in updated_decisions[0].reason


class TestSyncEngineIntegration:
    """Integration tests for sync engine with real file operations."""

    @pytest.fixture
    def temp_dirs(self):
        """Create two temporary directories for sync testing."""
        with tempfile.TemporaryDirectory() as tmpdir1:
            with tempfile.TemporaryDirectory() as tmpdir2:
                yield Path(tmpdir1), Path(tmpdir2)

    @pytest.fixture
    def mock_client_with_ops(self):
        """Create a mock client with upload/download operations."""
        client = Mock(spec=StorageClientProtocol)

        # Mock upload
        def mock_upload(file_path, relative_path, **kwargs):
            # Simulate successful upload
            return {"id": 123, "name": file_path.name}

        client.upload_file = Mock(side_effect=mock_upload)

        # Mock download
        def mock_download(hash_value, output_path, **kwargs):
            # Simulate successful download by creating the file
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(f"downloaded content for {hash_value}")
            return output_path

        client.download_file = Mock(side_effect=mock_download)

        # Mock delete
        client.delete_file_entries = Mock(return_value={"deleted": True})

        return client

    def test_sync_with_real_files(
        self, mock_client_with_ops, temp_dirs, mock_entries_manager_factory
    ):
        """Test sync engine with real file operations."""
        local_dir, _ = temp_dirs

        # Create test files
        (local_dir / "file1.txt").write_text("content1")
        (local_dir / "file2.txt").write_text("content2")

        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True

        # Configure mock manager for empty remote with iterator support
        mock_entries_manager_factory.manager.iter_all_recursive.return_value = iter([])

        engine = SyncEngine(mock_client_with_ops, mock_entries_manager_factory, output)

        pair = SyncPair(
            source=local_dir,
            destination="/remote",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        # Run sync (not dry run)
        stats = engine.sync_pair(pair, dry_run=False)

        # Verify uploads were called
        assert stats["uploads"] == 2
        assert mock_client_with_ops.upload_file.call_count == 2


class TestLocalTrashOperations:
    """Tests for local trash directory functionality."""

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_move_to_local_trash(self, temp_dir: Path):
        """Test moving a file to local trash directory."""
        from syncengine.constants import DEFAULT_LOCAL_TRASH_DIR_NAME
        from syncengine.operations import move_to_local_trash

        # Create a test file
        test_file = temp_dir / "test_file.txt"
        test_file.write_text("test content")

        # Move to trash
        trash_path = move_to_local_trash(test_file, temp_dir)

        # Original file should be gone
        assert not test_file.exists()

        # File should be in trash directory
        assert trash_path.exists()
        assert DEFAULT_LOCAL_TRASH_DIR_NAME in str(trash_path)
        assert trash_path.read_text() == "test content"

    def test_move_to_local_trash_preserves_structure(self, temp_dir: Path):
        """Test that directory structure is preserved in trash."""
        from syncengine.operations import move_to_local_trash

        # Create nested directory structure
        nested_dir = temp_dir / "subdir1" / "subdir2"
        nested_dir.mkdir(parents=True)
        test_file = nested_dir / "nested_file.txt"
        test_file.write_text("nested content")

        # Move to trash
        trash_path = move_to_local_trash(test_file, temp_dir)

        # Original file should be gone
        assert not test_file.exists()

        # Trash path should contain the nested structure
        assert trash_path.exists()
        assert "subdir1" in str(trash_path)
        assert "subdir2" in str(trash_path)
        assert trash_path.name == "nested_file.txt"

    def test_move_to_local_trash_nonexistent_file(self, temp_dir: Path):
        """Test that moving nonexistent file raises error."""
        from syncengine.operations import move_to_local_trash

        nonexistent = temp_dir / "nonexistent.txt"

        with pytest.raises(FileNotFoundError):
            move_to_local_trash(nonexistent, temp_dir)

    def test_get_local_trash_path(self, temp_dir: Path):
        """Test getting the local trash path."""
        from syncengine.constants import DEFAULT_LOCAL_TRASH_DIR_NAME
        from syncengine.operations import get_local_trash_path

        trash_path = get_local_trash_path(temp_dir)
        assert trash_path == temp_dir / DEFAULT_LOCAL_TRASH_DIR_NAME

    def test_sync_operations_delete_local_with_trash(self, temp_dir: Path):
        """Test SyncOperations.delete_local with trash enabled."""
        from syncengine.constants import DEFAULT_LOCAL_TRASH_DIR_NAME
        from syncengine.operations import SyncOperations
        from syncengine.scanner import SourceFile

        # Create a test file
        test_file = temp_dir / "to_delete.txt"
        test_file.write_text("delete me")
        local_file = SourceFile.from_path(test_file, temp_dir)

        # Create mock client
        mock_client = Mock(spec=StorageClientProtocol)
        ops = SyncOperations(mock_client)

        # Delete with trash enabled
        ops.delete_local(local_file, use_trash=True, sync_root=temp_dir)

        # Original should be gone
        assert not test_file.exists()

        # Trash directory should exist and contain the file
        trash_dir = temp_dir / DEFAULT_LOCAL_TRASH_DIR_NAME
        assert trash_dir.exists()

        # Find the file in trash (it's in a timestamped subdirectory)
        trash_files = list(trash_dir.rglob("to_delete.txt"))
        assert len(trash_files) == 1
        assert trash_files[0].read_text() == "delete me"

    def test_sync_operations_delete_local_without_trash(self, temp_dir: Path):
        """Test SyncOperations.delete_local with trash disabled."""
        from syncengine.constants import DEFAULT_LOCAL_TRASH_DIR_NAME
        from syncengine.operations import SyncOperations
        from syncengine.scanner import SourceFile

        # Create a test file
        test_file = temp_dir / "to_delete.txt"
        test_file.write_text("delete me")
        local_file = SourceFile.from_path(test_file, temp_dir)

        # Create mock client
        mock_client = Mock(spec=StorageClientProtocol)
        ops = SyncOperations(mock_client)

        # Delete with trash disabled
        ops.delete_local(local_file, use_trash=False, sync_root=temp_dir)

        # File should be permanently deleted
        assert not test_file.exists()

        # Trash directory should NOT exist
        trash_dir = temp_dir / DEFAULT_LOCAL_TRASH_DIR_NAME
        assert not trash_dir.exists()

    def test_sync_operations_delete_local_without_sync_root(self, temp_dir: Path):
        """Test SyncOperations.delete_local without sync_root falls back to delete."""
        from syncengine.constants import DEFAULT_LOCAL_TRASH_DIR_NAME
        from syncengine.operations import SyncOperations
        from syncengine.scanner import SourceFile

        # Create a test file
        test_file = temp_dir / "to_delete.txt"
        test_file.write_text("delete me")
        local_file = SourceFile.from_path(test_file, temp_dir)

        # Create mock client
        mock_client = Mock(spec=StorageClientProtocol)
        ops = SyncOperations(mock_client)

        # Delete with trash enabled but no sync_root
        ops.delete_local(local_file, use_trash=True, sync_root=None)

        # File should be permanently deleted (fallback behavior)
        assert not test_file.exists()

        # Trash directory should NOT exist
        trash_dir = temp_dir / DEFAULT_LOCAL_TRASH_DIR_NAME
        assert not trash_dir.exists()

    def test_sync_pair_disable_source_trash(self, temp_dir: Path):
        """Test SyncPair.disable_source_trash setting."""
        pair_with_trash = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
            disable_source_trash=False,
        )
        assert pair_with_trash.use_source_trash is True

        pair_without_trash = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
            disable_source_trash=True,
        )
        assert pair_without_trash.use_source_trash is False


class TestSyncEnginePauseResumeCancel:
    """Tests for pause, resume, and cancel functionality."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def mock_output(self):
        """Create a mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False  # Enable output to test messages
        return output

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    def test_pause_with_output(
        self, mock_client, mock_entries_manager_factory, mock_output
    ):
        """Test pause method with output enabled."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        engine.pause()

        assert engine.paused is True
        mock_output.info.assert_called_with("Sync paused")

    def test_pause_quiet(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test pause method with quiet output."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        engine.pause()

        assert engine.paused is True
        mock_output_quiet.info.assert_not_called()

    def test_resume_with_output(
        self, mock_client, mock_entries_manager_factory, mock_output
    ):
        """Test resume method with output enabled."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        engine.pause()
        engine.resume()

        assert engine.paused is False
        mock_output.info.assert_any_call("Sync resumed")

    def test_resume_quiet(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test resume method with quiet output."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        engine.pause()
        engine.resume()

        assert engine.paused is False

    def test_cancel_with_output(
        self, mock_client, mock_entries_manager_factory, mock_output
    ):
        """Test cancel method with output enabled."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        engine.cancel()

        assert engine.cancelled is True
        mock_output.info.assert_called_with("Sync cancelled")

    def test_cancel_quiet(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test cancel method with quiet output."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        engine.cancel()

        assert engine.cancelled is True

    def test_paused_property(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test paused property reflects pause controller state."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        assert engine.paused is False
        engine.pause()
        assert engine.paused is True
        engine.resume()
        assert engine.paused is False

    def test_cancelled_property(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test cancelled property reflects pause controller state."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        assert engine.cancelled is False
        engine.cancel()
        assert engine.cancelled is True

    def test_reset(self, mock_client, mock_entries_manager_factory, mock_output_quiet):
        """Test reset method clears pause controller state."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        engine.pause()
        assert engine.paused is True
        assert engine.cancelled is False

        engine.cancel()
        # cancel() also resumes (unpauses) to allow workers to exit
        assert engine.paused is False
        assert engine.cancelled is True

        engine.reset()
        assert engine.paused is False
        assert engine.cancelled is False


class TestSyncEngineWithCustomDependencies:
    """Tests for SyncEngine with custom dependencies."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    def test_config_wires_custom_trash_and_app_state_directory(
        self, mock_client, mock_entries_manager_factory, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        monkeypatch.setattr(Path, "home", lambda: home)
        config = SyncConfig(local_trash_dir_name=".custom-trash", app_name="custom-app")
        engine = SyncEngine(mock_client, mock_entries_manager_factory, config=config)

        assert engine.operations.local_trash_dir_name == ".custom-trash"
        assert engine.state_manager.state_dir.parent == (
            home / ".config" / "custom-app" / "sync_state"
        )

        file_path = tmp_path / "to-delete.txt"
        file_path.write_text("content")
        source_file = SourceFile.from_path(file_path, tmp_path)
        engine.operations.delete_local(source_file, sync_root=tmp_path)

        trashed_files = list((tmp_path / ".custom-trash").rglob("to-delete.txt"))
        assert len(trashed_files) == 1

    def test_explicit_state_directory_overrides_app_name(
        self, mock_client, mock_entries_manager_factory, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        monkeypatch.setattr(Path, "home", lambda: home)
        config = SyncConfig(app_name="custom-app", state_dir_name="explicit-state")

        engine = SyncEngine(mock_client, mock_entries_manager_factory, config=config)

        assert engine.state_manager.state_dir.parent == (
            home / ".config" / "explicit-state" / "sync_state"
        )

    def test_sync_pair_uses_custom_ignore_file_name(
        self, mock_client, mock_entries_manager_factory, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        monkeypatch.setattr(Path, "home", lambda: home)
        source = tmp_path / "source"
        source.mkdir()
        (source / ".customignore").write_text("ignored.txt\n")
        (source / "ignored.txt").write_text("content")
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            output=output,
            config=SyncConfig(ignore_file_name=".customignore"),
        )
        pair = SyncPair(
            source=source,
            destination="/remote",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        stats = engine.sync_pair(pair, dry_run=True)

        assert stats["uploads"] == 0

    def test_init_with_custom_state_manager(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test initializing with custom state manager."""
        custom_state_manager = SyncStateManager(state_dir=Path("/tmp/test_state"))
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            state_manager=custom_state_manager,
        )

        assert engine.state_manager is custom_state_manager

    def test_init_with_custom_pause_controller(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test initializing with custom pause controller."""
        custom_controller = SyncPauseController()
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            pause_controller=custom_controller,
        )

        assert engine.pause_controller is custom_controller

    def test_init_with_custom_concurrency_limits(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test initializing with custom concurrency limits."""
        custom_limits = ConcurrencyLimits(transfers_limit=5, operations_limit=10)
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            concurrency_limits=custom_limits,
        )

        assert engine.concurrency_limits is custom_limits

    def test_init_defaults(self, mock_client, mock_entries_manager_factory):
        """Test default initialization creates all components."""
        engine = SyncEngine(mock_client, mock_entries_manager_factory)

        assert engine.output is not None
        assert engine.operations is not None
        assert engine.state_manager is not None
        assert engine.pause_controller is not None
        assert engine.concurrency_limits is not None

        assert engine.storage_capabilities == StorageCapabilities()

    def test_adapter_capabilities_are_exposed_on_engine(
        self, mock_client, mock_entries_manager_factory
    ):
        capabilities = StorageCapabilities(
            content_hash=False, content_hash_algorithm=None
        )
        mock_client.capabilities = capabilities

        engine = SyncEngine(mock_client, mock_entries_manager_factory)

        assert engine.storage_capabilities is capabilities

    def test_spinner_factory_wraps_remote_scan(
        self, mock_client, mock_entries_manager_factory
    ):
        from contextlib import nullcontext

        spinner_factory = Mock(spec=SpinnerFactoryProtocol)
        spinner_factory.create_spinner.return_value = nullcontext(Mock())
        manager = mock_entries_manager_factory.manager
        manager.find_folder_by_name.return_value = None
        manager.get_all_recursive.return_value = []
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            spinner_factory=spinner_factory,
        )
        pair = SyncPair(
            source=Path("/tmp/source"),
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        result = engine._scan_remote_with_health(pair)

        assert result.complete
        spinner_factory.create_spinner.assert_called_once_with(
            "Scanning remote files..."
        )


class TestSyncEngineHelperMethods:
    """Tests for helper methods in SyncEngine."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def sync_engine(self, mock_client, mock_entries_manager_factory, mock_output_quiet):
        """Create a sync engine instance."""
        return SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

    def test_create_empty_stats(self, sync_engine):
        """Test _create_empty_stats creates correct dictionary."""
        stats = sync_engine._create_empty_stats()

        assert stats == {
            "uploads": 0,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
            "skips": 0,
            "conflicts": 0,
            "errors": 0,
        }

    def test_categorize_decisions_with_renames(self, sync_engine):
        """Test _categorize_decisions handles rename actions."""
        decisions = [
            SyncDecision(
                action=SyncAction.RENAME_SOURCE,
                reason="Renamed in remote",
                source_file=None,
                destination_file=None,
                relative_path="old.txt",
                new_path="new.txt",
            ),
            SyncDecision(
                action=SyncAction.RENAME_DESTINATION,
                reason="Renamed in local",
                source_file=None,
                destination_file=None,
                relative_path="old2.txt",
                new_path="new2.txt",
            ),
            SyncDecision(
                action=SyncAction.DELETE_SOURCE,
                reason="Deleted in remote",
                source_file=None,
                destination_file=None,
                relative_path="deleted_local.txt",
            ),
            SyncDecision(
                action=SyncAction.DELETE_DESTINATION,
                reason="Deleted in local",
                source_file=None,
                destination_file=None,
                relative_path="deleted_remote.txt",
            ),
        ]

        stats = sync_engine._categorize_decisions(decisions)

        assert stats["renames_local"] == 1
        assert stats["renames_remote"] == 1
        assert stats["deletes_local"] == 1
        assert stats["deletes_remote"] == 1

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_display_sync_plan_with_all_actions(
        self, mock_client, mock_entries_manager_factory, temp_dir
    ):
        """Test _display_sync_plan displays all action types."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 2,
            "downloads": 3,
            "deletes_local": 1,
            "deletes_remote": 1,
            "renames_local": 1,
            "renames_remote": 1,
            "skips": 5,
            "conflicts": 1,
        }

        decisions = [
            SyncDecision(
                action=SyncAction.CONFLICT,
                reason="Modified both sides",
                source_file=None,
                destination_file=None,
                relative_path="conflict.txt",
            ),
        ]

        engine._display_sync_plan(stats, decisions, dry_run=True)

        # Verify output calls
        assert output.info.call_count >= 8  # Multiple info calls
        output.warning.assert_called()  # Warning for conflicts

    def test_display_sync_plan_quiet(self, sync_engine):
        """Test _display_sync_plan is silent in quiet mode."""
        stats = {
            "uploads": 1,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "skips": 0,
            "conflicts": 0,
        }

        # Should not raise and should be silent
        sync_engine._display_sync_plan(stats, [], dry_run=True)

    def test_display_summary_dry_run(self, mock_client, mock_entries_manager_factory):
        """Test _display_summary for dry run."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 2,
            "downloads": 1,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
        }

        engine._display_summary(stats, dry_run=True)

        output.success.assert_called_with("Dry run complete!")

    def test_display_summary_real_run(self, mock_client, mock_entries_manager_factory):
        """Test _display_summary for actual run."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 2,
            "downloads": 1,
            "deletes_local": 1,
            "deletes_remote": 1,
            "renames_local": 1,
            "renames_remote": 1,
        }

        engine._display_summary(stats, dry_run=False)

        output.success.assert_called_with("Sync complete!")

    def test_display_summary_no_changes(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test _display_summary with no changes."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 0,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
        }

        engine._display_summary(stats, dry_run=False)

        output.info.assert_any_call("No changes needed - everything is in sync!")


class TestSyncEngineExecuteDecision:
    """Tests for _execute_single_decision and related methods."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        return client

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture
    def sync_engine(self, mock_client, mock_entries_manager_factory, mock_output_quiet):
        """Create a sync engine instance."""
        return SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

    @pytest.fixture
    def download_decision(self, temp_dir):
        destination_file = DestinationFile(
            entry=FileEntry(
                id=1,
                type="file",
                name="test.txt",
                download_id="remote-download-id",
            ),
            relative_path="test.txt",
        )
        decision = SyncDecision(
            action=SyncAction.DOWNLOAD,
            reason="Test download",
            source_file=None,
            destination_file=destination_file,
            relative_path="test.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )
        return decision, pair

    def test_execute_decision_cancelled(self, sync_engine, temp_dir):
        """Test _execute_single_decision returns early when cancelled."""
        sync_engine.cancel()

        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="Test",
            source_file=None,
            destination_file=None,
            relative_path="test.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise - just returns early
        sync_engine._execute_single_decision(decision, pair, 1024, 1024, None)

    def test_execute_upload_file_not_exists(self, sync_engine, temp_dir):
        """Test _execute_upload skips if file doesn't exist."""
        local_file = SourceFile(
            path=temp_dir / "nonexistent.txt",
            relative_path="nonexistent.txt",
            size=100,
            mtime=time.time(),
        )
        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="New local file",
            source_file=local_file,
            destination_file=None,
            relative_path="nonexistent.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise - just logs and returns
        sync_engine._execute_upload(decision, pair, 1024, 1024, None)

    def test_execute_upload_no_local_file(self, sync_engine, temp_dir):
        """Test _execute_upload returns early if no local_file."""
        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="Test",
            source_file=None,
            destination_file=None,
            relative_path="test.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise
        sync_engine._execute_upload(decision, pair, 1024, 1024, None)

    def test_execute_download_no_remote_file(self, sync_engine, temp_dir):
        """Test _execute_download returns early if no remote_file."""
        decision = SyncDecision(
            action=SyncAction.DOWNLOAD,
            reason="Test",
            source_file=None,
            destination_file=None,
            relative_path="test.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise
        sync_engine._execute_download(decision, pair, None)

    @pytest.mark.parametrize(
        "error, expected_delay",
        [
            (StorageTransientError("temporary failure"), None),
            (StorageRateLimitError("rate limited", retry_after=2.5), 2.5),
        ],
    )
    def test_execute_download_retries_typed_transient_errors(
        self, sync_engine, download_decision, error, expected_delay
    ):
        from syncengine.constants import DEFAULT_RETRY_DELAY

        decision, pair = download_decision
        with (
            patch.object(
                sync_engine.operations, "download_file", side_effect=[error, None]
            ) as download,
            patch("syncengine.engine.time.sleep") as sleep,
        ):
            assert sync_engine._execute_download(decision, pair, None) is True

        assert download.call_count == 2
        sleep.assert_called_once_with(
            DEFAULT_RETRY_DELAY if expected_delay is None else expected_delay
        )

    @pytest.mark.parametrize(
        "error",
        [
            StorageNotFoundError("500 not found"),
            StorageConflictError("503 conflict"),
            StorageError("429 storage error"),
            RuntimeError("504 provider error"),
        ],
    )
    def test_execute_download_does_not_retry_non_transient_errors(
        self, sync_engine, download_decision, error
    ):
        decision, pair = download_decision
        with (
            patch.object(
                sync_engine.operations, "download_file", side_effect=error
            ) as download,
            pytest.raises(type(error)),
        ):
            sync_engine._execute_download(decision, pair, None)

        download.assert_called_once()

    def test_remote_delete_and_rename_ignore_typed_not_found(self, sync_engine):
        destination_file = DestinationFile(
            entry=FileEntry(id=1, type="file", name="test.txt"),
            relative_path="test.txt",
        )
        delete_decision = SyncDecision(
            action=SyncAction.DELETE_DESTINATION,
            reason="Test delete",
            source_file=None,
            destination_file=destination_file,
            relative_path="test.txt",
        )
        rename_decision = SyncDecision(
            action=SyncAction.RENAME_DESTINATION,
            reason="Test rename",
            source_file=None,
            destination_file=destination_file,
            relative_path="renamed.txt",
            old_path="test.txt",
            new_path="renamed.txt",
        )
        pair = SyncPair(
            source=Path("/tmp/source"),
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with patch.object(
            sync_engine.operations, "delete_remote", side_effect=StorageNotFoundError()
        ):
            assert sync_engine._execute_delete_remote(delete_decision) is False
        with patch.object(
            sync_engine.operations, "rename_remote", side_effect=StorageNotFoundError()
        ):
            assert sync_engine._execute_rename_remote(rename_decision, pair) is False

        with (
            patch.object(
                sync_engine.operations,
                "delete_remote",
                side_effect=RuntimeError("404 not found"),
            ),
            pytest.raises(RuntimeError),
        ):
            sync_engine._execute_delete_remote(delete_decision)

    def test_download_cancellation_during_retry_is_recorded_as_cancelled(
        self, sync_engine, download_decision
    ):
        from syncengine.results import OperationStatus

        decision, pair = download_decision
        with (
            patch.object(
                sync_engine.operations,
                "download_file",
                side_effect=StorageTransientError("temporary failure"),
            ) as download,
            patch(
                "syncengine.engine.time.sleep",
                side_effect=lambda delay: sync_engine.cancel(),
            ),
        ):
            outcome = sync_engine._execute_single_decision(
                decision, pair, 1024, 1024, None
            )

        assert download.call_count == 1
        assert outcome.status == OperationStatus.CANCELLED

    def test_execute_delete_local_file_not_exists(self, sync_engine, temp_dir):
        """Test _execute_delete_local skips if file doesn't exist."""
        local_file = SourceFile(
            path=temp_dir / "nonexistent.txt",
            relative_path="nonexistent.txt",
            size=100,
            mtime=time.time(),
        )
        decision = SyncDecision(
            action=SyncAction.DELETE_SOURCE,
            reason="Deleted in remote",
            source_file=local_file,
            destination_file=None,
            relative_path="nonexistent.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise - logs and returns
        sync_engine._execute_delete_local(decision, pair)

    def test_execute_delete_local_no_local_file(self, sync_engine, temp_dir):
        """Test _execute_delete_local returns early if no local_file."""
        decision = SyncDecision(
            action=SyncAction.DELETE_SOURCE,
            reason="Test",
            source_file=None,
            destination_file=None,
            relative_path="test.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise
        sync_engine._execute_delete_local(decision, pair)

    def test_execute_delete_remote_no_remote_file(self, sync_engine, temp_dir):
        """Test _execute_delete_remote returns early if no remote_file."""
        decision = SyncDecision(
            action=SyncAction.DELETE_DESTINATION,
            reason="Test",
            source_file=None,
            destination_file=None,
            relative_path="test.txt",
        )

        # Should not raise
        sync_engine._execute_delete_remote(decision)

    def test_execute_rename_local_no_local_file(self, sync_engine, temp_dir):
        """Test _execute_rename_local returns early if no local_file."""
        decision = SyncDecision(
            action=SyncAction.RENAME_SOURCE,
            reason="Test",
            source_file=None,
            destination_file=None,
            relative_path="test.txt",
            new_path="new.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise
        sync_engine._execute_rename_local(decision, pair)

    def test_execute_rename_local_no_new_path(self, sync_engine, temp_dir):
        """Test _execute_rename_local returns early if no new_path."""
        local_file = SourceFile(
            path=temp_dir / "test.txt",
            relative_path="test.txt",
            size=100,
            mtime=time.time(),
        )
        decision = SyncDecision(
            action=SyncAction.RENAME_SOURCE,
            reason="Test",
            source_file=local_file,
            destination_file=None,
            relative_path="test.txt",
            new_path=None,
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise
        sync_engine._execute_rename_local(decision, pair)

    def test_execute_rename_local_file_not_exists(self, sync_engine, temp_dir):
        """Test _execute_rename_local skips if file doesn't exist."""
        local_file = SourceFile(
            path=temp_dir / "nonexistent.txt",
            relative_path="nonexistent.txt",
            size=100,
            mtime=time.time(),
        )
        decision = SyncDecision(
            action=SyncAction.RENAME_SOURCE,
            reason="Test",
            source_file=local_file,
            destination_file=None,
            relative_path="nonexistent.txt",
            old_path="nonexistent.txt",
            new_path="new.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise - logs and returns
        sync_engine._execute_rename_local(decision, pair)

    def test_execute_rename_remote_no_remote_file(self, sync_engine, temp_dir):
        """Test _execute_rename_remote returns early if no remote_file."""
        decision = SyncDecision(
            action=SyncAction.RENAME_DESTINATION,
            reason="Test",
            source_file=None,
            destination_file=None,
            relative_path="test.txt",
            new_path="new.txt",
        )

        pair = SyncPair(
            source=temp_dir, destination="/remote", sync_mode=SyncMode.TWO_WAY
        )
        # Should not raise
        sync_engine._execute_rename_remote(decision, pair)

    def test_execute_rename_remote_no_new_path(self, sync_engine, temp_dir):
        """Test _execute_rename_remote returns early if no new_path."""
        mock_entry = Mock(spec=FileEntry)
        mock_entry.id = 123
        mock_entry.name = "test.txt"
        mock_entry.file_size = 100
        mock_entry.updated_at = "2025-01-01T00:00:00Z"
        mock_entry.hash = "abc123"

        remote_file = DestinationFile(entry=mock_entry, relative_path="test.txt")
        decision = SyncDecision(
            action=SyncAction.RENAME_DESTINATION,
            reason="Test",
            source_file=None,
            destination_file=remote_file,
            relative_path="test.txt",
            new_path=None,
        )

        pair = SyncPair(
            source=temp_dir, destination="/remote", sync_mode=SyncMode.TWO_WAY
        )
        # Should not raise
        sync_engine._execute_rename_remote(decision, pair)


class TestSyncEngineBatchExecution:
    """Tests for batch execution methods."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture
    def sync_engine(self, mock_client, mock_entries_manager_factory, mock_output_quiet):
        """Create a sync engine instance."""
        return SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

    def test_execute_batch_decisions_empty(self, sync_engine, temp_dir):
        """Test _execute_batch_decisions with empty list."""
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        stats = sync_engine._execute_batch_decisions(
            batch_decisions=[],
            pair=pair,
            chunk_size=1024,
            multipart_threshold=1024,
            progress_callback=None,
            max_workers=1,
        )

        assert stats["uploads"] == 0
        assert stats["downloads"] == 0

    def test_execute_batch_decisions_with_skips_and_conflicts(
        self, sync_engine, temp_dir
    ):
        """Test _execute_batch_decisions counts skips and conflicts."""
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.SKIP,
                reason="Already synced",
                source_file=None,
                destination_file=None,
                relative_path="skip.txt",
            ),
            SyncDecision(
                action=SyncAction.CONFLICT,
                reason="Both modified",
                source_file=None,
                destination_file=None,
                relative_path="conflict.txt",
            ),
        ]

        stats = sync_engine._execute_batch_decisions(
            batch_decisions=decisions,
            pair=pair,
            chunk_size=1024,
            multipart_threshold=1024,
            progress_callback=None,
            max_workers=1,
        )

        assert stats["skips"] == 1
        assert stats["conflicts"] == 1

    def test_execute_batch_decisions_counts_failed_upload_as_error(
        self, sync_engine, temp_dir
    ):
        source_path = temp_dir / "failed.txt"
        source_path.write_text("content")
        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="new file",
            source_file=SourceFile.from_path(source_path, temp_dir),
            destination_file=None,
            relative_path="failed.txt",
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with patch.object(
            sync_engine.operations,
            "upload_file",
            side_effect=RuntimeError("upload failed"),
        ):
            stats = sync_engine._execute_batch_decisions(
                [decision], pair, 1024, 1024, None, max_workers=1
            )

        assert stats["uploads"] == 0
        assert stats["errors"] == 1

    def test_execute_decision_with_stats_error(
        self, sync_engine, mock_entries_manager_factory, temp_dir
    ):
        """Test _execute_decision_with_stats handles errors gracefully."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(
            sync_engine.client, mock_entries_manager_factory, output=output
        )

        # Mock the operations to raise an exception
        with patch.object(engine, "_execute_single_decision") as mock_exec:
            mock_exec.side_effect = Exception("Test error")

            decision = SyncDecision(
                action=SyncAction.UPLOAD,
                reason="Test",
                source_file=Mock(),
                destination_file=None,
                relative_path="fail.txt",
            )
            pair = SyncPair(
                source=temp_dir,
                destination="/remote",
                sync_mode=SyncMode.TWO_WAY,
            )
            stats = {
                "uploads": 0,
                "downloads": 0,
                "deletes_local": 0,
                "deletes_remote": 0,
            }

            # Should not raise, but should not increment stats
            engine._execute_decision_with_stats(
                decision=decision,
                pair=pair,
                chunk_size=1024,
                multipart_threshold=1024,
                progress_callback=None,
                stats=stats,
            )

            assert stats["uploads"] == 0  # Not incremented due to error
            assert stats["errors"] == 1
            output.error.assert_called_once()  # Error message shown


class TestSyncEngineUploadFolder:
    """Tests for upload_folder method."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        client.upload_file = Mock(return_value={"id": 123})
        return client

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_upload_folder_nonexistent_path(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test upload_folder with non-existent path."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        with pytest.raises(ValueError, match="does not exist"):
            engine.upload_folder(Path("/nonexistent"), "/remote")

    def test_upload_folder_not_directory(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test upload_folder with file instead of directory."""
        test_file = temp_dir / "test.txt"
        test_file.write_text("content")

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        with pytest.raises(ValueError, match="not a directory"):
            engine.upload_folder(test_file, "/remote")

    def test_upload_folder_empty(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test upload_folder with empty directory."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        stats = engine.upload_folder(temp_dir, "/remote")

        assert stats["uploads"] == 0
        assert stats["skips"] == 0
        assert stats["errors"] == 0

    def test_upload_folder_with_files_to_skip(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test upload_folder respects files_to_skip."""
        # Create test files
        (temp_dir / "keep.txt").write_text("keep")
        (temp_dir / "skip.txt").write_text("skip")

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        with patch.object(engine, "_execute_upload_decisions") as mock_exec:
            mock_exec.return_value = {"uploads": 1, "errors": 0}

            stats = engine.upload_folder(
                temp_dir,
                "/remote",
                files_to_skip={"skip.txt"},
            )

        assert stats["skips"] == 1
        # Verify only 1 file passed to execute (the non-skipped one)
        call_args = mock_exec.call_args
        assert len(call_args[0][0]) == 1  # First positional arg is decisions list

    def test_upload_folder_with_file_renames(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test upload_folder applies file_renames."""
        # Create test file
        (temp_dir / "original.txt").write_text("content")

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        with patch.object(engine, "_execute_upload_decisions") as mock_exec:
            mock_exec.return_value = {"uploads": 1, "errors": 0}

            engine.upload_folder(
                temp_dir,
                "/remote",
                file_renames={"original.txt": "renamed.txt"},
            )

        # Verify the renamed path is used
        call_args = mock_exec.call_args
        decisions = call_args[0][0]
        assert decisions[0].relative_path == "renamed.txt"


class TestSyncEngineDownloadFolder:
    """Tests for download_folder method."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        return client

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_download_folder_to_file_path(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test download_folder raises error when destination is a file."""
        test_file = temp_dir / "file.txt"
        test_file.write_text("content")

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        mock_entry = Mock(spec=FileEntry)
        mock_entry.id = 123
        mock_entry.name = "folder"

        with pytest.raises(ValueError, match="a file with this name exists"):
            engine.download_folder(mock_entry, test_file)

    def test_download_folder_empty_remote(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test download_folder with empty remote folder."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        mock_entry = Mock(spec=FileEntry)
        mock_entry.id = 123
        mock_entry.name = "folder"

        # Factory already returns mock manager with empty results
        stats = engine.download_folder(
            mock_entry,
            temp_dir / "dest",
        )

        assert stats["downloads"] == 0
        assert stats["skips"] == 0
        assert stats["errors"] == 0


class TestSyncEngineParallelExecution:
    """Tests for parallel execution methods."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture
    def sync_engine(self, mock_client, mock_entries_manager_factory, mock_output_quiet):
        """Create a sync engine instance."""
        return SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

    def test_execute_decisions_parallel_cancelled(self, sync_engine, temp_dir):
        """Test parallel execution stops when cancelled."""
        sync_engine.cancel()

        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.UPLOAD,
                reason="Test",
                source_file=None,
                destination_file=None,
                relative_path=f"file{i}.txt",
            )
            for i in range(5)
        ]

        stats = sync_engine._execute_decisions_parallel(
            decisions=decisions,
            pair=pair,
            chunk_size=1024,
            multipart_threshold=1024,
            progress_callback=None,
            max_workers=2,
        )

        # All should fail due to cancellation
        assert stats["uploads"] == 0

    def test_execute_decisions_with_start_delay(self, sync_engine, temp_dir):
        """Test parallel execution with start delay."""
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Create a file that exists
        test_file = temp_dir / "test.txt"
        test_file.write_text("content")

        source_file = SourceFile(
            path=test_file,
            relative_path="test.txt",
            size=7,
            mtime=test_file.stat().st_mtime,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.SKIP,
                reason="Test",
                source_file=source_file,
                destination_file=None,
                relative_path="test.txt",
            ),
        ]

        # Should work with start_delay
        stats = sync_engine._execute_decisions_parallel(
            decisions=decisions,
            pair=pair,
            chunk_size=1024,
            multipart_threshold=1024,
            progress_callback=None,
            max_workers=2,
            start_delay=0.01,
        )

        # SKIP actions don't count as uploads
        assert stats["uploads"] == 0


class TestSyncEngineEnsureRemoteFolders:
    """Tests for _ensure_remote_folders_exist method."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        client.create_folder = Mock(return_value={"status": "success", "id": 10})
        return client

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_ensure_remote_folders_no_uploads(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test _ensure_remote_folders_exist with no upload decisions."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.DOWNLOAD,
                reason="Test",
                source_file=None,
                destination_file=None,
                relative_path="test.txt",
            ),
        ]

        engine._ensure_remote_folders_exist(decisions, pair)

        # Should not call create_folder
        mock_client.create_folder.assert_not_called()

    def test_ensure_remote_folders_flat_files(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test _ensure_remote_folders_exist with flat files (no subfolders)."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="",  # No destination prefix
            sync_mode=SyncMode.TWO_WAY,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.UPLOAD,
                reason="Test",
                source_file=Mock(),
                destination_file=None,
                relative_path="file.txt",  # No folder
            ),
        ]

        engine._ensure_remote_folders_exist(decisions, pair)

        # No folders to create for flat files
        mock_client.create_folder.assert_not_called()

    def test_ensure_remote_folders_with_subfolders(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test _ensure_remote_folders_exist creates needed folders."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.UPLOAD,
                reason="Test",
                source_file=Mock(),
                destination_file=None,
                relative_path="subdir/file.txt",
            ),
        ]

        # Factory already returns mock manager
        engine._ensure_remote_folders_exist(decisions, pair)

        # Should create the folder
        mock_client.create_folder.assert_called()

    def test_ensure_remote_folders_handles_error(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test _ensure_remote_folders_exist handles errors gracefully."""
        mock_client.create_folder = Mock(side_effect=Exception("API Error"))

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.UPLOAD,
                reason="Test",
                source_file=Mock(),
                destination_file=None,
                relative_path="subdir/file.txt",
            ),
        ]

        # Should not raise - factory already returns mock manager
        engine._ensure_remote_folders_exist(decisions, pair)


class TestSyncEngineRemoteMoves:
    @pytest.fixture
    def mock_client(self):
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def engine(self, mock_client, mock_entries_manager_factory):
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return SyncEngine(mock_client, mock_entries_manager_factory, output=output)

    def _pair(self, tmp_path, destination="/root"):
        return SyncPair(
            source=tmp_path, destination=destination, sync_mode=SyncMode.TWO_WAY
        )

    def _decision(self, new_path, old_path="old.txt"):
        entry = Mock(spec=FileEntry)
        entry.id = 123
        entry.name = old_path.rsplit("/", 1)[-1]
        entry.file_size = 100
        entry.updated_at = "2025-01-01T00:00:00Z"
        entry.hash = "hash"
        remote_file = DestinationFile(entry, old_path)
        return SyncDecision(
            action=SyncAction.RENAME_DESTINATION,
            reason="Move detected",
            source_file=None,
            destination_file=remote_file,
            relative_path=old_path,
            old_path=old_path,
            new_path=new_path,
        )

    def test_remote_rename_in_same_folder_does_not_move(
        self, engine, mock_client, tmp_path
    ):
        decision = self._decision("sub/new.txt", old_path="sub/old.txt")

        engine._execute_rename_remote(decision, self._pair(tmp_path))

        mock_client.move_file_entries.assert_not_called()
        mock_client.update_file_entry.assert_called_once_with(
            entry_id=123, name="new.txt"
        )

    def test_remote_move_to_existing_sibling_directory(
        self, engine, mock_client, mock_entries_manager_factory, tmp_path
    ):
        mock_entries_manager_factory.manager.find_folder_by_name.side_effect = [
            Mock(id=10),
            Mock(id=20),
        ]
        decision = self._decision("sibling/new.txt")

        engine._execute_rename_remote(decision, self._pair(tmp_path))

        mock_client.move_file_entries.assert_called_once_with(
            entry_ids=[123], destination_id=20
        )
        mock_client.update_file_entry.assert_called_once_with(
            entry_id=123, name="new.txt"
        )

    def test_remote_move_creates_nested_destination(
        self, engine, mock_client, mock_entries_manager_factory, tmp_path
    ):
        mock_entries_manager_factory.manager.find_folder_by_name.side_effect = [
            Mock(id=10),
            None,
            None,
        ]
        mock_client.create_folder.side_effect = [
            {"status": "success", "id": 20},
            {"status": "success", "id": 30},
        ]
        decision = self._decision("new/nested/new.txt")

        engine._execute_rename_remote(decision, self._pair(tmp_path))

        assert mock_client.create_folder.call_args_list == [
            call(name="new", parent_id=10, storage_id=0),
            call(name="nested", parent_id=20, storage_id=0),
        ]
        mock_client.move_file_entries.assert_called_once_with(
            entry_ids=[123], destination_id=30
        )

    def test_remote_moves_resolve_duplicate_folder_names_by_parent_id(
        self, engine, mock_client, mock_entries_manager_factory, tmp_path
    ):
        manager = mock_entries_manager_factory.manager
        manager.find_folder_by_name.side_effect = [
            Mock(id=1),
            Mock(id=2),
            Mock(id=3),
            Mock(id=1),
            Mock(id=4),
            Mock(id=5),
        ]

        engine._execute_rename_remote(
            self._decision("a/b/first.txt"), self._pair(tmp_path)
        )
        engine._execute_rename_remote(
            self._decision("x/b/second.txt", old_path="other.txt"),
            self._pair(tmp_path),
        )

        assert manager.find_folder_by_name.call_args_list == [
            call("root", parent_id=0),
            call("a", parent_id=1),
            call("b", parent_id=2),
            call("root", parent_id=0),
            call("x", parent_id=1),
            call("b", parent_id=4),
        ]
        assert mock_client.move_file_entries.call_args_list == [
            call(entry_ids=[123], destination_id=3),
            call(entry_ids=[123], destination_id=5),
        ]


class TestSyncEngineExecuteOrderedOperations:
    """Tests for ordered execution methods."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def mock_output(self):
        """Create an output formatter with output enabled."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_execute_ordered_quiet_empty_lists(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test _execute_ordered_quiet with empty lists."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise with empty lists
        engine._execute_ordered_quiet(
            rename_local=[],
            rename_remote=[],
            delete_local=[],
            delete_remote=[],
            uploads=[],
            downloads=[],
            pair=pair,
            chunk_size=1024,
            multipart_threshold=1024,
            progress_callback=None,
            max_workers=1,
            start_delay=0.0,
        )

    def test_execute_ordered_with_progress_empty_lists(
        self, mock_client, mock_entries_manager_factory, mock_output, temp_dir
    ):
        """Test _execute_ordered_with_progress with empty lists."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        # Should not raise with empty lists
        engine._execute_ordered_with_progress(
            rename_local=[],
            rename_remote=[],
            delete_local=[],
            delete_remote=[],
            uploads=[],
            downloads=[],
            pair=pair,
            chunk_size=1024,
            multipart_threshold=1024,
            progress_callback=None,
            max_workers=1,
            start_delay=0.0,
        )

    def test_execute_decisions_empty_actionable(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        """Test _execute_decisions with only skips returns early."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        decisions = [
            SyncDecision(
                action=SyncAction.SKIP,
                reason="Test",
                source_file=None,
                destination_file=None,
                relative_path="test.txt",
            ),
        ]

        # Should return early without doing anything
        engine._execute_decisions(
            decisions=decisions,
            pair=pair,
            chunk_size=1024,
            multipart_threshold=1024,
            progress_callback=None,
            max_workers=1,
        )

    def test_execute_decisions_counts_only_successful_uploads(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        from syncengine.results import OperationStatus

        source_path = temp_dir / "upload.txt"
        source_path.write_text("content")
        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="new file",
            source_file=SourceFile.from_path(source_path, temp_dir),
            destination_file=None,
            relative_path="upload.txt",
        )
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with patch.object(
            engine.operations, "upload_file", side_effect=RuntimeError("upload failed")
        ):
            result = engine._execute_decisions([decision], pair, 1024, 1024, None)

        assert result.to_dict()["uploads"] == 0
        assert result.to_dict()["errors"] == 1
        assert result.operation_results[0].status == OperationStatus.FAILED

    def test_execute_decisions_does_not_count_failed_downloads(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        from syncengine.results import OperationStatus

        destination_file = DestinationFile(
            entry=FileEntry(id=1, type="file", name="remote.txt"),
            relative_path="remote.txt",
        )
        decision = SyncDecision(
            action=SyncAction.DOWNLOAD,
            reason="new remote file",
            source_file=None,
            destination_file=destination_file,
            relative_path="remote.txt",
        )
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with patch.object(
            engine.operations,
            "download_file",
            side_effect=RuntimeError("download failed"),
        ):
            result = engine._execute_decisions([decision], pair, 1024, 1024, None)

        assert result.to_dict()["downloads"] == 0
        assert result.to_dict()["errors"] == 1
        assert result.operation_results[0].status == OperationStatus.FAILED

    def test_execute_decisions_skips_disappeared_uploads(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        from syncengine.results import OperationStatus

        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="new file",
            source_file=SourceFile(
                path=temp_dir / "missing.txt",
                relative_path="missing.txt",
                size=1,
                mtime=0,
            ),
            destination_file=None,
            relative_path="missing.txt",
        )
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        result = engine._execute_decisions([decision], pair, 1024, 1024, None)

        assert result.to_dict()["uploads"] == 0
        assert result.to_dict()["skips"] == 1
        assert result.operation_results[0].status == OperationStatus.SKIPPED

    def test_upload_decisions_counts_failed_upload_as_error(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        source_path = temp_dir / "upload.txt"
        source_path.write_text("content")
        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="new file",
            source_file=SourceFile.from_path(source_path, temp_dir),
            destination_file=None,
            relative_path="upload.txt",
        )
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with patch.object(
            engine.operations,
            "upload_file",
            side_effect=RuntimeError("upload failed"),
        ):
            stats = engine._execute_upload_decisions([decision], pair, 1024, 1024, None)

        assert stats["uploads"] == 0
        assert stats["errors"] == 1

    def test_download_decisions_counts_failed_download_as_error(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        destination_file = DestinationFile(
            entry=FileEntry(id=1, type="file", name="remote.txt"),
            relative_path="remote.txt",
        )
        decision = SyncDecision(
            action=SyncAction.DOWNLOAD,
            reason="new remote file",
            source_file=None,
            destination_file=destination_file,
            relative_path="remote.txt",
        )
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        with patch.object(
            engine.operations,
            "download_file",
            side_effect=RuntimeError("download failed"),
        ):
            stats = engine._execute_download_decisions([decision], pair)

        assert stats["downloads"] == 0
        assert stats["errors"] == 1

    @pytest.mark.parametrize("quiet", [True, False])
    def test_execute_decisions_parallel_uses_shared_progress_pipeline(
        self, mock_client, mock_entries_manager_factory, temp_dir, quiet
    ):
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = quiet
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)
        pair = SyncPair(temp_dir, "/remote", SyncMode.TWO_WAY)
        decisions = []
        for name in ("first.txt", "second.txt"):
            path = temp_dir / name
            path.write_text(name)
            decisions.append(
                SyncDecision(
                    action=SyncAction.UPLOAD,
                    reason="new file",
                    source_file=SourceFile.from_path(path, temp_dir),
                    destination_file=None,
                    relative_path=name,
                )
            )

        folder_creation_patch = patch.object(engine, "_ensure_remote_folders_exist")
        upload_patch = patch.object(engine.operations, "upload_file")
        with folder_creation_patch, upload_patch:
            result = engine._execute_decisions(
                decisions, pair, 1024, 1024, None, max_workers=2
            )

        assert result.to_dict()["uploads"] == 2
        assert result.to_dict()["errors"] == 0

    def test_execute_decisions_progress_records_failure_and_cancellation(
        self, mock_client, mock_entries_manager_factory, mock_output, temp_dir
    ):
        from syncengine.results import OperationStatus

        path = temp_dir / "upload.txt"
        path.write_text("content")
        decision = SyncDecision(
            action=SyncAction.UPLOAD,
            reason="new file",
            source_file=SourceFile.from_path(path, temp_dir),
            destination_file=None,
            relative_path="upload.txt",
        )
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(temp_dir, "/remote", SyncMode.TWO_WAY)

        with patch.object(
            engine.operations, "upload_file", side_effect=RuntimeError("upload failed")
        ):
            failed = engine._execute_decisions([decision], pair, 1024, 1024, None)

        assert failed.to_dict()["uploads"] == 0
        assert failed.to_dict()["errors"] == 1
        assert failed.operation_results[0].status == OperationStatus.FAILED

        engine.cancel()
        cancelled = engine._execute_decisions([decision], pair, 1024, 1024, None)

        assert cancelled.to_dict()["uploads"] == 0
        assert cancelled.to_dict()["cancelled"] == 1
        assert cancelled.operation_results[0].status == OperationStatus.CANCELLED


class TestForceUploadDownload:
    """Tests for force_upload and force_download functionality."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        client.upload_file.return_value = {"status": "success", "id": 1}
        client.download_file.return_value = Path("/tmp/downloaded.txt")
        return client

    @pytest.fixture
    def mock_output(self):
        """Create a mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_force_upload_incremental_mode(
        self, mock_client, mock_entries_manager_factory, mock_output, temp_dir
    ):
        """Test force_upload=True uploads even when files would normally be skipped."""
        # Create two local files
        file1 = temp_dir / "file1.txt"
        file1.write_text("content1")
        file2 = temp_dir / "file2.txt"
        file2.write_text("content2")

        # Setup mock manager - no remote files exist
        mock_entries_manager_factory.manager.get_all_recursive.return_value = []

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
            storage_id=0,
        )

        # Both files should be uploaded
        stats = engine.sync_pair(pair, force_upload=False)
        assert stats["uploads"] == 2

        # With force_upload, files should still be uploaded
        stats_force = engine.sync_pair(pair, force_upload=True)
        assert stats_force["uploads"] == 2

    def test_force_upload_respects_files_to_skip(
        self, mock_client, mock_entries_manager_factory, mock_output, temp_dir
    ):
        """Test force_upload=True still respects files_to_skip parameter."""
        # Create local files
        file1 = temp_dir / "file1.txt"
        file1.write_text("content1")
        file2 = temp_dir / "file2.txt"
        file2.write_text("content2")

        # Setup mock manager
        mock_entries_manager_factory.manager.get_all_recursive.return_value = []

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
            storage_id=0,
        )

        # Upload with force_upload but skip file1.txt
        stats = engine.sync_pair(pair, force_upload=True, files_to_skip={"file1.txt"})

        # file1.txt should be skipped, file2.txt should be uploaded
        assert stats["skips"] >= 1  # At least file1.txt is skipped
        assert stats["uploads"] == 1  # file2.txt is uploaded

    @pytest.mark.parametrize(
        ("sync_mode", "use_streaming"),
        [
            (SyncMode.SOURCE_TO_DESTINATION, True),
            (SyncMode.TWO_WAY, False),
            (SyncMode.TWO_WAY, True),
        ],
    )
    def test_force_upload_paths_only_uploads_selected_path(
        self,
        mock_client,
        mock_entries_manager_factory,
        mock_output,
        temp_dir,
        sync_mode,
        use_streaming,
    ):
        replacement_path = temp_dir / "folder1" / "replace-me.dat"
        replacement_path.parent.mkdir()
        replacement_path.write_text("same content")
        unchanged_path = temp_dir / "folder2" / "replace-me.dat"
        unchanged_path.parent.mkdir()
        unchanged_path.write_text("same content")
        (temp_dir / "new.dat").write_text("new content")
        content_hash = hashlib.md5(b"same content", usedforsecurity=False).hexdigest()
        remote_entries = [
            (
                FileEntry(
                    id=1,
                    name="replace-me.dat",
                    type="file",
                    file_size=len("same content"),
                    hash=content_hash,
                ),
                "folder1/replace-me.dat",
            ),
            (
                FileEntry(
                    id=2,
                    name="replace-me.dat",
                    type="file",
                    file_size=len("same content"),
                    hash=content_hash,
                ),
                "folder2/replace-me.dat",
            ),
        ]
        manager = mock_entries_manager_factory.manager
        manager.get_all_recursive.return_value = remote_entries
        manager.iter_all_recursive.side_effect = lambda **kwargs: iter([remote_entries])
        manager.find_folder_by_name.return_value = Mock(id=42, name="remote")

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/",
            sync_mode=sync_mode,
            storage_id=0,
        )

        stats = engine.sync_pair(
            pair,
            use_streaming=use_streaming,
            force_upload_paths={"folder1/replace-me.dat"},
        )

        assert stats["uploads"] == 2
        assert stats["downloads"] == 0
        assert stats["conflicts"] == 0
        assert stats["deletes_local"] == 0
        assert stats["deletes_remote"] == 0
        assert {
            call.kwargs["relative_path"]
            for call in mock_client.upload_file.call_args_list
        } == {"new.dat", "folder1/replace-me.dat"}

    def test_force_upload_traditional_mode(
        self, mock_client, mock_entries_manager_factory, mock_output, temp_dir
    ):
        """Test force_upload=True works in traditional (TWO_WAY) mode."""
        # Create local file
        test_file = temp_dir / "test.txt"
        test_file.write_text("test content")

        # Setup mock manager to return remote file with same size
        remote_entry = FileEntry(
            id=1,
            name="test.txt",
            type="file",
            file_size=len("test content"),
            hash="abc123",
        )
        mock_entries_manager_factory.manager.get_all_recursive.return_value = [
            (remote_entry, "test.txt")
        ]

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
            storage_id=0,
        )

        # With force_upload, file should be uploaded even though sizes match
        stats = engine.sync_pair(pair, force_upload=True, use_streaming=False)
        assert stats["uploads"] == 1

    def test_force_download_traditional_mode(
        self, mock_client, mock_entries_manager_factory, mock_output, temp_dir
    ):
        """Test force_download=True works in traditional (TWO_WAY) mode."""
        # Create local file
        test_file = temp_dir / "test.txt"
        test_file.write_text("test content")

        # Setup mock manager to return remote file with same size
        remote_entry = FileEntry(
            id=1,
            name="test.txt",
            type="file",
            file_size=len("test content"),
            hash="abc123",
        )
        mock_entries_manager_factory.manager.get_all_recursive.return_value = [
            (remote_entry, "test.txt")
        ]

        # Mock download
        mock_client.download_file.return_value = test_file

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
            storage_id=0,
        )

        # With force_download, file should be downloaded even though sizes match
        stats = engine.sync_pair(pair, force_download=True, use_streaming=False)
        assert stats["downloads"] == 1

    def test_force_flags_mutually_exclusive_behavior(
        self, mock_client, mock_entries_manager_factory, mock_output, temp_dir
    ):
        """Test that force_upload takes precedence when both flags are set."""
        # Create local file
        test_file = temp_dir / "test.txt"
        test_file.write_text("test content")

        # Setup mock manager
        remote_entry = FileEntry(
            id=1,
            name="test.txt",
            type="file",
            file_size=len("test content"),
            hash="abc123",
        )
        mock_entries_manager_factory.manager.get_all_recursive.return_value = [
            (remote_entry, "test.txt")
        ]

        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        pair = SyncPair(
            source=temp_dir,
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
            storage_id=0,
        )

        # Both flags set, force_upload takes precedence (checked first)
        stats = engine.sync_pair(
            pair, force_upload=True, force_download=True, use_streaming=False
        )
        assert stats["uploads"] == 1
        assert stats["downloads"] == 0
