"""Plan receipt, athlete revision and replay tests using independent provider state."""

from copy import deepcopy
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tp_mcp.client.http import APIResponse, ErrorCode
from tp_mcp.tools.plan_athlete_revision import tp_revise_transferred_classic_workouts
from tp_mcp.tools.plan_transfer_core import (
    PlanSnapshot,
    TransferItem,
    TransferRequest,
    _persist,
    _read_journal,
    transfer,
)

_BASE = {
    "title": "Endurance before", "description": "Original description", "totalTimePlanned": 0.75,
    "workoutTypeValueId": 2, "distancePlanned": None, "tssPlanned": None, "ifPlanned": None,
    "structuredWorkout": None, "velocityPlanned": None, "workoutSubTypeId": None,
    "poolLengthOptionId": None,
    "structure": {"structure": [{"type": "step"}], "polyline": [[0, 0]],
                  "primaryLengthMetric": "duration", "primaryIntensityMetric": "rpe",
                  "primaryIntensityTargetOrRange": "target"},
}
_R = TransferRequest("athlete-revision-test", 191, 292, "2027-01-04", None, "a" * 64)
_TITLE = "Independent test plan"


class Provider:
    def __init__(self):
        self.target = {}
        self.source = {sid: deepcopy(_BASE) for sid in ("101", "102")}
        self.version = _R.expected_source_digest
        self.client = AsyncMock()
        self.client._request.side_effect = self.put

    async def preflight(self, request):
        items = [TransferItem("classic", sid, idx, 0, content)
                 for idx, (sid, content) in enumerate(self.source.items())]
        return PlanSnapshot(_R.source_plan_id, _TITLE, "2027-01-04", 7, self.version, deepcopy(items))

    async def verify_source(self, snapshot):
        return snapshot.digest == self.version

    async def inventory(self, request):
        return [{"kind": "classic", "id": wid, "date": row["workoutDay"], "order": row["orderOnDay"],
                 "hidden": row["isHidden"], "content": deepcopy(row["copy_content"])}
                for wid, row in self.target.items()]

    async def create(self, request, item, target_date, hidden, parent):
        wid = str(500 + int(item.source_id))
        self.target[wid] = {**deepcopy(item.content), "workoutId": int(wid), "athleteId": _R.athlete_id,
                            "workoutDay": target_date, "isHidden": hidden, "orderOnDay": 0,
                            "copy_content": deepcopy(item.content)}
        return wid

    async def classic_revision_sources(self, request, plan_title, source_ids):
        assert request.athlete_id == _R.athlete_id and plan_title == _TITLE
        return {key: deepcopy(self.source[key]) for key in source_ids}

    async def classic_target(self, athlete_id, target_id):
        assert athlete_id == _R.athlete_id
        return deepcopy(self.target[target_id])

    async def put(self, method, path, *, json, _retry_on_401):
        assert method == "PUT" and not _retry_on_401
        assert path == f"/fitness/v6/athletes/{_R.athlete_id}/workouts/{json['workoutId']}"
        self.target[str(json["workoutId"])] = deepcopy(json)
        return APIResponse(success=True)


@pytest.fixture
async def provider(tmp_path):
    gateway = Provider()
    copied = await transfer(_R, gateway, tmp_path, execute=True)
    assert copied["created_ids"] == {"classic:101": "601", "classic:102": "602"}
    with (
        patch("tp_mcp.tools.plan_athlete_revision._state_directory", return_value=tmp_path),
        patch("tp_mcp.tools.plan_athlete_revision.TrainingPeaksTransferGateway") as factory,
    ):
        factory.return_value.__aenter__.return_value = gateway
        yield gateway, next(tmp_path.glob("*.json"))


async def call(*ids, digest=None, athlete_id=_R.athlete_id):
    return await tp_revise_transferred_classic_workouts(
        _R.source_plan_id, _TITLE, athlete_id, _R.request_id, list(ids) or [101, 102],
        execute=digest is not None, expected_preview_digest=digest,
    )


async def test_transfer_baseline_preserves_local_edit_metadata_and_same_ids_across_revisions(provider):
    p, receipt = provider
    original = _read_journal(receipt)
    assert original["entries"]["classic:101"]["revision_base"] == _BASE
    p.target["602"].update(description="Local description", isHidden=True, coachComments="Local",
                           attachments=[{"fileId": 8}], workoutDay="2027-01-08")
    for row in p.source.values():
        row.update(description="First source update", totalTimePlanned=0.8333333333333334)
    first = await call()
    assert first["provider_writes"] == 0
    assert first["items"][1]["preserved_local_fields"] == ["description"]
    assert (await call(digest=first["preview_digest"]))["provider_writes"] == 2
    assert (await call(digest=first["preview_digest"]))["provider_writes"] == 0
    assert _read_journal(receipt) == original
    assert p.target["601"]["description"] == "First source update"
    assert p.target["602"]["description"] == "Local description"
    assert p.target["602"]["attachments"] == [{"fileId": 8}]
    assert p.target["602"]["isHidden"] is True and p.target["602"]["workoutDay"] == "2027-01-08"

    for row in p.source.values():
        row["totalTimePlanned"] = 1
    second = await call(102)
    assert (await call(102, digest=second["preview_digest"]))["provider_writes"] == 1
    assert p.target["602"]["totalTimePlanned"] == 1
    assert p.target["601"]["totalTimePlanned"] != 1
    assert set(p.target) == {"601", "602"}


