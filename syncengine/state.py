"""State management for tracking sync history.

This module provides state tracking for bidirectional sync modes,
enabling proper detection of file deletions and renames by remembering
which files were present in previous sync operations along with their
metadata (size, mtime, file_id, hash).

Inspired by filen-sync's state.ts implementation which stores:
- Full tree structure (path -> item mapping)
- File ID index for source files (file_id -> item mapping)
- ID index for destination files (id -> item mapping)
- Source file hashes for change detection

Cross-platform note:
- On Linux/macOS: file_id is the inode number (st_ino), which persists across renames
- On Windows: file_id is the NTFS file index (st_ino), which should persist across
  renames on NTFS but behavior may vary on other filesystems
"""

import hashlib
import json
import logging
import math
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .constants import DEFAULT_STATE_DIR_NAME

logger = logging.getLogger(__name__)

# State format version - increment when breaking changes are made
STATE_VERSION = 3


class StateFormatError(ValueError):
    """Raised when persisted state does not match a supported schema."""


def _require_json_object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise StateFormatError(f"{field} must be a JSON object")
    return value


def _require_string(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise StateFormatError(f"{field} must be a string")
    return value


def _require_integer(value: Any, field: str) -> int:
    if type(value) is not int:
        raise StateFormatError(f"{field} must be an integer")
    return value


def _require_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StateFormatError(f"{field} must be a number")
    try:
        number = float(value)
    except OverflowError as error:
        raise StateFormatError(f"{field} must be finite") from error
    if not math.isfinite(number):
        raise StateFormatError(f"{field} must be finite")
    return number


def _optional_number(value: Any, field: str) -> Optional[float]:
    if value is None:
        return None
    return _require_number(value, field)


def _optional_integer(value: Any, field: str) -> Optional[int]:
    if value is None:
        return None
    return _require_integer(value, field)


def _parse_index_key(value: Any, field: str) -> int:
    if not isinstance(value, str):
        raise StateFormatError(f"{field} keys must be strings")
    try:
        return int(value)
    except ValueError as error:
        raise StateFormatError(f"{field} key {value!r} is not an integer") from error


def _require_timestamp(value: Any, field: str, *, utc: bool = False) -> Optional[str]:
    if value is None:
        return None
    timestamp = _require_string(value, field)
    if utc:
        iso_timestamp = (
            timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
        )
        try:
            parsed = datetime.fromisoformat(iso_timestamp)
        except ValueError as error:
            raise StateFormatError(f"{field} must be an ISO-8601 timestamp") from error
        if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(
            parsed
        ):
            raise StateFormatError(f"{field} must be timezone-aware UTC")
    return timestamp


@dataclass
class SourceItemState:
    """State of a source file/directory from previous sync.

    Stores metadata needed for rename detection and change comparison.
    """

    path: str
    """Relative path (using forward slashes)"""

    size: int
    """File size in bytes (0 for directories)"""

    mtime: float
    """Last modification time (Unix timestamp)"""

    file_id: int
    """Filesystem file identifier (inode on Unix, file index on Windows).

    This value persists across renames on most filesystems, enabling
    rename detection by tracking the same file_id at a different path.
    """

    item_type: str = "file"
    """Type: 'file' or 'directory'"""

    creation_time: Optional[float] = None
    """Creation time (Unix timestamp) if available"""

    device_id: int = 0
    """Filesystem device identifier used with file_id for identity."""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "path": self.path,
            "size": self.size,
            "mtime": self.mtime,
            "file_id": self.file_id,
            "item_type": self.item_type,
            "creation_time": self.creation_time,
            "device_id": self.device_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceItemState":
        """Create from a validated dictionary."""
        data = _require_json_object(data, "source item")
        return cls(
            path=_require_string(data.get("path", ""), "source item path"),
            size=_require_integer(data.get("size", 0), "source item size"),
            mtime=_require_number(data.get("mtime", 0.0), "source item mtime"),
            file_id=_require_integer(
                data.get("file_id", data.get("inode", 0)), "source item file_id"
            ),
            item_type=_require_string(
                data.get("item_type", "file"), "source item item_type"
            ),
            creation_time=_optional_number(
                data.get("creation_time"), "source item creation_time"
            ),
            device_id=_require_integer(
                data.get("device_id", 0), "source item device_id"
            ),
        )


@dataclass
class DestinationItemState:
    """State of a destination file/directory from previous sync.

    Stores metadata needed for rename detection and change comparison.
    """

    path: str
    """Relative path (using forward slashes)"""

    size: int
    """File size in bytes (0 for directories)"""

    mtime: Optional[float]
    """Last modification time (Unix timestamp) if available"""

    id: int
    """Destination entry ID - persists across renames"""

    item_type: str = "file"
    """Type: 'file' or 'directory'"""

    file_hash: str = ""
    """MD5 hash of file content (empty for directories)"""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "path": self.path,
            "size": self.size,
            "mtime": self.mtime,
            "id": self.id,
            "item_type": self.item_type,
            "file_hash": self.file_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DestinationItemState":
        """Create from a validated dictionary."""
        data = _require_json_object(data, "destination item")
        return cls(
            path=_require_string(data.get("path", ""), "destination item path"),
            size=_require_integer(data.get("size", 0), "destination item size"),
            mtime=_optional_number(data.get("mtime"), "destination item mtime"),
            id=_require_integer(
                data.get("id", data.get("uuid", 0)), "destination item id"
            ),
            item_type=_require_string(
                data.get("item_type", "file"), "destination item item_type"
            ),
            file_hash=_require_string(
                data.get("file_hash", ""), "destination item file_hash"
            ),
        )


@dataclass
class SourceTree:
    """Full source tree state with path and file_id indexes.

    Provides O(1) lookup by both path and file_id for efficient
    rename detection.
    """

    tree: dict[str, SourceItemState] = field(default_factory=dict)
    """Path -> SourceItemState mapping"""

    file_ids: dict[int, SourceItemState] = field(default_factory=dict)
    """File ID -> SourceItemState mapping for rename detection"""

    @property
    def size(self) -> int:
        """Number of items in tree."""
        return len(self.tree)

    def add_item(self, item: SourceItemState) -> None:
        """Add an item to both indexes."""
        self.tree[item.path] = item
        self.file_ids[item.file_id] = item

    def remove_item(self, path: str) -> Optional[SourceItemState]:
        """Remove an item from both indexes by path."""
        item = self.tree.pop(path, None)
        if item:
            self.file_ids.pop(item.file_id, None)
        return item

    def get_by_path(self, path: str) -> Optional[SourceItemState]:
        """Get item by path."""
        return self.tree.get(path)

    def get_by_file_id(self, file_id: int) -> Optional[SourceItemState]:
        """Get item by file_id (for rename detection)."""
        return self.file_ids.get(file_id)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "tree": {k: v.to_dict() for k, v in self.tree.items()},
            "file_ids": {str(k): v.to_dict() for k, v in self.file_ids.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceTree":
        """Create from a validated dictionary."""
        data = _require_json_object(data, "source tree")
        tree_data = _require_json_object(data.get("tree", {}), "source tree.tree")
        file_ids_data = _require_json_object(
            data.get("file_ids", data.get("inodes", {})), "source tree.file_ids"
        )
        return cls(
            tree={
                _require_string(path, "source tree path"): SourceItemState.from_dict(
                    item
                )
                for path, item in tree_data.items()
            },
            file_ids={
                _parse_index_key(
                    key, "source tree file_ids"
                ): SourceItemState.from_dict(item)
                for key, item in file_ids_data.items()
            },
        )


@dataclass
class DestinationTree:
    """Full destination tree state with path and ID indexes.

    Provides O(1) lookup by both path and ID for efficient
    rename detection.
    """

    tree: dict[str, DestinationItemState] = field(default_factory=dict)
    """Path -> DestinationItemState mapping"""

    ids: dict[int, DestinationItemState] = field(default_factory=dict)
    """ID -> DestinationItemState mapping for rename detection"""

    @property
    def size(self) -> int:
        """Number of items in tree."""
        return len(self.tree)

    def add_item(self, item: DestinationItemState) -> None:
        """Add an item to both indexes."""
        self.tree[item.path] = item
        self.ids[item.id] = item

    def remove_item(self, path: str) -> Optional[DestinationItemState]:
        """Remove an item from both indexes by path."""
        item = self.tree.pop(path, None)
        if item:
            self.ids.pop(item.id, None)
        return item

    def get_by_path(self, path: str) -> Optional[DestinationItemState]:
        """Get item by path."""
        return self.tree.get(path)

    def get_by_id(self, id: int) -> Optional[DestinationItemState]:
        """Get item by ID (for rename detection)."""
        return self.ids.get(id)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "tree": {k: v.to_dict() for k, v in self.tree.items()},
            "ids": {str(k): v.to_dict() for k, v in self.ids.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DestinationTree":
        """Create from a validated dictionary."""
        data = _require_json_object(data, "destination tree")
        tree_data = _require_json_object(data.get("tree", {}), "destination tree.tree")
        ids_data = _require_json_object(
            data.get("ids", data.get("uuids", {})), "destination tree.ids"
        )
        return cls(
            tree={
                _require_string(
                    path, "destination tree path"
                ): DestinationItemState.from_dict(item)
                for path, item in tree_data.items()
            },
            ids={
                _parse_index_key(
                    key, "destination tree ids"
                ): DestinationItemState.from_dict(item)
                for key, item in ids_data.items()
            },
        )


@dataclass
class SyncState:
    """Represent the previous synchronized snapshot for a sync pair.

    Version 3 writes canonical source/destination trees and keeps v1/v2 fields
    readable only for migration.
    """

    source_path: str
    destination_path: str
    source_tree: SourceTree = field(default_factory=SourceTree)
    destination_tree: DestinationTree = field(default_factory=DestinationTree)
    storage_id: Optional[int] = None
    last_sync_utc: Optional[str] = None
    version: int = STATE_VERSION
    source_file_hashes: dict[str, str] = field(default_factory=dict, repr=False)
    synced_files: set[str] = field(default_factory=set, repr=False)

    @property
    def last_sync(self) -> Optional[str]:
        """Legacy alias for the canonical UTC timestamp."""
        return self.last_sync_utc

    @last_sync.setter
    def last_sync(self, value: Optional[str]) -> None:
        self.last_sync_utc = value

    @property
    def previously_synced_paths(self) -> frozenset[str]:
        """Paths present in both trees of the previous successful snapshot."""
        if self.version == 1:
            return frozenset(self.synced_files)
        return frozenset(
            self.source_tree.tree.keys() & self.destination_tree.tree.keys()
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the canonical v3 state representation."""
        return {
            "version": STATE_VERSION,
            "source_path": self.source_path,
            "destination_path": self.destination_path,
            "storage_id": self.storage_id,
            "source_tree": self.source_tree.to_dict(),
            "destination_tree": self.destination_tree.to_dict(),
            "last_sync_utc": self.last_sync_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SyncState":
        """Read v1/v2 legacy state or the canonical v3 representation."""
        data = _require_json_object(data, "sync state")
        version = data.get("version")
        if version is None:
            version = 2 if "source_tree" in data or "local_tree" in data else 1
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version not in {1, 2, 3}
        ):
            raise StateFormatError(f"unsupported sync state version: {version!r}")

        if version == 3:
            required_fields = {
                "source_path",
                "destination_path",
                "storage_id",
                "source_tree",
                "destination_tree",
                "last_sync_utc",
            }
            missing_fields = required_fields - data.keys()
            if missing_fields:
                raise StateFormatError(
                    f"v3 sync state is missing fields: {sorted(missing_fields)}"
                )
            source_path = _require_string(data["source_path"], "source_path")
            destination_path = _require_string(
                data["destination_path"], "destination_path"
            )
            storage_id = _optional_integer(data["storage_id"], "storage_id")
            last_sync_utc = _require_timestamp(
                data["last_sync_utc"], "last_sync_utc", utc=True
            )
            source_tree_data = data["source_tree"]
            destination_tree_data = data["destination_tree"]
            source_hashes: dict[str, str] = {}
        else:
            source_path = _require_string(
                data.get("source_path", data.get("local_path", "")), "source_path"
            )
            destination_path = _require_string(
                data.get("destination_path", data.get("remote_path", "")),
                "destination_path",
            )
            storage_id = _optional_integer(data.get("storage_id"), "storage_id")
            last_sync_utc = _require_timestamp(
                data.get("last_sync_utc", data.get("last_sync")), "last_sync"
            )

            if version == 1:
                synced_data = data.get("synced_files", [])
                if not isinstance(synced_data, list):
                    raise StateFormatError("synced_files must be a JSON array")
                synced_files = {
                    _require_string(path, "synced_files entry") for path in synced_data
                }
                return cls(
                    source_path=source_path,
                    destination_path=destination_path,
                    storage_id=storage_id,
                    last_sync_utc=last_sync_utc,
                    version=1,
                    synced_files=synced_files,
                )

            source_tree_data = data.get("source_tree", data.get("local_tree"))
            destination_tree_data = data.get(
                "destination_tree", data.get("remote_tree")
            )
            if source_tree_data is None or destination_tree_data is None:
                raise StateFormatError("v2 sync state requires both trees")
            source_hashes_data = _require_json_object(
                data.get("source_file_hashes", data.get("local_file_hashes", {})),
                "source_file_hashes",
            )
            source_hashes = {
                _require_string(path, "source_file_hashes key"): _require_string(
                    value, "source_file_hashes value"
                )
                for path, value in source_hashes_data.items()
            }

        state = cls(
            source_path=source_path,
            destination_path=destination_path,
            source_tree=SourceTree.from_dict(source_tree_data),
            destination_tree=DestinationTree.from_dict(destination_tree_data),
            storage_id=storage_id,
            last_sync_utc=last_sync_utc,
            version=version,
            source_file_hashes=source_hashes,
        )
        state.synced_files = set(state.previously_synced_paths)
        return state

    def get_synced_paths(self) -> set[str]:
        """Return previously synced paths for legacy strategy callers."""
        return set(self.previously_synced_paths)


class SyncStateManager:
    """Manages sync state persistence for tracking file deletions and renames.

    The state is stored in a JSON file in the user's config directory,
    keyed by a hash of the source and destination paths to support multiple
    sync pairs.

    State is stored in versioned subdirectories to handle format migrations.
    """

    def __init__(
        self,
        state_dir: Optional[Path] = None,
        state_dir_name: str = DEFAULT_STATE_DIR_NAME,
    ):
        """Initialize state manager.

        Args:
            state_dir: Directory to store state files. Defaults to
                      ~/.config/{state_dir_name}/sync_state/
            state_dir_name: Name of the state directory (e.g., "syncengine")
        """
        if state_dir is None:
            state_dir = Path.home() / ".config" / state_dir_name / "sync_state"
        self.state_dir = state_dir / f"v{STATE_VERSION}"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Also check legacy directory for migration
        self._legacy_dir = state_dir

    def _get_state_key(
        self, source_path: Path, destination_path: str, storage_id: Optional[int] = None
    ) -> str:
        """Generate a unique key for a sync pair.

        Args:
            source_path: Source directory path
            destination_path: Destination path
            storage_id: Optional storage ID to differentiate between storages

        Returns:
            Hash-based key for the sync pair
        """
        # Use absolute path for consistency
        source_abs = str(source_path.resolve())
        # Include storage_id in key to prevent collisions between different storages
        storage_suffix = f":storage_{storage_id}" if storage_id is not None else ""
        combined = f"{source_abs}:{destination_path}{storage_suffix}"
        return hashlib.sha256(combined.encode()).hexdigest()[:16]

    def _get_state_file(
        self, source_path: Path, destination_path: str, storage_id: Optional[int] = None
    ) -> Path:
        """Get the state file path for a sync pair.

        Args:
            source_path: Source directory path
            destination_path: Destination path
            storage_id: Optional storage ID to differentiate between storages

        Returns:
            Path to the state file
        """
        key = self._get_state_key(source_path, destination_path, storage_id)
        return self.state_dir / f"{key}.json"

    @contextmanager
    def _lock_state_file(self, state_file: Path) -> Iterator[None]:
        """Lock this state file while replacing its snapshot."""
        lock_path = state_file.with_suffix(".lock")
        with open(lock_path, "a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _get_v2_state_file(
        self,
        source_path: Path,
        destination_path: str,
        storage_id: Optional[int] = None,
    ) -> Path:
        key = self._get_state_key(source_path, destination_path, storage_id)
        return self._legacy_dir / "v2" / f"{key}.json"

    def _get_legacy_state_file(self, source_path: Path, destination_path: str) -> Path:
        """Get legacy state file path (for migration)."""
        key = self._get_state_key(source_path, destination_path)
        return self._legacy_dir / f"{key}.json"

    def load_state(
        self,
        source_path: Path,
        destination_path: str,
        storage_id: Optional[int] = None,
    ) -> Optional[SyncState]:
        """Load sync state for a sync pair.

        Loads v1 and v2 state when no v3 snapshot exists.

        Args:
            source_path: Source directory path
            destination_path: Destination path
            storage_id: Optional storage ID to differentiate between storages

        Returns:
            SyncState if found, None otherwise
        """
        state_file = self._get_state_file(source_path, destination_path, storage_id)
        legacy_file = self._get_legacy_state_file(source_path, destination_path)
        legacy_v2_file = self._get_v2_state_file(
            source_path, destination_path, storage_id
        )

        # Try current version first
        if state_file.exists():
            try:
                with open(state_file, encoding="utf-8") as f:
                    data = json.load(f)
                state = SyncState.from_dict(data)
                logger.debug(
                    f"Loaded sync state v{state.version} with "
                    f"{state.source_tree.size} source, "
                    f"{state.destination_tree.size} destination "
                    f"items from {state.last_sync}"
                )
                return state
            except (json.JSONDecodeError, StateFormatError, UnicodeError, OSError) as e:
                logger.warning(f"Failed to load sync state: {e}")
                return None

        # Try legacy state files for migration
        # Try the v2 directory before the v1 root-level state file.
        if legacy_v2_file.exists() and legacy_v2_file != state_file:
            try:
                with open(legacy_v2_file, encoding="utf-8") as f:
                    data = json.load(f)
                state = SyncState.from_dict(data)
                logger.info(
                    "Migrated v2 sync state with "
                    f"{len(state.get_synced_paths())} synced paths"
                )
                return state
            except (
                json.JSONDecodeError,
                StateFormatError,
                UnicodeError,
                OSError,
            ) as error:
                logger.warning(f"Failed to load v2 sync state: {error}")
                return None

        if legacy_file.exists() and legacy_file != state_file:
            try:
                with open(legacy_file, encoding="utf-8") as f:
                    data = json.load(f)
                state = SyncState.from_dict(data)
                logger.info(
                    f"Migrated legacy sync state with {len(state.synced_files)} files"
                )
                return state
            except (json.JSONDecodeError, StateFormatError, UnicodeError, OSError) as e:
                logger.warning(f"Failed to load legacy sync state: {e}")
                return None

        logger.debug(f"No sync state found at {state_file}")
        return None

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        if os.name != "posix":
            return
        descriptor: Optional[int] = None
        try:
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            descriptor = os.open(directory, flags)
            os.fsync(descriptor)
        except OSError as error:
            logger.debug("Could not fsync state directory %s: %s", directory, error)
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def save_state(
        self,
        source_path: Path,
        destination_path: str,
        synced_files: Optional[set[str]] = None,
        source_tree: Optional[SourceTree] = None,
        destination_tree: Optional[DestinationTree] = None,
        source_file_hashes: Optional[dict[str, str]] = None,
        storage_id: Optional[int] = None,
    ) -> None:
        """Save canonical v3 state using atomic, serialized replacement.

        Concurrent saves for one pair are serialized; the last saved snapshot wins.
        """
        if source_tree is None or destination_tree is None:
            raise ValueError("State v3 writes require source_tree and destination_tree")

        state = SyncState(
            source_path=str(source_path.resolve()),
            destination_path=destination_path,
            source_tree=source_tree,
            destination_tree=destination_tree,
            storage_id=storage_id,
            last_sync_utc=datetime.now(timezone.utc).isoformat(),
            version=STATE_VERSION,
            source_file_hashes=source_file_hashes or {},
        )
        state.synced_files = set(state.previously_synced_paths)

        state_file = self._get_state_file(source_path, destination_path, storage_id)
        tmp_file: Optional[Path] = None
        try:
            with self._lock_state_file(state_file):
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=state_file.parent,
                    prefix=f".{state_file.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as state_temp:
                    temp_path = Path(state_temp.name)
                    tmp_file = temp_path
                    json.dump(state.to_dict(), state_temp, indent=2)
                    state_temp.flush()
                    os.fsync(state_temp.fileno())
                os.replace(temp_path, state_file)
                tmp_file = None
                self._fsync_directory(state_file.parent)

            logger.debug(
                f"Saved sync state v{STATE_VERSION} with "
                f"{state.source_tree.size} source, "
                f"{state.destination_tree.size} destination "
                f"items to {state_file}"
            )
        except OSError as error:
            logger.warning(f"Failed to save sync state: {error}")
        finally:
            if tmp_file is not None:
                try:
                    tmp_file.unlink()
                except FileNotFoundError:
                    pass

    def clear_state(
        self, source_path: Path, destination_path: str, storage_id: Optional[int] = None
    ) -> bool:
        """Clear sync state for a sync pair.

        Args:
            source_path: Source directory path
            destination_path: Destination path
            storage_id: Optional storage ID to differentiate between storages

        Returns:
            True if state was cleared, False if no state existed
        """
        state_file = self._get_state_file(source_path, destination_path, storage_id)
        legacy_file = self._get_legacy_state_file(source_path, destination_path)
        cleared = False

        if state_file.exists():
            state_file.unlink()
            logger.debug(f"Cleared sync state at {state_file}")
            cleared = True

        # Also clear legacy file if different
        if legacy_file != state_file and legacy_file.exists():
            legacy_file.unlink()
            logger.debug(f"Cleared legacy sync state at {legacy_file}")
            cleared = True

        return cleared


def build_source_tree_from_files(source_files: list) -> SourceTree:
    """Build a SourceTree from a list of SourceFile objects.

    This function creates a SourceTree with proper file_id indexing
    for efficient rename detection.

    Args:
        source_files: List of SourceFile objects from DirectoryScanner.scan_source()

    Returns:
        SourceTree with all files indexed by path and file_id
    """
    tree = SourceTree()

    for source_file in source_files:
        item = SourceItemState(
            path=source_file.relative_path,
            size=source_file.size,
            mtime=source_file.mtime,
            file_id=source_file.file_id,
            item_type="file",
            device_id=source_file.device_id,
            creation_time=source_file.creation_time,
        )
        tree.add_item(item)

    return tree


def build_destination_tree_from_files(destination_files: list) -> DestinationTree:
    """Build a DestinationTree from a list of DestinationFile objects.

    This function creates a DestinationTree with proper ID indexing
    for efficient rename detection.

    Args:
        destination_files: List of DestinationFile objects from
                          DirectoryScanner.scan_destination()

    Returns:
        DestinationTree with all files indexed by path and ID
    """
    tree = DestinationTree()

    for destination_file in destination_files:
        item = DestinationItemState(
            path=destination_file.relative_path,
            size=destination_file.size,
            mtime=destination_file.mtime,
            id=destination_file.id,
            item_type="file",
            file_hash=destination_file.hash,
        )
        tree.add_item(item)

    return tree


def validate_state_against_current_files(
    state: SyncState,
    current_source_files: dict[str, Any],
    current_dest_files: dict[str, Any],
) -> set[str]:
    """Validate cached state against current file system state.

    This function checks if files that were marked as synced in the cached
    state still exist and have the same metadata. This is critical for
    detecting:
    - File deletions (file in state but not in current scan)
    - File modifications (file exists but size/mtime changed)

    A file is considered "still validly synced" only if:
    1. It exists in current source scan with same size and mtime
    2. It exists in current destination scan with same size
    3. Both conditions are met

    Args:
        state: Previously saved sync state
        current_source_files: Dict mapping relative_path -> SourceFile
        current_dest_files: Dict mapping relative_path -> DestinationFile

    Returns:
        Set of relative paths that are still validly synced (no changes detected)
    """
    validated_paths = set()

    # Get all paths that were synced in previous state
    synced_paths = state.get_synced_paths()

    for path in synced_paths:
        # Check source file
        source_valid = False
        if path in current_source_files:
            current_source = current_source_files[path]
            state_source = state.source_tree.get_by_path(path)

            if state_source:
                # File exists - check if metadata matches
                size_matches = current_source.size == state_source.size
                mtime_matches = abs(current_source.mtime - state_source.mtime) < 1.0
                source_valid = size_matches and mtime_matches

                if not source_valid:
                    logger.debug(
                        f"Source file changed: {path} "
                        f"(size: {state_source.size} -> {current_source.size}, "
                        f"mtime: {state_source.mtime} -> {current_source.mtime})"
                    )
            else:
                # State has v1 format without tree data - assume valid if file exists
                source_valid = True
        else:
            logger.debug(f"Source file deleted: {path}")

        # Check destination file
        dest_valid = False
        if path in current_dest_files:
            current_dest = current_dest_files[path]
            state_dest = state.destination_tree.get_by_path(path)

            if state_dest:
                # File exists - check if metadata matches
                size_matches = current_dest.size == state_dest.size
                dest_valid = size_matches

                if not dest_valid:
                    logger.debug(
                        f"Destination file changed: {path} "
                        f"(size: {state_dest.size} -> {current_dest.size})"
                    )
            else:
                # State has v1 format without tree data - assume valid if file exists
                dest_valid = True
        else:
            logger.debug(f"Destination file deleted: {path}")

        # Only consider file as still synced if both source and dest are valid
        if source_valid and dest_valid:
            validated_paths.add(path)

    invalidated_count = len(synced_paths) - len(validated_paths)
    if invalidated_count > 0:
        logger.info(
            f"State validation: {len(validated_paths)} files still synced, "
            f"{invalidated_count} files invalidated (deleted or modified)"
        )

    return validated_paths
