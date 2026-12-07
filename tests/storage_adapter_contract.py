"""Reusable tests for storage client integrations."""

from pathlib import Path
from unittest.mock import patch

import pytest

from syncengine.models import FileEntry
from syncengine.operations import SyncOperations
from syncengine.protocols import (
    StorageCapabilities,
    StorageClientProtocol,
    get_storage_capabilities,
)
from syncengine.scanner import DestinationFile


class StorageAdapterContract:
    """Behavioral contract that adapter-specific test classes can inherit."""

    @pytest.fixture
    def storage_adapter(self):
        raise NotImplementedError("Provide the storage adapter fixture")

    def test_adapter_implements_storage_client_protocol(self, storage_adapter):
        assert isinstance(storage_adapter, StorageClientProtocol)

    def test_adapter_capabilities_use_contract_value(self, storage_adapter):
        assert isinstance(
            get_storage_capabilities(storage_adapter), StorageCapabilities
        )

    def test_download_uses_opaque_download_id_not_hash(
        self, storage_adapter, tmp_path: Path
    ):
        entry = FileEntry(
            id=17,
            type="file",
            name="remote.bin",
            hash="content-hash",
            download_id="opaque-download-address",
        )
        destination_file = DestinationFile(entry, "remote.bin")
        output_path = tmp_path / "remote.bin"

        with patch.object(
            storage_adapter, "download_file", return_value=output_path
        ) as download:
            result = SyncOperations(storage_adapter).download_file(
                destination_file, output_path
            )

        assert result == output_path
        assert download.call_args.kwargs["download_id"] == "opaque-download-address"
        assert download.call_args.kwargs["download_id"] != entry.hash
