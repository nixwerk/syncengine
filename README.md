[![PyPI - Version](https://img.shields.io/pypi/v/syncengine)](https://pypi.org/project/syncengine/)
![PyPI - Python Version](https://img.shields.io/pypi/pyversions/syncengine)
![PyPI - Downloads](https://img.shields.io/pypi/dm/syncengine)

# syncengine

`syncengine` synchronizes a local source directory with a destination provided by a
storage adapter. It supports bidirectional sync, one-way mirrors, backups, conflict
detection, state tracking, and progress callbacks.

The package does not include a cloud or local-storage adapter. Applications provide a
destination client and a `FileEntriesManagerProtocol` factory. `SyncEngine` remains the
facade for validation, mode selection, and execution.

## Install

```bash
pip install syncengine
```

## Quick start

The adapter variables below are supplied by your storage integration. See
[Storage protocols](docs/protocols.md) for the required methods. This example shows the
public API shape, not a built-in adapter.

```python
from pathlib import Path
from syncengine import SyncEngine, SyncMode, SyncPair

client = provider_storage_client
entries_manager_factory = provider_entries_manager_factory

engine = SyncEngine(
    client=client,
    entries_manager_factory=entries_manager_factory,
)
pair = SyncPair(
    source=Path("/home/user/Documents"),
    destination="backups/Documents",
    sync_mode=SyncMode.SOURCE_BACKUP,
)
stats = engine.sync_pair(pair)
print(f"Uploaded {stats['uploads']} file(s)")
```

`source` is always a local filesystem path. `destination` is a path understood by the
storage adapter. `SyncPair` does not accept a source client, destination client, or
engine mode.

## Modes

- `TWO_WAY`: propagate changes in both directions and detect conflicts.
- `SOURCE_TO_DESTINATION`: mirror local changes to the destination.
- `SOURCE_BACKUP`: upload local changes without propagating destination changes.
- `DESTINATION_TO_SOURCE`: mirror destination changes to the local source.
- `DESTINATION_BACKUP`: download destination changes without propagating local changes.

## Configuration and options

Pass `SyncConfig` to `SyncEngine` for shared behavior such as comparison mode,
ignore-file name, source-trash directory, and state directory. Complete `TWO_WAY` state
snapshots are verified before they are saved. This verification is always on. Per-run
options remain on `sync_pair()`, including `dry_run`, `files_to_skip`, `file_renames`,
`force_upload`, `force_download`, `max_workers`, and `sync_progress_tracker`.

`sync_pair()` returns `SyncResult`. Read counters as attributes, such as
`result.uploads`, or with read-only mapping access, such as `result["uploads"]`. Call
`result.to_dict()` when a mutable dictionary is needed.

## Progress

```python
from syncengine import SyncProgressTracker

tracker = SyncProgressTracker(
    callback=lambda event: print(event.event, event.file_path)
)
stats = engine.sync_pair(pair, sync_progress_tracker=tracker)
```

## Downloading a remote folder

`download_folder()` accepts a remote folder entry, not a destination path string:

```python
folder_entry = storage_client.get_folder_entry(folder_id)
stats = engine.download_folder(folder_entry, Path("/home/user/downloads"))
```

The method and the example assume the storage adapter exposes a way to retrieve a folder
entry.

## Development and documentation

```bash
python -m pip install -e ".[dev,docs]"
python -m pytest -q
python -m pytest -q --doctest-modules syncengine
ruff check .
ruff format --check .
```

See the [quickstart](docs/quickstart.md), [API reference](docs/api_reference.md),
[storage protocols](docs/protocols.md), and [sync modes](docs/sync_modes.md) for
details. For breaking changes, see the [0.4 migration guide](docs/migration_0_4.md).
