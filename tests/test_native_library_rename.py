"""Offline regression tests for existing library update's native title route."""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import httpx
import pytest

from tp_mcp.tools import library, organization


LID, IID, OWNER = 701, 902, 113


def template(iid=IID, title="Forza | Old 35'"):
    return {
        "id": iid, "libraryId": LID, "title": title,
        "workoutLibraryItemType": "ActivityWorkoutTemplate",
        "workout": {
            "id": 124, "workoutType": "StructuredStrength", "title": title,
            "calendarId": None, "prescribedDate": None,
            "instructions": "Preserve exact instructions",
            "prescribedDurationInSeconds": 2100,
            "blocks": [{"id": 10, "prescriptions": [
                {"exercise": {"id": 144, "name": "Squat"},
                 "sets": [{"parameters": [{"type": "Reps", "value": 6}]}],
                 "coachNotes": "RIR 3, rest 120 s"}
            ]}],
        },
    }


class Native:
    def __init__(self):
        self.items = [template(), template(903, "Forza | Another 20'")]
        self.posts = []
        self.reads = 0
        self.mode = "normal"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def get(self, url, headers):
        assert url.endswith(f"/workoutLibrary/{LID}")
        self.reads += 1
        if self.mode == "readback_error" and self.reads > 1:
            return SimpleNamespace(status_code=503)
        return SimpleNamespace(status_code=200,
                               json=lambda: {"data": copy.deepcopy(self.items)})

    async def post(self, url, headers, json):
        assert url.endswith("/workoutLibrary/save")
        self.posts.append(copy.deepcopy(json))
        if self.mode == "denied":
            return SimpleNamespace(status_code=403)
        if self.mode == "timeout_before":
            raise httpx.ReadTimeout("uncertain")
        if self.mode != "unchanged":
            self.items[0] = copy.deepcopy(json)
        if self.mode in {"timestamp", "timestamp_and_drift", "timestamp_backwards", "timestamp_invalid", "timestamp_missing", "timestamp_nested_id"}:
            workout = self.items[0]["workout"]
            workout["lastUpdatedAt"] = "2026-12-06T09:04:03"
            if self.mode == "timestamp_and_drift":
                workout["blocks"][0]["prescriptions"][0]["coachNotes"] = "changed"
            if self.mode == "timestamp_backwards":
                workout["lastUpdatedAt"] = "2026-12-06T08:54:02"
            if self.mode == "timestamp_invalid":
                workout["lastUpdatedAt"] = "not-a-timestamp"
            if self.mode == "timestamp_missing":
                del workout["lastUpdatedAt"]
            if self.mode == "timestamp_nested_id":
                workout["blocks"][0]["id"] = 999
        if self.mode == "outer_only":
            self.items[0]["workout"]["title"] = "Forza | Old 35'"
        if self.mode == "drift":
            self.items[0]["workout"]["blocks"][0]["prescriptions"][0]["coachNotes"] = "changed"
        if self.mode == "duplicate":
            self.items.append(template(904, "Unexpected clone"))
        if self.mode == "timeout_after":
            raise httpx.ReadTimeout("uncertain")
        return SimpleNamespace(status_code=200)


class Classic:
    def __init__(self):
        self.owner = OWNER
        self.items = []
        self.puts = []
        self.deny = False
        self.persist_puts = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def ensure_athlete_id(self):
        return 777

    async def _get_user_data(self):
        return {"personId": self.owner}

    async def get(self, path):
        if path == f"/exerciselibrary/v2/libraries/{LID}/items":
            return SimpleNamespace(data=copy.deepcopy(self.items), is_error=self.deny,
                                   error_code=None, message="denied")
        assert path == "/exerciselibrary/v2/libraries"
        return SimpleNamespace(is_error=False, data=[
            {"exerciseLibraryId": LID, "ownerId": OWNER, "isDefaultContent": False}
        ])

    async def put(self, path, json):
        self.puts.append((path, copy.deepcopy(json)))
        if self.persist_puts:
            self.items = [copy.deepcopy(json)]
        return SimpleNamespace(is_error=False)


