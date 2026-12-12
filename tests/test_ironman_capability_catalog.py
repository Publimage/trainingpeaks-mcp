"""Discovery/Manager regression using synthetic metadata only."""
from pathlib import Path

import pytest

from scripts.ironman_jobs.ironman_capability_catalog import (
    capability_id,
    collect_mcp_tools,
    compile_capability_catalog,
    discover_mcp_tools,
    prepare_catalog_manager_request,
    search_capabilities,
    snapshot_from_mcp_session,
    snapshot_from_n8n_inventory,
    snapshot_from_tp_audit,
)
from scripts.ironman_jobs.ironman_model_inference import _canonical, _object, propose

DATA = Path(__file__).parents[1] / "data"
PROJECT = "fixture.project"
PRINCIPAL = "fixture.reader"
SCOPE = "fixture.scope"
NOW = 100
SCHEMA = {"type": "object", "properties": {"move_to_date": {"type": "string"}}}
GENERIC = {"type": "object", "additionalProperties": True}


def item(name="move", schema=None, kind="tool", description="Move an item"):
    return {"kind": kind, "name": name, "description": description,
            "inputSchema": SCHEMA if schema is None else schema}


def snapshot(stage, items, *, connector="fixture", revision="r1", complete=True, at=NOW):
    return {"project": PROJECT, "principal": PRINCIPAL, "connector": connector,
            "stage": stage, "revision": revision, "observed_at": at,
            "evidence_ref": "fixture:" + stage, "complete": complete, "items": items}


def compile_(snapshots, *, bindings=None, assessments=None, **overrides):
    args = {"project": PROJECT, "principal": PRINCIPAL, "scope_ref": SCOPE,
            "now": NOW, "max_age_seconds": 10, "snapshots": snapshots,
            "agent_registry": _object((DATA / "ironman_manager_agents_v1.json").read_bytes()),
            "bindings": bindings or [], "assessments": assessments or [], "classification": "SYNTHETIC"}
    return compile_capability_catalog(**{**args, **overrides})


def route(catalog, ids):
    request = prepare_catalog_manager_request(
        data_dir=DATA, request_id="fixture-catalog", request_text="Move an item",
        catalog=catalog, candidate_ids=ids,
    )
    return request.payload["context"]["routing_catalog"]


def test_mcp_cursor_pages_and_partial():
    first = {"cursor": None, "result": {"tools": [{"name": "a", "inputSchema": SCHEMA}], "nextCursor": "b"}}
    final = {"cursor": "b", "result": {"tools": [{"name": "b", "inputSchema": SCHEMA}]}}
    assert not collect_mcp_tools([first])["complete"]
    assert collect_mcp_tools([first, final])["complete"]
    assert [x["name"] for x in collect_mcp_tools([first, final])["items"]] == ["a", "b"]
    with pytest.raises(ValueError, match="CURSOR_MISMATCH"):
        collect_mcp_tools([final])
    with pytest.raises(ValueError, match="DUPLICATE_TOOL"):
        collect_mcp_tools([first, {"cursor": "b", "result": {"tools": [{"name": "a"}]}}])


def test_empty_pages_are_not_complete():
    assert collect_mcp_tools([]) == {"items": [], "complete": False}


def test_dynamic_inventory_and_agent_registry_no_fixed_number():
    a = snapshot("exposed", [item("one"), item("two")])
    b = snapshot("exposed", [item("one")], connector="second")
    result = compile_([a, b])
    ids = [row["id"] for row in result["capabilities"]]
    assert len(ids) == len(set(ids)) == 3
    registry = _object((DATA / "ironman_manager_agents_v1.json").read_bytes())
    assert {row["agent_ref"] for row in result["agents"]} == {a["agent_ref"] for a in registry["agents"]}
    assert all(row["availability"] == "UNKNOWN" for row in result["agents"])
    assert all(row["authorization"]["state"] == "UNKNOWN" for row in result["capabilities"])
    assert len(route(result, ids)) == 3


@pytest.mark.parametrize("name,parameter", [("tp_update_strength_workout", "move_to_date"), ("rename", "new_name")])
def test_generic_exposure_is_not_absent_implementation(name, parameter):
    expected = item(name, {"type": "object", "properties": {parameter: {"type": "string"}}})
    result = compile_([snapshot("source", [expected]), snapshot("exposed", [item(name, GENERIC)])])
    row = result["capabilities"][0]
    assert row["observations"]["source"]["state"] == "OBSERVED"
    assert row["observations"]["exposed"]["state"] == "OBSERVED"
    assert row["exposed_schema_fields"] is None
    assert row["drift"] == ["OPAQUE_SCHEMA", "SCHEMA_MISMATCH"]
    assert route(result, [row["id"]]) == []


