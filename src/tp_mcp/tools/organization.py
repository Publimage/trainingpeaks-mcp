"""Generic TrainingPeaks account organization primitives.

Provider-native organization only. No title-prefix simulation of folders.

Training Plan folders (current TP web provider contract):
  GET  /planfolder/v1/folder/all
  POST /planfolder/v1/folder
  PUT  /planfolder/v1/folder/{folderId}/name
  POST /planfolder/v1/command/assignplanstofolder
  POST /planfolder/v1/command/moveplansbetweenfolders
  POST /planfolder/v1/command/removeplansfromfolder

Every writer uses explicit provider readback and disables blind 401 retry on
the mutation request. Destructive folder deletion is intentionally NOT exposed
here because the TP UI contract deletes every plan inside the folder.
"""
from __future__ import annotations

from typing import Any
import asyncio
import copy
import hashlib
import json
import pathlib
import re
from datetime import date as calendar_date
from datetime import datetime, timedelta

import httpx

import tp_mcp.tools.plan_transfer_core as transfer_core
import tp_mcp.tools.strength as strength
from tp_mcp.client import TPClient
from tp_mcp.tools.strength import _access, _headers, STRENGTH_API_BASE
from tp_mcp.tools.exercise_media_gate import (
    ExerciseMediaGateError,
    assert_exercise_description_preserved,
    assert_exercise_media_ready,
    normalize_media_sport,
)

_PLAN_FOLDER_LIST = "/planfolder/v1/folder/all"
_PLAN_FOLDER_CREATE = "/planfolder/v1/folder"
_PLAN_FOLDER_RENAME = "/planfolder/v1/folder/{folder_id}/name"
_PLAN_FOLDER_ASSIGN = "/planfolder/v1/command/assignplanstofolder"
_PLAN_FOLDER_MOVE = "/planfolder/v1/command/moveplansbetweenfolders"
_PLAN_FOLDER_REMOVE = "/planfolder/v1/command/removeplansfromfolder"


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": message, **extra}


def _folder_id(row: dict[str, Any]) -> str | None:
    value = row.get("folderId", row.get("id"))
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _folder_name(row: dict[str, Any]) -> str:
    return str(row.get("folderName") or row.get("title") or row.get("name") or "")


def _folder_plan_ids(row: dict[str, Any]) -> list[int]:
    out: list[int] = []
    for value in row.get("planIds") or []:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


async def _read_folders(client: TPClient) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    response = await client.get(_PLAN_FOLDER_LIST)
    if response.is_error or not isinstance(response.data, list):
        return None, _error("API_ERROR", "Could not read Training Plan folders.")
    return [x for x in response.data if isinstance(x, dict)], None


async def _read_plans(client: TPClient) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    response = await client.get("/plans/v1/plans")
    if response.is_error or not isinstance(response.data, list):
        return None, _error("API_ERROR", "Could not read Training Plans.")
    return [x for x in response.data if isinstance(x, dict)], None


def _slim_folder(row: dict[str, Any], plans: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    ids = _folder_plan_ids(row)
    result: dict[str, Any] = {
        "folder_id": _folder_id(row),
        "name": _folder_name(row),
        "plan_ids": ids,
        "plan_count": len(ids),
    }
    if plans is not None:
        result["plans"] = [
            {"plan_id": pid, "title": plans.get(pid, {}).get("title")}
            for pid in ids
        ]
    return result


async def tp_list_plan_folders(include_plans: bool = True) -> dict[str, Any]:
    """List native Training Plan folders plus the virtual unfiled My Plans bucket."""
    async with TPClient() as client:
        folders, err = await _read_folders(client)
        if err:
            return err
        plans, err = await _read_plans(client)
        if err:
            return err
        by_id = {int(p["planId"]): p for p in plans if p.get("planId") is not None}
        folder_rows = [_slim_folder(x, by_id if include_plans else None) for x in folders]
        assigned = {pid for row in folder_rows for pid in row["plan_ids"]}
        my_ids = sorted(set(by_id) - assigned)
        my_plans: dict[str, Any] = {
            "folder_id": "my_plans",
            "name": "My Plans",
            "virtual": True,
            "plan_ids": my_ids,
            "plan_count": len(my_ids),
        }
        if include_plans:
            my_plans["plans"] = [{"plan_id": pid, "title": by_id[pid].get("title")} for pid in my_ids]
        return {
            "folders": folder_rows,
            "my_plans": my_plans,
            "folder_count": len(folder_rows),
            "total_plan_count": len(by_id),
        }


async def tp_create_plan_folder(name: str) -> dict[str, Any]:
    """Create one native Training Plan folder, idempotent by exact folder name."""
    name = (name or "").strip()
    if not name:
        return _error("VALIDATION_ERROR", "Folder name must not be empty.")
    async with TPClient() as client:
        before, err = await _read_folders(client)
        if err:
            return err
        matches = [x for x in before if _folder_name(x) == name]
        if len(matches) > 1:
            return _error("AMBIGUOUS_TARGET", f"More than one folder is named {name!r}.")
        if len(matches) == 1:
            row = _slim_folder(matches[0])
            return {"verified": True, "created": False, "folder": row}

        try:
            response = await client._request(
                "POST", _PLAN_FOLDER_CREATE,
                json={"folderName": name}, _retry_on_401=False,
            )
        except Exception:
            after, read_err = await _read_folders(client)
            if read_err:
                return _error("AMBIGUOUS_WRITE", "Folder create outcome is ambiguous; readback failed.")
            matches = [x for x in after if _folder_name(x) == name]
            if len(matches) == 1:
                return {"verified": True, "created": True, "recovered_from_ambiguous_response": True,
                        "folder": _slim_folder(matches[0])}
            return _error("AMBIGUOUS_WRITE", "Folder create outcome could not be verified; do not retry blindly.")

        after, read_err = await _read_folders(client)
        if read_err:
            return _error("READBACK_FAILED", "Folder create returned but provider readback failed.")
        matches = [x for x in after if _folder_name(x) == name]
        if len(matches) != 1:
            return _error("READBACK_FAILED", "Created folder was not uniquely present on provider readback.")
        if response.is_error:
            return {"verified": True, "created": True, "provider_response_error": True,
                    "folder": _slim_folder(matches[0])}
        return {"verified": True, "created": True, "folder": _slim_folder(matches[0])}


async def tp_rename_plan_folder(folder_id: str, name: str) -> dict[str, Any]:
    """Rename a native Training Plan folder and verify by provider readback."""
    fid = str(folder_id or "").strip()
    name = (name or "").strip()
    if not fid or fid == "my_plans":
        return _error("VALIDATION_ERROR", "A real custom folder_id is required.")
    if not name:
        return _error("VALIDATION_ERROR", "Folder name must not be empty.")
    async with TPClient() as client:
        before, err = await _read_folders(client)
        if err:
            return err
        source = next((x for x in before if _folder_id(x) == fid), None)
        if source is None:
            return _error("NOT_FOUND", f"No Training Plan folder {fid}.")
        if any(_folder_name(x) == name and _folder_id(x) != fid for x in before):
            return _error("ALREADY_EXISTS", f"Another Training Plan folder is already named {name!r}.")
        old = _folder_name(source)
        if old == name:
            return {"verified": True, "changed": False, "folder": _slim_folder(source)}
        try:
            response = await client._request(
                "PUT", _PLAN_FOLDER_RENAME.format(folder_id=fid),
                json={"folderName": name}, _retry_on_401=False,
            )
        except Exception:
            response = None
        after, read_err = await _read_folders(client)
        if read_err:
            return _error("READBACK_FAILED", "Folder rename outcome could not be read back; do not retry blindly.")
        updated = next((x for x in after if _folder_id(x) == fid), None)
        if updated is None or _folder_name(updated) != name:
            code = "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED"
            return _error(code, "Folder rename was not verified; do not retry blindly.")
        return {"verified": True, "changed": True, "old_name": old, "folder": _slim_folder(updated)}


async def tp_move_training_plans(plan_ids: list[int], to_folder_id: str) -> dict[str, Any]:
    """Move exact Training Plans to a custom folder or to virtual my_plans."""
    if not isinstance(plan_ids, list) or not plan_ids:
        return _error("VALIDATION_ERROR", "plan_ids must be a non-empty list.")
    try:
        ids = sorted(set(int(x) for x in plan_ids))
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "Every plan_id must be numeric.")
    destination = str(to_folder_id or "").strip()
    if not destination:
        return _error("VALIDATION_ERROR", "to_folder_id is required; use 'my_plans' for the root bucket.")

    async with TPClient() as client:
        plans, err = await _read_plans(client)
        if err:
            return err
        by_id = {int(p["planId"]): p for p in plans if p.get("planId") is not None}
        missing = [pid for pid in ids if pid not in by_id]
        if missing:
            return _error("NOT_FOUND", f"Unknown Training Plan IDs: {missing}.", missing_plan_ids=missing)

        folders, err = await _read_folders(client)
        if err:
            return err
        by_folder = {_folder_id(x): x for x in folders if _folder_id(x)}
        if destination != "my_plans" and destination not in by_folder:
            return _error("NOT_FOUND", f"No Training Plan folder {destination}.")

        current_for: dict[int, str | None] = {}
        for pid in ids:
            memberships = [fid for fid, row in by_folder.items() if pid in _folder_plan_ids(row)]
            if len(memberships) > 1:
                return _error("PROVIDER_DRIFT", f"Plan {pid} appears in multiple folders.", plan_id=pid)
            current_for[pid] = memberships[0] if memberships else None

        mutations: list[dict[str, Any]] = []

        async def provider_membership() -> dict[int, str | None] | None:
            rb, read_err = await _read_folders(client)
            if read_err:
                return None
            mapping: dict[int, str | None] = {pid: None for pid in ids}
            for row in rb:
                fid = _folder_id(row)
                for pid in _folder_plan_ids(row):
                    if pid in mapping:
                        if mapping[pid] is not None and mapping[pid] != fid:
                            return None
                        mapping[pid] = fid
            return mapping

        async def mutate(method_path: str, payload: dict[str, Any],
                         expected: dict[int, str | None], label: str) -> dict[str, Any] | None:
            try:
                response = await client._request(
                    "POST", method_path, json=payload, _retry_on_401=False,
                )
            except Exception:
                response = None
            observed = await provider_membership()
            if observed is None:
                return _error("AMBIGUOUS_WRITE", f"{label} outcome could not be read back; do not retry blindly.")
            if any(observed.get(pid) != target for pid, target in expected.items()):
                code = "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED"
                return _error(code, f"{label} was not verified; do not retry blindly.",
                              observed={str(k): v for k, v in observed.items()})
            mutations.append({"operation": label, "plan_ids": sorted(expected), "verified": True})
            return None

        expected_dest = None if destination == "my_plans" else destination
        if destination == "my_plans":
            sources = sorted({fid for fid in current_for.values() if fid is not None})
            for source in sources:
                moving = [pid for pid, fid in current_for.items() if fid == source]
                err_result = await mutate(
                    _PLAN_FOLDER_REMOVE,
                    {"folderId": source, "planIds": moving},
                    {pid: None for pid in moving},
                    "remove_plans_from_folder",
                )
                if err_result:
                    return err_result
        else:
            unfiled = [pid for pid, fid in current_for.items() if fid is None]
            if unfiled:
                err_result = await mutate(
                    _PLAN_FOLDER_ASSIGN,
                    {"folderId": destination, "planIds": unfiled},
                    {pid: destination for pid in unfiled},
                    "assign_plans_to_folder",
                )
                if err_result:
                    return err_result
            sources = sorted({fid for fid in current_for.values()
                              if fid is not None and fid != destination})
            for source in sources:
                moving = [pid for pid, fid in current_for.items() if fid == source]
                err_result = await mutate(
                    _PLAN_FOLDER_MOVE,
                    {"fromFolder": source, "toFolder": destination, "planIds": moving},
                    {pid: destination for pid in moving},
                    "move_plans_between_folders",
                )
                if err_result:
                    return err_result

        final = await provider_membership()
        if final is None:
            return _error("READBACK_FAILED", "Final folder membership readback failed.")
        if any(final.get(pid) != expected_dest for pid in ids):
            return _error("READBACK_FAILED", "Final Training Plan folder membership is not exact.")
        return {
            "verified": True,
            "plan_ids": ids,
            "destination_folder_id": destination,
            "mutations": mutations,
            "no_op_plan_ids": sorted(pid for pid, fid in current_for.items()
                                     if fid == expected_dest),
        }


