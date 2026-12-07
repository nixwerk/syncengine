"""Show progress reporting with an application-supplied storage adapter.

Call ``synchronize_with_progress`` from the application that provides the
storage client and entries-manager factory.
"""

from pathlib import Path

from syncengine import (
    SyncEngine,
    SyncMode,
    SyncPair,
    SyncProgressEvent,
    SyncProgressInfo,
    SyncProgressTracker,
    SyncResult,
)


def progress_callback(info: SyncProgressInfo) -> None:
    """Print upload progress events."""
    if info.event == SyncProgressEvent.UPLOAD_FILE_START:
        print(f"Uploading {info.file_path}")
    elif info.event == SyncProgressEvent.UPLOAD_FILE_PROGRESS:
        print(f"  {info.current_file_bytes}/{info.current_file_total} bytes")
    elif info.event == SyncProgressEvent.UPLOAD_FILE_COMPLETE:
        print(f"Uploaded {info.file_path}")
    elif info.event == SyncProgressEvent.UPLOAD_FILE_ERROR:
        print(f"Upload failed for {info.file_path}: {info.error_message}")


def synchronize_with_progress(
    client,
    entries_manager_factory,
    source: Path,
    destination: str,
) -> SyncResult:
    """Run a source-to-destination sync and return its typed result."""
    engine = SyncEngine(
        client=client,
        entries_manager_factory=entries_manager_factory,
    )
    pair = SyncPair(
        source=source,
        destination=destination,
        sync_mode=SyncMode.SOURCE_TO_DESTINATION,
    )
    tracker = SyncProgressTracker(callback=progress_callback)
    result = engine.sync_pair(pair, sync_progress_tracker=tracker)
    print(f"Uploaded {result.uploads} files, skipped {result.skips}")
    return result
