from unittest.mock import Mock

from syncengine.comparator import SyncAction, SyncDecision
from syncengine.reporter import SyncReporter


def test_reporter_filters_destructive_actions_for_incomplete_scans() -> None:
    reporter = SyncReporter(Mock())
    deletion = SyncDecision(
        action=SyncAction.DELETE_SOURCE,
        reason="Deleted remotely",
        source_file=None,
        destination_file=None,
        relative_path="old.txt",
    )
    upload = SyncDecision(
        action=SyncAction.UPLOAD,
        reason="New source file",
        source_file=None,
        destination_file=None,
        relative_path="new.txt",
    )

    safe, suppressed = reporter.filter_incomplete_scan_decisions(
        [deletion, upload], source_scan_complete=True, destination_scan_complete=False
    )

    assert safe == [upload]
    assert suppressed == [deletion]


def test_reporter_converts_conflicts_to_skips() -> None:
    conflict = SyncDecision(
        action=SyncAction.CONFLICT,
        reason="Changed on both sides",
        source_file=None,
        destination_file=None,
        relative_path="file.txt",
    )

    [result] = SyncReporter.handle_conflicts([conflict])

    assert result.action == SyncAction.SKIP
    assert result.reason == "Conflict - skipping"


def test_reporter_counts_decision_outcomes() -> None:
    upload = SyncDecision(
        action=SyncAction.UPLOAD,
        reason="New source file",
        source_file=None,
        destination_file=None,
        relative_path="new.txt",
    )
    skipped = SyncDecision(
        action=SyncAction.SKIP,
        reason="Already synchronized",
        source_file=None,
        destination_file=None,
        relative_path="same.txt",
    )

    stats = SyncReporter.categorize_decisions([upload, skipped])

    assert stats["uploads"] == 1
    assert stats["skips"] == 1
    assert "errors" not in stats
