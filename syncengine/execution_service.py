"""Execution operations exposed to synchronization strategies."""

from collections.abc import Callable
from dataclasses import dataclass

from .results import SyncResult


@dataclass(frozen=True)
class SyncExecutionService:
    """Strategy-facing execution operations assembled by the engine facade."""

    execute_decisions: Callable[..., SyncResult]
    process_incremental_directory: Callable[..., dict]
    delete_remote_files_incremental: Callable[..., None]
    process_remote_batches_streaming: Callable[..., None]
    process_local_only_files_streaming: Callable[..., None]
