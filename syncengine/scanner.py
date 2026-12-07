"""Directory scanning utilities for sync operations."""

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISREG
from typing import Any, Generic, Optional, TypeVar

from .constants import DEFAULT_IGNORE_FILE_NAME, DEFAULT_LOCAL_TRASH_DIR_NAME
from .ignore import IgnoreFileManager
from .protocols import FileEntryProtocol

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class ScanIssue:
    """An error encountered while scanning a local or remote path."""

    path: Path
    error: Exception


@dataclass
class ScanResult(Generic[T]):
    """Files returned by a scan and any paths that could not be observed."""

    files: list[T]
    issues: list[ScanIssue]

    @property
    def complete(self) -> bool:
        return not self.issues


@dataclass
class SourceFile:
    """Represents a source file with metadata."""

    path: Path
    """Absolute path to the file"""

    relative_path: str
    """Relative path (using forward slashes for cross-platform compatibility)"""

    size: int
    """File size in bytes"""

    mtime: float
    """Last modification time (Unix timestamp)"""

    file_id: int = 0
    """Filesystem file identifier (inode on Unix, file index on Windows).

    This value persists across renames on most filesystems, enabling
    rename detection by tracking the same file_id at a different path.
    """

    creation_time: Optional[float] = None
    """Creation time (Unix timestamp) if available"""

    @classmethod
    def from_path(cls, file_path: Path, base_path: Path) -> "SourceFile":
        """Create SourceFile from a path.

        Args:
            file_path: Absolute path to the file
            base_path: Base path for calculating relative paths

        Returns:
            SourceFile instance
        """
        stat = file_path.stat()
        # Use as_posix() to ensure forward slashes on all platforms
        relative_path = file_path.relative_to(base_path).as_posix()

        # Get creation time if available (platform-dependent)
        creation_time: Optional[float] = None
        # st_birthtime on macOS, st_ctime on Linux (though ctime is change time)
        stat_any: Any = stat  # Cast to Any to access platform-specific attributes
        if hasattr(stat_any, "st_birthtime"):
            creation_time = stat_any.st_birthtime

        return cls(
            path=file_path,
            relative_path=relative_path,
            size=stat.st_size,
            mtime=stat.st_mtime,
            file_id=stat.st_ino,
            creation_time=creation_time,
        )

    @classmethod
    def from_dir_entry(
        cls, entry: os.DirEntry, base_path: Path, stat_result: os.stat_result
    ) -> "SourceFile":
        """Create SourceFile from an os.DirEntry with pre-fetched stat.

        This is more efficient than from_path() because os.scandir() provides
        cached stat information on most platforms, avoiding extra syscalls.

        Args:
            entry: Directory entry from os.scandir()
            base_path: Base path for calculating relative paths
            stat_result: Pre-fetched stat result (cached or explicit)

        Returns:
            SourceFile instance
        """
        file_path = Path(entry.path)
        # Use as_posix() to ensure forward slashes on all platforms
        relative_path = file_path.relative_to(base_path).as_posix()

        # Get creation time if available (platform-dependent)
        creation_time: Optional[float] = None
        stat_any: Any = stat_result
        if hasattr(stat_any, "st_birthtime"):
            creation_time = stat_any.st_birthtime

        return cls(
            path=file_path,
            relative_path=relative_path,
            size=stat_result.st_size,
            mtime=stat_result.st_mtime,
            file_id=stat_result.st_ino,
            creation_time=creation_time,
        )

    @classmethod
    def from_scandir_fast(
        cls,
        entry: os.DirEntry,
        base_path_str: str,
        base_path_len: int,
    ) -> "SourceFile":
        """Create SourceFile from os.DirEntry with minimal overhead.

        This is the fastest path - uses string operations instead of Path objects
        where possible, and uses cached stat from scandir.

        Args:
            entry: Directory entry from os.scandir()
            base_path_str: Base path as string (with trailing separator)
            base_path_len: Length of base_path_str for slicing

        Returns:
            SourceFile instance
        """
        # Get stat - cached on most platforms from scandir
        stat_result = entry.stat(follow_symlinks=False)

        # Calculate relative path using string slicing (faster than Path operations)
        # entry.path is absolute, remove base_path prefix
        rel_path = entry.path[base_path_len:]
        # Convert backslashes to forward slashes for cross-platform compatibility
        if os.sep != "/":
            rel_path = rel_path.replace(os.sep, "/")

        # Get creation time if available (platform-dependent)
        creation_time: Optional[float] = None
        stat_any: Any = stat_result
        if hasattr(stat_any, "st_birthtime"):
            creation_time = stat_any.st_birthtime

        return cls(
            path=Path(entry.path),
            relative_path=rel_path,
            size=stat_result.st_size,
            mtime=stat_result.st_mtime,
            file_id=stat_result.st_ino,
            creation_time=creation_time,
        )

    @classmethod
    def from_stat_fast(
        cls,
        abs_path_str: str,
        relative_path: str,
        stat_result: os.stat_result,
    ) -> "SourceFile":
        """Create SourceFile from pre-computed path strings and stat.

        This is the fastest path for os.walk() based scanning - all path
        computations are done externally with string operations.

        Args:
            abs_path_str: Absolute path as string
            relative_path: Pre-computed relative path (forward slashes)
            stat_result: Pre-fetched stat result

        Returns:
            SourceFile instance
        """
        # Get creation time if available (platform-dependent)
        creation_time: Optional[float] = None
        stat_any: Any = stat_result
        if hasattr(stat_any, "st_birthtime"):
            creation_time = stat_any.st_birthtime

        return cls(
            path=Path(abs_path_str),
            relative_path=relative_path,
            size=stat_result.st_size,
            mtime=stat_result.st_mtime,
            file_id=stat_result.st_ino,
            creation_time=creation_time,
        )


