from pathlib import Path

from syncengine.comparator import SyncAction
from syncengine.models import ComparisonMode
from syncengine.modes import SyncMode
from syncengine.planner import SyncPlanner, SyncPlanOptions
from syncengine.protocols import StorageCapabilities
from syncengine.scanner import SourceFile


def test_planner_decides_source_only_upload() -> None:
    source = SourceFile(
        path=Path("/source/new.txt"),
        relative_path="new.txt",
        size=12,
        mtime=100.0,
    )
    planner = SyncPlanner(ComparisonMode.HASH_THEN_MTIME, StorageCapabilities())

    decision = planner.plan_file(
        "new.txt",
        source,
        None,
        SyncPlanOptions(sync_mode=SyncMode.SOURCE_TO_DESTINATION),
    )

    assert decision.action == SyncAction.UPLOAD
    assert decision.relative_path == "new.txt"


def test_planner_decides_complete_snapshot() -> None:
    source = SourceFile(
        path=Path("/source/new.txt"),
        relative_path="new.txt",
        size=12,
        mtime=100.0,
    )
    planner = SyncPlanner(ComparisonMode.HASH_THEN_MTIME, StorageCapabilities())

    decisions = planner.plan_files(
        {"new.txt": source},
        {},
        SyncPlanOptions(sync_mode=SyncMode.SOURCE_TO_DESTINATION),
    )

    assert [(decision.relative_path, decision.action) for decision in decisions] == [
        ("new.txt", SyncAction.UPLOAD)
    ]
