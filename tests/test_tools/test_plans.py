"""Tests for training-plan tools (list/get/workouts/apply)."""

from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.http import APIResponse, ErrorCode
from tp_mcp.tools.plans import (
    tp_add_training_plan_library_workout,
    tp_add_training_plan_note,
    tp_apply_training_plan,
    tp_create_training_plan,
    tp_delete_training_plan_other,
    tp_get_training_plan,
    tp_get_training_plan_notes,
    tp_get_training_plan_workouts,
    tp_list_training_plans,
)

_DETAIL = {
    "planId": 163992, "title": "Plan 10k  ", "weekCount": 2, "dayCount": 14,
    "workoutCount": 3, "description": "desc", "startDate": "2018-12-17T00:00:00",
    "trainingDurationByWeek": [2.0, 3.0], "trainingDistanceByWeek": [10000.0, 20000.0],
    "plannedWorkoutTypeDurations": [
        {"workoutTypeId": 3, "duration": 5.0, "distance": 40000.0},
        {"workoutTypeId": 7, "duration": 0.0, "distance": 0.0},
    ],
}
# day 1 = period annotation (type 100, skipped on apply), day 2 = structured run,
# day 3 = day off.
_WORKOUTS = [
    {"workoutDay": "2018-12-17T00:00:00", "workoutTypeValueId": 100, "title": "Период: базовый"},
    {"workoutDay": "2018-12-18T00:00:00", "workoutTypeValueId": 3, "title": "Run",
     "description": "easy", "totalTimePlanned": 0.5, "tssPlanned": 26.0,
     "structure": {"structure": [{"x": 1}], "primaryLengthMetric": "duration"}},
    {"workoutDay": "2018-12-19T00:00:00", "workoutTypeValueId": 7, "title": "Выходной"},
]


def _client_with(get_side_effect, post=None, post_side_effect=None, athlete_id=123):
    inst = AsyncMock()
    inst.ensure_athlete_id = AsyncMock(return_value=athlete_id)
    inst.get = AsyncMock(side_effect=get_side_effect)
    if post_side_effect is not None:
        inst.post = AsyncMock(side_effect=post_side_effect)
    else:
        inst.post = AsyncMock(return_value=post or APIResponse(success=True, data={"workoutId": 1}))
    return inst


def _patch(inst):
    p = patch("tp_mcp.tools.plans.TPClient")
    m = p.start()
    m.return_value.__aenter__.return_value = inst
    return p


@pytest.mark.asyncio
async def test_list_slims_records():
    resp = APIResponse(success=True, data=[{
        "planId": 163992, "title": "Plan 10k", "weekCount": 16, "workoutCount": 139,
        "planCategory": 2, "price": 10.0, "isPublic": True, "eventDate": None,
        "trainingDurationByWeek": [2.0, 3.0],
    }])
    inst = _client_with(lambda ep, **k: resp)
    p = _patch(inst)
    try:
        r = await tp_list_training_plans()
    finally:
        p.stop()
    assert r["count"] == 1
    plan = r["plans"][0]
    assert plan["plan_id"] == 163992 and plan["weeks"] == 16 and plan["workouts"] == 139
    assert plan["total_hours"] == 5.0 and plan["price"] == 10.0


@pytest.mark.asyncio
async def test_get_summary_maps_sport_and_weeks():
    inst = _client_with(lambda ep, **k: APIResponse(success=True, data=_DETAIL))
    p = _patch(inst)
    try:
        r = await tp_get_training_plan(163992)
    finally:
        p.stop()
    assert r["title"] == "Plan 10k" and r["weeks"] == 2 and r["day_count"] == 14
    assert r["duration_by_week_h"] == [2.0, 3.0]
    assert r["distance_by_week_km"] == [10.0, 20.0]
    assert {"sport": "Run", "hours": 5.0, "km": 40.0} in r["by_sport"]
    # zero-duration sport (DayOff) is dropped from the breakdown
    assert all(s["sport"] != "DayOff" for s in r["by_sport"])


def _get_router(ep, **k):
    if ep.endswith("/workouts/2018-12-17/2018-12-31"):
        return APIResponse(success=True, data=_WORKOUTS)
    if "/workouts/" in ep:
        return APIResponse(success=True, data=_WORKOUTS)
    return APIResponse(success=True, data=_DETAIL)


@pytest.mark.parametrize(("reported_count", "expected_match"), [(5, True), (9, False)])
async def test_native_strength_inventory_for_arbitrary_plan(reported_count, expected_match):
    plan = {**_DETAIL, "startDate": "2018-12-19", "planPersonId": 857321, "workoutCount": reported_count}
    client = _client_with(lambda ep, **_: APIResponse(
        success=True, data=_WORKOUTS if "/workouts/" in ep else plan,
    ))
    with (
        patch("tp_mcp.tools.plans.TPClient") as factory,
        patch("tp_mcp.tools.plan_transfer_provider.httpx.AsyncClient", return_value=AsyncMock()),
        patch("tp_mcp.tools.plans.tp_get_training_plan_notes", return_value={"notes": [], "count": 0}),
        patch("tp_mcp.tools.plan_transfer_provider.TrainingPeaksTransferGateway._native",
              return_value=[
                  {"id": "201", "prescribedDate": "2018-12-24", "workoutType": "StructuredStrength"},
                  {"workoutId": "202", "prescribedDate": "2018-12-19", "workoutType": "StructuredStrength",
                   "calendarId": 857321, "title": "Squat", "prescribedDurationInSeconds": 1200},
              ]) as native,
    ):
        factory.return_value.__aenter__.return_value = client
        result = await tp_get_training_plan_workouts(163992, include_native_strength=True)
    native.assert_awaited_once_with("GET", "/rx/activity/v1/plans/163992/workouts/2018-12-17/2019-01-02")
    assert result["count"] == 3
    assert result["native_strength"] == {
        "status": "ok", "count": 2, "classic_count": 3, "observed_count": 5,
        "provider_count": reported_count, "count_matches": expected_match,
        "workouts": [
            {"workout_id": "202", "week": 1, "weekday": 2, "title": "Squat", "duration_seconds": 1200},
            {"workout_id": "201", "week": 2, "weekday": 0, "title": None, "duration_seconds": None},
        ],
    }
    client.post.assert_not_awaited()