@pytest.mark.parametrize("complete,at,state", [(True, NOW, "NOT_LISTED"), (False, NOW, "UNKNOWN"),
                                               (True, NOW - 11, "UNKNOWN"), (True, NOW + 1, "UNKNOWN")])
def test_absence_requires_fresh_complete_observation(complete, at, state):
    result = compile_([snapshot("source", [item()]), snapshot("exposed", [], complete=complete, at=at)])
    row = result["capabilities"][0]
    assert row["observations"]["exposed"]["state"] == state
    assert route(result, [row["id"]]) == []


def test_description_and_revision_drift_are_distinct():
    result = compile_([snapshot("source", [item()]), snapshot("deployed", [item()], revision="r2"),
                       snapshot("exposed", [item(description="Other")], revision="r2")])
    row = result["capabilities"][0]
    assert row["drift"] == ["DESCRIPTION_MISMATCH", "REVISION_MISMATCH"]
    assert route(result, [row["id"]]) == []


def test_claims_bound_to_exact_scope_revision_and_schema():
    snapshots = [snapshot(stage, [item()]) for stage in ("source", "deployed", "exposed")]
    row = compile_(snapshots)["capabilities"][0]
    claim = {"project": PROJECT, "principal": PRINCIPAL, "scope_ref": SCOPE,
             "capability_id": row["id"], "revision": "r1",
             "schema_sha256": row["observations"]["exposed"]["descriptor"]["schema_sha256"],
             "kind": "authorization", "state": "ALLOW", "observed_at": NOW,
             "evidence_ref": "fixture:policy"}
    passed = {**claim, "kind": "verification", "state": "PASS"}
    verified = compile_(snapshots, assessments=[claim, passed])["capabilities"][0]
    assert verified["authorization"]["state"] == "ALLOW"
    assert verified["verification"]["state"] == "PASS"
    for delta in ({"revision": "old"}, {"schema_sha256": "wrong"}, {"observed_at": NOW - 11}):
        stale = compile_(snapshots, assessments=[{**claim, **delta}])["capabilities"][0]
        assert stale["authorization"]["state"] == "UNKNOWN"
    denied = compile_(snapshots, assessments=[{**claim, "state": "DENY"}])
    assert route(denied, [row["id"]]) == []


def test_agent_binding_reuses_versioned_registry():
    ident = capability_id(PROJECT, "fixture", "tool", "move")
    binding = {"agent_ref": "manager@3", "capability": "propose_route",
               "capability_id": ident, "evidence_ref": "fixture:mapping"}
    result = compile_([snapshot("exposed", [item()])], bindings=[binding])
    agent = next(a for a in result["agents"] if a["agent_ref"] == "manager@3")
    assert agent["bindings"] == [binding]
    assert agent["availability"] == "UNKNOWN"
    with pytest.raises(ValueError, match="BINDING_INVALID"):
        compile_([snapshot("exposed", [item()])], bindings=[{**binding, "capability": "invented"}])


def test_project_identity_and_scope_are_not_transferable():
    with pytest.raises(ValueError, match="SNAPSHOT_INVALID"):
        compile_([{**snapshot("exposed", [item()]), "project": "other"}])
    with pytest.raises(ValueError, match="SNAPSHOT_INVALID"):
        compile_([{**snapshot("exposed", [item()]), "principal": "other"}])
    with pytest.raises(ValueError, match="SYNTHETIC_ONLY"):
        compile_([], classification="REAL")


def test_duplicates_and_unknown_candidates_rejected():
    obs = snapshot("exposed", [item()])
    with pytest.raises(ValueError, match="DUPLICATE_SNAPSHOT"):
        compile_([obs, obs])
    with pytest.raises(ValueError, match="DUPLICATE_ITEM"):
        compile_([snapshot("exposed", [item(), item()])])
    with pytest.raises(ValueError, match="CANDIDATE_INVALID"):
        route(compile_([obs]), ["invented"])


def test_stale_exposure_cannot_be_a_candidate():
    result = compile_([snapshot("exposed", [item()], at=NOW - 11)])
    assert route(result, [result["capabilities"][0]["id"]]) == []


