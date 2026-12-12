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
        if self.mode.startswith("duration_compliance"):
            workout = self.items[0]["workout"]
            workout["lastUpdatedAt"] = "2026-12-06T09:04:03"
            workout["durationCompliancePercent"] = 0
            if self.mode == "duration_compliance_invalid":
                workout["durationCompliancePercent"] = 40
            elif self.mode == "duration_compliance_bool":
                workout["durationCompliancePercent"] = False
            elif self.mode == "duration_compliance_nested":
                workout["blocks"][0]["id"] = 999
            elif self.mode == "duration_compliance_bad_timestamp":
                workout["lastUpdatedAt"] = "not-a-timestamp"
            elif self.mode == "duration_compliance_wrong_duration":
                workout["prescribedDurationInSeconds"] = 1500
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


def test_native_library_duration_keeps_ids_and_complete_prescription(wired):
    n, _, _ = wired
    before = copy.deepcopy(n.items)
    preview = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), strength_duration_seconds=1800, dry_run=True,
    ))
    assert preview["provider_writes"] == 0
    assert n.items == before
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), strength_duration_seconds=1800,
    ))
    assert result["readback_verified"]
    before[0]["workout"]["prescribedDurationInSeconds"] = 1800
    assert n.items == before


def _missing_duration(n):
    n.items[0]["workout"].update(
        prescribedDurationInSeconds=None,
        durationCompliancePercent=None,
        lastUpdatedAt="2026-12-06T08:55:02",
    )


def test_first_native_duration_accepts_observed_compliance_initialization(wired):
    n, _, _ = wired
    _missing_duration(n)
    before = copy.deepcopy(n.items)
    n.mode = "duration_compliance"
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), strength_duration_seconds=1200,
    ))
    assert result["readback_verified"]
    assert result["provider_updated_fields"] == ["workout.durationCompliancePercent", "workout.lastUpdatedAt"]
    before[0]["workout"].update(
        prescribedDurationInSeconds=1200,
        durationCompliancePercent=0,
        lastUpdatedAt="2026-12-06T09:04:03",
    )
    assert n.items == before
    assert len(n.posts) == 1
    again = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), strength_duration_seconds=1200,
    ))
    assert again["already_current"] and len(n.posts) == 1


@pytest.mark.parametrize("mode", [
    "duration_compliance_invalid", "duration_compliance_bool", "duration_compliance_nested",
    "duration_compliance_bad_timestamp", "duration_compliance_wrong_duration",
])
def test_first_duration_does_not_allow_other_drift(wired, mode):
    n, _, _ = wired
    _missing_duration(n)
    n.mode = mode
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), strength_duration_seconds=1200,
    ))
    assert result["error_code"] == "PROVIDER_DRIFT"
    assert not result["readback_verified"] and len(n.posts) == 1


def test_duration_compliance_change_is_not_allowed_on_rename(wired):
    n, _, _ = wired
    _missing_duration(n)
    n.mode = "duration_compliance"
    result = rename()
    assert result["error_code"] == "PROVIDER_DRIFT"


def test_duration_compliance_change_is_not_allowed_when_duration_exists(wired):
    n, _, _ = wired
    _missing_duration(n)
    n.items[0]["workout"]["prescribedDurationInSeconds"] = 1800
    n.mode = "duration_compliance"
    result = asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), strength_duration_seconds=1200,
    ))
    assert result["error_code"] == "PROVIDER_DRIFT"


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

class NativeCreate(Native):
    async def post(self, url, headers, json):
        self.posts.append((url, copy.deepcopy(json)))
        if url.endswith("/workoutLibrary/items/copy"):
            if self.mode == "copy_denied":
                return SimpleNamespace(status_code=403, is_success=False)
            seed = copy.deepcopy(self.items[0])
            seed.update(id=904, title=json["title"])
            seed["workout"]["id"] = 125
            self.items.append(seed)
            if self.mode == "copy_timeout":
                raise httpx.ReadTimeout("uncertain")
            return SimpleNamespace(status_code=201, is_success=True)
        assert url.endswith("/workoutLibrary/save")
        if self.mode == "save_denied":
            return SimpleNamespace(status_code=403)
        target = copy.deepcopy(json)
        for block in target["workout"]["blocks"]:
            for prescription in block["prescriptions"]:
                prescription["exercise"]["videoUrl"] = "https://youtu.be/example"
        if self.mode == "save_drift":
            target["workout"]["blocks"][0]["prescriptions"][0]["sets"][0]["parameterValues"][0][
                "prescribedValue"
            ] = "99"
        self.items[-1] = target
        if self.mode == "save_timeout":
            raise httpx.ReadTimeout("uncertain")
        return SimpleNamespace(status_code=200)


