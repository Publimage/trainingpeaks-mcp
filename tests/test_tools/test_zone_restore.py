"""Exact zone restore is distinct from recalculating a threshold."""
import copy
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.client.http import APIResponse
from tp_mcp.tools.zone_restore import tp_restore_zone_set


def _group(sport, bands):
    return {"workoutTypeId": sport, "calculationMethod": 12, "distance": 0,
            "zoneCalculatorId": None, "threshold": 1.0,
            "zones": [{"label": str(i), "minimum": lo, "maximum": hi}
                      for i, (lo, hi) in enumerate(bands)]}


@pytest.fixture
def scenario():
    old = _group(1, [(0.7, 0.85), (0.85, 100)])
    current = _group(1, [(0.75, 0.9), (0.9, 999)])
    other = _group(0, [(0.3, 0.5)])
    state = {"athleteId": 123, "speedZones": [other, current]}
    token = athlete_override.set("123")
    try:
        with patch("tp_mcp.tools.zone_restore.TPClient") as client:
            mi = AsyncMock()
            mi.ensure_athlete_id.return_value = 123
            async def get(_url):
                return APIResponse(success=True, data=copy.deepcopy(state))
            async def put(_url, *, json):
                state["speedZones"] = copy.deepcopy(json)
                return APIResponse(success=True)
            mi.get.side_effect = get
            mi.put.side_effect = put
            client.return_value.__aenter__.return_value = mi
            yield mi, state, copy.deepcopy(current), old, copy.deepcopy(other)
    finally:
        athlete_override.reset(token)


@pytest.mark.asyncio
async def test_preview_restore_and_replay(scenario):
    mi, state, current, old, other = scenario
    args = ("speed", 1, 123, current, old)
    preview = await tp_restore_zone_set(*args)
    assert preview["success"] and preview["provider_writes"] == 0
    mi.put.assert_not_awaited()
    repeated = await tp_restore_zone_set(*args)
    assert repeated["preview_digest"] == preview["preview_digest"]
    result = await tp_restore_zone_set(*args, False, preview["preview_digest"])
    assert result["success"] and result["readback_verified"]
    assert state["speedZones"] == [other, old]
    mi.post.assert_not_awaited()  # no calculator
    mi.put.assert_awaited_once()
    replay = await tp_restore_zone_set(*args, False, preview["preview_digest"])
    assert replay["already_restored"] and replay["provider_writes"] == 0
    mi.put.assert_awaited_once()


@pytest.mark.asyncio
async def test_changes_in_other_group_invalidate_preview(scenario):
    mi, state, current, old, _ = scenario
    args = ("speed", 1, 123, current, old)
    preview = await tp_restore_zone_set(*args)
    state["speedZones"][0]["threshold"] = 2
    result = await tp_restore_zone_set(*args, False, preview["preview_digest"])
    assert result["error_code"] == "PREVIEW_CHANGED"
    mi.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_baseline_and_missing_group_are_rejected(scenario):
    mi, state, current, old, _ = scenario
    state["speedZones"][1]["threshold"] = 2
    result = await tp_restore_zone_set("speed", 1, 123, current, old)
    assert result["error_code"] == "BASELINE_CHANGED"
    state["speedZones"].pop()
    result = await tp_restore_zone_set("speed", 1, 123, current, old)
    assert result["error_code"] == "ZONE_SET_NOT_UNIQUE"
    mi.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_target_and_metadata_mismatch(scenario):
    mi, state, current, old, _ = scenario
    assert (await tp_restore_zone_set("speed", 1, 124, current, old))["error_code"] == "TARGET_MISMATCH"
    state["athleteId"] = 124
    assert (await tp_restore_zone_set("speed", 1, 123, current, old))["error_code"] == "TARGET_MISMATCH"
    old["calculationMethod"] = 99
    assert (await tp_restore_zone_set("speed", 1, 123, current, old))["error_code"] == "VALIDATION_ERROR"
    mi.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_readback_mismatch_fails_closed(scenario):
    mi, _, current, old, _ = scenario
    args = ("speed", 1, 123, current, old)
    preview = await tp_restore_zone_set(*args)
    mi.put.side_effect = None
    mi.put.return_value = APIResponse(success=True)
    result = await tp_restore_zone_set(*args, False, preview["preview_digest"])
    assert result["error_code"] == "READBACK_FAILED"
    assert result["readback_verified"] is False
    mi.put.assert_awaited_once()


@pytest.mark.asyncio
async def test_execute_requires_preview(scenario):
    mi, _, current, old, _ = scenario
    result = await tp_restore_zone_set("speed", 1, 123, current, old, False)
    assert result["error_code"] == "PREVIEW_REQUIRED"
    mi.put.assert_not_awaited()
