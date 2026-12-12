"""Tests for structured strength workout tools."""

from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from tp_mcp.client.http import APIResponse
from tp_mcp.tools.strength import (
    _build_payload,
    _fmt_set,
    _fmt_workout_detail,
    _input_format,
    _min,
    _validate_blocks,
    tp_create_strength_plan_lab_probe,
    tp_create_strength_workout,
    tp_delete_strength_workout,
    tp_get_strength_summary,
    tp_get_strength_workout,
    tp_get_strength_workouts,
    tp_save_custom_exercise,
    tp_search_exercises,
    tp_update_strength_workout,
)

TEST_ATHLETE_ID = 123456
TEST_ACCESS_TOKEN = "test_access_token"


def _mock_tp_client(athlete_id=TEST_ATHLETE_ID):
    mock_client = AsyncMock()
    mock_client.ensure_athlete_id = AsyncMock(return_value=athlete_id)
    mock_client._ensure_access_token = AsyncMock(return_value=APIResponse(success=True))
    cache = MagicMock()
    cache.access_token = TEST_ACCESS_TOKEN
    mock_client._token_cache = cache
    return mock_client


def _mock_http(status_code, json_data):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.text = str(json_data)
    http = AsyncMock()
    http.post.return_value = resp
    http.get.return_value = resp
    http.delete.return_value = resp
    return http


# ── Offline exercise search ──────────────────────────────────────────────────


class TestSearchExercises:
    @pytest.mark.asyncio
    async def test_name_match_exact_first(self):
        r = await tp_search_exercises("air squat")
        assert r["count"] >= 1
        assert r["exercises"][0]["title"] == "Air Squat"
        assert r["exercises"][0]["id"] == "1"
        assert r["exercises"][0]["video_url"]

    @pytest.mark.asyncio
    async def test_substring(self):
        r = await tp_search_exercises("squat", limit=5)
        assert r["count"] == 5
        assert all("squat" in e["title"].lower() for e in r["exercises"])

    @pytest.mark.asyncio
    async def test_muscle_group_filter(self):
        r = await tp_search_exercises("", muscle_group="glute", limit=3)
        assert r["count"] >= 1

    @pytest.mark.asyncio
    async def test_empty_query_errors(self):
        r = await tp_search_exercises("")
        assert r.get("error_code") == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_limit_capped(self):
        r = await tp_search_exercises("a", limit=1000)
        assert r["count"] <= 100

    @pytest.mark.asyncio
    async def test_exact_match_past_limit_still_surfaces(self):
        """Regression: ranking must happen BEFORE truncation. With the exact
        match last in catalogue order and limit=1, it must still win — not be
        cut by an earlier substring match."""
        def _ex(eid, title):
            return {"id": eid, "title": title, "videoUrl": None,
                    "primaryMuscleGroups": [], "secondaryMuscleGroups": [],
                    "parameters": []}
        catalogue = {
            "1": _ex("1", "Back Squat"),
            "2": _ex("2", "Front Squat"),
            "3": _ex("3", "Squat"),  # exact, but last
        }
        with patch("tp_mcp.tools.strength._catalogue", return_value=catalogue):
            r = await tp_search_exercises("squat", limit=1)
        assert r["count"] == 1
        assert r["exercises"][0]["title"] == "Squat"


# ── Validation (returns before any network call) ─────────────────────────────


