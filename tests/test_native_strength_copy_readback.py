"""Native Strength copies may regenerate instance IDs, not exercise prescriptions."""

import copy

import pytest

from tp_mcp.tools.organization import _native_copy_equivalent


def _source():
    return {
        "id": "101",
        "libraryId": 701,
        "title": "CORE | Base",
        "workoutLibraryItemType": "ActivityWorkoutTemplate",
        "workout": {
            "id": "201",
            "lastUpdatedAt": "2026-12-07T10:00:00",
            "title": "CORE | Base",
            "workoutType": "StructuredStrength",
            "calendarId": None,
            "prescribedDate": None,
            "prescribedDurationInSeconds": None,
            "durationCompliancePercent": None,
            "instructions": "Three sets, preserve exact notes and video.",
            "blocks": [{
                "id": "301",
                "title": "Plank",
                "prescriptions": [{
                    "id": "401",
                    "exercise": {"id": "71", "title": "Plank", "videoUrl": "https://example.com/video",
                                 "parameters": [{"id": "242", "parameter": "Duration"}]},
                    "parameters": [{"id": "501", "parameter": "Duration"}],
                    "sets": [{"id": "601", "isComplete": False, "parameterValues": [{
                        "id": "701", "parameter": "Duration", "prescribedValue": "45", "executedValue": None,
                    }]}],
                    "coachNotes": "45 s, rest 30 s",
                }],
            }],
        },
    }


def _copy(source):
    target = copy.deepcopy(source)
    target.update(id="102", libraryId=702)
    workout = target["workout"]
    workout.update(id="202", lastUpdatedAt="2026-12-07T10:01:00")
    block = workout["blocks"][0]
    block["id"] = "302"
    prescription = block["prescriptions"][0]
    prescription["id"] = "402"
    prescription["parameters"][0]["id"] = "502"
    prescription["sets"][0]["id"] = "602"
    prescription["sets"][0]["parameterValues"][0]["id"] = "702"
    return target


def test_exact_regenerated_instance_ids_are_accepted():
    source = _source()
    target = _copy(source)
    assert _native_copy_equivalent(source, target, 701, 702)
    assert source["id"] == "101"


@pytest.mark.parametrize("changed", [
    "duration", "exercise", "catalogue_parameter", "video", "note", "set_value",
    "missing_id", "bad_id", "workout_id", "timestamp", "wrapper_id", "wrong_library", "completed",
])
def test_copy_never_ignores_real_prescription_or_scope_drift(changed):
    source = _source()
    target = _copy(source)
    workout = target["workout"]
    prescription = workout["blocks"][0]["prescriptions"][0]
    value = prescription["sets"][0]["parameterValues"][0]
    if changed == "duration":
        workout["prescribedDurationInSeconds"] = 1200
    elif changed == "exercise":
        prescription["exercise"]["id"] = "72"
    elif changed == "catalogue_parameter":
        prescription["exercise"]["parameters"][0]["id"] = "243"
    elif changed == "video":
        prescription["exercise"]["videoUrl"] = "https://example.com/different"
    elif changed == "note":
        prescription["coachNotes"] = "No rest"
    elif changed == "set_value":
        value["prescribedValue"] = "60"
    elif changed == "missing_id":
        del value["id"]
    elif changed == "bad_id":
        value["id"] = False
    elif changed == "workout_id":
        workout["id"] = source["workout"]["id"]
    elif changed == "timestamp":
        workout["lastUpdatedAt"] = "2026-12-07T09:59:00"
    elif changed == "wrapper_id":
        target["id"] = source["id"]
    elif changed == "wrong_library":
        target["libraryId"] = 703
    elif changed == "completed":
        value["executedValue"] = "45"
    assert not _native_copy_equivalent(source, target, 701, 702)
