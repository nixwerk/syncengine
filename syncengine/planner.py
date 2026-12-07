"""Planning service for source and destination snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from .comparator import FileComparator, SyncDecision
from .models import ComparisonMode
from .modes import SyncMode
from .protocols import StorageCapabilities
from .scanner import DestinationFile, SourceFile
from .state import DestinationTree, SourceTree

if TYPE_CHECKING:
    from .modes import InitialSyncPreference


@dataclass(frozen=True)
class SyncPlanOptions:
    """Previous state and policy inputs for one planning operation."""

    sync_mode: SyncMode
    previous_synced_files: Optional[set[str]] = None  # noqa: UP045
    previous_source_tree: Optional[SourceTree] = None  # noqa: UP045
    previous_destination_tree: Optional[DestinationTree] = None  # noqa: UP045
    force_upload: bool = False
    force_download: bool = False
    is_initial_sync: bool = False
    initial_sync_preference: Optional[InitialSyncPreference] = None  # noqa: UP045
    force_upload_paths: Optional[set[str]] = None  # noqa: UP045


class SyncPlanner:
    """Build synchronization decisions without depending on engine orchestration."""

    def __init__(
        self, comparison_mode: ComparisonMode, capabilities: StorageCapabilities
    ) -> None:
        self.comparison_mode = comparison_mode
        self.capabilities = capabilities

    def plan_files(
        self,
        source_files: dict[str, SourceFile],
        destination_files: dict[str, DestinationFile],
        options: SyncPlanOptions,
    ) -> list[SyncDecision]:
        """Plan decisions for complete source and destination snapshots."""
        return self._comparator(options).compare_files(source_files, destination_files)

    def plan_file(
        self,
        relative_path: str,
        source_file: Optional[SourceFile],  # noqa: UP045
        destination_file: Optional[DestinationFile],  # noqa: UP045
        options: SyncPlanOptions,
    ) -> SyncDecision:
        """Plan one file without performing snapshot-wide rename detection."""
        comparator = self._comparator(options)
        return comparator.compare_file(relative_path, source_file, destination_file)

    def _comparator(self, options: SyncPlanOptions) -> FileComparator:
        capabilities = self.capabilities
        content_hash_algorithm = (
            capabilities.content_hash_algorithm if capabilities.content_hash else None
        )
        return FileComparator(
            sync_mode=options.sync_mode,
            previous_synced_files=options.previous_synced_files,
            previous_source_tree=options.previous_source_tree,
            previous_destination_tree=options.previous_destination_tree,
            force_upload=options.force_upload,
            force_download=options.force_download,
            is_initial_sync=options.is_initial_sync,
            initial_sync_preference=options.initial_sync_preference,
            comparison_mode=self.comparison_mode,
            force_upload_paths=options.force_upload_paths,
            supports_stable_entry_id=capabilities.stable_entry_id,
            supports_move=capabilities.move,
            supports_modification_time=capabilities.modification_time,
            content_hash_algorithm=content_hash_algorithm,
        )
