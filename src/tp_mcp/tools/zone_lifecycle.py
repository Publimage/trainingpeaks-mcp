"""Guarded lifecycle of a single explicitly selected zone set.

The native calculator is read-only. All persistence uses the established
zone-array writer; no workout structures are edited by this module.
"""
import copy
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from tp_mcp.client import TPClient
from tp_mcp.client.context import athlete_override
from tp_mcp.tools.settings import _METRIC_KEYS, _ZONE_WTID, _calculated_zones, _put_zone_array
from tp_mcp.tools.zone_restore import _digest, _error, _number, _valid_snapshot

# Private MCP state, never the public code repository.
_RECEIPT_DIR = Path.home() / ".trainingpeaks-mcp" / "zone_snapshots"


def _save_receipt(receipt: dict[str, Any]) -> None:
    """Persist the exact before/after binding before any provider mutation."""
    _RECEIPT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _RECEIPT_DIR.is_symlink() or _RECEIPT_DIR.stat().st_mode & 0o077:
        raise OSError("Zone snapshot directory must be private and not a symlink.")
    path = _RECEIPT_DIR / (receipt["preview_digest"] + ".json")
    encoded = json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False)
    # Atomic publication without replacing an earlier receipt.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=_RECEIPT_DIR, delete=False) as tmp:
        temp_path = Path(tmp.name)
        try:
            tmp.write(encoded)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.chmod(temp_path, 0o600)
            try:
                os.link(temp_path, path)
            except FileExistsError:
                if path.is_symlink() or path.stat().st_mode & 0o077 or path.read_text() != encoded:
                    raise OSError("Existing receipt is not an identical private snapshot.") from None
        finally:
            temp_path.unlink(missing_ok=True)


async def tp_get_zone_snapshot(expected_athlete_id: int, snapshot_id: str) -> dict[str, Any]:
    """Retrieve a previously saved rollback receipt for the explicit authorized athlete."""
    if (type(expected_athlete_id) is not int or expected_athlete_id <= 0
            or athlete_override.get() != str(expected_athlete_id)):
        return _error("TARGET_MISMATCH", "Supply the exact numeric athlete ID.")
    if not isinstance(snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_id):
        return _error("VALIDATION_ERROR", "Snapshot ID must be a SHA-256 digest.")
    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if athlete_id != expected_athlete_id:
            return _error("TARGET_MISMATCH", "Resolved athlete does not match expected athlete ID.")
        arrays, err = await _read(client, athlete_id)
        if err is not None or arrays is None:
            return err or _error("INVALID_SETTINGS", "Cannot verify authorized athlete.")
    path = _RECEIPT_DIR / (snapshot_id + ".json")
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            return _error("SNAPSHOT_UNAVAILABLE", "Private snapshot unavailable.")
        receipt = json.loads(path.read_text())
        keys = ("athlete_id", "metric", "workout_type_id", "action", "before_groups", "after_groups", "other_metrics")
        binding = {k: receipt[k] for k in keys}
        if receipt["athlete_id"] != expected_athlete_id or _digest(binding) != snapshot_id:
            return _error("SNAPSHOT_UNAVAILABLE", "Snapshot identity or integrity mismatch.")
    except (OSError, TypeError, ValueError, KeyError):
        return _error("SNAPSHOT_UNAVAILABLE", "Private snapshot unavailable.")
    return {"success": True, "snapshot_id": snapshot_id, "receipt": receipt}


