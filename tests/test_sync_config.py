"""Tests for the canonical SyncPair dictionary configuration schema."""

import pytest

from syncengine.modes import SyncMode
from syncengine.pair import SyncPair


def test_sync_pair_from_dict_uses_source_destination_schema(tmp_path):
    pair = SyncPair.from_dict(
        {
            "source": str(tmp_path),
            "destination": "/archive",
            "syncMode": "sourceToDestination",
        }
    )

    assert pair.source == tmp_path
    assert pair.destination == "archive"
    assert pair.sync_mode is SyncMode.SOURCE_TO_DESTINATION
    assert pair.to_dict()["source"] == tmp_path.as_posix()
    assert pair.to_dict()["destination"] == "archive"


def test_sync_pair_from_dict_rejects_noncanonical_optional_fields():
    with pytest.raises(ValueError, match="Unknown fields: disableLocalTrash"):
        SyncPair.from_dict(
            {
                "source": "/source",
                "destination": "/destination",
                "syncMode": "twoWay",
                "disableLocalTrash": True,
            }
        )


def test_sync_pair_from_dict_rejects_legacy_local_remote_schema():
    with pytest.raises(
        ValueError, match="Missing required fields: source, destination"
    ):
        SyncPair.from_dict(
            {
                "local": "/source",
                "remote": "/destination",
                "syncMode": "twoWay",
            }
        )
