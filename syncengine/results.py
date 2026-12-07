"""Typed outcomes and statistics for synchronization runs."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import Enum
from threading import Lock
from typing import Any, Optional

from .comparator import SyncAction, SyncDecision


class OperationStatus(str, Enum):
    """Outcome of an attempted or planned sync operation."""

    SUCCESS = "success"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    FAILED = "failed"
    PLANNED = "planned"


@dataclass(frozen=True)
class OperationResult:
    """Result for one sync decision."""

    decision: SyncDecision
    status: OperationStatus
    error: Optional[Exception] = None


@dataclass(eq=False)
class SyncResult(Mapping[str, int]):
    """Typed aggregate for a sync run, convertible to the legacy statistics dict."""

    dry_run: bool = False
    uploads: int = 0
    downloads: int = 0
    deletes_local: int = 0
    deletes_remote: int = 0
    renames_local: int = 0
    renames_remote: int = 0
    skips: int = 0
    conflicts: int = 0
    errors: int = 0
    cancelled: int = 0
    operation_results: list[OperationResult] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def __getitem__(self, key: str) -> int:
        return self.to_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Mapping):
            return self.to_dict() == dict(other)
        return False

    @classmethod
    def from_decisions(
        cls, decisions: list[SyncDecision], *, dry_run: bool = False
    ) -> "SyncResult":
        """Build planned counts, or seed actual results with non-action decisions."""
        result = cls(dry_run=dry_run)
        for decision in decisions:
            if decision.action == SyncAction.SKIP:
                result.record(OperationResult(decision, OperationStatus.SKIPPED))
            elif decision.action == SyncAction.CONFLICT:
                result.conflicts += 1
            elif dry_run:
                result.record(OperationResult(decision, OperationStatus.PLANNED))

        return result

    @classmethod
    def from_statistics(
        cls, stats: dict[str, Any], *, dry_run: bool = False
    ) -> "SyncResult":
        """Adapt strategy counters to the typed run result."""
        return cls(
            dry_run=dry_run,
            uploads=stats.get("uploads", 0),
            downloads=stats.get("downloads", 0),
            deletes_local=stats.get("deletes_local", 0),
            deletes_remote=stats.get("deletes_remote", 0),
            renames_local=stats.get("renames_local", 0),
            renames_remote=stats.get("renames_remote", 0),
            skips=stats.get("skips", 0),
            conflicts=stats.get("conflicts", 0),
            errors=stats.get("errors", 0),
            cancelled=stats.get("cancelled", 0),
        )

    def record(self, outcome: OperationResult) -> None:
        """Add an operation outcome and update its aggregate counters."""
        with self._lock:
            self.operation_results.append(outcome)
            self.record_into(self.__dict__, outcome)

    @staticmethod
    def record_into(stats: dict[str, Any], outcome: OperationResult) -> None:
        """Update a legacy statistics mapping from a typed operation result."""
        action_counts = {
            SyncAction.UPLOAD: "uploads",
            SyncAction.DOWNLOAD: "downloads",
            SyncAction.DELETE_SOURCE: "deletes_local",
            SyncAction.DELETE_DESTINATION: "deletes_remote",
            SyncAction.RENAME_SOURCE: "renames_local",
            SyncAction.RENAME_DESTINATION: "renames_remote",
        }
        if outcome.status in {OperationStatus.SUCCESS, OperationStatus.PLANNED}:
            counter = action_counts.get(outcome.decision.action)
            if counter:
                stats[counter] = stats.get(counter, 0) + 1
        elif outcome.status == OperationStatus.SKIPPED:
            if outcome.decision.action != SyncAction.SKIP:
                stats["skips"] = stats.get("skips", 0) + 1
        elif outcome.status == OperationStatus.CANCELLED:
            stats["cancelled"] = stats.get("cancelled", 0) + 1
        elif outcome.status == OperationStatus.FAILED:
            stats["errors"] = stats.get("errors", 0) + 1

    def to_dict(self) -> dict[str, int]:
        """Return the public dictionary statistics used by ``sync_pair``."""
        return {
            "uploads": self.uploads,
            "downloads": self.downloads,
            "deletes_local": self.deletes_local,
            "deletes_remote": self.deletes_remote,
            "renames_local": self.renames_local,
            "renames_remote": self.renames_remote,
            "skips": self.skips,
            "conflicts": self.conflicts,
            "errors": self.errors,
            "cancelled": self.cancelled,
        }
