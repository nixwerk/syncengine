"""Core sync engine for executing sync operations.

This module provides the SyncEngine class which orchestrates file synchronization
between source filesystem and destination storage using protocol-based abstractions
for storage-agnostic operation.
"""

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from .comparator import FileComparator, SyncAction, SyncDecision
from .concurrency import ConcurrencyLimits, SyncPauseController
from .constants import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_MAX_RETRIES,
    DEFAULT_MULTIPART_THRESHOLD,
    DEFAULT_RETRY_DELAY,
    FUTURE_RESULT_TIMEOUT,
    format_size,
)
from .executor import NullProgressSink, ProgressBarSink, ProgressSink, SyncExecutor
from .models import FileEntry, SyncConfig
from .modes import SyncMode
from .operations import SyncOperations
from .pair import SyncPair
from .progress import SyncProgressTracker
from .protocols import (
    DefaultOutputHandler,
    FileEntriesManagerProtocol,
    NullProgressBarFactory,
    NullSpinnerFactory,
    OutputHandlerProtocol,
    ProgressBarFactoryProtocol,
    SpinnerFactoryProtocol,
    StorageCapabilities,
    StorageClientProtocol,
    StorageNotFoundError,
    StorageRateLimitError,
    StorageTransientError,
    get_storage_capabilities,
)
from .results import OperationResult, OperationStatus, SyncResult
from .run_context import SyncRunContext, SyncRunOptions
from .scanner import (
    DestinationFile,
    DirectoryScanner,
    ScanIssue,
    ScanResult,
    SourceFile,
)
from .state import DestinationTree, SourceTree, SyncStateManager
from .strategies.incremental import IncrementalSyncStrategy
from .strategies.streaming import StreamingSyncStrategy
from .strategies.traditional import TraditionalSyncStrategy

if TYPE_CHECKING:
    from .modes import InitialSyncPreference

logger = logging.getLogger(__name__)


