"""Host-owned capability discovery for the existing Manager routing contract.

Metadata-only candidate: no direct network, tool execution, permission grant,
scheduler, persistent catalog or new service. Observations are supplied by a
trusted host; a digest identifies metadata, not proof of its authenticity.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from scripts.ironman_jobs.ironman_model_inference import (
    InferenceRequest,
    _canonical,
    _object,
    prepare_agent_request,
)

STAGES = ("source", "deployed", "exposed")


def _require(ok: bool, code: str) -> None:
    if not ok:
        raise ValueError(code)


def _text(value: Any) -> bool:
    return type(value) is str and bool(value.strip())


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def capability_id(project: str, connector: str, kind: str, name: str) -> str:
    _require(all(_text(v) for v in (project, connector, kind, name)), "CATALOG_ID_INVALID")
    return "cap:" + _digest([project, connector, kind, name])


def collect_mcp_tools(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Consume actual tools/list results in cursor order, without making calls.

    Each page contains the cursor sent (None on the first request) and the
    result received. A missing final page is a partial observation, not absence.
    """
    cursor = None
    seen: set[str] = set()
    names: set[str] = set()
    items: list[dict[str, Any]] = []
    for index, page in enumerate(pages):
        _require(
            type(page) is dict and set(page) == {"cursor", "result"}
            and page["cursor"] == cursor and (index == 0 or cursor is not None),
            "CATALOG_CURSOR_MISMATCH",
        )
        result = page["result"]
        _require(type(result) is dict and type(result.get("tools")) is list, "CATALOG_PAGE_INVALID")
        for tool in result["tools"]:
            _require(type(tool) is dict and _text(tool.get("name")), "CATALOG_TOOL_INVALID")
            name = tool["name"]
            _require(name not in names, "CATALOG_DUPLICATE_TOOL")
            names.add(name)
            items.append({
                "kind": "tool", "name": name,
                "description": tool.get("description"),
                "inputSchema": tool.get("inputSchema"),
                "metadata": {key: deepcopy(tool[key]) for key in (
                    "title", "outputSchema", "annotations",
                ) if key in tool},
            })
        cursor = result.get("nextCursor")
        if cursor is not None:
            _require(_text(cursor) and cursor not in seen, "CATALOG_CURSOR_INVALID")
            seen.add(cursor)
    return {"items": items, "complete": bool(pages) and cursor is None}


async def discover_mcp_tools(
    list_page: Callable[[str | None], Awaitable[dict[str, Any]]], *, page_budget: int,
) -> dict[str, Any]:
    """Use the host's authenticated tools/list method, not tools/call.

    A budget-limited result is partial; errors propagate, never imply absence.
    No direct transport or credential management here.
    """
    _require(type(page_budget) is int and page_budget > 0, "CATALOG_PAGE_BUDGET_INVALID")
    pages: list[dict[str, Any]] = []
    cursor = None
    collected = collect_mcp_tools(pages)
    for _ in range(page_budget):
        result = await list_page(cursor)
        pages.append({"cursor": cursor, "result": result})
        collected = collect_mcp_tools(pages)
        if collected["complete"]:
            break
        cursor = result["nextCursor"]
    return collected


async def snapshot_from_mcp_session(
    session: Any, *, project: str, principal: str, connector: str,
    observed_at: int, evidence_ref: str, page_budget: int, revision: str | None = None,
) -> dict[str, Any]:
    """Collect raw MCP descriptors through an already connected SDK client.

    The host supplies the authenticated session, scope and any independently
    verified revision. No endpoint, credentials, initialization or tool calls.
    """
    async def page(cursor: str | None) -> dict[str, Any]:
        result = await session.list_tools() if cursor is None else await session.list_tools(cursor=cursor)
        return result.model_dump(by_alias=True, exclude_none=True, mode="json")

    inventory = await discover_mcp_tools(page, page_budget=page_budget)
    return {
        "project": project, "principal": principal, "connector": connector, "stage": "exposed",
        "revision": revision, "observed_at": observed_at, "evidence_ref": evidence_ref,
        **inventory,
    }


