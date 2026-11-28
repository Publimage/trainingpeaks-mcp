"""Generic review-pinned, read-only complete Plan -> athlete preview.

The manifest selects the current request. The script never writes TrainingPeaks,
accepts no CLI inputs, and does not mutate any transfer receipt or calendar.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from tp_mcp.tools.plan_transfer import tp_copy_training_plan_to_athlete

MANIFEST_PATH = Path(__file__).resolve().parents[2] / "data" / "ironman_plan_transfer_request.json"


def _manifest() -> dict:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if (
        manifest.get("schema") != "IRONMAN_PLAN_TRANSFER_REQUEST_V1"
        or manifest.get("owner_id") != 2116886
        or type(manifest.get("source_plan_id")) is not int
        or type(manifest.get("athlete_id")) is not int
        or not isinstance(manifest.get("start_date"), str)
        or not isinstance(manifest.get("request_id"), str)
        or len(manifest["request_id"]) < 8
        or manifest.get("operation") not in {"PREVIEW_ONLY", "EXECUTE_BATCH"}
    ):
        raise ValueError("REVIEWED_MANIFEST_INVALID")
    return manifest


async def main() -> int:
    if len(sys.argv) != 1:
        raise ValueError("CLI_ARGUMENTS_NOT_ALLOWED")
    m = _manifest()
    result = await tp_copy_training_plan_to_athlete(
        plan_id=m["source_plan_id"], athlete_id=m["athlete_id"],
        start_date=m["start_date"], request_id=m["request_id"],
        visible_through=m.get("visible_through"),
        protected_notes=m.get("protected_notes", []),
        protected_events=m.get("protected_events", []),
        batch_limit=m.get("batch_limit"),
        execute=False,
    )
    output = {
        "stage": "PLAN_TRANSFER_MANIFEST_PREVIEW",
        "source_plan_id": m["source_plan_id"],
        "athlete_id": m["athlete_id"],
        "start_date": m["start_date"],
        "request_id": m["request_id"],
        "status": result.get("status"),
        "isError": bool(result.get("isError")),
        "error_code": result.get("error_code"),
        "message": str(result.get("message") or "")[:350],
        "ready": result.get("ready"),
        "source_digest": result.get("source_digest"),
        "counts": result.get("counts"),
        "collision_count": len(result.get("collisions") or []),
        "collision_examples": (result.get("collisions") or [])[:12],
        "provider_writes": 0,
    }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True), flush=True)
    return 0 if result.get("status") == "PREVIEW" and not result.get("isError") else 2


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        print(json.dumps({"stage": "PLAN_TRANSFER_MANIFEST_PREVIEW_STOP",
                          "error_code": type(exc).__name__,
                          "message": str(exc)[:200], "provider_writes": 0}), flush=True)
        raise SystemExit(2)
