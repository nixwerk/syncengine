Examples
========

The snippets on this page show the current ``SyncEngine`` and ``SyncPair`` interfaces. Storage adapter variables are supplied by the application, so the snippets are illustrative. The executable source-backup workflow is covered by ``tests/test_documentation_workflows.py``.

Source backup
-------------

.. code-block:: python

   from pathlib import Path
   from syncengine import SyncEngine, SyncMode, SyncPair

   engine = SyncEngine(
       client=storage_client,
       entries_manager_factory=entries_manager_factory,
   )
   pair = SyncPair(
       source=Path("/home/user/photos"),
       destination="backups/photos",
       sync_mode=SyncMode.SOURCE_BACKUP,
   )
   stats = engine.sync_pair(pair)

Skip and rename files
---------------------

``files_to_skip`` and ``file_renames`` are supported in source-to-destination and source-backup modes.

.. code-block:: python

   stats = engine.sync_pair(
       pair,
       files_to_skip={"cache/index.json"},
       file_renames={"old-name.txt": "new-name.txt"},
   )

Dry run and parallel work
-------------------------

.. code-block:: python

   plan = engine.sync_pair(pair, dry_run=True)
   result = engine.sync_pair(pair, max_workers=4)

Progress callbacks
------------------

.. code-block:: python

   from syncengine import SyncProgressTracker

   tracker = SyncProgressTracker(
       callback=lambda event: print(event.event, event.file_path)
   )
   result = engine.sync_pair(pair, sync_progress_tracker=tracker)

Download a remote folder
------------------------

``download_folder`` accepts a remote folder entry from the adapter:

.. code-block:: python

   folder_entry = storage_client.get_folder_entry(folder_id)
   result = engine.download_folder(folder_entry, Path("/home/user/downloads"))

See :doc:`protocols` for the adapter contract and :doc:`quickstart` for the complete public workflow.
