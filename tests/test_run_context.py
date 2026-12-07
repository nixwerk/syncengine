from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import Mock

import pytest

from syncengine.constants import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_MULTIPART_THRESHOLD,
)
from syncengine.execution_service import SyncExecutionService
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.planner import SyncPlanner
from syncengine.remote_tree import RemoteTreeService
from syncengine.reporter import SyncReporter
from syncengine.run_context import SyncRunContext, SyncRunOptions
from syncengine.scanner import DirectoryScanner
from syncengine.scanner_service import SyncScannerService
from syncengine.state import SyncStateManager


def test_sync_run_options_use_sync_pair_defaults() -> None:
    options = SyncRunOptions()

    assert options.dry_run is False
    assert options.chunk_size == DEFAULT_CHUNK_SIZE
    assert options.multipart_threshold == DEFAULT_MULTIPART_THRESHOLD
    assert options.batch_size == DEFAULT_BATCH_SIZE
    assert options.max_workers == 1
    assert options.start_delay == 0.0
    assert options.use_streaming is True
    assert options.files_to_skip == frozenset()
    assert options.file_renames == {}
    assert options.force_upload_paths == frozenset()


def test_sync_run_options_copy_mutable_inputs_and_are_immutable() -> None:
    skipped = {"ignored.txt"}
    renames = {"old.txt": "new.txt"}
    force_paths = {"replace.txt"}
    options = SyncRunOptions(
        files_to_skip=skipped,
        file_renames=renames,
        force_upload_paths=force_paths,
    )

    skipped.add("later.txt")
    renames["another.txt"] = "changed.txt"
    force_paths.add("later.txt")

    assert options.files_to_skip == {"ignored.txt"}
    assert options.file_renames == {"old.txt": "new.txt"}
    assert options.force_upload_paths == {"replace.txt"}
    with pytest.raises(TypeError):
        options.file_renames["old.txt"] = "changed.txt"
    with pytest.raises(FrozenInstanceError):
        options.dry_run = True


def test_sync_run_context_keeps_run_collaborators_together(tmp_path: Path) -> None:
    pair = SyncPair(tmp_path, "/remote", SyncMode.TWO_WAY)
    options = SyncRunOptions(dry_run=True)
    scanner = Mock(spec=DirectoryScanner)
    state_manager = Mock(spec=SyncStateManager)
    progress = Mock()
    planner = Mock(spec=SyncPlanner)
    execution = Mock(spec=SyncExecutionService)
    reporter = Mock(spec=SyncReporter)
    remote_tree = Mock(spec=RemoteTreeService)
    scanner_service = Mock(spec=SyncScannerService)

    context = SyncRunContext(
        pair=pair,
        options=options,
        scanner=scanner,
        state_repository=state_manager,
        planner=planner,
        execution=execution,
        reporter=reporter,
        remote_tree=remote_tree,
        scanner_service=scanner_service,
        progress=progress,
        user_set_initial_sync_preference=True,
    )

    assert context.pair is pair
    assert context.options is options
    assert context.scanner is scanner
    assert context.state_repository is state_manager
    assert context.progress is progress
    assert context.planner is planner
    assert context.execution is execution
    assert context.reporter is reporter
    assert context.remote_tree is remote_tree
    assert context.scanner_service is scanner_service
    assert context.user_set_initial_sync_preference is True
