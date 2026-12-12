import copy
import json

import pytest
from mcp import Client

from tp_mcp import server
from tp_mcp.catalog_audit import compare_contracts, inspect_source


def test_all_tools_reconcile_with_registered_dispatch():
    tools = [tool.model_dump(by_alias=True, exclude_none=True, mode="json") for tool in server.TOOLS]
    findings = inspect_source(tools, server._TOOL_HANDLERS, {"athlete"})
    assert [issue for issue in findings if issue["kind"] != "handler_parameters_partially_observed"] == []


@pytest.mark.asyncio
async def test_strength_move_description_schema_and_dispatch_match(monkeypatch):
    async with Client(server.server) as client:
        exposed = await client.list_tools()
    tool = next(tool for tool in exposed.tools if tool.name == "tp_update_strength_workout")
    assert "move_to_date" in tool.description
    assert "move_to_week" in tool.description and "move_to_weekday" in tool.description
    assert tool.input_schema["properties"]["move_to_date"]["type"] == "string"
    assert "date" not in tool.input_schema["properties"]
    calls = []

    async def update(**kwargs):
        calls.append(kwargs)
        return {"success": True}

    monkeypatch.setattr(server, "tp_update_strength_workout", update)
    result = await server.call_tool(
        tool.name, {"athlete": "941614", "workout_id": "123", "move_to_date": "2029-04-02", "dry_run": True},
    )
    assert json.loads(result[0].text)["success"]
    assert len(calls) == 1
    assert calls[0]["move_to_date"] == "2029-04-02"
    assert calls[0]["dry_run"] is True


def test_released_contract_comparison_reports_distinct_sources_of_drift():
    source = {
        "server_name": "trainingpeaks-mcp",
        "server_version": "1",
        "source_revision": "a" * 40,
        "tools": [
            {"name": "kept", "description": "New description", "inputSchema": {"type": "object"}},
            {"name": "missing"},
        ],
    }
    actual = copy.deepcopy(source)
    actual["source_revision"] = None
    actual["server_version"] = "0"
    actual["tools"] = [
        {"name": "unexpected"},
        {"name": "kept", "description": "Old description", "inputSchema": {"type": "object", "required": ["wrong"]}},
    ]
    report = compare_contracts(source, actual)
    assert report["missing_tools"] == ["missing"]
    assert report["unexpected_tools"] == ["unexpected"]
    assert report["changed_tools"] == {"kept": ["description", "inputSchema"]}
    assert {key: value["status"] for key, value in report["identity"].items()} == {
        "server_name": "match", "server_version": "drift", "source_revision": "unknown",
    }
    assert all(field["status"] == "match" for field in compare_contracts(source, source)["identity"].values())