async def _read(client: TPClient, athlete_id: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    response = await client.get(f"/fitness/v1/athletes/{athlete_id}/settings")
    if response.is_error:
        return None, _error(response.error_code.value if response.error_code else "API_ERROR", response.message)
    if not isinstance(response.data, dict) or response.data.get("athleteId") != athlete_id:
        return None, _error("TARGET_MISMATCH", "Settings do not confirm the expected athlete ID.")
    arrays = {}
    for metric, (key, _) in _METRIC_KEYS.items():
        groups = response.data.get(key)
        if not isinstance(groups, list) or not all(isinstance(g, dict) for g in groups):
            return None, _error("INVALID_SETTINGS", f"Missing or malformed {key}.")
        ids = [g.get("workoutTypeId") for g in groups]
        if any(type(i) is not int for i in ids) or len(set(ids)) != len(ids):
            return None, _error("INVALID_SETTINGS", f"Ambiguous sport IDs in {key}.")
        arrays[metric] = groups
    return arrays, None


def _index(groups: list[dict[str, Any]], sport: int) -> int | None:
    return next((i for i, group in enumerate(groups) if group.get("workoutTypeId") == sport), None)


def _threshold_valid(metric: str, value: Any) -> bool:
    if not _number(value) or value <= 0:
        return False
    if metric == "power":
        return value <= 2000
    if metric == "heartrate":
        return 50 < value <= 250
    return True


async def tp_manage_zone_set(
    metric: str,
    workout_type_id: int,
    expected_athlete_id: int,
    expected_groups: list[dict[str, Any]],
    action: str,
    calculation_method: int | None = None,
    threshold: float | None = None,
    maximum_heart_rate: int | None = None,
    resting_heart_rate: int | None = None,
    distance: int | None = None,
    restore_snapshot: dict[str, Any] | None = None,
    restore_index: int | None = None,
    dry_run: bool = True,
    expected_preview_digest: str | None = None,
) -> dict[str, Any]:
    """Calculate/create/change, delete, or restore a single zone set.

    Expected groups is the exact current array from athlete settings.
    A receipt returns full before/after arrays for lossless rollback.
    No implicit fallback to Default; deleting Default is prohibited.
    Calculator failure never falls back to invented bands.
    """
    if (
        metric not in _METRIC_KEYS or action not in ("calculate", "delete", "restore")
        or type(workout_type_id) is not int or workout_type_id not in _ZONE_WTID.values()
        or type(expected_athlete_id) is not int or expected_athlete_id <= 0
        or type(dry_run) is not bool or not isinstance(expected_groups, list)
        or not all(isinstance(g, dict) and type(g.get("workoutTypeId")) is int for g in expected_groups)
        or len({g["workoutTypeId"] for g in expected_groups}) != len(expected_groups)
    ):
        return _error("VALIDATION_ERROR", "Invalid metric, sport, athlete, action or exact baseline array.")
    if athlete_override.get() != str(expected_athlete_id):
        return _error("TARGET_MISMATCH", "Supply athlete as the exact expected numeric athlete ID.")
    if not dry_run and (
        not isinstance(expected_preview_digest, str) or len(expected_preview_digest) != 64
    ):
        return _error("PREVIEW_REQUIRED", "Execute requires an exact preview digest.")
    if action == "delete" and workout_type_id == 0:
        return _error("DEFAULT_PROTECTED", "The default zone group cannot be deleted.")
    calc_args = (calculation_method, threshold, maximum_heart_rate, resting_heart_rate, distance)
    if action != "calculate" and any(v is not None for v in calc_args):
        return _error("VALIDATION_ERROR", "Calculator inputs are only permitted for calculate.")
    if action != "restore" and (restore_snapshot is not None or restore_index is not None):
        return _error("VALIDATION_ERROR", "Snapshot/index are only permitted for restore.")
    if action == "restore" and not _valid_snapshot(restore_snapshot, workout_type_id):
        return _error("VALIDATION_ERROR", "Restore requires the complete valid saved group.")
    idx = _index(expected_groups, workout_type_id)
    current = expected_groups[idx] if idx is not None else None
    if action == "delete" and current is None:
        return _error("ZONE_SET_NOT_FOUND", "Delete requires an existing exact baseline group.")
    if restore_index is not None and (
        type(restore_index) is not int or not 0 <= restore_index <= len(expected_groups)
        or (idx is not None and idx != restore_index)
    ):
        return _error("VALIDATION_ERROR", "Restore index must match an existing group or valid insertion position.")
    if action == "calculate":
        if type(calculation_method) is not int or calculation_method < 0:
            return _error("VALIDATION_ERROR", "Explicit native calculator method required.")
        if not _threshold_valid(metric, threshold):
            return _error("VALIDATION_ERROR", "Threshold must be positive and valid in native metric units.")
        if metric != "heartrate" and (maximum_heart_rate is not None or resting_heart_rate is not None):
            return _error("VALIDATION_ERROR", "Heart-rate anchors require heartrate metric.")
        if metric != "speed" and distance is not None:
            return _error("VALIDATION_ERROR", "Distance anchor requires speed metric.")
        if distance is not None and (type(distance) is not int or distance < 0):
            return _error("VALIDATION_ERROR", "Distance must be a nonnegative integer.")
        if maximum_heart_rate is not None and (
            type(maximum_heart_rate) is not int or not 50 < maximum_heart_rate <= 250
        ):
            return _error("VALIDATION_ERROR", "Invalid maximum heart rate.")
        if resting_heart_rate is not None and (
            type(resting_heart_rate) is not int or not 20 < resting_heart_rate <= 120
        ):
            return _error("VALIDATION_ERROR", "Invalid resting heart rate.")
    _, path = _METRIC_KEYS[metric]
    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if athlete_id != expected_athlete_id:
            return _error("TARGET_MISMATCH", "Resolved athlete does not match expected athlete ID.")
        arrays, err = await _read(client, athlete_id)
        if err is not None:
            return err
        assert arrays is not None
        live = arrays[metric]
        if dry_run and live != expected_groups:
            return _error("BASELINE_CHANGED", "Live array differs from supplied baseline.", provider_writes=0)
        desired = None
        if action == "restore":
            desired = copy.deepcopy(restore_snapshot)
        elif action == "calculate":
            assert threshold is not None
            stored = threshold if metric == "speed" else round(threshold)
            if metric != "speed" and stored != threshold:
                return _error("VALIDATION_ERROR", "Power and heart-rate thresholds must be integer units.")
            desired = copy.deepcopy(current) if current is not None else {
                "zoneCalculatorId": None, "workoutTypeId": workout_type_id,
            }
            if desired.get("calculationMethod") != calculation_method:
                desired["zoneCalculatorId"] = None
            desired.update(calculationMethod=calculation_method, threshold=stored)
            if metric == "speed":
                # A method change must not inherit an unrelated distance-test anchor.
                desired["distance"] = distance if distance is not None else (
                    desired.get("distance", 0)
                    if current and current.get("calculationMethod") == calculation_method else 0
                )
            if metric == "heartrate":
                for key, value in (("maximumHeartRate", maximum_heart_rate), ("restingHeartRate", resting_heart_rate)):
                    desired[key] = desired.get(key) if value is None else value
            bands, derived = await _calculated_zones(client, metric, desired, stored, None)
            if bands is None:
                return _error("CALCULATOR_UNAVAILABLE", "Native calculator did not return valid zones; no write.")
            if derived is not None and (
                not _number(derived) or abs(derived - stored) > 0.02 * abs(stored)
            ):
                return _error("TEST_BASED_METHOD", "Calculator derives a different threshold; no write.")
            desired["zones"] = bands
            if not _valid_snapshot(desired, workout_type_id):
                return _error("INVALID_CALCULATOR_RESULT", "Calculator returned malformed bands.")
        payload = copy.deepcopy(expected_groups)
        if desired is None:
            assert idx is not None
            payload.pop(idx)
        elif idx is None:
            payload.insert(len(payload) if restore_index is None else restore_index, desired)
        else:
            payload[idx] = desired
        binding = {
            "athlete_id": athlete_id, "metric": metric, "workout_type_id": workout_type_id,
            "action": action, "before_groups": expected_groups, "after_groups": payload,
            "other_metrics": {k: v for k, v in arrays.items() if k != metric},
        }
        try:
            digest = _digest(binding)
        except (TypeError, ValueError, OverflowError):
            return _error("VALIDATION_ERROR", "Baseline or snapshot is not valid finite JSON.")
        receipt = {**binding, "before": current, "after": desired, "before_index": idx, "preview_digest": digest}
        if dry_run:
            return {"success": True, "dry_run": True, "provider_writes": 0, **receipt}
        if digest != expected_preview_digest:
            return _error("PREVIEW_CHANGED", "The exact preview is stale or does not match.", provider_writes=0)
        if live == payload:
            return {"success": True, "already_applied": True, "provider_writes": 0,
                    "readback_verified": True, **receipt}
        if live != expected_groups:
            return _error("BASELINE_CHANGED", "Live array changed after preview.", provider_writes=0)
        # Re-read immediately before the write: calculator is a separate request.
        fresh, error = await _read(client, athlete_id)
        if error is not None or fresh != arrays:
            return _error("PREVIEW_CHANGED", "Settings changed during preparation.", provider_writes=0)
        try:
            _save_receipt(receipt)
        except (OSError, TypeError, ValueError):
            return _error("SNAPSHOT_SAVE_FAILED", "Cannot save private rollback snapshot; no write.", provider_writes=0)
        receipt["snapshot_id"] = digest
        write_error = await _put_zone_array(client, athlete_id, path, payload)
        observed, read_error = await _read(client, athlete_id)
        intended = {**arrays, metric: payload}
        verified = read_error is None and observed == intended
        if write_error is not None:
            return {**write_error, **receipt, "write_attempts": 1, "readback_verified": verified,
                    "readback_error": read_error}
        if not verified:
            return _error("READBACK_FAILED", "Full zone arrays did not match the intended state.",
                          write_attempts=1, readback_verified=False, readback_error=read_error, **receipt)
        return {"success": True, "dry_run": False, "provider_writes": 1,
                "readback_verified": True, **receipt}