@pytest.fixture
def wired(monkeypatch):
    native, classic = Native(), Classic()
    sessions = []
    async def session(client):
        assert client is classic
        sessions.append(client)
        return native, {}, None
    monkeypatch.setattr(library, "TPClient", lambda: classic)
    monkeypatch.setattr(organization, "_native_session", session)
    return native, classic, sessions


def rename(title="Forza | Richiamo 35'", **fields):
    return asyncio.run(library.tp_update_library_item(str(LID), str(IID), name=title, **fields))


def test_native_rename_preserves_complete_workout_and_other_item(wired):
    n, c, _ = wired
    before = copy.deepcopy(n.items)
    result = rename()
    assert result["success"] and result["readback_verified"]
    assert result["kind"] == "native_strength"
    assert result["item_id"] == IID
    assert len(n.posts) == 1 and n.reads == 2 and not c.puts
    assert n.items[0]["workout"] == {
        **before[0]["workout"], "title": "Forza | Richiamo 35'",
    }
    assert n.items[1] == before[1]
    assert n.items[0]["id"] == IID and n.items[0]["libraryId"] == LID
    assert n.items[0]["title"] == "Forza | Richiamo 35'"


def test_native_noop(wired):
    n, _, _ = wired
    assert rename("Forza | Old 35'")["already_current"]
    assert not n.posts


@pytest.mark.parametrize("title,fields,error", [
    (" ", {}, "VALIDATION_ERROR"),
    ("Forza | Another 20'", {}, "TITLE_CONFLICT"),
    ("New", {"duration_hours": 1}, "UNSUPPORTED_NATIVE_UPDATE"),
    ("New", {"structure": {}}, "UNSUPPORTED_NATIVE_UPDATE"),
])
def test_native_preflight_rejects_unsafe_edits(wired, title, fields, error):
    n, _, _ = wired
    assert rename(title, **fields)["error_code"] == error
    assert not n.posts


def test_missing_owner_never_mutates(wired, monkeypatch):
    n, c, sessions = wired
    async def missing_owner():
        return None
    monkeypatch.setattr(c, "_get_user_data", missing_owner)
    assert rename()["error_code"] == "AUTH_INVALID"
    assert not n.posts and not sessions


def test_wrong_owner_never_mutates(wired):
    n, c, sessions = wired
    c.owner = OWNER + 1
    assert rename()["error_code"] == "FORBIDDEN_OR_NOT_FOUND"
    assert not n.posts and not sessions


@pytest.mark.parametrize("field,value", [
    ("calendarId", 42), ("prescribedDate", "2026-01-01"),
    ("workoutType", "Bike"), ("blocks", []),
])
def test_wrong_native_surface_or_type_rejected(wired, field, value):
    n, _, _ = wired
    n.items[0]["workout"][field] = value
    assert rename()["error_code"] == "PROVIDER_DRIFT"
    assert not n.posts


@pytest.mark.parametrize("mode,error", [
    ("denied", "AUTH_OR_PERMISSION_DENIED"),
    ("timeout_before", "AMBIGUOUS_WRITE"),
    ("unchanged", "READBACK_FAILED"),
    ("readback_error", "AMBIGUOUS_WRITE"),
    ("drift", "PROVIDER_DRIFT"),
    ("duplicate", "PROVIDER_DRIFT"),
])
def test_native_failure_never_reposts(wired, mode, error):
    n, _, _ = wired
    n.mode = mode
    assert rename()["error_code"] == error
    assert len(n.posts) == 1 and n.reads == 2


def test_ambiguous_success_reconciles_without_second_post(wired):
    n, _, _ = wired
    n.mode = "timeout_after"
    assert rename()["readback_verified"]
    assert len(n.posts) == 1 and n.reads == 2


def test_missing_or_duplicate_native_item(wired):
    n, _, _ = wired
    n.items = [template(903)]
    assert rename()["error_code"] == "NOT_FOUND"
    n.items = [template(), template()]
    assert rename()["error_code"] == "PROVIDER_DRIFT"
    assert not n.posts


def test_classic_route_verifies_saved_template(wired):
    n, c, sessions = wired
    c.items = [{"exerciseLibraryItemId": IID, "itemName": "Old",
                "totalTimePlanned": 1.0, "workoutTypeId": 2}]
    result = rename()
    assert result["success"] and result["readback_verified"]
    assert len(c.puts) == 1
    assert c.puts[0][1]["totalTimePlanned"] == 1.0
    assert c.puts[0][1]["itemName"] == "Forza | Richiamo 35'"
    assert not sessions and not n.posts


