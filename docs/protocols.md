# Storage Protocols

SyncEngine always reads its source from the local filesystem. The destination is
supplied by a storage adapter. The application passes the destination client and an
entries-manager factory to `SyncEngine`:

```python
engine = SyncEngine(
    client=storage_client,
    entries_manager_factory=entries_manager_factory,
)
```

The names above are provided by the application. SyncEngine does not ship a storage
backend.

Protocols use structural typing. Adapter classes do not need to inherit from these
protocols, but they must implement the required methods.

## Storage client

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageClientProtocol
   :members:
```

The client uploads local source files, downloads destination entries, deletes entries,
creates and resolves folders, and moves or updates entries. Download requests receive a
string address from the destination entry. This is not necessarily the stable integer
entry ID.

## Entries and download addressing

```{py:class} syncengine.protocols.FileEntryProtocol
Each entry exposes `id`, `type`, `file_size`, `hash`, `name`, and `updated_at` properties. The integer `id` is stable for destination operations; `hash` represents file content and can be empty.

`updated_at` should be an ISO-8601 timestamp. Include an explicit UTC offset or `Z` when possible; timezone-naive values are interpreted as UTC.
```

`hash` describes content and is used for comparison. An adapter that has a separate
opaque download address may implement:

```{eval-rst}
.. autoclass:: syncengine.protocols.DownloadIdentifierProtocol
   :members:
```

SyncEngine prefers `download_id` when present. For compatibility, entries without a
download ID may use a non-empty legacy `hash` as the download address. The stable `id`
is reserved for entry operations such as delete, move, and rename.

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageCapabilities
   :members:
```

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageCapabilitiesProvider
   :members:
```

## Entry manager

The manager is constructed for a storage client and storage ID. It finds destination
folders and lists entries recursively, either as one result or in batches.

```{eval-rst}
.. autoclass:: syncengine.protocols.FileEntriesManagerProtocol
   :members:
```

## Error translation

Adapters should translate provider-specific failures into the typed errors below.
SyncEngine retries typed transient failures and rate limits. It does not infer
retryability from error-message text.

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageError
```

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageNotFoundError
```

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageConflictError
```

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageTransientError
```

```{eval-rst}
.. autoclass:: syncengine.protocols.StorageRateLimitError
```

See {doc}`api_reference` for the public class signatures and {doc}`quickstart` for a
source-to-destination workflow.
