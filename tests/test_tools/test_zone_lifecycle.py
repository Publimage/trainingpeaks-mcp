import copy
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.client.http import APIResponse
from tp_mcp.tools.test_threshold import _estimate, tp_find_threshold_tests, tp_propose_test_threshold
from tp_mcp.tools.zone_lifecycle import tp_get_zone_snapshot, tp_manage_zone_set


def group(sport, threshold=250, method=1):
    return {"workoutTypeId": sport, "threshold": threshold, "calculationMethod": method,
            "zoneCalculatorId": None, "zones": [{"label": "A", "minimum": 0, "maximum": 2000}]}


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr("tp_mcp.tools.zone_lifecycle._RECEIPT_DIR", tmp_path / "snapshots")
    data = {"athleteId": 123, "powerZones": [group(0)], "heartRateZones": [],
            "speedZones": [group(0, 4, 5), group(1, 1, 12)]}
    token = athlete_override.set("123")
    try:
        with patch("tp_mcp.tools.zone_lifecycle.TPClient") as client:
            mi = AsyncMock()
            mi.ensure_athlete_id.return_value = 123
            async def get(_url):
                return APIResponse(success=True, data=copy.deepcopy(data))
            async def put(_url, *, json):
                data["powerZones"] = copy.deepcopy(json)
                return APIResponse(success=True)
            mi.get.side_effect = get
            mi.put.side_effect = put
            client.return_value.__aenter__.return_value = mi
            with patch("tp_mcp.tools.zone_lifecycle._calculated_zones", new_callable=AsyncMock) as calc:
                calc.return_value = ([{"label": "Calculated", "minimum": 0, "maximum": 2000}], None)
                yield data, mi, calc
    finally:
        athlete_override.reset(token)


async def apply(data, action, **kwargs):
    args = dict(metric="power", workout_type_id=2, expected_athlete_id=123,
                expected_groups=copy.deepcopy(data["powerZones"]), action=action, **kwargs)
    preview = await tp_manage_zone_set(**args)
    assert preview["success"], preview
    assert preview["provider_writes"] == 0
    execute = dict(args, dry_run=False, expected_preview_digest=preview["preview_digest"])
    result = await tp_manage_zone_set(**execute)
    assert result["success"], result
    assert result["readback_verified"]
    return result, execute


@pytest.mark.asyncio
async def test_full_lifecycle(state):
    data, mi, calc = state
    baseline = copy.deepcopy(data)
    create, execute = await apply(data, "calculate", calculation_method=1, threshold=200)
    replay = await tp_manage_zone_set(**execute)
    assert replay["already_applied"] and replay["provider_writes"] == 0
    saved = await tp_get_zone_snapshot(123, create["snapshot_id"])
    assert saved["success"] and saved["receipt"]["before_groups"] == baseline["powerZones"]
    original = copy.deepcopy(create["after"])
    change, _ = await apply(data, "calculate", calculation_method=5, threshold=250)
    assert change["after"]["calculationMethod"] == 5
    assert change["after"]["threshold"] == 250
    await apply(data, "restore", restore_snapshot=original)
    deleted, _ = await apply(data, "delete")
    assert data == baseline
    await apply(data, "restore", restore_snapshot=deleted["before"], restore_index=deleted["before_index"])
    await apply(data, "delete")
    assert data == baseline
    assert mi.put.await_count == 6
    assert calc.await_count == 5