async def tp_rename_training_plan(plan_id: int | str, title: str) -> dict[str, Any]:
    """Rename one Training Plan with title-only provider PUT and full detail readback."""
    try:
        pid = int(plan_id)
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "plan_id must be numeric.")
    title = (title or "").strip()
    if not title:
        return _error("VALIDATION_ERROR", "title must not be empty.")
    async with TPClient() as client:
        before = await client.get(f"/plans/v1/plans/{pid}")
        if before.is_error or not isinstance(before.data, dict):
            return _error("NOT_FOUND", f"Training Plan {pid} was not found.")
        original = before.data
        old_title = str(original.get("title") or "")
        if old_title == title:
            return {"verified": True, "changed": False, "plan_id": pid, "title": title}
        baseline = {k: v for k, v in original.items() if k != "title"}
        try:
            response = await client._request(
                "PUT", f"/plans/v1/plans/{pid}",
                json={"planId": pid, "title": title}, _retry_on_401=False,
            )
        except Exception:
            response = None
        after = await client.get(f"/plans/v1/plans/{pid}")
        if after.is_error or not isinstance(after.data, dict):
            return _error("AMBIGUOUS_WRITE", "Training Plan rename outcome could not be read back; do not retry blindly.")
        if after.data.get("title") != title:
            code = "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED"
            return _error(code, "Training Plan rename was not verified; do not retry blindly.")
        if {k: v for k, v in after.data.items() if k != "title"} != baseline:
            return _error("PROVIDER_DRIFT", "Training Plan metadata changed beyond the requested title.")
        return {"verified": True, "changed": True, "plan_id": pid,
                "old_title": old_title, "title": title}


async def tp_copy_training_plan(
    plan_id: int | str,
    title: str,
) -> dict[str, Any]:
    """Copy one Training Plan with the provider-native async copy command.

    The mutation is never blindly retried. A missing/ambiguous POST response is
    reconciled against the provider inventory by the exact requested title.
    """
    try:
        pid = int(plan_id)
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "plan_id must be numeric.")
    title = (title or "").strip()
    if not title:
        return _error("VALIDATION_ERROR", "title must not be empty.")
    if len(title) > 100:
        return _error("VALIDATION_ERROR", "title must be at most 100 characters.")

    async with TPClient() as client:
        plans_before, err = await _read_plans(client)
        if err:
            return err
        source_row = next((p for p in plans_before if p.get("planId") == pid), None)
        if source_row is None:
            return _error("NOT_FOUND", f"Training Plan {pid} was not found.")
        if any((p.get("title") or "").strip() == title for p in plans_before):
            return _error("ALREADY_EXISTS", f"A Training Plan is already named {title!r}.")

        source = await client.get(f"/plans/v1/plans/{pid}")
        if source.is_error or not isinstance(source.data, dict):
            return _error("NOT_FOUND", f"Training Plan {pid} details could not be read.")

        payload = {"planId": pid, "title": title, "planData": source.data}
        try:
            response = await client._request(
                "POST", "/plans/v1/commands/copyplan",
                json=payload, _retry_on_401=False,
            )
        except Exception:
            response = None

        async def copied_row() -> dict[str, Any] | None:
            rows, read_err = await _read_plans(client)
            if read_err:
                return None
            matches = [p for p in rows if (p.get("title") or "").strip() == title]
            if len(matches) != 1:
                return None
            return matches[0]

        new_id: int | None = None
        if response is not None and not response.is_error and isinstance(response.data, dict):
            candidate = response.data.get("planId") or response.data.get("id")
            if isinstance(candidate, int) and candidate > 0:
                new_id = candidate
        if new_id is None:
            row = await copied_row()
            if row is None:
                return _error(
                    "AMBIGUOUS_WRITE",
                    "Training Plan copy outcome could not be reconciled; do not retry blindly.",
                )
            candidate = row.get("planId")
            if isinstance(candidate, int) and candidate > 0:
                new_id = candidate
        if new_id is None or new_id == pid:
            return _error("READBACK_FAILED", "Copied Training Plan ID was not trustworthy.")

        status_seen: list[Any] = []
        for _ in range(10):
            status_response = await client.get(f"/plans/v1/plans/{new_id}/planCopyStatus")
            if not status_response.is_error:
                data = status_response.data
                status = data.get("status") if isinstance(data, dict) else data
                status_seen.append(status)
                if status == 2:
                    break
            await asyncio.sleep(1)

        copied = await client.get(f"/plans/v1/plans/{new_id}")
        if copied.is_error or not isinstance(copied.data, dict):
            return _error("READBACK_FAILED", "Copied Training Plan details could not be read.")
        data = copied.data
        if data.get("planId") != new_id or data.get("title") != title:
            return _error("READBACK_FAILED", "Copied Training Plan identity/title mismatch.")
        if data.get("weekCount") != source.data.get("weekCount"):
            return _error("PROVIDER_DRIFT", "Copied Training Plan week count differs from source.")
        if data.get("workoutCount") != source.data.get("workoutCount"):
            return _error("PROVIDER_DRIFT", "Copied Training Plan workout count differs from source.")
        if data.get("isPublic") is not False or data.get("price") not in (None, 0, 0.0):
            return _error("PROVIDER_DRIFT", "Copied Training Plan is not private and unpriced.")

        return {
            "verified": True,
            "source_plan_id": pid,
            "plan_id": new_id,
            "title": title,
            "copy_status_seen": status_seen,
            "route": "/plans/v1/commands/copyplan",
            "status_route": "/plans/v1/plans/{plan_id}/planCopyStatus",
        }


async def tp_delete_training_plan(
    plan_id: int | str,
    expected_title: str,
) -> dict[str, Any]:
    """Delete one private, unpriced Training Plan after exact-title preflight.

    Whole-plan detail GET can remain stale immediately after deletion on the
    provider, so the authoritative readback is absence from /plans/v1/plans.
    """
    try:
        pid = int(plan_id)
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "plan_id must be numeric.")
    title = (expected_title or "").strip()
    if not title:
        return _error("VALIDATION_ERROR", "expected_title must not be empty.")

    async with TPClient() as client:
        before, err = await _read_plans(client)
        if err:
            return err
        row = next((p for p in before if p.get("planId") == pid), None)
        if row is None:
            return {"verified": True, "deleted": False, "already_absent": True, "plan_id": pid}
        if (row.get("title") or "").strip() != title:
            return _error(
                "PRECONDITION_FAILED",
                "Training Plan title does not match expected_title; deletion blocked.",
                actual_title=row.get("title"),
            )
        if row.get("isPublic") is not False:
            return _error("FORBIDDEN", "Public Training Plans cannot be deleted by this generic tool.")
        if row.get("price") not in (None, 0, 0.0):
            return _error("FORBIDDEN", "Priced Training Plans cannot be deleted by this generic tool.")

        try:
            response = await client._request(
                "DELETE", f"/plans/v1/plans/{pid}", _retry_on_401=False,
            )
        except Exception:
            response = None

        after, read_err = await _read_plans(client)
        if read_err:
            return _error(
                "AMBIGUOUS_WRITE",
                "Training Plan delete outcome could not be read back; do not retry blindly.",
            )
        survivor = next((p for p in after if p.get("planId") == pid), None)
        if survivor is not None:
            code = "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED"
            return _error(code, "Training Plan still appears in provider inventory; do not retry blindly.")

        return {
            "verified": True,
            "deleted": True,
            "plan_id": pid,
            "title": title,
            "recovered_from_ambiguous_response": bool(response is None or response.is_error),
            "route": "/plans/v1/plans/{plan_id}",
        }


