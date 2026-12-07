"""Per-run options and collaborators for synchronization strategies."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Optional

from .constants import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_MULTIPART_THRESHOLD,
)
from .execution_service import SyncExecutionService
from .pair import SyncPair
from .planner import SyncPlanner
from .progress import SyncProgressTracker
from .remote_tree import RemoteTreeService
from .reporter import SyncReporter
from .scanner import DirectoryScanner
from .scanner_service import SyncScannerService
from .state import SyncStateManager

if TYPE_CHECKING:
    from .modes import InitialSyncPreference


@dataclass(frozen=True)
class SyncRunOptions:
    """Normalized, immutable options for one ``sync_pair`` invocation."""

    dry_run: bool = False
    chunk_size: int = DEFAULT_CHUNK_SIZE
    multipart_threshold: int = DEFAULT_MULTIPART_THRESHOLD
    batch_size: int = DEFAULT_BATCH_SIZE
    max_workers: int = 1
    start_delay: float = 0.0
    force_upload: bool = False
    force_download: bool = False
    files_to_skip: AbstractSet[str] = field(default_factory=frozenset)
    file_renames: Mapping[str, str] = field(default_factory=dict)
    initial_sync_preference: Optional[InitialSyncPreference] = None  # noqa: UP045
    progress_callback: Optional[Callable[[int, int], None]] = None  # noqa: UP045
    use_streaming: bool = True
    force_upload_paths: AbstractSet[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(self, "files_to_skip", frozenset(self.files_to_skip))
        object.__setattr__(
            self, "file_renames", MappingProxyType(dict(self.file_renames))
        )
        object.__setattr__(
            self, "force_upload_paths", frozenset(self.force_upload_paths)
        )


@dataclass
class SyncRunContext:
    """Runtime collaborators and state shared by a selected sync strategy."""

    pair: SyncPair
    options: SyncRunOptions
    scanner: DirectoryScanner
    state_repository: SyncStateManager
    planner: SyncPlanner
    execution: SyncExecutionService
    reporter: SyncReporter
    remote_tree: RemoteTreeService
    scanner_service: SyncScannerService
    progress: Optional[SyncProgressTracker] = None  # noqa: UP045
    user_set_initial_sync_preference: bool = False