@dataclass
class DestinationFile:
    """Represents a destination file with metadata.

    This class wraps a FileEntryProtocol to provide a consistent interface
    for destination files regardless of the underlying storage service.
    """

    entry: FileEntryProtocol
    """Destination file entry from storage API"""

    relative_path: str
    """Relative path in the destination filesystem"""

    @property
    def size(self) -> int:
        """File size in bytes."""
        return self.entry.file_size

    @property
    def mtime(self) -> Optional[float]:
        """Last modification time (Unix timestamp)."""
        if self.entry.updated_at:
            # Parse ISO timestamp string to datetime then to Unix timestamp

            try:
                # Handle various ISO formats
                timestamp_str = self.entry.updated_at
                if timestamp_str.endswith("Z"):
                    timestamp_str = timestamp_str[:-1] + "+00:00"
                dt = datetime.fromisoformat(timestamp_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except (ValueError, AttributeError):
                return None
        return None

    @property
    def id(self) -> int:
        """Destination file entry ID."""
        return self.entry.id

    @property
    def hash(self) -> str:
        """Content hash for comparison, never a download address."""
        return self.entry.hash

    def get_download_identifier(self) -> str:
        """Return the remote address used by the storage download API.

        New adapters should provide ``entry.download_id``. For compatibility,
        entries without it continue to use a non-empty ``entry.hash``. The hash
        remains content metadata and is never the preferred address.

        Raises:
            ValueError: If neither a download ID nor a legacy hash is available.
        """
        download_id = getattr(self.entry, "download_id", None)
        if isinstance(download_id, str) and download_id:
            return download_id
        if self.entry.hash:
            return self.entry.hash
        raise ValueError(
            f"Destination entry {self.id} has no download identifier or legacy hash"
        )


class DirectoryScanner:
    """Scans directories and builds file lists.

    Supports a documented gitignore-like pattern subset, not full Git semantics.
    When scanning a directory, any ignore file (e.g., .syncignore) in that directory
    or its subdirectories will be loaded and applied hierarchically.
    The fast os.walk scanner is the default. Set use_recursive_fallback=True to select
    the recursive scandir implementation.

    Examples:
        >>> scanner = DirectoryScanner()
        >>> files = scanner.scan_source(Path("/sync/folder"))
        >>> # Files matching patterns in ignore file are excluded

        >>> # With CLI patterns
        >>> scanner = DirectoryScanner(ignore_patterns=["*.tmp", "cache/*"])
        >>> files = scanner.scan_source(Path("/sync/folder"))
    """

    def __init__(
        self,
        ignore_patterns: Optional[list[str]] = None,
        exclude_dot_files: bool = False,
        use_ignore_files: bool = True,
        ignore_file_name: str = DEFAULT_IGNORE_FILE_NAME,
        local_trash_dir_name: str = DEFAULT_LOCAL_TRASH_DIR_NAME,
        use_recursive_fallback: bool = False,
    ):
        """Initialize directory scanner.

        Args:
            ignore_patterns: List of glob patterns to ignore (e.g., ["*.log", "temp/*"])
            exclude_dot_files: Whether to exclude files/folders starting with dot
            use_ignore_files: Whether to load ignore files from directories
            ignore_file_name: Name of the ignore file (default: ".syncignore")
            use_recursive_fallback: Enable recursive scandir fallback (default: False).
        """
        self.ignore_patterns = ignore_patterns or []
        self.exclude_dot_files = exclude_dot_files
        self.use_ignore_files = use_ignore_files
        self.ignore_file_name = ignore_file_name
        self.local_trash_dir_name = local_trash_dir_name
        self.use_recursive_fallback = use_recursive_fallback
        self._ignore_manager: Optional[IgnoreFileManager] = None

    def _init_ignore_manager(self, base_path: Path) -> IgnoreFileManager:
        """Initialize the ignore file manager for a scan.

        Args:
            base_path: Root directory of the scan

        Returns:
            IgnoreFileManager instance
        """
        manager = IgnoreFileManager(
            base_path=base_path,
            ignore_file_name=self.ignore_file_name,
            local_trash_dir_name=self.local_trash_dir_name,
        )

        # Load CLI patterns first (they apply globally)
        if self.ignore_patterns:
            manager.load_cli_patterns(self.ignore_patterns)

        return manager

    def should_ignore(
        self,
        path: Path,
        base_path: Path,
        is_dir: bool = False,
    ) -> bool:
        """Check if a path should be ignored based on patterns.

        Args:
            path: Path to check
            base_path: Base path for relative path calculation
            is_dir: Whether the path is a directory

        Returns:
            True if path should be ignored
        """
        return self._should_ignore_name(path.name, path, base_path, is_dir)

    def _should_ignore_name(
        self,
        name: str,
        path: Path,
        base_path: Path,
        is_dir: bool = False,
    ) -> bool:
        """Check if a path should be ignored based on patterns.

        Internal method that takes name separately to avoid extra Path operations.

        Args:
            name: File or directory name
            path: Full path to check
            base_path: Base path for relative path calculation
            is_dir: Whether the path is a directory

        Returns:
            True if path should be ignored
        """
        # Never ignore the ignore file itself from scanning perspective
        # (but it won't be synced as it starts with .)
        if name == self.ignore_file_name:
            return True

        # Check dot files (but allow ignore file to be read)
        if self.exclude_dot_files and name.startswith("."):
            return True

        # Check using ignore manager if available
        if self._ignore_manager is not None:
            relative_path = path.relative_to(base_path).as_posix()
            if self._ignore_manager.is_ignored(relative_path, is_dir=is_dir):
                logger.debug(f"Ignoring (from rules): {relative_path}")
                return True

        return False

    def _should_ignore_fast(
        self,
        name: str,
        relative_path: str,
        is_dir: bool = False,
    ) -> bool:
        """Fast ignore check using pre-computed relative path string.

        This is the optimized version that avoids Path operations entirely.

        Args:
            name: File or directory name
            relative_path: Pre-computed relative path (forward slashes)
            is_dir: Whether the path is a directory

        Returns:
            True if path should be ignored
        """
        # Never ignore the ignore file itself from scanning perspective
        if name == self.ignore_file_name:
            return True

        # Check dot files
        if self.exclude_dot_files and name.startswith("."):
            return True

        # Check using ignore manager if available
        if self._ignore_manager is not None:
            if self._ignore_manager.is_ignored(relative_path, is_dir=is_dir):
                return True

        return False

    def scan_source(
        self, directory: Path, base_path: Optional[Path] = None
    ) -> list[SourceFile]:
        """Scan a source directory and return discovered files."""
        return self.scan_source_with_health(directory, base_path).files

    def scan_source_with_health(
        self, directory: Path, base_path: Optional[Path] = None
    ) -> ScanResult[SourceFile]:
        """Scan a source directory and retain any access or stat errors."""
        if base_path is None:
            base_path = directory
            if self.use_ignore_files:
                self._ignore_manager = self._init_ignore_manager(base_path)
            else:
                self._ignore_manager = None
                if self.ignore_patterns:
                    self._ignore_manager = IgnoreFileManager(
                        base_path=base_path,
                        ignore_file_name=self.ignore_file_name,
                    )
                    self._ignore_manager.load_cli_patterns(self.ignore_patterns)

        if self.use_recursive_fallback:
            return self._scan_source_recursive_with_health(directory, base_path)
        return self._scan_source_fast_with_health(directory, base_path)

    def _scan_source_fast_with_health(
        self, directory: Path, base_path: Path
    ) -> ScanResult[SourceFile]:
        """Scan with os.walk while recording paths that could not be observed."""
        files: list[SourceFile] = []
        issues: list[ScanIssue] = []

        base_path_str = str(base_path)
        if not base_path_str.endswith(os.sep):
            base_path_str += os.sep
        base_len = len(base_path_str)
        use_posix = os.sep != "/"

        def record_walk_error(error: OSError) -> None:
            path = Path(error.filename) if error.filename else directory
            issues.append(ScanIssue(path, error))

        try:
            for dirpath, dirnames, filenames in os.walk(
                str(directory),
                topdown=True,
                followlinks=False,
                onerror=record_walk_error,
            ):
                if len(dirpath) > base_len:
                    dir_rel_path = dirpath[base_len:]
                    if use_posix:
                        dir_rel_path = dir_rel_path.replace(os.sep, "/")
                else:
                    dir_rel_path = ""

                if self.use_ignore_files and self._ignore_manager is not None:
                    ignore_file = os.path.join(dirpath, self.ignore_file_name)
                    if os.path.isfile(ignore_file):
                        self._ignore_manager.load_from_file_path(ignore_file)

                dirs_to_remove = []
                for dirname in dirnames:
                    subdir_rel = (
                        f"{dir_rel_path}/{dirname}" if dir_rel_path else dirname
                    )
                    if self._should_ignore_fast(dirname, subdir_rel, is_dir=True):
                        dirs_to_remove.append(dirname)

                for dirname in dirs_to_remove:
                    dirnames.remove(dirname)

                for filename in filenames:
                    if filename == self.ignore_file_name:
                        continue

                    file_rel_path = (
                        f"{dir_rel_path}/{filename}" if dir_rel_path else filename
                    )
                    if self._should_ignore_fast(filename, file_rel_path, is_dir=False):
                        continue

                    abs_path = os.path.join(dirpath, filename)
                    try:
                        stat_result = os.stat(abs_path, follow_symlinks=False)
                        if not S_ISREG(stat_result.st_mode):
                            continue
                        files.append(
                            SourceFile.from_stat_fast(
                                abs_path, file_rel_path, stat_result
                            )
                        )
                    except OSError as error:
                        issues.append(ScanIssue(Path(abs_path), error))
        except OSError as error:
            path = Path(error.filename) if error.filename else directory
            issues.append(ScanIssue(path, error))

        return ScanResult(files, issues)

    def _scan_source_recursive_with_health(
        self, directory: Path, base_path: Path
    ) -> ScanResult[SourceFile]:
        """Recursively scan a source directory and retain access errors."""
        result = ScanResult[SourceFile](files=[], issues=[])

        try:
            if self.use_ignore_files and self._ignore_manager is not None:
                self._ignore_manager.load_from_directory(directory)

            with os.scandir(directory) as entries:
                for entry in entries:
                    item_path = Path(entry.path)
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_file = entry.is_file(follow_symlinks=False)
                        if self._should_ignore_name(
                            entry.name, item_path, base_path, is_dir=is_dir
                        ):
                            continue

                        if is_file:
                            stat_result = entry.stat(follow_symlinks=False)
                            result.files.append(
                                SourceFile.from_dir_entry(entry, base_path, stat_result)
                            )
                        elif is_dir:
                            child_result = self._scan_source_recursive_with_health(
                                item_path, base_path
                            )
                            result.files.extend(child_result.files)
                            result.issues.extend(child_result.issues)
                    except OSError as error:
                        result.issues.append(ScanIssue(item_path, error))
        except OSError as error:
            result.issues.append(ScanIssue(directory, error))

        return result

    def scan_source_single_level(
        self,
        directory: Path,
        base_path: Optional[Path] = None,
    ) -> tuple[list[SourceFile], list[str]]:
        """Scan one directory level and return files and child paths."""
        result, subdirs = self.scan_source_single_level_with_health(
            directory, base_path
        )
        return result.files, subdirs

    def scan_source_single_level_with_health(
        self,
        directory: Path,
        base_path: Optional[Path] = None,
    ) -> tuple[ScanResult[SourceFile], list[str]]:
        """Scan one level and retain any paths that could not be observed."""
        if base_path is None:
            base_path = directory

        if self._ignore_manager is None or (
            self._ignore_manager.base_path is not None
            and self._ignore_manager.base_path != base_path
        ):
            if self.use_ignore_files:
                self._ignore_manager = self._init_ignore_manager(base_path)
            elif self.ignore_patterns:
                self._ignore_manager = IgnoreFileManager(
                    base_path=base_path,
                    ignore_file_name=self.ignore_file_name,
                )
                self._ignore_manager.load_cli_patterns(self.ignore_patterns)

        files: list[SourceFile] = []
        issues: list[ScanIssue] = []
        subdirs: list[str] = []
        base_path_str = str(base_path)
        if not base_path_str.endswith(os.sep):
            base_path_str += os.sep
        base_len = len(base_path_str)
        use_posix = os.sep != "/"
        dir_str = str(directory)
        if len(dir_str) > base_len:
            dir_rel_path = dir_str[base_len:]
            if use_posix:
                dir_rel_path = dir_rel_path.replace(os.sep, "/")
        else:
            dir_rel_path = ""

        try:
            if self.use_ignore_files and self._ignore_manager is not None:
                ignore_file = os.path.join(dir_str, self.ignore_file_name)
                if os.path.isfile(ignore_file):
                    self._ignore_manager.load_from_file_path(ignore_file)

            with os.scandir(directory) as entries:
                for entry in entries:
                    item_path = Path(entry.path)
                    try:
                        name = entry.name
                        if name == self.ignore_file_name:
                            continue
                        rel_path = f"{dir_rel_path}/{name}" if dir_rel_path else name
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_file = entry.is_file(follow_symlinks=False)
                        if self._should_ignore_fast(name, rel_path, is_dir=is_dir):
                            continue

                        if is_file:
                            stat_result = entry.stat(follow_symlinks=False)
                            if S_ISREG(stat_result.st_mode):
                                files.append(
                                    SourceFile.from_stat_fast(
                                        entry.path, rel_path, stat_result
                                    )
                                )
                        elif is_dir:
                            subdirs.append(rel_path)
                    except OSError as error:
                        issues.append(ScanIssue(item_path, error))
        except OSError as error:
            issues.append(ScanIssue(directory, error))

        return ScanResult(files, issues), subdirs

    def scan_destination(
        self, entries_with_paths: list[tuple[FileEntryProtocol, str]]
    ) -> list[DestinationFile]:
        """Process destination file entries into DestinationFile objects.

        Args:
            entries_with_paths: List of (FileEntry, relative_path) tuples from API

        Returns:
            List of DestinationFile objects
        """
        destination_files: list[DestinationFile] = []

        for entry, rel_path in entries_with_paths:
            # Only include files, not folders
            if entry.type != "folder":
                destination_file = DestinationFile(entry=entry, relative_path=rel_path)
                destination_files.append(destination_file)

        return destination_files
