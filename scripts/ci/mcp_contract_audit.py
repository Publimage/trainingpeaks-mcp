#!/usr/bin/env python3
"""Emit TrainingPeaks contract evidence for the shared dynamic catalog."""

import argparse
import asyncio
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from tp_mcp import __version__
from tp_mcp.catalog_audit import compare_contracts, inspect_source
from tp_mcp.server import _TOOL_HANDLERS, list_tools


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--observed", type=Path, help="Complete normalized MCP tools/list observation JSON.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    status = subprocess.check_output(
        ["git", "status", "--porcelain", "--", "src/tp_mcp"], cwd=root, text=True,
    )
    tools = [tool.model_dump(by_alias=True, exclude_none=True, mode="json") for tool in asyncio.run(list_tools())]
    source = {
        "server_name": "trainingpeaks-mcp",
        "server_version": __version__,
        "source_revision": None if status else checkout,
        "tools": sorted(tools, key=lambda tool: tool["name"]),
    }
    report = {
        "schema_version": 1,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "source_findings": inspect_source(tools, _TOOL_HANDLERS, {"athlete"}),
        "runtime_comparison": None,
    }
    if args.observed:
        observed = json.loads(args.observed.read_text(encoding="utf-8"))
        if observed.get("complete") is not True or not isinstance(observed.get("tools"), list):
            parser.error("the observation must contain all tools/list pages and complete=true")
        report["runtime_comparison"] = {
            "observation": {key: observed.get(key) for key in ("observed_at", "endpoint_id")},
            **compare_contracts(source, observed),
        }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
