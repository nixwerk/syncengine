"""Traditional synchronization strategy implementation."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..comparator import FileComparator, SyncAction
from ..modes import SyncMode
from ..results import OperationResult, OperationStatus, SyncResult
from ..run_context import SyncRunContext
from ..state import (
    build_destination_tree_from_files,
    build_source_tree_from_files,
    validate_state_against_current_files,
)

if TYPE_CHECKING:
    from ..engine import SyncEngine

logger = logging.getLogger(__name__)


class TraditionalSyncStrategy:
    def sync_pair(self, engine: SyncEngine, context: SyncRunContext) -> SyncResult:  # noqa: C901
        """Traditional sync: scan all files upfront, then process."""
        pair = context.pair
        options = context.options
        dry_run = options.dry_run
        chunk_size = options.chunk_size
        multipart_threshold = options.multipart_threshold
        progress_callback = options.progress_callback
        max_workers = options.max_workers
        start_delay = options.start_delay
        sync_progress_tracker = context.progress
        force_upload = options.force_upload
        force_download = options.force_download
        initial_sync_preference = options.initial_sync_preference
        user_set_preference = context.user_set_initial_sync_preference
        force_upload_paths = set(options.force_upload_paths)
        state_manager = context.state_manager
        scanner = context.scanner
        # Load previous sync state for TWO_WAY mode (for deletion and rename detection)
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
                previous_synced_files = state.synced_files
                previous_local_tree = state.source_tree
                previous_remote_tree = state.destination_tree
                logger.debug(
                    f"Loaded previous sync state with "
                    f"{len(previous_synced_files)} files, "
                    f"local_tree: {state.source_tree.size}, "
                    f"remote_tree: {state.destination_tree.size}"
                )
            else:
                is_initial_sync = True
                logger.debug("No previous state found - this is an initial sync")

        # Step 1: Scan files
        # Skip internal Progress spinner if external tracker is managing display
        if sync_progress_tracker:
            # Scan without Rich progress (external display is active)
            source_scan_result = scanner.scan_source_with_health(pair.source)
            local_files = source_scan_result.files
            logger.debug(f"Found {len(local_files)} local file(s)")

            destination_scan_result = engine._scan_remote_with_health(pair)
            remote_files = destination_scan_result.files
            logger.debug(f"Found {len(remote_files)} remote file(s)")
        else:
            # Use progress indicator for scanning
            with engine.progress_bar_factory.create_progress_bar() as progress:
                task = progress.add_task("Scanning local directory...", total=None)
                source_scan_result = scanner.scan_source_with_health(pair.source)
                local_files = source_scan_result.files
                progress.update(
                    task, description=f"Found {len(local_files)} local file(s)"
                )

                task = progress.add_task("Scanning remote directory...", total=None)
                destination_scan_result = engine._scan_remote_with_health(pair)
                remote_files = destination_scan_result.files
                progress.update(
                    task, description=f"Found {len(remote_files)} remote file(s)"
                )
        # Build dictionaries for comparison
        local_file_map = {f.relative_path: f for f in local_files}
        remote_file_map = {f.relative_path: f for f in remote_files}

        # Check for risky initial sync patterns and warn user
        engine._check_initial_sync_risks(
            pair, local_files, remote_files, is_initial_sync, user_set_preference
        )

        # Validate state against current files (if state was loaded)
        if (
            pair.sync_mode == SyncMode.TWO_WAY
            and state
            and source_scan_result.complete
            and destination_scan_result.complete
        ):
            validated_synced_files = validate_state_against_current_files(
                state, local_file_map, remote_file_map
            )
            # Replace previous_synced_files with validated set
            previous_synced_files = validated_synced_files

        # Step 2: Compare files and determine actions (with rename detection)
        comparator = FileComparator(
            pair.sync_mode,
            previous_synced_files,
            previous_local_tree,
            previous_remote_tree,
            force_upload,
            force_download,
            is_initial_sync,
            initial_sync_preference,
            comparison_mode=engine.config.comparison_mode,
            force_upload_paths=force_upload_paths,
        )
        context.comparator = comparator
        decisions = comparator.compare_files(local_file_map, remote_file_map)
        decisions, suppressed_decisions = engine._filter_incomplete_scan_decisions(
            decisions, source_scan_result.complete, destination_scan_result.complete
        )

        # Step 3: Display plan
        stats = engine._categorize_decisions(decisions)
        stats["skips"] += len(suppressed_decisions)
        engine._display_sync_plan(stats, decisions, dry_run)

        # Step 4: Handle conflicts if any
        if stats["conflicts"] > 0 and not dry_run:
            decisions = engine._handle_conflicts(decisions)
            # Recalculate stats after conflict resolution
            stats = engine._categorize_decisions(decisions)
            stats["skips"] += len(suppressed_decisions)

        # Step 5: Execute actions
        if dry_run:
            execution_result = SyncResult.from_decisions(decisions, dry_run=True)
            for decision in suppressed_decisions:
                execution_result.record(
                    OperationResult(decision, OperationStatus.SKIPPED)
                )
            stats = execution_result.to_dict()

        if not dry_run:
            execution_result = engine._execute_decisions(
                decisions,
                pair,
                chunk_size,
                multipart_threshold,
                progress_callback,
                max_workers,
                start_delay,
            )
            for decision in suppressed_decisions:
                execution_result.record(
                    OperationResult(decision, OperationStatus.SKIPPED)
                )
            stats = execution_result.to_dict()

            # Save sync state after successful sync (for TWO_WAY mode)
            state_scan_complete = (
                source_scan_result.complete and destination_scan_result.complete
            )
            if pair.sync_mode == SyncMode.TWO_WAY and state_scan_complete:
                # After sync, the synced files are those that exist in both
                # locations. This includes: files that already existed, newly
                # uploaded, newly downloaded.
                # But excludes: deleted files (both local and remote deletions)
                # and FAILED operations (uploads/downloads that threw exceptions)

                if engine.config.verify_operations:
                    # SAFE MODE: Rescan and verify that operations actually
                    # succeeded
                    # Build full tree state for v2 format
                    # IMPORTANT: We need to rescan local files AFTER downloads
                    # to capture newly downloaded files in the source_tree.
                    # The original local_files was scanned before downloads,
                    # so it won't include downloaded files.
                    local_scan_after_sync = scanner.scan_source_with_health(pair.source)
                    local_files_after_sync = local_scan_after_sync.files

                    # Similarly, rescan remote files AFTER uploads to verify
                    # they succeeded. This allows us to detect failed uploads.
                    remote_scan_after_sync = engine._scan_remote_with_health(pair)
                    remote_files_after_sync = remote_scan_after_sync.files
                    state_scan_complete = (
                        local_scan_after_sync.complete
                        and remote_scan_after_sync.complete
                    )

                    # Build maps for quick lookup
                    local_file_map_after_sync = {
                        f.relative_path: f for f in local_files_after_sync
                    }
                    remote_file_map_after_sync = {
                        f.relative_path: f for f in remote_files_after_sync
                    }

                    # Determine which files are actually synced by verifying they exist
                    # in both locations after sync operations
                    current_synced_files: set[str] = set()
                    synced_local_files = []
                    synced_remote_files = []

                    for decision in decisions:
                        if decision.action == SyncAction.SKIP:
                            # Files that were already in sync
                            current_synced_files.add(decision.relative_path)
                            if decision.relative_path in local_file_map_after_sync:
                                synced_local_files.append(
                                    local_file_map_after_sync[decision.relative_path]
                                )
                            if decision.relative_path in remote_file_map_after_sync:
                                synced_remote_files.append(
                                    remote_file_map_after_sync[decision.relative_path]
                                )
                        elif decision.action == SyncAction.UPLOAD:
                            # Files uploaded to remote - verify both local
                            # and remote files exist
                            local_exists = (
                                decision.relative_path in local_file_map_after_sync
                            )
                            remote_exists = (
                                decision.relative_path in remote_file_map_after_sync
                            )

                            if local_exists and remote_exists:
                                # Upload succeeded - file exists on both sides
                                current_synced_files.add(decision.relative_path)
                                synced_local_files.append(
                                    local_file_map_after_sync[decision.relative_path]
                                )
                                synced_remote_files.append(
                                    remote_file_map_after_sync[decision.relative_path]
                                )
                            elif local_exists:
                                # Upload failed but local file still exists
                                # Add to local tree but NOT to synced files
                                # or remote tree
                                synced_local_files.append(
                                    local_file_map_after_sync[decision.relative_path]
                                )
                                logger.warning(
                                    f"Upload of {decision.relative_path} failed "
                                    f"(local_exists={local_exists}, "
                                    f"remote_exists={remote_exists}) "
                                    "- will retry on next sync"
                                )
                            else:
                                # Both missing - something is very wrong
                                logger.warning(
                                    f"Upload of {decision.relative_path} failed "
                                    f"(local_exists={local_exists}, "
                                    f"remote_exists={remote_exists}) "
                                    "- local file also missing"
                                )
                        elif decision.action == SyncAction.DOWNLOAD:
                            # Files downloaded to local - verify both local
                            # and remote files exist
                            local_exists = (
                                decision.relative_path in local_file_map_after_sync
                            )
                            remote_exists = (
                                decision.relative_path in remote_file_map_after_sync
                            )

                            if local_exists and remote_exists:
                                # Download succeeded - file exists on both sides
                                current_synced_files.add(decision.relative_path)
                                synced_local_files.append(
                                    local_file_map_after_sync[decision.relative_path]
                                )
                                synced_remote_files.append(
                                    remote_file_map_after_sync[decision.relative_path]
                                )
                            elif remote_exists:
                                # Download failed but remote file still exists
                                # Add to remote tree but NOT to synced files
                                # or local tree
                                synced_remote_files.append(
                                    remote_file_map_after_sync[decision.relative_path]
                                )
                                logger.warning(
                                    f"Download of {decision.relative_path} "
                                    f"failed (local_exists={local_exists}, "
                                    f"remote_exists={remote_exists}) "
                                    "- will retry on next sync"
                                )
                            else:
                                # Both missing - something is very wrong
                                logger.warning(
                                    f"Download of {decision.relative_path} "
                                    f"failed (local_exists={local_exists}, "
                                    f"remote_exists={remote_exists}) "
                                    "- remote file also missing"
                                )
                        # DELETE_SOURCE/DELETE_DESTINATION are NOT added
                        # (no longer exist)

                    local_tree = build_source_tree_from_files(synced_local_files)
                    remote_tree = build_destination_tree_from_files(synced_remote_files)
                else:
                    # FAST MODE: Assume operations succeeded without verification
                    # This is the old behavior - faster but less safe
                    current_synced_files = {
                        decision.relative_path
                        for decision in decisions
                        if decision.action
                        in (SyncAction.SKIP, SyncAction.UPLOAD, SyncAction.DOWNLOAD)
                    }
                    local_tree = build_source_tree_from_files(local_files)
                    remote_tree = build_destination_tree_from_files(remote_files)

                if state_scan_complete:
                    state_manager.save_state(
                        pair.source,
                        pair.destination,
                        synced_files=current_synced_files,
                        source_tree=local_tree,
                        destination_tree=remote_tree,
                        storage_id=pair.storage_id,
                    )
                    logger.debug(
                        f"Saved sync state with {len(current_synced_files)} files "
                        f"(local_tree: {local_tree.size}, "
                        f"remote_tree: {remote_tree.size})"
                    )
                else:
                    logger.warning(
                        "Not saving sync state because a post-sync scan was incomplete"
                    )

        # Step 6: Display summary
        if not engine.output.quiet:
            engine._display_summary(stats, dry_run)

        return execution_result
