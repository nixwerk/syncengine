"""Storage-agnostic synchronization between a local source and a storage destination.

Applications provide the destination storage adapter and entries-manager factory.

A pair describes the local path, destination path, and synchronization mode:

    >>> from pathlib import Path
    >>> from syncengine import SyncMode, SyncPair
    >>> pair = SyncPair(
    ...     source=Path("/tmp/source"),
    ...     destination="backups/source",
    ...     sync_mode=SyncMode.SOURCE_BACKUP,
    ... )
    >>> pair.destination
    'backups/source'
"""

from ._version import __version__
from .comparator import FileComparator, SyncAction, SyncDecision
from .concurrency import (
    AsyncSemaphore,
    AsyncSyncPauseController,
    ConcurrencyLimits,
    Semaphore,
    SyncPauseController,
)
from .config import SyncConfigError, load_sync_pairs_from_json
from .constants import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_IGNORE_FILE_NAME,
    DEFAULT_LOCAL_TRASH_DIR_NAME,
    DEFAULT_SOURCE_TRASH_DIR_NAME,
    DEFAULT_MAX_RETRIES,
    DEFAULT_MULTIPART_THRESHOLD,
    DEFAULT_OPERATIONS_LIMIT,
    DEFAULT_RETRY_DELAY,
    DEFAULT_STATE_DIR_NAME,
    DEFAULT_TRANSFERS_LIMIT,
    FUTURE_RESULT_TIMEOUT,
    format_size,
)
from .engine import SyncEngine
from .ignore import IgnoreFileManager, IgnoreRule, load_ignore_file
from .models import FileEntry, SyncConfig, ComparisonMode
from .modes import SyncMode, InitialSyncPreference
from .operations import SyncOperations
from .pair import SyncPair
from .progress import (
    SyncProgressEvent,
    SyncProgressInfo,
    SyncProgressTracker,
)
from .protocols import (
    StorageConflictError,
    StorageError,
    StorageNotFoundError,
    StorageRateLimitError,
    StorageTransientError,
    DownloadIdentifierProtocol,
    LEGACY_STORAGE_CAPABILITIES,
    StorageCapabilities,
    StorageCapabilitiesProvider,
    get_storage_capabilities,
    StorageClientProtocol,
    DefaultOutputHandler,
    FileEntriesManagerProtocol,
    FileEntryProtocol,
    NullProgressBarContext,
    NullProgressBarFactory,
    NullSpinnerContext,
    NullSpinnerFactory,
    OutputHandlerProtocol,
    ProgressBarContextProtocol,
    ProgressBarFactoryProtocol,
    ProgressBarTaskProtocol,
    SpinnerContextProtocol,
    SpinnerFactoryProtocol,
)
from .scanner import (
    DirectoryScanner,
    DestinationFile,
    ScanIssue,
    ScanResult,
    SourceFile,
)
from .state import (
    SourceItemState,
    SourceTree,
    DestinationItemState,
    DestinationTree,
    SyncState,
    SyncStateManager,
    build_source_tree_from_files,
    build_destination_tree_from_files,
)


__all__ = [
    # Version
    "__version__",
    # Engine
    "SyncEngine",
    # Modes
    "SyncMode",
    "InitialSyncPreference",
    # Pair
    "SyncPair",
    # Scanner
    "DirectoryScanner",
    "ScanIssue",
    "ScanResult",
    "SourceFile",
    "DestinationFile",
    # Comparator
    "FileComparator",
    "SyncAction",
    "SyncDecision",
    # Operations
    "SyncOperations",
    # State
    "SyncState",
    "SyncStateManager",
    "SourceTree",
    "DestinationTree",
    "SourceItemState",
    "DestinationItemState",
    "build_source_tree_from_files",
    "build_destination_tree_from_files",
    # Ignore
    "IgnoreFileManager",
    "IgnoreRule",
    "load_ignore_file",
    # Config
    "SyncConfigError",
    "load_sync_pairs_from_json",
    # Models
    "FileEntry",
    "SyncConfig",
    "ComparisonMode",
    # Constants
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_MULTIPART_THRESHOLD",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_DELAY",
    "FUTURE_RESULT_TIMEOUT",
    "DEFAULT_TRANSFERS_LIMIT",
    "DEFAULT_OPERATIONS_LIMIT",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_IGNORE_FILE_NAME",
    "DEFAULT_LOCAL_TRASH_DIR_NAME",
    "DEFAULT_SOURCE_TRASH_DIR_NAME",
    "DEFAULT_STATE_DIR_NAME",
    "format_size",
    # Protocols
    "StorageConflictError",
    "StorageError",
    "StorageNotFoundError",
    "StorageRateLimitError",
    "StorageTransientError",
    "DownloadIdentifierProtocol",
    "LEGACY_STORAGE_CAPABILITIES",
    "StorageCapabilities",
    "StorageCapabilitiesProvider",
    "get_storage_capabilities",
    "FileEntryProtocol",
    "StorageClientProtocol",
    "FileEntriesManagerProtocol",
    "OutputHandlerProtocol",
    "SpinnerContextProtocol",
    "SpinnerFactoryProtocol",
    "ProgressBarContextProtocol",
    "ProgressBarFactoryProtocol",
    "ProgressBarTaskProtocol",
    "DefaultOutputHandler",
    "NullSpinnerContext",
    "NullSpinnerFactory",
    "NullProgressBarContext",
    "NullProgressBarFactory",
    # Concurrency
    "AsyncSemaphore",
    "AsyncSyncPauseController",
    "ConcurrencyLimits",
    "Semaphore",
    "SyncPauseController",
    # Progress
    "SyncProgressEvent",
    "SyncProgressInfo",
    "SyncProgressTracker",
]
