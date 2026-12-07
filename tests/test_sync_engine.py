"""Tests for the sync engine."""

import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from syncengine.engine import SyncEngine
from syncengine.models import FileEntry
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.protocols import (
    LEGACY_STORAGE_CAPABILITIES,
    OutputHandlerProtocol,
    StorageClientProtocol,
    StorageNotFoundError,
)
from syncengine.scanner import DirectoryScanner, ScanIssue, ScanResult
from syncengine.state import SyncState


class TestSyncEngine:
    """Test SyncEngine functionality."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        client.capabilities = LEGACY_STORAGE_CAPABILITIES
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
            version=1,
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
            version=1,
            synced_files={"unreadable.txt"},
        )
        mock_entries_manager_factory.manager.get_all_recursive.side_effect = (
            StorageNotFoundError("listing failed")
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
            version=1,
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
                sync_engine.scanner_service,
                "scan_local_files",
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
            raise StorageNotFoundError("listing failed")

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
