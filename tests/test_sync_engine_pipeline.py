"""Tests for parallel and ordered execution pipelines."""

import tempfile
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from syncengine.comparator import SyncAction, SyncDecision
from syncengine.engine import SyncEngine
from syncengine.models import FileEntry
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.protocols import OutputHandlerProtocol, StorageClientProtocol
from syncengine.scanner import DestinationFile, SourceFile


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

    def test_ensure_remote_folders_surfaces_provider_errors(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet, temp_dir
    ):
        mock_client.create_folder = Mock(side_effect=RuntimeError("API Error"))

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

        with pytest.raises(RuntimeError, match="API Error"):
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