async def test_skips_completed_and_refuses_wrong_athlete(provider):
    p, _ = provider
    p.target["601"]["totalTime"] = 0.7
    p.source["101"]["title"] = "Source change"
    p.source["102"]["title"] = "Independent change"
    assert (await call(athlete_id=999))["error_code"] == "TRANSFER_RECEIPT_SCOPE"
    preview = await call()
    assert preview["items"][0]["status"] == "COMPLETED"
    assert (await call(digest=preview["preview_digest"]))["provider_writes"] == 1
    assert p.target["601"]["title"] == _BASE["title"]
    assert p.target["602"]["title"] == "Independent change"


async def test_older_receipt_requires_verified_source_version(provider):
    p, path = provider
    journal = _read_journal(path)
    journal["entries"]["classic:101"].pop("revision_base")
    _persist(path, journal)
    p.target["601"]["description"] = "Local history"
    still_recoverable = await call(101)
    assert still_recoverable["items"][0]["status"] == "READY"
    p.source["101"]["title"] = "New unrecorded revision"
    p.version = "b" * 64
    unresolved = await call(101)
    assert unresolved["items"][0]["status"] == "BASELINE_UNAVAILABLE"
    p.client._request.assert_not_awaited()


async def test_lost_response_and_unverified_result_never_cause_duplicate_puts(provider):
    p, _ = provider
    p.source["101"]["title"] = "Verified after timeout"
    ready = await call(101)

    async def lost(*args, **kwargs):
        await p.put(*args, **kwargs)
        raise httpx.ReadTimeout("Lost response")

    p.client._request.side_effect = lost
    assert (await call(101, digest=ready["preview_digest"]))["provider_writes"] == 1
    assert (await call(101, digest=ready["preview_digest"]))["provider_writes"] == 0

    p.source["102"]["title"] = "Uncertain"
    ready = await call(102)
    p.client._request.side_effect = None
    p.client._request.return_value = APIResponse(success=False, error_code=ErrorCode.NETWORK_ERROR)
    assert (await call(102, digest=ready["preview_digest"]))["error_code"] == "WRITE_UNVERIFIED"
    assert (await call(102, digest=ready["preview_digest"]))["error_code"] == "RECONCILIATION_REQUIRED"
    assert p.client._request.await_count == 2


async def test_review_binds_all_destination_fields_and_rechecks_completion(provider):
    p, _ = provider
    p.source["101"]["title"] = "New"
    ready = await call(101)
    p.target["601"]["coachComments"] = "Edited after preview"
    assert (await call(101, digest=ready["preview_digest"]))["error_code"] == "PREVIEW_CHANGED"
    fresh = await call(101)
    p.target["601"]["completed"] = True
    assert (await call(101, digest=fresh["preview_digest"]))["error_code"] == "PREVIEW_CHANGED"
    p.client._request.assert_not_awaited()


async def test_reconcile_committed_intent_when_source_advanced(provider):
    p, _ = provider
    p.source["101"]["title"] = "First approved change"
    p.source["102"]["title"] = "First approved change"
    preview = await call()
    read, lost = p.classic_target, False

    async def commit_then_interrupt(*args, **kwargs):
        nonlocal lost
        result = await p.put(*args, **kwargs)
        lost = True
        return result

    async def read_once(athlete_id, target_id):
        nonlocal lost
        if lost:
            lost = False
            raise httpx.ReadTimeout("Temporary readback interruption")
        return await read(athlete_id, target_id)

    p.client._request.side_effect = commit_then_interrupt
    p.classic_target = read_once
    assert (await call(digest=preview["preview_digest"]))["error_code"] == "REVISION_UNVERIFIED"
    p.source["101"]["title"] = "Next source version"
    p.source["102"]["title"] = "Next source version"
    reconciled = await call(digest=preview["preview_digest"])
    assert reconciled["provider_writes"] == 0
    assert [row["status"] for row in reconciled["items"]] == ["VERIFIED", "SOURCE_CHANGED"]
    p.client._request.side_effect = p.put
    next_preview = await call()
    assert (await call(digest=next_preview["preview_digest"]))["provider_writes"] == 2
    assert len(p.target) == 2


async def test_per_read_provider_metadata_does_not_change_the_reviewed_digest(provider):
    p, _ = provider
    p.source["101"]["title"] = "New prescription"
    p.target["601"]["attachmentFileInfos"] = [{"fileId": 81, "fileName": "guide.pdf"}]
    original = p.classic_target
    reads = 0

    async def rotating_read(athlete_id, target_id):
        nonlocal reads
        reads += 1
        row = await original(athlete_id, target_id)
        return {**row, "requestTime": reads, "fileUploadUrl": f"https://example.test/temporary/{reads}"}

    p.classic_target = rotating_read
    first = await call(101)
    second = await call(101)
    assert first["preview_digest"] == second["preview_digest"]
    assert (await call(101, digest=first["preview_digest"]))["provider_writes"] == 1
    assert (await call(101, digest=first["preview_digest"]))["provider_writes"] == 0
    assert p.target["601"]["attachmentFileInfos"] == [{"fileId": 81, "fileName": "guide.pdf"}]
    assert p.client._request.await_count == 1


async def test_review_still_changes_for_a_real_attachment_edit(provider):
    p, _ = provider
    p.source["101"]["title"] = "New prescription"
    preview = await call(101)
    p.target["601"]["attachmentFileInfos"] = [{"fileId": 82}]
    stopped = await call(101, digest=preview["preview_digest"])
    assert stopped["error_code"] == "PREVIEW_CHANGED"
    assert stopped["preview_digest"] != preview["preview_digest"]
    assert stopped["source_revision_digest"] == preview["source_revision_digest"]
    p.client._request.assert_not_awaited()
