"""Guarded exact restore of one existing athlete zone set."""

import copy
import hashlib
import json
import math
from typing import Any

from tp_mcp.client import TPClient
from tp_mcp.client.context import athlete_override
from tp_mcp.tools.settings import _METRIC_KEYS, _put_zone_array


def _error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": message, **details}


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _valid_snapshot(group: Any, workout_type_id: int) -> bool:
    if not isinstance(group, dict) or group.get("workoutTypeId") != workout_type_id:
        return False
    if not _number(group.get("threshold")) or group["threshold"] <= 0:
        return False
    zones = group.get("zones")
    if not isinstance(zones, list) or not zones:
        return False
    for zone in zones:
        if not isinstance(zone, dict) or set(zone) != {"label", "minimum", "maximum"}:
            return False
        if not isinstance(zone["label"], str) or not zone["label"].strip():
            return False
        if not _number(zone["minimum"]) or not _number(zone["maximum"]):
            return False
        if not 0 <= zone["minimum"] <= zone["maximum"]:
            return False
    return True


def _digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def _read_groups(
    client: TPClient, athlete_id: int, key: str,
) -> tuple[list[Any] | None, dict[str, Any] | None]:
    response = await client.get(f"/fitness/v1/athletes/{athlete_id}/settings")
    if response.is_error:
        return None, _error(
            response.error_code.value if response.error_code else "API_ERROR",
            response.message,
        )
    if not isinstance(response.data, dict) or response.data.get("athleteId") != athlete_id:
        return None, _error("TARGET_MISMATCH", "Settings do not confirm the expected athlete ID.")
    groups = response.data.get(key)
    if not isinstance(groups, list) or not groups or not all(isinstance(g, dict) for g in groups):
        return None, _error("INVALID_SETTINGS", "Zone group array is absent or malformed.")
    return groups, None


async def tp_restore_zone_set(
    metric: str,
    workout_type_id: int,
    expected_athlete_id: int,
    expected_current: dict[str, Any],
    restore_snapshot: dict[str, Any],
    dry_run: bool = True,
    expected_preview_digest: str | None = None,
) -> dict[str, Any]:
    """Restore saved numeric threshold and bands verbatim, without a calculator.

    No group creation, fallback selection, method changes or arbitrary endpoints.
    Requires the explicit numeric athlete override and matching provider identity.
    Preview binds the entire live metric array; execute re-reads it. A matching
    desired state is an idempotent no-op. The existing zone-array writer is used
    once, then the entire array is independently read back.
    """
    if (
        not isinstance(metric, str) or metric not in _METRIC_KEYS
        or type(workout_type_id) is not int or workout_type_id < 0
        or type(expected_athlete_id) is not int or expected_athlete_id <= 0
        or type(dry_run) is not bool
    ):
        return _error("VALIDATION_ERROR", "Supply a valid metric, sport ID, athlete ID and dry_run.")
    if athlete_override.get() != str(expected_athlete_id):
        return _error("TARGET_MISMATCH", "Supply athlete as the exact expected numeric athlete ID.")
    if not _valid_snapshot(expected_current, workout_type_id) or not _valid_snapshot(
        restore_snapshot, workout_type_id
    ):
        return _error("VALIDATION_ERROR", "Both snapshots must be complete valid zone sets for the selected sport.")
    # Scope is numerical restore, not a method/anchor/metadata change.
    before_metadata = {k: v for k, v in expected_current.items() if k not in {"threshold", "zones"}}
    restore_metadata = {k: v for k, v in restore_snapshot.items() if k not in {"threshold", "zones"}}
    if before_metadata != restore_metadata:
        return _error("VALIDATION_ERROR", "Calculation method, anchors and other group metadata must match.")
    if not dry_run and (
        not isinstance(expected_preview_digest, str) or len(expected_preview_digest) != 64
    ):
        return _error("PREVIEW_REQUIRED", "Execute requires the digest from a fresh preview.")
    key, path = _METRIC_KEYS[metric]
    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if athlete_id != expected_athlete_id:
            return _error("TARGET_MISMATCH", "Resolved athlete does not match expected athlete ID.")
        groups, error = await _read_groups(client, athlete_id, key)
        if error is not None:
            return error
        assert groups is not None
        indices = [i for i, g in enumerate(groups) if g.get("workoutTypeId") == workout_type_id]
        if len(indices) != 1:
            return _error("ZONE_SET_NOT_UNIQUE", "Exactly one existing sport-specific zone group is required.")
        idx = indices[0]
        current = groups[idx]
        if current == restore_snapshot:
            return {
                "success": True, "already_restored": True, "dry_run": dry_run,
                "provider_writes": 0, "readback_verified": True, "zone_set": current,
            }
        if current != expected_current:
            return _error("BASELINE_CHANGED", "Live zone set differs from the expected current snapshot.",
                          provider_writes=0, current=current)
        payload = copy.deepcopy(groups)
        payload[idx] = copy.deepcopy(restore_snapshot)
        digest = _digest({
            "athlete_id": athlete_id, "metric": metric, "workout_type_id": workout_type_id,
            "before": groups, "after": payload,
        })
        result = {
            "athlete_id": athlete_id, "metric": metric, "workout_type_id": workout_type_id,
            "before": current, "after": restore_snapshot, "preview_digest": digest,
        }
        if dry_run:
            return {"success": True, "dry_run": True, "provider_writes": 0, **result}
        if expected_preview_digest != digest:
            return _error("PREVIEW_CHANGED", "Metric array changed after preview; no write performed.",
                          provider_writes=0)
        write_error = await _put_zone_array(client, athlete_id, path, payload)
        after, read_error = await _read_groups(client, athlete_id, key)
        verified = read_error is None and after == payload
        if write_error is not None:
            # Never retry a rejected/uncertain write here. Report observed state.
            return {**write_error, "write_attempts": 1, "readback_verified": verified,
                    "readback_error": read_error, **result}
        if not verified:
            return _error("READBACK_FAILED", "Provider did not confirm the complete intended zone array.",
                          write_attempts=1, readback_verified=False, readback_error=read_error,
                          **result)
        return {"success": True, "dry_run": False, "provider_writes": 1,
                "readback_verified": True, **result}
