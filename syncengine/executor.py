"""Ordered decision execution with replaceable progress observers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Optional, Protocol

from .comparator import SyncDecision
from .protocols import ProgressBarFactoryProtocol
from .results import OperationResult


class ProgressSink(Protocol):
    """Observe execution progress without owning synchronization behavior."""

    def start(self, total: int) -> None: ...

    def item_started(self, decision: SyncDecision) -> None: ...

    def item_finished(
        self, decision: SyncDecision, outcome: OperationResult
    ) -> None: ...

    def item_failed(self, decision: SyncDecision, error: Optional[Exception]) -> None:  # noqa: UP045
        ...

    def finish(self) -> None: ...


class NullProgressSink:
    """Progress observer for quiet execution."""

    def start(self, total: int) -> None:
        return None

    def item_started(self, decision: SyncDecision) -> None:
        return None

    def item_finished(self, decision: SyncDecision, outcome: OperationResult) -> None:
        return None

    def item_failed(self, decision: SyncDecision, error: Optional[Exception]) -> None:  # noqa: UP045
        return None

    def finish(self) -> None:
        return None


class ProgressBarSink:
    """Adapt a configured progress bar factory to the progress sink interface."""

    def __init__(self, factory: ProgressBarFactoryProtocol):
        self._factory = factory
        self._context: Any = None
        self._progress: Any = None
        self._task_id: Any = None

    def start(self, total: int) -> None:
        self._context = self._factory.create_progress_bar()
        self._progress = self._context.__enter__()
        self._task_id = self._progress.add_task("Syncing files...", total=total)

    def item_started(self, decision: SyncDecision) -> None:
        return None

    def item_finished(self, decision: SyncDecision, outcome: OperationResult) -> None:
        self._progress.update(self._task_id, advance=1)

    def item_failed(self, decision: SyncDecision, error: Optional[Exception]) -> None:  # noqa: UP045
        self._progress.update(self._task_id, advance=1)

    def finish(self) -> None:
        self._context.__exit__(None, None, None)


class SyncExecutor:
    """Run ordered decision groups through one outcome-aware pipeline."""

    def __init__(self, progress_sink: ProgressSink):
        self.progress_sink = progress_sink

    def execute_ordered(
        self,
        groups: list[tuple[list[SyncDecision], bool]],
        execute_one: Callable[[SyncDecision], OperationResult],
        execute_parallel: Callable[[list[SyncDecision], ProgressSink], None],
        report_error: Callable[[SyncDecision, Exception], None],
    ) -> None:
        """Execute sequential and parallel groups in order and notify one observer."""
        observer = self.progress_sink
        total = sum(len(decisions) for decisions, _ in groups)
        observer.start(total)
        try:
            for decisions, parallel in groups:
                if parallel:
                    for decision in decisions:
                        observer.item_started(decision)
                    execute_parallel(decisions, observer)
                    continue

                for decision in decisions:
                    observer.item_started(decision)
                    try:
                        outcome = execute_one(decision)
                    except Exception as error:  # noqa: BLE001
                        report_error(decision, error)
                        observer.item_failed(decision, error)
                    else:
                        observer.item_finished(decision, outcome)
        finally:
            observer.finish()