async def test_native_strength_inventory_checks_detail_when_membership_row_omits_type():
    plan = {**_DETAIL, "planPersonId": 857321, "workoutCount": 4}
    client = _client_with(lambda ep, **_: APIResponse(
        success=True, data=_WORKOUTS if "/workouts/" in ep else plan,
    ))
    summary = {"id": "201", "prescribedDate": "2018-12-19"}
    detail = {**summary, "calendarId": 857321, "workoutType": "StructuredStrength"}
    with (
        patch("tp_mcp.tools.plans.TPClient") as factory,
        patch("tp_mcp.tools.plans.tp_get_training_plan_notes", return_value={"notes": [], "count": 0}),
        patch("tp_mcp.tools.plan_transfer_provider.httpx.AsyncClient", return_value=AsyncMock()),
        patch("tp_mcp.tools.plan_transfer_provider.TrainingPeaksTransferGateway._native",
              side_effect=[[summary], detail]) as native,
    ):
        factory.return_value.__aenter__.return_value = client
        result = await tp_get_training_plan_workouts(163992, include_native_strength=True)
    native.assert_awaited_with("GET", "/rx/activity/v1/workouts/201")
    assert result["native_strength"]["count_matches"] is True


async def test_native_strength_wrong_membership_preserves_classic_inventory():
    plan = {**_DETAIL, "planPersonId": 857321}
    client = _client_with(lambda ep, **_: APIResponse(
        success=True, data=_WORKOUTS if "/workouts/" in ep else plan,
    ))
    with (
        patch("tp_mcp.tools.plans.TPClient") as factory,
        patch("tp_mcp.tools.plan_transfer_provider.httpx.AsyncClient", return_value=AsyncMock()),
        patch("tp_mcp.tools.plans.tp_get_training_plan_notes", return_value={"notes": [], "count": 0}),
        patch("tp_mcp.tools.plan_transfer_provider.TrainingPeaksTransferGateway._native",
              return_value=[{"id": "201", "calendarId": 999, "prescribedDate": "2018-12-19",
                             "workoutType": "StructuredStrength"}]),
    ):
        factory.return_value.__aenter__.return_value = client
        result = await tp_get_training_plan_workouts(163992, include_native_strength=True)
    assert result["count"] == 3
    assert result["native_strength"] == {"status": "unavailable", "error_code": "STRENGTH_MEMBERSHIP_UNVERIFIED"}


@pytest.mark.asyncio
async def test_get_workouts_lays_out_by_week_day():
    inst = _client_with(_get_router)
    p = _patch(inst)
    try:
        r = await tp_get_training_plan_workouts(163992)
    finally:
        p.stop()
    assert r["count"] == 3
    run = next(w for w in r["workouts"] if w["sport"] == "Run")
    assert run["week"] == 1 and run["day"] == 2 and run["has_structure"] is True
    assert run["duration_min"] == 30 and run["tss"] == 26.0
    # period marker surfaces as "Other"
    assert any(w["sport"] == "Other" for w in r["workouts"])


@pytest.mark.asyncio
async def test_synthetic_apply_refuses_unapproved_plan_and_athlete():
    """The previously generic synthetic apply must be TEST-only in the POC."""
    inst = _client_with(_get_router, athlete_id=123)
    p = _patch(inst)
    try:
        result = await tp_apply_training_plan(163992, "2027-09-01")
    finally:
        p.stop()
    assert result["error_code"] == "PROTECTED_RESOURCE"
    inst.get.assert_not_called()
    inst.post.assert_not_called()


def _approved_pilot_workouts():
    return [
        {
            "workoutDay": "2027-06-21T00:00:00",
            "workoutTypeValueId": 1,
            "title": "[MCP TEST] Swim | Tecnica 1200 m - Builder",
            "totalTimePlanned": 0.5,
            "distancePlanned": 1200,
            "structure": {"primaryLengthMetric": "distance"},
        },
        {
            "workoutDay": "2027-06-22T00:00:00",
            "workoutTypeValueId": 2,
            "title": "[MCP TEST] Bike | 3x5' FTP controllato",
            "totalTimePlanned": 0.75,
            "structure": {"primaryLengthMetric": "duration"},
        },
        {
            "workoutDay": "2027-06-23T00:00:00",
            "workoutTypeValueId": 3,
            "title": "[MCP TEST] Run | Progressivo RPE 35'",
            "totalTimePlanned": 35 / 60,
            "description": "Progressivo RPE",
        },
    ]


def _pilot_route(path, **kwargs):
    if path.startswith("/fitness/v6/athletes/941614/workouts/"):
        return APIResponse(success=True, data=[])
    if path.startswith("/plans/v1/plans/684206/workouts/"):
        return APIResponse(success=True, data=_approved_pilot_workouts())
    if path == "/plans/v1/plans/684206":
        return APIResponse(success=True, data={
            "planId": 684206,
            "title": "[MCP TEST] Training Plan — Swim Bike Run",
            "startDate": "2027-06-21T00:00:00",
            "dayCount": 3, "weekCount": 1, "workoutCount": 3,
            "isPublic": False, "price": None,
        })
    raise AssertionError(f"Unexpected pilot endpoint: {path}")


@pytest.mark.asyncio
async def test_synthetic_apply_copies_only_three_pilot_workouts_to_test():
    inst = _client_with(_pilot_route, athlete_id=941614)
    p = _patch(inst)
    try:
        result = await tp_apply_training_plan(684206, "2027-06-21")
    finally:
        p.stop()
    assert result["success"] is True
    assert result["method"] == "synthetic"
    assert result["athlete_id"] == 941614
    assert result["created"] == 3
    assert result["failed"] == 0
    creates = [x.kwargs["json"] for x in inst.post.call_args_list]
    assert len(creates) == 3
    assert [x["workoutDay"] for x in creates] == [
        "2027-06-21T00:00:00",
        "2027-06-22T00:00:00",
        "2027-06-23T00:00:00",
    ]
    assert [x["athleteId"] for x in creates] == [941614] * 3
    assert all(x["title"].startswith("[MCP TEST]") for x in creates)
    assert all("structure" in x for x in creates[:2])
    assert "structure" not in creates[2]
    assert isinstance(creates[0]["structure"], str)


