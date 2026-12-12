"""Host-owned capability discovery for the existing Manager routing contract.

Pure, synthetic-only candidate: no network, tool invocation, permission grant,
scheduler, persistent catalog or new service. Observations are supplied by a
trusted host; a digest identifies metadata, not proof of its authenticity.
"""
from __future__ import annotations

import hashlib
from copy import deepcopy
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
            })
        cursor = result.get("nextCursor")
        if cursor is not None:
            _require(_text(cursor) and cursor not in seen, "CATALOG_CURSOR_INVALID")
            seen.add(cursor)
    return {"items": items, "complete": bool(pages) and cursor is None}


def _fresh(observation: dict[str, Any], now: int, max_age: int) -> bool:
    observed = observation.get("observed_at")
    _require(type(observed) is int and observed >= 0, "CATALOG_TIME_INVALID")
    return 0 <= now - observed <= max_age


def _descriptor(item: Any) -> dict[str, Any]:
    _require(
        type(item) is dict and set(item) == {"kind", "name", "description", "inputSchema"}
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
) -> dict[str, Any]:
    """Reconcile observations for ONE project/principal/scope, without I/O.

    Source means descriptor observed in reviewed source, not proof of effects.
    A deployed revision, exposure, scope authorization and runtime verification
    are independent facts. Unknown/partial/stale evidence remains unknown.
    """
    _require(classification == "SYNTHETIC", "SYNTHETIC_ONLY")
    _require(
        all(_text(v) for v in (project, principal, scope_ref))
        and type(now) is int and now >= 0
        and type(max_age_seconds) is int and max_age_seconds >= 0,
        "CATALOG_SCOPE_INVALID",
    )
    inventories: dict[tuple[str, str], dict[str, Any]] = {}
    identities: set[tuple[str, str, str]] = set()
    for snapshot in snapshots:
        _require(
            type(snapshot) is dict and set(snapshot) == {
                "project", "principal", "connector", "stage", "revision",
                "observed_at", "evidence_ref", "complete", "items",
            } and snapshot["project"] == project and snapshot["principal"] == principal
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
        facts: dict[str, dict[str, Any]] = {}
        for claim_kind in ("authorization", "verification"):
            claim = claims.get((ident, claim_kind))
            bound = (
                claim is not None and claim["fresh"] and live is not None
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
        capabilities[ident] = {
            "id": ident, "connector": connector, "kind": kind, "name": name,
            "observations": observations, "drift": sorted(flags),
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
    }


def prepare_catalog_manager_request(
    *, data_dir: Path, request_id: str, request_text: str, catalog: dict[str, Any],
    candidate_ids: list[str] | None = None, agent_ref: str = "manager@3",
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
        and _text(request_text), "CATALOG_MANAGER_INPUT_INVALID",
    )
    rows = {row["id"]: row for row in catalog["capabilities"]}
    _require(len(rows) == len(catalog["capabilities"]), "CATALOG_DUPLICATE_ITEM")
    if candidate_ids is None:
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
        ref = "catalog:" + _digest(row)
        evidence.append({"ref": ref, "statement": _canonical({
            "name": row["name"], "connector": row["connector"], "kind": row["kind"],
            "exposure": exposed["state"], "schema_fields": row["exposed_schema_fields"],
            "description": (exposed.get("descriptor") or {}).get("description"),
            "drift": row["drift"], "authorization": row["authorization"]["state"],
            "verification": row["verification"]["state"],
        }).decode("utf-8")})
        if (
            exposed["state"] == "OBSERVED" and row["kind"] in ("tool", "workflow", "agent")
            and row["exposed_schema_fields"] is not None and not row["drift"]
            and row["authorization"]["state"] != "DENY"
        ):
            kind = "specialist" if row["kind"] == "agent" else "procedure"
            routes.append({"id": ident, "kind": kind, "evidence_refs": [ref]})
    return prepare_agent_request(
        data_dir=data_dir, request_id=request_id, agent_ref=agent_ref,
        classification="SYNTHETIC", context={
            "request": request_text, "evidence": evidence, "routing_catalog": routes,
        },
    )
