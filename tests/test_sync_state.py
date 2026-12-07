"""Unit tests for sync state management."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest

from syncengine.state import (
    DestinationItemState,
    DestinationTree,
    SourceItemState,
    SourceTree,
    StateFormatError,
    SyncState,
    SyncStateManager,
    build_destination_tree_from_files,
    build_source_tree_from_files,
)


class TestSourceItemState:
    """Tests for SourceItemState dataclass."""

    def test_basic_initialization(self):
        """Test basic initialization."""
        item = SourceItemState(
            path="folder/file.txt",
            size=1024,
            mtime=1234567890.0,
            file_id=12345,
        )
        assert item.path == "folder/file.txt"
        assert item.size == 1024
        assert item.mtime == 1234567890.0
        assert item.file_id == 12345
        assert item.item_type == "file"
        assert item.creation_time is None

    def test_initialization_with_all_params(self):
        """Test initialization with all parameters."""
        item = SourceItemState(
            path="folder/dir",
            size=0,
            mtime=1234567890.0,
            file_id=12345,
            item_type="directory",
            creation_time=1234567800.0,
        )
        assert item.item_type == "directory"
        assert item.creation_time == 1234567800.0

    def test_to_dict(self):
        """Test conversion to dictionary."""
        item = SourceItemState(
            path="test.txt",
            size=100,
            mtime=1234567890.0,
            file_id=99999,
            creation_time=1234567800.0,
            device_id=23,
        )
        d = item.to_dict()
        assert d["path"] == "test.txt"
        assert d["size"] == 100
        assert d["mtime"] == 1234567890.0
        assert d["file_id"] == 99999
        assert d["item_type"] == "file"
        assert d["creation_time"] == 1234567800.0
        assert d["device_id"] == 23

    def test_from_dict(self):
        """Test creation from dictionary."""
        d = {
            "path": "test.txt",
            "size": 100,
            "mtime": 1234567890.0,
            "file_id": 99999,
            "item_type": "file",
            "creation_time": 1234567800.0,
            "device_id": 23,
        }
        item = SourceItemState.from_dict(d)
        assert item.path == "test.txt"
        assert item.size == 100
        assert item.file_id == 99999
        assert item.creation_time == 1234567800.0
        assert item.device_id == 23

    def test_from_dict_with_legacy_inode(self):
        """Test creation from dictionary with legacy 'inode' key."""
        d = {
            "path": "test.txt",
            "size": 100,
            "mtime": 1234567890.0,
            "inode": 99999,  # Legacy key
            "item_type": "file",
        }
        item = SourceItemState.from_dict(d)
        assert item.file_id == 99999

    def test_from_dict_defaults(self):
        """Test creation from dictionary with missing fields."""
        d = {}
        item = SourceItemState.from_dict(d)
        assert item.path == ""
        assert item.size == 0
        assert item.mtime == 0.0
        assert item.file_id == 0
        assert item.item_type == "file"
        assert item.creation_time is None
        assert item.device_id == 0


class TestDestinationItemState:
    """Tests for DestinationItemState dataclass."""

    def test_basic_initialization(self):
        """Test basic initialization."""
        item = DestinationItemState(
            path="folder/file.txt",
            size=1024,
            mtime=1234567890.0,
            id=12345,
        )
        assert item.path == "folder/file.txt"
        assert item.size == 1024
        assert item.mtime == 1234567890.0
        assert item.id == 12345
        assert item.item_type == "file"
        assert item.file_hash == ""

    def test_initialization_with_all_params(self):
        """Test initialization with all parameters."""
        item = DestinationItemState(
            path="folder/dir",
            size=0,
            mtime=None,
            id=12345,
            item_type="directory",
            file_hash="abc123",
        )
        assert item.item_type == "directory"
        assert item.file_hash == "abc123"
        assert item.mtime is None

    def test_to_dict(self):
        """Test conversion to dictionary."""
        item = DestinationItemState(
            path="test.txt",
            size=100,
            mtime=1234567890.0,
            id=99999,
            file_hash="hash123",
        )
        d = item.to_dict()
        assert d["path"] == "test.txt"
        assert d["size"] == 100
        assert d["mtime"] == 1234567890.0
        assert d["id"] == 99999
        assert d["item_type"] == "file"
        assert d["file_hash"] == "hash123"

    def test_from_dict(self):
        """Test creation from dictionary."""
        d = {
            "path": "test.txt",
            "size": 100,
            "mtime": 1234567890.0,
            "id": 99999,
            "item_type": "file",
            "file_hash": "hash123",
        }
        item = DestinationItemState.from_dict(d)
        assert item.path == "test.txt"
        assert item.size == 100
        assert item.id == 99999
        assert item.file_hash == "hash123"

    def test_from_dict_with_legacy_uuid(self):
        """Test creation from dictionary with legacy 'uuid' key."""
        d = {
            "path": "test.txt",
            "size": 100,
            "mtime": None,
            "uuid": 99999,  # Legacy key
            "item_type": "file",
        }
        item = DestinationItemState.from_dict(d)
        assert item.id == 99999

    def test_from_dict_defaults(self):
        """Test creation from dictionary with missing fields."""
        d = {}
        item = DestinationItemState.from_dict(d)
        assert item.path == ""
        assert item.size == 0
        assert item.mtime is None
        assert item.id == 0
        assert item.item_type == "file"
        assert item.file_hash == ""


class TestSourceTree:
    """Tests for SourceTree dataclass."""

    def test_empty_tree(self):
        """Test empty tree."""
        tree = SourceTree()
        assert tree.size == 0
        assert tree.get_by_path("any") is None
        assert tree.get_by_file_id(123) is None

    def test_add_item(self):
        """Test adding an item."""
        tree = SourceTree()
        item = SourceItemState("test.txt", 100, 123456.0, 99)
        tree.add_item(item)

        assert tree.size == 1
        assert tree.get_by_path("test.txt") == item
        assert tree.get_by_file_id(99) == item

    def test_remove_item(self):
        """Test removing an item."""
        tree = SourceTree()
        item = SourceItemState("test.txt", 100, 123456.0, 99)
        tree.add_item(item)

        removed = tree.remove_item("test.txt")
        assert removed == item
        assert tree.size == 0
        assert tree.get_by_path("test.txt") is None
        assert tree.get_by_file_id(99) is None

    def test_remove_nonexistent_item(self):
        """Test removing a nonexistent item."""
        tree = SourceTree()
        removed = tree.remove_item("nonexistent.txt")
        assert removed is None

    def test_to_dict(self):
        """Test conversion to dictionary."""
        tree = SourceTree()
        item = SourceItemState("test.txt", 100, 123456.0, 99)
        tree.add_item(item)

        d = tree.to_dict()
        assert "tree" in d
        assert "file_ids" in d
        assert "test.txt" in d["tree"]
        assert "99" in d["file_ids"]

    def test_from_dict(self):
        """Test creation from dictionary."""
        d = {
            "tree": {
                "test.txt": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "file_id": 99,
                }
            },
            "file_ids": {
                "99": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "file_id": 99,
                }
            },
        }
        tree = SourceTree.from_dict(d)
        assert tree.size == 1
        assert tree.get_by_path("test.txt") is not None

    def test_from_dict_with_legacy_inodes(self):
        """Test creation from dictionary with legacy 'inodes' key."""
        d = {
            "tree": {
                "test.txt": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "file_id": 99,
                }
            },
            "inodes": {  # Legacy key
                "99": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "file_id": 99,
                }
            },
        }
        tree = SourceTree.from_dict(d)
        assert tree.get_by_file_id(99) is not None


class TestDestinationTree:
    """Tests for DestinationTree dataclass."""

    def test_empty_tree(self):
        """Test empty tree."""
        tree = DestinationTree()
        assert tree.size == 0
        assert tree.get_by_path("any") is None
        assert tree.get_by_id(123) is None

    def test_add_item(self):
        """Test adding an item."""
        tree = DestinationTree()
        item = DestinationItemState("test.txt", 100, 123456.0, 99)
        tree.add_item(item)

        assert tree.size == 1
        assert tree.get_by_path("test.txt") == item
        assert tree.get_by_id(99) == item

    def test_remove_item(self):
        """Test removing an item."""
        tree = DestinationTree()
        item = DestinationItemState("test.txt", 100, 123456.0, 99)
        tree.add_item(item)

        removed = tree.remove_item("test.txt")
        assert removed == item
        assert tree.size == 0
        assert tree.get_by_path("test.txt") is None
        assert tree.get_by_id(99) is None

    def test_remove_nonexistent_item(self):
        """Test removing a nonexistent item."""
        tree = DestinationTree()
        removed = tree.remove_item("nonexistent.txt")
        assert removed is None

    def test_to_dict(self):
        """Test conversion to dictionary."""
        tree = DestinationTree()
        item = DestinationItemState("test.txt", 100, 123456.0, 99)
        tree.add_item(item)

        d = tree.to_dict()
        assert "tree" in d
        assert "ids" in d
        assert "test.txt" in d["tree"]
        assert "99" in d["ids"]

    def test_from_dict(self):
        """Test creation from dictionary."""
        d = {
            "tree": {
                "test.txt": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "id": 99,
                }
            },
            "ids": {
                "99": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "id": 99,
                }
            },
        }
        tree = DestinationTree.from_dict(d)
        assert tree.size == 1
        assert tree.get_by_path("test.txt") is not None

    def test_from_dict_with_legacy_uuids(self):
        """Test creation from dictionary with legacy 'uuids' key."""
        d = {
            "tree": {
                "test.txt": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "id": 99,
                }
            },
            "uuids": {  # Legacy key
                "99": {
                    "path": "test.txt",
                    "size": 100,
                    "mtime": 123456.0,
                    "id": 99,
                }
            },
        }
        tree = DestinationTree.from_dict(d)
        assert tree.get_by_id(99) is not None


class TestSyncState:
    """Tests for SyncState dataclass."""

    def test_basic_initialization(self):
        """Test basic initialization."""
        state = SyncState(
            source_path="/home/user/sync",
            destination_path="/cloud/sync",
        )
        assert state.source_path == "/home/user/sync"
        assert state.destination_path == "/cloud/sync"
        assert state.source_tree.size == 0
        assert state.destination_tree.size == 0
        assert state.last_sync is None
        assert state.version == 3

    def test_to_dict(self):
        """New writes use only the canonical v3 schema."""
        state = SyncState(
            source_path="/home/user/sync",
            destination_path="/cloud/sync",
            storage_id=42,
        )
        state.synced_files = {"legacy.txt"}
        state.last_sync = "2025-01-15T10:30:00+00:00"

        data = state.to_dict()

        assert data == {
            "version": 3,
            "source_path": "/home/user/sync",
            "destination_path": "/cloud/sync",
            "storage_id": 42,
            "source_tree": {"tree": {}, "file_ids": {}},
            "destination_tree": {"tree": {}, "ids": {}},
            "last_sync_utc": "2025-01-15T10:30:00+00:00",
        }

    @pytest.mark.parametrize(
        "data",
        [
            [],
            {
                "version": 3,
                "source_path": "/source",
                "destination_path": "/destination",
                "storage_id": None,
                "source_tree": [],
                "destination_tree": {"tree": {}, "ids": {}},
                "last_sync_utc": None,
            },
            {
                "version": 3,
                "source_path": "/source",
                "destination_path": "/destination",
                "storage_id": None,
                "source_tree": {"tree": {}, "file_ids": {"invalid": {}}},
                "destination_tree": {"tree": {}, "ids": {}},
                "last_sync_utc": None,
            },
            {
                "version": 3,
                "source_path": "/source",
                "destination_path": "/destination",
                "storage_id": None,
                "source_tree": {
                    "tree": {"file.txt": {"path": "file.txt", "size": "bad"}},
                    "file_ids": {},
                },
                "destination_tree": {"tree": {}, "ids": {}},
                "last_sync_utc": None,
            },
            {
                "version": 3,
                "source_path": "/source",
                "destination_path": "/destination",
                "storage_id": None,
                "source_tree": {"tree": {}, "file_ids": {}},
                "destination_tree": {"tree": {}, "ids": {}},
                "last_sync_utc": "2025-01-15T10:30:00",
            },
        ],
    )
    def test_from_dict_rejects_malformed_state(self, data):
        with pytest.raises(StateFormatError):
            SyncState.from_dict(data)

    def test_from_dict_v2(self):
        """Test creation from v2 dictionary format."""
        d = {
            "version": 2,
            "source_path": "/home/user/sync",
            "destination_path": "/cloud/sync",
            "source_tree": {"tree": {}, "file_ids": {}},
            "destination_tree": {"tree": {}, "ids": {}},
            "source_file_hashes": {},
            "last_sync": "2025-01-15T10:30:00",
            "synced_files": ["file1.txt"],
        }
        state = SyncState.from_dict(d)
        assert state.version == 2
        assert state.source_path == "/home/user/sync"
        assert state.last_sync == "2025-01-15T10:30:00"

    def test_from_dict_v2_legacy_aliases(self):
        data = {
            "version": 2,
            "local_path": "/legacy/source",
            "remote_path": "/legacy/destination",
            "local_tree": {"tree": {}, "file_ids": {}},
            "remote_tree": {"tree": {}, "ids": {}},
            "local_file_hashes": {"legacy.txt": "hash123"},
        }

        state = SyncState.from_dict(data)

        assert state.source_path == "/legacy/source"
        assert state.destination_path == "/legacy/destination"
        assert state.source_file_hashes == {"legacy.txt": "hash123"}

    def test_from_dict_v1_legacy(self):
        """Test creation from v1 legacy dictionary format."""
        d = {
            "version": 1,
            "source_path": "/home/user/sync",
            "destination_path": "/cloud/sync",
            "synced_files": ["file1.txt", "file2.txt"],
            "last_sync": "2025-01-15T10:30:00",
        }
        state = SyncState.from_dict(d)
        assert state.version == 1
        assert state.synced_files == {"file1.txt", "file2.txt"}

    def test_from_dict_without_source_tree(self):
        """Test creation from dictionary without source_tree (legacy)."""
        d = {
            "source_path": "/home/user/sync",
            "destination_path": "/cloud/sync",
            "synced_files": ["file1.txt"],
        }
        state = SyncState.from_dict(d)
        assert state.version == 1  # Treated as v1

    def test_get_synced_paths_v1(self):
        """Test get_synced_paths for v1 format."""
        state = SyncState(
            source_path="/home/user/sync",
            destination_path="/cloud/sync",
            version=1,
        )
        state.synced_files = {"file1.txt", "file2.txt"}

        paths = state.get_synced_paths()
        assert paths == {"file1.txt", "file2.txt"}

    def test_get_synced_paths_v2(self):
        """Test get_synced_paths for v2 format."""
        state = SyncState(
            source_path="/home/user/sync",
            destination_path="/cloud/sync",
            version=2,
        )

        # Add items to both trees
        local_item = SourceItemState("common.txt", 100, 123456.0, 1)
        state.source_tree.add_item(local_item)
        local_only = SourceItemState("local_only.txt", 100, 123456.0, 2)
        state.source_tree.add_item(local_only)

        remote_item = DestinationItemState("common.txt", 100, 123456.0, 1)
        state.destination_tree.add_item(remote_item)
        remote_only = DestinationItemState("remote_only.txt", 100, 123456.0, 2)
        state.destination_tree.add_item(remote_only)

        paths = state.get_synced_paths()
        assert paths == {"common.txt"}  # Only intersection

    def test_previously_synced_paths_come_from_previous_snapshot(self):
        state = SyncState(
            source_path="/source",
            destination_path="/destination",
        )
        state.source_tree.add_item(
            SourceItemState("deleted-locally.txt", 100, 123456.0, 1)
        )
        state.destination_tree.add_item(
            DestinationItemState("deleted-locally.txt", 100, 123456.0, 2)
        )

        assert state.previously_synced_paths == frozenset({"deleted-locally.txt"})


class TestSyncStateManager:
    """Tests for SyncStateManager class."""

    def test_init_creates_directory(self, tmp_path):
        """Test that initialization creates the state directory."""
        state_dir = tmp_path / "state"
        manager = SyncStateManager(state_dir=state_dir)

        assert manager.state_dir.exists()
        assert manager.state_dir.parent == state_dir

    def test_load_state_nonexistent(self, tmp_path):
        """Test loading state that doesn't exist."""
        manager = SyncStateManager(state_dir=tmp_path / "state")
        local_path = tmp_path / "local"
        local_path.mkdir()

        state = manager.load_state(local_path, "/remote/path")
        assert state is None

    def test_save_and_load_state(self, tmp_path):
        """Test saving and loading canonical v3 state."""
        manager = SyncStateManager(state_dir=tmp_path / "state")
        local_path = tmp_path / "local"
        local_path.mkdir()
        remote_path = "/remote/path"

        local_tree = SourceTree()
        local_tree.add_item(
            SourceItemState("test.txt", 100, 123456.0, 99, device_id=17)
        )
        remote_tree = DestinationTree()
        remote_tree.add_item(DestinationItemState("test.txt", 100, 123456.0, 88))

        manager.save_state(
            source_path=local_path,
            destination_path=remote_path,
            source_tree=local_tree,
            destination_tree=remote_tree,
            source_file_hashes={"test.txt": "legacy-hash"},
            storage_id=17,
        )

        state_file = manager._get_state_file(local_path, remote_path, storage_id=17)
        data = json.loads(state_file.read_text())
        loaded = manager.load_state(local_path, remote_path, storage_id=17)

        assert loaded is not None
        assert loaded.version == 3
        assert loaded.storage_id == 17
        assert loaded.source_tree.size == 1
        assert loaded.source_tree.tree["test.txt"].device_id == 17
        assert loaded.destination_tree.size == 1
        assert loaded.source_file_hashes == {}
        assert loaded.previously_synced_paths == frozenset({"test.txt"})
        assert loaded.last_sync_utc is not None
        assert loaded.last_sync_utc.endswith("+00:00")
        assert set(data) == {
            "version",
            "source_path",
            "destination_path",
            "storage_id",
            "source_tree",
            "destination_tree",
            "last_sync_utc",
        }
        assert data["version"] == 3

    def test_concurrent_saves_are_atomic_and_serialized(self, tmp_path):
        manager = SyncStateManager(state_dir=tmp_path / "state")
        local_path = tmp_path / "local"
        local_path.mkdir()
        barrier = threading.Barrier(8)

        def save_snapshot(index):
            source_tree = SourceTree()
            source_tree.add_item(
                SourceItemState(f"file-{index}.txt", 100, float(index), index + 1)
            )
            destination_tree = DestinationTree()
            destination_tree.add_item(
                DestinationItemState(f"file-{index}.txt", 100, float(index), index + 1)
            )
            barrier.wait(timeout=10)
            manager.save_state(
                source_path=local_path,
                destination_path="/remote/path",
                source_tree=source_tree,
                destination_tree=destination_tree,
            )

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(save_snapshot, range(8)))

        state = manager.load_state(local_path, "/remote/path")

        assert state is not None
        assert len(state.previously_synced_paths) == 1
        assert next(iter(state.previously_synced_paths)).startswith("file-")
        assert not list(manager.state_dir.glob("*.tmp"))
        assert len(list(manager.state_dir.glob("*.lock"))) == 1

    def test_save_state_with_synced_files_only_is_rejected(self, tmp_path):
        """A v3 write requires the complete previous-snapshot trees."""
        manager = SyncStateManager(state_dir=tmp_path / "state")
        local_path = tmp_path / "local"
        local_path.mkdir()

        with pytest.raises(
            ValueError, match="require source_tree and destination_tree"
        ):
            manager.save_state(
                source_path=local_path,
                destination_path="/remote/path",
                synced_files={"file1.txt", "file2.txt"},
            )

        assert manager.load_state(local_path, "/remote/path") is None

    def test_clear_state(self, tmp_path):
        """Test clearing state."""
        manager = SyncStateManager(state_dir=tmp_path / "state")
        local_path = tmp_path / "local"
        local_path.mkdir()
        remote_path = "/remote/path"

        # Save state first
        local_tree = SourceTree()
        local_tree.add_item(SourceItemState("file.txt", 0, 0.0, 1))
        remote_tree = DestinationTree()
        remote_tree.add_item(DestinationItemState("file.txt", 0, 0.0, 1))
        manager.save_state(
            source_path=local_path,
            destination_path=remote_path,
            source_tree=local_tree,
            destination_tree=remote_tree,
        )

        # Verify it exists
        assert manager.load_state(local_path, remote_path) is not None

        # Clear and verify
        result = manager.clear_state(local_path, remote_path)
        assert result is True
        assert manager.load_state(local_path, remote_path) is None

    def test_clear_state_nonexistent(self, tmp_path):
        """Test clearing nonexistent state."""
        manager = SyncStateManager(state_dir=tmp_path / "state")
        local_path = tmp_path / "local"
        local_path.mkdir()

        result = manager.clear_state(local_path, "/nonexistent")
        assert result is False

    def test_load_corrupted_state(self, tmp_path):
        """Test loading corrupted state file."""
        manager = SyncStateManager(state_dir=tmp_path / "state")
        local_path = tmp_path / "local"
        local_path.mkdir()
        remote_path = "/remote/path"

        # Create corrupted state file
        state_file = manager._get_state_file(local_path, remote_path)
        state_file.write_text("not valid json {")

        state = manager.load_state(local_path, remote_path)
        assert state is None
        state_file.write_text("[]")
        assert manager.load_state(local_path, remote_path) is None

    def test_load_state_from_v2_directory(self, tmp_path):
        state_dir = tmp_path / "state"
        manager = SyncStateManager(state_dir=state_dir)
        local_path = tmp_path / "local"
        local_path.mkdir()
        remote_path = "/remote/path"
        storage_id = 7

        source_tree = SourceTree()
        source_tree.add_item(SourceItemState("shared.txt", 25, 1000.0, 3))
        source_tree.add_item(SourceItemState("source-only.txt", 12, 1000.0, 4))
        destination_tree = DestinationTree()
        destination_tree.add_item(DestinationItemState("shared.txt", 25, 1000.0, 8))
        destination_tree.add_item(
            DestinationItemState("destination-only.txt", 16, 1000.0, 9)
        )
        legacy_file = manager._get_v2_state_file(local_path, remote_path, storage_id)
        legacy_file.parent.mkdir(parents=True)
        legacy_file.write_text(
            json.dumps(
                {
                    "version": 2,
                    "source_path": str(local_path),
                    "destination_path": remote_path,
                    "storage_id": storage_id,
                    "source_tree": source_tree.to_dict(),
                    "destination_tree": destination_tree.to_dict(),
                    "source_file_hashes": {"shared.txt": "legacy-hash"},
                    "last_sync": "2025-01-15T10:30:00",
                }
            )
        )

        loaded = manager.load_state(local_path, remote_path, storage_id)

        assert loaded is not None
        assert loaded.version == 2
        assert loaded.storage_id == storage_id
        assert loaded.previously_synced_paths == frozenset({"shared.txt"})
        assert loaded.source_file_hashes == {"shared.txt": "legacy-hash"}

    def test_load_state_with_migration(self, tmp_path):
        """Test loading state with migration from legacy directory."""
        state_dir = tmp_path / "state"

        manager = SyncStateManager(state_dir=state_dir)
        local_path = tmp_path / "local"
        local_path.mkdir()
        remote_path = "/remote/path"

        # Create legacy state file
        legacy_file = manager._get_legacy_state_file(local_path, remote_path)
        legacy_file.parent.mkdir(parents=True, exist_ok=True)
        legacy_data = {
            "version": 1,
            "local_path": str(local_path),
            "remote_path": remote_path,
            "synced_files": ["legacy.txt"],
        }
        legacy_file.write_text(json.dumps(legacy_data))

        loaded = manager.load_state(local_path, remote_path)

        assert loaded is not None
        assert loaded.version == 1
        assert loaded.get_synced_paths() == {"legacy.txt"}