def test_classic_ack_without_matching_readback_is_not_success(wired):
    n, c, sessions = wired
    c.items = [{"exerciseLibraryItemId": IID, "itemName": "Old", "workoutTypeId": 2}]
    c.persist_puts = False

    result = rename()

    assert result["error_code"] == "LIBRARY_UPDATE_READBACK_MISMATCH"
    assert result["readback_verified"] is False
    assert len(c.puts) == 1
    assert not sessions and not n.posts


def test_classic_read_failure_never_falls_back(wired):
    n, c, sessions = wired
    c.deny = True
    assert rename()["isError"]
    assert not sessions and not n.posts and not c.puts


def test_full_native_library_reader_returns_exact_prescription(wired):
    n, c, _ = wired
    expected = copy.deepcopy(n.items[0])
    result = asyncio.run(library.tp_get_library_item(str(LID), str(IID)))
    assert result == {"item": expected, "kind": "native_strength"}
    assert not n.posts and not c.puts


def test_full_classic_library_reader_preserved(wired):
    n, c, sessions = wired
    item = {"exerciseLibraryItemId": IID, "itemName": "Classic"}
    c.items = [item]
    assert asyncio.run(library.tp_get_library_item(str(LID), str(IID))) == {"item": item}
    assert not sessions and not n.posts


def test_native_reader_rejects_wrong_surface(wired):
    n, _, _ = wired
    n.items[0]["workout"]["calendarId"] = 42
    result = asyncio.run(library.tp_get_library_item(str(LID), str(IID)))
    assert result["error_code"] == "PROVIDER_DRIFT"
    assert not n.posts


def test_native_reader_does_not_fallback_after_classic_error(wired):
    n, c, sessions = wired
    c.deny = True
    result = asyncio.run(library.tp_get_library_item(str(LID), str(IID)))
    assert result["isError"]
    assert not sessions and not n.posts


def test_rename_drift_reports_fields_and_applied_title_without_values(wired):
    n, _, _ = wired
    n.mode = "drift"
    result = rename()
    assert result["error_code"] == "PROVIDER_DRIFT"
    assert result["title_applied"] is True
    assert result["readback_verified"] is False
    assert result["changed_fields"] == [
        "workout.blocks[0].prescriptions[0].coachNotes"
    ]
    assert len(n.posts) == 1 and n.reads == 2


def test_native_diff_reports_missing_and_nested_fields():
    assert organization._native_difference_paths(
        {"blocks": [{"id": 1}], "duration": 30},
        {"blocks": [{"id": 2}], "new": None},
    ) == ["workout.blocks[0].id", "workout.duration", "workout.new"]


def test_observed_provider_timestamp_only_is_verified(wired):
    n, _, _ = wired
    n.items[0]["workout"]["lastUpdatedAt"] = "2026-12-06T08:55:02"
    before = copy.deepcopy(n.items)
    n.mode = "timestamp"
    result = rename()
    assert result["readback_verified"] is True
    assert result["provider_updated_fields"] == ["workout.lastUpdatedAt"]
    assert n.items[0]["workout"] == {
        **before[0]["workout"], "title": "Forza | Richiamo 35'",
        "lastUpdatedAt": "2026-12-06T09:04:03",
    }
    assert n.items[1] == before[1]
    assert len(n.posts) == 1 and n.reads == 2


@pytest.mark.parametrize("mode", [
    "timestamp_and_drift", "timestamp_backwards", "timestamp_invalid",
    "timestamp_missing", "timestamp_nested_id",
])
def test_timestamp_does_not_weaken_other_native_guards(wired, mode):
    n, _, _ = wired
    n.items[0]["workout"]["lastUpdatedAt"] = "2026-12-06T08:55:02"
    n.mode = mode
    result = rename()
    assert result["error_code"] == "PROVIDER_DRIFT"
    assert result["readback_verified"] is False
    assert len(n.posts) == 1 and n.reads == 2


def test_new_timestamp_without_baseline_is_not_assumed_safe(wired):
    n, _, _ = wired
    n.mode = "timestamp"
    result = rename()
    assert result["error_code"] == "PROVIDER_DRIFT"
    assert result["readback_verified"] is False


