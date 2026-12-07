"""Tests for engine controls and dependency configuration."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from syncengine.concurrency import ConcurrencyLimits, SyncPauseController
from syncengine.engine import SyncEngine
from syncengine.models import ComparisonMode, SyncConfig
from syncengine.modes import SyncMode
from syncengine.pair import SyncPair
from syncengine.protocols import (
    OutputHandlerProtocol,
    SpinnerFactoryProtocol,
    StorageCapabilities,
    StorageClientProtocol,
)
from syncengine.scanner import SourceFile
from syncengine.state import SyncStateManager


class TestSyncEnginePauseResumeCancel:
    """Tests for pause, resume, and cancel functionality."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    @pytest.fixture
    def mock_output(self):
        """Create a mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = False  # Enable output to test messages
        return output

    @pytest.fixture
    def mock_output_quiet(self):
        """Create a quiet mock output formatter."""
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        return output

    def test_pause_with_output(
        self, mock_client, mock_entries_manager_factory, mock_output
    ):
        """Test pause method with output enabled."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        engine.pause()

        assert engine.paused is True
        mock_output.info.assert_called_with("Sync paused")

    def test_pause_quiet(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test pause method with quiet output."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        engine.pause()

        assert engine.paused is True
        mock_output_quiet.info.assert_not_called()

    def test_resume_with_output(
        self, mock_client, mock_entries_manager_factory, mock_output
    ):
        """Test resume method with output enabled."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        engine.pause()
        engine.resume()

        assert engine.paused is False
        mock_output.info.assert_any_call("Sync resumed")

    def test_resume_quiet(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test resume method with quiet output."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        engine.pause()
        engine.resume()

        assert engine.paused is False

    def test_cancel_with_output(
        self, mock_client, mock_entries_manager_factory, mock_output
    ):
        """Test cancel method with output enabled."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output
        )
        engine.cancel()

        assert engine.cancelled is True
        mock_output.info.assert_called_with("Sync cancelled")

    def test_cancel_quiet(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test cancel method with quiet output."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )
        engine.cancel()

        assert engine.cancelled is True

    def test_paused_property(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test paused property reflects pause controller state."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        assert engine.paused is False
        engine.pause()
        assert engine.paused is True
        engine.resume()
        assert engine.paused is False

    def test_cancelled_property(
        self, mock_client, mock_entries_manager_factory, mock_output_quiet
    ):
        """Test cancelled property reflects pause controller state."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        assert engine.cancelled is False
        engine.cancel()
        assert engine.cancelled is True

    def test_reset(self, mock_client, mock_entries_manager_factory, mock_output_quiet):
        """Test reset method clears pause controller state."""
        engine = SyncEngine(
            mock_client, mock_entries_manager_factory, output=mock_output_quiet
        )

        engine.pause()
        assert engine.paused is True
        assert engine.cancelled is False

        engine.cancel()
        # cancel() also resumes (unpauses) to allow workers to exit
        assert engine.paused is False
        assert engine.cancelled is True

        engine.reset()
        assert engine.paused is False
        assert engine.cancelled is False


class TestSyncEngineWithCustomDependencies:
    """Tests for SyncEngine with custom dependencies."""

    @pytest.fixture
    def mock_client(self):
        """Create a mock cloud client."""
        return Mock(spec=StorageClientProtocol)

    def test_config_wires_custom_trash_and_app_state_directory(
        self, mock_client, mock_entries_manager_factory, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        monkeypatch.setattr(Path, "home", lambda: home)
        config = SyncConfig(local_trash_dir_name=".custom-trash", app_name="custom-app")
        engine = SyncEngine(mock_client, mock_entries_manager_factory, config=config)

        assert engine.operations.local_trash_dir_name == ".custom-trash"
        assert engine.state_manager.state_dir.parent == (
            home / ".config" / "custom-app" / "sync_state"
        )

        file_path = tmp_path / "to-delete.txt"
        file_path.write_text("content")
        source_file = SourceFile.from_path(file_path, tmp_path)
        engine.operations.delete_local(source_file, sync_root=tmp_path)

        trashed_files = list((tmp_path / ".custom-trash").rglob("to-delete.txt"))
        assert len(trashed_files) == 1

    def test_explicit_state_directory_overrides_app_name(
        self, mock_client, mock_entries_manager_factory, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        monkeypatch.setattr(Path, "home", lambda: home)
        config = SyncConfig(app_name="custom-app", state_dir_name="explicit-state")

        engine = SyncEngine(mock_client, mock_entries_manager_factory, config=config)

        assert engine.state_manager.state_dir.parent == (
            home / ".config" / "explicit-state" / "sync_state"
        )

    def test_sync_pair_uses_custom_ignore_file_name(
        self, mock_client, mock_entries_manager_factory, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        monkeypatch.setattr(Path, "home", lambda: home)
        source = tmp_path / "source"
        source.mkdir()
        (source / ".customignore").write_text("ignored.txt\n")
        (source / "ignored.txt").write_text("content")
        output = Mock(spec=OutputHandlerProtocol)
        output.quiet = True
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            output=output,
            config=SyncConfig(ignore_file_name=".customignore"),
        )
        pair = SyncPair(
            source=source,
            destination="/remote",
            sync_mode=SyncMode.SOURCE_TO_DESTINATION,
        )

        stats = engine.sync_pair(pair, dry_run=True)

        assert stats["uploads"] == 0

    def test_init_with_custom_state_manager(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test initializing with custom state manager."""
        custom_state_manager = SyncStateManager(state_dir=Path("/tmp/test_state"))
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            state_manager=custom_state_manager,
        )

        assert engine.state_manager is custom_state_manager

    def test_init_with_custom_pause_controller(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test initializing with custom pause controller."""
        custom_controller = SyncPauseController()
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            pause_controller=custom_controller,
        )

        assert engine.pause_controller is custom_controller

    def test_init_with_custom_concurrency_limits(
        self, mock_client, mock_entries_manager_factory
    ):
        """Test initializing with custom concurrency limits."""
        custom_limits = ConcurrencyLimits(transfers_limit=5, operations_limit=10)
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            concurrency_limits=custom_limits,
        )

        assert engine.concurrency_limits is custom_limits

    def test_init_defaults(self, mock_client, mock_entries_manager_factory):
        """Test default initialization creates all components."""
        engine = SyncEngine(mock_client, mock_entries_manager_factory)

        assert engine.output is not None
        assert engine.operations is not None
        assert engine.state_manager is not None
        assert engine.pause_controller is not None
        assert engine.concurrency_limits is not None

        assert engine.storage_capabilities == StorageCapabilities()

    def test_adapter_capabilities_are_exposed_on_engine(
        self, mock_client, mock_entries_manager_factory
    ):
        capabilities = StorageCapabilities(
            content_hash=False, content_hash_algorithm=None
        )
        mock_client.capabilities = capabilities

        engine = SyncEngine(mock_client, mock_entries_manager_factory)

        assert engine.storage_capabilities is capabilities

    @pytest.mark.parametrize(
        ("comparison_mode", "error_message"),
        [
            (ComparisonMode.HASH_ONLY, "content_hash"),
            (ComparisonMode.MTIME_ONLY, "modification_time"),
            (ComparisonMode.SIZE_AND_MTIME, "modification_time"),
        ],
    )
    def test_comparison_modes_require_advertised_capabilities(
        self,
        mock_client,
        mock_entries_manager_factory,
        comparison_mode,
        error_message,
    ):
        mock_client.capabilities = StorageCapabilities()
        config = SyncConfig(comparison_mode=comparison_mode)

        with pytest.raises(ValueError, match=error_message):
            SyncEngine(mock_client, mock_entries_manager_factory, config=config)

    def test_hash_only_requires_advertised_hash_algorithm(
        self, mock_client, mock_entries_manager_factory
    ):
        mock_client.capabilities = StorageCapabilities(content_hash=True)
        config = SyncConfig(comparison_mode=ComparisonMode.HASH_ONLY)

        with pytest.raises(ValueError, match="content_hash_algorithm"):
            SyncEngine(mock_client, mock_entries_manager_factory, config=config)

    def test_spinner_factory_wraps_remote_scan(
        self, mock_client, mock_entries_manager_factory
    ):
        from contextlib import nullcontext

        spinner_factory = Mock(spec=SpinnerFactoryProtocol)
        spinner_factory.create_spinner.return_value = nullcontext(Mock())
        manager = mock_entries_manager_factory.manager
        manager.find_folder_by_name.return_value = None
        manager.get_all_recursive.return_value = []
        engine = SyncEngine(
            mock_client,
            mock_entries_manager_factory,
            spinner_factory=spinner_factory,
        )
        pair = SyncPair(
            source=Path("/tmp/source"),
            destination="/remote",
            sync_mode=SyncMode.TWO_WAY,
        )

        result = engine._scan_remote_with_health(pair)

        assert result.complete
        spinner_factory.create_spinner.assert_called_once_with(
            "Scanning remote files..."
        )