async def tp_move_athletes_between_groups(
    from_group_id: str,
    to_group_id: str,
    athlete_ids: list[int],
) -> dict[str, Any]:
    """Move athletes between TP coach tags: add+verify destination, then remove+verify source."""
    try:
        source_id = int(from_group_id)
        dest_id = int(to_group_id)
        ids = sorted(set(int(x) for x in athlete_ids))
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "Group and athlete IDs must be numeric.")
    if not ids:
        return _error("VALIDATION_ERROR", "athlete_ids must be non-empty.")
    if source_id == dest_id:
        return _error("VALIDATION_ERROR", "Source and destination groups must differ.")

    async with TPClient() as client:
        user = await client._get_user_data()
        if not user or not user.get("personId"):
            return _error("AUTH_INVALID", "Could not resolve coach account.")
        coach_id = int(user["personId"])
        read_path = f"/coaches/v2/coaches/{coach_id}/tags"

        async def tags():
            r = await client.get(read_path)
            if r.is_error or not isinstance(r.data, list):
                return None
            return [x for x in r.data if isinstance(x, dict)]

        before = await tags()
        if before is None:
            return _error("API_ERROR", "Could not read athlete groups.")
        source = next((x for x in before if x.get("id") == source_id), None)
        dest = next((x for x in before if x.get("id") == dest_id), None)
        if source is None or dest is None:
            return _error("NOT_FOUND", "Source or destination athlete group was not found.")
        if source.get("isDefault") or dest.get("isDefault"):
            return _error("FORBIDDEN", "Moving membership to/from the default group is not supported.")
        source_members = {int(x) for x in source.get("athleteIds") or []}
        missing_source = sorted(set(ids) - source_members)
        if missing_source:
            return _error("PRECONDITION_FAILED", "Some athletes are not in the source group.",
                          missing_from_source=missing_source)

        added_now: list[int] = []
        dest_members = {int(x) for x in dest.get("athleteIds") or []}
        for aid in ids:
            if aid in dest_members:
                continue
            try:
                resp = await client._request(
                    "POST", f"/coaches/v1/coaches/{coach_id}/tags/{dest_id}/athletes",
                    json={"Value": aid}, _retry_on_401=False,
                )
            except Exception:
                resp = None
            rb = await tags()
            current_dest = next((x for x in rb or [] if x.get("id") == dest_id), None)
            verified = current_dest is not None and aid in {int(x) for x in current_dest.get("athleteIds") or []}
            if not verified:
                return _error("AMBIGUOUS_WRITE" if resp is None else "READBACK_FAILED",
                              f"Destination membership for athlete {aid} was not verified; source was not changed.")
            added_now.append(aid)

        removed: list[int] = []
        for aid in ids:
            try:
                resp = await client._request(
                    "DELETE",
                    f"/coaches/v1/coaches/{coach_id}/tags/{source_id}/athletes/{aid}",
                    _retry_on_401=False,
                )
            except Exception:
                resp = None
            rb = await tags()
            current_source = next((x for x in rb or [] if x.get("id") == source_id), None)
            gone = current_source is not None and aid not in {int(x) for x in current_source.get("athleteIds") or []}
            if not gone:
                return _error("AMBIGUOUS_WRITE" if resp is None else "READBACK_FAILED",
                              f"Source removal for athlete {aid} was not verified.",
                              destination_membership_already_verified=True)
            removed.append(aid)

        final = await tags()
        fs = next((x for x in final or [] if x.get("id") == source_id), None)
        fd = next((x for x in final or [] if x.get("id") == dest_id), None)
        if fs is None or fd is None:
            return _error("READBACK_FAILED", "Final athlete-group readback failed.")
        sm = {int(x) for x in fs.get("athleteIds") or []}
        dm = {int(x) for x in fd.get("athleteIds") or []}
        if any(a in sm or a not in dm for a in ids):
            return _error("READBACK_FAILED", "Final athlete-group membership is not exact.")
        return {"verified": True, "athlete_ids": ids,
                "from_group_id": source_id, "to_group_id": dest_id,
                "added_to_destination": added_now, "removed_from_source": removed}


# ---------------------------------------------------------------------------
# Workout Library organization
# ---------------------------------------------------------------------------

_CLASSIC_LIBS = "/exerciselibrary/v2/libraries"
_CLASSIC_ITEMS_READ = "/exerciselibrary/v2/libraries/{library_id}/items"
_CLASSIC_LIBRARY_NAME = "/exerciselibrary/v1/libraries/{library_id}/name"
_CLASSIC_ITEM = "/exerciselibrary/v1/libraries/{library_id}/items/{item_id}"
_CLASSIC_ITEMS_CREATE = "/exerciselibrary/v1/libraries/{library_id}/items"

_NATIVE_READ = "/rx/activity/v1/libraryContent/workoutLibrary/{library_id}"
_NATIVE_COPY = "/rx/activity/v1/LibraryContent/workoutLibrary/items/copy"
_NATIVE_SAVE = "/rx/activity/v1/libraryContent/workoutLibrary/save"
_NATIVE_DELETE = "/rx/activity/v1/libraryContent/workoutLibrary/items/{item_id}"
_NATIVE_CREATE_LOCK = asyncio.Lock()


def _library_id(row: dict[str, Any]) -> int | None:
    value = row.get("exerciseLibraryId", row.get("id"))
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _classic_item_id(row: dict[str, Any]) -> int | None:
    value = row.get("exerciseLibraryItemId", row.get("id"))
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _native_item_id(row: dict[str, Any]) -> int | None:
    try:
        return int(row.get("id"))
    except (TypeError, ValueError):
        return None


def _native_items(raw: Any) -> list[dict[str, Any]]:
    data = raw.get("data") if isinstance(raw, dict) else raw
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def _native_semantic(item: dict[str, Any]) -> dict[str, Any]:
    workout = item.get("workout") if isinstance(item.get("workout"), dict) else {}
    blocks = workout.get("blocks") or []
    return {
        "id": _native_item_id(item),
        "title": item.get("title"),
        "workoutLibraryItemType": item.get("workoutLibraryItemType"),
        "workoutType": workout.get("workoutType"),
        "instructions": workout.get("instructions"),
        "blocks": blocks,
        "block_prescription_counts": [
            len(block.get("prescriptions") or [])
            for block in blocks
            if isinstance(block, dict)
        ],
    }


