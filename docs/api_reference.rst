API Reference
=============

This page describes the supported local-source and storage-destination API. SyncEngine does not include a storage backend or implement cloud-to-cloud synchronization. The supported package-root names are listed in ``syncengine.__all__``.

Core classes
------------

``SyncEngine``
~~~~~~~~~~~~~~

Construct the facade with a destination storage client and a factory that creates an entries manager for a storage ID:

.. py:class:: syncengine.SyncEngine(client, entries_manager_factory, output=None, state_manager=None, pause_controller=None, concurrency_limits=None, spinner_factory=None, progress_bar_factory=None, config=None)

   ``config`` is a :class:`~syncengine.SyncConfig`. Optional collaborators configure output, persistent state, pause/cancel control, concurrency, and scan progress.

   .. py:method:: sync_pair(pair, dry_run=False, ...)

      Run one :class:`~syncengine.SyncPair`. File skips and renames are supported in source-to-destination and source-backup modes. The method returns :class:`~syncengine.SyncResult`, with mapping-compatible counter access.

   .. py:method:: download_folder(remote_entry, local_path, storage_id=0, overwrite=True, ...)

      Download the contents of a remote folder entry into a local path. ``remote_entry`` is an entry supplied by the adapter, not a destination path string.

``SyncPair``
~~~~~~~~~~~~

.. py:class:: syncengine.SyncPair(source, destination, sync_mode, alias=None, disable_source_trash=False, ignore=None, exclude_dot_files=False, storage_id=0, parent_id=None)

``source`` is a :class:`pathlib.Path`. ``destination`` is a path understood by the storage adapter. ``sync_mode`` must be a :class:`~syncengine.SyncMode`. ``SyncPair.from_dict()`` and ``to_dict()`` use the canonical ``source``/``destination`` schema.

Modes and configuration
-----------------------

``SyncMode`` provides ``TWO_WAY``, ``SOURCE_TO_DESTINATION``, ``SOURCE_BACKUP``, ``DESTINATION_TO_SOURCE``, and ``DESTINATION_BACKUP``. ``SyncMode.from_string()`` accepts these canonical values case-insensitively. Short and legacy mode aliases are not accepted.

.. autoclass:: syncengine.SyncMode

``InitialSyncPreference`` applies to an initial ``TWO_WAY`` sync and accepts ``MERGE``, ``SOURCE_WINS``, or ``DESTINATION_WINS``.

.. autoclass:: syncengine.InitialSyncPreference

``ComparisonMode`` controls equality checks: ``HASH_THEN_MTIME``, ``SIZE_ONLY``, ``SIZE_AND_MTIME``, ``MTIME_ONLY``, and ``HASH_ONLY``.

.. py:class:: syncengine.SyncConfig(ignore_file_name=".syncignore", local_trash_dir_name=".syncengine.trash.source", state_dir_name=None, app_name="syncengine", comparison_mode=ComparisonMode.HASH_THEN_MTIME)

``app_name`` supplies the default state directory name. An explicit ``state_dir_name`` takes precedence.
``SyncEngine.sync_pair()`` returns :class:`~syncengine.SyncResult`. Its counter
fields are exposed through a read-only mapping for migration from dictionary
results.

Complete ``TWO_WAY`` state snapshots are always verified before they are saved. There is no verification-off mode.

Results and progress
--------------------

The public result types are:

.. autoclass:: syncengine.SyncResult

.. autoclass:: syncengine.OperationResult

.. autoclass:: syncengine.OperationStatus

``OperationResult.decision`` contains a comparison decision. The decision type is
available from the implementation module for integrations that inspect it:

.. py:class:: syncengine.comparator.SyncDecision

The progress API includes:

.. autoclass:: syncengine.SyncProgressTracker

.. autoclass:: syncengine.SyncProgressEvent

.. autoclass:: syncengine.SyncProgressInfo
   :no-members:

Storage and output protocols
----------------------------

Applications provide implementations of :class:`~syncengine.protocols.StorageClientProtocol` and :class:`~syncengine.protocols.FileEntriesManagerProtocol`. File metadata implements :class:`~syncengine.protocols.FileEntryProtocol`. :class:`~syncengine.protocols.StorageCapabilities` describes advertised adapter features. The storage exception types are ``StorageError``, ``StorageNotFoundError``, ``StorageConflictError``, ``StorageTransientError``, and ``StorageRateLimitError``.

Applications may implement ``OutputHandlerProtocol``, ``SpinnerFactoryProtocol``, and the progress-bar protocols to integrate custom UI. Additional storage adapter protocols are documented in :doc:`protocols`.

See :doc:`quickstart` for a workflow and :doc:`protocols` for the adapter contract.