def test_runtime_agent_binding_distinguishes_definition_from_discovery():
    obs = snapshot("exposed", [item("runtime.specialist", kind="agent")])
    first = compile_([obs])
    agent = next(a for a in first["agents"] if a["agent_ref"] == "coaching-radar@1")
    ident = first["discovered_agent_ids"][0]
    assert agent["availability"] == "UNKNOWN"
    binding = {"agent_ref": agent["agent_ref"], "capability_id": ident,
               "definition_sha256": agent["definition_sha256"], "evidence_ref": "fixture:binding"}
    result = compile_([obs], agent_runtime_bindings=[binding])
    matched = next(a for a in result["agents"] if a["agent_ref"] == agent["agent_ref"])
    assert matched["availability"] == "OBSERVED"
    assert matched["runtime_bindings"][0]["capability_id"] == ident
    assert route(result, [ident])[0]["kind"] == "specialist"
    stale = compile_([snapshot("exposed", [item("runtime.specialist", kind="agent")], at=NOW - 11)],
                     agent_runtime_bindings=[binding])
    assert next(a for a in stale["agents"] if a["agent_ref"] == agent["agent_ref"])["availability"] == "UNKNOWN"
    assert route(stale, [ident]) == []
    with pytest.raises(ValueError, match="RUNTIME_BINDING_INVALID"):
        compile_([obs], agent_runtime_bindings=[{**binding, "definition_sha256": "wrong"}])


def test_default_manager_candidates_use_discovered_inventory():
    result = compile_([snapshot("exposed", [item("a"), item("b")])])
    request = prepare_catalog_manager_request(
        data_dir=DATA, request_id="fixture-dynamic", request_text="Find a procedure",
        catalog=result,
    )
    assert {r["id"] for r in request.payload["context"]["routing_catalog"]} == {
        r["id"] for r in result["capabilities"]
    }


def test_complete_source_and_deployed_inventory_mismatch():
    result = compile_([snapshot("source", [item("expected")]), snapshot("deployed", []),
                       snapshot("exposed", [item("different")])])
    rows = {row["name"]: row for row in result["capabilities"]}
    assert "SOURCE_NOT_DEPLOYED" in rows["expected"]["drift"]
    assert "EXPOSED_NOT_IN_SOURCE" in rows["different"]["drift"]
    assert route(result, [row["id"] for row in rows.values()]) == []


@pytest.mark.asyncio
async def test_discovery_reads_next_cursor_and_never_invents_absence():
    calls = []

    async def page(cursor):
        calls.append(cursor)
        if cursor is None:
            return {"tools": [{"name": "first", "inputSchema": SCHEMA}], "nextCursor": "next"}
        return {"tools": [{"name": "second", "inputSchema": SCHEMA}]}

    assert not (await discover_mcp_tools(page, page_budget=1))["complete"]
    assert calls == [None]
    calls.clear()
    result = await discover_mcp_tools(page, page_budget=2)
    assert result["complete"] and calls == [None, "next"]

    async def failed(_cursor):
        raise TimeoutError("fixture")

    with pytest.raises(TimeoutError):
        await discover_mcp_tools(failed, page_budget=1)


def test_tp_handoff_preserves_findings_without_inventing_runtime():
    report = {
        "schema_version": 1, "observed_at": "1970-01-01T00:01:40Z",
        "source": {"server_name": "trainingpeaks-mcp", "server_version": "3.2.0",
                   "source_revision": "r1", "tools": [{"name": "move", "inputSchema": SCHEMA}]},
        "source_findings": [
            {"tool": "move", "kind": "handler_parameters_partially_observed"},
            {"tool": "unregistered", "kind": "missing_schema"},
        ],
        "runtime_comparison": {"changed_tools": {"move": ["description"]}},
    }
    source = snapshot_from_tp_audit(
        report, project=PROJECT, principal=PRINCIPAL, connector="fixture", evidence_ref="fixture:report",
    )
    result = compile_([source], classification="CONNECTOR_METADATA")
    row = result["capabilities"][0]
    assert row["observations"]["source"]["state"] == "OBSERVED"
    assert row["observations"]["exposed"]["state"] == "UNKNOWN"
    assert row["deployment_revision"] is None
    assert row["source_findings"] == report["source_findings"][:1]
    assert result["inventory_evidence"][0]["audit"]["source_findings"] == report["source_findings"]
    assert result["inventory_evidence"][0]["audit"]["runtime_comparison"] == report["runtime_comparison"]
    with pytest.raises(ValueError, match="MANAGER_INPUT_INVALID"):
        route(result, [row["id"]])


