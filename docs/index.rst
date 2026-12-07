SyncEngine Documentation
========================

SyncEngine synchronizes a local source directory with a destination storage adapter. Applications provide the storage client and entries-manager factory. The package does not provide a built-in cloud or local-storage backend.

.. toctree::
   :maxdepth: 2
   :caption: Contents:

   introduction
   quickstart
   concepts
   sync_modes
   protocols
   api_reference
   examples
   benchmarks
   changelog

   migration_0_4

Quick example
-------------

The adapter variables are supplied by the storage integration. This fragment shows the supported API shape.

.. code-block:: python

   from pathlib import Path
   from syncengine import SyncEngine, SyncMode, SyncPair

   engine = SyncEngine(client=storage_client, entries_manager_factory=entries_manager_factory)
   pair = SyncPair(
       source=Path("/home/user/Documents"),
       destination="backups/Documents",
       sync_mode=SyncMode.SOURCE_BACKUP,
   )
   stats = engine.sync_pair(pair)

See :doc:`quickstart` for configuration and runnable workflow coverage, and :doc:`protocols` for the adapter contract.
