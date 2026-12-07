"""Unit tests for sync pairs."""

from pathlib import Path

import pytest

from syncengine.modes import SyncMode
from syncengine.pair import SyncPair


class TestSyncPair:
    """Tests for SyncPair class."""

    def test_create_sync_pair(self):
        """Test creating a basic sync pair."""
        pair = SyncPair(
            source=Path("/home/user/Documents"),
            destination="/Documents",
            sync_mode=SyncMode.TWO_WAY,
        )

        assert pair.source == Path("/home/user/Documents")
        assert (
            pair.destination == "Documents"
        )  # Normalized without leading/trailing slashes
        assert pair.sync_mode == SyncMode.TWO_WAY
        assert pair.alias is None
        assert pair.storage_id == 0

    def test_sync_pair_with_options(self):
        """Test creating sync pair with all options."""
        pair = SyncPair(
            source=Path("/home/user/Documents"),
            destination="/Documents",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
            alias="documents",
            disable_source_trash=True,
            ignore=["*.log", "*.tmp"],
            exclude_dot_files=True,
            storage_id=5,
        )

        assert pair.alias == "documents"
        assert pair.disable_source_trash is True
        assert pair.ignore == ["*.log", "*.tmp"]
        assert pair.exclude_dot_files is True
        assert pair.storage_id == 5

    def test_constructor_rejects_mismatched_input_types(self):
        with pytest.raises(TypeError, match="source must be a Path"):
            SyncPair(
                source="/home/user/Documents",
                destination="/Documents",
                sync_mode=SyncMode.TWO_WAY,
            )

        with pytest.raises(TypeError, match="destination must be a string"):
            SyncPair(
                source=Path("/home/user/Documents"),
                destination=Path("/Documents"),
                sync_mode=SyncMode.TWO_WAY,
            )

        with pytest.raises(TypeError, match="sync_mode must be a SyncMode"):
            SyncPair(
                source=Path("/home/user/Documents"),
                destination="/Documents",
                sync_mode="twoWay",
            )

    def test_from_dict(self):
        """Test creating sync pair from dictionary."""
        data = {
            "source": "/home/user/Documents",
            "destination": "/Documents",
            "syncMode": "twoWay",
            "alias": "documents",
            "disableSourceTrash": True,
            "ignore": ["*.log"],
            "excludeDotFiles": True,
            "storageId": 5,
        }

        pair = SyncPair.from_dict(data)

        assert pair.source == Path("/home/user/Documents")
        assert pair.destination == "Documents"
        assert pair.sync_mode == SyncMode.TWO_WAY
        assert pair.alias == "documents"
        assert pair.disable_source_trash is True
        assert pair.ignore == ["*.log"]
        assert pair.exclude_dot_files is True
        assert pair.storage_id == 5

    def test_from_dict_minimal(self):
        """Test creating sync pair from dictionary with minimal fields."""
        data = {
            "source": "/home/user/Documents",
            "destination": "/Documents",
            "syncMode": "twoWay",
        }

        pair = SyncPair.from_dict(data)

        assert pair.source == Path("/home/user/Documents")
        assert pair.destination == "Documents"
        assert pair.sync_mode == SyncMode.TWO_WAY
        assert pair.alias is None
        assert pair.disable_source_trash is False
        assert pair.ignore == []
        assert pair.exclude_dot_files is False
        assert pair.storage_id == 0

    @pytest.mark.parametrize(
        "override",
        [
            {"alias": 1},
            {"disableSourceTrash": "true"},
            {"ignore": "*.tmp"},
            {"ignore": [1]},
            {"excludeDotFiles": 1},
            {"storageId": "5"},
            {"parentId": "7"},
        ],
    )
    def test_from_dict_rejects_invalid_optional_field_types(self, override):
        data = {
            "source": "/home/user/Documents",
            "destination": "/Documents",
            "syncMode": "twoWay",
        }
        data.update(override)

        with pytest.raises(TypeError):
            SyncPair.from_dict(data)

    def test_from_dict_missing_required_field(self):
        """Test that missing required fields raise ValueError."""
        data = {
            "source": "/home/user/Documents",
            # Missing destination and syncMode
        }

        with pytest.raises(ValueError, match="Missing required fields"):
            SyncPair.from_dict(data)

    def test_to_dict(self):
        """Test converting sync pair to dictionary."""
        pair = SyncPair(
            source=Path("/home/user/Documents"),
            destination="/Documents",
            sync_mode=SyncMode.TWO_WAY,
            alias="documents",
            disable_source_trash=True,
            ignore=["*.log"],
            exclude_dot_files=True,
            storage_id=5,
        )

        data = pair.to_dict()

        assert data == {
            "source": "/home/user/Documents",
            "destination": "Documents",
            "syncMode": "twoWay",
            "alias": "documents",
            "disableSourceTrash": True,
            "ignore": ["*.log"],
            "excludeDotFiles": True,
            "storageId": 5,
            "parentId": None,
        }

    def test_str_representation(self):
        """Test string representation."""
        pair = SyncPair(
            source=Path("/home/user/docs"),
            destination="/Documents",
            sync_mode=SyncMode.TWO_WAY,
        )

        assert "twoWay" in str(pair)
        assert "/home/user/docs" in str(pair)
        assert "Documents" in str(pair)

    def test_str_representation_with_alias(self):
        """Test string representation with alias."""
        pair = SyncPair(
            source=Path("/home/user/docs"),
            destination="/Documents",
            sync_mode=SyncMode.TWO_WAY,
            alias="documents",
        )

        result = str(pair)
        assert "documents" in result

    def test_repr(self):
        """Test repr representation."""
        pair = SyncPair(
            source=Path("/home/user/docs"),
            destination="/Documents",
            sync_mode=SyncMode.TWO_WAY,
        )

        result = repr(pair)
        assert "SyncPair" in result
        assert "source=" in result
        assert "destination=" in result
        assert "sync_mode=" in result


