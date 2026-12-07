from copy import deepcopy
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.http import APIResponse, ErrorCode
from tp_mcp.tools.plans import tp_batch_add_training_plan_library_workouts

_PLAN = 744422
_LIBRARY = 7711
_ITEM = 80002
_TITLE = "Independent test plan"
_ITEMS = [{"library_id": str(_LIBRARY), "item_id": str(_ITEM), "week": 2, "day": 3,
           "expected_title": "Bike | steady"}]
_STRUCTURE = {"structure": [{"type": "step", "length": {"value": 3600, "unit": "second"}}]}


@pytest.fixture
def batch_provider(tmp_path):
    plan = {"planId": _PLAN, "title": _TITLE, "ownerPersonId": 18, "isPublic": False,
            "price": 0, "startDate": "2027-01-06", "weekCount": 4, "dayCount": 26}
    template = {"exerciseLibraryItemId": _ITEM, "itemName": "Bike | steady", "workoutTypeId": 2,
                "description": "Steady effort", "totalTimePlanned": 1.0, "structure": deepcopy(_STRUCTURE)}
    rows = []
    client = AsyncMock()
    client._get_user_data.return_value = {"personId": 18}
    responses = {
        f"/plans/v1/plans/{_PLAN}": plan,
        "/exerciselibrary/v2/libraries": [{"exerciseLibraryId": _LIBRARY}],
        f"/exerciselibrary/v2/libraries/{_LIBRARY}/items": [template],
        f"/plans/v1/plans/{_PLAN}/workouts/2027-01-14/2027-01-15": rows,
    }
    client.get.side_effect = lambda path: APIResponse(success=True, data=deepcopy(responses[path]))

    async def write(method, path, *, json, _retry_on_401):
        assert method == "POST"
        assert path == f"/plans/v1/plans/{_PLAN}/commands/addworkoutfromlibraryitem"
        assert _retry_on_401 is False
        assert json == {"planId": _PLAN, "exerciseLibraryItemId": _ITEM, "workoutDateTime": "2027-01-14"}
        rows.append({"workoutId": 501, "workoutDay": "2027-01-14", "title": template["itemName"],
                     "workoutTypeValueId": 2, "description": template["description"],
                     "totalTimePlanned": 1.0, "structure": deepcopy(_STRUCTURE)})
        return APIResponse(success=True)

    client._request.side_effect = write
    with (
        patch("tp_mcp.tools.plan_library_batch.TPClient") as factory,
        patch("tp_mcp.tools.plan_library_batch._state_dir", return_value=tmp_path),
    ):
        factory.return_value.__aenter__.return_value = client
        yield client, plan, template, rows


async def test_selected_private_plan_preview_execute_and_replay(batch_provider):
    client, _, _, _ = batch_provider
    preview = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, expected_plan_title=_TITLE)
    assert preview["success"]
    assert preview["items"][0]["existing_workout_id"] is None
    client._request.assert_not_awaited()
    kwargs = {"expected_plan_title": _TITLE, "expected_preview_digest": preview["preview_digest"], "dry_run": False}
    first = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, **kwargs)
    again = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, **kwargs)
    assert first["items"][0]["workout_id"] == again["items"][0]["workout_id"] == "501"
    assert first["items"][0]["created"] is True
    assert again["items"][0]["created"] is False
    assert client._request.await_count == 1


async def test_unknown_write_is_fenced_across_retries(batch_provider):
    client, _, _, _ = batch_provider
    preview = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, expected_plan_title=_TITLE)
    kwargs = {"expected_plan_title": _TITLE, "expected_preview_digest": preview["preview_digest"], "dry_run": False}
    client._request.side_effect = None
    client._request.return_value = APIResponse(success=False, error_code=ErrorCode.NETWORK_ERROR)
    result = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, **kwargs)
    assert result["error_code"] == "WRITE_UNVERIFIED"
    again = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, **kwargs)
    assert again["error_code"] == "TRANSFER_RECONCILIATION_REQUIRED"
    assert client._request.await_count == 1


async def test_source_drift_or_public_scope_never_writes(batch_provider):
    client, plan, template, _ = batch_provider
    preview = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, expected_plan_title=_TITLE)
    kwargs = {"expected_plan_title": _TITLE, "expected_preview_digest": preview["preview_digest"], "dry_run": False}
    template["description"] = "Changed after preview"
    result = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, **kwargs)
    assert result["error_code"] == "PREVIEW_CHANGED"
    plan["isPublic"] = True
    result = await tp_batch_add_training_plan_library_workouts(_PLAN, _ITEMS, **kwargs)
    assert result["error_code"] == "PROTECTED_RESOURCE"
    client._request.assert_not_awaited()


async def test_batch_selects_two_libraries_and_relative_slots(batch_provider):
    client, plan, template, _ = batch_provider
    items = [
        _ITEMS[0],
        {"library_id": "9902", "item_id": "80003", "week": 2, "day": 5, "expected_title": "Run | easy"},
    ]
    run = {**template, "exerciseLibraryItemId": 80003, "itemName": "Run | easy", "workoutTypeId": 3}
    rows_by_day: dict[str, list[dict]] = {"2027-01-14": [], "2027-01-16": []}
    responses = {
        f"/plans/v1/plans/{_PLAN}": plan,
        "/exerciselibrary/v2/libraries": [{"exerciseLibraryId": _LIBRARY}, {"exerciseLibraryId": 9902}],
        f"/exerciselibrary/v2/libraries/{_LIBRARY}/items": [template],
        "/exerciselibrary/v2/libraries/9902/items": [run],
        f"/plans/v1/plans/{_PLAN}/workouts/2027-01-14/2027-01-15": rows_by_day["2027-01-14"],
        f"/plans/v1/plans/{_PLAN}/workouts/2027-01-16/2027-01-17": rows_by_day["2027-01-16"],
    }
    client.get.side_effect = lambda path: APIResponse(success=True, data=deepcopy(responses[path]))

    async def write(method, path, *, json, _retry_on_401):
        date = json["workoutDateTime"]
        source = template if json["exerciseLibraryItemId"] == _ITEM else run
        rows_by_day[date].append({
            "workoutId": source["exerciseLibraryItemId"] + 1, "workoutDay": date,
            "title": source["itemName"], "workoutTypeValueId": source["workoutTypeId"],
            "description": source["description"], "totalTimePlanned": source["totalTimePlanned"],
            "structure": source["structure"],
        })
        return APIResponse(success=True)

    client._request.side_effect = write
    preview = await tp_batch_add_training_plan_library_workouts(_PLAN, items, expected_plan_title=_TITLE)
    result = await tp_batch_add_training_plan_library_workouts(
        _PLAN, items, expected_plan_title=_TITLE, expected_preview_digest=preview["preview_digest"], dry_run=False,
    )
    assert result["success"]
    assert [(row["library_id"], row["day"], row["created"]) for row in result["items"]] == [
        (_LIBRARY, 3, True), (9902, 5, True),
    ]
    assert client._request.await_count == 2
