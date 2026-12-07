Migration guide: 0.4.0
======================

SyncEngine 0.4.0 is a breaking stabilization release. Update application code and
storage adapters before upgrading. The release is currently unreleased, so this
guide does not assign a release date.

Run result
----------

``SyncEngine.sync_pair()`` now returns :class:`~syncengine.SyncResult` instead of
a plain dictionary. Counter access remains available through the read-only
mapping interface, and ``to_dict()`` returns a mutable dictionary when needed:

.. code-block:: python

   result = engine.sync_pair(pair)
   print(result.uploads)
   print(result["uploads"])
   counters = result.to_dict()

The result also exposes ``dry_run``, aggregate counters, and operation results
where the strategy records per-operation outcomes. Update annotations that
expect ``dict[str, int]`` to use ``SyncResult`` or ``Mapping[str, int]``.

Configuration and verification
------------------------------

``SyncConfig`` no longer accepts ``verify_operations`` or
``supported_comparison_modes``. Two-way state snapshots are always verified
after execution before they are saved. There is no verification-off mode.

Comparison support is advertised by the storage adapter through
``StorageCapabilities``. Unknown capabilities are conservative and do not imply
hash, timestamp, stable-ID, or move support. Explicitly advertise only features
that the adapter implements.

The source-trash constant is now ``DEFAULT_SOURCE_TRASH_DIR_NAME``. Replace
imports of the removed ``DEFAULT_LOCAL_TRASH_DIR_NAME``.

Pair configuration and modes
----------------------------

Pair dictionaries use ``source`` and ``destination`` and the serialized mode key
``syncMode``. Use ``SyncPair.from_dict()`` for mappings and pass a ``Path`` when
constructing ``SyncPair`` directly:

.. code-block:: python

   from pathlib import Path
   from syncengine import SyncMode, SyncPair

   pair = SyncPair(
       source=Path("/local/source"),
       destination="archive",
       sync_mode=SyncMode.SOURCE_TO_DESTINATION,
   )

   restored = SyncPair.from_dict(
       {
           "source": "/local/source",
           "destination": "archive",
           "syncMode": "sourceToDestination",
       }
   )

``load_sync_pairs_from_json()``, ``SyncPair.parse_literal()``, and
``SyncConfigError`` have been removed. Load external JSON with the standard
library, then validate each mapping with ``SyncPair.from_dict()``. Mode parsing
is case-insensitive but accepts only the canonical values: ``twoWay``,
``sourceToDestination``, ``sourceBackup``, ``destinationToSource``, and
``destinationBackup``. Short and historical aliases are rejected.

Storage adapter changes
-----------------------

The download address is now named ``download_id``. It is an opaque string used
to fetch bytes, distinct from both the content hash and the stable integer entry
ID used for mutations. Implement ``StorageClientProtocol.download_file()`` with
a ``download_id`` argument. Entries may expose ``download_id`` through
``DownloadIdentifierProtocol``. For compatibility, entries without it may still
use a non-empty legacy hash as the download address; new adapters should provide
a dedicated ID when those values differ.

Advertise capabilities explicitly with ``StorageCapabilities``. Its default is
conservative. Translate provider errors to the typed storage errors documented
in :doc:`protocols`. SyncEngine retries typed transient failures and rate limits
for operations wrapped by the retry policy; arbitrary exceptions are not retried.

Persistent state
----------------

New state writes use schema version 3. Version 1 and version 2 state remain
readable, and a subsequent successful save writes version 3. Version 3 stores
source and destination trees, storage identity, and an aware UTC timestamp. A
state save must provide both trees; callers that used low-level state APIs must
supply ``source_tree`` and ``destination_tree``.

Source rename inference now requires an unambiguous ``(device_id, file_id)``
identity. Ambiguous hard links and reused identities are not inferred as
renames. Keep the existing state files when upgrading; no manual conversion is
required.

Removed implementation APIs
---------------------------

The package root now exposes the supported public API only. Internal helpers
such as ``SourceFile.from_scandir_fast()``,
``DirectoryScanner.scan_source_single_level()``, and
``SyncStateManager.save_state_from_trees()`` are removed. Import documented
public types from ``syncengine`` and use the explicit submodules only when an
integration intentionally depends on an internal service.

Upgrade checklist
-----------------

#. Change adapter downloads to use ``download_id`` and keep content hashes
   separate from download and mutation identities.
#. Remove ``verify_operations`` and ``supported_comparison_modes`` from
   ``SyncConfig`` construction.
#. Replace the removed trash constant, JSON loader, literal parser, and mode
   aliases.
#. Update result annotations and use ``SyncResult.to_dict()`` only where a
   mutable dictionary is required.
#. Retain existing state files and verify adapter capabilities and typed error
   translations with the adapter conformance tests.
#. Run the application test suite against the 0.4 API before deployment.
