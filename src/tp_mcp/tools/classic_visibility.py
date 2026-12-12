"""Preview and verify visibility-only changes on classic calendar workouts."""

from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from tp_mcp.client import TPClient
from tp_mcp.client.context import athlete_override
from tp_mcp.tools._validation import DateRangeInput
from tp_mcp.tools.plan_athlete_revision import _completed, _fingerprint
from tp_mcp.tools.plan_transfer import _state_directory
from tp_mcp.tools.plan_transfer_core import TransferError, _locked, _need, _persist, _read_journal, _sha
from tp_mcp.tools.plan_transfer_provider import _day
from tp_mcp.tools.plan_workout_writer import athlete_workout_path, put_athlete_workout


def _positive_id(value: Any) -> bool:
    return type(value) is str and value.isascii() and value.isdecimal() and not value.startswith("0")


async def _read(client: TPClient, path: str, expected_type: type) -> Any:
    result = await client.get(path)
    _need(not result.is_error and isinstance(result.data, expected_type), "READ_FAILED",
          "Could not verify the calendar inventory or workout.")
    return result.data


async def _selected_ids(
    client: TPClient, athlete: int, ids: list[str] | None, span: DateRangeInput | None,
) -> list[str]:
    if span is not None:
        route = f"/fitness/v6/athletes/{athlete}/workouts/{span.start_date}/{span.end_date}"
        rows = await _read(client, route, list)
        _need(all(isinstance(row, dict) for row in rows), "INVALID_INVENTORY", "Invalid calendar inventory.")
        ids = [str(row.get("workoutId")) for row in rows
               if span.start_date <= _day(row.get("workoutDay")) <= span.end_date]
    assert ids is not None
    _need(all(_positive_id(wid) for wid in ids) and len(ids) == len(set(ids)),
          "INVALID_WORKOUT_IDS", "Workout IDs must be unique positive IDs.")
    return sorted(ids)


async def _workout(
    client: TPClient, athlete: int, wid: str, span: DateRangeInput | None,
) -> dict[str, Any]:
    row = await _read(client, athlete_workout_path(athlete, wid), dict)
    _need(str(row.get("workoutId")) == wid and row.get("athleteId") == athlete,
          "PROTECTED_RESOURCE", "Workout is outside the selected calendar.")
    _need(type(row.get("workoutTypeValueId")) is int and row.get("workoutType") != "StructuredStrength",
          "UNSUPPORTED_WORKOUT", "Use the native Strength tool for native workouts.")
    _need(type(row.get("isHidden")) is bool, "VISIBILITY_UNAVAILABLE", "Visibility is unknown.")
    if span is not None:
        _need(span.start_date <= _day(row.get("workoutDay")) <= span.end_date,
              "PROVIDER_DRIFT", "A workout moved outside the selected window.")
    return row


def _entry(row: dict[str, Any], hidden: bool) -> dict[str, Any]:
    status = "READY"
    if row["isHidden"] is hidden:
        status = "CURRENT"
    elif _completed(row) or row.get("isLocked") is True:
        status = "PROTECTED"
    return {"state": status, "was_hidden": row["isHidden"], "before": _fingerprint(row, False),
            "after": _fingerprint({**row, "isHidden": hidden}, False) if status == "READY"
            else _fingerprint(row, False)}


async def _apply(
    client: TPClient, athlete: int, span: DateRangeInput | None, hidden: bool,
    receipt: dict[str, Any], path: Path, result: dict[str, Any],
) -> None:
    entries = receipt["entries"]
    for wid, entry in entries.items():
        row = await _workout(client, athlete, wid, span)
        state = entry["state"]
        _need(state in {"READY", "CURRENT", "PROTECTED", "INTENT", "VERIFIED"} and
              _fingerprint(row, False) == entry["after" if state in {"INTENT", "VERIFIED"} else "before"],
              "RECONCILIATION_REQUIRED" if state in {"INTENT", "DENIED"} else "PROVIDER_DRIFT",
              "A previous write is unverified or a workout changed since preview.")
    for wid, entry in entries.items():
        if entry["state"] == "READY":
            row = await _workout(client, athlete, wid, span)
            _need(_fingerprint(row, False) == entry["before"], "PROVIDER_DRIFT", "A workout changed before writing.")
            entry["state"] = "INTENT"
            _persist(path, receipt)
            result["write_attempts"] += 1
            reply = None
            with suppress(httpx.RequestError):
                reply = await put_athlete_workout(client, athlete, wid, {**row, "isHidden": hidden}, retry_auth=False)
            if reply is not None and reply.is_error and getattr(reply.error_code, "value", None) in {
                "FORBIDDEN_ENDPOINT", "PREMIUM_REQUIRED", "AUTH_INVALID", "AUTH_EXPIRED",
            }:
                entry["state"] = "DENIED"
                _persist(path, receipt)
                raise TransferError("PROTECTED_RESOURCE", "Provider denied this write.")
            after = await _workout(client, athlete, wid, span)
            _need(_fingerprint(after, False) == entry["after"], "WRITE_UNVERIFIED",
                  "Readback did not match. Do not retry the write.")
            result["provider_writes"] += 1
        if entry["state"] in {"READY", "INTENT"}:
            entry["state"] = "VERIFIED"
            _persist(path, receipt)
    receipt["state"] = "VERIFIED"
    _persist(path, receipt)