def test_same_wrapper_title_repairs_historical_embedded_title(wired):
    n, _, _ = wired
    n.items[0]["workout"]["title"] = "Legacy week-specific title"
    before = copy.deepcopy(n.items)
    result = rename("Forza | Old 35'")
    assert result["readback_verified"] is True
    assert result["already_current"] is False
    assert n.items[0]["workout"] == {
        **before[0]["workout"], "title": "Forza | Old 35'",
    }
    assert len(n.posts) == 1


def test_wrapper_only_save_does_not_pass(wired):
    n, _, _ = wired
    n.mode = "outer_only"
    result = rename()
    assert result["error_code"] == "PROVIDER_DRIFT"
    assert result["changed_fields"] == ["workout.title"]
    assert len(n.posts) == 1


def test_apply_rejects_mismatched_title_before_mutation(wired):
    n, c, _ = wired
    n.items[0]["workout"]["title"] = "Legacy week-specific title"
    result = asyncio.run(organization.schedule_native_strength_template(
        c, LID, IID, 777, "2027-01-01", False,
    ))
    assert result["error_code"] == "TEMPLATE_TITLE_MISMATCH"
    assert not n.posts


def test_native_instructions_only_preserves_title_and_prescription(wired):
    n, _, _ = wired
    before = copy.deepcopy(n.items)
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), description="Neutral reusable instruction",
    ))
    assert result["readback_verified"] is True
    assert n.items[0]["workout"] == {
        **before[0]["workout"], "instructions": "Neutral reusable instruction",
    }
    assert n.items[0]["title"] == before[0]["title"]
    assert n.items[1] == before[1]
    assert len(n.posts) == 1


def test_native_instructions_preserve_existing_video_link(wired):
    n, _, _ = wired
    n.items[0]["workout"]["instructions"] = "Example https://example.com/video"
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), description="Example without link",
    ))
    assert result["error_code"] == "EXERCISE_MEDIA_NOT_READY"
    assert not n.posts


def test_native_instructions_edit_never_accepts_block_drift(wired):
    n, _, _ = wired
    n.mode = "drift"
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), description="Neutral reusable instruction",
    ))
    assert result["error_code"] == "PROVIDER_DRIFT"
    assert len(n.posts) == 1


def test_native_full_list_is_paginated_and_exact(wired):
    n, _, _ = wired
    result = asyncio.run(library.tp_get_library_items(
        str(LID), native_strength=True, full_details=True, limit=1,
    ))
    assert result["total_count"] == 2 and result["next_offset"] == 1
    assert result["items"] == [n.items[0]]
    second = asyncio.run(library.tp_get_library_items(
        str(LID), native_strength=True, full_details=True, offset=1, limit=1,
    ))
    assert second["items"] == [n.items[1]]
    assert second["next_offset"] is None
    assert not n.posts


def test_classic_full_list_preserves_builder_and_sorts_by_id(wired):
    n, c, _ = wired
    c.items = [
        {"exerciseLibraryItemId": 903, "itemName": "B", "description": "B"},
        {"exerciseLibraryItemId": IID, "itemName": "A", "description": "A",
         "structure": {"structure": [{"type": "step"}]}},
    ]
    result = asyncio.run(library.tp_get_library_items(str(LID), full_details=True, limit=1))
    assert result["items"] == [c.items[1]]
    assert result["total_count"] == 2 and result["next_offset"] == 1
    assert not n.posts and not c.puts


@pytest.mark.parametrize("offset,limit", [(-1, 10), (0, 0), (0, -1)])
def test_bad_library_pagination_fails_without_read(wired, offset, limit):
    n, _, _ = wired
    result = asyncio.run(library.tp_get_library_items(
        str(LID), native_strength=True, full_details=True, offset=offset, limit=limit,
    ))
    assert result["error_code"] == "VALIDATION_ERROR"
    assert not n.reads and not n.posts


def test_description_only_does_not_silently_sync_a_title(wired):
    n, _, _ = wired
    n.items[0]["workout"]["title"] = "Legacy"
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), description="Neutral reusable instruction",
    ))
    assert result["error_code"] == "TEMPLATE_TITLE_MISMATCH"
    assert not n.posts
