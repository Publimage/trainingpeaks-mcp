"""Batch visibility preflight, real scope checks, and readback/replay."""

import json
from copy import deepcopy
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tp_mcp.client.http import APIResponse, ErrorCode
from tp_mcp.server import call_tool

_DAY = "2029-04-02"
_PATH = "/fitness/v6/athletes/941614/workouts"


@pytest.fixture
def provider(tmp_path):
    base = {"athleteId": 941614, "workoutDay": _DAY, "workoutTypeValueId": 2, "isHidden": False,
            "description": "Original", "coachComments": "Local", "totalTimePlanned": 0.75}
    rows = {str(wid): {**base, "workoutId": wid} for wid in (71, 72)}
    client = AsyncMock()
    client.ensure_athlete_id.return_value = 941614

    async def get(path):
        value = list(rows.values()) if path == f"{_PATH}/{_DAY}/{_DAY}" else rows[path.split("/")[-1]]
        return APIResponse(success=True, data=deepcopy(value))

    async def put(method, path, *, json, _retry_on_401):
        assert method == "PUT" and not _retry_on_401
        wid = path.split("/")[-1]
        assert path == f"{_PATH}/{wid}"
        rows[wid] = deepcopy(json)
        return APIResponse(success=True)

    client.get.side_effect = get
    client._request.side_effect = put
    with (
        patch("tp_mcp.tools.classic_visibility.TPClient") as factory,
        patch("tp_mcp.tools.classic_visibility._state_directory", return_value=tmp_path),
    ):
        factory.return_value.__aenter__.return_value = client
        yield client, rows


async def run(**kwargs):
    response = await call_tool("tp_update_workout", {"athlete": "941614", "is_hidden": True, **kwargs})
    return json.loads(response[0].text)


async def test_window_preview_execute_and_replay(provider):
    client, rows = provider
    original = deepcopy(rows)
    scope = {"start_date": _DAY, "end_date": _DAY}
    a, b = await run(**scope), await run(**scope)
    assert a == b and a["provider_writes"] == 0
    assert a["workouts"] == [
        {"workout_id": "71", "status": "READY", "was_hidden": False},
        {"workout_id": "72", "status": "READY", "was_hidden": False},
    ]
    args = {**scope, "dry_run": False, "expected_preview_digest": a["preview_digest"]}
    updated, replay = await run(**args), await run(**args)
    assert updated["provider_writes"] == 2 and replay["provider_writes"] == 0
    assert rows == {wid: {**value, "isHidden": True} for wid, value in original.items()}
    assert client._request.await_count == 2


async def test_all_members_verified_and_only_visibility_is_accepted(provider):
    client, rows = provider
    assert (await run(workout_ids=["71"], title="Bad"))["error_code"] == "VALIDATION_ERROR"
    rows["72"]["isHidden"] = None
    assert (await run(workout_ids=["71", "72"]))["error_code"] == "VISIBILITY_UNAVAILABLE"
    rows["72"].update(isHidden=False, athleteId=222)
    assert (await run(workout_ids=["71", "72"]))["error_code"] == "PROTECTED_RESOURCE"
    client._request.assert_not_awaited()


async def test_protect_history_and_refuse_changed_preview(provider):
    client, rows = provider
    rows["72"]["completed"] = True
    args = {"workout_ids": ["71", "72"]}
    preview = await run(**args)
    assert preview["workouts"][1]["status"] == "PROTECTED"
    rows["71"]["description"] = "Changed since preview"
    stop = await run(**args, dry_run=False, expected_preview_digest=preview["preview_digest"])
    assert stop["error_code"] == "PREVIEW_CHANGED"
    fresh = await run(**args)
    result = await run(**args, dry_run=False, expected_preview_digest=fresh["preview_digest"])
    assert result["provider_writes"] == 1
    assert not rows["72"]["isHidden"] and rows["71"]["description"] == "Changed since preview"
    assert client._request.await_count == 1


async def test_uncertain_write_fenced_until_same_id_readback(provider):
    client, rows = provider
    args = {"workout_ids": ["71"]}
    preview = await run(**args)
    execute = {**args, "dry_run": False, "expected_preview_digest": preview["preview_digest"]}
    client._request.side_effect = None
    client._request.return_value = APIResponse(success=False, error_code=ErrorCode.NETWORK_ERROR)
    assert (await run(**execute))["error_code"] == "WRITE_UNVERIFIED"
    assert (await run(**execute))["error_code"] == "RECONCILIATION_REQUIRED"
    rows["71"]["isHidden"] = True
    recovered = await run(**execute)
    assert recovered["provider_writes"] == 0 and recovered["workouts"][0]["status"] == "VERIFIED"
    assert client._request.await_count == 1


async def test_timeout_after_write_is_reconciled_without_retry(provider):
    client, _ = provider
    put = client._request.side_effect

    async def lost(*args, **kwargs):
        await put(*args, **kwargs)
        raise httpx.ReadTimeout("Lost provider reply")

    client._request.side_effect = lost
    preview = await run(workout_ids=["71"])
    actual = await run(workout_ids=["71"], dry_run=False, expected_preview_digest=preview["preview_digest"])
    assert actual["provider_writes"] == 1 and actual["write_attempts"] == 1
    assert client._request.await_count == 1
