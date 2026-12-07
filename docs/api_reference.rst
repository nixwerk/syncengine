API Reference
=============

This page describes the supported local-source and storage-destination API. SyncEngine does not include a storage backend or implement cloud-to-cloud synchronization.

Core classes
------------

``SyncEngine``
~~~~~~~~~~~~~~

Construct the facade with a destination storage client and a factory that creates an entries manager for a storage ID:

.. py:class:: syncengine.SyncEngine(client, entries_manager_factory, output=None, state_manager=None, pause_controller=None, concurrency_limits=None, spinner_factory=None, progress_bar_factory=None, config=None)

   ``config`` is a :class:`~syncengine.SyncConfig`. The other optional collaborators configure output, persistent state, pause/cancel control, concurrency, and scan progress.

   .. py:method:: sync_pair(pair, dry_run=False, chunk_size=DEFAULT_CHUNK_SIZE, multipart_threshold=DEFAULT_MULTIPART_THRESHOLD, progress_callback=None, batch_size=DEFAULT_BATCH_SIZE, use_streaming=True, max_workers=1, start_delay=0.0, sync_progress_tracker=None, files_to_skip=None, file_renames=None, force_upload=False, force_download=False, initial_sync_preference=None, force_upload_paths=None) -> dict

      Run one :class:`~syncengine.SyncPair`. File skips and renames are supported in source-to-destination and source-backup modes. ``sync_pair()`` returns integer counters named ``uploads``, ``downloads``, ``deletes_local``, ``deletes_remote``, ``renames_local``, ``renames_remote``, ``skips``, ``conflicts``, ``errors``, and ``cancelled``.

   .. py:method:: download_folder(remote_entry, local_path, storage_id=0, overwrite=True, max_workers=1, progress_callback=None, sync_progress_tracker=None) -> dict

      Download the contents of a remote folder entry into a local path. ``remote_entry`` is an entry supplied by the adapter, not a destination path string.

   .. py:method:: pause()

   .. py:method:: resume()

   .. py:method:: cancel()

   .. py:method:: reset()

``SyncPair``
~~~~~~~~~~~~

.. py:class:: syncengine.SyncPair(source, destination, sync_mode, alias=None, disable_source_trash=False, ignore=None, exclude_dot_files=False, storage_id=0, parent_id=None)

   ``source`` is a local filesystem path. ``destination`` is a path understood by the storage adapter. ``sync_mode`` is a :class:`~syncengine.SyncMode`. ``ignore`` contains ignore patterns. ``parent_id`` can target an existing destination folder.

Modes and policies
------------------

``SyncMode`` provides ``TWO_WAY``, ``SOURCE_TO_DESTINATION``, ``SOURCE_BACKUP``, ``DESTINATION_TO_SOURCE``, and ``DESTINATION_BACKUP``. It also exposes ``allows_upload``, ``allows_download``, ``allows_source_delete``, ``allows_destination_delete``, and ``is_bidirectional`` properties. All current modes scan both sides for comparison.

``InitialSyncPreference`` applies to an initial ``TWO_WAY`` sync and accepts ``MERGE``, ``SOURCE_WINS``, or ``DESTINATION_WINS``.

``ComparisonMode`` controls equality checks: ``HASH_THEN_MTIME``, ``SIZE_ONLY``, ``SIZE_AND_MTIME``, ``MTIME_ONLY``, and ``HASH_ONLY``.

Configuration
-------------

.. py:class:: syncengine.SyncConfig(ignore_file_name=".syncignore", local_trash_dir_name=".syncengine.trash.source", state_dir_name=None, app_name="syncengine", verify_operations=True, comparison_mode=ComparisonMode.HASH_THEN_MTIME, supported_comparison_modes=None)

   ``app_name`` supplies the default state directory name. An explicit ``state_dir_name`` takes precedence.

Scanning
--------

.. py:class:: syncengine.DirectoryScanner(ignore_patterns=None, exclude_dot_files=False, use_ignore_files=True, ignore_file_name=DEFAULT_IGNORE_FILE_NAME, local_trash_dir_name=DEFAULT_LOCAL_TRASH_DIR_NAME, use_recursive_fallback=False)

   ``scan_source()`` returns a list for compatibility. ``scan_source_with_health()`` returns a :class:`~syncengine.ScanResult` containing files and scan issues. Set ``use_recursive_fallback=True`` to select the recursive scanner explicitly. The fast scanner is the default.

Storage protocols
-----------------

Applications provide implementations of :class:`~syncengine.protocols.StorageClientProtocol` and :class:`~syncengine.protocols.FileEntriesManagerProtocol`. File metadata implements :class:`~syncengine.protocols.FileEntryProtocol`. An optional ``download_id`` is described by :class:`~syncengine.protocols.DownloadIdentifierProtocol` and is distinct from the content hash.

Adapters can publish :class:`~syncengine.protocols.StorageCapabilities`. Provider failures should be translated to ``StorageNotFoundError``, ``StorageConflictError``, ``StorageTransientError``, or ``StorageRateLimitError`` when applicable.

Progress and utilities
----------------------

The public progress API includes :class:`~syncengine.SyncProgressTracker`, :class:`~syncengine.SyncProgressInfo`, and :class:`~syncengine.SyncProgressEvent`. ``ConcurrencyLimits`` and ``SyncPauseController`` are helpers. :class:`~syncengine.AsyncSemaphore` and :class:`~syncengine.AsyncSyncPauseController` are supported standalone async utilities; ``SyncEngine`` does not use them.

See :doc:`quickstart` for a workflow and :doc:`protocols` for the adapter contract.
