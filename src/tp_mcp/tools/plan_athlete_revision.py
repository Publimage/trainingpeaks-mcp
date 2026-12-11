"""Apply changed plan prescriptions to selected, verified athlete copies."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx

from tp_mcp.tools.exercise_media_gate import ExerciseMediaGateError
from tp_mcp.tools.plan_transfer import _state_directory
from tp_mcp.tools.plan_transfer_core import (
    TransferError,
    TransferRequest,
    _locked,
    _need,
    _persist,
    _read_journal,
    _request,
    _sha,
)
from tp_mcp.tools.plan_transfer_provider import (
    _CLASSIC_FIELDS,
    TrainingPeaksTransferGateway,
    _classic,
    _derived_velocity,
)
from tp_mcp.tools.plan_workout_writer import put_athlete_workout, stable, validate_reviewed_media_delta
from tp_mcp.tools.workout_revision import (
    TRANSFER_BUILDER_FIELDS,
    TRANSFER_FIELDS,
    TRANSFER_IDENTITY_FIELDS,
    merge_revision,
    projection,
    structure_value,
)
from tp_mcp.tools.workouts import _validate_structured_workout

_MAX_SELECTION = 25
_DENIED = {"FORBIDDEN_ENDPOINT", "PREMIUM_REQUIRED", "AUTH_INVALID", "AUTH_EXPIRED"}
_BASE_FIELDS = TRANSFER_FIELDS | TRANSFER_IDENTITY_FIELDS
_HASHED_DIFF_FIELDS = {"description", "structure", "structuredWorkout"}
_FILE_FIELDS = {
    "attachments", "fileAttachments", "deviceFiles", "attachmentFiles",
    "attachmentFileInfos", "workoutDeviceFileInfos",
}
_PROTECTED_FIELDS = set(_CLASSIC_FIELDS) | _FILE_FIELDS | {
    "workoutId", "athleteId", "workoutDay", "orderOnDay", "isHidden",
    "startTimePlanned", "startTime", "startTimeActual", "completed",
    "completedDate", "totalTime", "distance", "tssActual", "if", "calories",
    "powerAverage", "normalizedPowerActual", "heartRateAverage", "cadenceAverage", "elevationGain",
    "athleteComments", "coachComments", "workoutComments", "hasPrivateWorkoutNoteForCaller", "rpe", "feeling",
}


def _receipt_request(
    directory: Path, transfer_id: str, plan_id: int, athlete_id: int,
) -> tuple[TransferRequest, dict[str, Any]]:
    path = directory / f"{_sha(transfer_id)}.json"
    _need(not any(part.is_symlink() for part in (directory, *directory.parents)),
          "UNSAFE_JOURNAL", "Unsafe receipt directory.")
    _need(path.exists() or path.is_symlink(), "TRANSFER_RECEIPT_MISSING", "Use a verified transfer receipt.")
    receipt = _read_journal(path)
    bound = receipt["binding"].get("request")
    _need(isinstance(bound, dict) and bound.get("request_id") == transfer_id
          and bound.get("source_plan_id") == plan_id and bound.get("athlete_id") == athlete_id
          and receipt.get("state") == "DONE_VERIFIED",
          "TRANSFER_RECEIPT_SCOPE", "The completed receipt must match this plan and athlete.")
    request = TransferRequest(**bound)
    _request(request)
    return request, receipt


def _selection(receipt: dict[str, Any], ids: list[int]) -> dict[str, dict[str, Any]]:
    selected = {}
    seen = set()
    for source_id in sorted(ids):
        entry = receipt["entries"].get(f"classic:{source_id}")
        _need(isinstance(entry, dict) and entry.get("state") == "VERIFIED",
              "SOURCE_NOT_IN_TRANSFER", "The selected source workout has no verified classic copy.")
        target = entry.get("target_id")
        _need(isinstance(target, str) and target.isascii() and target.isdecimal() and int(target) > 0
              and target not in seen, "TARGET_WORKOUT_IDENTITY", "Invalid or duplicate destination ID.")
        seen.add(target)
        selected[str(source_id)] = entry
    return selected


async def _recover_bases(
    gateway: TrainingPeaksTransferGateway, request: TransferRequest,
    receipt: dict[str, Any], sources: set[str],
) -> dict[str, dict[str, Any]]:
    if not sources:
        return {}
    # Older receipts contain a source fingerprint, but no
    # per-workout baseline. Accept only the identical original provider snapshot.
    try:
        snapshot = await gateway.preflight(request)
    except TransferError:
        return {}
    if snapshot.digest != request.expected_source_digest or (
        _sha(asdict(snapshot)) != receipt["binding"].get("source_fingerprint")
    ):
        return {}
    return {item.source_id: projection(item.content, _BASE_FIELDS) for item in snapshot.items
            if item.kind == "classic" and item.source_id in sources}


def _completed(row: dict[str, Any]) -> bool:
    return bool(row.get("completed") or row.get("completedDate") or row.get("workoutDeviceFileInfos")
                or row.get("deviceFiles") or row.get("tssActual") or row.get("distance")
                or row.get("powerAverage") or row.get("heartRateAverage")) or row.get("totalTime") is not None


def _derived(row: dict[str, Any]) -> bool:
    return _derived_velocity(row.get("distancePlanned"), row.get("totalTimePlanned"), row.get("velocityPlanned"))


def _fingerprint(row: dict[str, Any], allow_derived: bool) -> str:
    # Bind the reviewed revision to the workout contract, not the per-read
    # envelope. The writer still passes through the full latest provider row.
    planned = {name for name, value in row.items() if name.endswith("Planned") and value is not None}
    fields = stable({name: row.get(name) for name in _PROTECTED_FIELDS | planned})
    for name in _FILE_FIELDS:
        if fields[name] is None:
            fields[name] = []
    for name in ("structure", "structuredWorkout"):
        if name in fields and fields[name] is not None:
            parsed = structure_value(fields[name])
            if parsed is not None:
                fields[name] = parsed
    if allow_derived and (fields.get("velocityPlanned") is None or _derived(fields)):
        fields.pop("velocityPlanned", None)
    return _sha(fields)


def _valid_builder(row: dict[str, Any]) -> bool:
    structure = row.get("structure")
    return (isinstance(structure, dict) and _validate_structured_workout(structure) is None
            and bool(structure.get("structure")) and bool(structure.get("polyline"))
            and type(row.get("totalTimePlanned")) in (float, int) and row["totalTimePlanned"] > 0)


async def _prepare(
    gateway: TrainingPeaksTransferGateway, request: TransferRequest,
    mapping: dict[str, dict[str, Any]], sources: dict[str, dict[str, Any]],
    baselines: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    entries = {}
    for sid, linked in mapping.items():
        target = linked["target_id"]
        raw = await gateway.classic_target(request.athlete_id, target)
        source = sources[sid]
        baseline = baselines.get(sid)
        entry: dict[str, Any] = {"target": target, "state": "SKIPPED", "changes": {}, "conflicts": []}
        entries[sid] = entry
        if _completed(raw):
            entry["reason"] = "COMPLETED"
            continue
        if raw.get("isLocked") is True:
            entry["reason"] = "LOCKED"
            continue
        if not baseline:
            entry["reason"] = "BASELINE_UNAVAILABLE"
            continue
        local = _classic(raw, source=False)
        identity = projection(baseline, TRANSFER_IDENTITY_FIELDS)
        if projection(source, TRANSFER_IDENTITY_FIELDS) != identity or (
            projection(local, TRANSFER_IDENTITY_FIELDS) != identity
        ):
            entry["reason"] = "SPORT_OR_POOL_CHANGED"
            continue
        if not all(_valid_builder(row) for row in (source, local, baseline)):
            entry["reason"] = "UNSUPPORTED_BUILDER"
            continue
        old_derived = baseline["velocityPlanned"] is None
        new_derived = source["velocityPlanned"] is None
        has_derived = old_derived and _derived(local)
        if has_derived:
            local["velocityPlanned"] = None
        changes, conflicts, next_base = merge_revision(source, local, baseline, builder_fields=TRANSFER_BUILDER_FIELDS)
        if has_derived and changes.keys() & {"distancePlanned", "totalTimePlanned"}:
            changes.setdefault("velocityPlanned", source["velocityPlanned"])
        validate_reviewed_media_delta(raw, changes, surface="athlete-calendar:plan-revision")
        delta: dict[str, dict[str, Any]] = {
            field: {"before_sha256": _sha(local.get(field)), "after_sha256": _sha(value)}
            if field in _HASHED_DIFF_FIELDS else {"before": raw.get(field), "after": value}
            for field, value in changes.items()
        }
        entry.update(state="READY", changes=changes, delta=delta, conflicts=conflicts, next_base=next_base,
                     before=_fingerprint(raw, old_derived), after=_fingerprint({**raw, **changes}, new_derived),
                     old_derived=old_derived, new_derived=new_derived)
    return entries


def _rows(operation: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"source_workout_id": int(sid), "athlete_workout_id": int(entry["target"]),
             "changed_fields": sorted(entry["changes"]), "preserved_local_fields": entry["conflicts"],
             "changes": entry.get("delta", {}),
             "status": entry.get("reason", entry["state"])}
            for sid, entry in operation["items"].items()]


async def _apply(
    gateway: TrainingPeaksTransferGateway, request: TransferRequest, title: str,
    path: Path, ledger: dict[str, Any], transfer_hash: str, operation: dict[str, Any],
    sources: dict[str, dict[str, Any]], source_matches: bool,
) -> int:
    athlete = request.athlete_id
    items = operation["items"]
    if not source_matches:
        # A newer source does not erase the old write intent. Independently
        # reconcile any issued writes, while leaving untouched items for a fresh preview.
        for entry in items.values():
            if entry["state"] == "READY":
                entry.update(state="SKIPPED", reason="SOURCE_CHANGED", changes={}, delta={})
    approved = {sid for sid, row in items.items() if row["state"] != "SKIPPED"}
    # Prefetch every selected destination before starting writes. An unknown
    # earlier result must be positively reconciled before processing anything else.
    for sid in approved:
        entry = items[sid]
        _need(entry["state"] in {"READY", "INTENT", "VERIFIED"}, "RECONCILIATION_REQUIRED",
              "A previous revision needs reconciliation.")
        waiting = entry["state"] == "READY"
        raw = await gateway.classic_target(athlete, entry["target"])
        _need(not _completed(raw) and raw.get("isLocked") is not True
              and _fingerprint(raw, entry["old_derived"] if waiting else entry["new_derived"])
              == entry["before" if waiting else "after"],
              "TARGET_CHANGED" if waiting else "RECONCILIATION_REQUIRED",
              "The destination changed or an earlier write could not be verified.")
    pending = {sid for sid in approved if items[sid]["state"] == "READY" and items[sid]["changes"]}
    if pending:
        fresh = await gateway.classic_revision_sources(request, title, pending)
        _need(all(projection(fresh[sid], _BASE_FIELDS) == sources[sid] for sid in pending),
              "SOURCE_CHANGED", "Run a fresh preview for the new source revision.")
    writes = 0
    for sid, entry in items.items():
        if sid not in approved:
            continue
        if sid in pending:
            raw = await gateway.classic_target(athlete, entry["target"])
            _need(not _completed(raw) and raw.get("isLocked") is not True
                  and _fingerprint(raw, entry["old_derived"]) == entry["before"],
                  "TARGET_CHANGED", "The destination changed since preview.")
            payload = {**raw, **entry["changes"]}
            for field in ("structure", "structuredWorkout"):
                if isinstance(payload.get(field), (dict, list)):
                    payload[field] = json.dumps(payload[field], ensure_ascii=False)
            entry["state"] = "INTENT"
            _persist(path, ledger)
            try:
                reply = await put_athlete_workout(gateway.client, athlete, entry["target"], payload, retry_auth=False)
            except httpx.RequestError:
                reply = None
            if reply is not None and reply.is_error and getattr(reply.error_code, "value", None) in _DENIED:
                entry["state"] = "DENIED"
                _persist(path, ledger)
                raise TransferError("PROTECTED_RESOURCE", "Provider denied this write.")
            after = await gateway.classic_target(athlete, entry["target"])
            _need(_fingerprint(after, entry["new_derived"]) == entry["after"], "WRITE_UNVERIFIED",
                  "Readback did not match the reviewed change. Do not retry the PUT.")
            writes += 1
        entry["state"] = "VERIFIED"
        _persist(path, ledger)
    for sid in approved:
        entry = items[sid]
        actual = await gateway.classic_target(athlete, entry["target"])
        _need(_fingerprint(actual, entry["new_derived"]) == entry["after"],
              "FINAL_READBACK_FAILED", "A destination changed during final readback.")
    by_transfer = ledger["entries"]["baselines"].setdefault(transfer_hash, {})
    by_transfer.update({sid: items[sid]["next_base"] for sid in approved})
    operation["state"] = "VERIFIED"
    _persist(path, ledger)
    return writes


async def tp_revise_transferred_classic_workouts(
    plan_id: int, expected_plan_title: str, athlete_id: int,
    transfer_request_id: str, source_workout_ids: list[int],
    execute: bool = False, expected_preview_digest: str | None = None,
) -> dict[str, Any]:
    operation: dict[str, Any] = {}
    try:
        _need(type(plan_id) is int and plan_id > 0 and type(athlete_id) is int and athlete_id > 0
              and isinstance(expected_plan_title, str) and bool(expected_plan_title.strip())
              and isinstance(transfer_request_id, str) and 1 <= len(transfer_request_id) <= 200
              and type(execute) is bool and isinstance(source_workout_ids, list)
              and 1 <= len(source_workout_ids) <= _MAX_SELECTION
              and all(type(x) is int and x > 0 for x in source_workout_ids)
              and len(source_workout_ids) == len(set(source_workout_ids)),
              "INVALID_REVISION_REQUEST", "Supply the plan, athlete, receipt and unique selected workout IDs.")
        _need(not execute or (isinstance(expected_preview_digest, str)
              and re.fullmatch(r"[a-f0-9]{64}", expected_preview_digest) is not None),
              "PREVIEW_REQUIRED", "Supply the exact digest from the read-only preview.")
        root = _state_directory()
        directory = root / "revisions"
        path = directory / f"athlete-{athlete_id}.json"
        transfer_hash = _sha(transfer_request_id)
        with _locked(root, f"athlete-{athlete_id}") if execute else nullcontext():
            _need(not directory.is_symlink(), "UNSAFE_JOURNAL", "Unsafe revision directory.")
            request, receipt = _receipt_request(root, transfer_request_id, plan_id, athlete_id)
            mapping = _selection(receipt, source_workout_ids)
            empty: dict[str, Any] = {"schema": "PLAN_TRANSFER_V1", "binding": {"athlete_id": athlete_id},
                                     "entries": {"baselines": {}, "operation": None}}
            ledger = _read_journal(path) if path.exists() or path.is_symlink() else empty
            _need(ledger["binding"] == empty["binding"], "REVISION_SCOPE_CHANGED", "Revision receipt differs.")
            previous = ledger["entries"]["operation"]
            async with TrainingPeaksTransferGateway() as gateway:
                selection = _sha([asdict(request), expected_plan_title, sorted(source_workout_ids)])
                resuming = execute and previous and previous["digest"] == expected_preview_digest
                try:
                    sources = await gateway.classic_revision_sources(request, expected_plan_title, set(mapping))
                    sources = {sid: projection(row, _BASE_FIELDS) for sid, row in sources.items()}
                except TransferError as exc:
                    if not resuming or exc.code not in {"SOURCE_WORKOUT_MISSING", "SOURCE_TITLE_CHANGED"}:
                        raise
                    sources = {}
                binding = _sha([selection, sources])
                if resuming:
                    _need(previous["selection"] == selection, "REVISION_SCOPE_CHANGED", "The selection changed.")
                    operation = previous
                else:
                    _need(not execute or previous is None or previous["state"] == "VERIFIED",
                          "RECONCILIATION_REQUIRED", "Reconcile the previous revision before starting another.")
                    saved = ledger["entries"]["baselines"].get(transfer_hash, {})
                    bases = {sid: saved.get(sid) or entry["revision_base"] for sid, entry in mapping.items()
                             if saved.get(sid) or entry.get("revision_base")}
                    bases.update(await _recover_bases(gateway, request, receipt, set(mapping) - bases.keys()))
                    items = await _prepare(gateway, request, mapping, sources, bases)
                    operation = {"selection": selection, "binding": binding, "digest": _sha([binding, items]),
                                 "state": "READY", "items": items}
                    _need(not execute or operation["digest"] == expected_preview_digest,
                          "PREVIEW_CHANGED", "The source or destinations differ from the preview.")
                writes = 0
                if execute:
                    directory.mkdir(exist_ok=True, mode=0o700)
                    ledger["entries"]["operation"] = operation
                    writes = await _apply(gateway, request, expected_plan_title, path, ledger, transfer_hash,
                                          operation, sources, binding == operation["binding"])
        return {"success": True, "plan_id": plan_id, "athlete_id": athlete_id, "preview": not execute,
                "preview_digest": operation["digest"], "source_revision_digest": operation["binding"],
                "provider_writes": writes, "items": _rows(operation)}
    except TransferError as exc:
        return {"isError": True, "success": False, "error_code": exc.code, "message": str(exc),
                "preview_digest": operation.get("digest"), "source_revision_digest": operation.get("binding"),
                "items": _rows(operation) if operation else []}
    except ExerciseMediaGateError:
        return {"isError": True, "success": False, "error_code": "EXERCISE_MEDIA_GATE"}
    except (httpx.RequestError, OSError, TypeError, ValueError, KeyError):
        return {"isError": True, "success": False, "error_code": "REVISION_UNVERIFIED",
                "message": "Read the destination and reconcile the same reviewed revision before retrying."}