class SyncEngine:
    """Core sync engine that orchestrates file synchronization.

    The engine supports:
    - Multiple sync modes (TWO_WAY, SOURCE_BACKUP, DESTINATION_BACKUP, etc.)
    - Parallel uploads/downloads with semaphore-based concurrency control
    - Pause/resume/cancel operations
    - Rename/move detection
    - Ignore patterns
    - State tracking for incremental sync

    This is a cloud-agnostic engine that works with any storage provider
    through the StorageClientProtocol and FileEntriesManagerProtocol interfaces.

    Attributes:
        client: Storage API client implementing StorageClientProtocol
        storage_capabilities: Adapter capabilities with legacy defaults
        output: Output handler for displaying progress/status
        operations: Sync operations handler
        state_manager: State manager for tracking sync history
        pause_controller: Controller for pause/resume/cancel operations
        concurrency_limits: Concurrency limits for transfers and operations
        entries_manager_factory: Factory function to create FileEntriesManager instances
        spinner_factory: Factory for progress during remote scans
        progress_bar_factory: Factory for creating progress bars
    """

    def __init__(
        self,
        client: StorageClientProtocol,
        entries_manager_factory: Callable[
            [StorageClientProtocol, int], FileEntriesManagerProtocol
        ],
        output: Optional[OutputHandlerProtocol] = None,
        state_manager: Optional[SyncStateManager] = None,
        pause_controller: Optional[SyncPauseController] = None,
        concurrency_limits: Optional[ConcurrencyLimits] = None,
        spinner_factory: Optional[SpinnerFactoryProtocol] = None,
        progress_bar_factory: Optional[ProgressBarFactoryProtocol] = None,
        config: Optional[SyncConfig] = None,
    ):
        """Initialize sync engine.

        Args:
            client: Storage API client implementing StorageClientProtocol.
            entries_manager_factory: Factory for storage entry managers.
            config: Optional configuration for sync behavior.

            spinner_factory: Optional factory for remote scan feedback.
        """
        self.config = config if config is not None else SyncConfig()
        self.client = client
        self.storage_capabilities: StorageCapabilities = get_storage_capabilities(
            client
        )
        self.entries_manager_factory = entries_manager_factory
        self.output = output or DefaultOutputHandler()
        self.operations = SyncOperations(
            client, local_trash_dir_name=self.config.local_trash_dir_name
        )
        self.state_manager = state_manager or SyncStateManager(
            state_dir_name=self.config.state_dir_name or self.config.app_name
        )
        self.pause_controller = pause_controller or SyncPauseController()
        self.concurrency_limits = concurrency_limits or ConcurrencyLimits()
        self.spinner_factory = spinner_factory or NullSpinnerFactory()
        self.progress_bar_factory = progress_bar_factory or NullProgressBarFactory()
        self.incremental_strategy = IncrementalSyncStrategy()
        self.streaming_strategy = StreamingSyncStrategy()
        self.traditional_strategy = TraditionalSyncStrategy()

    def _create_scanner(self, pair: Optional[SyncPair] = None) -> DirectoryScanner:
        return DirectoryScanner(
            ignore_patterns=pair.ignore if pair is not None else None,
            exclude_dot_files=pair.exclude_dot_files if pair is not None else False,
            ignore_file_name=self.config.ignore_file_name,
            local_trash_dir_name=self.config.local_trash_dir_name,
        )

    def pause(self) -> None:
        """Pause sync operations.

        Workers will wait at the next checkpoint until resumed.
        This does not abort current file transfers.
        """
        self.pause_controller.pause()
        if not self.output.quiet:
            self.output.info("Sync paused")

    def resume(self) -> None:
        """Resume paused sync operations.

        Workers waiting at checkpoints will continue.
        """
        self.pause_controller.resume()
        if not self.output.quiet:
            self.output.info("Sync resumed")

    def cancel(self) -> None:
        """Cancel sync operations.

        This sets removed=True and unpauses to allow workers to exit gracefully.
        Current file transfers may complete before workers exit.
        """
        self.pause_controller.cancel()
        if not self.output.quiet:
            self.output.info("Sync cancelled")

    @property
    def paused(self) -> bool:
        """Check if sync is currently paused."""
        return self.pause_controller.paused

    @property
    def cancelled(self) -> bool:
        """Check if sync has been cancelled."""
        return self.pause_controller.removed

    def reset(self) -> None:
        """Reset the sync engine for a new sync operation.

        This resets the pause controller state.
        """
        self.pause_controller.reset()

    def sync_pair(
        self,
        pair: SyncPair,
        dry_run: bool = False,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        multipart_threshold: int = DEFAULT_MULTIPART_THRESHOLD,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        use_streaming: bool = True,
        max_workers: int = 1,
        start_delay: float = 0.0,
        sync_progress_tracker: Optional[SyncProgressTracker] = None,
        files_to_skip: Optional[set[str]] = None,
        file_renames: Optional[dict[str, str]] = None,
        force_upload: bool = False,
        force_download: bool = False,
        initial_sync_preference: Optional["InitialSyncPreference"] = None,
        force_upload_paths: Optional[set[str]] = None,
    ) -> dict:
        """Sync a single sync pair.

        Args:
            pair: Sync pair to synchronize
            dry_run: If True, only show what would be done without actually syncing
            chunk_size: Chunk size for multipart uploads (bytes)
            multipart_threshold: Threshold for using multipart upload (bytes)
            progress_callback: Optional callback for progress updates (bytes)
            batch_size: Number of files to process per batch (for streaming mode)
            use_streaming: If True, use streaming mode to process files in batches
                          If False, scan all files upfront (original behavior)
            max_workers: Number of parallel workers for uploads/downloads (default: 1)
            start_delay: Delay in seconds between starting each parallel operation
                        (default: 0.0, useful for preventing server overload)
            sync_progress_tracker: Optional progress tracker for detailed progress
                                  events (directory scans, file uploads, etc.)
            files_to_skip: Optional set of relative paths to skip (duplicate
                          handling)
            file_renames: Optional dict mapping original paths to renamed paths
            force_upload: If True, upload all source files even if they match remote
                         files (bypasses hash/size comparison). Useful for replace
                         operations. Works with SOURCE_TO_DESTINATION, SOURCE_BACKUP,
                         and TWO_WAY modes.
            force_upload_paths: Relative paths to upload regardless of comparison.
            force_download: If True, download all destination files even if they
                           match local files (bypasses hash/size comparison). Works
                           with DESTINATION_TO_SOURCE, DESTINATION_BACKUP, and
                           TWO_WAY modes.
            initial_sync_preference: How to handle files that exist on only one side
                                    during the first TWO_WAY sync (no previous state).
                                    Only applies to TWO_WAY mode. Options:
                                    - MERGE: Download destination files, upload source
                                      files (no deletions)
                                    - SOURCE_WINS: Upload source, delete
                                      destination-only files
                                    - DESTINATION_WINS: Download destination, delete
                                      source-only files
                                    If None, defaults to MERGE (safer behavior).
                                    After first sync, normal TWO_WAY behavior applies.

        Returns:
            Dictionary with sync statistics

        Examples (illustrative; see docs/quickstart.rst for executable setup):
            engine = SyncEngine(
                client=storage_client,
                entries_manager_factory=entries_manager_factory,
            )
            pair = SyncPair(
                source=Path("/local"),
                destination="archive",
                sync_mode=SyncMode.SOURCE_TO_DESTINATION,
            )
            stats = engine.sync_pair(pair, dry_run=True)
        """
        # Default to MERGE for safer initial sync behavior
        user_set_preference = initial_sync_preference is not None
        if initial_sync_preference is None and pair.sync_mode == SyncMode.TWO_WAY:
            from .modes import InitialSyncPreference

            initial_sync_preference = InitialSyncPreference.MERGE

        options = SyncRunOptions(
            dry_run=dry_run,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            batch_size=batch_size,
            max_workers=max_workers,
            start_delay=start_delay,
            force_upload=force_upload,
            force_download=force_download,
            files_to_skip=frozenset(files_to_skip or ()),
            file_renames=file_renames or {},
            initial_sync_preference=initial_sync_preference,
            progress_callback=progress_callback,
            use_streaming=use_streaming,
            force_upload_paths=frozenset(force_upload_paths or ()),
        )

        incremental_modes = {SyncMode.SOURCE_TO_DESTINATION, SyncMode.SOURCE_BACKUP}
        if pair.sync_mode not in incremental_modes:
            if options.files_to_skip:
                raise ValueError(
                    f"files_to_skip is not supported with {pair.sync_mode.value}"
                )
            if options.file_renames:
                raise ValueError(
                    f"file_renames is not supported with {pair.sync_mode.value}"
                )

        # Validate local directory exists
        if not pair.source.exists():
            raise ValueError(f"Local directory does not exist: {pair.source}")
        if not pair.source.is_dir():
            raise ValueError(f"Local path is not a directory: {pair.source}")

        context = SyncRunContext(
            pair=pair,
            options=options,
            scanner=self._create_scanner(pair),
            state_manager=self.state_manager,
            progress=sync_progress_tracker,
            user_set_initial_sync_preference=user_set_preference,
        )
        if not self.output.quiet:
            self.output.info(f"Syncing: {pair.source} <-> {pair.destination}")
            self.output.info(f"Mode: {pair.sync_mode.value}")
            if options.dry_run:
                self.output.info("Dry run: No changes will be made")
            if options.use_streaming and not options.dry_run:
                self.output.info(
                    f"Streaming mode: Processing in batches of {options.batch_size}"
                )
            self.output.print("")

        # Choose between streaming and traditional mode
        # For SOURCE_TO_DESTINATION and SOURCE_BACKUP, use incremental mode
        # (even for dry-run) to avoid scanning huge directories upfront
        if pair.sync_mode in (SyncMode.SOURCE_TO_DESTINATION, SyncMode.SOURCE_BACKUP):
            return self.incremental_strategy.sync_pair(self, context).to_dict()
        if options.use_streaming and not options.dry_run:
            return self.streaming_strategy.sync_pair(self, context).to_dict()
        return self.traditional_strategy.sync_pair(self, context).to_dict()

    def _setup_incremental_remote(
        self, pair: SyncPair, manager: FileEntriesManagerProtocol, dry_run: bool
    ) -> Optional[int]:
        """Setup remote folder for incremental sync.

        When remote is "/" or empty, files are synced directly to the cloud root.
        For example, if local is "/path/to/my_folder" with files "a/file.txt",
        and remote is "/", files will be synced to remote "/a/file.txt".

        Args:
            pair: Sync pair configuration
            manager: File entries manager
            dry_run: If True, skip folder creation

        Returns:
            Remote folder ID if found/created, 0 for root, None if folder
            doesn't exist and couldn't be created
        """
        # When remote is "/" or empty, sync directly to root (folder_id=0)
        syncing_to_root = not pair.destination or pair.destination == "/"
        if syncing_to_root:
            logger.debug("Syncing directly to cloud root (folder_id=0)")
            return 0  # 0 means root folder

        # For non-root remote paths, find or create the folder
        effective_folder_name = pair.destination.lstrip("/")

        # Try to find existing folder
        remote_folder_id = None
        try:
            if "/" in effective_folder_name:
                # Nested path - use path resolution
                remote_folder_id = self.client.resolve_path_to_id(
                    effective_folder_name, storage_id=pair.storage_id
                )
            else:
                # Simple folder name - search in root
                folder_entry = manager.find_folder_by_name(
                    effective_folder_name, parent_id=0
                )
                if folder_entry:
                    remote_folder_id = folder_entry.id
                    logger.debug(
                        f"Found remote folder '{effective_folder_name}' with id="
                        f"{remote_folder_id}"
                    )
        except Exception as e:
            logger.debug(f"Folder lookup failed for '{effective_folder_name}': {e}")

        # Create remote folder if needed (not for dry-run)
        if not dry_run and remote_folder_id is None:
            try:
                result = self.client.create_folder(
                    name=effective_folder_name,
                    parent_id=None,
                    storage_id=pair.storage_id,
                )
                if result.get("status") == "success":
                    remote_folder_id = result.get("id")
                    logger.debug(f"Created remote folder: {effective_folder_name}")
            except Exception as e:
                logger.debug(f"Could not create remote folder: {e}")

        return remote_folder_id

    def _get_remote_file_set(
        self,
        pair: SyncPair,
        manager: FileEntriesManagerProtocol,
        remote_folder_id: Optional[int],
    ) -> tuple[set[str], dict[str, int], dict[str, int], bool]:
        """List remote files and indicate whether the listing completed."""
        remote_file_set: set[str] = set()
        remote_file_ids: dict[str, int] = {}
        remote_file_sizes: dict[str, int] = {}
        scan_complete = True

        if remote_folder_id is None:
            logger.debug("Remote folder not found, skipping remote file scan")
            return remote_file_set, remote_file_ids, remote_file_sizes, scan_complete

        if pair.sync_mode in (SyncMode.SOURCE_BACKUP, SyncMode.SOURCE_TO_DESTINATION):
            try:
                entries_with_paths = manager.get_all_recursive(
                    folder_id=remote_folder_id,
                    path_prefix="",
                )
                for entry, rel_path in entries_with_paths:
                    if entry.type != "folder":
                        remote_file_set.add(rel_path)
                        remote_file_ids[rel_path] = entry.id
                        if entry.file_size is not None:
                            remote_file_sizes[rel_path] = entry.file_size
                logger.debug("Found %d existing remote files", len(remote_file_set))
            except Exception as error:
                scan_complete = False
                logger.warning("Could not complete remote file scan: %s", error)

        return remote_file_set, remote_file_ids, remote_file_sizes, scan_complete

    def _process_incremental_directory(
        self,
        current_dir: Path,
        pair: SyncPair,
        scanner: DirectoryScanner,
        remote_file_set: set[str],
        remote_file_sizes: dict[str, int],
        stats: dict,
        dry_run: bool,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float,
        sync_progress_tracker: Optional[SyncProgressTracker],
        files_to_skip: Optional[set[str]] = None,
        file_renames: Optional[dict[str, str]] = None,
        force_upload: bool = False,
        force_upload_paths: Optional[set[str]] = None,
    ) -> dict:
        """Process a single directory in incremental sync.

        Args:
            current_dir: Directory to process
            pair: Sync pair configuration
            scanner: Directory scanner
            remote_file_set: Set of existing remote files
            remote_file_sizes: Dict mapping remote paths to file sizes
            stats: Statistics dictionary (modified in place)
            dry_run: If True, only count files
            chunk_size: Chunk size for uploads
            multipart_threshold: Threshold for multipart upload
            progress_callback: Optional byte-level progress callback
            max_workers: Number of parallel workers
            start_delay: Delay between parallel operations
            sync_progress_tracker: Optional progress tracker
            files_to_skip: Optional set of relative paths to skip
            file_renames: Optional dict mapping original paths to renamed paths
            force_upload: If True, bypass hash/size comparison and upload all files

        Returns:
            Dictionary with 'subdirs' (list of Path), 'files_count' (int),
            and 'local_files' (list of relative paths)
        """
        result: dict = {
            "subdirs": [],
            "files_count": 0,
            "local_files": [],
            "scan_complete": True,
        }

        # Initialize skip/rename parameters
        files_to_skip = files_to_skip or set()
        file_renames = file_renames or {}

        # Calculate relative directory path
        rel_dir = (
            str(current_dir.relative_to(pair.source))
            if current_dir != pair.source
            else "."
        )

        # Notify progress tracker about scan start
        if sync_progress_tracker:
            sync_progress_tracker.on_scan_dir_start(rel_dir)

        # Scan directory
        try:
            scan_result, subdirs = scanner.scan_source_single_level_with_health(
                current_dir, base_path=pair.source
            )
            files = scan_result.files
            result["scan_complete"] = scan_result.complete
        except (OSError, PermissionError) as e:
            result["scan_complete"] = False
            logger.debug(f"Cannot scan {current_dir}: {e}")
            return result

        # Notify progress tracker about scan complete
        if sync_progress_tracker:
            sync_progress_tracker.on_scan_dir_complete(
                rel_dir, len(files), len(subdirs)
            )

        # Add subdirectories to result
        for subdir_rel in subdirs:
            result["subdirs"].append(pair.source / subdir_rel)

        # Show directory info if only subdirs
        if not self.output.quiet and not sync_progress_tracker:
            if subdirs and not files:
                self.output.info(
                    f"Scanning {rel_dir}: {len(subdirs)} subdirectory(ies)"
                )

        if not files:
            return result

        result["files_count"] = len(files)

        # Track all local files for deletion detection
        result["local_files"] = [f.relative_path for f in files]

        # Apply files_to_skip filtering
        files_after_skip = []
        skip_count_from_filter = 0
        for f in files:
            if f.relative_path in files_to_skip:
                skip_count_from_filter += 1
                stats["skips"] += 1
            else:
                files_after_skip.append(f)

        # Filter and process files
        upload_files, skipped_count = self._filter_files_for_upload(
            files_after_skip,
            remote_file_set,
            remote_file_sizes,
            stats,
            force_upload,
            force_upload_paths,
        )

        # Notify tracker about skipped files
        if sync_progress_tracker and skipped_count > 0:
            sync_progress_tracker.on_files_skipped(skipped_count)

        if not upload_files:
            if not self.output.quiet and not sync_progress_tracker and files:
                total_size = sum(f.size for f in files)
                self.output.info(
                    f"Processing {rel_dir}: {len(files)} file(s) already synced "
                    f"({format_size(total_size)})"
                )
            return result

        # Show upload info with size details
        if not self.output.quiet and not sync_progress_tracker:
            upload_size = sum(f.size for f in upload_files)
            if skipped_count > 0:
                self.output.info(
                    f"Processing {rel_dir}: {len(upload_files)} to upload "
                    f"({format_size(upload_size)}), {skipped_count} already synced"
                )
            else:
                self.output.info(
                    f"Processing {rel_dir}: {len(upload_files)} to upload "
                    f"({format_size(upload_size)})"
                )

        # Execute uploads for this directory
        self._execute_incremental_uploads(
            upload_files=upload_files,
            rel_dir=rel_dir,
            pair=pair,
            stats=stats,
            dry_run=dry_run,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            progress_callback=progress_callback,
            max_workers=max_workers,
            start_delay=start_delay,
            sync_progress_tracker=sync_progress_tracker,
            file_renames=file_renames,
        )

        return result

    def _filter_files_for_upload(
        self,
        files: list[SourceFile],
        remote_file_set: set[str],
        remote_file_sizes: dict[str, int],
        stats: dict,
        force_upload: bool = False,
        force_upload_paths: Optional[set[str]] = None,
    ) -> tuple[list[SourceFile], int]:
        """Filter files that need to be uploaded.

        Args:
            files: List of local files
            remote_file_set: Set of existing remote files
            remote_file_sizes: Dict mapping remote paths to file sizes
            stats: Statistics dictionary (modified in place)
            force_upload: If True, bypass hash/size comparison and upload all files

        Returns:
            Tuple of (files to upload, skipped count)
        """
        upload_files = []
        skipped_count = 0
        force_upload_paths = force_upload_paths or set()

        for local_file in files:
            if force_upload or local_file.relative_path in force_upload_paths:
                # Force upload: upload all files regardless of remote state
                upload_files.append(local_file)
            elif local_file.relative_path in remote_file_set:
                # File exists remotely - check if size changed
                remote_size = remote_file_sizes.get(local_file.relative_path)
                if remote_size is not None and local_file.size != remote_size:
                    # Size differs - file was modified, needs re-upload
                    upload_files.append(local_file)
                else:
                    # Same size - skip
                    stats["skips"] += 1
                    skipped_count += 1
            else:
                # New file - needs upload
                upload_files.append(local_file)

        return upload_files, skipped_count

    def _execute_incremental_uploads(
        self,
        upload_files: list[SourceFile],
        rel_dir: str,
        pair: SyncPair,
        stats: dict,
        dry_run: bool,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float,
        sync_progress_tracker: Optional[SyncProgressTracker],
        file_renames: Optional[dict[str, str]] = None,
    ) -> None:
        """Execute uploads for a batch of files in incremental sync.

        Args:
            upload_files: Files to upload
            rel_dir: Relative directory path for display
            pair: Sync pair configuration
            stats: Statistics dictionary (modified in place)
            dry_run: If True, only count files
            chunk_size: Chunk size for uploads
            multipart_threshold: Threshold for multipart upload
            progress_callback: Optional byte-level progress callback
            max_workers: Number of parallel workers
            start_delay: Delay between parallel operations
            sync_progress_tracker: Optional progress tracker
            file_renames: Optional dict mapping original paths to renamed paths
        """
        # Initialize file_renames
        file_renames = file_renames or {}

        # Create upload decisions with rename mapping applied
        upload_decisions = []
        for local_file in upload_files:
            # Apply rename if specified
            upload_path = file_renames.get(
                local_file.relative_path, local_file.relative_path
            )
            upload_decisions.append(
                SyncDecision(
                    action=SyncAction.UPLOAD,
                    reason="New local file",
                    source_file=local_file,
                    destination_file=None,
                    relative_path=upload_path,
                )
            )

        batch_total_bytes = sum(f.size for f in upload_files)

        # Note: Upload info is already shown in _process_incremental_directory
        # Only show dry-run specific message here
        if not self.output.quiet and not sync_progress_tracker and dry_run:
            self.output.info(
                f"  Would upload {len(upload_decisions)} file(s) "
                f"({format_size(batch_total_bytes)})"
            )

        if dry_run:
            for decision in upload_decisions:
                SyncResult.record_into(
                    stats, OperationResult(decision, OperationStatus.PLANNED)
                )
            return

        # Notify tracker about batch start
        if sync_progress_tracker:
            sync_progress_tracker.on_upload_batch_start(
                rel_dir, len(upload_decisions), batch_total_bytes
            )

        # Execute uploads
        batch_stats = self._execute_batch_decisions_incremental(
            batch_decisions=upload_decisions,
            pair=pair,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            progress_callback=progress_callback,
            max_workers=max_workers,
            start_delay=start_delay,
            sync_progress_tracker=sync_progress_tracker,
        )

        uploaded_count = batch_stats.get("uploads", 0)
        stats["uploads"] += uploaded_count
        stats["errors"] = stats.get("errors", 0) + batch_stats.get("errors", 0)

        stats["skips"] += batch_stats.get("skips", 0)
        stats["cancelled"] = stats.get("cancelled", 0) + batch_stats.get("cancelled", 0)
        # Notify tracker about batch complete
        if sync_progress_tracker:
            sync_progress_tracker.on_upload_batch_complete(rel_dir, uploaded_count)

    def _delete_remote_files_incremental(
        self,
        files_to_delete: set[str],
        remote_file_ids: dict[str, int],
        stats: dict,
        dry_run: bool,
    ) -> None:
        """Delete remote files that no longer exist locally.

        Args:
            files_to_delete: Set of remote file paths to delete
            remote_file_ids: Dict mapping paths to entry IDs
            stats: Statistics dictionary (modified in place)
            dry_run: If True, only count deletions
        """
        if not files_to_delete:
            return

        if not self.output.quiet:
            action = "would delete" if dry_run else "deleting"
            self.output.info(
                f"\n{action.capitalize()} {len(files_to_delete)} "
                "remote file(s) not in local..."
            )

        if dry_run:
            for rel_path in files_to_delete:
                decision = SyncDecision(
                    action=SyncAction.DELETE_DESTINATION,
                    reason="Remote file not present locally",
                    source_file=None,
                    destination_file=None,
                    relative_path=rel_path,
                )
                SyncResult.record_into(
                    stats, OperationResult(decision, OperationStatus.PLANNED)
                )
            return

        deleted_count = 0
        for rel_path in files_to_delete:
            decision = SyncDecision(
                action=SyncAction.DELETE_DESTINATION,
                reason="Remote file not present locally",
                source_file=None,
                destination_file=None,
                relative_path=rel_path,
            )
            entry_id = remote_file_ids.get(rel_path)
            if entry_id is None:
                error = RuntimeError(f"No entry ID found for {rel_path}")
                logger.warning("Cannot delete %s: %s", rel_path, error)
                outcome = OperationResult(decision, OperationStatus.FAILED, error)
            else:
                try:
                    self.client.delete_file_entries([entry_id])
                except Exception as error:
                    logger.warning("Failed to delete %s: %s", rel_path, error)
                    outcome = OperationResult(decision, OperationStatus.FAILED, error)
                else:
                    deleted_count += 1
                    logger.debug("Deleted remote file: %s", rel_path)
                    outcome = OperationResult(decision, OperationStatus.SUCCESS)
            SyncResult.record_into(stats, outcome)

        if not self.output.quiet and deleted_count > 0:
            self.output.info(f"  Deleted {deleted_count} remote file(s)")

    def _execute_batch_decisions_incremental(
        self,
        batch_decisions: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float = 0.0,
        sync_progress_tracker: Optional[SyncProgressTracker] = None,
    ) -> dict:
        """Execute a batch of sync decisions with progress tracking.

        This version supports the SyncProgressTracker for detailed progress events.

        Args:
            batch_decisions: List of sync decisions
            pair: Sync pair configuration
            chunk_size: Chunk size for multipart uploads
            multipart_threshold: Threshold for multipart upload
            progress_callback: Optional callback for progress updates (bytes)
            max_workers: Number of parallel workers
            start_delay: Delay in seconds between starting each parallel operation
            sync_progress_tracker: Optional progress tracker for detailed events

        Returns:
            Dictionary with batch statistics
        """
        stats = self._create_empty_stats()

        actionable_decisions = [
            d
            for d in batch_decisions
            if d.action not in [SyncAction.SKIP, SyncAction.CONFLICT]
        ]

        if not actionable_decisions:
            return stats

        # Determine the effective progress callback
        # If we have a sync_progress_tracker, create per-file callbacks
        if sync_progress_tracker:
            # Execute with per-file progress tracking
            if max_workers > 1 and len(actionable_decisions) > 1:
                # Pre-create remote folders before parallel uploads
                upload_count = sum(
                    1 for d in actionable_decisions if d.action == SyncAction.UPLOAD
                )
                if upload_count > 1:
                    self._ensure_remote_folders_exist(actionable_decisions, pair)

                # Parallel execution with progress tracking
                batch_stats = self._execute_decisions_parallel_tracked(
                    actionable_decisions,
                    pair,
                    chunk_size,
                    multipart_threshold,
                    max_workers,
                    start_delay,
                    sync_progress_tracker,
                )
                stats.update(batch_stats)
            else:
                # Sequential execution with progress tracking
                for decision in actionable_decisions:
                    if decision.action == SyncAction.UPLOAD and decision.source_file:
                        file_path = decision.relative_path
                        file_size = decision.source_file.size

                        # Notify file start
                        sync_progress_tracker.on_upload_file_start(file_path, file_size)

                        # Create per-file callback
                        file_callback = (
                            sync_progress_tracker.create_file_progress_callback(
                                file_path
                            )
                        )

                        try:
                            outcome = self._execute_single_decision(
                                decision,
                                pair,
                                chunk_size,
                                multipart_threshold,
                                file_callback,
                            )
                        except Exception as error:
                            outcome = OperationResult(
                                decision, OperationStatus.FAILED, error
                            )
                            sync_progress_tracker.on_upload_file_error(
                                file_path, str(error)
                            )
                            if not self.output.quiet:
                                self.output.error(
                                    f"Failed to sync {decision.relative_path}: {error}"
                                )
                        SyncResult.record_into(stats, outcome)
                        if outcome.status == OperationStatus.SUCCESS:
                            sync_progress_tracker.on_upload_file_complete(file_path)
                    else:
                        # Non-upload decision
                        try:
                            outcome = self._execute_single_decision(
                                decision,
                                pair,
                                chunk_size,
                                multipart_threshold,
                                progress_callback,
                            )
                        except Exception as error:
                            outcome = OperationResult(
                                decision, OperationStatus.FAILED, error
                            )
                            if not self.output.quiet:
                                self.output.error(
                                    f"Failed to sync {decision.relative_path}: {error}"
                                )
                        SyncResult.record_into(stats, outcome)
        else:
            # No tracker - use original batch execution
            return self._execute_batch_decisions(
                batch_decisions=batch_decisions,
                pair=pair,
                chunk_size=chunk_size,
                multipart_threshold=multipart_threshold,
                progress_callback=progress_callback,
                max_workers=max_workers,
                start_delay=start_delay,
            )

        return stats

    def _execute_decisions_parallel_tracked(
        self,
        decisions: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        max_workers: int,
        start_delay: float,
        sync_progress_tracker: SyncProgressTracker,
    ) -> dict:
        """Execute parallel decisions and aggregate their typed outcomes."""
        logger.debug(
            "Executing %s actions with %s workers", len(decisions), max_workers
        )
        stats = self._create_empty_stats()

        def execute_with_tracking(
            decision: SyncDecision,
            worker_delay: float,
        ) -> tuple[str, float, OperationResult]:
            if self.pause_controller.removed:
                return (
                    decision.relative_path,
                    0.0,
                    OperationResult(decision, OperationStatus.CANCELLED),
                )

            if worker_delay > 0:
                time.sleep(worker_delay)

            is_transfer = decision.action in [SyncAction.UPLOAD, SyncAction.DOWNLOAD]
            semaphore = self.concurrency_limits.get_semaphore_for_operation(is_transfer)
            file_path = decision.relative_path
            file_size = decision.source_file.size if decision.source_file else 0

            if decision.action == SyncAction.UPLOAD:
                sync_progress_tracker.on_upload_file_start(file_path, file_size)
                file_callback = sync_progress_tracker.create_file_progress_callback(
                    file_path
                )
            else:
                file_callback = None

            with semaphore:
                start = time.time()
                try:
                    outcome = self._execute_single_decision(
                        decision,
                        pair,
                        chunk_size,
                        multipart_threshold,
                        file_callback,
                    )
                except Exception as error:
                    outcome = OperationResult(decision, OperationStatus.FAILED, error)
                    if decision.action == SyncAction.UPLOAD:
                        sync_progress_tracker.on_upload_file_error(
                            file_path, str(error)
                        )
                    if not self.output.quiet:
                        self.output.error(
                            f"Error syncing {decision.relative_path}: {error}"
                        )
                else:
                    if (
                        decision.action == SyncAction.UPLOAD
                        and outcome.status == OperationStatus.SUCCESS
                    ):
                        sync_progress_tracker.on_upload_file_complete(file_path)
                return decision.relative_path, time.time() - start, outcome

        executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures: dict[Future, SyncDecision] = {
                executor.submit(
                    execute_with_tracking, decision, index * start_delay
                ): decision
                for index, decision in enumerate(decisions)
            }
            pending = set(futures)
            while pending:
                if self.pause_controller.removed:
                    break
                done, pending = self._wait_for_futures_with_timeout(
                    pending, timeout=FUTURE_RESULT_TIMEOUT
                )
                for future in done:
                    try:
                        _, _, outcome = future.result(timeout=0)
                    except Exception as error:
                        decision = futures[future]
                        outcome = OperationResult(
                            decision, OperationStatus.FAILED, error
                        )
                        if not self.output.quiet:
                            self.output.error(
                                f"Unexpected error in parallel execution: {error}"
                            )
                    SyncResult.record_into(stats, outcome)
        except KeyboardInterrupt:
            logger.debug("KeyboardInterrupt received, cancelling parallel execution")
            self.pause_controller.cancel()
            raise
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        return stats

    def _scan_local_files_streaming(
        self,
        pair: SyncPair,
        use_progress: bool = True,
        scanner: Optional[DirectoryScanner] = None,
    ) -> ScanResult[SourceFile]:
        """Scan local files for streaming sync and retain scan health."""

        scanner = scanner or self._create_scanner(pair)
        if use_progress:
            with self.progress_bar_factory.create_progress_bar() as progress:
                scan_start = time.time()
                task = progress.add_task("Scanning local directory...", total=None)
                scan_result = scanner.scan_source_with_health(pair.source)
                scan_elapsed = time.time() - scan_start
                progress.update(
                    task,
                    description=f"Found {len(scan_result.files)} local file(s)",
                )
        else:
            scan_start = time.time()
            scan_result = scanner.scan_source_with_health(pair.source)
            scan_elapsed = time.time() - scan_start

        logger.debug(
            "Local scan took %.2fs for %d files",
            scan_elapsed,
            len(scan_result.files),
        )
        return scan_result

    def _create_empty_stats(self) -> dict:
        """Create an empty statistics dictionary.

        Returns:
            Dictionary with zero counts for all stat categories
        """
        return {
            "uploads": 0,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
            "skips": 0,
            "conflicts": 0,
            "errors": 0,
        }

    def _resolve_remote_folder_id(
        self, pair: SyncPair, manager: FileEntriesManagerProtocol
    ) -> Optional[int]:
        """Resolve a configured remote path, allowing scan failures to propagate."""
        resolve_start = time.time()
        remote_folder_id = None

        if pair.destination and pair.destination != "/":
            folder_path = pair.destination.lstrip("/")
            logger.debug("Resolving folder path: %s", folder_path)
            if "/" in folder_path:
                remote_folder_id = self.client.resolve_path_to_id(
                    folder_path, storage_id=pair.storage_id
                )
            else:
                folder_entry = manager.find_folder_by_name(folder_path, parent_id=0)
                if folder_entry:
                    remote_folder_id = folder_entry.id

        logger.debug(
            "Remote folder resolution took %.2fs (folder_id=%s)",
            time.time() - resolve_start,
            remote_folder_id,
        )
        return remote_folder_id

    def _process_remote_batches_streaming(
        self,
        pair: SyncPair,
        scanner: DirectoryScanner,
        local_file_map: dict,
        seen_remote_paths: set[str],
        stats: dict,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        batch_size: int,
        max_workers: int,
        start_delay: float = 0.0,
        previous_synced_files: Optional[set[str]] = None,
        previous_local_tree: Optional[SourceTree] = None,
        previous_remote_tree: Optional[DestinationTree] = None,
        synced_files: Optional[set[str]] = None,
        synced_local_file_map: Optional[dict[str, SourceFile]] = None,
        synced_remote_file_map: Optional[dict[str, DestinationFile]] = None,
        force_upload: bool = False,
        force_download: bool = False,
        is_initial_sync: bool = False,
        initial_sync_preference: Optional["InitialSyncPreference"] = None,
        source_scan_complete: bool = True,
        force_upload_paths: Optional[set[str]] = None,
    ) -> None:
        """Process remote files in batches for streaming sync.

        Args:
            pair: Sync pair configuration
            local_file_map: Dictionary of local files by relative path
            seen_remote_paths: Set to track seen remote paths (modified in place)
            stats: Statistics dictionary (modified in place)
            chunk_size: Chunk size for multipart uploads
            multipart_threshold: Threshold for multipart upload
            progress_callback: Optional callback for progress updates
            batch_size: Number of files per batch
            max_workers: Number of parallel workers
            start_delay: Delay in seconds between starting each parallel operation
            previous_synced_files: Set of previously synced files (for TWO_WAY mode)
            synced_files: Set to track successfully synced files (modified in place)
            synced_local_file_map: Dict to track synced local files (in place)
            synced_remote_file_map: Dict to track synced remote files (in place)
        """
        if not self.output.quiet:
            self.output.info("Processing remote files in batches...")

        manager = self.entries_manager_factory(self.client, pair.storage_id)

        remote_folder_id = self._resolve_remote_folder_id(pair, manager)

        # If we're syncing to a specific remote folder and it doesn't exist yet,
        # skip remote scan (no files to download/compare yet)
        if pair.destination and pair.destination != "/" and remote_folder_id is None:
            logger.debug("Remote folder not found, skipping remote scan")
            return

        # Process batches
        batch_num = 0
        total_processed = 0
        deferred_decisions: list[SyncDecision] = []

        try:
            # When syncing to a specific folder, don't use it as
            # path_prefix. The files inside should be compared with
            # local files without the folder prefix.
            path_prefix = ""

            for entries_batch in manager.iter_all_recursive(
                folder_id=remote_folder_id,
                path_prefix=path_prefix,
                batch_size=batch_size,
            ):
                batch_num += 1
                (
                    batch_stats,
                    batch_synced,
                    batch_local_files,
                    batch_remote_files,
                ) = self._process_single_remote_batch(
                    entries_batch=entries_batch,
                    batch_num=batch_num,
                    scanner=scanner,
                    pair=pair,
                    local_file_map=local_file_map,
                    seen_remote_paths=seen_remote_paths,
                    chunk_size=chunk_size,
                    multipart_threshold=multipart_threshold,
                    progress_callback=progress_callback,
                    max_workers=max_workers,
                    start_delay=start_delay,
                    previous_synced_files=previous_synced_files,
                    previous_local_tree=previous_local_tree,
                    previous_remote_tree=previous_remote_tree,
                    force_upload=force_upload,
                    force_upload_paths=force_upload_paths,
                    force_download=force_download,
                    is_initial_sync=is_initial_sync,
                    initial_sync_preference=initial_sync_preference,
                    source_scan_complete=source_scan_complete,
                    deferred_decisions=deferred_decisions,
                )

                # Update stats
                for key in ["uploads", "downloads", "deletes_local", "deletes_remote"]:
                    stats[key] += batch_stats.get(key, 0)
                stats["skips"] += batch_stats.get("skips", 0)
                stats["conflicts"] += batch_stats.get("conflicts", 0)
                stats["errors"] += batch_stats.get("errors", 0)
                stats["cancelled"] = stats.get("cancelled", 0) + batch_stats.get(
                    "cancelled", 0
                )

                # Track synced files
                if synced_files is not None:
                    synced_files.update(batch_synced)

                # Track synced file objects for tree building
                if synced_local_file_map is not None:
                    synced_local_file_map.update(batch_local_files)
                if synced_remote_file_map is not None:
                    synced_remote_file_map.update(batch_remote_files)

                if not self.output.quiet:
                    total_processed += batch_stats.get("processed", 0)
                    self.output.info(
                        f"Batch {batch_num}: Processing "
                        f"{batch_stats.get('processed', 0)} file(s) "
                        f"(total: {total_processed})"
                    )

            if deferred_decisions:
                deferred_stats = self._execute_batch_decisions(
                    deferred_decisions,
                    pair,
                    chunk_size,
                    multipart_threshold,
                    progress_callback,
                    max_workers,
                    start_delay,
                )
                for key in stats:
                    stats[key] += deferred_stats.get(key, 0)

        except KeyboardInterrupt:
            if not self.output.quiet:
                self.output.warning("\nSync cancelled by user")
            raise

    def _process_single_remote_batch(
        self,
        entries_batch: list,
        batch_num: int,
        scanner: DirectoryScanner,
        pair: SyncPair,
        local_file_map: dict,
        seen_remote_paths: set[str],
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float = 0.0,
        previous_synced_files: Optional[set[str]] = None,
        previous_local_tree: Optional[SourceTree] = None,
        previous_remote_tree: Optional[DestinationTree] = None,
        force_upload: bool = False,
        force_download: bool = False,
        is_initial_sync: bool = False,
        initial_sync_preference: Optional["InitialSyncPreference"] = None,
        source_scan_complete: bool = True,
        deferred_decisions: Optional[list[SyncDecision]] = None,
        force_upload_paths: Optional[set[str]] = None,
    ) -> tuple[dict, set[str], dict[str, SourceFile], dict[str, DestinationFile]]:
        """Process a single batch of remote entries.

        Args:
            entries_batch: Batch of remote entries
            batch_num: Batch number for logging
            scanner: Directory scanner instance
            pair: Sync pair configuration
            local_file_map: Dictionary of local files by relative path
            seen_remote_paths: Set to track seen remote paths (modified in place)
            chunk_size: Chunk size for multipart uploads
            multipart_threshold: Threshold for multipart upload
            progress_callback: Optional callback for progress updates
            max_workers: Number of parallel workers
            start_delay: Delay in seconds between starting each parallel operation
            previous_synced_files: Set of previously synced files (for TWO_WAY mode)

        Returns:
            Tuple of (batch stats, synced paths, synced local files, synced remotes)
        """
        logger.debug(
            "Received batch %d with %d entries",
            batch_num,
            len(entries_batch),
        )

        # Convert to RemoteFile objects
        remote_files = scanner.scan_destination(entries_batch)

        sample_paths = [f.relative_path for f in remote_files[:3]]
        logger.debug("Sample remote paths: %s", sample_paths)
        if len(entries_batch) != len(remote_files):
            filtered = len(entries_batch) - len(remote_files)
            logger.debug("Filtered out %d folders from batch", filtered)

        # Compare batch with local files
        comparator = FileComparator(
            pair.sync_mode,
            previous_synced_files,
            previous_local_tree,
            previous_remote_tree,
            force_upload,
            force_download,
            is_initial_sync,
            initial_sync_preference,
            comparison_mode=self.config.comparison_mode,
            force_upload_paths=force_upload_paths,
        )
        batch_decisions = []

        for remote_file in remote_files:
            seen_remote_paths.add(remote_file.relative_path)
            local_file = local_file_map.get(remote_file.relative_path)

            # Compare this single file
            decision = comparator._compare_single_file(
                remote_file.relative_path, local_file, remote_file
            )
            batch_decisions.append(decision)

        batch_decisions, blocked_decisions = self._filter_incomplete_scan_decisions(
            batch_decisions,
            source_scan_complete,
            destination_scan_complete=False,
            warn=False,
        )
        deferred_local_actions = [
            decision
            for decision in blocked_decisions
            if decision.action in {SyncAction.DELETE_SOURCE, SyncAction.RENAME_SOURCE}
        ]
        if deferred_decisions is not None:
            deferred_decisions.extend(deferred_local_actions)
        skipped_blocked_actions = len(blocked_decisions) - len(deferred_local_actions)

        # Execute batch decisions
        batch_stats = self._execute_batch_decisions(
            batch_decisions=batch_decisions,
            pair=pair,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            progress_callback=progress_callback,
            max_workers=max_workers,
            start_delay=start_delay,
        )
        batch_stats["skips"] += skipped_blocked_actions

        batch_stats["processed"] = len(remote_files)

        # Track successfully synced files and their objects
        synced_in_batch: set[str] = set()
        synced_local_in_batch: dict[str, SourceFile] = {}
        synced_remote_in_batch: dict[str, DestinationFile] = {}

        # Build remote file map for this batch
        remote_file_map = {f.relative_path: f for f in remote_files}

        for decision in batch_decisions:
            if decision.action == SyncAction.SKIP:
                # Files that were already in sync
                synced_in_batch.add(decision.relative_path)
                if decision.source_file:
                    synced_local_in_batch[decision.relative_path] = decision.source_file
                if decision.relative_path in remote_file_map:
                    synced_remote_in_batch[decision.relative_path] = remote_file_map[
                        decision.relative_path
                    ]
            elif decision.action == SyncAction.UPLOAD:
                # Files uploaded to remote - verify both local and remote files exist
                # Note: In streaming mode, we don't have the remote file object yet
                # since it was just uploaded. We can verify local exists, but remote
                # verification would require an additional API call.
                # For now, we verify local exists and trust the upload succeeded.
                if decision.source_file:
                    synced_in_batch.add(decision.relative_path)
                    synced_local_in_batch[decision.relative_path] = decision.source_file
                    # Note: We don't have the remote file in this batch yet
                    # Remote verification would require rescanning, which is expensive
                    # The uploaded file will be detected in the next batch/sync
                else:
                    logger.warning(
                        f"Upload of {decision.relative_path} failed "
                        "(source file missing) - will retry on next sync"
                    )
            elif decision.action == SyncAction.DOWNLOAD:
                # Files downloaded to local - verify download succeeded
                # For downloaded files, we need to create/update SourceFile object
                # to reflect the actual downloaded file state
                local_path = pair.source / decision.relative_path
                if local_path.exists():
                    # Download succeeded - file exists locally
                    synced_in_batch.add(decision.relative_path)
                    if decision.relative_path in remote_file_map:
                        synced_remote_in_batch[decision.relative_path] = (
                            remote_file_map[decision.relative_path]
                        )
                    # Create SourceFile object for downloaded file (new or updated)
                    downloaded_file = SourceFile(
                        path=local_path,
                        relative_path=decision.relative_path,
                        size=local_path.stat().st_size,
                        mtime=local_path.stat().st_mtime,
                        file_id=local_path.stat().st_ino,
                    )
                    synced_local_in_batch[decision.relative_path] = downloaded_file
                else:
                    # Download failed - file missing locally
                    logger.warning(
                        f"Download of {decision.relative_path} failed "
                        "(file does not exist locally) - will retry on next sync"
                    )
            # DELETE_SOURCE and DELETE_DESTINATION are NOT added (they no longer exist)

        # Debug: print when batch is complete
        logger.debug("Batch %d complete, waiting for next batch...", batch_num)

        return (
            batch_stats,
            synced_in_batch,
            synced_local_in_batch,
            synced_remote_in_batch,
        )

    def _execute_batch_decisions(
        self,
        batch_decisions: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float = 0.0,
    ) -> dict:
        """Execute a batch of sync decisions.

        Args:
            batch_decisions: List of sync decisions
            pair: Sync pair configuration
            chunk_size: Chunk size for multipart uploads
            multipart_threshold: Threshold for multipart upload
            progress_callback: Optional callback for progress updates
            max_workers: Number of parallel workers
            start_delay: Delay in seconds between starting each parallel operation

        Returns:
            Dictionary with batch statistics
        """
        stats = self._create_empty_stats()

        actionable_decisions = [
            d
            for d in batch_decisions
            if d.action not in [SyncAction.SKIP, SyncAction.CONFLICT]
        ]

        if max_workers > 1 and len(actionable_decisions) > 1:
            # Pre-create remote folders before parallel uploads to avoid race conditions
            upload_count = sum(
                1 for d in actionable_decisions if d.action == SyncAction.UPLOAD
            )
            if upload_count > 1:
                self._ensure_remote_folders_exist(actionable_decisions, pair)

            # Parallel execution - returns success count per action type
            batch_stats = self._execute_decisions_parallel(
                actionable_decisions,
                pair,
                chunk_size,
                multipart_threshold,
                progress_callback,
                max_workers,
                start_delay,
            )
            # Update stats with actual successes
            stats["uploads"] = batch_stats["uploads"]
            stats["downloads"] = batch_stats["downloads"]
            stats["deletes_local"] = batch_stats["deletes_local"]
            stats["deletes_remote"] = batch_stats["deletes_remote"]
            stats["errors"] = batch_stats.get("errors", 0)
            stats["cancelled"] = batch_stats.get("cancelled", 0)
            stats["skips"] = batch_stats.get("skips", 0)
        else:
            # Sequential execution
            for decision in actionable_decisions:
                self._execute_decision_with_stats(
                    decision=decision,
                    pair=pair,
                    chunk_size=chunk_size,
                    multipart_threshold=multipart_threshold,
                    progress_callback=progress_callback,
                    stats=stats,
                )

        # Count skips and conflicts
        for decision in batch_decisions:
            if decision.action == SyncAction.CONFLICT:
                stats["conflicts"] += 1
            elif decision.action == SyncAction.SKIP:
                stats["skips"] += 1

        return stats

    def _execute_decision_with_stats(
        self,
        decision: SyncDecision,
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        stats: dict,
    ) -> OperationResult:
        """Execute a decision and account from its typed outcome."""
        try:
            outcome = self._execute_single_decision(
                decision,
                pair,
                chunk_size,
                multipart_threshold,
                progress_callback,
            )
        except Exception as error:
            outcome = OperationResult(decision, OperationStatus.FAILED, error)
            if not self.output.quiet:
                self.output.error(f"Failed to sync {decision.relative_path}: {error}")

        SyncResult.record_into(stats, outcome)
        return outcome

    def _process_local_only_files_streaming(
        self,
        pair: SyncPair,
        local_files: list,
        seen_remote_paths: set[str],
        stats: dict,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float = 0.0,
        previous_synced_files: Optional[set[str]] = None,
        synced_files: Optional[set[str]] = None,
        synced_local_file_map: Optional[dict[str, SourceFile]] = None,
        force_upload: bool = False,
        force_download: bool = False,
        is_initial_sync: bool = False,
        initial_sync_preference: Optional["InitialSyncPreference"] = None,
        force_upload_paths: Optional[set[str]] = None,
    ) -> None:
        """Process local-only files for streaming sync.

        Args:
            pair: Sync pair configuration
            local_files: List of local files
            seen_remote_paths: Set of remote paths already seen
            stats: Statistics dictionary (modified in place)
            chunk_size: Chunk size for multipart uploads
            multipart_threshold: Threshold for multipart upload
            progress_callback: Optional callback for progress updates
            max_workers: Number of parallel workers
            start_delay: Delay in seconds between starting each parallel operation
            previous_synced_files: Set of previously synced files (for TWO_WAY mode)
            synced_files: Set to track successfully synced files (modified in place)
            synced_local_file_map: Dict to track synced local files (modified in place)
        """
        local_only_files = [
            f for f in local_files if f.relative_path not in seen_remote_paths
        ]

        if not local_only_files:
            return

        if not self.output.quiet:
            self.output.info(
                f"\nProcessing {len(local_only_files)} local-only file(s)..."
            )

        comparator = FileComparator(
            pair.sync_mode,
            previous_synced_files,
            None,
            None,
            force_upload,
            force_download,
            is_initial_sync,
            initial_sync_preference,
            comparison_mode=self.config.comparison_mode,
            force_upload_paths=force_upload_paths,
        )
        local_decisions = []

        for local_file in local_only_files:
            # Handle local-only file
            decision = comparator._compare_single_file(
                local_file.relative_path, local_file, None
            )

            # Count skips
            if decision.action == SyncAction.SKIP:
                stats["skips"] += 1

            if decision.action not in [SyncAction.SKIP, SyncAction.CONFLICT]:
                local_decisions.append(decision)

        # Execute local-only file actions - parallel if max_workers > 1
        if max_workers > 1 and len(local_decisions) > 1:
            # Pre-create remote folders before parallel uploads to avoid race conditions
            upload_count = sum(
                1 for d in local_decisions if d.action == SyncAction.UPLOAD
            )
            if upload_count > 1:
                self._ensure_remote_folders_exist(local_decisions, pair)

            local_stats = self._execute_decisions_parallel(
                local_decisions,
                pair,
                chunk_size,
                multipart_threshold,
                progress_callback,
                max_workers,
                start_delay,
            )
            # Update stats with actual successes
            for key in (
                "uploads",
                "downloads",
                "deletes_local",
                "deletes_remote",
                "renames_local",
                "renames_remote",
                "skips",
                "conflicts",
                "errors",
                "cancelled",
            ):
                stats[key] = stats.get(key, 0) + local_stats.get(key, 0)

            # Track synced files (only files that actually succeeded)
            if synced_files is not None:
                successful_paths = local_stats.get("successful_paths", set())
                for decision in local_decisions:
                    if (
                        decision.action == SyncAction.UPLOAD
                        and decision.relative_path in successful_paths
                    ):
                        synced_files.add(decision.relative_path)
                        if synced_local_file_map is not None and decision.source_file:
                            synced_local_file_map[decision.relative_path] = (
                                decision.source_file
                            )
        else:
            for decision in local_decisions:
                # Track stats before execution
                uploads_before = stats.get("uploads", 0)

                self._execute_decision_with_stats(
                    decision=decision,
                    pair=pair,
                    chunk_size=chunk_size,
                    multipart_threshold=multipart_threshold,
                    progress_callback=progress_callback,
                    stats=stats,
                )

                # Track synced files (only if operation succeeded)
                if synced_files is not None and decision.action == SyncAction.UPLOAD:
                    # Check if upload succeeded by seeing if stats were incremented
                    uploads_after = stats.get("uploads", 0)
                    if uploads_after > uploads_before:
                        synced_files.add(decision.relative_path)
                        if synced_local_file_map is not None and decision.source_file:
                            synced_local_file_map[decision.relative_path] = (
                                decision.source_file
                            )

    def _scan_remote(self, pair: SyncPair) -> list[DestinationFile]:
        """Scan remote files while preserving the existing list-facing helper."""
        return self._scan_remote_with_health(pair).files

    def _scan_remote_with_health(self, pair: SyncPair) -> ScanResult[DestinationFile]:
        """Scan remote files and report listing or folder-resolution failures."""
        manager = self.entries_manager_factory(self.client, pair.storage_id)
        scanner = self._create_scanner(pair)
        remote_folder_id = None
        remote_path = Path(pair.destination or "/")

        with self.spinner_factory.create_spinner("Scanning remote files..."):
            if pair.destination and pair.destination != "/":
                try:
                    folder_entry = manager.find_folder_by_name(
                        pair.destination.lstrip("/")
                    )
                except Exception as error:
                    return ScanResult([], [ScanIssue(remote_path, error)])
                if folder_entry is not None:
                    remote_folder_id = folder_entry.id

            try:
                entries_with_paths = manager.get_all_recursive(
                    folder_id=remote_folder_id,
                    path_prefix="",
                )
                files = scanner.scan_destination(entries_with_paths)
            except Exception as error:
                return ScanResult([], [ScanIssue(remote_path, error)])

        return ScanResult(files, [])

    def _categorize_decisions(self, decisions: list[SyncDecision]) -> dict:
        """Categorize decisions into statistics.

        Args:
            decisions: List of sync decisions

        Returns:
            Dictionary with statistics
        """
        stats = {
            "uploads": 0,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
            "skips": 0,
            "conflicts": 0,
        }

        for decision in decisions:
            if decision.action == SyncAction.UPLOAD:
                stats["uploads"] += 1
            elif decision.action == SyncAction.DOWNLOAD:
                stats["downloads"] += 1
            elif decision.action == SyncAction.DELETE_SOURCE:
                stats["deletes_local"] += 1
            elif decision.action == SyncAction.DELETE_DESTINATION:
                stats["deletes_remote"] += 1
            elif decision.action == SyncAction.RENAME_SOURCE:
                stats["renames_local"] += 1
            elif decision.action == SyncAction.RENAME_DESTINATION:
                stats["renames_remote"] += 1
            elif decision.action == SyncAction.CONFLICT:
                stats["conflicts"] += 1
            elif decision.action == SyncAction.SKIP:
                stats["skips"] += 1

        return stats

    def _filter_incomplete_scan_decisions(
        self,
        decisions: list[SyncDecision],
        source_scan_complete: bool,
        destination_scan_complete: bool,
        *,
        warn: bool = True,
    ) -> tuple[list[SyncDecision], list[SyncDecision]]:
        """Suppress deletes and renames based on an incomplete opposite-side scan."""
        blocked_actions: set[SyncAction] = set()
        if not source_scan_complete:
            blocked_actions.update(
                {SyncAction.DELETE_DESTINATION, SyncAction.RENAME_DESTINATION}
            )
        if not destination_scan_complete:
            blocked_actions.update({SyncAction.DELETE_SOURCE, SyncAction.RENAME_SOURCE})

        safe_decisions = [
            decision for decision in decisions if decision.action not in blocked_actions
        ]
        suppressed = [
            decision for decision in decisions if decision.action in blocked_actions
        ]
        if suppressed and warn:
            logger.warning(
                "Suppressed or delayed %d destructive operation(s) because a scan "
                "was incomplete",
                len(suppressed),
            )
            if not self.output.quiet:
                self.output.warning(
                    f"Blocked {len(suppressed)} destructive operation(s) because "
                    "a source or destination scan was incomplete"
                )
        return safe_decisions, suppressed

    def _display_sync_plan(
        self,
        stats: dict,
        decisions: list[SyncDecision],
        dry_run: bool,
    ) -> None:
        """Display sync plan to user.

        Args:
            stats: Statistics dictionary
            decisions: List of sync decisions
            dry_run: Whether this is a dry run
        """
        if self.output.quiet:
            return

        self.output.info("Sync plan:")
        if stats["uploads"] > 0:
            self.output.info(f"  ↑ Upload: {stats['uploads']} file(s)")
        if stats["downloads"] > 0:
            self.output.info(f"  ↓ Download: {stats['downloads']} file(s)")
        if stats.get("renames_local", 0) > 0:
            self.output.info(f"  → Rename local: {stats['renames_local']} file(s)")
        if stats.get("renames_remote", 0) > 0:
            self.output.info(f"  → Rename remote: {stats['renames_remote']} file(s)")
        if stats["deletes_local"] > 0:
            self.output.info(f"  ✗ Delete local: {stats['deletes_local']} file(s)")
        if stats["deletes_remote"] > 0:
            self.output.info(f"  ✗ Delete remote: {stats['deletes_remote']} file(s)")
        if stats["skips"] > 0:
            self.output.info(f"  = Skip: {stats['skips']} file(s)")
        if stats["conflicts"] > 0:
            self.output.warning(f"  ⚠ Conflicts: {stats['conflicts']} file(s)")

        # Show conflicts if any
        if stats["conflicts"] > 0:
            self.output.print("")
            self.output.warning("Conflict details:")
            for decision in decisions:
                if decision.action == SyncAction.CONFLICT:
                    self.output.warning(
                        f"  {decision.relative_path}: {decision.reason}"
                    )

        self.output.print("")

    def _handle_conflicts(self, decisions: list[SyncDecision]) -> list[SyncDecision]:
        """Handle conflicts interactively.

        Args:
            decisions: List of sync decisions

        Returns:
            Updated list of decisions with conflicts resolved
        """
        # For now, skip conflicts (will implement interactive resolution later)
        updated_decisions = []
        for decision in decisions:
            if decision.action == SyncAction.CONFLICT:
                # Convert conflict to skip
                updated_decision = SyncDecision(
                    relative_path=decision.relative_path,
                    action=SyncAction.SKIP,
                    reason="Conflict - skipping",
                    source_file=decision.source_file,
                    destination_file=decision.destination_file,
                )
                updated_decisions.append(updated_decision)
            else:
                updated_decisions.append(decision)

        return updated_decisions

    def _check_initial_sync_risks(
        self,
        pair: SyncPair,
        local_files: list,
        remote_files: list,
        is_initial_sync: bool,
        user_set_preference: bool,
    ) -> None:
        """Check for risky initial sync patterns and warn user.

        Args:
            pair: Sync pair configuration
            local_files: List of local files
            remote_files: List of remote files
            is_initial_sync: Whether this is the first sync (no previous state)
            user_set_preference: Whether user explicitly set initial_sync_preference
        """
        # Only check for TWO_WAY mode on initial sync
        if pair.sync_mode != SyncMode.TWO_WAY or not is_initial_sync:
            return

        # Skip if user explicitly set a preference (they know what they want)
        if user_set_preference:
            return

        # Skip if output is quiet
        if self.output.quiet:
            return

        source_count = len(local_files)
        dest_count = len(remote_files)

        # Detect risky patterns

        # Pattern 1: Many more files on destination than source
        if dest_count > source_count * 2 and dest_count > 10:
            self.output.warning("")
            self.output.warning(
                f"⚠ WARNING: Destination has {dest_count} files but source has only "
                f"{source_count}."
            )
            self.output.warning(
                "  Initial TWO_WAY sync will default to MERGE mode (no deletions)."
            )
            self.output.warning(
                "  To make destination authoritative and delete source-only files:"
            )
            self.output.warning(
                "    initial_sync_preference=InitialSyncPreference.DESTINATION_WINS"
            )
            self.output.warning("")

        # Pattern 2: Many more files on source than destination
        elif source_count > dest_count * 2 and source_count > 10:
            self.output.warning("")
            self.output.warning(
                f"⚠ WARNING: Source has {source_count} files but destination has only "
                f"{dest_count}."
            )
            self.output.warning(
                "  Initial TWO_WAY sync will default to MERGE mode (no deletions)."
            )
            self.output.warning(
                "  To make source authoritative and delete destination-only files:"
            )
            self.output.warning(
                "    initial_sync_preference=InitialSyncPreference.SOURCE_WINS"
            )
            self.output.warning("")

    def _execute_decisions(
        self,
        decisions: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int = 1,
        start_delay: float = 0.0,
    ) -> SyncResult:
        """Execute sync decisions in optimal order.

        Execution order (based on filen-sync best practices):
        1. Local renames/moves - do first to preserve file identity
        2. Remote renames/moves - do second to preserve file identity
        3. Local deletions - clean up before creating new files
        4. Remote deletions - clean up before uploading new files
        5. File uploads (can be parallel)
        6. File downloads (can be parallel)

        Args:
            decisions: List of sync decisions
            pair: Sync pair configuration
            chunk_size: Chunk size for multipart uploads
            multipart_threshold: Threshold for multipart uploads
            progress_callback: Optional progress callback
            max_workers: Number of parallel workers (default: 1 for sequential)
            start_delay: Delay in seconds between starting each parallel operation
        """
        result = SyncResult.from_decisions(decisions)
        actionable = [
            d
            for d in decisions
            if d.action not in [SyncAction.SKIP, SyncAction.CONFLICT]
        ]

        if not actionable:
            return result

        # Sort decisions by execution order priority
        # Order: renames (local then remote) -> deletes -> uploads -> downloads
        def get_action_priority(decision: SyncDecision) -> int:
            priorities = {
                SyncAction.RENAME_SOURCE: 0,  # Local renames first
                SyncAction.RENAME_DESTINATION: 1,  # Remote renames second
                SyncAction.DELETE_SOURCE: 2,  # Local deletes third
                SyncAction.DELETE_DESTINATION: 3,  # Remote deletes fourth
                SyncAction.UPLOAD: 4,  # Uploads fifth
                SyncAction.DOWNLOAD: 5,  # Downloads sixth
            }
            return priorities.get(decision.action, 99)

        ordered_decisions = sorted(actionable, key=get_action_priority)

        # Group decisions by action type for execution
        rename_local = [
            d for d in ordered_decisions if d.action == SyncAction.RENAME_SOURCE
        ]
        rename_remote = [
            d for d in ordered_decisions if d.action == SyncAction.RENAME_DESTINATION
        ]
        delete_local = [
            d for d in ordered_decisions if d.action == SyncAction.DELETE_SOURCE
        ]
        delete_remote = [
            d for d in ordered_decisions if d.action == SyncAction.DELETE_DESTINATION
        ]
        uploads = [d for d in ordered_decisions if d.action == SyncAction.UPLOAD]
        downloads = [d for d in ordered_decisions if d.action == SyncAction.DOWNLOAD]

        # Pre-create remote folders before parallel uploads to avoid race conditions
        # when multiple uploads try to create the same parent folder simultaneously
        if max_workers > 1 and len(uploads) > 1:
            self._ensure_remote_folders_exist(uploads, pair)

        # Execute in order (sequential for renames and deletes, parallel for transfers)
        if self.output.quiet:
            self._execute_ordered_quiet(
                rename_local,
                rename_remote,
                delete_local,
                delete_remote,
                uploads,
                downloads,
                pair,
                chunk_size,
                multipart_threshold,
                progress_callback,
                max_workers,
                start_delay,
                sync_result=result,
            )
        else:
            self._execute_ordered_with_progress(
                rename_local,
                rename_remote,
                delete_local,
                delete_remote,
                uploads,
                downloads,
                pair,
                chunk_size,
                multipart_threshold,
                progress_callback,
                max_workers,
                start_delay,
                sync_result=result,
            )

        return result

    def _execute_ordered_quiet(
        self,
        rename_local: list[SyncDecision],
        rename_remote: list[SyncDecision],
        delete_local: list[SyncDecision],
        delete_remote: list[SyncDecision],
        uploads: list[SyncDecision],
        downloads: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float,
        sync_result: Optional[SyncResult] = None,
    ) -> None:
        """Execute ordered decisions with progress notifications disabled."""
        self._execute_ordered_with_sink(
            rename_local,
            rename_remote,
            delete_local,
            delete_remote,
            uploads,
            downloads,
            pair,
            chunk_size,
            multipart_threshold,
            progress_callback,
            max_workers,
            start_delay,
            sync_result,
            NullProgressSink(),
        )

    def _execute_ordered_with_progress(
        self,
        rename_local: list[SyncDecision],
        rename_remote: list[SyncDecision],
        delete_local: list[SyncDecision],
        delete_remote: list[SyncDecision],
        uploads: list[SyncDecision],
        downloads: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float,
        sync_result: Optional[SyncResult] = None,
    ) -> None:
        """Execute ordered decisions with progress notifications enabled."""
        self._execute_ordered_with_sink(
            rename_local,
            rename_remote,
            delete_local,
            delete_remote,
            uploads,
            downloads,
            pair,
            chunk_size,
            multipart_threshold,
            progress_callback,
            max_workers,
            start_delay,
            sync_result,
            ProgressBarSink(self.progress_bar_factory),
        )

    def _execute_ordered_with_sink(
        self,
        rename_local: list[SyncDecision],
        rename_remote: list[SyncDecision],
        delete_local: list[SyncDecision],
        delete_remote: list[SyncDecision],
        uploads: list[SyncDecision],
        downloads: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float,
        sync_result: Optional[SyncResult],
        progress_sink: ProgressSink,
    ) -> None:
        """Adapt engine operation methods to the shared ordered executor."""
        groups = [
            (rename_local, False),
            (rename_remote, False),
            (delete_local, False),
            (delete_remote, False),
            (uploads, max_workers > 1 and len(uploads) > 1),
            (downloads, max_workers > 1 and len(downloads) > 1),
        ]

        def execute_one(decision: SyncDecision) -> OperationResult:
            callback = (
                progress_callback
                if decision.action in {SyncAction.UPLOAD, SyncAction.DOWNLOAD}
                else None
            )
            return self._execute_single_decision(
                decision,
                pair,
                chunk_size,
                multipart_threshold,
                callback,
                sync_result,
            )

        def execute_parallel(
            decisions: list[SyncDecision], observer: ProgressSink
        ) -> None:
            self._execute_decisions_parallel(
                decisions,
                pair,
                chunk_size,
                multipart_threshold,
                progress_callback,
                max_workers,
                start_delay,
                sync_result=sync_result,
                progress_sink=observer,
            )

        def report_error(decision: SyncDecision, error: Exception) -> None:
            if not self.output.quiet:
                self.output.error(f"Failed to sync {decision.relative_path}: {error}")

        SyncExecutor(progress_sink).execute_ordered(
            groups, execute_one, execute_parallel, report_error
        )

    def _execute_upload(
        self,
        decision: SyncDecision,
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
    ) -> bool:
        """Execute an upload operation with race condition handling."""
        local_file = decision.source_file
        if not local_file:
            return False

        # Check if local file still exists (race condition handling)
        if not local_file.path.exists():
            logger.debug(
                f"Local file {decision.relative_path} no longer exists, skipping upload"
            )
            return False

        logger.debug(f"Uploading {decision.relative_path}...")
        action_start = time.time()

        # Construct full remote path including the remote folder
        if pair.destination:
            full_remote_path = f"{pair.destination}/{decision.relative_path}"
        else:
            full_remote_path = decision.relative_path

        self.operations.upload_file(
            source_file=local_file,
            remote_path=full_remote_path,
            storage_id=pair.storage_id,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            progress_callback=progress_callback,
        )
        action_elapsed = time.time() - action_start
        logger.debug(f"Upload of {decision.relative_path} took {action_elapsed:.2f}s")
        return True

    def _execute_download(
        self,
        decision: SyncDecision,
        pair: SyncPair,
        progress_callback: Optional[Callable[[int, int], None]],
    ) -> bool:
        """Execute a download operation with retry logic."""
        remote_file = decision.destination_file
        if not remote_file:
            return False

        logger.debug(f"Downloading {decision.relative_path}...")
        action_start = time.time()
        local_path = pair.source / decision.relative_path

        # Retry download for transient errors
        max_retries = DEFAULT_MAX_RETRIES
        retry_delay = DEFAULT_RETRY_DELAY

        for attempt in range(max_retries):
            # Check for pause/cancel between retry attempts
            if not self.pause_controller.wait_if_paused():
                logger.debug(
                    f"Sync cancelled during download of {decision.relative_path}"
                )
                return False

            try:
                self.operations.download_file(
                    destination_file=remote_file,
                    local_path=local_path,
                    progress_callback=progress_callback,
                )
                break  # Success, exit retry loop
            except StorageTransientError as error:
                if attempt < max_retries - 1:
                    retry_after = (
                        error.retry_after
                        if isinstance(error, StorageRateLimitError)
                        else None
                    )
                    delay = retry_after if retry_after is not None else retry_delay
                    logger.debug(
                        "Download failed (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1,
                        max_retries,
                        delay,
                        error,
                    )
                    if not self.output.quiet:
                        self.output.warning(
                            f"Retrying {decision.relative_path} "
                            f"({attempt + 1}/{max_retries})..."
                        )
                    time.sleep(delay)
                    retry_delay *= 2.0
                else:
                    raise

        action_elapsed = time.time() - action_start
        logger.debug(
            "Download of %s took %.2fs", decision.relative_path, action_elapsed
        )
        return True

    def _execute_delete_local(self, decision: SyncDecision, pair: SyncPair) -> bool:
        """Execute a local delete operation with race condition handling."""
        local_file = decision.source_file
        if not local_file:
            return False

        # Race condition handling: check if file still exists
        if not local_file.path.exists():
            logger.debug(
                f"Local file {decision.relative_path} already deleted, skipping"
            )
            return False

        try:
            self.operations.delete_local(
                source_file=local_file,
                use_trash=pair.use_source_trash,
                sync_root=pair.source,
            )
            return True
        except FileNotFoundError:
            logger.debug(
                f"Local file {decision.relative_path} was deleted during "
                "operation, continuing"
            )
            return False

    def _execute_delete_remote(self, decision: SyncDecision) -> bool:
        """Execute a remote delete operation with race condition handling."""
        remote_file = decision.destination_file
        if not remote_file:
            return False

        try:
            self.operations.delete_remote(destination_file=remote_file, permanent=False)
            return True
        except StorageNotFoundError:
            logger.debug(f"Remote file {decision.relative_path} already deleted")
            return False

    def _execute_rename_local(self, decision: SyncDecision, pair: SyncPair) -> bool:
        """Execute a local rename operation with race condition handling."""
        local_file = decision.source_file
        if not local_file or not decision.new_path:
            return False

        # Race condition handling: check if source still exists
        if not local_file.path.exists():
            logger.debug(
                f"Local file {decision.old_path} no longer exists, skipping rename"
            )
            return False

        logger.debug(f"Renaming local {decision.old_path} -> {decision.new_path}")
        action_start = time.time()

        try:
            self.operations.rename_local(
                source_file=local_file,
                new_relative_path=decision.new_path,
                sync_root=pair.source,
            )
            action_elapsed = time.time() - action_start
            logger.debug(f"Local rename took {action_elapsed:.2f}s")
            return True
        except FileNotFoundError:
            logger.debug(f"Local file {decision.old_path} was deleted during rename")
            return False

    def _execute_rename_remote(self, decision: SyncDecision, pair: SyncPair) -> bool:
        """Execute a remote rename or move with race condition handling."""
        remote_file = decision.destination_file
        if not remote_file or not decision.new_path:
            return False

        logger.debug(f"Renaming remote {decision.old_path} -> {decision.new_path}")
        action_start = time.time()

        try:
            new_name = decision.new_path.rsplit("/", 1)[-1]
            old_parent_path = (decision.old_path or "").rpartition("/")[0]
            new_parent_path = decision.new_path.rpartition("/")[0]
            new_parent_id = None
            if new_parent_path and new_parent_path != old_parent_path:
                folder_path = new_parent_path
                if pair.parent_id is None and pair.destination:
                    folder_path = f"{pair.destination}/{folder_path}"
                new_parent_id = self._resolve_or_create_remote_folder(
                    folder_path, pair, {}
                )

            self.operations.rename_remote(
                destination_file=remote_file,
                new_name=new_name,
                new_parent_id=new_parent_id,
            )
            action_elapsed = time.time() - action_start
            logger.debug(f"Remote rename took {action_elapsed:.2f}s")
            return True
        except StorageNotFoundError:
            logger.debug(f"Remote file {decision.old_path} no longer exists")
            return False

    def _execute_single_decision(
        self,
        decision: SyncDecision,
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        sync_result: Optional[SyncResult] = None,
    ) -> OperationResult:
        """Execute a decision and return its explicit outcome."""
        if not self.pause_controller.wait_if_paused():
            outcome = OperationResult(decision, OperationStatus.CANCELLED)
            if sync_result is not None:
                sync_result.record(outcome)
            return outcome

        try:
            if decision.action == SyncAction.UPLOAD:
                completed = self._execute_upload(
                    decision, pair, chunk_size, multipart_threshold, progress_callback
                )
            elif decision.action == SyncAction.DOWNLOAD:
                completed = self._execute_download(decision, pair, progress_callback)
            elif decision.action == SyncAction.DELETE_SOURCE:
                completed = self._execute_delete_local(decision, pair)
            elif decision.action == SyncAction.DELETE_DESTINATION:
                completed = self._execute_delete_remote(decision)
            elif decision.action == SyncAction.RENAME_SOURCE:
                completed = self._execute_rename_local(decision, pair)
            elif decision.action == SyncAction.RENAME_DESTINATION:
                completed = self._execute_rename_remote(decision, pair)
            else:
                completed = False
        except Exception as error:
            outcome = OperationResult(decision, OperationStatus.FAILED, error)
            if sync_result is not None:
                sync_result.record(outcome)
            raise

        if self.cancelled:
            status = OperationStatus.CANCELLED
        elif completed is False:
            status = OperationStatus.SKIPPED
        else:
            status = OperationStatus.SUCCESS
        outcome = OperationResult(decision, status)
        if sync_result is not None:
            sync_result.record(outcome)
        return outcome

    def _resolve_or_create_remote_folder(
        self,
        folder_path: str,
        pair: SyncPair,
        folder_ids: dict[str, int],
    ) -> Optional[int]:
        """Resolve or create a remote folder path using each component's parent ID."""
        components = [
            component for component in folder_path.strip("/").split("/") if component
        ]
        if not components:
            return pair.parent_id

        manager = self.entries_manager_factory(self.client, pair.storage_id)
        parent_id = pair.parent_id
        current_path = ""
        for component in components:
            current_path = f"{current_path}/{component}".strip("/")
            if current_path in folder_ids:
                parent_id = folder_ids[current_path]
                continue

            folder_entry = manager.find_folder_by_name(
                component, parent_id=parent_id or 0
            )
            if folder_entry is not None:
                folder_id = folder_entry.id
            else:
                result = self.client.create_folder(
                    name=component,
                    parent_id=parent_id or None,
                    storage_id=pair.storage_id,
                )
                if result.get("status") != "success" or result.get("id") is None:
                    raise RuntimeError(
                        f"Could not resolve or create remote folder {current_path}"
                    )
                folder_id = result["id"]

            folder_ids[current_path] = folder_id
            parent_id = folder_id

        return parent_id

    def _ensure_remote_folders_exist(
        self,
        decisions: list[SyncDecision],
        pair: SyncPair,
    ) -> None:
        """Pre-create remote parent folders before parallel uploads."""
        folders_to_create: set[str] = set()
        for decision in decisions:
            if decision.action != SyncAction.UPLOAD:
                continue
            full_path = decision.relative_path
            if pair.parent_id is None and pair.destination:
                full_path = f"{pair.destination}/{full_path}"
            parent_path = full_path.rpartition("/")[0]
            if parent_path:
                folders_to_create.add(parent_path)

        folder_ids: dict[str, int] = {}
        for folder_path in sorted(folders_to_create, key=lambda path: path.count("/")):
            try:
                self._resolve_or_create_remote_folder(folder_path, pair, folder_ids)
            except Exception as error:
                logger.debug("Could not pre-create folder %s: %s", folder_path, error)

    def _execute_decisions_parallel(
        self,
        decisions: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int,
        start_delay: float = 0.0,
        sync_result: Optional[SyncResult] = None,
        progress_sink: Optional[ProgressSink] = None,
    ) -> dict:
        """Execute sync decisions in parallel using ThreadPoolExecutor.

        Uses semaphore-based concurrency control following filen-sync's pattern:
        - Transfers (uploads/downloads) use a separate semaphore (default: 10)
        - Normal operations use a separate semaphore (default: 20)

        This method handles Ctrl+C (KeyboardInterrupt) properly on Windows by using
        timeouts on future.result() calls to periodically check for interrupts.

        Args:
            decisions: List of sync decisions to execute
            pair: Sync pair configuration
            chunk_size: Chunk size for multipart uploads
            multipart_threshold: Threshold for multipart uploads
            progress_callback: Optional progress callback
            max_workers: Number of parallel workers
            start_delay: Delay in seconds between starting each parallel operation

        Returns:
            Dictionary with stats of successful operations (includes
            'successful_paths' key)
        """
        logger.debug(f"Executing {len(decisions)} actions with {max_workers} workers")
        if start_delay > 0:
            logger.debug(
                f"Using staggered start delay of {start_delay}s between workers"
            )

        # Track stats for successful operations
        stats = self._create_empty_stats()
        stats["successful_paths"] = set()

        def execute_with_semaphore(
            decision: SyncDecision,
            worker_delay: float,
        ) -> tuple[str, float, OperationResult]:
            """Execute a single decision with semaphore control."""
            if self.pause_controller.removed:
                outcome = OperationResult(decision, OperationStatus.CANCELLED)
                if sync_result is not None:
                    sync_result.record(outcome)
                return decision.relative_path, 0.0, outcome

            if worker_delay > 0:
                time.sleep(worker_delay)

            is_transfer = decision.action in [SyncAction.UPLOAD, SyncAction.DOWNLOAD]
            semaphore = self.concurrency_limits.get_semaphore_for_operation(is_transfer)

            with semaphore:
                start = time.time()
                try:
                    outcome = self._execute_single_decision(
                        decision,
                        pair,
                        chunk_size,
                        multipart_threshold,
                        progress_callback,
                        sync_result,
                    )
                except Exception as error:
                    if not self.output.quiet:
                        self.output.error(
                            f"Error syncing {decision.relative_path}: {error}"
                        )
                    outcome = OperationResult(decision, OperationStatus.FAILED, error)
                elapsed = time.time() - start
                return decision.relative_path, elapsed, outcome

        # Execute in parallel with staggered start delays and semaphore control
        executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures: dict[Future, SyncDecision] = {
                executor.submit(
                    execute_with_semaphore, decision, i * start_delay
                ): decision
                for i, decision in enumerate(decisions)
            }

            # Process completed futures with timeout to allow Ctrl+C on Windows
            pending = set(futures.keys())
            while pending:
                # Check for cancellation
                if self.pause_controller.removed:
                    logger.debug("Sync cancelled, stopping parallel execution")
                    break

                # Wait for any future with timeout to allow interrupt handling
                done, pending = self._wait_for_futures_with_timeout(
                    pending, timeout=FUTURE_RESULT_TIMEOUT
                )

                for future in done:
                    try:
                        path, elapsed, outcome = future.result(timeout=0)
                        decision = futures[future]
                        if progress_sink:
                            if outcome.status == OperationStatus.FAILED:
                                progress_sink.item_failed(decision, outcome.error)
                            else:
                                progress_sink.item_finished(decision, outcome)
                        if outcome.status == OperationStatus.SUCCESS:
                            stats["successful_paths"].add(path)
                            logger.debug(f"Completed {path} in {elapsed:.2f}s")
                        else:
                            logger.debug(
                                f"{outcome.status.value.capitalize()} {path} "
                                f"in {elapsed:.2f}s"
                            )
                        SyncResult.record_into(stats, outcome)
                    except Exception as error:
                        decision = futures[future]
                        if progress_sink:
                            progress_sink.item_failed(decision, error)
                        outcome = OperationResult(
                            decision, OperationStatus.FAILED, error
                        )
                        if sync_result is not None:
                            sync_result.record(outcome)
                        SyncResult.record_into(stats, outcome)
                        if not self.output.quiet:
                            self.output.error(
                                f"Unexpected error in parallel execution: {error}"
                            )
        except KeyboardInterrupt:
            logger.debug("KeyboardInterrupt received, cancelling parallel execution")
            self.pause_controller.cancel()
            raise
        finally:
            # Shutdown executor and cancel pending futures
            executor.shutdown(wait=False, cancel_futures=True)

        return stats

    def _wait_for_futures_with_timeout(
        self,
        futures: set[Future],
        timeout: float,
    ) -> tuple[set[Future], set[Future]]:
        """Wait for futures with a timeout to allow interrupt handling.

        This is a workaround for Python's ThreadPoolExecutor not handling
        KeyboardInterrupt properly on Windows. By using a timeout, we can
        periodically check for interrupts and handle them gracefully.

        Args:
            futures: Set of futures to wait for
            timeout: Maximum time to wait in seconds

        Returns:
            Tuple of (done futures, pending futures)
        """
        import concurrent.futures

        done, pending = concurrent.futures.wait(
            futures,
            timeout=timeout,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        return done, pending

    def _execute_upload_decisions(
        self,
        decisions: list[SyncDecision],
        pair: SyncPair,
        chunk_size: int,
        multipart_threshold: int,
        progress_callback: Optional[Callable[[int, int], None]],
        max_workers: int = 1,
        start_delay: float = 0.0,
    ) -> dict:
        """Execute upload decisions and count only successful outcomes."""
        stats = {"uploads": 0, "errors": 0, "skips": 0, "cancelled": 0}

        def execute(decision: SyncDecision) -> OperationResult:
            try:
                return self._execute_single_decision(
                    decision,
                    pair,
                    chunk_size,
                    multipart_threshold,
                    progress_callback,
                )
            except Exception as error:
                return OperationResult(decision, OperationStatus.FAILED, error)

        if max_workers > 1 and len(decisions) > 1:
            self._ensure_remote_folders_exist(decisions, pair)
            upload_stats = self._execute_decisions_parallel(
                decisions,
                pair,
                chunk_size=chunk_size,
                multipart_threshold=multipart_threshold,
                progress_callback=progress_callback,
                max_workers=max_workers,
                start_delay=start_delay,
            )
            for key in stats:
                stats[key] = upload_stats.get(key, 0)
        elif self.output.quiet:
            for decision in decisions:
                SyncResult.record_into(stats, execute(decision))
        else:
            with self.progress_bar_factory.create_progress_bar() as progress:
                task = progress.add_task("Uploading files...", total=len(decisions))
                for decision in decisions:
                    outcome = execute(decision)
                    SyncResult.record_into(stats, outcome)
                    if outcome.status == OperationStatus.FAILED:
                        self.output.error(
                            f"Failed to upload {decision.relative_path}: "
                            f"{outcome.error}"
                        )
                    progress.update(task, advance=1)

        return stats

    def _execute_download_decisions(
        self,
        decisions: list[SyncDecision],
        pair: SyncPair,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        max_workers: int = 1,
        sync_progress_tracker: Optional[SyncProgressTracker] = None,
    ) -> dict:
        """Execute downloads and count only successful outcomes."""
        stats = {"downloads": 0, "errors": 0, "skips": 0, "cancelled": 0}
        chunk_size = DEFAULT_CHUNK_SIZE
        multipart_threshold = DEFAULT_MULTIPART_THRESHOLD

        if sync_progress_tracker:
            batch_total_bytes = sum(
                decision.destination_file.size
                for decision in decisions
                if decision.destination_file
            )
            sync_progress_tracker.on_download_batch_start(
                directory=str(pair.source),
                num_files=len(decisions),
                total_bytes=batch_total_bytes,
            )

        def execute(
            decision: SyncDecision,
            callback: Optional[Callable[[int, int], None]],
        ) -> OperationResult:
            try:
                return self._execute_single_decision(
                    decision,
                    pair,
                    chunk_size,
                    multipart_threshold,
                    callback,
                )
            except Exception as error:
                return OperationResult(decision, OperationStatus.FAILED, error)

        if max_workers > 1 and len(decisions) > 1:
            download_stats = self._execute_decisions_parallel(
                decisions,
                pair,
                chunk_size=chunk_size,
                multipart_threshold=multipart_threshold,
                progress_callback=progress_callback,
                max_workers=max_workers,
                start_delay=0.0,
            )
            for key in stats:
                stats[key] = download_stats.get(key, 0)
        elif sync_progress_tracker:
            for decision in decisions:
                file_path = decision.relative_path
                if decision.destination_file:
                    sync_progress_tracker.on_download_file_start(
                        file_path, decision.destination_file.size
                    )
                    callback = sync_progress_tracker.create_download_progress_callback(
                        file_path
                    )
                else:
                    callback = None
                outcome = execute(decision, callback)
                SyncResult.record_into(stats, outcome)
                if outcome.status == OperationStatus.SUCCESS:
                    sync_progress_tracker.on_download_file_complete(file_path)
                elif outcome.status == OperationStatus.FAILED:
                    sync_progress_tracker.on_download_file_error(
                        file_path, str(outcome.error)
                    )
                    if not self.output.quiet:
                        self.output.error(
                            f"Failed to download {file_path}: {outcome.error}"
                        )
        elif self.output.quiet:
            for decision in decisions:
                SyncResult.record_into(stats, execute(decision, progress_callback))
        else:
            with self.progress_bar_factory.create_progress_bar() as progress:
                task = progress.add_task("Downloading files...", total=len(decisions))
                for decision in decisions:
                    outcome = execute(decision, progress_callback)
                    SyncResult.record_into(stats, outcome)
                    if outcome.status == OperationStatus.FAILED:
                        self.output.error(
                            f"Failed to download {decision.relative_path}: "
                            f"{outcome.error}"
                        )
                    progress.update(task, advance=1)

        if sync_progress_tracker:
            sync_progress_tracker.on_download_batch_complete(
                directory=str(pair.source), num_downloaded=stats["downloads"]
            )

        return stats

    def _display_summary(self, stats: dict, dry_run: bool) -> None:
        """Display sync summary.

        Args:
            stats: Statistics dictionary
            dry_run: Whether this was a dry run
        """
        self.output.print("")
        if dry_run:
            self.output.success("Dry run complete!")
        else:
            self.output.success("Sync complete!")

        # Show statistics
        total_actions = (
            stats["uploads"]
            + stats["downloads"]
            + stats["deletes_local"]
            + stats["deletes_remote"]
            + stats.get("renames_local", 0)
            + stats.get("renames_remote", 0)
        )
        errors = stats.get("errors", 0)

        if total_actions > 0 or errors > 0:
            self.output.info(f"Total actions: {total_actions}")
            if stats["uploads"] > 0:
                self.output.info(f"  Uploaded: {stats['uploads']}")
            if stats["downloads"] > 0:
                self.output.info(f"  Downloaded: {stats['downloads']}")
            if stats.get("renames_local", 0) > 0:
                self.output.info(f"  Renamed locally: {stats['renames_local']}")
            if stats.get("renames_remote", 0) > 0:
                self.output.info(f"  Renamed remotely: {stats['renames_remote']}")
            if stats["deletes_local"] > 0:
                self.output.info(f"  Deleted locally: {stats['deletes_local']}")
            if stats["deletes_remote"] > 0:
                self.output.info(f"  Deleted remotely: {stats['deletes_remote']}")
            if stats.get("skips", 0) > 0:
                self.output.info(f"  Already synced: {stats['skips']}")
            if errors > 0:
                self.output.error(f"  Failed: {errors}")
        else:
            skips = stats.get("skips", 0)
            if skips > 0:
                self.output.info(
                    f"No changes needed - {skips} file(s) already in sync!"
                )
            else:
                self.output.info("No changes needed - everything is in sync!")

    def download_folder(
        self,
        remote_entry: FileEntry,
        local_path: Path,
        storage_id: int = 0,
        overwrite: bool = True,
        max_workers: int = 1,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        sync_progress_tracker: Optional[SyncProgressTracker] = None,
    ) -> dict:
        """Download a folder and its contents using sync infrastructure.

        This method provides a sync-based alternative to recursive folder downloads,
        reusing the tested SyncEngine infrastructure for better reliability.

        Args:
            remote_entry: The remote folder entry to download
            local_path: Local directory path to download into
            storage_id: Storage ID (0 for personal/default storage)
            overwrite: If True, overwrite existing local files
                (DESTINATION_BACKUP mode). If False, delete local files
                not in cloud (DESTINATION_TO_SOURCE mode).
            max_workers: Number of parallel download workers
            progress_callback: Optional callback for progress updates
            sync_progress_tracker: Optional progress tracker for detailed progress
                                  events (batch downloads, file downloads, etc.)

        Returns:
            Dictionary with download statistics:
            - downloads: Number of files downloaded
            - skips: Number of files skipped
            - errors: Number of failed downloads

        Examples (illustrative; remote_entry is supplied by the adapter):
            stats = engine.download_folder(
                remote_entry,
                Path("/local/dest"),
                overwrite=True,
            )
        """
        # Validate local path
        if local_path.exists() and local_path.is_file():
            raise ValueError(
                f"Cannot download to {local_path}: a file with this name exists"
            )

        # Create local directory if it doesn't exist
        local_path.mkdir(parents=True, exist_ok=True)

        # Choose sync mode based on overwrite flag
        # DESTINATION_BACKUP: Download only, never delete local files
        # DESTINATION_TO_SOURCE: Mirror cloud to local
        # (deletes local files not in cloud)
        sync_mode = (
            SyncMode.DESTINATION_BACKUP if overwrite else SyncMode.DESTINATION_TO_SOURCE
        )

        if not self.output.quiet:
            mode_desc = "overwrite" if overwrite else "mirror (will delete local-only)"
            self.output.info(f"Downloading folder: {remote_entry.name}")
            self.output.info(f"Mode: {mode_desc}")
            self.output.info(f"Destination: {local_path}")
            self.output.print("")

        # Get all remote files recursively from the folder
        manager = self.entries_manager_factory(self.client, storage_id)
        scanner = self._create_scanner()

        # Scan remote folder
        if sync_progress_tracker:
            # Scan without Rich progress (external display is active)
            entries_with_paths = manager.get_all_recursive(
                folder_id=remote_entry.id,
                path_prefix="",
            )
        else:
            with self.progress_bar_factory.create_progress_bar() as progress:
                task = progress.add_task("Scanning remote folder...", total=None)

                # Get all files in the remote folder recursively
                entries_with_paths = manager.get_all_recursive(
                    folder_id=remote_entry.id,
                    path_prefix="",
                )

                progress.update(
                    task, description=f"Found {len(entries_with_paths)} remote file(s)"
                )

        # Convert to RemoteFile objects (filters out folders)
        remote_files = scanner.scan_destination(entries_with_paths)

        if not remote_files:
            if not self.output.quiet:
                self.output.info("No files found in remote folder")
            return {"downloads": 0, "skips": 0, "errors": 0}

        # Build remote file map
        remote_file_map = {f.relative_path: f for f in remote_files}

        # Scan local files if needed for comparison
        local_files = scanner.scan_source(local_path)
        local_file_map = {f.relative_path: f for f in local_files}

        # Compare and create decisions
        comparator = FileComparator(
            sync_mode, comparison_mode=self.config.comparison_mode
        )
        decisions = comparator.compare_files(local_file_map, remote_file_map)

        # Filter to only download actions
        download_decisions = [d for d in decisions if d.action == SyncAction.DOWNLOAD]
        skip_decisions = [d for d in decisions if d.action == SyncAction.SKIP]

        if not self.output.quiet:
            self.output.info(f"Files to download: {len(download_decisions)}")
            if skip_decisions:
                self.output.info(
                    f"Files to skip (already exist): {len(skip_decisions)}"
                )
            self.output.print("")

        # Execute downloads
        stats = {"downloads": 0, "skips": len(skip_decisions), "errors": 0}

        if not download_decisions:
            if not self.output.quiet:
                self.output.info("All files already exist locally")
            return stats

        # Create a temporary pair for execution
        temp_pair = SyncPair(
            source=local_path,
            destination="",  # Not used for download-only
            sync_mode=sync_mode,
            storage_id=storage_id,
        )

        # Execute downloads using the same pattern as upload_folder
        download_stats = self._execute_download_decisions(
            download_decisions,
            temp_pair,
            progress_callback=progress_callback,
            max_workers=max_workers,
            sync_progress_tracker=sync_progress_tracker,
        )
        stats["downloads"] = download_stats["downloads"]
        stats["errors"] = download_stats["errors"]

        # Display summary
        if not self.output.quiet:
            self.output.print("")
            self.output.success("Download complete!")
            self.output.info(f"  Downloaded: {stats['downloads']} file(s)")
            if stats["skips"] > 0:
                self.output.info(f"  Skipped: {stats['skips']} file(s)")
            if stats["errors"] > 0:
                self.output.warning(f"  Failed: {stats['errors']} file(s)")

        return stats

    def upload_folder(
        self,
        local_path: Path,
        remote_path: str,
        storage_id: int = 0,
        parent_id: Optional[int] = None,
        max_workers: int = 1,
        start_delay: float = 0.0,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        multipart_threshold: int = DEFAULT_MULTIPART_THRESHOLD,
        files_to_skip: Optional[set[str]] = None,
        file_renames: Optional[dict[str, str]] = None,
    ) -> dict:
        """Upload a local folder using sync infrastructure.

        This method provides a sync-based approach to folder uploads,
        reusing the tested SyncEngine infrastructure for better reliability.

        Args:
            local_path: Local directory path to upload
            remote_path: Remote path prefix for uploads (e.g., "folder/subfolder")
            storage_id: Storage ID (0 for personal/default storage)
            parent_id: Optional parent folder ID in remote storage
            max_workers: Number of parallel upload workers
            start_delay: Delay in seconds between starting each parallel upload
            progress_callback: Optional callback for progress updates
            chunk_size: Chunk size for multipart uploads (bytes)
            multipart_threshold: Threshold for using multipart upload (bytes)
            files_to_skip: Set of relative paths to skip (for duplicate handling)
            file_renames: Dict mapping original paths to renamed paths

        Returns:
            Dictionary with upload statistics:
            - uploads: Number of files uploaded
            - skips: Number of files skipped
            - errors: Number of failed uploads

        Examples (illustrative; configure the engine with a storage adapter):
            stats = engine.upload_folder(
                Path("/local/folder"),
                "archive",
                max_workers=4,
            )
        """
        # Validate local path
        if not local_path.exists():
            raise ValueError(f"Local path does not exist: {local_path}")
        if not local_path.is_dir():
            raise ValueError(f"Local path is not a directory: {local_path}")

        files_to_skip = files_to_skip or set()
        file_renames = file_renames or {}

        if not self.output.quiet:
            self.output.info(f"Uploading folder: {local_path}")
            self.output.info(f"Remote path: {remote_path}")
            if max_workers > 1:
                self.output.info(f"Parallel workers: {max_workers}")
            self.output.print("")

        # Scan local files
        scanner = self._create_scanner()

        with self.progress_bar_factory.create_progress_bar() as progress:
            task = progress.add_task("Scanning local directory...", total=None)
            local_files = scanner.scan_source(local_path)
            progress.update(task, description=f"Found {len(local_files)} local file(s)")

        if not local_files:
            if not self.output.quiet:
                self.output.info("No files found in local folder")
            return {"uploads": 0, "skips": 0, "errors": 0}

        # Filter skipped files and apply renames
        upload_decisions: list[SyncDecision] = []
        skipped_count = 0

        for local_file in local_files:
            rel_path = local_file.relative_path

            # Check if file should be skipped
            if rel_path in files_to_skip:
                skipped_count += 1
                if not self.output.quiet:
                    self.output.info(f"Skipping: {rel_path}")
                continue

            # Apply rename if specified
            upload_path = file_renames.get(rel_path, rel_path)

            # Create upload decision
            decision = SyncDecision(
                action=SyncAction.UPLOAD,
                reason="New local file",
                source_file=local_file,
                destination_file=None,
                relative_path=upload_path,
            )
            upload_decisions.append(decision)

        if not self.output.quiet:
            self.output.info(f"Files to upload: {len(upload_decisions)}")
            if skipped_count > 0:
                self.output.info(f"Files to skip: {skipped_count}")
            self.output.print("")

        # Track statistics
        stats = {"uploads": 0, "skips": skipped_count, "errors": 0}

        if not upload_decisions:
            if not self.output.quiet:
                self.output.info("No files to upload")
            return stats

        # Create a temporary pair for execution
        temp_pair = SyncPair(
            source=local_path,
            destination=remote_path,
            sync_mode=SyncMode.SOURCE_BACKUP,
            storage_id=storage_id,
        )

        # Execute uploads
        upload_stats = self._execute_upload_decisions(
            upload_decisions,
            temp_pair,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            progress_callback=progress_callback,
            max_workers=max_workers,
            start_delay=start_delay,
        )
        stats["uploads"] = upload_stats["uploads"]
        stats["errors"] = upload_stats["errors"]

        # Display summary
        if not self.output.quiet:
            self.output.print("")
            self.output.success("Upload complete!")
            self.output.info(f"  Uploaded: {stats['uploads']} file(s)")
            if stats["skips"] > 0:
                self.output.info(f"  Skipped: {stats['skips']} file(s)")
            if stats["errors"] > 0:
                self.output.warning(f"  Failed: {stats['errors']} file(s)")

        return stats