@pytest.mark.asyncio
async def test_synthetic_apply_refuses_occupied_test_sandbox():
    def occupied_route(path, **kwargs):
        if path.startswith("/fitness/v6/athletes/941614/workouts/"):
            return APIResponse(success=True, data=[{"workoutId": 9}])
        return _pilot_route(path, **kwargs)
    inst = _client_with(occupied_route, athlete_id=941614)
    p = _patch(inst)
    try:
        result = await tp_apply_training_plan(684206, "2027-06-21")
    finally:
        p.stop()
    assert result["error_code"] == "ALREADY_EXISTS"
    inst.post.assert_not_called()


@pytest.mark.asyncio
async def test_synthetic_apply_refuses_wrong_test_start_date():
    inst = _client_with(_pilot_route, athlete_id=941614)
    p = _patch(inst)
    try:
        result = await tp_apply_training_plan(684206, "2027-07-01")
    finally:
        p.stop()
    assert result["error_code"] == "PROTECTED_RESOURCE"
    inst.post.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_plan_id_validation():
    r = await tp_get_training_plan(0)
    assert r["isError"] is True and r["error_code"] == "VALIDATION_ERROR"



# Mock-only tests: do not contact TrainingPeaks and do not prove its
# undocumented Training Plan creation endpoint works in the live product.
_TEST_PLAN = {
    "planId": 91919, "title": "[MCP TEST] Integration Plan",
    "startDate": "2027-06-21T00:00:00", "dayCount": 7,
    "weekCount": 1, "isPublic": False, "price": None,
}


@pytest.mark.asyncio
async def test_create_private_test_plan_and_verify_readback():
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=[]),
        APIResponse(success=True, data=_TEST_PLAN),
    ])
    client.post = AsyncMock(return_value=APIResponse(
        success=True, data={"planId": 91919},
    ))
    p = _patch(client)
    try:
        result = await tp_create_training_plan(
            title="[MCP TEST] Integration Plan",
            start_date="2027-06-21", week_count=1,
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert result["verified"] is True
    assert client.post.call_args.args[0] == "/plans/v1/plans"
    payload = client.post.call_args.kwargs["json"]
    assert payload["isPublic"] is False
    assert payload["dayCount"] == 7


@pytest.mark.asyncio
async def test_duplicate_plan_refuses_creation():
    client = AsyncMock()
    client.get = AsyncMock(return_value=APIResponse(
        success=True, data=[_TEST_PLAN],
    ))
    client.post = AsyncMock()
    p = _patch(client)
    try:
        result = await tp_create_training_plan(
            title="[MCP TEST] Integration Plan", start_date="2027-06-21",
        )
    finally:
        p.stop()
    assert result["error_code"] == "ALREADY_EXISTS"
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_plan_create_rejects_non_test_title_before_api_call():
    with patch("tp_mcp.tools.plans.TPClient") as client:
        result = await tp_create_training_plan(
            title="IRONMAN Intermediate", start_date="2027-06-21",
        )
    assert result["error_code"] == "VALIDATION_ERROR"
    client.assert_not_called()


@pytest.mark.asyncio
async def test_add_library_workout_only_to_test_plan():
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_TEST_PLAN),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 14935065,
            "itemName": "[MCP TEST] Swim 1200",
        }]),
        APIResponse(success=True, data=[]),  # no existing same-day workout
    ])
    client.post = AsyncMock(return_value=APIResponse(success=True, data={}))
    p = _patch(client)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=91919, library_id="3890637", item_id="14935065",
            workout_date="2027-06-22",
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert result["readback_required"] is True
    assert client.post.call_args.args[0] == (
        "/plans/v1/plans/91919/commands/addworkoutfromlibraryitem"
    )
    assert client.post.call_args.kwargs["json"] == {
        "planId": 91919, "exerciseLibraryItemId": 14935065,
        "workoutDateTime": "2027-06-22",
    }


@pytest.mark.asyncio
async def test_add_workout_refuses_non_test_plan():
    client = AsyncMock()
    client.get = AsyncMock(return_value=APIResponse(
        success=True, data={**_TEST_PLAN, "title": "IRONMAN Intermediate"},
    ))
    client.post = AsyncMock()
    p = _patch(client)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=91919, library_id="3890637", item_id="14935065",
            workout_date="2027-06-22",
        )
    finally:
        p.stop()
    assert result["error_code"] == "PROTECTED_RESOURCE"
    client.post.assert_not_called()
    assert client.get.await_count == 1


@pytest.mark.asyncio
async def test_add_workout_refuses_out_of_range_date():
    client = AsyncMock()
    client.get = AsyncMock(return_value=APIResponse(
        success=True, data=_TEST_PLAN,
    ))
    client.post = AsyncMock()
    p = _patch(client)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=91919, library_id="3890637", item_id="14935065",
            workout_date="2027-07-01",
        )
    finally:
        p.stop()
    assert result["error_code"] == "VALIDATION_ERROR"
    client.post.assert_not_called()


def _owned_plan_note_client(notes, *, coach_id=2116886, owned=True):
    """Model the actual coach -> owned inventory -> plan -> notes protocol."""
    client = AsyncMock()
    client._get_user_data = AsyncMock(return_value={"personId": coach_id})

    async def get(path):
        if path == "/plans/v1/plans":
            return APIResponse(success=True, data=[_TEST_PLAN] if owned else [])
        if path == "/plans/v1/plans/91919":
            return APIResponse(success=True, data=_TEST_PLAN)
        if path.startswith("/plans/v1/plans/91919/calendarNote/"):
            return APIResponse(success=True, data=notes)
        raise AssertionError("Unexpected plan-note read: " + path)

    client.get = AsyncMock(side_effect=get)
    client.post = AsyncMock(return_value=APIResponse(success=True, data={}))
    return client


