"""Remote listing and tree-construction service."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .modes import SyncMode
from .pair import SyncPair
from .protocols import (
    FileEntriesManagerProtocol,
    SpinnerFactoryProtocol,
    StorageClientProtocol,
    StorageNotFoundError,
)
from .scanner import DestinationFile, DirectoryScanner, ScanIssue, ScanResult

logger = logging.getLogger(__name__)


@dataclass
class RemoteFileSet:
    """Indexed remote file paths used by incremental planning."""

    paths: set[str]
    entry_ids: dict[str, int]
    sizes: dict[str, int]
    complete: bool


class RemoteTreeService:
    """Resolve remote folders and turn adapter listings into destination files."""

    def __init__(
        self,
        client: StorageClientProtocol,
        entries_manager_factory: Callable[
            [StorageClientProtocol, int], FileEntriesManagerProtocol
        ],
    ) -> None:
        self.client = client
        self.entries_manager_factory = entries_manager_factory

    def setup_pair_destination(
        self,
        pair: SyncPair,
        manager: FileEntriesManagerProtocol,
        dry_run: bool,
    ) -> Optional[int]:  # noqa: UP045
        """Resolve or create the configured destination folder."""
        if not pair.destination or pair.destination == "/":
            logger.debug("Syncing directly to cloud root (folder_id=0)")
            return 0

        effective_folder_name = pair.destination.lstrip("/")
        remote_folder_id = None
        try:
            if "/" in effective_folder_name:
                remote_folder_id = self.client.resolve_path_to_id(
                    effective_folder_name, storage_id=pair.storage_id
                )
            else:
                folder_entry = manager.find_folder_by_name(
                    effective_folder_name, parent_id=0
                )
                if folder_entry:
                    remote_folder_id = folder_entry.id
                    logger.debug(
                        "Found remote folder '%s' with id=%s",
                        effective_folder_name,
                        remote_folder_id,
                    )
        except StorageNotFoundError as error:
            logger.debug(
                "Folder lookup failed for '%s': %s", effective_folder_name, error
            )

        if not dry_run and remote_folder_id is None:
            result = self.client.create_folder(
                name=effective_folder_name,
                parent_id=None,
                storage_id=pair.storage_id,
            )
            if result.get("status") == "success":
                remote_folder_id = result.get("id")
                logger.debug("Created remote folder: %s", effective_folder_name)
        return remote_folder_id

    def scan_pair(
        self,
        pair: SyncPair,
        scanner: DirectoryScanner,
        spinner_factory: SpinnerFactoryProtocol,
    ) -> ScanResult[DestinationFile]:
        """Scan a pair's destination and retain folder/listing failures."""
        manager = self.entries_manager_factory(self.client, pair.storage_id)
        remote_folder_id = None
        remote_path = Path(pair.destination or "/")

        with spinner_factory.create_spinner("Scanning remote files..."):
            if pair.destination and pair.destination != "/":
                try:
                    folder_entry = manager.find_folder_by_name(
                        pair.destination.lstrip("/")
                    )
                except StorageNotFoundError as error:
                    return ScanResult([], [ScanIssue(remote_path, error)])
                if folder_entry is not None:
                    remote_folder_id = folder_entry.id

            try:
                entries_with_paths = manager.get_all_recursive(
                    folder_id=remote_folder_id,
                    path_prefix="",
                )
                files = scanner.scan_destination(entries_with_paths)
            except StorageNotFoundError as error:
                return ScanResult([], [ScanIssue(remote_path, error)])

        return ScanResult(files, [])

    def scan_folder(
        self,
        manager: FileEntriesManagerProtocol,
        folder_id: int,
        scanner: DirectoryScanner,
    ) -> list[DestinationFile]:
        """List and scan files beneath a known remote folder."""
        entries_with_paths = manager.get_all_recursive(
            folder_id=folder_id,
            path_prefix="",
        )
        return scanner.scan_destination(entries_with_paths)

    def get_file_set(
        self,
        pair: SyncPair,
        manager: FileEntriesManagerProtocol,
        remote_folder_id: Optional[int],  # noqa: UP045
    ) -> RemoteFileSet:
        """Index remote paths, IDs, and sizes for incremental synchronization."""
        paths: set[str] = set()
        entry_ids: dict[str, int] = {}
        sizes: dict[str, int] = {}
        complete = True

        if remote_folder_id is None:
            logger.debug("Remote folder not found, skipping remote file scan")
            return RemoteFileSet(paths, entry_ids, sizes, complete)

        if pair.sync_mode in (SyncMode.SOURCE_BACKUP, SyncMode.SOURCE_TO_DESTINATION):
            try:
                entries_with_paths = manager.get_all_recursive(
                    folder_id=remote_folder_id,
                    path_prefix="",
                )
                for entry, relative_path in entries_with_paths:
                    if entry.type != "folder":
                        paths.add(relative_path)
                        entry_ids[relative_path] = entry.id
                        if entry.file_size is not None:
                            sizes[relative_path] = entry.file_size
                logger.debug("Found %d existing remote files", len(paths))
            except StorageNotFoundError as error:
                complete = False
                logger.warning("Could not complete remote file scan: %s", error)

        return RemoteFileSet(paths, entry_ids, sizes, complete)
