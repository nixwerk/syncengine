"""Tests for folder-oriented engine operations."""

import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from syncengine.engine import SyncEngine
from syncengine.models import FileEntry
from syncengine.protocols import OutputHandlerProtocol, StorageClientProtocol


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
