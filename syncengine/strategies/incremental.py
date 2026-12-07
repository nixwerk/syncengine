"""Incremental synchronization strategy implementation."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from ..constants import format_size
from ..modes import SyncMode
from ..results import SyncResult
from ..run_context import SyncRunContext

if TYPE_CHECKING:
    from ..engine import SyncEngine

logger = logging.getLogger(__name__)


class IncrementalSyncStrategy:
    def sync_pair(self, engine: SyncEngine, context: SyncRunContext) -> SyncResult:
        """Incremental sync: process directories level by level."""
        pair = context.pair
        options = context.options
        dry_run = options.dry_run
        chunk_size = options.chunk_size
        multipart_threshold = options.multipart_threshold
        progress_callback = options.progress_callback
        max_workers = options.max_workers
        start_delay = options.start_delay
        sync_progress_tracker = context.progress
        files_to_skip = set(options.files_to_skip)
        file_renames = dict(options.file_renames)
        force_upload = options.force_upload
        force_upload_paths = set(options.force_upload_paths)
        scanner = context.scanner
        start_time = time.time()
        logger.debug(f"Starting incremental sync at {start_time:.2f}")

        # Initialize skip/rename parameters
        files_to_skip = files_to_skip or set()
        file_renames = file_renames or {}

        if not engine.output.quiet:
            mode_str = "dry-run " if dry_run else ""
            engine.output.info(
                f"Using {mode_str}incremental sync mode (level-by-level)..."
            )

        # Initialize components
        manager = engine.entries_manager_factory(engine.client, pair.storage_id)
        logger.debug(f"FileEntriesManager created with storage_id={pair.storage_id}")
        stats = context.reporter.create_empty_stats()

        # Setup remote folder and get existing files
        # When remote is "/" or empty, files sync directly to cloud root (folder_id=0)
        # If pair.parent_id is set, use that directly instead of resolving path
        remote_folder_id = (
            pair.parent_id
            if pair.parent_id is not None
            else context.remote_tree.setup_pair_destination(pair, manager, dry_run)
        )
        if pair.parent_id is not None:
            logger.debug(f"Using parent_id from pair: {remote_folder_id}")
        logger.debug(
            f"Remote folder setup: remote='{pair.destination}', "
            f"folder_id={remote_folder_id}, dry_run={dry_run}"
        )

        # Determine effective remote folder name for display
        syncing_to_root = not pair.destination or pair.destination == "/"
        effective_remote_name = "/ (root)" if syncing_to_root else pair.destination

        # Show remote folder status to user
        if not engine.output.quiet:
            if syncing_to_root:
                # Syncing to root - folder_id is 0
                engine.output.success("Syncing directly to cloud root")
            elif remote_folder_id is not None:
                engine.output.success(
                    f"Remote folder '{effective_remote_name}' exists "
                    f"(id: {remote_folder_id})"
                )
            else:
                if dry_run:
                    engine.output.info(
                        f"Remote folder '{effective_remote_name}' does not exist yet "
                        "(will be created on actual sync)"
                    )
                else:
                    engine.output.info(
                        f"Remote folder '{effective_remote_name}' will be created"
                    )

        remote_file_index = engine.remote_tree_service.get_file_set(
            pair, manager, remote_folder_id
        )
        remote_file_set = remote_file_index.paths
        remote_file_ids = remote_file_index.entry_ids
        remote_file_sizes = remote_file_index.sizes
        destination_scan_complete = remote_file_index.complete
        logger.debug(
            f"Remote file set: {len(remote_file_set)} files found in workspace "
            f"{pair.storage_id}, folder_id={remote_folder_id}"
        )

        # Show remote file count to user
        if not engine.output.quiet:
            if len(remote_file_set) > 0:
                total_remote_size = sum(remote_file_sizes.values())
                size_str = format_size(total_remote_size)
                engine.output.info(
                    f"Found {len(remote_file_set)} file(s) already on remote "
                    f"({size_str})"
                )
            else:
                engine.output.info("No files found on remote yet")
            engine.output.print("")  # Empty line for readability

        # Track all local files seen (for deletion detection)
        local_file_set: set[str] = set()
        local_scan_complete = True

        # Process directories using BFS
        dirs_to_process = [pair.source]
        total_files_processed = 0
        total_dirs_processed = 0

        while dirs_to_process:
            if engine.pause_controller.removed:
                logger.debug("Sync cancelled")
                break

            current_dir = dirs_to_process.pop(0)
            total_dirs_processed += 1

            # Process single directory
            dir_result = context.execution.process_incremental_directory(
                current_dir=current_dir,
                pair=pair,
                scanner=scanner,
                remote_file_set=remote_file_set,
                remote_file_sizes=remote_file_sizes,
                stats=stats,
                dry_run=dry_run,
                chunk_size=chunk_size,
                multipart_threshold=multipart_threshold,
                progress_callback=progress_callback,
                max_workers=max_workers,
                start_delay=start_delay,
                sync_progress_tracker=sync_progress_tracker,
                files_to_skip=files_to_skip,
                file_renames=file_renames,
                force_upload=force_upload,
                force_upload_paths=force_upload_paths,
            )

            # Track local files seen
            local_file_set.update(dir_result.get("local_files", []))
            local_scan_complete = local_scan_complete and dir_result.get(
                "scan_complete", True
            )

            # Add subdirectories to queue
            dirs_to_process.extend(dir_result["subdirs"])
            total_files_processed += dir_result["files_count"]

            # Log progress periodically
            if total_dirs_processed % 100 == 0:
                elapsed = time.time() - start_time
                logger.debug(
                    f"Progress: {total_dirs_processed} dirs, "
                    f"{total_files_processed} files, "
                    f"{stats['uploads']} uploads in {elapsed:.1f}s"
                )

        # Handle remote deletions for SOURCE_TO_DESTINATION mode
        # (files that exist remotely but not locally should be deleted)
        if pair.sync_mode == SyncMode.SOURCE_TO_DESTINATION:
            files_to_delete = remote_file_set - local_file_set
            if files_to_delete and local_scan_complete and destination_scan_complete:
                context.execution.delete_remote_files_incremental(
                    files_to_delete=files_to_delete,
                    remote_file_ids=remote_file_ids,
                    stats=stats,
                    dry_run=dry_run,
                )
            elif files_to_delete:
                stats["skips"] += len(files_to_delete)
                logger.warning(
                    "Suppressed %d remote deletion(s) because a scan was incomplete",
                    len(files_to_delete),
                )
                if not engine.output.quiet:
                    engine.output.warning(
                        f"Skipped {len(files_to_delete)} remote deletion(s) because "
                        "a local or remote scan was incomplete"
                    )
        # Display summary
        elapsed = time.time() - start_time
        logger.debug(
            f"Incremental sync completed: {total_dirs_processed} dirs, "
            f"{total_files_processed} files in {elapsed:.1f}s"
        )

        if not engine.output.quiet:
            context.reporter.display_summary(stats, dry_run=dry_run)

        return SyncResult.from_statistics(stats, dry_run=dry_run)
