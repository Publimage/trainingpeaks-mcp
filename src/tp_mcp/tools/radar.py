"""Read the latest persisted Coaching Radar report.

Reports are produced by the Prefect staging flow and written to the TP host
through the private VPC result sink. This tool only reads local JSON state.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from tp_mcp.bridge_result_storage import read_private_receipt, read_result_profile, result_directory

RADAR_RESULT_DIR = Path("/home/ironman/.local/state/ironman-radar")


async def tp_get_coaching_radar(athlete_id: str) -> dict[str, Any]:
    value = str(athlete_id).strip()
    if not value.isascii() or not value.isdigit():
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": "athlete_id must be numeric.",
        }
    try:
        directory = result_directory("radar", RADAR_RESULT_DIR, read_result_profile())
        payload = read_private_receipt(directory, f"latest_{value}.json", 1024 * 1024)
    except (OSError, ValueError, TypeError):
        return {
            "isError": True,
            "error_code": "RADAR_STATE_ERROR",
            "message": "Stored Coaching Radar report is unreadable.",
        }
    if payload is None:
        return {
            "isError": True,
            "error_code": "NOT_FOUND",
            "message": f"No Coaching Radar report stored for athlete {value}.",
        }
    if (str(payload.get("athlete_id")) != value
            or payload.get("schema") != "IRONMAN_COACHING_RADAR_V1"
            or type(payload.get("trainingpeaks_writes")) is not int
            or payload["trainingpeaks_writes"] != 0):
        return {
            "isError": True,
            "error_code": "RADAR_STATE_ERROR",
            "message": "Stored Coaching Radar athlete identity mismatch.",
        }
    return payload
