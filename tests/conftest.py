"""Shared test fixtures and storage adapter reference implementation."""

import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest

from syncengine.models import FileEntry
from syncengine.protocols import (
    FileEntriesManagerProtocol,
    StorageCapabilities,
)


class InMemoryStorageClient:
    """Small storage client used by adapter contract tests."""

    capabilities = StorageCapabilities(
        content_hash=True,
        content_hash_algorithm="sha256",
        modification_time=True,
        stable_entry_id=True,
        move=True,
    )

    def __init__(self):
        self.objects = {}
        self.entries = {}
        self.download_requests = []
        self.deleted_entry_ids = []
        self.moved_entry_ids = []
        self.updated_entries = []
        self._next_entry_id = 1

    def upload_file(
        self,
        file_path,
        relative_path,
        storage_id=0,
        chunk_size=0,
        use_multipart_threshold=0,
        progress_callback=None,
    ):
        content = Path(file_path).read_bytes()
        entry_id = self._next_entry_id
        self._next_entry_id += 1
        download_id = f"object-{entry_id}"
        entry = FileEntry(
            id=entry_id,
            type="file",
            name=Path(relative_path).name,
            file_size=len(content),
            hash=hashlib.sha256(content).hexdigest(),
            download_id=download_id,
        )
        self.objects[download_id] = content
        self.entries[entry_id] = entry
        if progress_callback:
            progress_callback(len(content), len(content))
        return entry

    def download_file(self, download_id, output_path, progress_callback=None):
        self.download_requests.append(download_id)
        content = self.objects[download_id]
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(content)
        if progress_callback:
            progress_callback(len(content), len(content))
        return output_path

    def delete_file_entries(self, entry_ids, delete_forever=False):
        self.deleted_entry_ids.extend(entry_ids)
        return {"status": "success"}

    def create_folder(self, name, parent_id=None, storage_id=0):
        entry_id = self._next_entry_id
        self._next_entry_id += 1
        return {"status": "success", "id": entry_id}

    def resolve_path_to_id(self, path, storage_id=0):
        return None

    def move_file_entries(self, entry_ids, destination_id):
        self.moved_entry_ids.append((list(entry_ids), destination_id))
        return {"status": "success"}

    def update_file_entry(self, entry_id, name):
        self.updated_entries.append((entry_id, name))
        return {"status": "success"}


@pytest.fixture
def mock_entries_manager_factory():
    """Create a configurable mock entries manager factory."""

    class MockEntriesManagerFactory:
        def __init__(self):
            self.manager = Mock(spec=FileEntriesManagerProtocol)
            self.manager.find_folder_by_name.return_value = None
            self.manager.get_all_recursive.return_value = []

        def __call__(self, client, storage_id):
            return self.manager

    return MockEntriesManagerFactory()


@pytest.fixture
def storage_adapter_client():
    """Return a structural storage client for reusable adapter contract tests."""
    return InMemoryStorageClient()
