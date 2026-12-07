"""Sync pair definition for synchronizing source and destination paths."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .modes import SyncMode


@dataclass
class SyncPair:
    """Defines a synchronization pair between source and destination paths.

    A sync pair specifies a local source path, a destination interpreted by the
    storage adapter, a synchronization mode, and optional filtering settings.

    Example:
        >>> pair = SyncPair(
        ...     source=Path("/home/user/Documents"),
        ...     destination="Documents",
        ...     sync_mode=SyncMode.TWO_WAY,
        ... )
        >>> pair.alias = "documents"
        >>> pair.ignore = ["*.tmp", "*.log"]
    """

    source: Path
    """Source directory path to sync"""

    destination: str
    """Destination path (e.g., "/Documents" or "Documents")"""

    sync_mode: SyncMode
    """Synchronization mode (how files are synced)"""

    alias: Optional[str] = None
    """Optional application-level reference alias"""

    disable_source_trash: bool = False
    """If True, deleted source files are permanently deleted
    instead of moved to trash"""

    ignore: list[str] = field(default_factory=list)
    """List of glob patterns to ignore (e.g., ["*.log", "temp/*"])"""

    exclude_dot_files: bool = False
    """If True, exclude files and folders starting with dot"""

    storage_id: int = 0
    """Storage/workspace ID (0 for personal/default storage)"""

    parent_id: Optional[int] = None
    """Optional parent folder ID for uploads. If specified, files will be uploaded
    into this folder instead of creating/using a folder based on destination path."""

    @property
    def use_source_trash(self) -> bool:
        """Whether to use source trash for deleted files."""
        return not self.disable_source_trash

    def __post_init__(self) -> None:
        """Validate and normalize sync pair configuration."""
        if not isinstance(self.source, Path):
            raise TypeError("source must be a Path")
        if not isinstance(self.destination, str):
            raise TypeError("destination must be a string")
        if not isinstance(self.sync_mode, SyncMode):
            raise TypeError("sync_mode must be a SyncMode")
        if self.alias is not None and not isinstance(self.alias, str):
            raise TypeError("alias must be a string or None")
        if not isinstance(self.disable_source_trash, bool):
            raise TypeError("disable_source_trash must be a boolean")
        if not isinstance(self.ignore, list) or not all(
            isinstance(pattern, str) for pattern in self.ignore
        ):
            raise TypeError("ignore must be a list of strings")
        if not isinstance(self.exclude_dot_files, bool):
            raise TypeError("exclude_dot_files must be a boolean")
        if isinstance(self.storage_id, bool) or not isinstance(self.storage_id, int):
            raise TypeError("storage_id must be an integer")
        if self.parent_id is not None and (
            isinstance(self.parent_id, bool) or not isinstance(self.parent_id, int)
        ):
            raise TypeError("parent_id must be an integer or None")

        # Normalize destination path (remove leading/trailing slashes for consistency)
        # When destination is "/" or empty, files sync directly to destination root.
        # E.g., source/subdir/file.txt -> /subdir/file.txt (not /source/subdir/file.txt)
        if self.destination == "/":
            # Root directory - normalize to empty string (meaning destination root)
            self.destination = ""
        else:
            self.destination = self.destination.strip("/")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SyncPair":
        """Create a SyncPair from its canonical dictionary representation.

        Args:
            data: Dictionary with sync pair configuration

        Returns:
            SyncPair instance

        Raises:
        Raises:
            ValueError: If required fields are missing, unknown fields are present,
                or the sync mode is invalid.
            TypeError: If a field value has the wrong type.
        Examples:
            >>> data = {
            ...     "source": "/home/user/Documents",
            ...     "destination": "/Documents",
            ...     "syncMode": "twoWay",
            ...     "alias": "documents"
            ... }
            >>> pair = SyncPair.from_dict(data)
        """
        required_fields = ["source", "destination", "syncMode"]
        missing = [f for f in required_fields if f not in data]
        if missing:
            raise ValueError(f"Missing required fields: {', '.join(missing)}")

        allowed_fields = {
            "source",
            "destination",
            "syncMode",
            "alias",
            "disableSourceTrash",
            "ignore",
            "excludeDotFiles",
            "storageId",
            "parentId",
        }
        unknown_fields = set(data) - allowed_fields
        if unknown_fields:
            raise ValueError(f"Unknown fields: {', '.join(sorted(unknown_fields))}")

        return cls(
            source=Path(data["source"]),
            destination=data["destination"],
            sync_mode=SyncMode.from_string(data["syncMode"]),
            alias=data.get("alias"),
            disable_source_trash=data.get("disableSourceTrash", False),
            ignore=data.get("ignore", []),
            exclude_dot_files=data.get("excludeDotFiles", False),
            storage_id=data.get("storageId", 0),
            parent_id=data.get("parentId"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert SyncPair to dictionary for JSON serialization.

        Returns:
            Dictionary representation of sync pair.
            Uses POSIX-style paths (forward slashes) for cross-platform consistency.
        """
        return {
            "source": self.source.as_posix(),
            "destination": self.destination,
            "syncMode": self.sync_mode.value,
            "alias": self.alias,
            "disableSourceTrash": self.disable_source_trash,
            "ignore": self.ignore,
            "excludeDotFiles": self.exclude_dot_files,
            "storageId": self.storage_id,
            "parentId": self.parent_id,
        }

    def __str__(self) -> str:
        """String representation of sync pair.

        Uses POSIX-style paths for cross-platform consistency.
        """
        source_str = self.source.as_posix()
        if self.alias:
            return (
                f"{self.alias} ({source_str} "
                f"←{self.sync_mode.value}→ {self.destination})"
            )
        return f"{source_str} ←{self.sync_mode.value}→ {self.destination}"

    def __repr__(self) -> str:
        """Detailed representation of sync pair."""
        return (
            f"SyncPair(source={self.source.as_posix()}, "
            f"destination={self.destination}, "
            f"sync_mode={self.sync_mode}, alias={self.alias})"
        )
