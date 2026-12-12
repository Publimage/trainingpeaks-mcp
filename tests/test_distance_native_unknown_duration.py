"""Regression coverage for distance-native workouts without a planned duration."""

import copy
from unittest.mock import AsyncMock, Mock

import pytest

from tp_mcp.tools import plan_library_batch as batch
from tp_mcp.tools.plan_library_revision import _check_prescription
from tp_mcp.tools.plan_transfer_core import TransferError
from tp_mcp.tools.plan_transfer_provider import _classic


def _step(unit, value, intensity_class="active"):
    return {
        "name": "Measured block",
        "length": {"unit": unit, "value": value},
        "intensityClass": intensity_class,
        "targets": [{"minValue": 2, "maxValue": 4}],
        "openDuration": False,
    }


def _group(steps, repetitions=1):
    return {
        "type": "step" if repetitions == 1 else "repetition",
        "length": {"unit": "repetition", "value": repetitions},
        "steps": steps,
    }


def _mixed():
    return {
        "primaryLengthMetric": "distance",
        "primaryIntensityMetric": "rpe",
        "primaryIntensityTargetOrRange": "range",
        "structure": [
            _group([_step("second", 900, "warmUp")]),
            _group([_step("second", 20), _step("second", 40, "rest")], 4),
            _group([_step("second", 180)]),
            _group([_step("meter", 10000)]),
            _group([_step("second", 600, "coolDown")]),
        ],
        "polyline": [[0, 0], [0.5, 1], [1, 0]],
    }


def _row():
    return {
        "workoutTypeValueId": 3,
        "title": "Measured test",
        "description": "Warm up, measured test, cool down.",
        "structure": _mixed(),
        "totalTimePlanned": None,
        "distancePlanned": 10000,
    }


@pytest.mark.parametrize("sport", [2, 3, 13])
def test_valid_measured_distance_with_unknown_duration(sport):
    assert batch._valid_planned_extent(sport, _mixed(), None, 10000)


def test_meter_repetitions_count_but_seconds_do_not():
    structure = _mixed()
    structure["structure"][3] = _group([_step("meter", 2500), _step("second", 60, "rest")], 4)
    assert batch._valid_planned_extent(3, structure, None, 10000)
    assert not batch._valid_planned_extent(3, structure, None, 10240)


@pytest.mark.parametrize("hours", [0, -1, float("inf"), float("nan"), True, "1"])
def test_invalid_hours_are_not_unknown(hours):
    assert not batch._valid_planned_extent(3, _mixed(), hours, 10000)


@pytest.mark.parametrize("distance", [None, 0, -1, float("inf"), True, "10000", 5000])
def test_unknown_duration_requires_matching_positive_measured_distance(distance):
    assert not batch._valid_planned_extent(3, _mixed(), None, distance)


def test_existing_duration_and_swim_requirements_are_preserved():
    assert batch._valid_planned_extent(3, {}, 0.5, None)
    assert not batch._valid_planned_extent(1, _mixed(), None, 10000)
    assert batch._valid_planned_extent(1, _mixed(), 0.5, 10000)


@pytest.mark.parametrize("mutation", ["time_only", "no_meter", "empty", "bad_unit", "missing_target", "no_polyline"])
def test_malformed_distance_structures_fail(mutation):
    structure = _mixed()
    if mutation == "time_only":
        structure["primaryLengthMetric"] = "duration"
    elif mutation == "no_meter":
        structure["structure"][3]["steps"][0]["length"]["unit"] = "second"
    elif mutation == "empty":
        structure["structure"] = []
    elif mutation == "bad_unit":
        structure["structure"][3]["steps"][0]["length"]["unit"] = "kilometer"
    elif mutation == "missing_target":
        structure["structure"][3]["steps"][0]["targets"] = []
    elif mutation == "no_polyline":
        structure["polyline"] = []
    assert not batch._valid_planned_extent(3, structure, None, 10000)


def test_revision_accepts_same_prescription_and_transfer_preserves_null():
    row = _row()
    _check_prescription(row)
    copied = _classic(row, source=True)
    assert copied["totalTimePlanned"] is None
    assert copied["distancePlanned"] == 10000
    assert copied["structure"] == row["structure"]
    wrong = {**row, "distancePlanned": 5000}
    with pytest.raises(TransferError) as exc:
        _check_prescription(wrong)
    assert exc.value.code == "INVALID_CLASSIC_PRESCRIPTION"


@pytest.mark.asyncio
async def test_manifest_accepts_unknown_duration_without_inventing_time(monkeypatch):
    row = _row()
    template = {**row, "workoutTypeId": 3, "exerciseLibraryItemId": 456, "itemName": row["title"]}
    client = Mock()
    client._get_user_data = AsyncMock(return_value={"personId": 12})

    async def read(_client, path):
        if path == "/plans/v1/plans/123":
            return {"ownerPersonId": 12, "planId": 123, "title": "LAB",
                    "isPublic": False, "price": None, "startDate": "2027-01-04",
                    "weekCount": 1, "dayCount": 7}
        if path == "/exerciselibrary/v2/libraries":
            return [{"exerciseLibraryId": 987}]
        if path == "/exerciselibrary/v2/libraries/987/items":
            return [copy.deepcopy(template)]
        raise AssertionError(path)

    monkeypatch.setattr(batch, "_get", read)
    _, manifest = await batch._manifest(client, 123, "LAB", [
        {"library_id": "987", "item_id": "456", "week": 1, "day": 2, "expected_title": row["title"]}
    ])
    assert manifest[0]["prescription"]["hours"] is None
    assert manifest[0]["prescription"]["distance"] == 10000
    assert manifest[0]["prescription"]["structure"] == row["structure"]
    template["distancePlanned"] = 9999
    with pytest.raises(TransferError) as exc:
        await batch._manifest(client, 123, "LAB", [
            {"library_id": "987", "item_id": "456", "week": 1, "day": 2, "expected_title": row["title"]}
        ])
    assert exc.value.code == "SOURCE_NOT_STRUCTURED"