def _observation_epoch(value: Any) -> int:
    _require(_text(value), "CATALOG_OBSERVED_AT_INVALID")
    observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(observed.utcoffset() is not None, "CATALOG_OBSERVED_AT_INVALID")
    return int(observed.timestamp())


def snapshot_from_tp_audit(
    report: dict[str, Any], *, project: str, principal: str, connector: str, evidence_ref: str,
) -> dict[str, Any]:
    """Consume TP contract report v1, not a second code auditor.

    The comparison lacks full observed runtime descriptors. Preserve evidence
    without reconstructing exposure or deployment from that summary.
    """
    _require(
        type(report) is dict and type(report.get("schema_version")) is int
        and report["schema_version"] == 1 and type(report.get("source")) is dict
        and type(report.get("source_findings")) is list
        and (report.get("runtime_comparison") is None or type(report["runtime_comparison"]) is dict),
        "CATALOG_TP_REPORT_INVALID",
    )
    source = report["source"]
    _require(type(source.get("tools")) is list, "CATALOG_TP_SOURCE_INVALID")
    findings = report["source_findings"]
    _require(
        all(type(f) is dict and _text(f.get("tool")) and _text(f.get("kind")) for f in findings),
        "CATALOG_TP_FINDINGS_INVALID",
    )
    inventory = collect_mcp_tools([{"cursor": None, "result": {"tools": source["tools"]}}])
    by_tool: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        by_tool.setdefault(finding["tool"], []).append(deepcopy(finding))
    for row in inventory["items"]:
        row["metadata"]["source_findings"] = by_tool.get(row["name"], [])
    return {
        "project": project, "principal": principal, "connector": connector, "stage": "source",
        "revision": source.get("source_revision"), "observed_at": _observation_epoch(report.get("observed_at")),
        "evidence_ref": evidence_ref, **inventory,
        "audit": {
            "server_name": source.get("server_name"), "server_version": source.get("server_version"),
            "source_findings": deepcopy(findings), "runtime_comparison": deepcopy(report.get("runtime_comparison")),
        },
    }


def snapshot_from_n8n_inventory(
    workflows: dict[str, Any], agents: dict[str, Any], *, project: str, principal: str,
    connector: str, observed_at: int, evidence_ref: str,
) -> dict[str, Any]:
    """Normalize accessible n8n lists using stable IDs; never invent schemas.

    MCP visibility is not publication, runtime readiness or authority.
    """
    items = []
    for kind, response in (("workflow", workflows), ("agent", agents)):
        _require(
            type(response) is dict and type(response.get("data")) is list
            and not response.get("error") and response.get("ok", True) is True,
            "CATALOG_N8N_INVENTORY_INVALID",
        )
        for row in response["data"]:
            _require(type(row) is dict and _text(row.get("id")), "CATALOG_N8N_ITEM_INVALID")
            if row.get("availableInMCP") is not True:
                continue
            items.append({
                "kind": kind, "name": row["id"], "description": row.get("description"), "inputSchema": None,
                "metadata": {key: deepcopy(row[key]) for key in (
                    "name", "active", "availableInMCP", "updatedAt", "published",
                ) if key in row},
            })
    return {
        "project": project, "principal": principal, "connector": connector, "stage": "exposed",
        "revision": None, "observed_at": observed_at, "evidence_ref": evidence_ref,
        "complete": False, "items": items,
    }


def _fresh(observation: dict[str, Any], now: int, max_age: int) -> bool:
    observed = observation.get("observed_at")
    _require(type(observed) is int and observed >= 0, "CATALOG_TIME_INVALID")
    return 0 <= now - observed <= max_age


