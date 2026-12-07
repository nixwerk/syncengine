"""Streaming synchronization strategy implementation."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from ..modes import SyncMode
from ..results import SyncResult
from ..run_context import SyncRunContext
from ..scanner import DestinationFile, SourceFile
from ..state import build_destination_tree_from_files, build_source_tree_from_files

if TYPE_CHECKING:
    from ..engine import SyncEngine

logger = logging.getLogger(__name__)


class StreamingSyncStrategy:
    def sync_pair(self, engine: SyncEngine, context: SyncRunContext) -> SyncResult:
        """Streaming sync: process files in batches as they're discovered."""
        pair = context.pair
        options = context.options
        chunk_size = options.chunk_size
        multipart_threshold = options.multipart_threshold
        progress_callback = options.progress_callback
        batch_size = options.batch_size
        max_workers = options.max_workers
        start_delay = options.start_delay
        sync_progress_tracker = context.progress
        force_upload = options.force_upload
        force_download = options.force_download
        initial_sync_preference = options.initial_sync_preference
        force_upload_paths = set(options.force_upload_paths)
        state_manager = context.state_repository
        scanner = context.scanner
        start_time = time.time()
        logger.debug(f"Starting streaming sync at {start_time:.2f}")

        # Load previous sync state for TWO_WAY mode (for deletion detection)
        previous_synced_files: set[str] = set()
        previous_local_tree = None
        previous_remote_tree = None
        state = None
        is_initial_sync = False

        if pair.sync_mode == SyncMode.TWO_WAY:
            state = state_manager.load_state(
                pair.source, pair.destination, pair.storage_id
            )
            if state:
                previous_synced_files = state.get_synced_paths()
                previous_local_tree = state.source_tree
                previous_remote_tree = state.destination_tree
                logger.debug(
                    f"Loaded previous sync state with "
                    f"{len(previous_synced_files)} files, "
                    f"local_tree: {state.source_tree.size}, "
                    f"remote_tree: {state.destination_tree.size}"
                )
            else:
                # No previous state - this is initial sync
                is_initial_sync = True
                logger.debug("No previous sync state - this is an initial sync")

        # Step 1: Scan local files if needed
        source_scan_result = context.scanner_service.scan_local_files(
            pair,
            use_progress=sync_progress_tracker is None,
            scanner=scanner,
        )
        local_files = source_scan_result.files

        if not source_scan_result.complete:
            logger.warning(
                "Streaming local scan incomplete with %d issue(s)",
                len(source_scan_result.issues),
            )
            if not engine.output.quiet:
                engine.output.warning(
                    "Local scan incomplete; destructive operations based on missing "
                    "source files will be skipped"
                )

        # Build dictionary for comparison
        local_file_map = {f.relative_path: f for f in local_files}

        # Validate local files against state if we have state
        # For streaming mode, we can only validate local files now.
        # Remote validation happens incrementally as batches are processed.
        if state and pair.sync_mode == SyncMode.TWO_WAY:
            # For streaming, we validate only local side now
            # Create a temporary empty remote map for local-side validation
            validated_local_paths: set[str] = set()
            for path in previous_synced_files:
                # Check if local file still exists and matches state
                if path in local_file_map:
                    current_local = local_file_map[path]
                    state_local = state.source_tree.get_by_path(path)

                    if state_local:
                        # Validate size and mtime
                        size_matches = current_local.size == state_local.size
                        mtime_matches = (
                            abs(current_local.mtime - state_local.mtime) < 1.0
                        )

                        if size_matches and mtime_matches:
                            # Local file still valid, keep in synced set for now
                            # Final validation happens when we see the remote file
                            validated_local_paths.add(path)
                        else:
                            logger.debug(
                                f"Local file changed: {path} "
                                f"(size: {state_local.size} -> {current_local.size}, "
                                f"mtime: {state_local.mtime} -> {current_local.mtime})"
                            )
                    else:
                        # State has v1 format, assume valid if exists
                        validated_local_paths.add(path)
                else:
                    logger.debug(f"Local file deleted: {path}")

            # Don't update previous_synced_files here - keep original set
            # Comparator needs deleted files to trigger deletions
            # It checks previous_synced_files against current files
            original_synced_count = len(previous_synced_files)

            if len(validated_local_paths) < original_synced_count:
                invalidated = original_synced_count - len(validated_local_paths)
                logger.info(
                    f"Streaming mode local validation: "
                    f"{len(validated_local_paths)} files still valid, "
                    f"{invalidated} invalidated"
                )

        # Track statistics
        stats = context.reporter.create_empty_stats()

        # Track which remote files we've seen (for delete detection)
        seen_remote_paths: set[str] = set()

        # Track successfully synced files for state saving
        synced_files: set[str] = set()

        # Track synced file objects for building trees
        synced_local_file_map: dict[str, SourceFile] = {}
        synced_remote_file_map: dict[str, DestinationFile] = {}

        # Step 2: Process remote files in batches
        context.execution.process_remote_batches_streaming(
            pair=pair,
            scanner=scanner,
            local_file_map=local_file_map,
            seen_remote_paths=seen_remote_paths,
            stats=stats,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            progress_callback=progress_callback,
            batch_size=batch_size,
            max_workers=max_workers,
            start_delay=start_delay,
            previous_synced_files=previous_synced_files,
            previous_local_tree=previous_local_tree,
            previous_remote_tree=previous_remote_tree,
            synced_files=synced_files,
            synced_local_file_map=synced_local_file_map,
            synced_remote_file_map=synced_remote_file_map,
            force_upload=force_upload,
            force_upload_paths=force_upload_paths,
            force_download=force_download,
            is_initial_sync=is_initial_sync,
            source_scan_complete=source_scan_result.complete,
            initial_sync_preference=initial_sync_preference,
        )

        # Step 3: Handle local-only files (files that don't exist remotely)
        context.execution.process_local_only_files_streaming(
            pair=pair,
            local_files=local_files,
            seen_remote_paths=seen_remote_paths,
            stats=stats,
            chunk_size=chunk_size,
            multipart_threshold=multipart_threshold,
            progress_callback=progress_callback,
            max_workers=max_workers,
            start_delay=start_delay,
            previous_synced_files=previous_synced_files,
            synced_files=synced_files,
            synced_local_file_map=synced_local_file_map,
            force_upload=force_upload,
            force_upload_paths=force_upload_paths,
            force_download=force_download,
            is_initial_sync=is_initial_sync,
            initial_sync_preference=initial_sync_preference,
        )
        # Step 4: Save sync state after successful sync (for TWO_WAY mode)
        if pair.sync_mode == SyncMode.TWO_WAY and source_scan_result.complete:
            destination_scan_complete = True
            # If uploads happened, rescan remote to get uploaded file metadata
            # This is needed to populate destination_tree for verification
            if stats["uploads"] > 0 and synced_remote_file_map is not None:
                remote_scan_after_sync = engine.remote_tree_service.scan_pair(
                    pair, scanner, engine.spinner_factory
                )
                remote_files_after = remote_scan_after_sync.files
                destination_scan_complete = remote_scan_after_sync.complete
                for remote_file in remote_files_after:
                    if remote_file.relative_path in synced_files:
                        synced_remote_file_map[remote_file.relative_path] = remote_file

            # Build full tree state from tracked file objects
            local_tree = build_source_tree_from_files(
                list(synced_local_file_map.values())
            )
            remote_tree = build_destination_tree_from_files(
                list(synced_remote_file_map.values())
            )

            if destination_scan_complete:
                state_manager.save_state(
                    pair.source,
                    pair.destination,
                    source_tree=local_tree,
                    destination_tree=remote_tree,
                    storage_id=pair.storage_id,
                )
                logger.debug(
                    f"Saved sync state with {len(synced_files)} files "
                    f"(local_tree: {local_tree.size}, "
                    f"remote_tree: {remote_tree.size})"
                )
            else:
                logger.warning(
                    "Not saving sync state because the post-sync "
                    "remote scan was incomplete"
                )

        # Step 5: Display summary
        if not engine.output.quiet:
            context.reporter.display_summary(stats, dry_run=False)

        return SyncResult.from_statistics(stats)
