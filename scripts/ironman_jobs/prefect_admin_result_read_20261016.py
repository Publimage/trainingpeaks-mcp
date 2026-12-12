"""Read the latest Prefect admin-channel result stored on the TP droplet."""
from __future__ import annotations

import json
from pathlib import Path

from tp_mcp.bridge_result_storage import read_private_receipt, read_result_profile, result_directory

LATEST = Path("/home/ironman/.local/state/ironman-prefect-admin-results/latest.json")


def main() -> int:
    directory = result_directory("admin", LATEST.parent, read_result_profile())
    payload = read_private_receipt(directory, "latest.json", 128 * 1024)
    if payload is None:
        print("PREFECT_ADMIN_RESULT_NONE")
        print(json.dumps({"found": False, "trainingpeaks_writes": 0}))
        return 0
    if payload.get("schema") != "IRONMAN_PREFECT_ADMIN_RESULT_V1":
        raise RuntimeError("PREFECT_ADMIN_RESULT_SCHEMA_INVALID")
    if type(payload.get("trainingpeaks_writes")) is not int or payload["trainingpeaks_writes"] != 0:
        raise RuntimeError("PREFECT_ADMIN_RESULT_WRITE_GUARD_FAILED")
    print("PREFECT_ADMIN_RESULT_READ_PASS")
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