@pytest.fixture
def wired_create(monkeypatch):
    native, classic = NativeCreate(), Classic()

    async def access(client):
        assert client is classic
        return OWNER, "test-token", None

    async def exercises(blocks, http, access):
        assert http is native
        return {"144": {"id": "144", "title": "Squat", "videoUrl": "https://youtu.be/example"}}

    monkeypatch.setattr(library, "TPClient", lambda: classic)
    monkeypatch.setattr(organization, "_access", access)
    monkeypatch.setattr(organization.strength, "_resolve_block_exercises", exercises)
    monkeypatch.setattr(organization.httpx, "AsyncClient", lambda **kwargs: native)
    return native, classic


def native_create(dry_run=None, **fields):
    return asyncio.run(library.tp_create_library_item(
        str(LID), "Forza | Squat 20'", strength_duration_seconds=1200,
        strength_blocks=[{"type": "SingleExercise", "title": "Squat",
                          "exercises": [{"id": "144", "notes": "Rest 60 s", "sets": [{"Reps": 6}]}]}],
        seed_library_id=str(LID), seed_item_id=str(IID), description="Controlled movement",
        dry_run=dry_run, **fields,
    ))


def test_native_library_creation_preview_is_default_and_read_only(wired_create):
    native, classic = wired_create
    result = native_create()
    assert result["preflight_verified"] and result["provider_writes"] == 0
    assert result["total_sets"] == 1
    assert not native.posts and not classic.puts


def test_native_library_creation_verifies_prescription_and_reuses_result(wired_create):
    native, classic = wired_create
    before = copy.deepcopy(native.items)
    result = native_create(False)
    again = native_create(False)
    assert result["created"] and result["verified"] and result["item_id"] == 904
    assert again["verified"] and not again["created"] and again["item_id"] == 904
    assert native.items[:-1] == before
    assert native.items[-1]["workout"]["prescribedDurationInSeconds"] == 1200
    assert native.items[-1]["workout"]["prescribedDate"] is None
    assert len(native.posts) == 2 and not classic.puts


@pytest.mark.parametrize("mode,code,posts", [
    ("copy_denied", "AUTH_OR_PERMISSION_DENIED", 1),
    ("copy_timeout", "COPY_UNVERIFIED", 1),
    ("save_denied", "AUTH_OR_PERMISSION_DENIED", 2),
    ("save_drift", "READBACK_FAILED", 2),
])
def test_native_library_creation_refuses_unverified_mutations(wired_create, mode, code, posts):
    native, _ = wired_create
    native.mode = mode
    result = native_create(False)
    assert result["error_code"] == code
    assert len(native.posts) == posts
    if mode in {"copy_timeout", "save_denied"}:
        assert native_create(False)["error_code"] == "NATIVE_CREATE_RECONCILIATION_REQUIRED"
        assert len(native.posts) == posts


def test_native_library_creation_reconciles_save_timeout_by_readback(wired_create):
    native, _ = wired_create
    native.mode = "save_timeout"
    assert native_create(False)["verified"]
    assert len(native.posts) == 2


def test_native_library_creation_rejects_foreign_library_and_mixed_input(wired_create):
    native, classic = wired_create
    assert native_create(False, sport_family_id=2)["error_code"] == "VALIDATION_ERROR"
    classic.owner = OWNER + 1
    assert native_create(False)["error_code"] == "PROTECTED_RESOURCE"
    assert not native.posts


