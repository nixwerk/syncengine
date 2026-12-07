Quickstart
==========

SyncEngine synchronizes a local source directory with a destination storage adapter. The package does not provide a storage backend. Your application supplies a client implementing :class:`syncengine.protocols.StorageClientProtocol` and a factory that returns a :class:`syncengine.protocols.FileEntriesManagerProtocol`.

Install
-------

.. code-block:: bash

   pip install syncengine

Create a pair
-------------

``SyncPair`` contains a local source path, a destination path understood by the adapter, and a :class:`~syncengine.SyncMode`.

.. doctest::

   >>> from pathlib import Path
   >>> from syncengine import SyncMode, SyncPair
   >>> pair = SyncPair(
   ...     source=Path("/tmp/source"),
   ...     destination="backups/source",
   ...     sync_mode=SyncMode.SOURCE_BACKUP,
   ... )
   >>> pair.destination
   'backups/source'

Run a sync
----------

The following fragment shows the public API shape. ``storage_client`` and ``entries_manager_factory`` are supplied by your storage integration, so this fragment is illustrative rather than standalone.

.. code-block:: python

   from pathlib import Path
   from syncengine import SyncEngine, SyncMode, SyncPair

   engine = SyncEngine(
       client=storage_client,
       entries_manager_factory=entries_manager_factory,
   )
   pair = SyncPair(
       source=Path("/home/user/Documents"),
       destination="backups/Documents",
       sync_mode=SyncMode.SOURCE_BACKUP,
   )
   stats = engine.sync_pair(pair)
   print(stats["uploads"])

The workflow smoke test in ``tests/test_documentation_workflows.py`` executes this flow with a local test adapter. That adapter is test infrastructure, not a public storage backend.

Choose a mode
-------------

* ``TWO_WAY`` propagates changes in both directions and reports conflicts.
* ``SOURCE_TO_DESTINATION`` mirrors local changes to the destination.
* ``SOURCE_BACKUP`` uploads local changes and does not propagate destination changes.
* ``DESTINATION_TO_SOURCE`` mirrors destination changes to the local source.
* ``DESTINATION_BACKUP`` downloads destination changes without propagating local changes.

Configure the engine
--------------------

Pass shared behavior through :class:`~syncengine.SyncConfig` when constructing the engine:

.. code-block:: python

   from syncengine import ComparisonMode, SyncConfig, SyncEngine

   config = SyncConfig(
       app_name="my-app",
       comparison_mode=ComparisonMode.HASH_THEN_MTIME,
   )
   engine = SyncEngine(
       client=storage_client,
       entries_manager_factory=entries_manager_factory,
       config=config,
   )

Per-run options belong on ``sync_pair()``. For example:

.. code-block:: python

   stats = engine.sync_pair(
       pair,
       dry_run=True,
       files_to_skip={"cache/index.json"},
       file_renames={"old-name.txt": "new-name.txt"},
       max_workers=4,
   )

``files_to_skip`` and ``file_renames`` are supported for source-to-destination and source-backup modes. Unsupported combinations raise ``ValueError`` instead of silently ignoring those options.

Progress reporting
------------------

.. code-block:: python

   from syncengine import SyncProgressTracker

   tracker = SyncProgressTracker(callback=lambda event: print(event.event, event.file_path))
   stats = engine.sync_pair(pair, sync_progress_tracker=tracker)

The ``sync_pair()`` result is a :class:`~syncengine.SyncResult`. Read counters as
attributes, such as ``result.uploads``, or with read-only mapping access, such as
``result["uploads"]``. Call ``result.to_dict()`` when a mutable dictionary is
needed. Complete ``TWO_WAY`` state snapshots are verified before saving.

Next steps
----------

* :doc:`sync_modes` explains comparison and mode behavior.
* :doc:`protocols` describes storage adapter requirements.
* :doc:`api_reference` documents the supported public API.
* :doc:`migration_0_4` lists the breaking API, configuration, state, and adapter changes.