def _descriptor(item: Any) -> dict[str, Any]:
    _require(
        type(item) is dict and {"kind", "name", "description", "inputSchema"} <= set(item)
        and set(item) <= {"kind", "name", "description", "inputSchema", "metadata"}
        and type(item.get("metadata", {})) is dict
        and item["kind"] in ("tool", "workflow", "agent") and _text(item["name"])
        and (item["description"] is None or type(item["description"]) is str)
        and (item["inputSchema"] is None or type(item["inputSchema"]) is dict),
        "CATALOG_DESCRIPTOR_INVALID",
    )
    schema = item["inputSchema"]
    return {
        **deepcopy(item),
        "schema_sha256": None if schema is None else _digest(schema),
        "description_sha256": None if item["description"] is None else _digest(item["description"]),
    }


def _schema_fields(descriptor: dict[str, Any] | None) -> list[str] | None:
    if descriptor is None or descriptor["inputSchema"] is None:
        return None
    schema = descriptor["inputSchema"]
    props = schema.get("properties")
    if type(props) is dict:
        if props or schema.get("additionalProperties") is False:
            return sorted(props)
    if schema.get("type") == "object" and schema.get("additionalProperties") is False:
        return []
    return None


def compile_capability_catalog(
    *, project: str, principal: str, scope_ref: str, now: int, max_age_seconds: int,
    snapshots: list[dict[str, Any]], agent_registry: dict[str, Any],
    bindings: list[dict[str, Any]], assessments: list[dict[str, Any]],
    classification: str, agent_runtime_bindings: list[dict[str, Any]] | None = None,
    previous_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconcile observations for ONE project/principal/scope, without I/O.

    Source means descriptor observed in reviewed source, not proof of effects.
    A deployed revision, exposure, scope authorization and runtime verification
    are independent facts. Unknown/partial/stale evidence remains unknown.
    """
    _require(classification in ("SYNTHETIC", "CONNECTOR_METADATA"), "SYNTHETIC_ONLY")
    _require(
        all(_text(v) for v in (project, principal, scope_ref))
        and type(now) is int and now >= 0
        and type(max_age_seconds) is int and max_age_seconds >= 0,
        "CATALOG_SCOPE_INVALID",
    )
    inventories: dict[tuple[str, str], dict[str, Any]] = {}
    identities: set[tuple[str, str, str]] = set()
    prior_denials: dict[str, dict[str, Any]] = {}
    if previous_catalog is not None:
        # Keep names to detect removal or incomplete refresh. Never carry old
        # descriptors, positive claims, revision or freshness into a new observation.
        # A previous denial remains a blocker until a newly bound allow supersedes it.
        _require(
            type(previous_catalog) is dict
            and previous_catalog.get("schema") == "IRONMAN_CAPABILITY_CATALOG_V1"
            and previous_catalog.get("authority") == "ADVISORY_ONLY"
            and previous_catalog.get("project") == project and previous_catalog.get("principal") == principal
            and previous_catalog.get("scope_ref") == scope_ref
            and previous_catalog.get("classification") == classification
            and type(previous_catalog.get("as_of")) is int and previous_catalog["as_of"] <= now
            and type(previous_catalog.get("capabilities")) is list,
            "CATALOG_REFRESH_SCOPE_INVALID",
        )
        for old in previous_catalog["capabilities"]:
            _require(
                type(old) is dict and _text(old.get("connector")) and _text(old.get("name"))
                and old.get("kind") in ("tool", "workflow", "agent")
                and old.get("id") == capability_id(project, old["connector"], old["kind"], old["name"]),
                "CATALOG_REFRESH_ID_INVALID",
            )
            identities.add((old["connector"], old["kind"], old["name"]))
            prior = old.get("authorization", {})
            if prior.get("observed_state") == "DENY":
                prior_denials[old["id"]] = {
                    "evidence_ref": prior.get("evidence_ref"), "observed_at": prior.get("observed_at"),
                }
    for snapshot in snapshots:
        _require(
            type(snapshot) is dict and set(snapshot) - {"audit"} == {
                "project", "principal", "connector", "stage", "revision",
                "observed_at", "evidence_ref", "complete", "items",
            } and type(snapshot.get("audit", {})) is dict
            and snapshot["project"] == project and snapshot["principal"] == principal
            and _text(snapshot["connector"]) and snapshot["stage"] in STAGES
            and (snapshot["revision"] is None or _text(snapshot["revision"]))
            and _text(snapshot["evidence_ref"]) and type(snapshot["complete"]) is bool
            and type(snapshot["items"]) is list,
            "CATALOG_SNAPSHOT_INVALID",
        )
        key = (snapshot["connector"], snapshot["stage"])
        _require(key not in inventories, "CATALOG_DUPLICATE_SNAPSHOT")
        records: dict[tuple[str, str], dict[str, Any]] = {}
        for item in snapshot["items"]:
            desc = _descriptor(item)
            ident = (desc["kind"], desc["name"])
            _require(ident not in records, "CATALOG_DUPLICATE_ITEM")
            records[ident] = desc
            identities.add((key[0], *ident))
        inventories[key] = {
            **snapshot, "fresh": _fresh(snapshot, now, max_age_seconds), "records": records,
        }

    claims: dict[tuple[str, str], dict[str, Any]] = {}
    for assessment in assessments:
        _require(
            type(assessment) is dict and set(assessment) == {
                "project", "principal", "scope_ref", "capability_id", "revision", "schema_sha256",
                "kind", "state", "observed_at", "evidence_ref",
            }
            and assessment["project"] == project and assessment["principal"] == principal
            and assessment["scope_ref"] == scope_ref
            and _text(assessment["capability_id"]) and _text(assessment["revision"])
            and _text(assessment["schema_sha256"]) and _text(assessment["evidence_ref"])
            and (
                (assessment["kind"] == "authorization" and assessment["state"] in ("ALLOW", "DENY"))
                or (assessment["kind"] == "verification" and assessment["state"] in ("PASS", "FAIL"))
            ),
            "CATALOG_ASSESSMENT_INVALID",
        )
        key = (assessment["capability_id"], assessment["kind"])
        _require(key not in claims, "CATALOG_DUPLICATE_ASSESSMENT")
        claims[key] = {**assessment, "fresh": _fresh(assessment, now, max_age_seconds)}

    capabilities: dict[str, dict[str, Any]] = {}
    for connector, kind, name in sorted(identities):
        ident = capability_id(project, connector, kind, name)
        observations: dict[str, dict[str, Any]] = {}
        for stage in STAGES:
            snapshot = inventories.get((connector, stage))
            if snapshot is None:
                observations[stage] = {"state": "UNKNOWN"}
                continue
            item = snapshot["records"].get((kind, name))
            observations[stage] = {
                "state": (
                    "UNKNOWN" if not snapshot["fresh"] else
                    "OBSERVED" if item is not None else
                    "NOT_LISTED" if snapshot["complete"] else "UNKNOWN"
                ),
                "revision": snapshot["revision"],
                "observed_at": snapshot["observed_at"],
                "fresh": snapshot["fresh"],
                "evidence_ref": snapshot["evidence_ref"],
                "descriptor": item,
            }
        source, deployed, exposed = (observations[stage] for stage in STAGES)
        live = exposed.get("descriptor") if exposed["state"] == "OBSERVED" else None
        deployed_revision = deployed.get("revision") if deployed.get("fresh") else None
        exposed_revision = exposed.get("revision") if exposed.get("fresh") else None
        flags: set[str] = set()
        for first, second in ((source, deployed), (deployed, exposed), (source, exposed)):
            if first.get("fresh") and second.get("fresh"):
                if first.get("revision") and second.get("revision"):
                    if first["revision"] != second["revision"]:
                        flags.add("REVISION_MISMATCH")
                if first["state"] == second["state"] == "OBSERVED":
                    a, b = first["descriptor"], second["descriptor"]
                    for field, label in (
                        ("schema_sha256", "SCHEMA_MISMATCH"),
                        ("description_sha256", "DESCRIPTION_MISMATCH"),
                    ):
                        if a[field] is not None and b[field] is not None and a[field] != b[field]:
                            flags.add(label)
        if source["state"] == "OBSERVED" and deployed["state"] == "NOT_LISTED":
            flags.add("SOURCE_NOT_DEPLOYED")
        if source["state"] == "OBSERVED" and exposed["state"] == "NOT_LISTED":
            flags.add("SOURCE_NOT_EXPOSED")
        if deployed["state"] == "OBSERVED" and exposed["state"] == "NOT_LISTED":
            flags.add("DEPLOYED_NOT_EXPOSED")
        if exposed["state"] == "OBSERVED" and source["state"] == "NOT_LISTED":
            flags.add("EXPOSED_NOT_IN_SOURCE")
        if live is not None and _schema_fields(live) is None:
            flags.add("OPAQUE_SCHEMA")
        source_metadata = (source.get("descriptor") or {}).get("metadata", {})
        findings = source_metadata.get("source_findings", []) if source.get("fresh") else []
        _require(type(findings) is list and all(type(f) is dict and _text(f.get("kind")) for f in findings),
                 "CATALOG_TP_FINDINGS_INVALID")
        if any(f["kind"] != "handler_parameters_partially_observed" for f in findings):
            flags.add("SOURCE_CONTRACT_FINDING")
        facts: dict[str, dict[str, Any]] = {}
        for claim_kind in ("authorization", "verification"):
            claim = claims.get((ident, claim_kind))
            bound = (
                claim is not None and claim["fresh"] and live is not None
                and deployed["state"] == "OBSERVED"
                and deployed_revision is not None and deployed_revision == exposed_revision == claim["revision"]
                and live["schema_sha256"] is not None
                and live["schema_sha256"] == claim["schema_sha256"]
            )
            facts[claim_kind] = {
                "state": claim["state"] if bound and claim is not None else "UNKNOWN",
                "evidence_ref": claim["evidence_ref"] if claim is not None else None,
                "bound": bound,
                "observed_state": claim["state"] if claim is not None else None,
                "observed_at": claim["observed_at"] if claim is not None else None,
            }
        if ident in prior_denials:
            prior = prior_denials[ident]
            fact = facts["authorization"]
            newer_allow = (
                fact["state"] == "ALLOW"
                and type(prior["observed_at"]) is int and type(fact["observed_at"]) is int
                and fact["observed_at"] > prior["observed_at"]
            )
            if not newer_allow and fact["observed_state"] != "DENY":
                facts["authorization"] = {
                    **prior, "state": "UNKNOWN", "bound": False, "observed_state": "DENY",
                }
        capabilities[ident] = {
            "id": ident, "connector": connector, "kind": kind, "name": name,
            "observations": observations, "drift": sorted(flags),
            "source_findings": deepcopy(findings),
            "deployment_revision": deployed_revision, "exposed_schema_fields": _schema_fields(live),
            **facts,
        }

    _require(all(ident in capabilities for ident, _ in claims), "CATALOG_ORPHAN_ASSESSMENT")
    _require(
        type(agent_registry) is dict and agent_registry.get("schema") == "IRONMAN_AGENT_DEFINITIONS_V1"
        and type(agent_registry.get("agents")) is list, "CATALOG_AGENT_REGISTRY_INVALID",
    )
    agents: dict[str, dict[str, Any]] = {}
    for agent in agent_registry["agents"]:
        _require(
            type(agent) is dict and _text(agent.get("agent_ref"))
            and type(agent.get("capabilities")) is list
            and all(_text(v) for v in agent["capabilities"])
            and len(set(agent["capabilities"])) == len(agent["capabilities"]),
            "CATALOG_AGENT_INVALID",
        )
        ref = agent["agent_ref"]
        _require(ref not in agents, "CATALOG_DUPLICATE_AGENT")
        agents[ref] = {
            "agent_ref": ref, "definition_sha256": _digest(agent),
            "role": agent.get("role"), "definition": deepcopy(agent),
            "declared_capabilities": sorted(agent["capabilities"]),
            "availability": "UNKNOWN", "bindings": [], "runtime_bindings": [],
        }
    seen_bindings: set[tuple[str, str, str]] = set()
    for binding in bindings:
        _require(
            type(binding) is dict and set(binding) == {
                "agent_ref", "capability", "capability_id", "evidence_ref",
            } and all(_text(v) for v in binding.values())
            and binding["agent_ref"] in agents and binding["capability_id"] in capabilities
            and binding["capability"] in agents[binding["agent_ref"]]["declared_capabilities"],
            "CATALOG_BINDING_INVALID",
        )
        key = (binding["agent_ref"], binding["capability"], binding["capability_id"])
        _require(key not in seen_bindings, "CATALOG_DUPLICATE_BINDING")
        seen_bindings.add(key)
        agents[binding["agent_ref"]]["bindings"].append(binding.copy())

    runtime_ids: set[str] = set()
    for binding in agent_runtime_bindings or []:
        _require(
            type(binding) is dict and set(binding) == {
                "agent_ref", "capability_id", "definition_sha256", "evidence_ref",
            } and all(_text(v) for v in binding.values())
            and binding["agent_ref"] in agents and binding["capability_id"] in capabilities
            and capabilities[binding["capability_id"]]["kind"] == "agent"
            and agents[binding["agent_ref"]]["definition_sha256"] == binding["definition_sha256"],
            "CATALOG_AGENT_RUNTIME_BINDING_INVALID",
        )
        ident = binding["capability_id"]
        _require(ident not in runtime_ids, "CATALOG_DUPLICATE_AGENT_RUNTIME")
        runtime_ids.add(ident)
        state = capabilities[ident]["observations"]["exposed"]["state"]
        agents[binding["agent_ref"]]["runtime_bindings"].append({**binding, "exposure": state})

    for row in agents.values():
        row["bindings"].sort(key=lambda b: (b["capability"], b["capability_id"]))
        row["runtime_bindings"].sort(key=lambda b: b["capability_id"])
        states = [b["exposure"] for b in row["runtime_bindings"]]
        if "OBSERVED" in states:
            row["availability"] = "OBSERVED"
        elif states and all(state == "NOT_LISTED" for state in states):
            row["availability"] = "NOT_LISTED"
    return {
        "schema": "IRONMAN_CAPABILITY_CATALOG_V1", "classification": classification,
        "authority": "ADVISORY_ONLY", "project": project, "principal": principal,
        "scope_ref": scope_ref, "as_of": now, "max_age_seconds": max_age_seconds,
        "capabilities": list(capabilities.values()), "agents": [agents[k] for k in sorted(agents)],
        "discovered_agent_ids": [row["id"] for row in capabilities.values() if row["kind"] == "agent"],
        "inventory_evidence": [{
            "connector": connector, "stage": stage, "complete": s["complete"],
            "revision": s["revision"], "fresh": s["fresh"], "observed_at": s["observed_at"],
            "evidence_ref": s["evidence_ref"], "audit": deepcopy(s.get("audit")),
        } for (connector, stage), s in sorted(inventories.items())],
    }


def _route_blockers(row: dict[str, Any], *, now: int, max_age: int) -> list[str]:
    exposed = row["observations"]["exposed"]
    reasons = list(row["drift"])
    if exposed["state"] != "OBSERVED" or not _fresh(exposed, now, max_age):
        reasons.append("EXPOSURE_UNKNOWN")
    if row["exposed_schema_fields"] is None:
        reasons.append("INPUT_SCHEMA_UNKNOWN")
    if row["authorization"]["observed_state"] == "DENY":
        reasons.append("AUTHORIZATION_DENIED")
    if (exposed.get("descriptor") or {}).get("metadata", {}).get("active") is False:
        reasons.append("INACTIVE")
    if row["verification"]["observed_state"] == "FAIL":
        reasons.append("VERIFICATION_FAILED")
    return sorted(set(reasons))


def _current_assessment(row: dict[str, Any], kind: str, *, now: int, max_age: int) -> str:
    fact = row[kind]
    at = fact.get("observed_at")
    if (fact["bound"] and type(at) is int and 0 <= now - at <= max_age
            and all(row["observations"][s]["state"] == "OBSERVED"
                    and _fresh(row["observations"][s], now, max_age) for s in ("deployed", "exposed"))):
        return fact["state"]
    return "UNKNOWN"


def _words(value: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", value.casefold()))


def search_capabilities(
    catalog: dict[str, Any], *, query: str, now: int,
    intent_bindings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Deterministic discovery, not a permission check or semantic model.

    Search current names, descriptions and parameter names across stages.
    Reviewed intent aliases are optional host input, bound to the exact
    current exposed descriptor digest and the same catalog scope. A match
    can still be unavailable, opaque, drifted or unverified.
    """
    _require(
        catalog.get("schema") == "IRONMAN_CAPABILITY_CATALOG_V1"
        and catalog.get("authority") == "ADVISORY_ONLY" and _text(query)
        and type(now) is int and now >= catalog["as_of"],
        "CATALOG_SEARCH_INVALID",
    )
    terms = _words(query)
    _require(bool(terms), "CATALOG_SEARCH_EMPTY")
    rows = {r["id"]: r for r in catalog["capabilities"]}
    matches: dict[str, list[str]] = {}
    for binding in intent_bindings or []:
        _require(
            type(binding) is dict and set(binding) == {
                "project", "principal", "scope_ref", "intent", "capability_id", "descriptor_sha256", "evidence_ref",
            } and all(_text(v) for v in binding.values())
            and all(binding[k] == catalog[k] for k in ("project", "principal", "scope_ref"))
            and binding["capability_id"] in rows,
            "CATALOG_INTENT_BINDING_INVALID",
        )
        row = rows[binding["capability_id"]]
        exposed = row["observations"]["exposed"]
        descriptor = exposed.get("descriptor")
        if (exposed["state"] == "OBSERVED" and _fresh(exposed, now, catalog["max_age_seconds"])
                and descriptor is not None and _digest(descriptor) == binding["descriptor_sha256"]
                and _words(binding["intent"]) == terms):
            matches.setdefault(row["id"], []).append(binding["evidence_ref"])

    results = []
    for row in rows.values():
        fields = []
        for stage, obs in row["observations"].items():
            if obs["state"] != "OBSERVED" or not _fresh(obs, now, catalog["max_age_seconds"]):
                continue
            desc = obs["descriptor"]
            values = [row["name"], desc["description"] or ""]
            metadata = desc.get("metadata", {})
            values += [metadata[k] for k in ("name", "title") if type(metadata.get(k)) is str]
            values += _schema_fields(desc) or []
            if terms <= _words(" ".join(values)):
                fields.append(stage)
        refs = sorted(set(matches.get(row["id"], [])))
        if not fields and not refs:
            continue
        blockers = _route_blockers(row, now=now, max_age=catalog["max_age_seconds"])
        results.append({
            "id": row["id"], "name": row["name"], "kind": row["kind"], "connector": row["connector"],
            "matched_stages": fields, "intent_evidence_refs": refs,
            "route_candidate": not blockers, "blockers": blockers,
            "authorization": _current_assessment(row, "authorization", now=now, max_age=catalog["max_age_seconds"]),
            "verification": _current_assessment(row, "verification", now=now, max_age=catalog["max_age_seconds"]),
            "authority": "ADVISORY_ONLY",
        })
    return sorted(results, key=lambda r: (not r["route_candidate"], not r["intent_evidence_refs"], r["id"]))


def prepare_catalog_manager_request(
    *, data_dir: Path, request_id: str, request_text: str, catalog: dict[str, Any],
    candidate_ids: list[str] | None = None, agent_ref: str = "manager@3",
    now: int | None = None, query: str | None = None,
    intent_bindings: list[dict[str, Any]] | None = None,
) -> InferenceRequest:
    """Project explicit host-selected candidates into the existing manager@3 contract.

    This initial synthetic adapter does not dispatch. A generic/opaque or
    contradictory descriptor is not a selectable route. Unknown authorization
    and verification are stated as unknown; an explicit denial excludes a route.
    """
    _require(
        catalog.get("schema") == "IRONMAN_CAPABILITY_CATALOG_V1"
        and catalog.get("classification") == "SYNTHETIC"
        and catalog.get("authority") == "ADVISORY_ONLY"
        and _text(request_text) and _text(agent_ref)
        and re.fullmatch(r"manager@[1-9][0-9]*", agent_ref) is not None,
        "CATALOG_MANAGER_INPUT_INVALID",
    )
    checked_at = catalog["as_of"] if now is None else now
    _require(type(checked_at) is int and checked_at >= catalog["as_of"], "CATALOG_SEARCH_INVALID")
    _require(query is not None or not intent_bindings, "CATALOG_INTENT_QUERY_REQUIRED")
    rows = {row["id"]: row for row in catalog["capabilities"]}
    _require(len(rows) == len(catalog["capabilities"]), "CATALOG_DUPLICATE_ITEM")
    matches: dict[str, dict[str, Any]] = {}
    if query is not None:
        _require(candidate_ids is None, "CATALOG_CANDIDATE_QUERY_CONFLICT")
        matches = {hit["id"]: hit for hit in search_capabilities(
            catalog, query=query, now=checked_at, intent_bindings=intent_bindings,
        )}
        candidate_ids = list(matches)
    elif candidate_ids is None:
        candidate_ids = list(rows)
    _require(
        all(_text(ident) and ident in rows for ident in candidate_ids)
        and len(set(candidate_ids)) == len(candidate_ids), "CATALOG_CANDIDATE_INVALID",
    )
    evidence = []
    routes = []
    for ident in sorted(candidate_ids):
        row = rows[ident]
        exposed = row["observations"]["exposed"]
        exposed_fresh = "observed_at" in exposed and _fresh(exposed, checked_at, catalog["max_age_seconds"])
        current = exposed["state"] == "OBSERVED" and exposed_fresh
        descriptor = exposed["descriptor"] if current else {}
        source = row["observations"]["source"]
        source_current = source["state"] == "OBSERVED" and _fresh(source, checked_at, catalog["max_age_seconds"])
        source_desc = source["descriptor"] if source_current else {}
        blockers = _route_blockers(row, now=checked_at, max_age=catalog["max_age_seconds"])
        statement = {
            "name": row["name"], "connector": row["connector"], "kind": row["kind"],
            "exposure": exposed["state"] if exposed_fresh else "UNKNOWN",
            "schema_fields": row["exposed_schema_fields"] if current else None,
            "description": descriptor.get("description"),
            "inputSchema": descriptor.get("inputSchema"),
            "source_description": source_desc.get("description"),
            "source_schema_fields": _schema_fields(source_desc) if source_current else None,
            "source_findings": row["source_findings"] if source_current else [],
            "drift": row["drift"], "blockers": blockers,
            "authorization": _current_assessment(
                row, "authorization", now=checked_at, max_age=catalog["max_age_seconds"],
            ),
            "verification": _current_assessment(
                row, "verification", now=checked_at, max_age=catalog["max_age_seconds"],
            ),
            "search_match": matches.get(ident),
        }
        ref = "catalog:" + _digest({"row": row, "statement": statement})
        evidence.append({"ref": ref, "statement": _canonical(statement).decode("utf-8")})
        if not blockers:
            kind = "specialist" if row["kind"] == "agent" else "procedure"
            routes.append({"id": ident, "kind": kind, "evidence_refs": [ref]})
    if query is not None:
        summary = {
            "query": query, "matches": len(matches),
            "project": catalog["project"], "scope_ref": catalog["scope_ref"],
            "principal_sha256": _digest(catalog["principal"]),
            "coverage": [{"connector": entry["connector"], "stage": entry["stage"],
                          "complete": entry["complete"] and _fresh(entry, checked_at, catalog["max_age_seconds"])}
                         for entry in catalog["inventory_evidence"]],
            "note": "Search results are not proof of global absence, permission or execution.",
        }
        evidence.append({"ref": "catalog-search:" + _digest(summary),
                         "statement": _canonical(summary).decode("utf-8")})
    return prepare_agent_request(
        data_dir=data_dir, request_id=request_id, agent_ref=agent_ref,
        classification="SYNTHETIC", context={
            "request": request_text, "evidence": evidence, "routing_catalog": routes,
        },
    )