async def _read_library_inventory(
    client: TPClient,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    response = await client.get(_CLASSIC_LIBS)
    if response.is_error or not isinstance(response.data, list):
        return None, _error("API_ERROR", "Could not read Workout Libraries.")
    return [x for x in response.data if isinstance(x, dict)], None


def _owned_library(
    libraries: list[dict[str, Any]],
    library_id: int,
    owner_id: int,
) -> dict[str, Any] | None:
    return next(
        (
            x for x in libraries
            if _library_id(x) == library_id
            and x.get("ownerId") == owner_id
            and not x.get("isDefaultContent", False)
        ),
        None,
    )


async def _read_classic_items(
    client: TPClient,
    library_id: int,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    response = await client.get(_CLASSIC_ITEMS_READ.format(library_id=library_id))
    if response.is_error or not isinstance(response.data, list):
        return None, _error("API_ERROR", f"Could not read Workout Library {library_id}.")
    return [x for x in response.data if isinstance(x, dict)], None


async def tp_rename_library(library_id: int | str, name: str) -> dict[str, Any]:
    """Rename one coach-owned Workout Library with provider readback."""
    try:
        lid = int(library_id)
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "library_id must be numeric.")
    name = (name or "").strip()
    if not name:
        return _error("VALIDATION_ERROR", "Library name must not be empty.")

    async with TPClient() as client:
        user = await client._get_user_data()
        if not user or not user.get("personId"):
            return _error("AUTH_INVALID", "Could not resolve coach account.")
        owner = int(user["personId"])
        libraries, err = await _read_library_inventory(client)
        if err:
            return err
        source = _owned_library(libraries, lid, owner)
        if source is None:
            return _error("FORBIDDEN_OR_NOT_FOUND", "Library is not a mutable coach-owned library.")
        old = str(source.get("libraryName") or "")
        if old == name:
            return {"verified": True, "changed": False, "library_id": lid, "name": name}
        if any(
            x.get("ownerId") == owner
            and _library_id(x) != lid
            and str(x.get("libraryName") or "") == name
            for x in libraries
        ):
            return _error("ALREADY_EXISTS", f"Another coach-owned library is already named {name!r}.")

        try:
            response = await client._request(
                "PUT",
                _CLASSIC_LIBRARY_NAME.format(library_id=lid),
                json={"value": name},
                _retry_on_401=False,
            )
        except Exception:
            response = None

        after, read_err = await _read_library_inventory(client)
        if read_err:
            return _error("AMBIGUOUS_WRITE", "Library rename outcome could not be read back; do not retry blindly.")
        updated = next((x for x in after if _library_id(x) == lid), None)
        if updated is None or str(updated.get("libraryName") or "") != name:
            return _error(
                "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                "Library rename was not verified; do not retry blindly.",
            )
        return {"verified": True, "changed": True, "library_id": lid, "old_name": old, "name": name}


async def _native_session(
    client: TPClient,
) -> tuple[httpx.AsyncClient | None, dict[str, str] | None, dict[str, Any] | None]:
    _, token, error = await _access(client)
    if error or not token:
        return None, None, _error("AUTH_INVALID", "Could not authenticate the native Strength library service.")
    http = httpx.AsyncClient(timeout=25, follow_redirects=False)
    return http, _headers(token), None


async def _read_native_items_http(
    http: httpx.AsyncClient,
    headers: dict[str, str],
    library_id: int,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    try:
        response = await http.get(
            STRENGTH_API_BASE + _NATIVE_READ.format(library_id=library_id),
            headers=headers,
        )
    except httpx.RequestError:
        return None, _error("NETWORK_ERROR", f"Could not read native Strength library {library_id}.")
    if response.status_code != 200:
        return None, _error(
            "API_ERROR",
            f"Native Strength library read failed with HTTP {response.status_code}.",
        )
    try:
        raw = response.json()
    except ValueError:
        return None, _error("API_ERROR", "Native Strength library returned invalid JSON.")
    rows = raw.get("data") if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None, _error("API_ERROR", "Native Strength library returned an invalid inventory.")
    return rows, None


def _prescribed_blocks(value: Any) -> Any:
    """Compare native prescriptions without generated instance and display fields."""
    if isinstance(value, list):
        return [_prescribed_blocks(row) for row in value]
    if not isinstance(value, dict):
        return value
    return {
        key: {k: v for k, v in item.items() if k != "canEdit"}
        if key == "exercise" and isinstance(item, dict) else _prescribed_blocks(item)
        for key, item in value.items()
        if key not in {
            "id", "executedValue", "isComplete", "compliancePercent", "complianceState",
            "setOrigin", "setSummaryTemplate",
        } and not (key in {"coachNotes", "range"} and item is None)
    }


def _copy_receipt_dir() -> pathlib.Path:
    return pathlib.Path.home() / ".local" / "share" / "tp-mcp" / "native-library-transfers"


async def _native_slot_inventory(
    http: httpx.AsyncClient, headers: dict[str, str], list_url: str, date: str,
) -> list[dict[str, Any]] | None:
    try:
        response = await http.get(list_url, headers=headers)
        raw = response.json() if response.status_code == 200 else None
        rows = raw.get("data") if isinstance(raw, dict) else raw
    except (httpx.RequestError, ValueError):
        return None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    if any(not str(row.get("id") or "").isdigit() or not row.get("prescribedDate") for row in rows):
        return None
    slot = [row for row in rows if str(row["prescribedDate"])[:10] == date]
    return slot if len({str(row["id"]) for row in slot}) == len(slot) else None


def _native_copy_differences(
    source: dict[str, Any], target: dict[str, Any], calendar_id: int, date: str, workout_id: str,
) -> list[str]:
    expected = {
        "id": workout_id, "calendarId": str(calendar_id), "prescribedDate": date,
        "workoutType": "StructuredStrength", "title": source.get("title"),
        "instructions": source.get("instructions") or None,
        "prescribedDurationInSeconds": source.get("prescribedDurationInSeconds"),
        "prescribedTss": source.get("prescribedTss"),
        "prescribedIntensityFactor": source.get("prescribedIntensityFactor"),
    }
    actual = {key: target.get(key) for key in expected}
    actual.update(id=str(actual["id"]), calendarId=str(actual["calendarId"]),
                  prescribedDate=str(actual["prescribedDate"])[:10], instructions=actual["instructions"] or None)
    differences = [key for key, value in expected.items() if actual[key] != value]
    if _prescribed_blocks(target.get("blocks")) != _prescribed_blocks(source.get("blocks")):
        differences.append("blocks")
    for key in ("files", "attachments", "completedDateTime", "executedDurationInSeconds"):
        if target.get(key):
            differences.append(key)
    return differences


async def schedule_native_strength_template(
    client: TPClient, library_id: int, item_id: int, athlete_id: int | None, date: str, dry_run: bool,
    plan_id: int | None = None,
    week: int | None = None,
    weekday: int | None = None,
) -> dict[str, Any]:
    http, headers, err = await _native_session(client)
    if err or http is None or headers is None:
        return err or _error("AUTH_INVALID", "Native library session unavailable.")
    root = strength._NATIVE_ACTIVITY
    destination_id = athlete_id
    list_url = f"{root}/workouts/calendar/{athlete_id}/{date}/{date}"
    write_url = f"{root}/libraryContent/workoutLibrary/applyToCalendar"
    if plan_id is not None:
        plan = await client.get(f"/plans/v1/plans/{plan_id}")
        metadata = plan.data if not plan.is_error and isinstance(plan.data, dict) else {}
        destination_id = metadata.get("planPersonId")
        if str(metadata.get("planId")) != str(plan_id) or type(destination_id) is not int or destination_id <= 0:
            await http.aclose()
            return _error("PLAN_UNAVAILABLE", "Could not verify the Training Plan identity.")
        try:
            first = calendar_date.fromisoformat(str(metadata.get("startDate"))[:10])
        except ValueError:
            await http.aclose()
            return _error("PLAN_ANCHOR_UNAVAILABLE", "TrainingPeaks did not provide a technical plan anchor.")
        assert week is not None and weekday is not None
        monday = first - timedelta(days=first.weekday())
        slot = monday + timedelta(weeks=week - 1, days=weekday)
        date = slot.isoformat()
        end = slot + timedelta(days=1)
        list_url = f"{root}/plans/{plan_id}/workouts/{date}/{end}"
        write_url = f"{root}/plans/{plan_id}/workouts/applyFromLibraryItem"
    if destination_id is None:
        await http.aclose()
        return _error("VALIDATION_ERROR", "Select an athlete calendar or a Training Plan.")
    async with http:
        rows, err = await _read_native_items_http(http, headers, library_id)
        if err:
            return err
        matches = [row for row in rows or [] if _native_item_id(row) == item_id]
        if len(matches) != 1:
            return _error("NOT_FOUND", "Could not resolve the exact native template in this library.")
        template = matches[0]
        source = template.get("workout") or {}
        title = template.get("title") or source.get("title")
        if source.get("workoutType") != "StructuredStrength" or not source.get("blocks") or not title:
            return _error("UNSUPPORTED_TEMPLATE", "The template is missing its native Strength prescription.")
        if source.get("title") != title:
            return _error("TEMPLATE_TITLE_MISMATCH",
                          "Synchronize the library and embedded workout titles before applying this template.",
                          library_id=library_id, item_id=item_id, title=title)
        if source.get("files") or source.get("attachments") or source.get("executedDurationInSeconds"):
            return _error("UNSUPPORTED_TEMPLATE", "This route cannot faithfully transfer workout files or history.")
        result = {"library_id": library_id, "item_id": item_id, "athlete_id": athlete_id,
                  "plan_id": plan_id, "date": date, "title": title, "dry_run": dry_run}
        if plan_id is not None:
            result.pop("date")
            result.update(week=week, weekday=weekday)
        scope = json.dumps([plan_id, str(destination_id), date, title.casefold()], ensure_ascii=False)
        key = hashlib.sha256(scope.encode()).hexdigest()
        directory = _copy_receipt_dir()
        path = directory / f"{key}.json"
        try:
            if dry_run:
                return await _apply_native_template(
                    http, headers, source, result, destination_id, date, list_url, write_url, path,
                )
            with transfer_core._locked(directory, key):
                return await _apply_native_template(
                    http, headers, source, result, destination_id, date, list_url, write_url, path,
                )
        except transfer_core.TransferError as exc:
            return _error(exc.code, str(exc))
        except (OSError, ValueError, TypeError):
            return _error("TRANSFER_STATE_UNAVAILABLE", "Could not verify the native transfer receipt.")


async def _apply_native_template(
    http: httpx.AsyncClient, headers: dict[str, str], source: dict[str, Any], result: dict[str, Any],
    destination_id: int, date: str, list_url: str, write_url: str, receipt_path: pathlib.Path,
) -> dict[str, Any]:
    binding = {key: result[key] for key in ("library_id", "item_id", "athlete_id", "plan_id")}
    rows = await _native_slot_inventory(http, headers, list_url, date)
    if rows is None:
        return _error("PREFLIGHT_UNAVAILABLE", "Could not verify the destination calendar.")
    baseline = {str(row["id"]) for row in rows}
    receipt = (transfer_core._read_journal(receipt_path)
               if receipt_path.exists() or receipt_path.is_symlink() else None)
    if receipt is not None and receipt.get("binding") != binding:
        return _error("TRANSFER_CONFLICT", "The destination slot has a receipt for a different source template.")
    if receipt is not None and receipt.get("state") == "DENIED":
        return _error("AUTH_OR_PERMISSION_DENIED", "The provider denied this transfer. Resolve its permission first.")
    entries = receipt["entries"] if receipt is not None else {}
    existing = [str(row["id"]) for row in rows if str(row.get("title") or "").casefold() == result["title"].casefold()]
    if entries.get("workout_id") and entries["workout_id"] not in existing:
        return _error("TRANSFER_RECONCILIATION_REQUIRED", "The ID in the transfer receipt is not in the expected slot.",
                      workout_id=entries["workout_id"])
    if any(wid in entries.get("baseline", []) for wid in existing):
        return _error("TRANSFER_CONFLICT", "A matching title was already in the pre-write inventory.",
                      candidate_ids=existing)
    if len(existing) == 1:
        wid = existing[0]
        target = await strength._native_workout_detail(http, headers, wid)
        differences = (_native_copy_differences(source, target, destination_id, date, wid)
                       if target is not None else ["detail"])
        if differences:
            code = ("DESTINATION_CHANGED" if receipt and receipt.get("state") == "DONE_VERIFIED"
                    else "READBACK_FAILED")
            return _error(code, "Existing native copy differs from the template. No new copy was sent.",
                          workout_id=wid, changed_fields=differences)
        if receipt is not None and not result["dry_run"] and receipt.get("state") != "DONE_VERIFIED":
            transfer_core._persist(
                receipt_path, {**receipt, "state": "DONE_VERIFIED", "entries": {**entries, "workout_id": wid}},
            )
        return {**result, "workout_id": wid, "verified": True, "created": False, "provider_writes": 0}
    if existing or receipt is not None:
        return _error("TRANSFER_RECONCILIATION_REQUIRED",
                      "The destination may already contain the native copy. No new copy was sent.",
                      candidate_ids=existing)
    if result["dry_run"]:
        return {**result, "provider_writes": 0}
    receipt = {"schema": "PLAN_TRANSFER_V1", "binding": binding,
               "entries": {"baseline": sorted(baseline)}, "state": "INTENT"}
    transfer_core._persist(receipt_path, receipt)
    wid = ""
    try:
        response = await http.post(write_url, headers=headers, json={
            "calendarId": destination_id, "workoutLibraryItemId": result["item_id"], "prescribedDate": date,
            "prescribedStartTime": None, "orderOnDay": None,
        })
        if response.status_code in (401, 403):
            transfer_core._persist(receipt_path, {**receipt, "state": "DENIED"})
            return _error("AUTH_OR_PERMISSION_DENIED", "The provider denied the native transfer.")
        created = response.json().get("data") if response.is_success else None
        wid = str((created or {}).get("id") or "")
    except (httpx.RequestError, ValueError, AttributeError):
        pass
    if not wid.isdigit():
        after = await _native_slot_inventory(http, headers, list_url, date)
        matches = [str(row["id"]) for row in after or [] if str(row["id"]) not in baseline
                   and row.get("title") == result["title"]]
        if len(matches) != 1:
            return _error("WRITE_UNVERIFIED", "Native transfer recorded. Reconcile this same slot before retrying.",
                          candidate_ids=matches)
        wid = matches[0]
    if wid in baseline:
        return _error("WRITE_UNVERIFIED", "Provider returned an ID already present before copying.", workout_id=wid)
    receipt["entries"]["workout_id"] = wid
    transfer_core._persist(receipt_path, receipt)
    persisted = await strength._native_workout_detail(http, headers, wid)
    differences = (_native_copy_differences(source, persisted, destination_id, date, wid)
                   if persisted is not None else ["detail"])
    if differences:
        return _error("READBACK_FAILED", "Native copy exists or is pending verification. No second copy was sent.",
                      workout_id=wid, changed_fields=differences)
    transfer_core._persist(receipt_path, {**receipt, "state": "DONE_VERIFIED"})
    return {**result, "workout_id": wid, "verified": True, "created": True}

async def copy_native_strength_to_library(
    client: TPClient, workout_id: int, library_id: int, title: str | None, dry_run: bool,
    plan_id: int | None = None,
) -> dict[str, Any]:
    owner = await client._get_user_data()
    libraries, err = await _read_library_inventory(client)
    if err:
        return err
    if not isinstance(owner, dict) or not _owned_library(libraries or [], library_id, owner.get("personId")):
        return _error("PROTECTED_RESOURCE", "The destination must be a coach-owned library.")
    http, headers, err = await _native_session(client)
    if err or http is None or headers is None:
        return err or _error("AUTH_INVALID", "Native library session unavailable.")
    root = STRENGTH_API_BASE + "/rx/activity/v1"
    async with http:
        if plan_id is None:
            source_calendar = await client.ensure_athlete_id()
        else:
            plan = await client.get(f"/plans/v1/plans/{plan_id}")
            metadata = plan.data if not plan.is_error and isinstance(plan.data, dict) else {}
            source_calendar = metadata.get("planPersonId") if str(metadata.get("planId")) == str(plan_id) else None
        try:
            response = await http.get(f"{root}/workouts/{workout_id}", headers=headers)
            source = response.json().get("data") if response.status_code == 200 else None
            if not isinstance(source, dict) or not source_calendar or (
                str(source.get("calendarId")) != str(source_calendar)
                or source.get("workoutType") != "StructuredStrength"
                or not source.get("blocks")
            ):
                return _error("SOURCE_UNVERIFIED", "The native workout could not be bound to the selected source.")
            if any(source.get(field) for field in (
                "completedDateTime", "completionSource", "executedDurationInSeconds", "files", "attachments",
            )) or (source.get("snapshot") or {}).get("completedSets"):
                return _error("SOURCE_HAS_HISTORY", "Copying this source could include history or attachments.")
            name = (title or source.get("title") or "").strip()
            if not name:
                return _error("VALIDATION_ERROR", "The library template requires a title.")
            rows, err = await _read_native_items_http(http, headers, library_id)
            if err:
                return err
            if any(row.get("title") == name for row in rows or []):
                return _error("ALREADY_EXISTS_IN_TARGET", "A native template with this title already exists.")
            result = {"workout_id": workout_id, "library_id": library_id, "title": name, "dry_run": dry_run}
            if dry_run:
                return result
            response = await http.post(f"{root}/LibraryContent/workoutLibrary/createFromWorkout",
                                       headers=headers, json={
                                           "libraryId": library_id, "title": name, "workoutId": workout_id,
                                           "workoutLibraryItemType": "ActivityWorkoutTemplate",
                                       })
            if not response.is_success:
                return _error("COPY_UNVERIFIED", "Check the destination library before retrying.")
            rows, err = await _read_native_items_http(http, headers, library_id)
        except (httpx.RequestError, ValueError, AttributeError):
            return _error("COPY_UNVERIFIED", "Check the destination library before retrying.")
        matches = [row for row in rows or [] if row.get("title") == name]
        if err or len(matches) != 1:
            return _error("READBACK_FAILED", "The new native library template could not be identified.")
        target = matches[0].get("workout") or {}
        if (target.get("workoutType") != "StructuredStrength"
            or target.get("instructions") != source.get("instructions")
            or _prescribed_blocks(target.get("blocks")) != _prescribed_blocks(source.get("blocks"))):
            return _error("READBACK_FAILED", "The copied prescription does not match the source.")
        return {**result, "item_id": _native_item_id(matches[0]), "verified": True}


def _undated_strength_template(row: dict[str, Any], library_id: int) -> bool:
    workout = row.get("workout")
    return (
        _native_item_id(row) is not None
        and row.get("libraryId") == library_id
        and row.get("workoutLibraryItemType") == "ActivityWorkoutTemplate"
        and isinstance(workout, dict)
        and workout.get("workoutType") == "StructuredStrength"
        and workout.get("calendarId") is None
        and workout.get("prescribedDate") is None
        and isinstance(workout.get("blocks"), list)
        and bool(workout["blocks"])
        and not any(workout.get(key) for key in (
            "completedDateTime", "completionSource", "executedDurationInSeconds",
            "startDateTime", "prescribedStartTime", "files", "attachments",
        ))
        and not (workout.get("snapshot") or {}).get("completedSets")
        and not any(
            block.get("isComplete") or prescription.get("isComplete")
            or strength_set.get("isComplete")
            or any(value.get("executedValue") is not None for value in strength_set.get("parameterValues", []))
            for block in workout["blocks"]
            for prescription in block.get("prescriptions", [])
            for strength_set in prescription.get("sets", [])
        )
    )


async def create_native_strength_library_item(
    client: TPClient,
    library_id: int,
    seed_library_id: int,
    seed_item_id: int,
    title: str,
    blocks: list[dict[str, Any]],
    instructions: str | None,
    duration_seconds: int,
    dry_run: bool,
) -> dict[str, Any]:
    """Create an undated template through the proven native copy/save contract."""
    invalid = strength._validate_blocks(blocks, allow_unresolved=True)
    if invalid:
        return _error("VALIDATION_ERROR", invalid)
    user = await client._get_user_data()
    owner = user.get("personId") if isinstance(user, dict) else None
    if type(owner) is not int or owner <= 0:
        return _error("AUTH_INVALID", "Could not resolve authenticated library owner.")
    libraries, err = await _read_library_inventory(client)
    if err:
        return err
    if any(_owned_library(libraries or [], lid, owner) is None for lid in (library_id, seed_library_id)):
        return _error("PROTECTED_RESOURCE", "Destination and seed must be coach-owned libraries.")
    _, token, err = await _access(client)
    if err or not token:
        return err or _error("AUTH_INVALID", "Native library session unavailable.")
    async with httpx.AsyncClient(timeout=25, follow_redirects=False) as http:
        headers = _headers(token)
        try:
            catalogue = await strength._resolve_block_exercises(blocks, http, token)
            strength._assert_native_strength_media(blocks, catalogue)
            native = strength._build_strength_blocks(blocks, catalogue)
            expected = strength._authored_strength_blocks(native, catalogue)
        except strength.ExerciseCatalogueError as exc:
            return _error("EXERCISE_CATALOGUE_UNAVAILABLE", str(exc))
        except ExerciseMediaGateError as exc:
            return _error("EXERCISE_MEDIA_NOT_READY", str(exc))
        async with _NATIVE_CREATE_LOCK:
            return await _create_native_strength_library_item(
                http, headers, library_id, seed_library_id, seed_item_id, title,
                native, expected, instructions, duration_seconds, dry_run,
            )


async def _create_native_strength_library_item(
    http: httpx.AsyncClient,
    headers: dict[str, str],
    library_id: int,
    seed_library_id: int,
    seed_item_id: int,
    title: str,
    blocks: list[dict[str, Any]],
    expected: list[dict[str, Any]],
    instructions: str | None,
    duration_seconds: int,
    dry_run: bool,
) -> dict[str, Any]:
    meta = {"library_id": library_id, "title": title, "kind": "native_strength", "dry_run": dry_run}
    # The pending title is stable for this destination and intended title.
    # An interrupted copy is visible on the next preflight and never recreated.
    pending = "[MCP DRAFT] Strength " + hashlib.sha256(
        f"{library_id}:{title.casefold()}".encode()
    ).hexdigest()[:20]

    def matches(row: dict[str, Any]) -> bool:
        if not _undated_strength_template(row, library_id) or row.get("title") != title:
            return False
        workout = row["workout"]
        try:
            return (
                workout.get("title") == title
                and (workout.get("instructions") or None) == (instructions or None)
                and workout.get("prescribedDurationInSeconds") == duration_seconds
                and strength._authored_strength_blocks(workout["blocks"]) == expected
            )
        except (KeyError, TypeError, AttributeError):
            return False

    before, err = await _read_native_items_http(http, headers, library_id)
    if err is not None or before is None:
        return err or _error("API_ERROR", "Could not read destination.")
    found = [row for row in before if str(row.get("title") or "").casefold() == title.casefold()]
    if found:
        if len(found) == 1 and matches(found[0]):
            return {**meta, "item_id": _native_item_id(found[0]), "verified": True, "created": False}
        return _error("ALREADY_EXISTS_IN_TARGET", "An existing template has the same title.")
    drafts = [row for row in before if row.get("title") == pending]
    if drafts:
        return _error(
            "NATIVE_CREATE_RECONCILIATION_REQUIRED",
            "A pending copy already exists. Inspect it before another write.",
            library_id=library_id, draft_item_ids=[_native_item_id(row) for row in drafts],
        )

    source, err = (before, None) if seed_library_id == library_id else await _read_native_items_http(
        http, headers, seed_library_id,
    )
    if err is not None:
        return err
    seeds = [row for row in source or [] if _native_item_id(row) == seed_item_id]
    if len(seeds) != 1 or not _undated_strength_template(seeds[0], seed_library_id):
        return _error("SOURCE_UNVERIFIED", "Seed must be an undated native Strength template.")
    if dry_run:
        return {**meta, "seed_item_id": seed_item_id, "duration_seconds": duration_seconds,
                "total_blocks": len(blocks), "total_sets": strength._recount(blocks)["totalSets"],
                "provider_writes": 0, "preflight_verified": True}

    def inventory(rows: list[dict[str, Any]]) -> dict[int | None, dict[str, Any]]:
        return {_native_item_id(row): row for row in rows}

    baseline = inventory(before)
    if None in baseline or len(baseline) != len(before):
        return _error("PROVIDER_DRIFT", "Destination inventory has invalid or duplicate IDs.")
    try:
        copy_response = await http.post(
            STRENGTH_API_BASE + _NATIVE_COPY, headers=headers,
            json={"libraryId": library_id, "workoutLibraryItemId": seed_item_id, "title": pending},
        )
    except httpx.RequestError:
        copy_response = None
    copied, err = await _read_native_items_http(http, headers, library_id)
    new = [
        row for row in copied or []
        if row.get("title") == pending and _native_item_id(row) not in baseline
    ]
    draft_id = _native_item_id(new[0]) if len(new) == 1 else None
    extra = {"library_id": library_id, "draft_title": pending, "draft_item_id": draft_id}
    if copy_response is not None and copy_response.status_code in (401, 403):
        return _error("AUTH_OR_PERMISSION_DENIED", "Native template copy was denied.", **extra)
    if (
        err is not None or copied is None or copy_response is None or not copy_response.is_success
        or draft_id is None or not _undated_strength_template(new[0], library_id)
        or len(copied) != len(before) + 1
        or {k: v for k, v in inventory(copied).items() if k != draft_id} != baseline
    ):
        return _error("COPY_UNVERIFIED", "Native template copy was not verified. Do not retry blindly.", **extra)
    draft = new[0]
    workout = copy.deepcopy(draft["workout"])
    workout.update(
        title=title, instructions=instructions, blocks=blocks,
        prescribedDurationInSeconds=duration_seconds, prescribedTss=None, prescribedIntensityFactor=None,
        snapshot={**(workout.get("snapshot") or {}), **strength._recount(blocks)},
    )
    try:
        saved = await http.post(
            STRENGTH_API_BASE + _NATIVE_SAVE, headers=headers,
            json={"id": draft["id"], "libraryId": library_id, "title": title,
                  "workoutLibraryItemType": "ActivityWorkoutTemplate", "workout": workout},
        )
    except httpx.RequestError:
        saved = None
    after, err = await _read_native_items_http(http, headers, library_id)
    if saved is not None and saved.status_code in (401, 403):
        return _error("AUTH_OR_PERMISSION_DENIED", "Native template save was denied.", **extra)
    actual = [row for row in after or [] if _native_item_id(row) == draft_id]
    if (
        err is not None or after is None or len(actual) != 1 or not matches(actual[0])
        or actual[0]["workout"].get("id") != workout.get("id")
        or len(after) != len(before) + 1
        or {k: v for k, v in inventory(after).items() if k != draft_id} != baseline
    ):
        return _error("READBACK_FAILED", "Native template save was not verified. Do not retry blindly.", **extra)
    return {**meta, "item_id": draft_id, "verified": True, "created": True}


async def get_native_strength_library_items(
    client: TPClient, library_id: int, *, full_details: bool = False,
    offset: int = 0, limit: int | None = None,
) -> dict[str, Any]:
    """List native Strength Builder templates with their provider item IDs."""
    http, headers, err = await _native_session(client)
    if err or http is None or headers is None:
        return err or _error("AUTH_INVALID", "Native library session unavailable.")
    async with http:
        rows, err = await _read_native_items_http(http, headers, library_id)
    if err:
        return err
    items = []
    for row in rows or []:
        workout = row.get("workout")
        if not isinstance(workout, dict) or workout.get("workoutType") != "StructuredStrength":
            continue
        item_id = _native_item_id(row)
        if item_id is None:
            return _error("PROVIDER_DRIFT", "A native Strength template has no valid item ID.")
        if full_details:
            items.append(row)
            continue
        items.append({
            "item_id": str(item_id),
            "title": row.get("title") or workout.get("title"),
            "workout_type": "StructuredStrength",
            "instructions": workout.get("instructions"),
            "block_count": len(workout.get("blocks") or []),
        })
    if full_details or offset or limit is not None:
        items.sort(key=lambda row: int(str(row.get("id") if full_details else row["item_id"])))
        total = len(items)
        end = total if limit is None else offset + limit
        page = items[offset:end]
        return {"library_id": str(library_id), "count": len(page), "items": page,
                "total_count": total, "next_offset": end if end < total else None}
    return {"library_id": str(library_id), "count": len(items), "items": items}


async def get_native_strength_library_item(
    client: TPClient, library_id: int, item_id: int,
) -> dict[str, Any]:
    """Read the exact native template, including its complete prescription."""
    http, headers, err = await _native_session(client)
    if err or http is None or headers is None:
        return err or _error("AUTH_INVALID", "Native library session unavailable.")
    async with http:
        rows, err = await _read_native_items_http(http, headers, library_id)
    if err:
        return err
    matches = [row for row in rows or [] if _native_item_id(row) == item_id]
    if not matches:
        return _error("NOT_FOUND", f"Item {item_id} not found in library {library_id}.")
    if len(matches) != 1:
        return _error("PROVIDER_DRIFT", "Native template identity is ambiguous.")
    item = matches[0]
    workout = item.get("workout")
    if (
        item.get("libraryId") != library_id
        or item.get("workoutLibraryItemType") != "ActivityWorkoutTemplate"
        or not isinstance(workout, dict)
        or workout.get("workoutType") != "StructuredStrength"
        or workout.get("calendarId") is not None
        or workout.get("prescribedDate") is not None
    ):
        return _error("PROVIDER_DRIFT", "Target is not an undated native Strength template.")
    return {"item": item, "kind": "native_strength"}


def _native_difference_paths(before: Any, after: Any, path: str = "workout") -> list[str]:
    """Return only changed field paths; never disclose prescription values."""
    if type(before) is not type(after):
        return [path]
    if isinstance(before, dict) and isinstance(after, dict):
        changes: list[str] = []
        for key in sorted(set(before) | set(after)):
            child = f"{path}.{key}"
            if key not in before or key not in after:
                changes.append(child)
            else:
                changes.extend(_native_difference_paths(before[key], after[key], child))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return [f"{path}.length"]
        return [
            change
            for index, (left, right) in enumerate(zip(before, after, strict=True))
            for change in _native_difference_paths(left, right, f"{path}[{index}]")
        ]
    return [] if before == after else [path]


def _valid_native_rename_timestamp(before: Any, after: Any) -> bool:
    """Only accept the observed, monotonic provider modification timestamp."""
    if not isinstance(before, str) or not isinstance(after, str):
        return False
    try:
        old = datetime.fromisoformat(before)
        new = datetime.fromisoformat(after)
        return new >= old
    except (ValueError, TypeError):
        return False


_NATIVE_COPY_GENERATED_IDS = re.compile(
    r"workout\.blocks\[\d+\](?:\.prescriptions\[\d+\]"
    r"(?:\.parameters\[\d+\]|\.sets\[\d+\](?:\.parameterValues\[\d+\])?)?)?\.id"
)


def _native_positive_id(value: Any) -> bool:
    return (type(value) is int and value > 0
            or isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0)


def _native_copy_equivalent(
    source: dict[str, Any], target: dict[str, Any], source_library: int, destination_library: int,
) -> bool:
    """Copy regenerates owned instance IDs, never the exercise catalogue IDs."""
    if (not _undated_strength_template(source, source_library)
            or not _undated_strength_template(target, destination_library)
            or _native_item_id(source) == _native_item_id(target)
            or source.get("title") != target.get("title")):
        return False
    expected = copy.deepcopy(source)
    expected["id"] = target["id"]
    expected["libraryId"] = destination_library
    before_workout, after_workout = expected["workout"], target["workout"]
    for field in ("id", "lastUpdatedAt"):
        if field not in before_workout or field not in after_workout:
            return False
        if field == "id":
            if (not _native_positive_id(before_workout[field]) or not _native_positive_id(after_workout[field])
                    or str(before_workout[field]) == str(after_workout[field])):
                return False
        elif before_workout[field] != after_workout[field] and not _valid_native_rename_timestamp(
                before_workout[field], after_workout[field]):
            return False
        before_workout[field] = after_workout[field]

    # Verify every remaining provider field, except explicitly observed
    # instance identity paths. Resolve both IDs and require valid identifiers.
    def verify(left: Any, right: Any, path: str) -> bool:
        if _NATIVE_COPY_GENERATED_IDS.fullmatch(path):
            return _native_positive_id(left) and _native_positive_id(right)
        if type(left) is not type(right):
            return False
        if isinstance(left, dict):
            return left.keys() == right.keys() and all(
                verify(left[key], right[key], f"{path}.{key}" if path else key) for key in left
            )
        if isinstance(left, list):
            return len(left) == len(right) and all(
                verify(a, b, f"{path}[{i}]") for i, (a, b) in enumerate(zip(left, right, strict=True))
            )
        return left == right

    return verify(expected, target, "")


async def rename_native_strength_library_item(
    client: TPClient,
    library_id: int,
    item_id: int,
    name: str | None,
    *,
    title_only: bool,
    description: str | None = None,
    strength_duration_seconds: int | None = None,
    strength_blocks: list[dict[str, Any]] | None = None,
    prescription_edits: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Update an owned native template in place, never an athlete copy.

    Called only after a successful classic read found no matching item.
    The legacy title_only flag excludes non-editorial mutation fields.
    """
    if strength_duration_seconds is not None and not strength._positive_duration(strength_duration_seconds):
        return _error("VALIDATION_ERROR", "strength_duration_seconds must be a positive integer.")
    if strength_blocks is not None and prescription_edits is not None:
        return _error("VALIDATION_ERROR", "Supply replacement blocks or individual prescription edits.")
    if (strength_blocks is not None or prescription_edits is not None) and strength_duration_seconds is None:
        return _error("DURATION_REQUIRED", "Supply the recalculated strength_duration_seconds.")
    if strength_blocks is not None:
        invalid = strength._validate_blocks(strength_blocks, allow_unresolved=True)
        if invalid:
            return _error("VALIDATION_ERROR", invalid)
    user = await client._get_user_data()
    if not isinstance(user, dict):
        return _error("AUTH_INVALID", "Could not resolve authenticated library owner.")
    try:
        owner = int(user["personId"])
    except (TypeError, KeyError, ValueError):
        return _error("AUTH_INVALID", "Could not resolve authenticated library owner.")
    libraries, err = await _read_library_inventory(client)
    if err:
        return err
    if _owned_library(libraries or [], library_id, owner) is None:
        return _error("FORBIDDEN_OR_NOT_FOUND", "Library is not a mutable coach-owned library.")
    http, headers, err = await _native_session(client)
    if err or http is None or headers is None:
        return err or _error("AUTH_INVALID", "Native library session unavailable.")
    async with _NATIVE_CREATE_LOCK, http:
        rows, err = await _read_native_items_http(http, headers, library_id)
        if err:
            return err
        matches = [row for row in rows or [] if _native_item_id(row) == item_id]
        if not matches:
            return _error("NOT_FOUND", f"Item {item_id} not found in library {library_id}.")
        if len(matches) != 1:
            return _error("PROVIDER_DRIFT", "Native template identity is ambiguous.")
        source = matches[0]
        workout = source.get("workout")
        if (
            source.get("libraryId") != library_id
            or source.get("workoutLibraryItemType") != "ActivityWorkoutTemplate"
            or not isinstance(workout, dict)
            or workout.get("workoutType") != "StructuredStrength"
            or workout.get("calendarId") is not None
            or workout.get("prescribedDate") is not None
            or not isinstance(workout.get("blocks"), list)
            or not workout["blocks"]
        ):
            return _error("PROVIDER_DRIFT", "Target is not an undated native Strength template.")
        if not title_only:
            return _error("UNSUPPORTED_NATIVE_UPDATE",
                          "Use native Strength fields instead of classic sport, structure or metrics.")
        if all(value is None for value in (name, description, strength_duration_seconds, strength_blocks,
                                           prescription_edits)):
            return _error("VALIDATION_ERROR", "Specify a native field to edit.")
        if strength_blocks is not None and not _undated_strength_template(source, library_id):
            return _error("PROTECTED_RESOURCE", "Full block replacement requires an undated template without history.")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            return _error("VALIDATION_ERROR", "Template title must not be empty.")
        new_title = name.strip() if name is not None else source.get("title")
        if not isinstance(new_title, str) or not new_title.strip():
            return _error("PROVIDER_DRIFT", "Native template lacks its wrapper title.")
        if name is None and workout.get("title") != new_title:
            return _error("TEMPLATE_TITLE_MISMATCH",
                          "Specify the title explicitly to synchronize it before editing instructions.")
        if description is not None:
            if not isinstance(description, str) or not description.strip():
                return _error("VALIDATION_ERROR", "Native instructions must not be empty.")
            # Editorial-only updates must preserve all existing inline media.
            # Native exercise objects, videos and prescriptions are separately
            # protected by the complete expected-workout equality check.
            links = set(re.findall(r"https?://[^\\s]+", str(workout.get("instructions") or "")))
            if not links.issubset(set(re.findall(r"https?://[^\\s]+", description))):
                return _error("EXERCISE_MEDIA_NOT_READY", "Existing instruction links must be preserved.")
            try:
                assert_exercise_media_ready(description, sport="strength",
                                            surface="workout-library:native-instructions", title=new_title)
            except ExerciseMediaGateError as exc:
                return _error("EXERCISE_MEDIA_NOT_READY", str(exc))
        def result(**extra: Any) -> dict[str, Any]:
            return {
                "success": True, "readback_verified": True,
                "kind": "native_strength", "library_id": library_id,
                "item_id": item_id, "name": new_title, **extra,
            }
        if any(
            _native_item_id(row) != item_id
            and str(row.get("title") or "").strip().casefold() == new_title.casefold()
            for row in rows or []
        ):
            return _error("TITLE_CONFLICT", "Another native template already has this title.")

        baseline = copy.deepcopy(workout)
        # The provider applies workout.title, not the library wrapper title.
        # Synchronize both in the same save; preserve every other field.
        expected_workout = copy.deepcopy(baseline)
        expected_workout["title"] = new_title
        if description is not None:
            expected_workout["instructions"] = description
        if strength_duration_seconds is not None:
            expected_workout["prescribedDurationInSeconds"] = strength_duration_seconds
        if prescription_edits is not None:
            try:
                strength._apply_prescription_edits(expected_workout, prescription_edits)
            except ValueError as exc:
                return _error("VALIDATION_ERROR", str(exc))
        authored = None
        if strength_blocks is not None:
            try:
                catalogue = await strength._resolve_block_exercises(
                    strength_blocks, http, headers["Authorization"].removeprefix("Bearer "),
                )
                strength._assert_native_strength_media(strength_blocks, catalogue)
                blocks = strength._build_strength_blocks(strength_blocks, catalogue)
                authored = strength._authored_strength_blocks(blocks, catalogue)
            except strength.ExerciseCatalogueError as exc:
                return _error("EXERCISE_CATALOGUE_UNAVAILABLE", str(exc))
            except ExerciseMediaGateError as exc:
                return _error("EXERCISE_MEDIA_NOT_READY", str(exc))
            expected_workout["blocks"] = blocks
            expected_workout["snapshot"] = {
                **(baseline.get("snapshot") or {}), **strength._recount(blocks),
            }
        if dry_run:
            return {"kind": "native_strength", "dry_run": True, "provider_writes": 0,
                    "library_id": library_id, "item_id": item_id, "name": new_title,
                    "strength_duration_seconds": expected_workout.get("prescribedDurationInSeconds")}
        if source.get("title") == new_title and expected_workout == baseline:
            return result(already_current=True)
        before_ids = sorted(str(row.get("id")) for row in rows or [])
        other_items = {str(row.get("id")): row for row in rows or [] if _native_item_id(row) != item_id}
        payload = {
            "id": source["id"], "libraryId": library_id, "title": new_title,
            "workout": copy.deepcopy(expected_workout),
            "workoutLibraryItemType": "ActivityWorkoutTemplate",
        }
        try:
            response = await http.post(
                STRENGTH_API_BASE + _NATIVE_SAVE, headers=headers, json=payload,
            )
        except httpx.RequestError:
            response = None
        # A failed or uncertain save must never cause a second POST.
        after, err = await _read_native_items_http(http, headers, library_id)
        if response is not None and response.status_code in (401, 403):
            return _error("AUTH_OR_PERMISSION_DENIED", "Native rename denied; no retry.", readback_verified=False)
        if err:
            return _error("AMBIGUOUS_WRITE", "Native rename readback failed; do not retry blindly.")
        verified = [row for row in after or [] if _native_item_id(row) == item_id]
        if (
            len(verified) != 1
            or sorted(str(row.get("id")) for row in after or []) != before_ids
            or {str(row.get("id")): row for row in after or [] if _native_item_id(row) != item_id} != other_items
        ):
            return _error("PROVIDER_DRIFT", "Native library membership changed during rename.")
        target = verified[0]
        if (target.get("title") != new_title
                and target.get("workout") == baseline
                and target.get("libraryId") == library_id
                and target.get("workoutLibraryItemType") == "ActivityWorkoutTemplate"):
            return _error("AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                          "Native rename was not verified; do not retry blindly.")
        actual_workout = target.get("workout")
        if (authored is not None and isinstance(actual_workout, dict)
                and _undated_strength_template(target, library_id)):
            try:
                if strength._authored_strength_blocks(actual_workout["blocks"]) == authored:
                    actual_workout = {**actual_workout, "blocks": expected_workout["blocks"]}
            except (KeyError, TypeError, AttributeError):
                pass
        changed_paths = _native_difference_paths(expected_workout, actual_workout)
        if target.get("libraryId") != library_id:
            changed_paths.append("libraryId")
        if target.get("workoutLibraryItemType") != "ActivityWorkoutTemplate":
            changed_paths.append("workoutLibraryItemType")
        # Allow only independently observed provider-managed root transitions.
        # Adding the first planned duration to an uncompleted, undated template
        # initializes duration compliance to zero. Neither rule permits a changed
        # prescription, nested ID, completed history, or any unrelated metadata.
        provider_updated_fields: list[str] = []
        if (
            "workout.durationCompliancePercent" in changed_paths
            and strength_duration_seconds is not None
            and baseline.get("prescribedDurationInSeconds") is None
            and "durationCompliancePercent" in baseline
            and baseline["durationCompliancePercent"] is None
            and _undated_strength_template(source, library_id)
            and _undated_strength_template(target, library_id)
            and target["workout"].get("prescribedDurationInSeconds") == strength_duration_seconds
            and type(target["workout"].get("durationCompliancePercent")) in (int, float)
            and target["workout"]["durationCompliancePercent"] == 0
        ):
            provider_updated_fields.append("workout.durationCompliancePercent")
        if (
            "workout.lastUpdatedAt" in changed_paths
            and isinstance(target.get("workout"), dict)
            and _valid_native_rename_timestamp(
                baseline.get("lastUpdatedAt"), target["workout"].get("lastUpdatedAt"),
            )
        ):
            provider_updated_fields.append("workout.lastUpdatedAt")
        if set(changed_paths) != set(provider_updated_fields):
            return _error(
                "PROVIDER_DRIFT", "Native rename changed protected workout data.",
                library_id=library_id, item_id=item_id,
                title_applied=target.get("title") == new_title,
                changed_field_count=len(changed_paths),
                changed_fields=changed_paths[:100],
                readback_verified=False,
            )
        if target.get("title") != new_title:
            return _error("AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                          "Native rename was not verified; do not retry blindly.")
        return result(
            already_current=False,
            **({"strength_duration_seconds": strength_duration_seconds}
               if strength_duration_seconds is not None else {}),
            provider_updated_fields=provider_updated_fields,
        )


async def _resolve_library_item(
    client: TPClient,
    http: httpx.AsyncClient,
    headers: dict[str, str],
    library_id: int,
    item_id: int,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    classic, err = await _read_classic_items(client, library_id)
    if err:
        return None, None, err
    classic_matches = [x for x in classic if _classic_item_id(x) == item_id]

    native, native_err = await _read_native_items_http(http, headers, library_id)
    if native_err:
        return None, None, native_err
    native_matches = [x for x in native if _native_item_id(x) == item_id]

    if classic_matches and native_matches:
        return None, None, _error("PROVIDER_DRIFT", f"Item {item_id} appears as both classic and native.")
    if len(classic_matches) == 1:
        return "classic", classic_matches[0], None
    if len(native_matches) == 1:
        return "native_strength", native_matches[0], None
    if len(classic_matches) > 1 or len(native_matches) > 1:
        return None, None, _error("PROVIDER_DRIFT", f"Item {item_id} is duplicated in library {library_id}.")
    return None, None, _error("NOT_FOUND", f"Item {item_id} was not found in library {library_id}.")


def _classic_copy_payload(
    source: dict[str, Any],
    destination_library_id: int,
    title: str,
) -> dict[str, Any]:
    payload = copy.deepcopy(source)
    payload.pop("exerciseLibraryItemId", None)
    payload.pop("id", None)
    payload["exerciseLibraryId"] = destination_library_id
    if "itemName" in payload or "title" not in payload:
        payload["itemName"] = title
    if "title" in payload:
        payload["title"] = title
    return payload


def _classic_move_payload(
    source: dict[str, Any],
    destination_library_id: int,
) -> dict[str, Any]:
    payload = copy.deepcopy(source)
    payload["exerciseLibraryId"] = destination_library_id
    return payload


def _classic_semantic(
    item: dict[str, Any],
    *,
    ignore_library: bool = False,
    ignore_id: bool = False,
    ignore_title: bool = False,
) -> dict[str, Any]:
    value = copy.deepcopy(item)
    for key in ("loaded", "shared", "selected", "expanded"):
        value.pop(key, None)
    if ignore_library:
        value.pop("exerciseLibraryId", None)
    if ignore_id:
        value.pop("exerciseLibraryItemId", None)
        value.pop("id", None)
    if ignore_title:
        value.pop("itemName", None)
        value.pop("title", None)
    return value


async def tp_copy_library_items(
    source_library_id: int | str,
    to_library_id: int | str,
    item_ids: list[int],
) -> dict[str, Any]:
    """Copy classic or native StructuredStrength templates between coach-owned libraries.

    Item type is discovered provider-side. Classic items use the classic
    exerciselibrary POST; ActivityWorkoutTemplate/StructuredStrength uses the
    native Activity Builder copy endpoint. Existing title collisions fail
    closed to keep retries idempotent.
    """
    try:
        source_id = int(source_library_id)
        destination_id = int(to_library_id)
        ids = [int(x) for x in item_ids]
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "Library and item IDs must be numeric.")
    ids = list(dict.fromkeys(ids))
    if not ids:
        return _error("VALIDATION_ERROR", "item_ids must be non-empty.")
    if source_id == destination_id:
        return _error("VALIDATION_ERROR", "Source and destination libraries must differ.")

    async with TPClient() as client:
        user = await client._get_user_data()
        if not user or not user.get("personId"):
            return _error("AUTH_INVALID", "Could not resolve coach account.")
        owner = int(user["personId"])
        libraries, err = await _read_library_inventory(client)
        if err:
            return err
        if _owned_library(libraries, source_id, owner) is None or _owned_library(libraries, destination_id, owner) is None:
            return _error("FORBIDDEN_OR_NOT_FOUND", "Both libraries must be mutable coach-owned libraries.")

        http, headers, native_err = await _native_session(client)
        if native_err or http is None or headers is None:
            return native_err or _error("AUTH_INVALID", "Native library session unavailable.")
        results: list[dict[str, Any]] = []
        try:
            for iid in ids:
                kind, source, resolve_err = await _resolve_library_item(
                    client, http, headers, source_id, iid
                )
                if resolve_err or source is None or kind is None:
                    return resolve_err or _error("NOT_FOUND", f"Item {iid} not found.")

                if kind == "classic":
                    title = str(source.get("itemName") or source.get("title") or "")
                    destination_items, read_err = await _read_classic_items(client, destination_id)
                    if read_err:
                        return read_err
                    collisions = [x for x in destination_items if str(x.get("itemName") or x.get("title") or "") == title]
                    if collisions:
                        return _error("ALREADY_EXISTS", f"Destination already contains a classic item titled {title!r}.")
                    payload = _classic_copy_payload(source, destination_id, title)
                    try:
                        assert_exercise_media_ready(
                            source.get("description"),
                            sport=normalize_media_sport(source.get("workoutTypeId")),
                            surface="workout-library:copy",
                            title=title, structure=source.get("structure"),
                        )
                        assert_exercise_description_preserved(
                            source, payload, surface="workout-library:copy",
                        )
                    except ExerciseMediaGateError as exc:
                        return _error("EXERCISE_MEDIA_NOT_READY", str(exc))
                    try:
                        response = await client._request(
                            "POST",
                            _CLASSIC_ITEMS_CREATE.format(library_id=destination_id),
                            json=payload,
                            _retry_on_401=False,
                        )
                    except Exception:
                        response = None
                    after, rb_err = await _read_classic_items(client, destination_id)
                    if rb_err:
                        return _error("AMBIGUOUS_WRITE", "Classic copy readback failed; do not retry blindly.")
                    matches = [x for x in after if str(x.get("itemName") or x.get("title") or "") == title]
                    if len(matches) != 1:
                        return _error(
                            "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                            f"Classic copy of item {iid} was not uniquely verified; do not retry blindly.",
                        )
                    copied = matches[0]
                    if _classic_semantic(copied, ignore_library=True, ignore_id=True, ignore_title=True) != _classic_semantic(
                        source, ignore_library=True, ignore_id=True, ignore_title=True
                    ):
                        return _error("PROVIDER_DRIFT", f"Classic copy of item {iid} changed workout content.")
                    results.append({
                        "source_item_id": iid,
                        "copied_item_id": _classic_item_id(copied),
                        "kind": kind,
                        "verified": True,
                    })
                else:
                    title = str(source.get("title") or "")
                    destination_items, rb_err = await _read_native_items_http(http, headers, destination_id)
                    if rb_err:
                        return rb_err
                    if any(str(x.get("title") or "") == title for x in destination_items):
                        return _error("ALREADY_EXISTS", f"Destination already contains a native item titled {title!r}.")
                    try:
                        response = await http.post(
                            STRENGTH_API_BASE + _NATIVE_COPY,
                            json={
                                "libraryId": destination_id,
                                "workoutLibraryItemId": iid,
                                "title": title,
                            },
                            headers=headers,
                        )
                    except httpx.RequestError:
                        response = None
                    after, rb_err = await _read_native_items_http(http, headers, destination_id)
                    if rb_err:
                        return _error("AMBIGUOUS_WRITE", "Native copy readback failed; do not retry blindly.")
                    matches = [x for x in after if str(x.get("title") or "") == title]
                    if len(matches) != 1:
                        return _error(
                            "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                            f"Native copy of item {iid} was not uniquely verified; do not retry blindly.",
                        )
                    copied = matches[0]
                    if not _native_copy_equivalent(source, copied, source_id, destination_id):
                        return _error("PROVIDER_DRIFT", f"Native StructuredStrength copy of item {iid} changed prescribed structure.")
                    results.append({
                        "source_item_id": iid,
                        "copied_item_id": _native_item_id(copied),
                        "kind": kind,
                        "verified": True,
                    })
            return {
                "verified": True,
                "source_library_id": source_id,
                "destination_library_id": destination_id,
                "items": results,
            }
        finally:
            await http.aclose()


async def tp_move_library_items(
    source_library_id: int | str,
    to_library_id: int | str,
    item_ids: list[int],
) -> dict[str, Any]:
    """Move classic or native StructuredStrength templates without recreating them."""
    try:
        source_id = int(source_library_id)
        destination_id = int(to_library_id)
        ids = [int(x) for x in item_ids]
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "Library and item IDs must be numeric.")
    ids = list(dict.fromkeys(ids))
    if not ids:
        return _error("VALIDATION_ERROR", "item_ids must be non-empty.")
    if source_id == destination_id:
        return {"verified": True, "moved": [], "no_op_item_ids": ids}

    async with TPClient() as client:
        user = await client._get_user_data()
        if not user or not user.get("personId"):
            return _error("AUTH_INVALID", "Could not resolve coach account.")
        owner = int(user["personId"])
        libraries, err = await _read_library_inventory(client)
        if err:
            return err
        if _owned_library(libraries, source_id, owner) is None or _owned_library(libraries, destination_id, owner) is None:
            return _error("FORBIDDEN_OR_NOT_FOUND", "Both libraries must be mutable coach-owned libraries.")

        http, headers, native_err = await _native_session(client)
        if native_err or http is None or headers is None:
            return native_err or _error("AUTH_INVALID", "Native library session unavailable.")
        moved: list[dict[str, Any]] = []
        try:
            for iid in ids:
                kind, source, resolve_err = await _resolve_library_item(
                    client, http, headers, source_id, iid
                )
                if resolve_err or source is None or kind is None:
                    # Idempotent retry support: if no longer in source but already
                    # exists with same ID in destination, treat it as verified no-op.
                    dest_kind, dest_item, _ = await _resolve_library_item(
                        client, http, headers, destination_id, iid
                    )
                    if dest_item is not None and dest_kind is not None:
                        moved.append({"item_id": iid, "kind": dest_kind, "verified": True, "already_moved": True})
                        continue
                    return resolve_err or _error("NOT_FOUND", f"Item {iid} not found.")

                if kind == "classic":
                    baseline = _classic_semantic(source, ignore_library=True)
                    payload = _classic_move_payload(source, destination_id)
                    try:
                        response = await client._request(
                            "PUT",
                            _CLASSIC_ITEM.format(library_id=destination_id, item_id=iid),
                            json=payload,
                            _retry_on_401=False,
                        )
                    except Exception:
                        response = None
                    source_after, source_err = await _read_classic_items(client, source_id)
                    dest_after, dest_err = await _read_classic_items(client, destination_id)
                    if source_err or dest_err:
                        return _error("AMBIGUOUS_WRITE", "Classic move readback failed; do not retry blindly.")
                    still_source = [x for x in source_after if _classic_item_id(x) == iid]
                    destination = [x for x in dest_after if _classic_item_id(x) == iid]
                    if still_source or len(destination) != 1:
                        return _error(
                            "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                            f"Classic move of item {iid} was not verified; do not retry blindly.",
                        )
                    if _classic_semantic(destination[0], ignore_library=True) != baseline:
                        return _error("PROVIDER_DRIFT", f"Classic move of item {iid} changed workout content.")
                    moved.append({"item_id": iid, "kind": kind, "verified": True})
                else:
                    baseline = _native_semantic(source)
                    payload = {
                        "id": source["id"],
                        "libraryId": destination_id,
                        "title": source["title"],
                        "workout": source["workout"],
                        "workoutLibraryItemType": source["workoutLibraryItemType"],
                    }
                    try:
                        response = await http.post(
                            STRENGTH_API_BASE + _NATIVE_SAVE,
                            json=payload,
                            headers=headers,
                        )
                    except httpx.RequestError:
                        response = None
                    source_after, source_err = await _read_native_items_http(http, headers, source_id)
                    dest_after, dest_err = await _read_native_items_http(http, headers, destination_id)
                    if source_err or dest_err:
                        return _error("AMBIGUOUS_WRITE", "Native move readback failed; do not retry blindly.")
                    still_source = [x for x in source_after if _native_item_id(x) == iid]
                    destination = [x for x in dest_after if _native_item_id(x) == iid]
                    if still_source or len(destination) != 1:
                        return _error(
                            "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                            f"Native move of item {iid} was not verified; do not retry blindly.",
                        )
                    if _native_semantic(destination[0]) != baseline:
                        return _error("PROVIDER_DRIFT", f"Native move of item {iid} changed prescribed structure.")
                    moved.append({"item_id": iid, "kind": kind, "verified": True})
            return {
                "verified": True,
                "source_library_id": source_id,
                "destination_library_id": destination_id,
                "moved": moved,
            }
        finally:
            await http.aclose()


async def tp_delete_library_items(
    library_id: int | str,
    item_ids: list[int],
) -> dict[str, Any]:
    """Delete exact classic or native StructuredStrength library items, with readback.

    This deletes reusable templates only, never athlete calendar workouts.
    """
    try:
        lid = int(library_id)
        ids = [int(x) for x in item_ids]
    except (TypeError, ValueError):
        return _error("VALIDATION_ERROR", "Library and item IDs must be numeric.")
    ids = list(dict.fromkeys(ids))
    if not ids:
        return _error("VALIDATION_ERROR", "item_ids must be non-empty.")

    async with TPClient() as client:
        user = await client._get_user_data()
        if not user or not user.get("personId"):
            return _error("AUTH_INVALID", "Could not resolve coach account.")
        owner = int(user["personId"])
        libraries, err = await _read_library_inventory(client)
        if err:
            return err
        if _owned_library(libraries, lid, owner) is None:
            return _error("FORBIDDEN_OR_NOT_FOUND", "Library is not a mutable coach-owned library.")

        http, headers, native_err = await _native_session(client)
        if native_err or http is None or headers is None:
            return native_err or _error("AUTH_INVALID", "Native library session unavailable.")
        deleted: list[dict[str, Any]] = []
        try:
            for iid in ids:
                kind, source, resolve_err = await _resolve_library_item(client, http, headers, lid, iid)
                if resolve_err or source is None or kind is None:
                    # Deletion is convergent: absent item is already at target state.
                    if resolve_err and resolve_err.get("error_code") == "NOT_FOUND":
                        deleted.append({"item_id": iid, "verified": True, "already_absent": True})
                        continue
                    return resolve_err or _error("NOT_FOUND", f"Item {iid} not found.")

                if kind == "classic":
                    try:
                        response = await client._request(
                            "DELETE",
                            _CLASSIC_ITEM.format(library_id=lid, item_id=iid),
                            _retry_on_401=False,
                        )
                    except Exception:
                        response = None
                    after, rb_err = await _read_classic_items(client, lid)
                    if rb_err:
                        return _error("AMBIGUOUS_WRITE", "Classic delete readback failed; do not retry blindly.")
                    if any(_classic_item_id(x) == iid for x in after):
                        return _error(
                            "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                            f"Classic deletion of item {iid} was not verified; do not retry blindly.",
                        )
                else:
                    try:
                        response = await http.delete(
                            STRENGTH_API_BASE + _NATIVE_DELETE.format(item_id=iid),
                            headers=headers,
                        )
                    except httpx.RequestError:
                        response = None
                    after, rb_err = await _read_native_items_http(http, headers, lid)
                    if rb_err:
                        return _error("AMBIGUOUS_WRITE", "Native delete readback failed; do not retry blindly.")
                    if any(_native_item_id(x) == iid for x in after):
                        return _error(
                            "AMBIGUOUS_WRITE" if response is None else "READBACK_FAILED",
                            f"Native deletion of item {iid} was not verified; do not retry blindly.",
                        )
                deleted.append({"item_id": iid, "kind": kind, "verified": True})
            return {"verified": True, "library_id": lid, "deleted": deleted}
        finally:
            await http.aclose()
