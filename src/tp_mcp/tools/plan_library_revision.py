"""Reconcile selected classic plan workouts with a revised library template."""

from __future__ import annotations

import re
from contextlib import nullcontext
from math import isfinite
from pathlib import Path
from typing import Any, cast

import httpx

from tp_mcp.client import TPClient
from tp_mcp.tools.exercise_media_gate import ExerciseMediaGateError
from tp_mcp.tools.plan_library_batch import (
    _get,
    _library_template,
    _plan_span,
    _slot,
    _state_dir,
    _structure,
    _writable_plan_anchor,
)
from tp_mcp.tools.plan_transfer_core import TransferError, _locked, _persist, _read_journal, _sha
from tp_mcp.tools.plan_transfer_provider import _day, _need, _rows
from tp_mcp.tools.plan_workout_writer import put_plan_workout, stable, validate_reviewed_media_delta
from tp_mcp.tools.workouts import _validate_structured_workout

_METRICS = {"structure", "totalTimePlanned", "distancePlanned", "tssPlanned", "ifPlanned"}
_FIELDS = _METRICS | {"title", "description"}
_DENIED = {"FORBIDDEN_ENDPOINT", "PREMIUM_REQUIRED", "AUTH_INVALID", "AUTH_EXPIRED"}
_MAX_ITEMS = 25


def _projection(row: dict[str, Any], fields: set[str]) -> dict[str, Any]:
    values = {field: row.get(field) for field in fields}
    if "structure" in values:
        values["structure"] = _structure(values["structure"])
    return values