def test_n8n_inventory_is_partial_with_stable_ids_and_no_guessed_schema():
    workflows = {"data": [
        {"id": "stable-1", "name": "Same label", "active": False, "availableInMCP": True},
        {"id": "stable-2", "name": "Same label", "active": True, "availableInMCP": True},
        {"id": "hidden", "availableInMCP": False},
    ], "count": 3}
    agents = {"ok": True, "data": [], "count": 0}
    snap = snapshot_from_n8n_inventory(
        workflows, agents, project=PROJECT, principal=PRINCIPAL, connector="n8n",
        observed_at=NOW, evidence_ref="fixture:list",
    )
    result = compile_([snap], classification="CONNECTOR_METADATA")
    assert result["inventory_evidence"][0]["complete"] is False
    assert [row["name"] for row in result["capabilities"]] == ["stable-1", "stable-2"]
    assert all(row["drift"] == ["OPAQUE_SCHEMA"] for row in result["capabilities"])
    assert all(row["authorization"]["state"] == "UNKNOWN" for row in result["capabilities"])
    assert result["discovered_agent_ids"] == []
    assert result["capabilities"][0]["observations"]["exposed"]["descriptor"]["metadata"]["active"] is False
    with pytest.raises(ValueError, match="N8N_INVENTORY_INVALID"):
        snapshot_from_n8n_inventory(
            {"data": [], "error": "unavailable"}, agents, project=PROJECT, principal=PRINCIPAL,
            connector="n8n", observed_at=NOW, evidence_ref="fixture:failed",
        )


def test_denial_and_missing_deployment_cannot_be_misrepresented():
    snapshots = [snapshot("source", [item()]), snapshot("deployed", []), snapshot("exposed", [item()])]
    row = compile_(snapshots)["capabilities"][0]
    claim = {"project": PROJECT, "principal": PRINCIPAL, "scope_ref": SCOPE,
             "capability_id": row["id"], "revision": "r1",
             "schema_sha256": row["observations"]["exposed"]["descriptor"]["schema_sha256"],
             "kind": "authorization", "state": "ALLOW", "observed_at": NOW,
             "evidence_ref": "fixture:policy"}
    result = compile_(snapshots, assessments=[claim])
    assert result["capabilities"][0]["authorization"]["state"] == "UNKNOWN"
    deny = compile_([snapshot("exposed", [item()])],
                    assessments=[{**claim, "state": "DENY", "observed_at": NOW - 11}])
    assert route(deny, [row["id"]]) == []


@pytest.mark.asyncio
async def test_real_sdk_tools_list_no_provider_calls(monkeypatch):
    from mcp import Client

    from tp_mcp import server

    async def forbidden(*args, **kwargs):
        pytest.fail("Catalog must never execute a provider tool")

    for key in server._TOOL_HANDLERS:
        monkeypatch.setitem(server._TOOL_HANDLERS, key, forbidden)
    async with Client(server.server) as client:
        obs = await snapshot_from_mcp_session(
            client, project=PROJECT, principal=PRINCIPAL, connector="fixture",
            observed_at=NOW, evidence_ref="fixture:protocol", page_budget=10,
        )
    assert obs["complete"] is True
    assert {row["name"] for row in obs["items"]} == {tool.name for tool in server.TOOLS}
    result = compile_([obs], classification="CONNECTOR_METADATA")
    assert len(result["capabilities"]) == len(server.TOOLS)
    assert all(row["authorization"]["state"] == "UNKNOWN" for row in result["capabilities"])
    assert all(row["deployment_revision"] is None for row in result["capabilities"])


def test_refresh_discovers_changes_without_reusing_old_claims():
    before = compile_([snapshot("exposed", [item("old")])])
    refreshed = compile_([snapshot("exposed", [item("new")], at=NOW + 1)],
                         previous_catalog=before, now=NOW + 1)
    rows = {r["name"]: r for r in refreshed["capabilities"]}
    assert rows["old"]["observations"]["exposed"]["state"] == "NOT_LISTED"
    assert rows["old"]["observations"]["exposed"]["descriptor"] is None
    assert rows["new"]["observations"]["exposed"]["state"] == "OBSERVED"
    partial = compile_([snapshot("exposed", [], complete=False, at=NOW + 1)],
                       previous_catalog=before, now=NOW + 1)
    assert partial["capabilities"][0]["observations"]["exposed"]["state"] == "UNKNOWN"
    failed = compile_([], previous_catalog=before, now=NOW + 1)
    assert failed["capabilities"][0]["observations"]["exposed"]["state"] == "UNKNOWN"
    assert search_capabilities(failed, query="old", now=NOW + 1) == []
    with pytest.raises(ValueError, match="REFRESH_SCOPE_INVALID"):
        compile_([], previous_catalog={**before, "scope_ref": "other"})