def _measured_classic():
    return {
        "exerciseLibraryId": LID, "exerciseLibraryItemId": IID,
        "itemName": "Measured distance test", "workoutTypeId": 3,
        "totalTimePlanned": 55 / 60, "distancePlanned": 5000,
        "velocityPlanned": None, "description": "Measured 5 km, warm-up and cool-down.",
        "structure": {
            "primaryLengthMetric": "distance",
            "primaryIntensityMetric": "rpe",
            "primaryIntensityTargetOrRange": "range",
            "structure": [
                {"type": "step", "length": {"unit": "repetition", "value": 1},
                 "steps": [{"length": {"unit": "second", "value": 900},
                            "intensityClass": "warmUp", "targets": [{"minValue": 2, "maxValue": 3}]}]},
                {"type": "step", "length": {"unit": "repetition", "value": 1},
                 "steps": [{"length": {"unit": "meter", "value": 5000},
                            "intensityClass": "active", "targets": [{"minValue": 9, "maxValue": 10}]}]},
            ],
            "polyline": [[0, 0], [0.5, 1], [1, 0]],
        },
    }


def clear_duration(**fields):
    return asyncio.run(library.tp_update_library_item(
        str(LID), str(IID), clear_planned_duration=True, **fields,
    ))


def test_explicit_clear_duration_preview_write_and_replay(wired):
    native, classic, sessions = wired
    before = _measured_classic()
    classic.items = [copy.deepcopy(before)]
    preview = clear_duration(dry_run=True)
    assert preview["success"] and preview["provider_writes"] == 0
    assert preview["current_duration_hours"] == before["totalTimePlanned"]
    assert preview["planned_duration_hours"] is None
    assert classic.items == [before] and not classic.puts
    result = clear_duration()
    assert result["success"] and result["readback_verified"]
    assert classic.items == [{**before, "totalTimePlanned": None}]
    assert len(classic.puts) == 1 and not native.posts and not sessions
    again = clear_duration()
    assert again["already_current"] and again["readback_verified"]
    assert len(classic.puts) == 1


@pytest.mark.parametrize("delta", [
    {"distancePlanned": 6000},
    {"workoutTypeId": 1},
    {"velocityPlanned": 3.5},
    {"structure": None},
    {"exerciseLibraryId": 12345},
])
def test_clear_duration_requires_valid_measured_distance(wired, delta):
    native, classic, sessions = wired
    classic.items = [{**_measured_classic(), **delta}]
    result = clear_duration()
    assert result["error_code"] == "MEASURED_DISTANCE_REQUIRED"
    assert not classic.puts and not sessions and not native.posts


def test_clear_duration_rejects_conflicting_edit_and_native_route(wired):
    native, classic, sessions = wired
    classic.items = [_measured_classic()]
    assert clear_duration(duration_hours=1)["error_code"] == "VALIDATION_ERROR"
    classic.items = []
    assert clear_duration()["error_code"] == "MEASURED_DISTANCE_REQUIRED"
    assert not classic.puts and not sessions and not native.posts


def test_clear_duration_requires_owned_library(wired):
    native, classic, sessions = wired
    classic.items = [_measured_classic()]
    classic.owner = OWNER + 1
    assert clear_duration()["error_code"] == "FORBIDDEN_OR_NOT_FOUND"
    assert not classic.puts and not sessions and not native.posts


def test_clear_duration_readback_is_authoritative(wired):
    _, classic, _ = wired
    classic.items = [_measured_classic()]
    classic.persist_puts = False
    assert clear_duration()["error_code"] == "LIBRARY_UPDATE_READBACK_MISMATCH"
    assert len(classic.puts) == 1


def test_clear_duration_schema_and_handler(wired):
    from tp_mcp.server import _TOOLS_BY_NAME, _TOOL_HANDLERS

    _, classic, _ = wired
    classic.items = [_measured_classic()]
    schema = _TOOLS_BY_NAME["tp_update_library_item"].input_schema
    assert schema["properties"]["clear_planned_duration"]["type"] == "boolean"
    result = asyncio.run(_TOOL_HANDLERS["tp_update_library_item"]({
        "library_id": str(LID), "item_id": str(IID), "clear_planned_duration": True, "dry_run": True,
    }))
    assert result["success"] and result["provider_writes"] == 0
    assert result["planned_duration_hours"] is None and not classic.puts
