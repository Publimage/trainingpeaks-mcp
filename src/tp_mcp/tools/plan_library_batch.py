"""Insert structured library items into any anchored, coach-owned private plan."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import httpx

from tp_mcp.client import TPClient
from tp_mcp.tools.plan_transfer_core import TransferError, _locked, _persist, _read_journal, _sha
from tp_mcp.tools.plan_transfer_provider import MAX_PLAN_DAYS, _day, _identity, _need, _rows


def _structure(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _prescription(row: dict[str, Any], *, source: bool) -> dict[str, Any]:
    return {
        "sport": row.get("workoutTypeId" if source else "workoutTypeValueId"),
        "description": row.get("description"),
        "structure": _structure(row.get("structure")),
        "hours": row.get("totalTimePlanned"),
        "distance": row.get("distancePlanned") or None,
        "tss": row.get("tssPlanned"),
    }



def _positive_finite(value: Any) -> bool:
    return type(value) in (int, float) and 0 < value < float("inf")


def _valid_planned_extent(sport: Any, structure: Any, hours: Any, distance: Any) -> bool:
    """Accept duration-based workouts or measurable non-swim distance prescriptions.

    A missing duration is not equivalent to an invalid Builder. A distance
    prescription can contain timed warm-ups/recoveries; only meter steps count
    toward its prescribed distance. Preserve null duration rather than invent
    a pace. Swim retains its existing positive-duration requirement.
    """
    if _positive_finite(hours):
        return True
    if (hours is not None or type(sport) is not int or not 2 <= sport <= 13
            or not _positive_finite(distance) or not isinstance(structure, dict)
            or structure.get("primaryLengthMetric") != "distance"
            or not structure.get("primaryIntensityMetric")
            or not structure.get("primaryIntensityTargetOrRange")
            or not isinstance(structure.get("polyline"), list)
            or not structure["polyline"]):
        return False
    groups = structure.get("structure")
    if not isinstance(groups, list) or not groups:
        return False
    meters = 0.0
    for group in groups:
        if not isinstance(group, dict):
            return False
        repetition = group.get("length")
        steps = group.get("steps")
        if (not isinstance(repetition, dict) or repetition.get("unit") != "repetition"
                or type(repetition.get("value")) is not int or repetition["value"] <= 0
                or not isinstance(steps, list) or not steps):
            return False
        for step in steps:
            if not isinstance(step, dict):
                return False
            length = step.get("length")
            if (not isinstance(length, dict) or length.get("unit") not in ("meter", "second")
                    or not _positive_finite(length.get("value"))):
                return False
            if step.get("intensityClass") == "active" and not step.get("targets"):
                return False
            if length["unit"] == "meter":
                meters += length["value"] * repetition["value"]
    return _positive_finite(meters) and abs(meters - distance) <= 1e-6


def _slot_key(item: dict[str, Any]) -> str:
    return _sha([item["date"], item["title"].casefold()])


async def _get(client: TPClient, path: str) -> Any:
    result = await client.get(path)
    _need(not result.is_error, "PROVIDER_READ_FAILED")
    return result.data


async def _slot(client: TPClient, plan_id: int, date: str) -> dict[str, dict[str, Any]]:
    end = _day(date) + timedelta(days=1)
    rows = _rows(await _get(client, f"/plans/v1/plans/{plan_id}/workouts/{date}/{end}"),
                 "TARGET_INVENTORY_INVALID")
    by_id = {}
    for row in rows:
        day = _day(row.get("workoutDay"))
        if day != _day(date):
            continue
        wid = _identity(row, "workoutId", "planWorkoutId", "id")
        _need(wid not in by_id, "TARGET_INVENTORY_INVALID")
        by_id[wid] = row
    return by_id


def _match_slot(rows: dict[str, dict[str, Any]], item: dict[str, Any]) -> str | None:
    matches = [
        wid for wid, row in rows.items()
        if str(row.get("title") or "").strip().casefold() == item["title"].casefold()
    ]
    if not matches:
        return None
    _need(len(matches) == 1, "TARGET_CONFLICT")
    row = rows[matches[0]]
    _need(row.get("title") == item["title"] and _prescription(row, source=False) == item["prescription"],
          "TARGET_CONFLICT")
    return matches[0]


def _state_dir() -> Path:
    return Path.home() / ".local" / "share" / "tp-mcp" / "plan-library-batches"


def _writable_plan_anchor(plan: Any, plan_id: int, title: str, owner: int) -> str:
    _need(isinstance(plan, dict) and plan.get("ownerPersonId") == owner
          and plan.get("planId") == plan_id and plan.get("title") == title
          and plan.get("isPublic") is False and plan.get("price") in (0, None),
          "PROTECTED_RESOURCE")
    start = _day(plan.get("startDate"))
    return str(start - timedelta(days=start.weekday()))


def _plan_span(plan: dict[str, Any], anchor: str) -> int:
    start = _day(plan.get("startDate"))
    weeks, days = plan.get("weekCount"), plan.get("dayCount")
    _need(type(weeks) is int and weeks >= 0 and (days is None or type(days) is int and days >= 0),
          "PLAN_RANGE_INVALID")
    span = max(cast(int, weeks) * 7, (days or 0) + (start - _day(anchor)).days)
    _need(0 < span <= MAX_PLAN_DAYS, "PLAN_RANGE_INVALID")
    return span


async def _library_template(
    client: TPClient, library_ids: list[dict[str, Any]], libs: dict[int, list[dict[str, Any]]],
    lib_id: int, item_id: int, title: str,
) -> dict[str, Any]:
    if lib_id not in libs:
        _need(sum(str(row.get("exerciseLibraryId", row.get("id"))) == str(lib_id)
                  for row in library_ids) == 1, "SOURCE_LIBRARY_NOT_ACCESSIBLE")
        libs[lib_id] = _rows(await _get(client, f"/exerciselibrary/v2/libraries/{lib_id}/items"),
                            "SOURCE_INVENTORY_INVALID")
    candidates = [row for row in libs[lib_id] if row.get("exerciseLibraryItemId") == item_id]
    _need(len(candidates) == 1 and candidates[0].get("itemName") == title, "SOURCE_UNVERIFIED")
    return candidates[0]


async def _manifest(
    client: TPClient, plan_id: int, expected_title: str, items: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    coach = await client._get_user_data()
    plan = await _get(client, f"/plans/v1/plans/{plan_id}")
    owner = coach.get("personId") if isinstance(coach, dict) else None
    _need(type(owner) is int and owner > 0, "PROTECTED_RESOURCE")
    anchor = _writable_plan_anchor(plan, plan_id, expected_title, owner)
    span = _plan_span(plan, anchor)
    _need(0 < span <= MAX_PLAN_DAYS, "PLAN_RANGE_INVALID")
    library_ids = _rows(await _get(client, "/exerciselibrary/v2/libraries"), "LIBRARY_INVENTORY_INVALID")
    libs: dict[int, list[dict[str, Any]]] = {}
    manifest = []
    seen = set()
    for item in items:
        _need(isinstance(item, dict), "INVALID_BATCH_ITEM")
        lib, template = str(item.get("library_id")), str(item.get("item_id"))
        week, day, title = (item.get(k) for k in ("week", "day", "expected_title"))
        _need(lib.isascii() and lib.isdecimal() and int(lib) > 0 and template.isascii() and template.isdecimal()
              and int(template) > 0 and type(week) is int and 1 <= week <= (span + 6) // 7
              and type(day) is int and 0 <= day <= 6 and isinstance(title, str) and bool(title.strip()),
              "INVALID_BATCH_ITEM")
        offset = (cast(int, week) - 1) * 7 + cast(int, day)
        _need(offset < span, "TARGET_SLOT_OUTSIDE_PLAN")
        date = str(_day(anchor) + timedelta(days=offset))
        lib_id, item_id = int(lib), int(template)
        candidate = await _library_template(client, library_ids, libs, lib_id, item_id, title)
        prescription = _prescription(candidate, source=True)
        _need(type(prescription["sport"]) is int and 1 <= prescription["sport"] <= 13
              and isinstance(prescription["structure"], dict)
              and bool(prescription["structure"].get("structure"))
              and _valid_planned_extent(prescription["sport"], prescription["structure"],
                                        prescription["hours"], prescription["distance"]),
              "SOURCE_NOT_STRUCTURED")
        prepared = {"date": date, "week": week, "day": day, "title": title, "library_id": lib_id,
                    "item_id": item_id, "prescription": prescription}
        key = _slot_key(prepared)
        _need(key not in seen, "DUPLICATE_BATCH_SLOT")
        seen.add(key)
        manifest.append(prepared)
    return {"plan_id": plan_id, "title": expected_title, "owner": owner, "anchor": anchor}, manifest


async def _insert(
    client: TPClient, plan_id: int, directory: Path, item: dict[str, Any],
    rows: dict[str, dict[str, Any]], existing: str | None,
) -> dict[str, Any]:
    path = directory / f"{plan_id}-{_slot_key(item)}.json"
    binding = {"plan_id": plan_id, "source": _sha(item)}
    receipt = _read_journal(path) if path.exists() or path.is_symlink() else None
    if receipt is not None:
        _need(receipt["binding"] == binding, "TRANSFER_CONFLICT")
        _need(receipt.get("state") in {"INTENT", "VERIFIED"}, "TRANSFER_RECONCILIATION_REQUIRED")
        entries = receipt["entries"]
        _need(existing is not None and existing not in entries["before_ids"]
              and existing == entries.get("workout_id", existing), "TRANSFER_RECONCILIATION_REQUIRED")
    if existing is not None:
        if receipt and receipt["state"] == "INTENT":
            _persist(path, {**receipt, "state": "VERIFIED", "entries": {**receipt["entries"], "workout_id": existing}})
        return {"workout_id": existing, "created": False}
    receipt = {"schema": "PLAN_TRANSFER_V1", "binding": binding,
               "entries": {"before_ids": sorted(rows)}, "state": "INTENT"}
    _persist(path, receipt)
    response = await client._request(
        "POST", f"/plans/v1/plans/{plan_id}/commands/addworkoutfromlibraryitem",
        json={"planId": plan_id, "exerciseLibraryItemId": item["item_id"], "workoutDateTime": item["date"]},
        _retry_on_401=False,
    )
    if response.is_error and getattr(response.error_code, "value", None) in {
        "FORBIDDEN_ENDPOINT", "PREMIUM_REQUIRED", "AUTH_INVALID", "AUTH_EXPIRED",
    }:
        _persist(path, {**receipt, "state": "DENIED"})
        raise TransferError("PROTECTED_RESOURCE", "Provider denied this write.")
    after = await _slot(client, plan_id, item["date"])
    wid = _match_slot(after, item)
    _need(wid is not None and wid not in rows and {k: v for k, v in after.items() if k != wid} == rows,
          "WRITE_UNVERIFIED")
    _persist(path, {**receipt, "state": "VERIFIED", "entries": {**receipt["entries"], "workout_id": wid}})
    return {"workout_id": wid, "created": True}


async def apply_library_batch(
    plan_id: int, expected_title: str, items: list[dict[str, Any]],
    dry_run: bool, expected_digest: str | None,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    try:
        _need(type(plan_id) is int and plan_id > 0 and isinstance(expected_title, str)
              and bool(expected_title.strip()) and type(dry_run) is bool
              and isinstance(items, list) and 1 <= len(items) <= 25, "INVALID_BATCH")
        _need(dry_run or expected_digest is not None, "PREVIEW_REQUIRED")
        async with TPClient() as client:
            binding, manifest = await _manifest(client, plan_id, expected_title, items)
            digest = _sha([binding, manifest])
            if not dry_run:
                _need(expected_digest == digest, "PREVIEW_CHANGED")
            directory = _state_dir()
            with nullcontext() if dry_run else _locked(directory, f"plan-{plan_id}"):
                before = {}
                for item in manifest:
                    rows = await _slot(client, plan_id, item["date"])
                    before[_slot_key(item)] = _match_slot(rows, item)
                for item in manifest:
                    key = _slot_key(item)
                    view = {k: v for k, v in item.items() if k not in {"date", "prescription"}}
                    if dry_run:
                        results.append({**view, "existing_workout_id": before[key]})
                        continue
                    rows = await _slot(client, plan_id, item["date"])
                    existing = _match_slot(rows, item)
                    _need(existing == before[key], "TARGET_CHANGED_AFTER_PREFLIGHT")
                    if existing is None:
                        fresh = await _get(client, f"/plans/v1/plans/{plan_id}")
                        _need(_writable_plan_anchor(fresh, plan_id, expected_title, binding["owner"])
                              == binding["anchor"], "TARGET_CHANGED_AFTER_PREFLIGHT")
                    result = await _insert(client, plan_id, directory, item, rows, existing)
                    results.append({**view, **result})
        return {"success": True, "plan_id": plan_id, "dry_run": dry_run,
                "preview_digest": digest, "items": results}
    except TransferError as exc:
        return {"isError": True, "success": False, "error_code": exc.code, "message": str(exc),
                "verified_items": results}
    except (httpx.RequestError, OSError, ValueError, OverflowError):
        return {"isError": True, "success": False, "error_code": "BATCH_UNVERIFIED",
                "message": "Read the destination and reconcile the same batch before retrying.",
                "verified_items": results}
