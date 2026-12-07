"""Tests for synchronization reporting helpers."""

import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from syncengine.comparator import SyncAction, SyncDecision
from syncengine.engine import SyncEngine
from syncengine.protocols import OutputHandlerProtocol, StorageClientProtocol


class TestSyncEngineHelperMethods:
    """Tests for helper methods in SyncEngine."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    @pytest.fixture
    def sync_engine(self, mock_client, mock_entries_manager_factory, mock_output_quiet):
        """Create a sync engine instance."""
        return SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

    def test_create_empty_stats(self, sync_engine):
        """Test _create_empty_stats creates correct dictionary."""
        stats = sync_engine._create_empty_stats()

        assert stats == {
            "uploads": 0,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
            "skips": 0,
            "conflicts": 0,
            "errors": 0,
        }

    def test_categorize_decisions_with_renames(self, sync_engine):
        """Test _categorize_decisions handles rename actions."""
        decisions = [
            SyncDecision(
                action=SyncAction.RENAME_SOURCE,
                reason="Renamed in remote",
                source_file=None,
                destination_file=None,
                relative_path="old.txt",
                new_path="new.txt",
            ),
            SyncDecision(
                action=SyncAction.RENAME_DESTINATION,
                reason="Renamed in local",
                source_file=None,
                destination_file=None,
                relative_path="old2.txt",
                new_path="new2.txt",
            ),
            SyncDecision(
                action=SyncAction.DELETE_SOURCE,
                reason="Deleted in remote",
                source_file=None,
                destination_file=None,
                relative_path="deleted_local.txt",
            ),
            SyncDecision(
                action=SyncAction.DELETE_DESTINATION,
                reason="Deleted in local",
                source_file=None,
                destination_file=None,
                relative_path="deleted_remote.txt",
            ),
        ]

        stats = sync_engine._categorize_decisions(decisions)

        assert stats["renames_local"] == 1
        assert stats["renames_remote"] == 1
        assert stats["deletes_local"] == 1
        assert stats["deletes_remote"] == 1

    @pytest.fixture
    def temp_dir(self):
        """Create a temporary directory for testing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    def test_display_sync_plan_with_all_actions(
        self, mock_client, mock_entries_manager_factory, temp_dir
    ):
        """Test _display_sync_plan displays all action types."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 2,
            "downloads": 3,
            "deletes_local": 1,
            "deletes_remote": 1,
            "renames_local": 1,
            "renames_remote": 1,
            "skips": 5,
            "conflicts": 1,
        }

        decisions = [
            SyncDecision(
                action=SyncAction.CONFLICT,
                reason="Modified both sides",
                source_file=None,
                destination_file=None,
                relative_path="conflict.txt",
            ),
        ]

        engine._display_sync_plan(stats, decisions, dry_run=True)

        # Verify output calls
        assert output.info.call_count >= 8  # Multiple info calls
        output.warning.assert_called()  # Warning for conflicts

    def test_display_sync_plan_quiet(self, sync_engine):
        """Test _display_sync_plan is silent in quiet mode."""
        stats = {
            "uploads": 1,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "skips": 0,
            "conflicts": 0,
        }

        # Should not raise and should be silent
        sync_engine._display_sync_plan(stats, [], dry_run=True)

    def test_display_summary_dry_run(self, mock_client, mock_entries_manager_factory):
        """Test _display_summary for dry run."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 2,
            "downloads": 1,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
        }

        engine._display_summary(stats, dry_run=True)

        output.success.assert_called_with("Dry run complete!")

    def test_display_summary_real_run(self, mock_client, mock_entries_manager_factory):
        """Test _display_summary for actual run."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 2,
            "downloads": 1,
            "deletes_local": 1,
            "deletes_remote": 1,
            "renames_local": 1,
            "renames_remote": 1,
        }

        engine._display_summary(stats, dry_run=False)

        output.success.assert_called_with("Sync complete!")

    def test_display_summary_no_changes(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test _display_summary with no changes."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False
        engine = SyncEngine(mock_client, mock_entries_manager_factory, output=output)

        stats = {
            "uploads": 0,
            "downloads": 0,
            "deletes_local": 0,
            "deletes_remote": 0,
            "renames_local": 0,
            "renames_remote": 0,
        }

        engine._display_summary(stats, dry_run=False)

        output.info.assert_any_call("No changes needed - everything is in sync!")
