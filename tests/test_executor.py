from typing import Any
from unittest.mock import MagicMock, Mock

from syncengine.comparator import SyncAction, SyncDecision
from syncengine.executor import ProgressBarSink, SyncExecutor
from syncengine.results import OperationResult, OperationStatus


def _decision(path: str, action: SyncAction = SyncAction.UPLOAD) -> SyncDecision:
    return SyncDecision(
        action=action,
        reason="test",
        source_file=None,
        destination_file=None,
        relative_path=path,
    )


class RecordingProgressSink:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def start(self, total: int) -> None:
        self.events.append(("group", total))

    def item_started(self, decision: SyncDecision) -> None:
        self.events.append(("started", decision.relative_path))

    def item_finished(self, decision: SyncDecision, outcome: OperationResult) -> None:
        self.events.append(("finished", decision.relative_path, outcome.status))

    def item_failed(self, decision: SyncDecision, error: Any) -> None:
        self.events.append(("failed", decision.relative_path, error))

    def finish(self) -> None:
        self.events.append(("finish",))


def test_sync_executor_orders_groups_and_notifies_outcomes() -> None:
    failed = _decision("failed.txt")
    cancelled = _decision("cancelled.txt", SyncAction.DOWNLOAD)
    parallel = _decision("parallel.txt")
    sink = RecordingProgressSink()
    executed: list[str] = []
    reported: list[tuple[SyncDecision, Exception]] = []

    def execute_one(decision: SyncDecision) -> OperationResult:
        executed.append(decision.relative_path)
        if decision is failed:
            raise RuntimeError("operation failed")
        return OperationResult(decision, OperationStatus.CANCELLED)

    def execute_parallel(
        decisions: list[SyncDecision], observer: RecordingProgressSink
    ) -> None:
        for decision in decisions:
            executed.append(decision.relative_path)
            observer.item_finished(
                decision, OperationResult(decision, OperationStatus.SUCCESS)
            )

    SyncExecutor(sink).execute_ordered(
        groups=[([failed], False), ([parallel], True), ([cancelled], False)],
        execute_one=execute_one,
        execute_parallel=execute_parallel,
        report_error=lambda decision, error: reported.append((decision, error)),
    )

    assert executed == ["failed.txt", "parallel.txt", "cancelled.txt"]
    assert reported[0][0] is failed
    assert str(reported[0][1]) == "operation failed"
    assert sink.events == [
        ("group", 3),
        ("started", "failed.txt"),
        ("failed", "failed.txt", reported[0][1]),
        ("started", "parallel.txt"),
        ("finished", "parallel.txt", OperationStatus.SUCCESS),
        ("started", "cancelled.txt"),
        ("finished", "cancelled.txt", OperationStatus.CANCELLED),
        ("finish",),
    ]


def test_progress_bar_sink_advances_for_success_and_failure() -> None:
    progress = Mock()
    context = MagicMock()
    context.__enter__.return_value = progress
    factory = Mock()
    factory.create_progress_bar.return_value = context
    first = _decision("first.txt")
    second = _decision("second.txt")

    sink = ProgressBarSink(factory)
    sink.start(2)
    sink.item_finished(first, OperationResult(first, OperationStatus.SUCCESS))
    sink.item_failed(second, RuntimeError("failed"))
    sink.finish()

    progress.add_task.assert_called_once_with("Syncing files...", total=2)
    assert progress.update.call_count == 2
    context.__exit__.assert_called_once_with(None, None, None)
