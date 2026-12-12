from copy import deepcopy
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tp_mcp.client.http import APIResponse, ErrorCode
from tp_mcp.tools.plan_library_revision import tp_revise_training_plan_library_workouts

_PLAN_ID = 94201
_TITLE = "Independent revision plan"
_DATE = "2027-01-06"
_STRUCTURE = {
    "structure": [{"type": "step"}], "polyline": [[0, 0]],
    "primaryLengthMetric": "duration", "primaryIntensityMetric": "percentOfFtp",
    "primaryIntensityTargetOrRange": "target",
}
_BASELINE = {"title": "Endurance before", "description": "Original description"}
_ITEM = {
    "workout_id": 121, "workout_date": _DATE, "expected_workout_title": _BASELINE["title"],
    "library_id": 101, "item_id": 190, "expected_source_title": "Endurance revised", "baseline": _BASELINE,
}


@pytest.fixture
def provider(tmp_path):
    plan = {"planId": _PLAN_ID, "title": _TITLE, "ownerPersonId": 18, "isPublic": False,
            "price": None, "startDate": "2027-01-05", "weekCount": 1, "workoutCount": 2}
    template = {"exerciseLibraryItemId": 190, "itemName": "Endurance revised", "workoutTypeId": 2,
                "description": "New library description", "totalTimePlanned": 1, "structure": deepcopy(_STRUCTURE)}
    row = {"workoutId": 121, "workoutDay": _DATE, "workoutTypeValueId": 2, **_BASELINE,
           "totalTimePlanned": 1, "structure": deepcopy(_STRUCTURE), "fileAttachments": [{"fileId": 9}],
           "coachComments": "Local instructions", "lastModifiedDate": "original"}
    rows = [row, {**row, "workoutId": 122, "title": "Unrelated"}]
    client = AsyncMock()
    client._get_user_data.return_value = {"personId": 18}
    responses = {
        f"/plans/v1/plans/{_PLAN_ID}": plan,
        "/exerciselibrary/v2/libraries": [{"exerciseLibraryId": 101}],
        "/exerciselibrary/v2/libraries/101/items": [template],
        f"/plans/v1/plans/{_PLAN_ID}/workouts/{_DATE}/2027-01-07": rows,
    }
    client.get.side_effect = lambda path: APIResponse(success=True, data=deepcopy(responses[path]))

    async def write(method, path, *, json, _retry_on_401):
        assert method == "PUT"
        assert path == f"/plans/v1/plans/{_PLAN_ID}/workouts/121"
        assert _retry_on_401 is False
        row.update(json, lastModifiedDate="updated")
        return APIResponse(success=True)

    client._request.side_effect = write
    with (
        patch("tp_mcp.tools.plan_library_revision.TPClient") as factory,
        patch("tp_mcp.tools.plan_library_revision._state_dir", return_value=tmp_path),
    ):
        factory.return_value.__aenter__.return_value = client
        yield client, plan, template, rows


async def _call(*items, digest=None):
    return await tp_revise_training_plan_library_workouts(
        _PLAN_ID, _TITLE, list(items) or [_ITEM], dry_run=digest is None, expected_preview_digest=digest,
    )


async def test_revision_preserves_local_description_attachments_and_id(provider):
    client, _, _, rows = provider
    rows[0]["description"] = "Customized for this plan"
    before = deepcopy(rows)
    preview = await _call()
    assert preview["items"] == [{
        "workout_id": 121, "changes": {"title": {"before": _BASELINE["title"], "after": "Endurance revised"}},
        "preserved_local_fields": ["description"], "written": False,
    }]
    client._request.assert_not_awaited()

    first = await _call(digest=preview["preview_digest"])
    repeat = await _call(digest=preview["preview_digest"])
    assert first["provider_writes"] == 1
    assert repeat["provider_writes"] == 0
    assert client._request.await_count == 1
    assert rows[0] == {**before[0], "title": "Endurance revised", "lastModifiedDate": "updated"}
    assert rows[1] == before[1]


async def test_preview_binding_covers_source_and_all_target_fields(provider):
    client, plan, template, rows = provider
    preview = await _call()
    template["description"] = "Concurrent library edit"
    assert (await _call(digest=preview["preview_digest"]))["error_code"] == "PREVIEW_CHANGED"
    template["description"] = "New library description"
    rows[0]["coachComments"] = "Concurrent local edit"
    assert (await _call(digest=preview["preview_digest"]))["error_code"] == "PREVIEW_CHANGED"
    plan["isPublic"] = True
    assert (await _call())["error_code"] == "PROTECTED_RESOURCE"
    client._request.assert_not_awaited()


async def test_timeout_after_put_reconciles_without_a_second_write(provider):
    client, _, _, _ = provider
    preview = await _call()
    write = client._request.side_effect

    async def ambiguous(*args, **kwargs):
        await write(*args, **kwargs)
        raise httpx.ReadTimeout("Lost response after write")

    client._request.side_effect = ambiguous
    assert (await _call(digest=preview["preview_digest"]))["provider_writes"] == 1
    assert (await _call(digest=preview["preview_digest"]))["provider_writes"] == 0
    assert client._request.await_count == 1


async def test_unknown_write_is_fenced_even_after_a_fresh_preview(provider):
    client, _, _, _ = provider
    preview = await _call()
    client._request.side_effect = None
    client._request.return_value = APIResponse(success=False, error_code=ErrorCode.NETWORK_ERROR)
    assert (await _call(digest=preview["preview_digest"]))["error_code"] == "WRITE_UNVERIFIED"
    assert (await _call(digest=preview["preview_digest"]))["error_code"] == "RECONCILIATION_REQUIRED"
    fresh = await _call({**_ITEM, "baseline": {"description": _BASELINE["description"]}})
    nested = await _call({**_ITEM, "baseline": {"description": _BASELINE["description"]}},
                         digest=fresh["preview_digest"])
    assert nested["error_code"] == "RECONCILIATION_REQUIRED"
    assert client._request.await_count == 1


async def test_structure_and_planned_totals_are_a_single_merge_group(provider):
    client, _, source, rows = provider
    metrics = {"structure": _STRUCTURE, "totalTimePlanned": 1,
               "distancePlanned": None, "tssPlanned": None, "ifPlanned": None}
    item = {**_ITEM, "baseline": metrics}
    source["structure"] = {**_STRUCTURE, "polyline": [[0, 3]]}
    source["totalTimePlanned"] = 1.5
    source["tssPlanned"] = 55
    rows[0]["totalTimePlanned"] = 1.25
    conflict = await _call(item)
    assert conflict["items"][0]["preserved_local_fields"] == ["totalTimePlanned"]
    assert conflict["items"][0]["changes"] == {}
    rows[0]["totalTimePlanned"] = 1
    ready = await _call(item)
    result = await _call(item, digest=ready["preview_digest"])
    assert result["provider_writes"] == 1
    assert rows[0]["structure"] == source["structure"]
    assert rows[0]["totalTimePlanned"] == 1.5 and rows[0]["tssPlanned"] == 55
    assert client._request.await_count == 1


async def test_preflight_refuses_invalid_second_destination_before_any_write(provider):
    client, _, _, _ = provider
    second = {**_ITEM, "workout_id": 122}
    result = await _call(_ITEM, second)
    assert result["error_code"] == "TARGET_IDENTITY_MISMATCH"
    client._request.assert_not_awaited()