class TestValidation:
    def test_empty_blocks(self):
        assert _validate_blocks([]) is not None

    def test_bad_block_type(self):
        err = _validate_blocks([{"type": "Nope", "exercises": [{"id": "1", "sets": [{"Reps": "8"}]}]}])
        assert err and "type" in err

    def test_unknown_exercise(self):
        err = _validate_blocks([{"type": "SingleExercise", "exercises": [{"id": "999999", "sets": [{"Reps": "8"}]}]}])
        assert err and "not in the exercise library" in err

    def test_unknown_parameter(self):
        err = _validate_blocks([{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Repz": "8"}]}]}])
        assert err and "unknown parameter" in err

    def test_no_sets(self):
        err = _validate_blocks([{"type": "SingleExercise", "exercises": [{"id": "1", "sets": []}]}])
        assert err and "no sets" in err

    def test_superset_unequal_sets(self):
        err = _validate_blocks([{
            "type": "Superset",
            "exercises": [
                {"id": "1", "sets": [{"Reps": "8"}, {"Reps": "8"}]},
                {"id": "6", "sets": [{"Reps": "8"}]},
            ],
        }])
        assert err and "same number of sets" in err

    def test_superset_equal_sets_ok(self):
        err = _validate_blocks([{
            "type": "Superset",
            "exercises": [
                {"id": "1", "sets": [{"Reps": "8"}, {"Reps": "8"}]},
                {"id": "6", "sets": [{"Reps": "12"}, {"Reps": "12"}]},
            ],
        }])
        assert err is None


# ── Payload construction ─────────────────────────────────────────────────────


class TestBuildPayload:
    def test_input_format(self):
        assert _input_format("Reps") == "Integer"
        assert _input_format("RepsPerSide") == "Integer"
        assert _input_format("WeightKg") == "Decimal"
        assert _input_format("Duration") == "Decimal"

    def test_structure_and_counts(self):
        blocks = [
            {"type": "WarmUp", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]},
            {"type": "Superset", "exercises": [
                {"id": "50", "sets": [{"Reps": "8", "WeightKg": "24"}, {"Reps": "6", "WeightKg": "28"}]},
                {"id": "6", "sets": [{"Reps": "12"}, {"Reps": "12"}]},
            ]},
        ]
        p = _build_payload(999, "2027-01-06", "Day", blocks, "instr")
        assert p["workoutType"] == "StructuredStrength"
        assert p["calendarId"] == 999
        assert p["prescribedDate"] == "2027-01-06"
        assert p["snapshot"] == {"totalBlocks": 2, "completedBlocks": 0, "totalSets": 5, "completedSets": 0}
        assert [b["blockType"] for b in p["blocks"]] == ["WarmUp", "Superset"]
        # exercise.parameters is sent empty (server enriches from its library)
        assert p["blocks"][0]["prescriptions"][0]["exercise"]["parameters"] == []

    def test_prescription_columns_and_format(self):
        blocks = [{"type": "SingleExercise", "exercises": [
            {"id": "50", "sets": [{"Reps": "8", "WeightKg": "24"}]}]}]
        presc = _build_payload(1, "2027-01-06", "x", blocks, None)["blocks"][0]["prescriptions"][0]
        cols = {c["parameter"]: c["inputFormat"] for c in presc["parameters"]}
        assert cols == {"Reps": "Integer", "WeightKg": "Decimal"}
        pv = presc["sets"][0]["parameterValues"]
        assert {v["parameter"]: v["prescribedValue"] for v in pv} == {"Reps": "8", "WeightKg": "24"}
        assert all(v["executedValue"] is None for v in pv)


# ── API-calling tools (mocked) ───────────────────────────────────────────────


class TestCreate:
    @pytest.mark.asyncio
    async def test_success(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]}]
        http = _mock_http(200, {"data": {"id": "555", "snapshot": {"totalBlocks": 1, "totalSets": 1}}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_create_strength_workout(date="2027-01-06", title="Day", blocks=blocks)
        assert r["workout_id"] == "555"
        assert r["total_sets"] == 1

    @pytest.mark.asyncio
    async def test_validation_blocks_before_network(self):
        # Unknown exercise → VALIDATION_ERROR, no client touched.
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "0", "sets": [{"Reps": "8"}]}]}]
        r = await tp_create_strength_workout(date="2027-01-06", title="x", blocks=blocks)
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_api_error_surfaces_server_validation(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]}]
        http = _mock_http(400, {"errors": {"blocks[0]": ["bad"]}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_create_strength_workout(date="2027-01-06", title="Day", blocks=blocks)
        assert r["error_code"] == "API_ERROR"
        assert "bad" in r["message"]

    @pytest.mark.asyncio
    async def test_auth_failure(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]}]
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client(athlete_id=None)
            r = await tp_create_strength_workout(date="2027-01-06", title="Day", blocks=blocks)
        assert r["error_code"] == "AUTH_INVALID"


