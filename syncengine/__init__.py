"""Storage-agnostic synchronization between a local source and a destination."""

from ._version import __version__
from .engine import SyncEngine
from .models import ComparisonMode, SyncConfig
from .modes import InitialSyncPreference, SyncMode
from .pair import SyncPair
from .progress import SyncProgressEvent, SyncProgressInfo, SyncProgressTracker
from .protocols import (
    FileEntriesManagerProtocol,
    FileEntryProtocol,
    OutputHandlerProtocol,
    ProgressBarContextProtocol,
    ProgressBarFactoryProtocol,
    ProgressBarTaskProtocol,
    SpinnerContextProtocol,
    SpinnerFactoryProtocol,
    StorageCapabilities,
    StorageClientProtocol,
    StorageConflictError,
    StorageError,
    StorageNotFoundError,
    StorageRateLimitError,
    StorageTransientError,
)
from .results import OperationResult, OperationStatus, SyncResult

__all__ = [
    "__version__",
    "SyncEngine",
    "SyncPair",
    "SyncMode",
    "InitialSyncPreference",
    "SyncConfig",
    "ComparisonMode",
    "SyncProgressTracker",
    "SyncProgressEvent",
    "SyncProgressInfo",
    "SyncResult",
    "OperationResult",
    "OperationStatus",
    "StorageClientProtocol",
    "FileEntriesManagerProtocol",
    "FileEntryProtocol",
    "StorageCapabilities",
    "StorageError",
    "StorageNotFoundError",
    "StorageConflictError",
    "StorageTransientError",
    "StorageRateLimitError",
    "OutputHandlerProtocol",
    "SpinnerContextProtocol",
    "SpinnerFactoryProtocol",
    "ProgressBarContextProtocol",
    "ProgressBarFactoryProtocol",
    "ProgressBarTaskProtocol",
]
