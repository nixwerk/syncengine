"""File comparison logic for sync operations."""

import hashlib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from .models import ComparisonMode
from .modes import SyncMode
from .scanner import DestinationFile, SourceFile, SourceIdentity
from .state import DestinationTree, SourceItemState, SourceTree


def _compute_hash(path: Path, algorithm: str, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.new(algorithm, usedforsecurity=False)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _compute_md5(path: Path, chunk_size: int = 1024 * 1024) -> str:
    return _compute_hash(path, "md5", chunk_size)


if TYPE_CHECKING:
    from .modes import InitialSyncPreference


class SyncAction(str, Enum):
    """Actions that can be taken during sync."""

    UPLOAD = "upload"
    """Upload source file to destination"""

    DOWNLOAD = "download"
    """Download destination file to source"""

    DELETE_SOURCE = "delete_source"
    """Delete source file"""

    DELETE_DESTINATION = "delete_destination"
    """Delete destination file"""

    RENAME_SOURCE = "rename_source"
    """Rename/move source file (detected via destination rename)"""

    RENAME_DESTINATION = "rename_destination"
    """Rename/move destination file (detected via source rename)"""

    SKIP = "skip"
    """Skip file (no action needed)"""

    CONFLICT = "conflict"
    """File conflict detected"""


@dataclass
class SyncDecision:
    """Represents a decision about how to sync a file."""

    action: SyncAction
    """Action to take"""

    reason: str
    """Human-readable reason for this decision"""

    source_file: Optional[SourceFile]
    """Source file (if exists)"""

    destination_file: Optional[DestinationFile]
    """Destination file (if exists)"""

    relative_path: str
    """Relative path of the file"""

    old_path: Optional[str] = None
    """For rename operations: the previous path of the file"""

    new_path: Optional[str] = None
    """For rename operations: the new path of the file"""


class FileComparator:
    """Compares source and destination files to determine sync actions.

    For bidirectional sync modes (TWO_WAY), the comparator can use previous
    sync state to determine whether a file that exists only on one side is
    a new file or was deleted from the other side.

    Rename detection uses file_id (for source files) and id (for destination files)
    to detect when a file has been moved/renamed rather than deleted+created.
    This enables efficient rename operations instead of re-uploading/downloading.
    """

    def __init__(
        self,
        sync_mode: SyncMode,
        previous_synced_files: Optional[set[str]] = None,
        previous_source_tree: Optional[SourceTree] = None,
        previous_destination_tree: Optional[DestinationTree] = None,
        force_upload: bool = False,
        force_download: bool = False,
        is_initial_sync: bool = False,
        initial_sync_preference: Optional["InitialSyncPreference"] = None,
        comparison_mode: ComparisonMode = ComparisonMode.HASH_THEN_MTIME,
        force_upload_paths: Optional[set[str]] = None,
        supports_stable_entry_id: bool = True,
        supports_move: bool = True,
        supports_modification_time: bool = True,
        content_hash_algorithm: Optional[str] = "md5",
    ):
        """Initialize file comparator.

        Args:
            sync_mode: Sync mode to use for comparison
            previous_synced_files: Set of relative paths that were synced
                                  in the previous sync operation. Used for
                                  deletion detection in TWO_WAY mode.
            previous_source_tree: Previous source tree state for rename detection.
                                Contains file_id -> path mapping.
            previous_destination_tree: Previous destination tree state for rename
                                      detection. Contains id -> path mapping.
            force_upload: If True, bypass hash/size comparison and always upload
                         source files (even if they match destination)
            force_download: If True, bypass hash/size comparison and always download
                           destination files (even if they match source)
            is_initial_sync: True if this is the first sync with no prior state
            initial_sync_preference: How to handle files on only one side during
                                    initial sync (only applies if is_initial_sync=True
                                    and sync_mode=TWO_WAY)
            comparison_mode: How to compare files (hash, size, mtime). Defaults
                           to HASH_THEN_MTIME for backward compatibility.
            force_upload_paths: Relative paths to upload regardless of comparison.
        """
        self.sync_mode = sync_mode
        self.comparison_mode = comparison_mode
        self.previous_synced_files = previous_synced_files or set()
        self.previous_source_tree = previous_source_tree
        self.previous_destination_tree = previous_destination_tree
        self.force_upload = force_upload
        self.force_upload_paths = force_upload_paths or set()
        self.force_download = force_download
        self.is_initial_sync = is_initial_sync
        self.initial_sync_preference = initial_sync_preference
        self.supports_stable_entry_id = supports_stable_entry_id
        self.supports_move = supports_move
        self.supports_modification_time = supports_modification_time
        self.content_hash_algorithm = content_hash_algorithm

        # Track detected renames to avoid processing them twice
        self._source_renames: dict[SourceIdentity, tuple[str, str]] = {}
        self._destination_renames: dict[int, str] = {}  # id -> new_path
        self._handled_rename_old_paths: set[str] = set()

    def compare_files(
        self,
        source_files: dict[str, SourceFile],
        destination_files: dict[str, DestinationFile],
    ) -> list[SyncDecision]:
        """Compare source and destination files and determine sync actions.

        Args:
            source_files: Dictionary mapping relative_path to SourceFile
            destination_files: Dictionary mapping relative_path to DestinationFile

        Returns:
            List of SyncDecision objects
        """
        decisions: list[SyncDecision] = []

        # First pass: detect renames by comparing with previous state
        if self.sync_mode == SyncMode.TWO_WAY:
            self._detect_renames(source_files, destination_files)

        # Get all unique paths
        all_paths = set(source_files.keys()) | set(destination_files.keys())

        for path in sorted(all_paths):
            # Skip if this path was already handled as old path of a rename
            if path in self._handled_rename_old_paths:
                continue

            source_file = source_files.get(path)
            destination_file = destination_files.get(path)

            decision = self._compare_single_file(
                path, source_file, destination_file, source_files, destination_files
            )
            decisions.append(decision)

        return decisions

    def compare_file(
        self,
        path: str,
        source_file: Optional[SourceFile],
        destination_file: Optional[DestinationFile],
    ) -> SyncDecision:
        """Compare one path without snapshot-wide rename detection."""
        return self._compare_single_file(path, source_file, destination_file)

    @staticmethod
    def _source_identity_matches(
        previous: SourceItemState, current: SourceFile
    ) -> bool:
        """Require matching birth time or unchanged metadata when unavailable."""
        if previous.creation_time is not None or current.creation_time is not None:
            return (
                previous.creation_time is not None
                and previous.creation_time == current.creation_time
            )
        return previous.size == current.size and previous.mtime == current.mtime

    def _detect_renames(
        self,
        source_files: dict[str, SourceFile],
        destination_files: dict[str, DestinationFile],
    ) -> None:
        """Detect renames by comparing current files with previous state.

        Source renames require unique device/inode identities. Birth time must
        match when available; otherwise size and modification time must be
        unchanged. Duplicate hard-link identities, reused inodes with changed
        birth time, and identities with changed fallback metadata are not
        inferred.
        Destination renames use stable entry IDs.

        Args:
            source_files: Current source files
            destination_files: Current destination files
        """
        # Detect source renames only for unique, matching filesystem identities.
        if self.previous_source_tree:
            previous_by_device_and_id: dict[tuple[int, int], list[SourceItemState]] = {}
            for previous in self.previous_source_tree.tree.values():
                identity = (previous.device_id, previous.file_id)
                previous_by_device_and_id.setdefault(identity, []).append(previous)

            current_by_device_and_id: dict[tuple[int, int], list[SourceFile]] = {}
            for current in source_files.values():
                identity = (current.device_id, current.file_id)
                current_by_device_and_id.setdefault(identity, []).append(current)

            for identity, previous_files in previous_by_device_and_id.items():
                current_files = current_by_device_and_id.get(identity, [])
                if (
                    identity[1] == 0
                    or len(previous_files) != 1
                    or len(current_files) != 1
                ):
                    continue

                previous = previous_files[0]
                current = current_files[0]
                if (
                    previous.path != current.relative_path
                    and self._source_identity_matches(previous, current)
                ):
                    self._source_renames[current.identity] = (
                        previous.path,
                        current.relative_path,
                    )
        # Detect destination renames (same id, different path)
        if self.previous_destination_tree and self.supports_stable_entry_id:
            # Build current id -> path mapping
            current_dest_by_id = {
                f.id: f.relative_path for f in destination_files.values()
            }

            for dest_id, prev_dest_state in self.previous_destination_tree.ids.items():
                if dest_id in current_dest_by_id:
                    current_path = current_dest_by_id[dest_id]
                    prev_path = prev_dest_state.path
                    if current_path != prev_path:
                        # Destination rename detected!
                        self._destination_renames[dest_id] = current_path

    def _files_match_by_comparison_mode(
        self,
        source_file: SourceFile,
        destination_file: DestinationFile,
    ) -> tuple[bool, str]:
        """Check whether files match under the configured comparison mode."""
        if self.comparison_mode == ComparisonMode.SIZE_ONLY:
            if source_file.size == destination_file.size:
                return True, "Files are identical (same size)"
            return (
                False,
                f"Different sizes ({source_file.size} vs {destination_file.size})",
            )

        if self.comparison_mode == ComparisonMode.SIZE_AND_MTIME:
            if source_file.size != destination_file.size:
                return (
                    False,
                    f"Different sizes ({source_file.size} vs {destination_file.size})",
                )
            if destination_file.mtime is None:
                raise ValueError(
                    "SIZE_AND_MTIME mode requires destination mtime for "
                    f"{source_file.path}"
                )
            if abs(source_file.mtime - destination_file.mtime) < 2:
                return True, "Files are identical (same size and mtime)"
            return False, "Different modification times"

        if self.comparison_mode == ComparisonMode.MTIME_ONLY:
            if destination_file.mtime is None:
                raise ValueError(
                    f"MTIME_ONLY mode requires destination mtime for {source_file.path}"
                )
            if abs(source_file.mtime - destination_file.mtime) < 2:
                return True, "Files are identical (same mtime)"
            return False, "Different modification times"

        if self.comparison_mode == ComparisonMode.HASH_ONLY:
            if not destination_file.hash:
                raise ValueError(
                    f"HASH_ONLY mode requires destination hash for {source_file.path}"
                )
            if not self.content_hash_algorithm:
                raise ValueError("HASH_ONLY mode requires a content hash algorithm")
            try:
                source_hash = _compute_hash(
                    source_file.path, self.content_hash_algorithm
                )
            except OSError as error:
                return False, f"Cannot read source file: {error}"
            if source_hash == destination_file.hash:
                return True, "Files are identical (same hash)"
            return False, "Content differs (hash mismatch)"

        if source_file.size != destination_file.size:
            return (
                False,
                f"Different sizes ({source_file.size} vs {destination_file.size})",
            )

        if destination_file.hash and self.content_hash_algorithm:
            try:
                source_hash = _compute_hash(
                    source_file.path, self.content_hash_algorithm
                )
            except OSError as error:
                return False, f"Cannot read source file: {error}"
            if source_hash != destination_file.hash:
                return False, "Content differs (hash mismatch)"
            return True, "Files are identical (same size and hash)"

        if not self.supports_modification_time or destination_file.mtime is None:
            return (
                False,
                "Cannot verify content: no compatible hash or destination mtime",
            )
        if abs(source_file.mtime - destination_file.mtime) < 2:
            return True, "Files are identical (same size and mtime)"
        return False, "Different modification times"

    def _compare_single_file(
        self,
        path: str,
        source_file: Optional[SourceFile],
        destination_file: Optional[DestinationFile],
        source_files: Optional[dict[str, SourceFile]] = None,
        destination_files: Optional[dict[str, DestinationFile]] = None,
    ) -> SyncDecision:
        """Compare a single file and determine action.

        Args:
            path: Relative path of the file
            source_file: Source file (if exists)
            destination_file: Destination file (if exists)
            source_files: All source files (for rename lookup)
            destination_files: All destination files (for rename lookup)

        Returns:
            SyncDecision for this file
        """
        # Case 1: File exists in both locations
        if source_file and destination_file:
            return self._compare_existing_files(path, source_file, destination_file)

        # Case 2: File only exists at source
        if source_file and not destination_file:
            return self._handle_source_only(
                path, source_file, source_files or {}, destination_files or {}
            )

        # Case 3: File only exists at destination
        if destination_file and not source_file:
            return self._handle_destination_only(
                path, destination_file, source_files or {}, destination_files or {}
            )

        # Should never happen
        return SyncDecision(
            action=SyncAction.SKIP,
            reason="No file found",
            source_file=None,
            destination_file=None,
            relative_path=path,
        )

    def _check_initial_sync_preference(
        self,
        path: str,
        source_file: SourceFile,
        destination_file: DestinationFile,
    ) -> Optional[SyncDecision]:
        """Check initial sync preference for files on both sides.

        Returns a SyncDecision if preference applies, None otherwise.
        """
        if not (
            self.sync_mode == SyncMode.TWO_WAY
            and self.is_initial_sync
            and self.initial_sync_preference
        ):
            return None

        from .modes import InitialSyncPreference

        # For DESTINATION_WINS, download if files differ
        if self.initial_sync_preference == InitialSyncPreference.DESTINATION_WINS:
            if source_file.size != destination_file.size:
                return SyncDecision(
                    action=SyncAction.DOWNLOAD,
                    reason=(
                        "Initial sync (DESTINATION_WINS): "
                        "downloading destination version"
                    ),
                    source_file=source_file,
                    destination_file=destination_file,
                    relative_path=path,
                )
            # Check hash if sizes match
            if destination_file.hash and self.content_hash_algorithm:
                if not self._files_match_by_hash(source_file, destination_file):
                    return SyncDecision(
                        action=SyncAction.DOWNLOAD,
                        reason="Initial sync (DESTINATION_WINS): content differs",
                        source_file=source_file,
                        destination_file=destination_file,
                        relative_path=path,
                    )

        # For SOURCE_WINS, upload if files differ
        elif self.initial_sync_preference == InitialSyncPreference.SOURCE_WINS:
            if source_file.size != destination_file.size:
                return SyncDecision(
                    action=SyncAction.UPLOAD,
                    reason="Initial sync (SOURCE_WINS): uploading source version",
                    source_file=source_file,
                    destination_file=destination_file,
                    relative_path=path,
                )
            # Check hash if sizes match
            if destination_file.hash and self.content_hash_algorithm:
                if not self._files_match_by_hash(source_file, destination_file):
                    return SyncDecision(
                        action=SyncAction.UPLOAD,
                        reason="Initial sync (SOURCE_WINS): content differs",
                        source_file=source_file,
                        destination_file=destination_file,
                        relative_path=path,
                    )

        # For MERGE, use normal comparison logic
        return None

    def _files_match_by_hash(
        self, source_file: SourceFile, destination_file: DestinationFile
    ) -> bool:
        """Check if source and destination content hashes match."""
        if not destination_file.hash or not self.content_hash_algorithm:
            return False
        try:
            return (
                _compute_hash(source_file.path, self.content_hash_algorithm)
                == destination_file.hash
            )
        except OSError:
            return False

    def _compare_existing_files(
        self, path: str, source_file: SourceFile, destination_file: DestinationFile
    ) -> SyncDecision:
        """Compare files that exist in both locations.

        Comparison logic:
        1. Check force flags first - bypass comparison if set
        2. Compare sizes - if different, files are definitely different
        3. If sizes match, compare hashes if available (destination has hash)
        4. If hash not available, fall back to mtime comparison
        """
        # Force upload: always upload source file regardless of comparison
        if (
            self.force_upload or path in self.force_upload_paths
        ) and self.sync_mode.allows_upload:
            return SyncDecision(
                action=SyncAction.UPLOAD,
                reason="Force upload: bypassing comparison",
                source_file=source_file,
                destination_file=destination_file,
                relative_path=path,
            )

        # Force download: always download destination file regardless of comparison
        if self.force_download and self.sync_mode.allows_download:
            return SyncDecision(
                action=SyncAction.DOWNLOAD,
                reason="Force download: bypassing comparison",
                source_file=source_file,
                destination_file=destination_file,
                relative_path=path,
            )

        initial_sync_decision = self._check_initial_sync_preference(
            path, source_file, destination_file
        )
        if initial_sync_decision is not None:
            return initial_sync_decision

        # PHASE 1: Use comparison mode to check if files match
        # The comparison mode (SIZE_ONLY, HASH_ONLY, etc.) determines WHAT to compare
        # to decide if files are identical.
        files_match, reason = self._files_match_by_comparison_mode(
            source_file, destination_file
        )

        if files_match:
            # Files are identical according to comparison mode
            return SyncDecision(
                action=SyncAction.SKIP,
                reason=reason,
                source_file=source_file,
                destination_file=destination_file,
                relative_path=path,
            )

        # PHASE 2: Files don't match - determine sync direction
        # Strategy depends on whether the comparison mode allows mtime-based decisions

        if self.comparison_mode in (
            ComparisonMode.SIZE_ONLY,
            ComparisonMode.HASH_ONLY,
        ) or (
            self.comparison_mode == ComparisonMode.HASH_THEN_MTIME
            and not self.supports_modification_time
        ):
            # These modes are chosen when mtime is UNRELIABLE
            # (e.g., encrypted vault where mtime = upload time, not file mtime)
            # Cannot use mtime to determine direction - use sync mode instead

            if self.sync_mode == SyncMode.TWO_WAY:
                # Can't determine which file is newer without mtime - CONFLICT
                return SyncDecision(
                    action=SyncAction.CONFLICT,
                    reason=f"{reason} (cannot determine newer file)",
                    source_file=source_file,
                    destination_file=destination_file,
                    relative_path=path,
                )

            elif self.sync_mode.allows_upload:
                # One-way sync to destination: prefer source
                return SyncDecision(
                    action=SyncAction.UPLOAD,
                    reason=f"{reason} (sync mode prefers source)",
                    source_file=source_file,
                    destination_file=destination_file,
                    relative_path=path,
                )

            elif self.sync_mode.allows_download:
                # One-way sync from destination: prefer destination
                return SyncDecision(
                    action=SyncAction.DOWNLOAD,
                    reason=f"{reason} (sync mode prefers destination)",
                    source_file=source_file,
                    destination_file=destination_file,
                    relative_path=path,
                )

            # Can't sync due to mode restrictions
            return SyncDecision(
                action=SyncAction.SKIP,
                reason=f"{reason} (sync mode prevents action)",
                source_file=source_file,
                destination_file=destination_file,
                relative_path=path,
            )

        else:
            # HASH_THEN_MTIME, MTIME_ONLY, SIZE_AND_MTIME: mtime is reliable
            # Use mtime to determine which file is newer

            if destination_file.mtime is None:
                # No destination mtime - can't determine which is newer
                # Prefer source for safety (avoids data loss)
                if self.sync_mode.allows_upload:
                    return SyncDecision(
                        action=SyncAction.UPLOAD,
                        reason=f"{reason} (destination mtime unavailable)",
                        source_file=source_file,
                        destination_file=destination_file,
                        relative_path=path,
                    )
                elif self.sync_mode.allows_download:
                    # Download mode but can't determine which is newer - skip
                    return SyncDecision(
                        action=SyncAction.SKIP,
                        reason=f"{reason} (cannot determine which is newer)",
                        source_file=source_file,
                        destination_file=destination_file,
                        relative_path=path,
                    )

            # Compare modification times to determine which file is newer
            source_mtime = source_file.mtime
            # At this point, destination_mtime is not None (checked above)
            assert destination_file.mtime is not None
            destination_mtime = destination_file.mtime

            # Allow 2 second tolerance for filesystem differences
            time_diff = abs(source_mtime - destination_mtime)
            if time_diff < 2:
                # Times are essentially the same but files differ
                # This is a conflict
                return SyncDecision(
                    action=SyncAction.CONFLICT,
                    reason=f"Same timestamp but {reason.lower()}",
                    source_file=source_file,
                    destination_file=destination_file,
                    relative_path=path,
                )

            # Determine which is newer
            if source_mtime > destination_mtime:
                # Source is newer
                if self.sync_mode.allows_upload:
                    return SyncDecision(
                        action=SyncAction.UPLOAD,
                        reason="Source file is newer",
                        source_file=source_file,
                        destination_file=destination_file,
                        relative_path=path,
                    )
            else:
                # Destination is newer
                if self.sync_mode.allows_download:
                    return SyncDecision(
                        action=SyncAction.DOWNLOAD,
                        reason="Destination file is newer",
                        source_file=source_file,
                        destination_file=destination_file,
                        relative_path=path,
                    )

            # Can't sync due to mode restrictions
            return SyncDecision(
                action=SyncAction.SKIP,
                reason="Files differ but sync mode prevents action",
                source_file=source_file,
                destination_file=destination_file,
                relative_path=path,
            )

    def _handle_source_only(
        self,
        path: str,
        source_file: SourceFile,
        source_files: dict[str, SourceFile],
        destination_files: dict[str, DestinationFile],
    ) -> SyncDecision:
        """Handle file that only exists at source.

        For TWO_WAY mode with previous state:
        - If file was previously synced, it was deleted from destination
          -> delete source
        - If file was NOT previously synced, it's a new file -> upload
        - If file_id matches a renamed file in destination, it's a rename -> rename dest

        For TWO_WAY mode on initial sync (no previous state):
        - Apply initial_sync_preference to determine action

        Args:
            path: Current path of the file
            source_file: Source file object
            source_files: All current source files
            destination_files: All current destination files
        """
        source_rename = self._source_renames.get(source_file.identity)
        if (
            self.sync_mode == SyncMode.TWO_WAY
            and self.supports_move
            and source_rename is not None
        ):
            old_path, new_path = source_rename
            if new_path == path and old_path in destination_files:
                self._handled_rename_old_paths.add(old_path)
                return SyncDecision(
                    action=SyncAction.RENAME_DESTINATION,
                    reason=f"Source file renamed from '{old_path}' to '{path}'",
                    source_file=source_file,
                    destination_file=destination_files[old_path],
                    relative_path=path,
                    old_path=old_path,
                    new_path=path,
                )
        # Apply initial sync preference for TWO_WAY mode on first sync
        if (
            self.sync_mode == SyncMode.TWO_WAY
            and self.is_initial_sync
            and self.initial_sync_preference
        ):
            from .modes import InitialSyncPreference

            if self.initial_sync_preference == InitialSyncPreference.MERGE:
                # MERGE: Upload source files that don't exist on destination
                return SyncDecision(
                    action=SyncAction.UPLOAD,
                    reason="Initial sync (MERGE): uploading source file",
                    source_file=source_file,
                    destination_file=None,
                    relative_path=path,
                )
            elif self.initial_sync_preference == InitialSyncPreference.SOURCE_WINS:
                # SOURCE_WINS: Upload source files
                return SyncDecision(
                    action=SyncAction.UPLOAD,
                    reason="Initial sync (SOURCE_WINS): uploading source file",
                    source_file=source_file,
                    destination_file=None,
                    relative_path=path,
                )
            elif self.initial_sync_preference == InitialSyncPreference.DESTINATION_WINS:
                # DESTINATION_WINS: Delete source files that don't exist on destination
                return SyncDecision(
                    action=SyncAction.DELETE_SOURCE,
                    reason="Initial sync (DESTINATION_WINS): deleting source-only file",
                    source_file=source_file,
                    destination_file=None,
                    relative_path=path,
                )

        # For TWO_WAY mode, use previous state to determine action
        if self.sync_mode == SyncMode.TWO_WAY and self.previous_synced_files:
            if path in self.previous_synced_files:
                # File was synced before but now only exists at source
                # This means it was deleted from destination -> delete source
                return SyncDecision(
                    action=SyncAction.DELETE_SOURCE,
                    reason="File deleted from destination (was previously synced)",
                    source_file=source_file,
                    destination_file=None,
                    relative_path=path,
                )
            # else: File was not synced before, treat as new source file

        if self.sync_mode.allows_upload:
            return SyncDecision(
                action=SyncAction.UPLOAD,
                reason="New source file",
                source_file=source_file,
                destination_file=None,
                relative_path=path,
            )
        elif self.sync_mode.allows_source_delete:
            # File was deleted from destination and should be deleted at source
            # (for destinationToSource mode)
            return SyncDecision(
                action=SyncAction.DELETE_SOURCE,
                reason="File deleted from destination",
                source_file=source_file,
                destination_file=None,
                relative_path=path,
            )
        else:
            reason = (
                f"Source-only file but sync mode {self.sync_mode.value} prevents action"
            )
            return SyncDecision(
                action=SyncAction.SKIP,
                reason=reason,
                source_file=source_file,
                destination_file=None,
                relative_path=path,
            )

    def _handle_destination_only(
        self,
        path: str,
        destination_file: DestinationFile,
        source_files: dict[str, SourceFile],
        destination_files: dict[str, DestinationFile],
    ) -> SyncDecision:
        """Handle file that only exists at destination.

        For TWO_WAY mode with previous state:
        - If file was previously synced, it was deleted at source -> delete destination
        - If file was NOT previously synced, it's a new file -> download
        - If id matches a renamed file at source, it's a rename -> rename source

        For TWO_WAY mode on initial sync (no previous state):
        - Apply initial_sync_preference to determine action

        Args:
            path: Current path of the file
            destination_file: Destination file object
            source_files: All current source files
            destination_files: All current destination files
        """
        # Check if this is a destination rename that needs to be propagated to source
        if (
            self.sync_mode == SyncMode.TWO_WAY
            and destination_file.id in self._destination_renames
            and self.previous_destination_tree
        ):
            prev_state = self.previous_destination_tree.get_by_id(destination_file.id)
            if prev_state and prev_state.path != path:
                old_path = prev_state.path
                # Check if old path still exists at source
                if old_path in source_files:
                    # Mark old path as handled
                    self._handled_rename_old_paths.add(old_path)
                    return SyncDecision(
                        action=SyncAction.RENAME_SOURCE,
                        reason=(
                            f"Destination file renamed from '{old_path}' to '{path}'"
                        ),
                        source_file=source_files[old_path],
                        destination_file=destination_file,
                        relative_path=path,
                        old_path=old_path,
                        new_path=path,
                    )

        # Apply initial sync preference for TWO_WAY mode on first sync
        if (
            self.sync_mode == SyncMode.TWO_WAY
            and self.is_initial_sync
            and self.initial_sync_preference
        ):
            from .modes import InitialSyncPreference

            if self.initial_sync_preference == InitialSyncPreference.MERGE:
                # MERGE: Download destination files that don't exist at source
                return SyncDecision(
                    action=SyncAction.DOWNLOAD,
                    reason="Initial sync (MERGE): downloading destination file",
                    source_file=None,
                    destination_file=destination_file,
                    relative_path=path,
                )
            elif self.initial_sync_preference == InitialSyncPreference.SOURCE_WINS:
                # SOURCE_WINS: Delete destination files that don't exist at source
                return SyncDecision(
                    action=SyncAction.DELETE_DESTINATION,
                    reason="Initial sync (SOURCE_WINS): deleting destination-only file",
                    source_file=None,
                    destination_file=destination_file,
                    relative_path=path,
                )
            elif self.initial_sync_preference == InitialSyncPreference.DESTINATION_WINS:
                # DESTINATION_WINS: Download destination files
                return SyncDecision(
                    action=SyncAction.DOWNLOAD,
                    reason=(
                        "Initial sync (DESTINATION_WINS): downloading destination file"
                    ),
                    source_file=None,
                    destination_file=destination_file,
                    relative_path=path,
                )

        # For TWO_WAY mode, use previous state to determine action
        if self.sync_mode == SyncMode.TWO_WAY and self.previous_synced_files:
            if path in self.previous_synced_files:
                # File was synced before but now only exists at destination
                # This means it was deleted at source -> delete destination
                return SyncDecision(
                    action=SyncAction.DELETE_DESTINATION,
                    reason="File deleted at source (was previously synced)",
                    source_file=None,
                    destination_file=destination_file,
                    relative_path=path,
                )
            # else: File was not synced before, treat as new destination file

        if self.sync_mode.allows_download:
            return SyncDecision(
                action=SyncAction.DOWNLOAD,
                reason="New destination file",
                source_file=None,
                destination_file=destination_file,
                relative_path=path,
            )
        elif self.sync_mode.allows_destination_delete:
            # File was deleted at source and should be deleted at destination
            return SyncDecision(
                action=SyncAction.DELETE_DESTINATION,
                reason="File deleted at source",
                source_file=None,
                destination_file=destination_file,
                relative_path=path,
            )
        else:
            reason = (
                f"Destination-only file but sync mode "
                f"{self.sync_mode.value} prevents action"
            )
            return SyncDecision(
                action=SyncAction.SKIP,
                reason=reason,
                source_file=None,
                destination_file=destination_file,
                relative_path=path,
            )
