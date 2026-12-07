"""Regression tests for synchronization behavior shared across strategies."""

import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from benchmarks.test_utils import LocalStorageClient, create_entries_manager_factory
from syncengine import SyncEngine, SyncMode, SyncPair, SyncResult
from syncengine.comparator import SyncAction
from syncengine.protocols import DefaultOutputHandler, StorageNotFoundError
from syncengine.scanner import DirectoryScanner, ScanIssue, ScanResult


@pytest.mark.parametrize("use_streaming", [False, True])
def test_local_deletion_after_sync_deletes_destination(
    tmp_path: Path, use_streaming: bool
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    source_file = source / "synced.txt"
    destination_file = destination / "synced.txt"
    source_file.write_text("same content")

    client = LocalStorageClient(destination)
    engine = SyncEngine(
        client,
        create_entries_manager_factory(client),
        output=DefaultOutputHandler(quiet=True),
    )
    pair = SyncPair(source=source, destination="", sync_mode=SyncMode.TWO_WAY)

    initial = engine.sync_pair(pair, use_streaming=use_streaming)
    assert initial["uploads"] == 1
    assert destination_file.read_text() == "same content"

    source_file.unlink()
    result = engine.sync_pair(pair, use_streaming=use_streaming)

    assert result["deletes_remote"] == 1
    assert result["downloads"] == 0
    assert result["errors"] == 0
    assert not destination_file.exists()


@pytest.mark.parametrize("use_streaming", [False, True])
def test_destination_deletion_after_sync_deletes_source(
    tmp_path: Path, use_streaming: bool
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    source_file = source / "synced.txt"
    destination_file = destination / "synced.txt"
    source_file.write_text("same content")

    client = LocalStorageClient(destination)
    engine = SyncEngine(
        client,
        create_entries_manager_factory(client),
        output=DefaultOutputHandler(quiet=True),
    )
    pair = SyncPair(source=source, destination="", sync_mode=SyncMode.TWO_WAY)

    initial = engine.sync_pair(pair, use_streaming=use_streaming)
    assert initial["uploads"] == 1
    assert destination_file.read_text() == "same content"

    destination_file.unlink()
    result = engine.sync_pair(pair, use_streaming=use_streaming)

    assert result["deletes_local"] == 1
    assert result["uploads"] == 0
    assert result["errors"] == 0
    assert not source_file.exists()


def _make_engine(source: Path, destination: Path):
    client = LocalStorageClient(destination)
    engine = SyncEngine(
        client,
        create_entries_manager_factory(client),
        output=DefaultOutputHandler(quiet=True),
    )
    pair = SyncPair(source=source, destination="", sync_mode=SyncMode.TWO_WAY)
    return engine, client, pair


@pytest.mark.parametrize(
    ("sync_mode", "use_streaming"),
    [
        (SyncMode.TWO_WAY, False),
        (SyncMode.TWO_WAY, True),
        (SyncMode.SOURCE_TO_DESTINATION, False),
    ],
)
def test_sync_pair_returns_sync_result_for_each_strategy(
    tmp_path: Path, sync_mode: SyncMode, use_streaming: bool
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    engine, _, _ = _make_engine(source, destination)
    pair = SyncPair(source=source, destination="", sync_mode=sync_mode)

    result = engine.sync_pair(pair, use_streaming=use_streaming)

    assert isinstance(result, SyncResult)
    assert dict(result) == result.to_dict()


def _write_newer(path: Path, content: str) -> None:
    previous_mtime = path.stat().st_mtime
    path.write_text(content)
    new_mtime = previous_mtime + 5
    os.utime(path, (new_mtime, new_mtime))


@pytest.mark.parametrize("use_streaming", [False, True])
@pytest.mark.parametrize(
    ("changed_side", "expected_action"),
    [("source", "uploads"), ("destination", "downloads")],
)
def test_one_sided_modification_propagates_in_both_strategies(
    tmp_path: Path,
    use_streaming: bool,
    changed_side: str,
    expected_action: str,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    source_file = source / "synced.txt"
    destination_file = destination / "synced.txt"
    source_file.write_text("original")
    engine, _, pair = _make_engine(source, destination)
    engine.sync_pair(pair, use_streaming=use_streaming)

    changed_file = source_file if changed_side == "source" else destination_file
    _write_newer(changed_file, f"changed at {changed_side}")
    result = engine.sync_pair(pair, use_streaming=use_streaming)

    assert result[expected_action] == 1
    assert result["uploads" if expected_action == "downloads" else "downloads"] == 0
    assert source_file.read_text() == destination_file.read_text()


@pytest.mark.parametrize("use_streaming", [False, True])
def test_simultaneous_modifications_are_conflicts(
    tmp_path: Path, use_streaming: bool
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    source_file = source / "synced.txt"
    destination_file = destination / "synced.txt"
    source_file.write_text("original")
    engine, _, pair = _make_engine(source, destination)
    engine.sync_pair(pair, use_streaming=use_streaming)

    _write_newer(source_file, "source change")
    _write_newer(destination_file, "destination change")
    planned_actions = []
    with patch.object(
        engine.reporter,
        "display_sync_plan",
        side_effect=lambda stats, decisions, dry_run: planned_actions.append(
            {decision.action for decision in decisions}
        ),
    ):
        result = engine.sync_pair(pair, use_streaming=use_streaming)

    if use_streaming:
        assert result["conflicts"] == 1
    else:
        assert planned_actions == [{SyncAction.CONFLICT}]
    assert result["uploads"] == 0
    assert result["downloads"] == 0


@pytest.mark.parametrize("use_streaming", [False, True])
@pytest.mark.parametrize("renamed_side", ["source", "destination"])
def test_one_sided_rename_propagates_in_both_strategies(
    tmp_path: Path, use_streaming: bool, renamed_side: str
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    old_source = source / "synced.txt"
    old_destination = destination / "synced.txt"
    new_source = source / "renamed.txt"
    new_destination = destination / "renamed.txt"
    old_source.write_text("same content")
    engine, client, pair = _make_engine(source, destination)
    engine.sync_pair(pair, use_streaming=use_streaming)

    if renamed_side == "source":
        old_source.rename(new_source)
    else:
        old_destination.rename(new_destination)
        client._id_map["renamed.txt"] = client._id_map.pop("synced.txt")

    result = engine.sync_pair(pair, use_streaming=use_streaming)

    assert result["errors"] == 0
    assert not old_source.exists()
    assert not old_destination.exists()
    assert new_source.read_text() == new_destination.read_text() == "same content"


@pytest.mark.parametrize("use_streaming", [False, True])
def test_incomplete_source_scan_suppresses_remote_deletion(
    tmp_path: Path, use_streaming: bool
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    source_file = source / "synced.txt"
    destination_file = destination / "synced.txt"
    source_file.write_text("same content")
    engine, _, pair = _make_engine(source, destination)
    engine.sync_pair(pair, use_streaming=use_streaming)
    source_file.unlink()

    incomplete_scan = ScanResult(
        files=[],
        issues=[ScanIssue(source_file, PermissionError("permission denied"))],
    )
    if use_streaming:
        with patch.object(
            engine.scanner_service, "scan_local_files", return_value=incomplete_scan
        ):
            result = engine.sync_pair(pair, use_streaming=True)
    else:
        scanner = DirectoryScanner()
        with (
            patch.object(engine, "_create_scanner", return_value=scanner),
            patch.object(
                scanner, "scan_source_with_health", return_value=incomplete_scan
            ),
        ):
            result = engine.sync_pair(pair, use_streaming=False)

    assert result["deletes_remote"] == 0
    assert destination_file.exists()


@pytest.mark.parametrize("use_streaming", [False, True])
def test_incomplete_destination_scan_suppresses_source_deletion(
    tmp_path: Path, use_streaming: bool
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    source_file = source / "synced.txt"
    destination_file = destination / "synced.txt"
    source_file.write_text("same content")
    engine, _, pair = _make_engine(source, destination)
    engine.sync_pair(pair, use_streaming=use_streaming)
    destination_file.unlink()

    manager = Mock()
    manager.get_all_recursive.side_effect = StorageNotFoundError("listing failed")
    manager.iter_all_recursive.side_effect = RuntimeError("listing failed")
    with (
        patch.object(
            engine.remote_tree_service,
            "entries_manager_factory",
            return_value=manager,
        ),
        patch.object(engine, "entries_manager_factory", return_value=manager),
    ):
        if use_streaming:
            with pytest.raises(RuntimeError, match="listing failed"):
                engine.sync_pair(pair, use_streaming=True)
        else:
            result = engine.sync_pair(pair, use_streaming=False)
            assert result["deletes_local"] == 0
    assert source_file.exists()


@pytest.mark.parametrize("use_streaming", [False, True])
def test_dry_run_reports_the_exact_deletion_action(
    tmp_path: Path, use_streaming: bool
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    source_file = source / "synced.txt"
    source_file.write_text("same content")
    engine, _, pair = _make_engine(source, destination)
    engine.sync_pair(pair, use_streaming=use_streaming)
    source_file.unlink()
    displayed_plans = []

    with patch.object(
        engine.reporter,
        "display_sync_plan",
        side_effect=lambda stats, decisions, dry_run: displayed_plans.append(
            {(decision.action, decision.relative_path) for decision in decisions}
        ),
    ):
        result = engine.sync_pair(pair, dry_run=True, use_streaming=use_streaming)

    assert result["deletes_remote"] == 1
    assert displayed_plans == [{(SyncAction.DELETE_DESTINATION, "synced.txt")}]


def test_verification_behavior_is_consistent_across_strategies(
    tmp_path: Path,
) -> None:
    action_counts = []
    for use_streaming in (False, True):
        source = tmp_path / str(use_streaming) / "source"
        destination = tmp_path / str(use_streaming) / "destination"
        source.mkdir(parents=True)
        destination.mkdir()
        source_file = source / "synced.txt"
        source_file.write_text("original")
        engine, _, pair = _make_engine(source, destination)
        engine.sync_pair(pair, use_streaming=use_streaming)
        _write_newer(source_file, "updated")
        result = engine.sync_pair(pair, use_streaming=use_streaming)
        assert isinstance(result, SyncResult)
        assert dict(result) == result.to_dict()
        action_counts.append(
            tuple(
                result[key]
                for key in (
                    "uploads",
                    "downloads",
                    "deletes_local",
                    "deletes_remote",
                    "renames_local",
                    "renames_remote",
                    "conflicts",
                )
            )
        )

    assert action_counts[0] == action_counts[1]
