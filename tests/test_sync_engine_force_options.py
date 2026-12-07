"""Tests for force-upload and force-download options."""

import hashlib
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from syncengine.engine import SyncEngine
from syncengine.models import FileEntry
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.protocols import (
    LEGACY_STORAGE_CAPABILITIES,
    OutputHandlerProtocol,
    StorageClientProtocol,
)


class TestForceUploadDownload:
    """Tests for force_upload and force_download functionality."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        client = Mock(spec=StorageClientProtocol)
        client.capabilities = LEGACY_STORAGE_CAPABILITIES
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