def test_search_uses_schema_not_just_name_and_flags_opaque_exposure():
    result = compile_([
        snapshot("source", [item("change", description="Edit a session")]),
        snapshot("exposed", [item("change", GENERIC, description="Edit a session")]),
    ])
    hits = search_capabilities(result, query="move_to_date", now=NOW)
    assert len(hits) == 1
    assert hits[0]["matched_stages"] == ["source"]
    assert hits[0]["route_candidate"] is False
    assert "OPAQUE_SCHEMA" in hits[0]["blockers"]
    assert search_capabilities(result, query="move_to_date", now=NOW + 11) == []


def test_reviewed_intent_mapping_and_manager_routing():
    import hashlib

    catalog = compile_([snapshot("exposed", [item("move"), item("other", description="Another operation")])])
    row = next(r for r in catalog["capabilities"] if r["name"] == "move")
    descriptor = row["observations"]["exposed"]["descriptor"]
    binding = {
        "project": PROJECT, "principal": PRINCIPAL, "scope_ref": SCOPE,
        "intent": "sposta la seduta", "capability_id": row["id"],
        "descriptor_sha256": hashlib.sha256(_canonical(descriptor)).hexdigest(),
        "evidence_ref": "fixture:reviewed-intent",
    }
    query = "Sposta la seduta"
    hits = search_capabilities(catalog, query=query, now=NOW, intent_bindings=[binding])
    assert len(hits) == 1 and hits[0]["route_candidate"]
    assert hits[0]["intent_evidence_refs"] == ["fixture:reviewed-intent"]
    assert hits[0]["authorization"] == "UNKNOWN"
    assert search_capabilities(catalog, query=query, now=NOW,
                               intent_bindings=[{**binding, "descriptor_sha256": "wrong"}]) == []
    with pytest.raises(ValueError, match="INTENT_BINDING_INVALID"):
        search_capabilities(catalog, query=query, now=NOW, intent_bindings=[{**binding, "scope_ref": "other"}])
    request = prepare_catalog_manager_request(
        data_dir=DATA, request_id="fixture-search", request_text=query, catalog=catalog,
        candidate_ids=[hit["id"] for hit in hits],
    )
    candidate = request.payload["context"]["routing_catalog"][0]

    class AdvisoryAdapter:
        def complete(self, *, payload, output_schema):
            return _canonical({
                "schema": "IRONMAN_MANAGER_PROPOSAL_V1", "authority": "ADVISORY_ONLY",
                "action": "route", "target_hint": candidate["id"], "evidence_refs": candidate["evidence_refs"],
                "rationale": "Review the discovered capability.", "uncertainty": "Authorization unknown.",
                "questions": [],
            })

    response = propose(request, AdvisoryAdapter())
    assert response.status == "PROPOSAL_READY" and response.proposal["target_hint"] == row["id"]


def test_refresh_does_not_forget_denial_or_reuse_stale_allow():
    observations = [snapshot(stage, [item()]) for stage in ("source", "deployed", "exposed")]
    initial = compile_(observations)
    row = initial["capabilities"][0]
    claim = {"project": PROJECT, "principal": PRINCIPAL, "scope_ref": SCOPE,
             "capability_id": row["id"], "revision": "r1",
             "schema_sha256": row["observations"]["exposed"]["descriptor"]["schema_sha256"],
             "kind": "authorization", "state": "DENY", "observed_at": NOW,
             "evidence_ref": "fixture:deny"}
    denied = compile_(observations, assessments=[claim])
    refreshed = compile_(observations, previous_catalog=denied)
    assert refreshed["capabilities"][0]["authorization"]["observed_state"] == "DENY"
    assert not search_capabilities(refreshed, query="move", now=NOW)[0]["route_candidate"]
    same_time = compile_(observations, previous_catalog=denied, assessments=[{**claim, "state": "ALLOW"}])
    assert not search_capabilities(same_time, query="move", now=NOW)[0]["route_candidate"]
    allowed = compile_(observations, previous_catalog=denied, now=NOW + 1,
                       assessments=[{**claim, "state": "ALLOW", "observed_at": NOW + 1}])
    assert search_capabilities(allowed, query="move", now=NOW + 1)[0]["authorization"] == "ALLOW"
    fresh_observations = [snapshot(stage, [item()], at=NOW + 5)
                          for stage in ("source", "deployed", "exposed")]
    candidate = compile_(fresh_observations, now=NOW + 5, assessments=[{**claim, "state": "ALLOW"}])
    assert search_capabilities(candidate, query="move", now=NOW + 11)[0]["authorization"] == "UNKNOWN"
