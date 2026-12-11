"""Verify the existing synthetic Prefect receipt for the staging SSH operator."""

import asyncio
import json
from pathlib import Path
from uuid import UUID

from prefect.client.orchestration import get_client
from scripts.ironman_jobs.ironman_prefect_dispatch import PrefectProcessLauncher
from scripts.ironman_jobs.ironman_unified_changeset_engine import digest


FIXTURE = UUID("61a2d594-33ae-4fb2-a402-c11a56932355")
EXPECTED_DIGEST = "03e0d11efc967c2cdcfb43d75adb57b67418947e703111a677467302b71f90ab"
CONFIG = Path("/opt/ironman-manager-staging/readback-lab/prefect.json")


def forbidden(*args, **kwargs):
    raise PermissionError("Dispatch unavailable")


async def verify():
    config = json.loads(CONFIG.read_text())
    deployment = UUID(config["deployment"])
    if UUID(config["run"]) != FIXTURE:
        raise PermissionError("Unexpected staging fixture")

    launcher = PrefectProcessLauncher(deployment, forbidden, resolve_identity=forbidden)
    async with get_client() as client:
        run = await client.read_flow_run(FIXTURE)
        if run.deployment_id != deployment or not run.state or not run.state.is_completed():
            raise PermissionError("Unexpected staging run")
        receipt = await launcher._receipt(client, FIXTURE, run.parameters)

    result = receipt["result"]
    receipt_sha = digest(receipt)
    if receipt_sha != EXPECTED_DIGEST or result.get("request_state") != "PREVIEW_ONLY":
        raise PermissionError("Staging receipt verification failed")

    return {
        "flow_run_id": str(FIXTURE),
        "prefect_state": "COMPLETED",
        "request_state": "PREVIEW_ONLY",
        "receipt_sha256": receipt_sha,
        "receipt_verified": True,
        "provider_readback_verified": result.get("provider_readback_verified") is True,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(verify()), sort_keys=True))
