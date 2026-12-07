"""User-facing synchronization reporting and summary statistics."""

import logging

from .comparator import SyncAction, SyncDecision
from .modes import SyncMode
from .pair import SyncPair
from .protocols import OutputHandlerProtocol
from .scanner import DestinationFile, SourceFile

logger = logging.getLogger(__name__)


class SyncReporter:
    """Format plans, outcomes, and safety warnings for an output handler."""

    def __init__(self, output: OutputHandlerProtocol) -> None:
        self.output = output

    @staticmethod
    def create_empty_stats() -> dict:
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

    @staticmethod
    def categorize_decisions(decisions: list[SyncDecision]) -> dict:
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

    def filter_incomplete_scan_decisions(
        self,
        decisions: list[SyncDecision],
        source_scan_complete: bool,
        destination_scan_complete: bool,
        *,
        warn: bool = True,
    ) -> tuple[list[SyncDecision], list[SyncDecision]]:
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

    def display_sync_plan(
        self, stats: dict, decisions: list[SyncDecision], dry_run: bool
    ) -> None:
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

        if stats["conflicts"] > 0:
            self.output.print("")
            self.output.warning("Conflict details:")
            for decision in decisions:
                if decision.action == SyncAction.CONFLICT:
                    self.output.warning(
                        f"  {decision.relative_path}: {decision.reason}"
                    )

        self.output.print("")

    @staticmethod
    def handle_conflicts(decisions: list[SyncDecision]) -> list[SyncDecision]:
        updated_decisions = []
        for decision in decisions:
            if decision.action == SyncAction.CONFLICT:
                updated_decisions.append(
                    SyncDecision(
                        relative_path=decision.relative_path,
                        action=SyncAction.SKIP,
                        reason="Conflict - skipping",
                        source_file=decision.source_file,
                        destination_file=decision.destination_file,
                    )
                )
            else:
                updated_decisions.append(decision)
        return updated_decisions

    def check_initial_sync_risks(
        self,
        pair: SyncPair,
        local_files: list[SourceFile],
        remote_files: list[DestinationFile],
        is_initial_sync: bool,
        user_set_preference: bool,
    ) -> None:
        if pair.sync_mode != SyncMode.TWO_WAY or not is_initial_sync:
            return
        if user_set_preference or self.output.quiet:
            return

        source_count = len(local_files)
        dest_count = len(remote_files)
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

    def display_summary(self, stats: dict, dry_run: bool) -> None:
        self.output.print("")
        if dry_run:
            self.output.success("Dry run complete!")
        else:
            self.output.success("Sync complete!")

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
