# Synchronization Modes

Choose a mode on {class}`~syncengine.SyncPair`. The source is always a local directory.
The destination is interpreted by the storage adapter.

## Modes

| Mode                    | Behavior                                                                              |
| ----------------------- | ------------------------------------------------------------------------------------- |
| `TWO_WAY`               | Propagates changes in both directions. Conflicting edits are reported for resolution. |
| `SOURCE_TO_DESTINATION` | Mirrors source changes to the destination, including supported deletions.             |
| `SOURCE_BACKUP`         | Uploads source changes and does not propagate destination changes or deletions.       |
| `DESTINATION_TO_SOURCE` | Mirrors destination changes to the local source, including supported deletions.       |
| `DESTINATION_BACKUP`    | Downloads destination changes without propagating local changes or deletions.         |

```python
from pathlib import Path
from syncengine import SyncMode, SyncPair

pair = SyncPair(
    source=Path("/home/user/Documents"),
    destination="backups/Documents",
    sync_mode=SyncMode.SOURCE_BACKUP,
)
```

## Initial two-way sync

For an initial `TWO_WAY` sync, `InitialSyncPreference` determines how files found on
only one side are handled. It does not override the behavior of later syncs.

- `MERGE` uploads source-only files and downloads destination-only files.
- `SOURCE_WINS` uploads source-only files and removes destination-only files.
- `DESTINATION_WINS` downloads destination-only files and removes source-only files.

Pass the preference to `SyncEngine.sync_pair()`:

```python
from syncengine import InitialSyncPreference

stats = engine.sync_pair(
    pair,
    initial_sync_preference=InitialSyncPreference.MERGE,
)
```

## Comparison modes

Set `SyncConfig.comparison_mode` to choose how files present on both sides are compared:

- `HASH_THEN_MTIME` compares content hashes when available and falls back to size and
  modification time.
- `SIZE_ONLY` treats equal-size files as identical.
- `SIZE_AND_MTIME` compares size and modification time.
- `MTIME_ONLY` compares modification time.
- `HASH_ONLY` requires a destination content hash.

The comparison policy should match the metadata guarantees of the storage adapter. In
two-way mode, modes that cannot establish which side is newer can report a conflict when
contents differ.

## Scan behavior

Every current mode scans both source and destination. Both sides are needed for
comparison, deletion detection, and idempotent transfers. Scan requirements are
therefore not exposed as mode-specific properties. Incomplete scans suppress destructive
operations and prevent saving incomplete state.
