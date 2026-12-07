"""Conformance tests for the in-memory storage adapter fixture."""

import pytest

from tests.storage_adapter_contract import StorageAdapterContract


class TestInMemoryStorageAdapterContract(StorageAdapterContract):
    @pytest.fixture
    def storage_adapter(self, storage_adapter_client):
        return storage_adapter_client
