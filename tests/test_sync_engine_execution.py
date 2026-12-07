"""Tests for decision and batch execution behavior."""

import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from syncengine.comparator import SyncAction, SyncDecision
from syncengine.engine import SyncEngine
from syncengine.models import FileEntry
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.protocols import (
    OutputHandlerProtocol,
    StorageClientProtocol,
    StorageConflictError,
    StorageError,
    StorageNotFoundError,
    StorageRateLimitError,
    StorageTransientError,
)
from syncengine.scanner import DestinationFile, SourceFile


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
            patch("syncengine.retry.time.sleep") as sleep,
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
                "syncengine.retry.time.sleep",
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
