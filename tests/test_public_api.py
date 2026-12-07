"""Tests for the intentionally small package-root API."""

import syncengine

PUBLIC_API = {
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
}


def test_package_root_exports_the_0_4_api():
    assert len(syncengine.__all__) == len(PUBLIC_API)
    assert set(syncengine.__all__) == PUBLIC_API
    assert all(hasattr(syncengine, name) for name in PUBLIC_API)


def test_package_root_does_not_export_implementation_details():
    internal_names = {
        "DirectoryScanner",
        "FileComparator",
        "SyncAction",
        "SyncDecision",
        "SyncState",
        "SyncStateManager",
        "SourceTree",
        "DestinationTree",
        "build_source_tree_from_files",
        "SyncOperations",
        "Semaphore",
        "AsyncSemaphore",
        "SyncPauseController",
        "AsyncSyncPauseController",
        "ConcurrencyLimits",
        "NullSpinnerFactory",
        "NullProgressBarFactory",
        "LEGACY_STORAGE_CAPABILITIES",
        "StorageCapabilitiesProvider",
        "get_storage_capabilities",
        "DownloadIdentifierProtocol",
        "format_size",
    }

    assert all(not hasattr(syncengine, name) for name in internal_names)