class TestSyncPairRootDestination:
    """Tests for syncing to destination root with destination='/'.

    When destination is set to '/' (root), files should sync directly to
    the destination root without creating a wrapper folder. For example:
    - source/subdir/file.txt -> /subdir/file.txt (NOT /source/subdir/file.txt)

    This is important for cross-platform compatibility, especially on Windows
    where path handling differs.
    """

    def test_destination_slash_normalized_to_empty_string(self):
        """Test that destination='/' is normalized to empty string."""
        pair = SyncPair(
            source=Path("/home/user/my_folder"),
            destination="/",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        # "/" should be normalized to "" (empty string means root)
        assert pair.destination == ""

    def test_destination_slash_from_dict(self):
        """Test that destination='/' from dict config is normalized correctly."""
        data = {
            "source": "/home/user/my_folder",
            "destination": "/",
            "syncMode": "sourceToDestination",
        }

        pair = SyncPair.from_dict(data)

        assert pair.destination == ""

    def test_destination_empty_string_stays_empty(self):
        """Test that destination='' stays as empty string."""
        pair = SyncPair(
            source=Path("/home/user/my_folder"),
            destination="",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        assert pair.destination == ""

    def test_destination_slash_with_windows_style_source_path(self):
        """Test destination='/' with Windows-style source path (forward slashes).

        On Windows, paths like C:/Users/test/sync should work correctly
        with destination='/'.
        """
        # Using forward slashes which work on all platforms
        pair = SyncPair(
            source=Path("C:/Users/test/sync"),
            destination="/",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        assert pair.destination == ""
        # source.name should give the folder name
        assert pair.source.name == "sync"

    def test_destination_slash_to_dict_preserves_empty(self):
        """Test that to_dict preserves empty destination (root)."""
        pair = SyncPair(
            source=Path("/home/user/my_folder"),
            destination="/",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        data = pair.to_dict()

        # Empty string in dict represents root
        assert data["destination"] == ""

    def test_syncing_to_root_detection(self):
        """Test that syncing_to_root can be detected from empty destination."""
        pair = SyncPair(
            source=Path("/home/user/my_folder"),
            destination="/",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        # This is how the engine detects root syncing
        syncing_to_root = not pair.destination or pair.destination == "/"
        assert syncing_to_root is True

    def test_non_root_destination_not_detected_as_root(self):
        """Test that non-root destination paths are not detected as root."""
        pair = SyncPair(
            source=Path("/home/user/my_folder"),
            destination="/some/folder",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        # After normalization, destination should be "some/folder"
        assert pair.destination == "some/folder"

        # This should NOT be detected as root
        syncing_to_root = not pair.destination or pair.destination == "/"
        assert syncing_to_root is False

    def test_destination_path_construction_for_root(self):
        """Test that file paths are constructed correctly when syncing to root.

        When destination is '/' (empty after normalization), the full destination path
        should be just the relative path without any prefix.
        """
        pair = SyncPair(
            source=Path("/home/user/my_folder"),
            destination="/",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        # Simulate how engine constructs paths
        relative_path = "subdir/file.txt"
        if pair.destination:
            full_destination_path = f"{pair.destination}/{relative_path}"
        else:
            full_destination_path = relative_path

        # Should be just the relative path, NOT "my_folder/subdir/file.txt"
        assert full_destination_path == "subdir/file.txt"

    def test_destination_path_construction_for_named_folder(self):
        """Test file paths are constructed correctly for named destination."""
        pair = SyncPair(
            source=Path("/home/user/my_folder"),
            destination="/backup",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        # Simulate how engine constructs paths
        relative_path = "subdir/file.txt"
        if pair.destination:
            full_destination_path = f"{pair.destination}/{relative_path}"
        else:
            full_destination_path = relative_path

        # Should include the destination folder prefix
        assert full_destination_path == "backup/subdir/file.txt"