@pytest.mark.asyncio
async def test_plan_note_payload_and_protection():
    client = _owned_plan_note_client([])
    p = _patch(client)
    try:
        result = await tp_add_training_plan_note(
            plan_id=91919, note_date="2027-06-21",
            title="[MCP TEST] Instructions", description="Laboratory only",
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert client.post.call_args.args[0] == "/plans/v1/plans/91919/calendarNote"
    payload = client.post.call_args.kwargs["json"]
    assert payload["standardFormatDate"] == "Week 1, Monday"
    assert payload["attachments"] == []


@pytest.mark.asyncio
async def test_empty_test_plan_accepts_only_first_swim_as_bootstrap():
    """An empty plan with relative weeks may lack startDate/dayCount entirely.

    Permit exactly the preapproved pilot workout into the test plan. This does
    not assert the live provider will accept the command: a live readback is
    still mandatory.
    """
    empty = {
        "planId": 684206,
        "title": "[MCP TEST] Training Plan — Swim Bike Run",
        "startDate": None, "dayCount": None, "weekCount": 0,
        "workoutCount": None, "isPublic": False, "price": None,
    }
    inst = AsyncMock()
    inst.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=empty),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 14935065,
            "itemName": "[MCP TEST] Swim | Tecnica 1200 m - Builder",
        }]),
    ])
    inst.post = AsyncMock(return_value=APIResponse(success=True, data={}))
    p = _patch(inst)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=684206, library_id="3890637", item_id="14935065",
            workout_date="2027-06-21",
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert result["readback_required"] is True
    assert inst.post.call_count == 1
    assert inst.post.call_args.args[0] == (
        "/plans/v1/plans/684206/commands/addworkoutfromlibraryitem"
    )
    assert inst.post.call_args.kwargs["json"]["workoutDateTime"] == "2027-06-21"


@pytest.mark.asyncio
async def test_empty_test_plan_rejects_other_workout_bootstraps():
    empty = {
        "planId": 684206,
        "title": "[MCP TEST] Training Plan — Swim Bike Run",
        "startDate": None, "dayCount": None, "weekCount": 0,
        "workoutCount": None, "isPublic": False, "price": None,
    }
    inst = AsyncMock()
    inst.get = AsyncMock(return_value=APIResponse(success=True, data=empty))
    inst.post = AsyncMock()
    p = _patch(inst)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=684206, library_id="3890637", item_id="14935073",
            workout_date="2027-06-21",
        )
    finally:
        p.stop()
    assert result["error_code"] == "VALIDATION_ERROR"
    inst.post.assert_not_called()


@pytest.mark.asyncio
async def test_bootstrap_disallowed_after_plan_has_workouts_without_date():
    empty = {
        "planId": 684206,
        "title": "[MCP TEST] Training Plan — Swim Bike Run",
        "startDate": None, "dayCount": None, "weekCount": 0,
        "workoutCount": 1, "isPublic": False, "price": None,
    }
    inst = AsyncMock()
    inst.get = AsyncMock(return_value=APIResponse(success=True, data=empty))
    inst.post = AsyncMock()
    p = _patch(inst)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=684206, library_id="3890637", item_id="14935065",
            workout_date="2027-06-21",
        )
    finally:
        p.stop()
    assert result["error_code"] == "VALIDATION_ERROR"
    inst.post.assert_not_called()



@pytest.mark.asyncio
async def test_test_plan_day_count_one_still_allows_full_first_week():
    """dayCount=1 after first workout is not the end of the named week."""
    plan = {
        **_TEST_PLAN, "weekCount": 1, "dayCount": 1, "workoutCount": 1,
    }
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=plan),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 14935073,
            "itemName": "[MCP TEST] Bike | 3x5' FTP controllato",
        }]),
        APIResponse(success=True, data=[{
            "workoutDay": "2027-06-21T00:00:00",
            "title": "[MCP TEST] Swim | Tecnica 1200 m - Builder",
        }]),
    ])
    client.post = AsyncMock(return_value=APIResponse(success=True, data={}))
    p = _patch(client)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=91919, library_id="3890637", item_id="14935073",
            workout_date="2027-06-22",
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert client.post.call_args.kwargs["json"]["workoutDateTime"] == "2027-06-22"


@pytest.mark.asyncio
async def test_duplicate_library_workout_is_blocked_before_post():
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data={
            **_TEST_PLAN, "weekCount": 1, "dayCount": 1, "workoutCount": 1,
        }),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 14935065,
            "itemName": "[MCP TEST] Swim 1200",
        }]),
        APIResponse(success=True, data=[{
            "workoutDay": "2027-06-21T00:00:00",
            "title": "[MCP TEST] Swim 1200",
        }]),
    ])
    client.post = AsyncMock()
    p = _patch(client)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=91919, library_id="3890637", item_id="14935065",
            workout_date="2027-06-21",
        )
    finally:
        p.stop()
    assert result["error_code"] == "ALREADY_EXISTS"
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_read_training_plan_notes_returns_relative_week_day():
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data={
            **_TEST_PLAN, "weekCount": 1, "dayCount": 1,
        }),
        APIResponse(success=True, data=[{
            "calendarNoteId": 99515,
            "title": "[MCP TEST] Plan note",
            "noteDate": "2027-06-24T00:00:00",
            "description": "Test instructions",
        }]),
    ])
    p = _patch(client)
    try:
        result = await tp_get_training_plan_notes(plan_id=91919)
    finally:
        p.stop()
    assert result["count"] == 1
    assert result["notes"][0]["day"] == 4
    assert result["notes"][0]["week"] == 1
    assert result["notes"][0]["note_id"] == 99515
    assert "/calendarNote/2027-06-21/2027-06-29" in client.get.call_args.args[0]


@pytest.mark.asyncio
async def test_read_training_plan_notes_is_read_only():
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_TEST_PLAN),
        APIResponse(success=True, data=[]),
    ])
    client.post = AsyncMock()
    p = _patch(client)
    try:
        result = await tp_get_training_plan_notes(plan_id=91919)
    finally:
        p.stop()
    assert result["count"] == 0
    client.post.assert_not_called()