@pytest.mark.asyncio
async def test_stale_other_metric_and_default_protection(state):
    data, mi, _ = state
    args = dict(metric="power", workout_type_id=2, expected_athlete_id=123,
                expected_groups=copy.deepcopy(data["powerZones"]), action="calculate",
                calculation_method=1, threshold=200)
    p = await tp_manage_zone_set(**args)
    data["speedZones"][0]["threshold"] = 5
    r = await tp_manage_zone_set(**args, dry_run=False, expected_preview_digest=p["preview_digest"])
    assert r["error_code"] == "PREVIEW_CHANGED"
    r = await tp_manage_zone_set("power", 0, 123, data["powerZones"], "delete")
    assert r["error_code"] == "DEFAULT_PROTECTED"
    mi.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_calculator_failure_and_derived_threshold(state):
    data, mi, calc = state
    args = ("power", 2, 123, data["powerZones"], "calculate")
    calc.return_value = (None, None)
    assert (await tp_manage_zone_set(*args, calculation_method=1, threshold=200))["error_code"] == (
        "CALCULATOR_UNAVAILABLE"
    )
    calc.return_value = ([{"label": "A", "minimum": 0, "maximum": 2000}], 170)
    assert (await tp_manage_zone_set(*args, calculation_method=1, threshold=200))["error_code"] == (
        "TEST_BASED_METHOD"
    )
    mi.put.assert_not_awaited()


def lap(seconds, metres=None, watts=None):
    return {"total_elapsed_time": seconds, "total_timer_time": seconds,
            "total_distance": metres, "avg_power": watts}


def test_actual_test_formulas_and_invalid_intervals():
    assert _estimate("bike_20", [lap(1200, watts=300)], [[0]])["threshold"] == 285
    efforts = [lap(480, watts=280), lap(600), lap(480, watts=300)]
    assert _estimate("bike_2x8", efforts, [[0], [2]])["threshold"] == 270
    assert _estimate("bike_2x8", efforts, [[0], [0]])["error_code"] == "INVALID_INTERVALS"
    assert _estimate("bike_20", [lap(600, watts=300)], [[0]])["error_code"] == "INVALID_TEST_DURATION"
    assert _estimate("run_5k", [lap(1350, 5000)], [[0]])["threshold"] == pytest.approx(5000 / 1350 * .93)
    assert _estimate("swim_css", [lap(400, 400), lap(180, 200)], [[0], [1]])["threshold"] == pytest.approx(200/220)
    assert _estimate("swim_t1500", [lap(1500, 1500)], [[0]])["threshold"] == 1
    assert _estimate("run_5k", [lap(1000, 4000)], [[0]])["error_code"] == "INVALID_TEST_DISTANCE"


@pytest.mark.asyncio
async def test_discover_and_propose_from_actual_fit():
    token = athlete_override.set("123")
    try:
        with patch("tp_mcp.tools.test_threshold.tp_get_workouts", new_callable=AsyncMock) as workouts:
            workouts.return_value = {"workouts": [{"id": "1", "sport": "Bike", "title": "Test CP20"},
                                                  {"id": "2", "sport": "Run", "title": "Easy"}]}
            candidates = await tp_find_threshold_tests(123, "2026-01-01", "2026-01-07")
            assert [c["id"] for c in candidates["candidates"]] == ["1"]
        with patch("tp_mcp.tools.test_threshold.tp_get_workout", new_callable=AsyncMock) as workout, \
             patch("tp_mcp.tools.test_threshold.tp_get_workout_fit_data", new_callable=AsyncMock) as fit:
            workout.return_value = {"id": "1", "sport": "Bike", "completed": True, "metrics": {}}
            fit.return_value = {"file_id": "2", "laps": [lap(1200, watts=300)]}
            proposal = await tp_propose_test_threshold(123, "1", "bike_20", [[0]])
            assert proposal["threshold"] == 285 and proposal["provider_writes"] == 0
            assert proposal["review_required"] and len(proposal["evidence_digest"]) == 64
    finally:
        athlete_override.reset(token)

@pytest.mark.asyncio
async def test_snapshot_failure_prevents_provider_write(state):
    data, mi, _ = state
    args = dict(metric="power", workout_type_id=2, expected_athlete_id=123,
                expected_groups=copy.deepcopy(data["powerZones"]), action="calculate",
                calculation_method=1, threshold=200)
    preview = await tp_manage_zone_set(**args)
    with patch("tp_mcp.tools.zone_lifecycle._save_receipt", side_effect=OSError("disk full")):
        result = await tp_manage_zone_set(**args, dry_run=False, expected_preview_digest=preview["preview_digest"])
    assert result["error_code"] == "SNAPSHOT_SAVE_FAILED"
    mi.put.assert_not_awaited()