class TestBuildTreeFromFiles:
    """Tests for build_source_tree_from_files and build_destination_tree_from_files."""

    def test_build_local_tree(self):
        """Test building SourceTree from LocalFile objects."""
        # Create mock LocalFile objects
        files = []
        for i in range(3):
            f = MagicMock()
            f.relative_path = f"file{i}.txt"
            f.size = i * 100
            f.mtime = 1234567890.0 + i
            f.file_id = 1000 + i
            f.device_id = i
            f.creation_time = 1234567800.0 + i
            files.append(f)

        tree = build_source_tree_from_files(files)

        assert tree.size == 3
        assert tree.get_by_path("file0.txt") is not None
        assert tree.get_by_file_id(1000) is not None
        assert tree.tree["file0.txt"].device_id == 0

    def test_build_remote_tree(self):
        """Test building DestinationTree from RemoteFile objects."""
        # Create mock RemoteFile objects
        files = []
        for i in range(3):
            f = MagicMock()
            f.relative_path = f"file{i}.txt"
            f.size = i * 100
            f.mtime = 1234567890.0 + i
            f.id = 2000 + i
            f.hash = f"hash{i}"
            files.append(f)

        tree = build_destination_tree_from_files(files)

        assert tree.size == 3
        assert tree.get_by_path("file0.txt") is not None
        assert tree.get_by_id(2000) is not None