@pytest.mark.asyncio
async def test_existing_workouts_reader_also_returns_native_plan_calendar_notes():
    """The established 88th-or-earlier MCP action also audits plan notes.

    This works even if the NEW tp_get_training_plan_notes tool is absent
    from the host's cached action list.
    """
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_TEST_PLAN),
        APIResponse(success=True, data=[{
            "workoutDay": "2027-06-21T00:00:00",
            "workoutTypeValueId": 1,
            "title": "[MCP TEST] Swim 1200 m",
            "totalTimePlanned": 0.5,
            "distancePlanned": 1200,
            "structure": {"primaryLengthMetric": "distance"},
        }]),
        APIResponse(success=True, data=_TEST_PLAN),
        APIResponse(success=True, data=[{
            "calendarNoteId": 99515,
            "title": "[MCP TEST] Instructions",
            "noteDate": "2027-06-24T00:00:00",
            "description": "Pilot plan instructions",
        }]),
    ])
    p = _patch(client)
    try:
        result = await tp_get_training_plan_workouts(91919)
    finally:
        p.stop()
    assert result["count"] == 1
    assert result["calendar_notes_status"] == "ok"
    assert result["calendar_notes_count"] == 1
    assert result["calendar_notes"][0]["title"] == "[MCP TEST] Instructions"
    assert result["calendar_notes"][0]["day"] == 4
    assert result["calendar_notes"][0]["week"] == 1
    assert "/calendarNote/2027-06-21/2027-06-29" in client.get.call_args.args[0]
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_workouts_reader_survives_a_notes_endpoint_failure():
    """Do not silently misreport zero notes when the notes endpoint fails."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_TEST_PLAN),
        APIResponse(success=True, data=[{
            "workoutDay": "2027-06-21T00:00:00",
            "workoutTypeValueId": 1,
            "title": "[MCP TEST] Swim 1200 m",
            "totalTimePlanned": 0.5,
        }]),
        APIResponse(success=True, data=_TEST_PLAN),
        APIResponse(success=False, message="Notes temporarily unavailable"),
    ])
    p = _patch(client)
    try:
        result = await tp_get_training_plan_workouts(91919)
    finally:
        p.stop()
    assert result["count"] == 1
    assert result["calendar_notes"] is None
    assert result["calendar_notes_status"] == "unavailable"
    assert result["calendar_notes_error"]["code"]


@pytest.mark.asyncio
async def test_plan_note_duplicate_is_detected_before_post():
    client = _owned_plan_note_client([{
        "calendarNoteId": 99515, "title": "[MCP TEST] Instructions",
        "noteDate": "2027-06-24T00:00:00",
    }])
    p = _patch(client)
    try:
        result = await tp_add_training_plan_note(
            plan_id=91919,
            note_date="2027-06-24",
            title="[MCP TEST] Instructions",
            description="Do not duplicate the note.",
        )
    finally:
        p.stop()
    assert result["error_code"] == "ALREADY_EXISTS"
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_plan_note_aborts_on_unexpected_preflight_response():
    client = _owned_plan_note_client({"unexpected": "shape"})
    p = _patch(client)
    try:
        result = await tp_add_training_plan_note(
            plan_id=91919,
            note_date="2027-06-24",
            title="[MCP TEST] Instructions",
            description="Do not post without a reliable duplicate check.",
        )
    finally:
        p.stop()
    assert result["error_code"] == "API_ERROR"
    client.post.assert_not_called()



@pytest.mark.asyncio
async def test_plan_notes_reader_does_not_report_zero_on_unknown_payload():
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_TEST_PLAN),
        APIResponse(success=True, data={"unexpected": "wrapper"}),
    ])
    p = _patch(client)
    try:
        result = await tp_get_training_plan_notes(plan_id=91919)
    finally:
        p.stop()
    assert result["isError"] is True
    assert result["error_code"] == "API_ERROR"
    assert "count" not in result


# Intermediate 24-week Training Plan Library staging — MOCK-ONLY regressions.
# Live writes remain forbidden until editable-install tests and provider
# readback confirm each stage in an unpriced [MCP TEST] private plan.
_INTERMEDIATE_PILOT_TITLE = "[MCP TEST] IRONMAN Intermediate 24W - Archive Pilot"
_INTERMEDIATE_FIRST_UID = "IMINT24W-W01-MON-OTHER-01"
_INTERMEDIATE_FIRST_ITEM = (
    "[MCP TEST] " + _INTERMEDIATE_FIRST_UID
    + " | SETTIMANA 1 | Calibrazione e riferimenti"
)


@pytest.mark.asyncio
async def test_create_intermediate_24w_private_pilot_exact_scope():
    inst = AsyncMock()
    inst.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=[]),
        APIResponse(success=True, data={
            "planId": 784206, "title": _INTERMEDIATE_PILOT_TITLE,
            "startDate": None, "dayCount": None, "weekCount": 0,
            "workoutCount": None, "isPublic": False, "price": None,
        }),
    ])
    inst.post = AsyncMock(return_value=APIResponse(
        success=True, data={"planId": 784206},
    ))
    p = _patch(inst)
    try:
        result = await tp_create_training_plan(
            title=_INTERMEDIATE_PILOT_TITLE,
            start_date="2027-01-04",
            week_count=24,
            description="PRIVATE archive pilot; no athlete sharing.",
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert result["verified"] is True
    assert result["plan_id"] == 784206
    assert result["requested_weeks"] == 24
    assert result["provider_observed_weeks"] == 0
    assert result["calendar_bootstrap_pending"] is True
    payload = inst.post.call_args.kwargs["json"]
    assert payload["isPublic"] is False
    assert payload["weekCount"] == 24
    assert payload["dayCount"] == 168
    assert payload["startDate"] == "2027-01-04T00:00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("title,start,weeks", [
    ("[MCP TEST] Something else", "2027-01-04", 24),
    ("[MCP TEST] IRONMAN Intermediate 24W - Archive Pilot", "2027-01-11", 24),
    ("[MCP TEST] IRONMAN Intermediate 24W - Archive Pilot", "2027-01-04", 4),
    ("[MCP TEST] IRONMAN Intermediate 24W - Archive Pilot", "2027-01-04", 25),
])
async def test_intermediate_pilot_rejects_other_plan_scopes(title, start, weeks):
    with patch("tp_mcp.tools.plans.TPClient") as client:
        result = await tp_create_training_plan(
            title=title, start_date=start, week_count=weeks,
        )
    assert result["isError"] is True
    client.assert_not_called()


def _intermediate_pilot_detail(
    start_date=None, workout_count=None, week_count=0, day_count=0,
):
    return {
        "planId": 784206,
        "title": _INTERMEDIATE_PILOT_TITLE,
        "startDate": (start_date + "T00:00:00") if start_date else None,
        "workoutCount": workout_count,
        "weekCount": week_count, "dayCount": day_count,
        "isPublic": False, "price": None,
    }


@pytest.mark.asyncio
async def test_intermediate_empty_pilot_accepts_only_first_monday_uid():
    inst = AsyncMock()
    inst.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_intermediate_pilot_detail()),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 2350001,
            "itemName": _INTERMEDIATE_FIRST_ITEM,
        }]),
    ])
    inst.post = AsyncMock(return_value=APIResponse(success=True, data={}))
    p = _patch(inst)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=784206, library_id="3890637", item_id="2350001",
            workout_date="2027-01-04",
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert inst.post.await_count == 1
    assert inst.post.call_args.kwargs["json"]["workoutDateTime"] == "2027-01-04"


@pytest.mark.asyncio
@pytest.mark.parametrize("date,item_name", [
    ("2027-01-05", _INTERMEDIATE_FIRST_ITEM),
    ("2027-01-04", "[MCP TEST] IMINT24W-W01-TUE-SWIMMING-01 | Test T1500"),
    ("2027-01-04", "[MCP TEST] Old unrelated template"),
])
async def test_intermediate_empty_pilot_rejects_wrong_bootstrap(date, item_name):
    inst = AsyncMock()
    inst.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_intermediate_pilot_detail()),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 2350001,
            "itemName": item_name,
        }]),
    ])
    inst.post = AsyncMock()
    p = _patch(inst)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=784206, library_id="3890637", item_id="2350001",
            workout_date=date,
        )
    finally:
        p.stop()
    assert result["error_code"] == "PROTECTED_RESOURCE"
    inst.post.assert_not_called()


@pytest.mark.asyncio
async def test_intermediate_pilot_accepts_week4_beyond_reported_week_count():
    inst = AsyncMock()
    inst.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_intermediate_pilot_detail(
            start_date="2027-01-04", workout_count=13,
            week_count=1, day_count=7,
        )),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 2350002,
            "itemName": "[MCP TEST] IMINT24W-W04-FRI-CYCLING-02 | Bici facile",
        }]),
        APIResponse(success=True, data=[]),
    ])
    inst.post = AsyncMock(return_value=APIResponse(success=True, data={}))
    p = _patch(inst)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=784206, library_id="3890637", item_id="2350002",
            workout_date="2027-01-29",
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert inst.get.call_args_list[-1].args[0] == (
        "/plans/v1/plans/784206/workouts/2027-01-29/2027-01-31"
    )
    assert inst.post.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("start,target", [
    ("2027-01-04", "2027-06-21"),  # day 169, outside 24 weeks
    ("2027-01-05", "2027-01-06"),  # shifted source week anchor
])
async def test_intermediate_pilot_refuses_outside_or_shifted(start, target):
    inst = AsyncMock()
    inst.get = AsyncMock(side_effect=[
        APIResponse(success=True, data=_intermediate_pilot_detail(
            start_date=start, workout_count=2, week_count=1, day_count=3,
        )),
        APIResponse(success=True, data=[{
            "exerciseLibraryItemId": 2350003,
            "itemName": "[MCP TEST] IMINT24W-W01-WED-RUNNING-01 | Corsa facile",
        }]),
    ])
    inst.post = AsyncMock()
    p = _patch(inst)
    try:
        result = await tp_add_training_plan_library_workout(
            plan_id=784206, library_id="3890637", item_id="2350003",
            workout_date=target,
        )
    finally:
        p.stop()
    assert result["error_code"] == "PROTECTED_RESOURCE"
    inst.post.assert_not_called()


# Sandbox-only deletion preflight: by default no endpoint is installed.
_CLEANUP_TITLE = (
    "[MCP TEST] IMINT24W-W02-MON-OTHER-01 | "
    "SETTIMANA 2 | Calibrazione e prima qualità"
)
_CLEANUP_DESCRIPTION = "OBIETTIVO DELLA SETTIMANA\n\nTesto confermato dal canonico."
_CLEANUP_PLAN = {
    "planId": 684463,
    "title": "[MCP TEST] IRONMAN Intermediate 24W - Archive Pilot",
    "startDate": "2027-01-04T00:00:00",
    "weekCount": 4, "dayCount": 22, "workoutCount": 19,
    "isPublic": False, "price": None,
}
_CLEANUP_OTHER = {
    "workoutId": 888001,
    "title": _CLEANUP_TITLE,
    "workoutDay": "2027-01-11T00:00:00",
    "workoutTypeValueId": 100,
    "totalTimePlanned": 1 / 60,
    "description": _CLEANUP_DESCRIPTION,
    "structure": None,
}
_CLEANUP_REAL_WORKOUTS = [
    {
        "workoutId": 900000 + i,
        "title": f"Actual training workout {i}",
        "workoutDay": "2027-01-05T00:00:00",
        "workoutTypeValueId": 1 if i % 2 else 2,
        "totalTimePlanned": 0.5, "description": "Approved structured",
        "structure": {"structure": [{"test": i}]},
    }
    for i in range(13)
]
_CLEANUP_NOTE = {
    "calendarNoteId": 777700,
    "title": _CLEANUP_TITLE,
    "noteDate": "2027-01-11T00:00:00",
    "description": _CLEANUP_DESCRIPTION,
}
_CLEANUP_NOTES = [_CLEANUP_NOTE] + [
    {
        "calendarNoteId": 777701 + i,
        "title": f"[MCP TEST] Other native note {i}",
        "noteDate": "2027-01-04T00:00:00",
        "description": "Unchanged",
    }
    for i in range(7)
]


def _cleanup_mock_client(*, notes=None, plan=None, workouts=None, deletion=None):
    inst = AsyncMock()
    current = (workouts if workouts is not None
               else [_CLEANUP_OTHER] + _CLEANUP_REAL_WORKOUTS)
    note_data = notes if notes is not None else _CLEANUP_NOTES
    plan_data = plan if plan is not None else _CLEANUP_PLAN
    pre = [
        APIResponse(success=True, data=plan_data),
        APIResponse(success=True, data=current),
        APIResponse(success=True, data=note_data),
    ]
    if deletion is not None:
        pre.extend([
            APIResponse(success=True, data=plan_data),
            APIResponse(success=True, data=deletion),
            APIResponse(success=True, data=note_data),
        ])
    inst.get = AsyncMock(side_effect=pre)
    inst._request = AsyncMock(return_value=APIResponse(success=True, data=True))
    return inst


@pytest.mark.asyncio
async def test_existing_plan_reader_exposes_read_only_legacy_other_inventory():
    """The existing MCP read action must expose exact note/ID matches."""
    inst = _client_with([
        APIResponse(success=True, data=_CLEANUP_PLAN),
        APIResponse(success=True, data=[_CLEANUP_OTHER, *_CLEANUP_REAL_WORKOUTS]),
        APIResponse(success=True, data=_CLEANUP_PLAN),
        APIResponse(success=True, data=_CLEANUP_NOTES),
    ])
    inst._request = AsyncMock()
    p = _patch(inst)
    try:
        result = await tp_get_training_plan_workouts(684463)
    finally:
        p.stop()
    inventory = result["legacy_other_cleanup_readonly"]
    assert inventory["read_only"] is True
    assert inventory["delete_route_verified"] is False
    assert inventory["real_workouts_count"] == 13
    assert inventory["other_cards_count"] == 1
    assert inventory["native_notes_count"] == 8
    row = next(i for i in inventory["items"] if i["title"] == _CLEANUP_TITLE)
    assert row["matching_other_cards"] == 1
    assert row["exact_one_minute_other"] is True
    assert row["workout_id"] == 888001
    assert row["matching_native_note"] is True
    assert row["native_note_id"] == 777700
    inst._request.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_can_still_read_native_week4_notes_when_metadata_shrinks():
    """Deleting the last W4 Other must not truncate the native notes query."""
    shorter = {**_CLEANUP_PLAN, "dayCount": 9, "weekCount": 2, "workoutCount": 14}
    inst = _cleanup_mock_client(plan=shorter)
    p = _patch(inst)
    try:
        result = await tp_delete_training_plan_other(
            plan_id=684463, expected_title=_CLEANUP_TITLE, dry_run=True,
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert result["protected_native_notes"] == 8
    assert all(
        "2027-01-04/2027-06-22" in call.args[0]
        for call in inst.get.await_args_list
        if "/workouts/" in call.args[0] or "/calendarNote/" in call.args[0]
    )
    inst._request.assert_not_called()


@pytest.mark.asyncio
async def test_intermediate_reader_uses_fixed_archive_span_after_metadata_shrinks():
    shorter = {**_CLEANUP_PLAN, "dayCount": 9, "weekCount": 2, "workoutCount": 14}
    inst = _client_with([
        APIResponse(success=True, data=shorter),
        APIResponse(success=True, data=[_CLEANUP_OTHER, *_CLEANUP_REAL_WORKOUTS]),
        APIResponse(success=True, data=shorter),
        APIResponse(success=True, data=_CLEANUP_NOTES),
    ])
    p = _patch(inst)
    try:
        result = await tp_get_training_plan_workouts(684463)
    finally:
        p.stop()
    assert result["calendar_notes_count"] == 8
    assert result["legacy_other_cleanup_readonly"]["native_notes_count"] == 8
    paths = [call.args[0] for call in inst.get.await_args_list]
    assert any("/workouts/2027-01-04/2027-06-22" in path for path in paths)
    assert any("/calendarNote/2027-01-04/2027-06-22" in path for path in paths)


@pytest.mark.asyncio
async def test_cleanup_dry_run_requires_native_note_and_never_deletes():
    inst = _cleanup_mock_client()
    p = _patch(inst)
    try:
        result = await tp_delete_training_plan_other(
            plan_id=684463, expected_title=_CLEANUP_TITLE,
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert result["dry_run"] is True
    assert result["workout_id"] == 888001
    assert result["matching_native_note_id"] == 777700
    assert result["protected_training_workouts"] == 13
    assert result["protected_native_notes"] == 8
    assert result["delete_route_verified"] is False
    inst._request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("native_note_id_key", ["id", "calendarNoteId", "noteId"])
async def test_cleanup_read_only_preview_resolves_provider_note_id_variants(native_note_id_key):
    """Real plan notes can return 'id', not only 'calendarNoteId'."""
    native_note = dict(_CLEANUP_NOTE)
    native_note.pop("calendarNoteId")
    native_note[native_note_id_key] = 777700
    inst = _cleanup_mock_client(notes=[native_note, *_CLEANUP_NOTES[1:]])
    p = _patch(inst)
    try:
        result = await tp_delete_training_plan_other(
            plan_id=684463, expected_title=_CLEANUP_TITLE, dry_run=True,
        )
    finally:
        p.stop()
    assert result["success"] is True
    assert result["dry_run"] is True
    assert result["matching_native_note_id"] == 777700
    inst._request.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_real_delete_disabled_even_with_valid_candidate():
    inst = _cleanup_mock_client()
    p = _patch(inst)
    try:
        result = await tp_delete_training_plan_other(
            plan_id=684463, expected_title=_CLEANUP_TITLE,
            dry_run=False,
        )
    finally:
        p.stop()
    assert result["error_code"] == "DELETE_ROUTE_UNVERIFIED"
    inst._request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_id,title", [
    (679801, _CLEANUP_TITLE),  # protected Beginner product
    (684206, _CLEANUP_TITLE),  # separate 3-workout lab
    (684463, "[MCP TEST] IMINT24W-W02-TUE-SWIMMING-01 | Swim"),
    (684463, "Other arbitrary title"),
])
async def test_cleanup_scope_guard_rejects_wrong_plans_or_titles(plan_id, title):
    with patch("tp_mcp.tools.plans.TPClient") as client:
        result = await tp_delete_training_plan_other(
            plan_id=plan_id, expected_title=title, dry_run=False,
        )
    assert result["error_code"] == "PROTECTED_RESOURCE"
    client.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_refuses_published_or_shifted_plan():
    for detail in (
        {**_CLEANUP_PLAN, "isPublic": True},
        {**_CLEANUP_PLAN, "startDate": "2027-01-05T00:00:00"},
        {**_CLEANUP_PLAN, "title": "Another [MCP TEST] plan"},
    ):
        inst = _cleanup_mock_client(plan=detail)
        p = _patch(inst)
        try:
            result = await tp_delete_training_plan_other(
                plan_id=684463, expected_title=_CLEANUP_TITLE,
                dry_run=False,
            )
        finally:
            p.stop()
        assert result["error_code"] == "PROTECTED_RESOURCE"
        inst._request.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_dry_run_refuses_missing_native_note():
    inst = _cleanup_mock_client(notes=_CLEANUP_NOTES[1:])
    p = _patch(inst)
    try:
        result = await tp_delete_training_plan_other(
            plan_id=684463, expected_title=_CLEANUP_TITLE,
        )
    finally:
        p.stop()
    assert result["error_code"] == "NATIVE_NOTE_MISSING"
    inst._request.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_never_deletes_training_workout_or_changed_card():
    changed = {
        **_CLEANUP_OTHER,
        "workoutTypeValueId": 2, "totalTimePlanned": 1,
    }
    inst = _cleanup_mock_client(workouts=[changed] + _CLEANUP_REAL_WORKOUTS)
    p = _patch(inst)
    try:
        result = await tp_delete_training_plan_other(
            plan_id=684463, expected_title=_CLEANUP_TITLE,
            dry_run=False,
        )
    finally:
        p.stop()
    assert result["error_code"] == "TARGET_UNVERIFIED"
    inst._request.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_refuses_ambiguous_or_missing_workout_identity():
    item = {
        **_CLEANUP_OTHER,
        "workoutId": None,
        "planWorkoutId": 888001,
        "id": 888002,
    }
    inst = _cleanup_mock_client(workouts=[item] + _CLEANUP_REAL_WORKOUTS)
    p = _patch(inst)
    try:
        result = await tp_delete_training_plan_other(
            plan_id=684463, expected_title=_CLEANUP_TITLE,
            dry_run=False,
        )
    finally:
        p.stop()
    assert result["error_code"] == "WORKOUT_ID_UNVERIFIED"
    inst._request.assert_not_called()


@pytest.mark.asyncio
async def test_cleanup_mock_only_verified_route_must_preserve_every_survivor():
    """A captured route MAY be installed later; no live route is shipped."""
    inst = _cleanup_mock_client(deletion=_CLEANUP_REAL_WORKOUTS)
    with patch(
        "tp_mcp.tools.plans._VERIFIED_PLAN_WORKOUT_DELETE_TEMPLATE",
        "/plans/v1/plans/{plan_id}/workouts/{workout_id}",
    ):
        p = _patch(inst)
        try:
            result = await tp_delete_training_plan_other(
                plan_id=684463, expected_title=_CLEANUP_TITLE,
                dry_run=False,
            )
        finally:
            p.stop()
    assert result["success"] is True
    assert result["real_workouts_preserved"] == 13
    assert result["native_notes_preserved"] == 8
    assert result["remaining_other"] == 0
    inst._request.assert_awaited_once_with(
        "DELETE", "/plans/v1/plans/684463/workouts/888001",
        _retry_on_401=False,
    )
    assert inst.get.await_count == 6


@pytest.mark.asyncio
async def test_cleanup_failed_delete_keeps_no_success_claim():
    inst = _cleanup_mock_client()
    inst._request = AsyncMock(return_value=APIResponse(
        success=False, error_code=ErrorCode.API_ERROR, message="404"
    ))
    with patch(
        "tp_mcp.tools.plans._VERIFIED_PLAN_WORKOUT_DELETE_TEMPLATE",
        "/plans/v1/plans/{plan_id}/workouts/{workout_id}",
    ):
        p = _patch(inst)
        try:
            result = await tp_delete_training_plan_other(
                plan_id=684463, expected_title=_CLEANUP_TITLE,
                dry_run=False,
            )
        finally:
            p.stop()
    assert result["isError"] is True
    inst._request.assert_awaited_once()



@pytest.mark.asyncio
@pytest.mark.parametrize("coach_id,owned", [(999999, True), (2116886, False)])
async def test_plan_note_checks_independent_coach_and_owned_inventory(coach_id, owned):
    client = _owned_plan_note_client([], coach_id=coach_id, owned=owned)
    patcher = _patch(client)
    try:
        result = await tp_add_training_plan_note(91919, "2027-06-21", "Instructions", "Synthetic only")
    finally:
        patcher.stop()
    assert result["error_code"] == "PROTECTED_RESOURCE"
    client.post.assert_not_awaited()
    if coach_id != 2116886:
        client.get.assert_not_awaited()
    else:
        assert client.get.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], [123]])
async def test_mutable_plan_rejects_non_object_readback(payload):
    from tp_mcp.tools.plans import _get_writable_test_plan

    client = AsyncMock()
    client.get.return_value = APIResponse(success=True, data=payload)
    plan, error = await _get_writable_test_plan(client, 91919)
    assert plan is None and error["error_code"] == "API_ERROR"
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_creation_does_not_retry_when_inventory_readback_has_unknown_shape():
    client = AsyncMock()
    client.get.side_effect = [APIResponse(success=True, data=[]),
                              APIResponse(success=True, data={"unexpected": "wrapper"})]
    client.post.return_value = APIResponse(success=True, data={})
    p = _patch(client)
    try:
        result = await tp_create_training_plan(
            title="[MCP TEST] Integration Plan", start_date="2027-06-21", week_count=1)
    finally:
        p.stop()
    assert result["error_code"] == "WRITE_UNVERIFIED"
    assert client.post.await_count == 1
