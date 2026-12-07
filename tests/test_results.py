"""Tests for typed synchronization results."""

import pytest

from syncengine import SyncResult


def test_sync_result_exposes_counters_as_a_read_only_mapping() -> None:
    result = SyncResult(uploads=2, errors=1)
    expected = result.to_dict()

    assert result["uploads"] == 2
    assert dict(result) == expected
    assert result == expected
    assert len(result) == len(expected)

    expected["uploads"] = 9
    assert result.uploads == 2

    with pytest.raises(TypeError):
        result["uploads"] = 9

    with pytest.raises(KeyError):
        result["unknown"]