class TestSummaryAndDelete:
    @pytest.mark.asyncio
    async def test_summary(self):
        http = _mock_http(200, {"data": {"complianceState": "NoCompletion", "totalSets": 6, "completedSets": 2}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_summary(workout_id="555")
        assert r["compliance_state"] == "NoCompletion"
        assert r["total_sets"] == 6 and r["completed_sets"] == 2

    @pytest.mark.asyncio
    async def test_delete(self):
        http = _mock_http(200, {"data": 555, "errors": {}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_delete_strength_workout(workout_id="555")
        assert r["deleted"] is True

    @pytest.mark.asyncio
    async def test_summary_not_found(self):
        http = _mock_http(404, {"message": "nope"})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_summary(workout_id="555")
        assert r["error_code"] == "NOT_FOUND"


# ── Detail projection helpers (pure) ─────────────────────────────────────────


class TestDetailHelpers:
    def test_min_conversion(self):
        assert _min(2400) == 40.0
        assert _min(2612) == 43.5
        assert _min(None) is None
        assert _min("bad") is None

    def test_fmt_set_splits_prescribed_executed(self):
        s = {
            "isComplete": True,
            "parameterValues": [
                {"parameter": "Reps", "prescribedValue": "10", "executedValue": "8"},
                {"parameter": "WeightKg", "prescribedValue": "24", "executedValue": None},
            ],
        }
        out = _fmt_set(s)
        assert out["prescribed"] == {"Reps": "10", "WeightKg": "24"}
        assert out["executed"] == {"Reps": "8"}  # None executed value dropped
        assert out["complete"] is True

    def test_fmt_workout_detail_shape(self):
        data = {
            "id": "22398584",
            "prescribedDate": "2026-07-20",
            "title": "Supersets",
            "workoutType": "StructuredStrength",
            "instructions": None,
            "prescribedDurationInSeconds": 2400,
            "executedDurationInSeconds": 2612,
            "complianceState": "Compliant",
            "compliancePercent": 100.0,
            "rpe": 4,
            "feel": 5,
            "snapshot": {"totalSets": 30, "completedSets": 30},
            "blocks": [
                {
                    "blockType": "Superset",
                    "title": "Superset 1",
                    "coachNotes": None,
                    "compliancePercent": 100.0,
                    "prescriptions": [
                        {
                            "exercise": {"title": "Goblet Squat", "videoUrl": "http://v"},
                            "coachNotes": "go deep",
                            "compliancePercent": 100.0,
                            "sets": [
                                {"isComplete": True, "parameterValues": [
                                    {"parameter": "Reps", "prescribedValue": "10", "executedValue": "10"},
                                    {"parameter": "WeightLb", "prescribedValue": "45", "executedValue": "45"},
                                ]},
                            ],
                        }
                    ],
                }
            ],
        }
        out = _fmt_workout_detail(data)
        assert out["workout_id"] == "22398584"
        assert out["prescribed_duration_min"] == 40.0
        assert out["executed_duration_min"] == 43.5
        assert out["rpe"] == 4 and out["feel"] == 5
        assert out["total_sets"] == 30 and out["completed_sets"] == 30
        block = out["blocks"][0]
        assert block["type"] == "Superset"
        ex = block["exercises"][0]
        assert ex["exercise"] == "Goblet Squat"
        assert ex["video_url"] == "http://v"
        assert ex["sets"][0]["prescribed"] == {"Reps": "10", "WeightLb": "45"}


class TestListAndDetail:
    @pytest.mark.asyncio
    async def test_list_success(self):
        # Endpoint returns a bare JSON array.
        items = [
            {"id": "2", "prescribedDate": "2026-07-20", "title": "B", "workoutType": "StructuredStrength",
             "prescribedDurationInSeconds": 2400, "complianceState": "Compliant", "compliancePercent": 100.0,
             "totalSets": 30, "completedSets": 30,
             "sequenceSummary": [{"title": "Warm Up"}, {"title": "Pull Up"}]},
            {"id": "1", "prescribedDate": "2026-07-13", "title": "A", "workoutType": "StructuredStrength",
             "prescribedDurationInSeconds": 2100, "complianceState": "Compliant", "compliancePercent": 100.0,
             "totalSets": 20, "completedSets": 20, "sequenceSummary": []},
        ]
        http = _mock_http(200, items)
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workouts(start_date="2026-07-01", end_date="2026-07-22")
        assert r["count"] == 2
        # Sorted ascending by date regardless of API order.
        assert [w["date"] for w in r["workouts"]] == ["2026-07-13", "2026-07-20"]
        assert r["workouts"][1]["exercises"] == ["Warm Up", "Pull Up"]
        assert r["workouts"][1]["prescribed_duration_min"] == 40.0

    @pytest.mark.asyncio
    async def test_list_requires_dates(self):
        r = await tp_get_strength_workouts(start_date="", end_date="2026-07-22")
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_list_auth_failure(self):
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client(athlete_id=None)
            r = await tp_get_strength_workouts(start_date="2026-07-01", end_date="2026-07-22")
        assert r["error_code"] == "AUTH_INVALID"

    @pytest.mark.asyncio
    async def test_list_expired_session(self):
        http = _mock_http(401, {})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workouts(start_date="2026-07-01", end_date="2026-07-22")
        assert r["error_code"] == "AUTH_EXPIRED"

    @pytest.mark.asyncio
    async def test_detail_success(self):
        data = {"id": "22398584", "prescribedDate": "2026-07-20", "title": "Supersets",
                "workoutType": "StructuredStrength", "snapshot": {"totalSets": 30, "completedSets": 30},
                "blocks": []}
        http = _mock_http(200, {"data": data, "errors": {}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workout(workout_id="22398584")
        assert r["workout_id"] == "22398584"
        assert r["blocks"] == []

    @pytest.mark.asyncio
    async def test_detail_not_found(self):
        http = _mock_http(404, {"message": "nope"})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workout(workout_id="999")
        assert r["error_code"] == "NOT_FOUND"

    @pytest.mark.asyncio
    async def test_detail_auth_failure(self):
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client(athlete_id=None)
            r = await tp_get_strength_workout(workout_id="1")
        assert r["error_code"] == "AUTH_INVALID"

    @pytest.mark.asyncio
    async def test_detail_empty_data_is_not_found(self):
        http = _mock_http(200, {"data": None, "errors": {}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workout(workout_id="999")
        assert r["error_code"] == "NOT_FOUND"


# ── Update (in-place upsert) ─────────────────────────────────────────────────


def _garmin_doc():
    """A device-synced workout as the live API returns it: telemetry, no blocks.

    Mirrors the real shape observed on a Garmin-synced session — the case the
    update tool exists for.
    """
    return {
        "id": "24373159",
        "calendarId": TEST_ATHLETE_ID,
        "workoutType": "StructuredStrength",
        "title": "Strength",
        "prescribedDate": "2026-08-02",
        "instructions": None,
        "blocks": [],
        "snapshot": {"totalBlocks": 0, "completedBlocks": 0, "totalSets": 0,
                     "completedSets": 0, "totalPrescriptions": 0,
                     "completedPrescriptions": 0},
        "completedTss": 27.0,
        "completedTssSource": "HeartRateTss",
        "completedIntensityFactor": 0.53,
        "completionSource": "DeviceFile",
        "executedDurationInSeconds": 3144,
        "startDateTime": "2026-08-02T18:48:10",
        "completedDateTime": "2026-08-02T19:40:34",
        "files": [{"fileName": "garmin.FIT.gz", "isGarmin": True}],
    }


def _mock_get_then_post(doc, post_status=200, post_json=None):
    """Mock the GET detail → POST save sequence, capturing the posted body."""
    get_resp = MagicMock()
    get_resp.status_code = 200
    get_resp.json.return_value = {"data": doc}
    get_resp.text = "{}"

    post_resp = MagicMock()
    post_resp.status_code = post_status
    post_resp.json.return_value = post_json if post_json is not None else {
        "data": {"id": doc["id"], "snapshot": {"totalBlocks": 1, "totalSets": 2,
                                               "completedSets": 0}}}
    post_resp.text = "{}"

    http = AsyncMock()
    http.get.return_value = get_resp
    http.post.return_value = post_resp
    return http


def _posted(http):
    return http.post.call_args.kwargs["json"]


_BLOCKS = [{"type": "SingleExercise", "title": "Chest",
            "exercises": [{"id": "1", "sets": [{"Reps": "10", "WeightKg": "40"},
                                               {"Reps": "10", "WeightKg": "40"}]}]}]


class TestUpdateStrength:
    async def _run(self, http, **kwargs):
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                return await tp_update_strength_workout(**kwargs)

    @pytest.mark.asyncio
    async def test_replace_blocks_keeps_id(self):
        http = _mock_get_then_post(_garmin_doc())
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        assert r["workout_id"] == "24373159"
        assert "warning" not in r
        body = _posted(http)
        assert body["id"] == "24373159"
        assert len(body["blocks"]) == 1
        assert body["snapshot"]["totalSets"] == 2

    @pytest.mark.asyncio
    async def test_preserves_garmin_telemetry(self):
        """The whole point: an update must not strip device-derived data."""
        http = _mock_get_then_post(_garmin_doc())
        await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        body = _posted(http)
        assert body["completedTss"] == 27.0
        assert body["completedTssSource"] == "HeartRateTss"
        assert body["completedIntensityFactor"] == 0.53
        assert body["completionSource"] == "DeviceFile"
        assert body["executedDurationInSeconds"] == 3144
        assert body["files"] == [{"fileName": "garmin.FIT.gz", "isGarmin": True}]
        # Required-by-server fields the 400 probe identified must be present.
        assert body["calendarId"] == TEST_ATHLETE_ID
        assert body["workoutType"] == "StructuredStrength"
        assert body["prescribedDate"] == "2026-08-02"

    @pytest.mark.asyncio
    async def test_append_adds_to_existing(self):
        doc = _garmin_doc()
        doc["blocks"] = [{"id": "existing", "blockType": "WarmUp", "prescriptions": []}]
        http = _mock_get_then_post(doc)
        await self._run(http, workout_id="24373159", blocks=_BLOCKS, mode="append")
        body = _posted(http)
        assert len(body["blocks"]) == 2
        assert body["blocks"][0]["id"] == "existing"

    @pytest.mark.asyncio
    async def test_mark_complete_mirrors_executed_values(self):
        http = _mock_get_then_post(_garmin_doc())
        await self._run(http, workout_id="24373159", blocks=_BLOCKS, mark_complete=True)
        body = _posted(http)
        assert body["snapshot"]["completedSets"] == 2
        assert body["snapshot"]["completedBlocks"] == 1
        for blk in body["blocks"]:
            assert blk["isComplete"] is True
            for p in blk["prescriptions"]:
                for s in p["sets"]:
                    assert s["isComplete"] is True
                    for pv in s["parameterValues"]:
                        assert pv["executedValue"] == pv["prescribedValue"]

    @pytest.mark.asyncio
    async def test_mark_complete_does_not_overwrite_existing_executed(self):
        doc = _garmin_doc()
        doc["blocks"] = [{
            "id": "b", "blockType": "SingleExercise",
            "prescriptions": [{"id": "p", "sets": [{
                "id": "s",
                "parameterValues": [{"parameter": "Reps", "prescribedValue": "10",
                                     "executedValue": "7"}],
            }]}],
        }]
        http = _mock_get_then_post(doc)
        await self._run(http, workout_id="24373159", mark_complete=True)
        pv = _posted(http)["blocks"][0]["prescriptions"][0]["sets"][0]["parameterValues"][0]
        assert pv["executedValue"] == "7"

    @pytest.mark.asyncio
    async def test_dry_run_writes_nothing(self):
        http = _mock_get_then_post(_garmin_doc())
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS, dry_run=True)
        assert r["dry_run"] is True
        assert r["sets_before"] == 0
        assert r["sets_after"] == 2
        http.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_duplicate_id_warns(self):
        http = _mock_get_then_post(
            _garmin_doc(), post_json={"data": {"id": "99999", "snapshot": {}}})
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        assert "warning" in r
        assert "99999" in r["warning"]

    @pytest.mark.asyncio
    async def test_title_and_instructions_only(self):
        http = _mock_get_then_post(_garmin_doc())
        r = await self._run(http, workout_id="24373159", title="Push Day",
                            instructions="easy")
        body = _posted(http)
        assert body["title"] == "Push Day"
        assert body["instructions"] == "easy"
        assert body["blocks"] == []          # structure untouched
        assert set(r["changed"]) == {"title", "instructions"}

    @pytest.mark.asyncio
    async def test_nothing_to_update_rejected(self):
        r = await tp_update_strength_workout(workout_id="1")
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_bad_mode_rejected(self):
        r = await tp_update_strength_workout(workout_id="1", blocks=_BLOCKS, mode="merge")
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_invalid_blocks_rejected_before_network(self):
        bad = [{"type": "SingleExercise", "exercises": [{"id": "0", "sets": [{"Reps": "8"}]}]}]
        r = await tp_update_strength_workout(workout_id="1", blocks=bad)
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_missing_workout_is_not_found(self):
        resp = MagicMock()
        resp.status_code = 404
        resp.json.return_value = {}
        resp.text = "{}"
        http = AsyncMock()
        http.get.return_value = resp
        r = await self._run(http, workout_id="404404", blocks=_BLOCKS)
        assert r["error_code"] == "NOT_FOUND"
        http.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_server_rejection_surfaces_field_errors(self):
        http = _mock_get_then_post(_garmin_doc(), post_status=400,
                                   post_json={"errors": {"blocks[0]": ["bad"]}})
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        assert r["error_code"] == "API_ERROR"
        assert "bad" in r["message"]


def _completed_workout_with_prescription():
    doc = _garmin_doc()
    doc["blocks"] = _build_payload(TEST_ATHLETE_ID, "2026-08-02", "Strength", _BLOCKS, None)["blocks"]
    block = doc["blocks"][0]
    prescription = block["prescriptions"][0]
    planned_set = prescription["sets"][0]
    planned_set["isComplete"] = True
    planned_set["parameterValues"][0]["executedValue"] = "9"
    edit = {"block_id": block["id"], "prescription_id": prescription["id"],
            "set_id": planned_set["id"], "parameter": "Reps", "value": 12}
    return doc, edit


class TestPrescriptionEdits:
    _run = TestUpdateStrength._run

    async def test_updates_only_prescription_and_verifies_history(self):
        doc, edit = _completed_workout_with_prescription()
        expected = deepcopy(doc)
        expected["blocks"][0]["prescriptions"][0]["sets"][0]["parameterValues"][0]["prescribedValue"] = "12"
        http = _mock_get_then_post(doc)
        persisted = MagicMock(status_code=200)
        persisted.json.return_value = {"data": expected}
        http.get.side_effect = [http.get.return_value, persisted]
        result = await self._run(http, workout_id=doc["id"], prescription_edits=[edit])
        assert result["readback_verified"]
        assert _posted(http) == expected
        assert http.get.await_count == 2

    async def test_readback_mismatch_is_reported(self):
        doc, edit = _completed_workout_with_prescription()
        http = _mock_get_then_post(doc)
        persisted = MagicMock(status_code=200)
        persisted.json.return_value = {"data": deepcopy(doc)}
        http.get.side_effect = [http.get.return_value, persisted]
        result = await self._run(http, workout_id=doc["id"], prescription_edits=[edit])
        assert result["error_code"] == "READBACK_FAILED"
        assert http.post.await_count == 1

    async def test_dry_run_and_invalid_batch_do_not_write(self):
        doc, edit = _completed_workout_with_prescription()
        original = deepcopy(doc)
        http = _mock_get_then_post(doc)
        result = await self._run(http, workout_id=doc["id"], prescription_edits=[
            edit, dict(edit, set_id="missing"),
        ])
        assert result["error_code"] == "VALIDATION_ERROR"
        assert doc == original
        result = await self._run(http, workout_id=doc["id"], prescription_edits=[edit], dry_run=True)
        assert result["dry_run"]
        http.post.assert_not_awaited()



class TestNativeLifecycle:
    _run = TestUpdateStrength._run

    async def test_duration_reconciles_timeout_without_losing_device_data(self):
        doc, _ = _completed_workout_with_prescription()
        doc.update(isHidden=False, prescribedDurationInSeconds=1800)
        expected = {**deepcopy(doc), "prescribedDurationInSeconds": 1920}
        http = _mock_get_then_post(doc)
        http.post.side_effect = httpx.ReadTimeout("response lost")
        http.get.side_effect = [http.get.return_value, _mock_http(200, {"data": expected}).get.return_value]
        result = await self._run(
            http, workout_id=doc["id"], strength_duration_seconds=1920,
        )
        assert result["readback_verified"]
        assert _posted(http) == expected
        assert _posted(http)["files"] == doc["files"]
        assert http.post.await_count == 1

    async def test_duration_update_rejects_protected_drift(self):
        doc, _ = _completed_workout_with_prescription()
        expected = {**deepcopy(doc), "prescribedDurationInSeconds": 1920, "files": []}
        http = _mock_get_then_post(doc)
        http.get.side_effect = [http.get.return_value, _mock_http(200, {"data": expected}).get.return_value]
        result = await self._run(http, workout_id=doc["id"], strength_duration_seconds=1920)
        assert result["error_code"] == "READBACK_FAILED"
        assert result["changed_fields"] == ["files"]

    async def test_week_visibility_preflights_every_detail_and_writes_only_the_changed_native_item(self):
        first = {"workoutType": "StructuredStrength", "id": "24373159", "calendarId": TEST_ATHLETE_ID,
                 "isHidden": False, "prescribedDate": "2026-08-03"}
        second = {**first, "id": "24373160", "isHidden": True, "prescribedDate": "2026-08-09"}
        other = {**first, "id": "24373161", "workoutType": "StructuredBike"}
        http = _mock_get_then_post(first)
        http.get.side_effect = [
            _mock_http(200, [first, other, second]).get.return_value,
            _mock_http(200, {"data": first}).get.return_value,
            _mock_http(200, {"data": second}).get.return_value,
            _mock_http(200, {"data": first}).get.return_value,
            _mock_http(200, {"data": {**first, "isHidden": True}}).get.return_value,
        ]
        result = await self._run(http, start_date="2026-08-03", end_date="2026-08-09", is_hidden=True)
        assert result["readback_verified"]
        assert result["matching"] == 2
        assert _posted(http) == {**first, "isHidden": True}
        assert http.post.await_count == 1

    async def test_batch_wrong_calendar_never_partially_writes(self):
        doc = {"workoutType": "StructuredStrength", "id": "24373159", "calendarId": TEST_ATHLETE_ID,
               "isHidden": False, "prescribedDate": "2026-08-03"}
        other = {**doc, "id": "24373160", "calendarId": 999}
        http = _mock_get_then_post(doc)
        http.get.side_effect = [http.get.return_value, _mock_http(200, {"data": other}).get.return_value]
        result = await self._run(http, workout_ids=[doc["id"], other["id"]], is_hidden=True)
        assert result["error_code"] == "PROTECTED_RESOURCE"
        http.post.assert_not_awaited()

    async def test_private_plan_moves_in_place_with_relative_day_and_duration(self):
        doc = {"workoutType": "StructuredStrength", "id": "110", "calendarId": 77,
               "prescribedDate": "2026-08-03", "prescribedStartTime": "2026-08-03T08:30:00",
               "prescribedDurationInSeconds": 1800, "title": "LAB", "blocks": []}
        expected = {**doc, "prescribedDate": "2026-08-11", "prescribedStartTime": "2026-08-11T08:30:00",
                    "prescribedDurationInSeconds": 1920}
        http = _mock_get_then_post(doc)
        http.get.side_effect = [http.get.return_value, _mock_http(200, {"data": expected}).get.return_value]
        with patch("tp_mcp.tools.strength._private_strength_plan", return_value={
            "planPersonId": 77, "startDate": "2026-08-05",
        }):
            result = await self._run(
                http, workout_id=doc["id"], plan_id=23, move_to_week=2, move_to_weekday=1,
                strength_duration_seconds=1920,
            )
        assert result["readback_verified"]
        assert _posted(http) == expected
        assert http.post.await_args.args[0].endswith("/plans/23/workouts/save")

    @pytest.mark.parametrize("plan_id,mode,drift", [
        (None, "replace", None),
        (23, "replace", None),
        (None, "append", None),
        (23, "replace", "reps"),
        (None, "replace", "video"),
        (None, "replace", "missing_video"),
        (None, "replace", "calculated_as_complete"),
        (None, "append", "existing"),
    ])
    async def test_new_block_readback_accepts_provider_enrichment_only(self, plan_id, mode, drift):
        calendar_id = 77 if plan_id else TEST_ATHLETE_ID
        doc = {"workoutType": "StructuredStrength", "id": "110", "calendarId": calendar_id,
               "prescribedDate": "2026-08-03", "prescribedDurationInSeconds": 300,
               "blocks": [{"id": "existing", "title": "Keep me", "prescriptions": []}]}
        catalogue = {"144": {"id": "144", "title": "Goblet Squat", "videoUrl": "https://youtu.be/xQrRzGYsiyo"}}
        http = _mock_get_then_post(doc)

        async def readback(*args, **kwargs):
            if http.get.await_count == 1:
                return _mock_http(200, {"data": deepcopy(doc)}).get.return_value
            actual = deepcopy(_posted(http))
            block = actual["blocks"][-1]
            block.update(id="native-block-id", title="Goblet Squat", isComplete=False)
            rx = block["prescriptions"][0]
            rx.update(id="native-rx-id", setSummaryTemplate="{Reps} reps")
            rx["parameters"][0].update(id="native-column-id", title="Reps")
            rx["sets"][0].update(id="native-set-id", isComplete=False)
            rx["exercise"].update(videoUrl=catalogue["144"]["videoUrl"], ownerId=2000301)
            if drift == "reps":
                rx["sets"][0]["parameterValues"][0]["prescribedValue"] = "9"
            elif drift == "video":
                rx["exercise"]["videoUrl"] = "https://youtu.be/other"
            elif drift == "missing_video":
                del rx["exercise"]["videoUrl"]
            elif drift == "calculated_as_complete":
                rx["sets"][0]["isComplete"] = True
            elif drift == "existing":
                actual["blocks"][0]["title"] = "Changed unexpectedly"
            return _mock_http(200, {"data": actual}).get.return_value

        http.get.side_effect = readback
        with (
            patch("tp_mcp.tools.strength._private_strength_plan", return_value={"planPersonId": 77}),
            patch("tp_mcp.tools.strength._resolve_block_exercises", return_value=catalogue),
        ):
            result = await self._run(
                http, workout_id=doc["id"], plan_id=plan_id, mode=mode, strength_duration_seconds=390,
                blocks=[{"exercises": [{"id": "144", "sets": [{"Reps": 6}, {"Reps": 8}]}]}],
            )
        if drift is None:
            assert result["readback_verified"] is True
        else:
            assert result["error_code"] == "READBACK_FAILED"
            assert result["changed_fields"] == ["blocks"]
        assert http.post.await_count == 1
        assert http.get.await_count == 2

    async def test_planned_prescription_requires_duration(self):
        history, edit = _completed_workout_with_prescription()
        doc = {key: value for key, value in history.items()
               if key not in {"completionSource", "completedDateTime", "executedDurationInSeconds", "files"}}
        http = _mock_get_then_post(doc)
        result = await self._run(http, workout_id=doc["id"], prescription_edits=[edit])
        assert result["error_code"] == "DURATION_REQUIRED"
        http.post.assert_not_awaited()

async def test_plan_lab_probe_checks_native_slot_before_writing():
    sample = _build_payload(6678164, "2027-08-04", "Sample", [
        {"exercises": [{"id": "144", "sets": [{"Reps": 7}]}]},
    ], None)
    sample["id"] = "33903234"
    sample["blocks"][0]["prescriptions"][0]["exercise"]["title"] = "Goblet Squat"
    http = AsyncMock()
    http.get.side_effect = [
        MagicMock(status_code=200, json=lambda: {"data": sample}),
        MagicMock(status_code=200, json=lambda: {"data": []}),
    ]
    with patch("tp_mcp.tools.strength.TPClient") as factory:
        client = _mock_tp_client()
        client._get_user_data = AsyncMock(return_value={"personId": 2116886})
        client.get = AsyncMock(return_value=APIResponse(success=True, data={
            "planId": 684543, "planPersonId": 6678164, "isPublic": False,
            "title": "[MCP TEST] TP Native Strength Plan Route 2026-10-09",
            "startDate": "2026-10-07", "workoutCount": 6,
        }))
        factory.return_value.__aenter__.return_value = client
        with patch("tp_mcp.tools.strength.httpx.AsyncClient") as transport:
            transport.return_value.__aenter__.return_value = http
            result = await tp_create_strength_plan_lab_probe()
    assert result["source_calendar_matches_plan"]
    assert http.get.await_args.args[0].endswith("/plans/684543/workouts/2027-08-05/2027-08-06")
    http.post.assert_not_awaited()


async def test_live_catalogue_searches_custom_alias_and_reads_native_detail():
    index = {"data": {"exercises": [
        {"exerciseId": "144", "title": "Goblet Squat", "canEdit": False},
        {"exerciseId": "custom-7", "title": "Foot doming", "canEdit": True,
         "searchAttributes": {"alternateTitles": ["Short foot"], "primaryMuscleGroups": ["Calves"]}},
    ]}}
    detail = {"id": "custom-7", "title": "Foot doming", "canEdit": True,
              "instructions": "Keep the toes relaxed.", "parameters": [{"parameter": "Duration"}]}
    http = AsyncMock()
    http.get.side_effect = [
        MagicMock(status_code=200, json=lambda: index),
        MagicMock(status_code=200, json=lambda: {"data": detail}),
    ]
    with patch("tp_mcp.tools.strength.TPClient") as factory, patch(
        "tp_mcp.tools.strength.httpx.AsyncClient"
    ) as transport:
        factory.return_value.__aenter__.return_value = _mock_tp_client()
        transport.return_value.__aenter__.return_value = http
        found = await tp_search_exercises("short foot", scope="custom")
        exact = await tp_search_exercises("", exercise_id="custom-7")
    assert [(row["id"], row["custom"]) for row in found["exercises"]] == [("custom-7", True)]
    assert exact["exercise"] == detail
    assert http.get.await_args_list[-1].args[0].endswith("/exercises/custom-7")


async def test_create_uses_authoritative_custom_exercise_once_and_keeps_video_gate():
    exercise = {"id": "custom-7", "title": "Foot doming", "canEdit": True,
                "videoUrl": "https://youtu.be/xQrRzGYsiyo"}
    http = _mock_http(200, {"data": {"id": "sample"}})
    http.get.return_value.json.return_value = {"data": exercise}
    http.post.return_value = MagicMock(status_code=200, json=lambda: {"data": {"id": "sample"}})
    blocks = [{"exercises": [{"id": "custom-7", "sets": [{"Duration": 15}, {"Duration": 15}]}]}]
    with patch("tp_mcp.tools.strength.TPClient") as factory, patch(
        "tp_mcp.tools.strength.httpx.AsyncClient"
    ) as transport:
        factory.return_value.__aenter__.return_value = _mock_tp_client()
        transport.return_value.__aenter__.return_value = http
        result = await tp_create_strength_workout("2027-01-06", "LAB", blocks)
        assert result["workout_id"] == "sample"
        assert http.get.await_count == 1
        assert http.post.await_args.kwargs["json"]["blocks"][0]["prescriptions"][0]["exercise"]["id"] == "custom-7"
        exercise["videoUrl"] = None
        blocked = await tp_create_strength_workout("2027-01-06", "LAB", blocks)
    assert blocked["error_code"] == "EXERCISE_MEDIA_NOT_READY"
    assert http.post.await_count == 1


async def test_custom_save_checks_aliases_before_requesting_provider_identity():
    index = {"data": {"exercises": [{"exerciseId": "144", "title": "Goblet Squat",
             "searchAttributes": {"alternateTitles": ["Squat avec haltère"]}}]}}
    http = _mock_http(200, index)
    with patch("tp_mcp.tools.strength.TPClient") as factory, patch(
        "tp_mcp.tools.strength.httpx.AsyncClient"
    ) as transport:
        factory.return_value.__aenter__.return_value = _mock_tp_client()
        transport.return_value.__aenter__.return_value = http
        blocked = await tp_save_custom_exercise(
            {"title": "Squat con manubrio"}, equivalent_names=["Squat avec haltere"], dry_run=False,
        )
    assert blocked["exercise_id"] == "144"
    assert blocked["error_code"] == "EXERCISE_ALREADY_EXISTS"
    http.post.assert_not_awaited()
    http.put.assert_not_awaited()

async def test_custom_save_creates_and_edits_using_same_provider_save():
    index = {"data": {"exercises": [{"exerciseId": "144", "title": "Goblet Squat"}]}}
    exercise = {"id": "custom-7", "title": "LAB foot doming", "canEdit": True}
    edited = dict(exercise, instructions="Keep toes relaxed.")
    http = AsyncMock()
    http.get.side_effect = [
        MagicMock(status_code=200, json=lambda: index),
        MagicMock(status_code=200, json=lambda: {"data": exercise}),
        MagicMock(status_code=200, json=lambda: {"data": {"exercises": [
            {"exerciseId": "custom-7", "title": exercise["title"], "canEdit": True},
        ]}}),
        MagicMock(status_code=200, json=lambda: {"data": exercise}),
        MagicMock(status_code=200, json=lambda: {"data": edited}),
    ]
    http.post.return_value = MagicMock(is_success=True, json=lambda: {"data": {"id": "custom-7", "canEdit": True}})
    http.put.return_value = MagicMock(is_success=True)
    with patch("tp_mcp.tools.strength.TPClient") as factory, patch(
        "tp_mcp.tools.strength.httpx.AsyncClient"
    ) as transport:
        factory.return_value.__aenter__.return_value = _mock_tp_client()
        transport.return_value.__aenter__.return_value = http
        created = await tp_save_custom_exercise({"title": exercise["title"]}, dry_run=False)
        updated = await tp_save_custom_exercise(
            {"instructions": edited["instructions"]}, exercise_id="custom-7", dry_run=False,
        )
    assert created == {"verified": True, "exercise": exercise}
    assert updated == {"verified": True, "exercise": edited}
    assert http.post.await_count == 1
    assert [call.kwargs["json"] for call in http.put.await_args_list] == [exercise, edited]