def _fields_to_patch(
    source: dict[str, Any], target: dict[str, Any], baseline: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Three-way merge against the explicit prior source, treating Builder and totals as one unit."""
    changes: dict[str, Any] = {}
    conflicts: list[str] = []
    for group in ({"title"}, {"description"}, _METRICS):
        if not group <= baseline.keys():
            continue
        old = _projection(baseline, group)
        local = _projection(target, group)
        new = _projection(source, group)
        if old == new or local == new:
            continue
        if local != old:
            conflicts.extend(sorted(field for field in group if local[field] != old[field]))
            continue
        changes.update({field: new[field] for field in group if new[field] != old[field]})
    return changes, conflicts


def _check_prescription(row: dict[str, Any]) -> None:
    structure = _structure(row.get("structure"))
    hours = row.get("totalTimePlanned")
    _need(isinstance(structure, dict) and bool(structure.get("structure"))
          and _validate_structured_workout(structure) is None and bool(structure.get("polyline"))
          and type(hours) in (int, float) and isfinite(hours) and cast(float, hours) > 0,
          "INVALID_CLASSIC_PRESCRIPTION")
    for field in ("distancePlanned", "tssPlanned", "ifPlanned"):
        value = row.get(field)
        _need(value is None or type(value) in (int, float) and isfinite(value) and value >= 0,
              "INVALID_CLASSIC_PRESCRIPTION")
    if row.get("workoutTypeValueId") == 1:
        distance = row.get("distancePlanned")
        _need(type(distance) in (int, float) and cast(float, distance) > 0, "SWIM_DISTANCE_REQUIRED")


async def _scope(client: TPClient, plan_id: int, title: str, owner: int) -> dict[str, Any]:
    plan = await _get(client, f"/plans/v1/plans/{plan_id}")
    anchor = _writable_plan_anchor(plan, plan_id, title, owner)
    count = plan.get("workoutCount")
    _need(type(count) is int and count > 0, "PLAN_COUNT_INVALID")
    return {"start": str(_day(plan["startDate"])), "anchor": anchor,
            "span": _plan_span(plan, anchor), "count": count}


async def _sources(client: TPClient, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    library_ids = _rows(await _get(client, "/exerciselibrary/v2/libraries"), "LIBRARY_INVENTORY_INVALID")
    libs: dict[int, list[dict[str, Any]]] = {}
    sources = []
    for item in items:
        raw = await _library_template(client, library_ids, libs, item["library_id"], item["item_id"],
                                      item["expected_source_title"])
        source = {**_projection(raw, _FIELDS), "title": raw["itemName"], "workoutTypeValueId": raw.get("workoutTypeId")}
        _check_prescription(source)
        sources.append(source)
    return sources


def _validate(items: list[dict[str, Any]]) -> None:
    _need(isinstance(items, list) and 1 <= len(items) <= _MAX_ITEMS, "INVALID_BATCH")
    seen: set[int] = set()
    for item in items:
        _need(isinstance(item, dict), "INVALID_BATCH_ITEM")
        for field in ("workout_id", "library_id", "item_id"):
            value = item.get(field)
            _need(type(value) is int and value > 0, "INVALID_BATCH_ITEM")
        date = item.get("workout_date")
        _need(isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) is not None, "INVALID_DATE")
        _day(date)
        for field in ("expected_workout_title", "expected_source_title"):
            value = item.get(field)
            _need(isinstance(value, str) and bool(value.strip()) and len(value) <= 255, "INVALID_TITLE")
        raw_baseline = item.get("baseline")
        if not isinstance(raw_baseline, dict):
            raise TransferError("INVALID_BASELINE", "Use verified values from the prior library revision.")
        baseline = raw_baseline
        _need(bool(baseline) and baseline.keys() <= _FIELDS
              and (not baseline.keys() & _METRICS or baseline.keys() >= _METRICS), "INVALID_BASELINE")
        _need("title" not in baseline or isinstance(baseline["title"], str), "INVALID_BASELINE")
        _need(baseline.get("description") is None or isinstance(baseline["description"], str), "INVALID_BASELINE")
        if baseline.keys() >= _METRICS:
            _check_prescription(baseline)
        _need(item["workout_id"] not in seen, "DUPLICATE_WORKOUT_ID")
        seen.add(item["workout_id"])


async def _prepare(
    client: TPClient, plan_id: int, scope: dict[str, Any],
    items: list[dict[str, Any]], sources: list[dict[str, Any]],
) -> dict[str, Any]:
    entries = {}
    days: dict[str, dict[str, dict[str, Any]]] = {}
    for item, source in zip(items, sources, strict=True):
        wid = str(item["workout_id"])
        day = item["workout_date"]
        _need(0 <= (_day(day) - _day(scope["anchor"])).days < scope["span"], "TARGET_SLOT_OUTSIDE_PLAN")
        if day not in days:
            days[day] = await _slot(client, plan_id, day)
        target = days[day].get(wid)
        if target is None:
            raise TransferError("TARGET_IDENTITY_MISMATCH", "Workout ID was absent on the specified plan date.")
        _need(target.get("workoutId") == item["workout_id"]
              and target.get("title") == item["expected_workout_title"]
              and type(source["workoutTypeValueId"]) is int
              and 1 <= source["workoutTypeValueId"] <= 13
              and target.get("workoutTypeValueId") == source["workoutTypeValueId"],
              "TARGET_IDENTITY_MISMATCH")
        _check_prescription(target)
        changes, conflicts = _fields_to_patch(source, target, item["baseline"])
        if changes.keys() & _METRICS:
            _check_prescription({**target, **changes})
        validate_reviewed_media_delta(target, changes, surface="training-plan:library-revision")
        entries[wid] = {"day": day, "before": stable(target), "after": stable({**target, **changes}),
                        "changes": changes, "conflicts": conflicts, "state": "READY"}
    return entries


def _report_item(wid: str, entry: dict[str, Any], *, written: bool = False) -> dict[str, Any]:
    changes = {field: {"before": _sha(_structure(entry["before"].get(field))), "after": _sha(value)}
               if field == "structure" else {"before": entry["before"].get(field), "after": value}
               for field, value in entry["changes"].items()}
    return {"workout_id": int(wid), "changes": changes, "preserved_local_fields": entry["conflicts"],
            "written": written}


async def _execute(
    client: TPClient, plan_id: int, title: str, owner: int, scope: dict[str, Any],
    path: Path, receipt: dict[str, Any], verified: list[dict[str, Any]],
) -> None:
    # Validate all destinations before issuing any PUT, even when resuming.
    entries = receipt["entries"]
    for wid, entry in entries.items():
        rows = await _slot(client, plan_id, entry["day"])
        current = stable(rows.get(wid))
        _need(entry["state"] in {"READY", "INTENT", "VERIFIED"}, "RECONCILIATION_REQUIRED")
        expected = entry["before"] if entry["state"] == "READY" else entry["after"]
        _need(current == expected, "RECONCILIATION_REQUIRED" if entry["state"] == "INTENT" else "TARGET_CHANGED")
        if entry["state"] == "INTENT":
            neighbors = {key: stable(value) for key, value in rows.items() if key != wid}
            _need(neighbors == entry["neighbors"], "RECONCILIATION_REQUIRED")

    for wid, entry in entries.items():
        written = False
        if entry["changes"] and entry["state"] == "READY":
            _need(await _scope(client, plan_id, title, owner) == scope, "PLAN_CHANGED")
            rows = await _slot(client, plan_id, entry["day"])
            _need(stable(rows.get(wid)) == entry["before"], "TARGET_CHANGED")
            before = {key: stable(value) for key, value in rows.items() if key != wid}
            entry["neighbors"] = before
            entry["state"] = "INTENT"
            _persist(path, receipt)
            try:
                reply = await put_plan_workout(client, plan_id, int(wid), {**rows[wid], **entry["changes"]})
            except httpx.RequestError:
                reply = None
            if reply is not None and reply.is_error and getattr(reply.error_code, "value", None) in _DENIED:
                entry["state"] = "DENIED"
                _persist(path, receipt)
                raise TransferError("PROTECTED_RESOURCE", "Provider denied this write.")
            after = await _slot(client, plan_id, entry["day"])
            if stable(after.get(wid)) != entry["after"] or {
                key: stable(value) for key, value in after.items() if key != wid
            } != before:
                if stable(after.get(wid)) == entry["after"]:
                    entry["state"] = "REVIEW_REQUIRED"
                    _persist(path, receipt)
                raise TransferError("WRITE_UNVERIFIED", "Provider readback differed from the reviewed revision.")
            written = True
        entry["state"] = "VERIFIED"
        _persist(path, receipt)
        verified.append(_report_item(wid, entry, written=written))
    for wid, entry in entries.items():
        rows = await _slot(client, plan_id, entry["day"])
        _need(stable(rows.get(wid)) == entry["after"], "FINAL_READBACK_FAILED")
    _need(await _scope(client, plan_id, title, owner) == scope, "PLAN_CHANGED")
    receipt["state"] = "VERIFIED"
    _persist(path, receipt)


async def tp_revise_training_plan_library_workouts(
    plan_id: int, expected_plan_title: str, items: list[dict[str, Any]],
    dry_run: bool = True, expected_preview_digest: str | None = None,
) -> dict[str, Any]:
    verified: list[dict[str, Any]] = []
    try:
        _need(type(plan_id) is int and plan_id > 0 and isinstance(expected_plan_title, str)
              and bool(expected_plan_title.strip()) and type(dry_run) is bool, "INVALID_BATCH")
        _need(dry_run or isinstance(expected_preview_digest, str)
              and re.fullmatch(r"[a-f0-9]{64}", expected_preview_digest) is not None, "PREVIEW_REQUIRED")
        _validate(items)
        async with TPClient() as client:
            coach = await client._get_user_data()
            owner = coach.get("personId") if isinstance(coach, dict) else None
            _need(type(owner) is int and owner > 0, "PROTECTED_RESOURCE")
            directory = _state_dir()
            with nullcontext() if dry_run else _locked(directory, f"plan-{plan_id}"):
                scope = await _scope(client, plan_id, expected_plan_title, owner)
                sources = await _sources(client, items)
                binding = {"request": _sha([plan_id, expected_plan_title, owner, scope, items, sources])}
                path = directory / f"revision-{plan_id}.json"
                receipt = _read_journal(path) if not dry_run and (path.exists() or path.is_symlink()) else None
                if receipt and receipt["binding"].get("digest") == expected_preview_digest:
                    _need(receipt["binding"].get("request") == binding["request"], "PREVIEW_CHANGED")
                    digest = expected_preview_digest
                else:
                    _need(receipt is None or receipt.get("state") == "VERIFIED", "RECONCILIATION_REQUIRED")
                    entries = await _prepare(client, plan_id, scope, items, sources)
                    digest = _sha([binding, entries])
                    _need(dry_run or digest == expected_preview_digest, "PREVIEW_CHANGED")
                    receipt = {"schema": "PLAN_TRANSFER_V1", "binding": {**binding, "digest": digest},
                               "entries": entries, "state": "READY"}
                if dry_run:
                    verified = [_report_item(wid, entry) for wid, entry in receipt["entries"].items()]
                else:
                    await _execute(client, plan_id, expected_plan_title, owner, scope, path, receipt, verified)
        return {"success": True, "plan_id": plan_id, "dry_run": dry_run, "preview_digest": digest,
                "provider_writes": sum(row["written"] for row in verified), "items": verified}
    except TransferError as exc:
        return {"isError": True, "error_code": exc.code, "message": str(exc), "verified_items": verified}
    except ExerciseMediaGateError:
        return {"isError": True, "error_code": "EXERCISE_MEDIA_GATE", "verified_items": verified}
    except (httpx.RequestError, OSError, ValueError, OverflowError):
        return {"isError": True, "error_code": "REVISION_UNVERIFIED", "verified_items": verified}
