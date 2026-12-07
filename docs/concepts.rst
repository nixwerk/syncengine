Core Concepts
=============

Source and destination
----------------------

SyncEngine reads source files from a local directory. Destination operations are performed through the storage client and entries manager supplied by the application. This is not a two-client cloud-to-cloud API.

A :class:`~syncengine.SyncPair` combines the local source path, adapter-specific destination path, storage ID, and :class:`~syncengine.SyncMode`. Shared behavior belongs in :class:`~syncengine.SyncConfig`; per-run options are passed to ``sync_pair()``.

Comparison and decisions
------------------------

The comparator produces a decision for each relative path. Decisions include uploads, downloads, deletions, renames, skips, and conflicts. The comparison mode controls equality checks. The sync mode controls which direction is allowed when files differ.

Initial ``TWO_WAY`` syncs can use :class:`~syncengine.InitialSyncPreference` to merge both sides or select one side as authoritative. Later syncs use saved state to distinguish new files from deletions.

State
-----

SyncEngine stores state under the configured state directory. State records previously synchronized paths and source/destination metadata used for change and rename detection. Readers accept supported legacy state formats. New writes use the canonical current format.

Applications should treat state as internal synchronization data. The caller-managed ``source_file_hashes`` and legacy ``synced_files`` surfaces remain compatibility concerns, not a second source of truth.

Scan safety
-----------

Every supported sync mode scans both sides for comparison and idempotent transfers. A scan reports both discovered files and paths that could not be observed. An incomplete scan suppresses destructive operations that depend on absent files and prevents saving incomplete state.

The fast local scanner is the default. Callers that need the compatibility scanner can create ``DirectoryScanner(use_recursive_fallback=True)``. The recursive fallback is covered by the scanner tests.

Ignore files and CLI patterns support a gitignore-like subset, including comments, negation, wildcards, character classes, anchoring, and directory-only patterns. This is not full Git compatibility; escaped special characters are not supported.

Operation results
-----------------

``sync_pair()`` returns :class:`~syncengine.SyncResult`, which preserves read-only counter mapping access. Counts are based on operation outcomes, so failed and cancelled operations are not reported as successful uploads, downloads, deletes, or renames. Dry-run counts describe planned operations.

Storage adapter failures should use the typed exceptions documented in :doc:`protocols`. Only typed transient failures are retried; rate-limit errors can provide a ``retry_after`` delay.