async def set_classic_visibility(
    is_hidden: bool, workout_ids: list[str] | None, start_date: str | None,
    end_date: str | None, dry_run: bool, expected_preview_digest: str | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"dry_run": dry_run, "provider_writes": 0, "write_attempts": 0}
    try:
        _need(type(is_hidden) is bool and type(dry_run) is bool and athlete_override.get() is not None,
              "VALIDATION_ERROR", "Supply the athlete and an explicit boolean visibility.")
        _need((start_date is None) == (end_date is None), "VALIDATION_ERROR", "Supply both dates or neither.")
        _need((workout_ids is None) != (start_date is None) and
              (workout_ids is None or isinstance(workout_ids, list) and bool(workout_ids)),
              "VALIDATION_ERROR", "Supply workout_ids or an inclusive date range.")
        _need(dry_run or expected_preview_digest is not None, "PREVIEW_REQUIRED", "Use the digest from the preview.")
        span = None if start_date is None else DateRangeInput.model_validate(
            {"start_date": start_date, "end_date": end_date})
        async with TPClient() as client:
            athlete = await client.ensure_athlete_id()
            _need(athlete is not None and athlete > 0, "ATHLETE_NOT_AUTHORIZED",
                  "Athlete identity could not be verified.")
            assert athlete is not None
            root = _state_directory()
            with nullcontext() if dry_run else _locked(root, f"athlete-{athlete}"):
                ids = await _selected_ids(client, athlete, workout_ids, span)
                selection = {"athlete_id": athlete, "ids": ids, "start": start_date, "end": end_date,
                             "is_hidden": is_hidden}
                directory = root / "classic-visibility"
                _need(not directory.is_symlink(), "UNSAFE_JOURNAL", "Unsafe receipt directory.")
                path = directory / f"{athlete}.json"
                previous = _read_journal(path) if not dry_run and (path.exists() or path.is_symlink()) else None
                if previous and previous["binding"].get("digest") == expected_preview_digest:
                    _need(previous["binding"]["selection"] == selection, "PREVIEW_CHANGED", "Selection changed.")
                    receipt = previous
                else:
                    _need(previous is None or previous["state"] == "VERIFIED", "RECONCILIATION_REQUIRED",
                          "Verify the earlier operation before attempting a new write.")
                    entries = {wid: _entry(await _workout(client, athlete, wid, span), is_hidden) for wid in ids}
                    digest = _sha([selection, entries])
                    _need(dry_run or digest == expected_preview_digest, "PREVIEW_CHANGED", "Run a fresh preview.")
                    receipt = {"schema": "PLAN_TRANSFER_V1", "binding": {"digest": digest, "selection": selection},
                               "state": "READY", "entries": entries}
                result.update(athlete_id=athlete, is_hidden=is_hidden, preview_digest=receipt["binding"]["digest"])
                if not dry_run:
                    directory.mkdir(exist_ok=True, mode=0o700)
                    await _apply(client, athlete, span, is_hidden, receipt, path, result)
                result["workouts"] = [{"workout_id": wid, "status": entry["state"], "was_hidden": entry["was_hidden"]}
                                      for wid, entry in receipt["entries"].items()]
        return {"success": True, **result}
    except TransferError as exc:
        return {"isError": True, "error_code": exc.code, "message": str(exc), **result}
    except (ValidationError, TypeError, ValueError):
        return {"isError": True, "error_code": "VALIDATION_ERROR", **result}
    except (OSError, httpx.RequestError):
        return {"isError": True, "error_code": "VISIBILITY_UNVERIFIED", **result}
