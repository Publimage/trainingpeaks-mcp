"""Model-independent, proposal-only inference boundary; no execution authority.

Stage 1 accepts synthetic inputs only. No credentials, external tools, cloud
fallback, scheduler or ChangeSet mutations. Real data requires a separate gate.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

MAX_JSON_BYTES = 1_048_576
MANAGER_ROUTING_CONTRACT = "IRONMAN_MANAGER_ROUTING_CATALOG_V1"
ROUTING_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,119}")


class ModelUnavailable(Exception):
    """The explicitly configured model cannot currently answer."""


class InvalidModelOutput(Exception):
    """The model did not return a valid proposal."""


class ModelIdentityRejected(ValueError):
    """The local inventory, pin or model response cannot establish identity."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def _invalid_constant(value: str) -> Any:
    raise ValueError("NONFINITE_JSON")


def _object(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("JSON_TOO_LARGE")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
    if type(value) is not dict:
        raise ValueError("JSON_OBJECT_REQUIRED")
    return value


def _reject_refs(value: Any) -> None:
    # Do not resolve external schema resources, even from a misconfigured agent.
    if isinstance(value, dict):
        if {"$ref", "$dynamicRef", "$recursiveRef"} & value.keys():
            raise ValueError("SCHEMA_REFERENCES_NOT_SUPPORTED")
        for child in value.values():
            _reject_refs(child)
    elif isinstance(value, list):
        for child in value:
            _reject_refs(child)


@dataclass(frozen=True)
class InferenceRequest:
    request_id: str
    agent_ref: str
    classification: str
    payload: dict[str, Any]
    output_schema: dict[str, Any]


@dataclass(frozen=True)
class InferenceResult:
    status: str
    code: str
    request_sha256: str | None = None
    proposal: dict[str, Any] | None = None


class InferenceAdapter(Protocol):
    def complete(self, *, payload: bytes, output_schema: dict[str, Any]) -> bytes:
        """Return JSON bytes. Never receive credentials or execution authority."""
        ...


def freeze_request(request: InferenceRequest) -> bytes:
    """Canonical validated bytes shared by the inference boundary and durable store."""
    if request.classification != "SYNTHETIC":
        raise ValueError("SYNTHETIC_ONLY")
    if (
        not isinstance(request.request_id, str) or not request.request_id.strip()
        or not isinstance(request.agent_ref, str) or not request.agent_ref.strip()
    ):
        raise ValueError("REQUEST_IDENTITY_REQUIRED")
    raw = _canonical({
        "schema": "IRONMAN_INFERENCE_REQUEST_V1",
        "request_id": request.request_id,
        "agent_ref": request.agent_ref,
        "classification": request.classification,
        "payload": request.payload,
        "output_schema": request.output_schema,
    })
    frozen = _object(raw)
    schema = frozen["output_schema"]
    if type(frozen["payload"]) is not dict:
        raise ValueError("OBJECT_PAYLOAD_REQUIRED")
    if type(schema) is not dict or schema.get("type") != "object":
        raise ValueError("OBJECT_SCHEMA_REQUIRED")
    _reject_refs(schema)
    Draft202012Validator.check_schema(schema)
    # Reject malformed evidence before durable admission, not after a model call.
    frozen_request = InferenceRequest(
        frozen["request_id"], frozen["agent_ref"], frozen["classification"], frozen["payload"], schema,
    )
    _manager_evidence(frozen_request)
    _manager_routing_catalog(frozen_request)
    return raw


def restore_request(raw: bytes) -> InferenceRequest:
    """Restore only the exact canonical, versioned request representation."""
    body = _object(raw)
    if set(body) != {"schema", "request_id", "agent_ref", "classification", "payload", "output_schema"}:
        raise ValueError("REQUEST_FIELDS_INVALID")
    if body.pop("schema") != "IRONMAN_INFERENCE_REQUEST_V1":
        raise ValueError("REQUEST_SCHEMA_INVALID")
    request = InferenceRequest(**body)
    if freeze_request(request) != raw:
        raise ValueError("REQUEST_CANONICAL_MISMATCH")
    return request


def _manager_evidence(request: InferenceRequest) -> set[str] | None:
    # Applies to the versioned Manager contract, not arbitrary synthetic schemas
    # or the historical Radar review protocol.
    agent = request.payload.get("agent")
    if re.fullmatch(r"manager@[1-9][0-9]*", request.agent_ref) is None:
        return None
    # Keep the original generic synthetic @1 fixtures compatible. All versioned
    # registry-backed Manager requests, including newer versions, bind evidence.
    if request.agent_ref == "manager@1" and agent is None:
        return None
    if type(agent) is not dict or agent.get("agent_ref") != request.agent_ref:
        raise ValueError("MANAGER_AGENT_BINDING_INVALID")
    context = request.payload.get("context")
    if type(context) is not dict or type(context.get("evidence", [])) is not list:
        raise ValueError("MANAGER_EVIDENCE_INVALID")
    refs: set[str] = set()
    for entry in context.get("evidence", []):
        if (type(entry) is not dict or set(entry) != {"ref", "statement"}
                or any(type(entry[k]) is not str or not entry[k].strip() for k in entry)
                or entry["ref"] in refs):
            raise ValueError("MANAGER_EVIDENCE_INVALID")
        refs.add(entry["ref"])
    return refs


def _manager_routing_catalog(request: InferenceRequest) -> dict[str, dict[str, Any]] | None:
    """Validate a host-prepared inventory, never discover tools from model prose.

    Classification and provenance remain the trusted host's responsibility.
    The catalog is advisory input, not a capability grant or execution scope.
    """
    agent = request.payload.get("agent")
    context = request.payload.get("context")
    if re.fullmatch(r"manager@[1-9][0-9]*", request.agent_ref) is None:
        return None
    contract = agent.get("routing_contract") if type(agent) is dict else None
    if contract is None:
        if request.agent_ref == "manager@3" or (type(context) is dict and "routing_catalog" in context):
            raise ValueError("MANAGER_ROUTING_CONTRACT_REQUIRED")
        return None
    if contract != MANAGER_ROUTING_CONTRACT:
        raise ValueError("MANAGER_ROUTING_CONTRACT_INVALID")
    allowed = _manager_evidence(request)
    if (allowed is None or type(context) is not dict
            or set(context) != {"request", "evidence", "routing_catalog"}
            or type(context["request"]) is not str or not context["request"].strip()
            or type(context["routing_catalog"]) is not list):
        raise ValueError("MANAGER_ROUTING_CATALOG_INVALID")
    catalog: dict[str, dict[str, Any]] = {}
    for entry in context["routing_catalog"]:
        if type(entry) is not dict or set(entry) != {"id", "kind", "evidence_refs"}:
            raise ValueError("MANAGER_ROUTING_ENTRY_INVALID")
        ident, kind, refs = entry["id"], entry["kind"], entry["evidence_refs"]
        if (type(ident) is not str or ROUTING_ID.fullmatch(ident) is None or ident in catalog
                or kind not in ("specialist", "procedure", "receipt")
                or type(refs) is not list or not refs
                or any(type(ref) is not str or ref not in allowed for ref in refs)
                or len(set(refs)) != len(refs)
                or (kind == "receipt" and ident not in refs)):
            raise ValueError("MANAGER_ROUTING_ENTRY_INVALID")
        catalog[ident] = entry
    return catalog


def _routing_schema(base: dict[str, Any], catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Constrain generation without treating schema support as a security boundary."""
    schema = _object(_canonical(base))
    groups = {
        "route": sorted(key for key, row in catalog.items() if row["kind"] in ("specialist", "procedure")),
        "read_receipt": sorted(key for key, row in catalog.items() if row["kind"] == "receipt"),
        "clarify": [None],
        "escalate": [None],
    }
    schema["properties"]["action"]["enum"] = [action for action, ids in groups.items() if ids]
    schema["properties"]["target_hint"]["enum"] = [None, *sorted(catalog)]
    for action, ids in groups.items():
        if ids:
            schema.setdefault("allOf", []).append({
                "if": {"properties": {"action": {"const": action}}},
                "then": {"properties": {"target_hint": {"enum": ids}}},
            })
    return schema


def _validate_catalog_proposal(request: InferenceRequest, proposal: dict[str, Any]) -> None:
    catalog = _manager_routing_catalog(request)
    if catalog is None:
        return
    action, target = proposal.get("action"), proposal.get("target_hint")
    refs = proposal.get("evidence_refs")
    if (proposal.get("schema") != "IRONMAN_MANAGER_PROPOSAL_V1"
            or proposal.get("authority") != "ADVISORY_ONLY"
            or "target_hint" not in proposal or type(refs) is not list):
        raise InvalidModelOutput("MANAGER_ROUTING_PROPOSAL_INVALID")
    if action in ("clarify", "escalate"):
        if target is not None or (action == "clarify" and not proposal.get("questions")):
            raise InvalidModelOutput("MANAGER_ROUTING_TARGET_FORBIDDEN")
        return
    if action not in ("route", "read_receipt") or type(target) is not str or target not in catalog:
        raise InvalidModelOutput("MANAGER_ROUTING_TARGET_UNKNOWN")
    entry = catalog[target]
    if (entry["kind"] not in (("specialist", "procedure") if action == "route" else ("receipt",))
            or not set(entry["evidence_refs"]) <= set(refs)):
        raise InvalidModelOutput("MANAGER_ROUTING_TARGET_UNBOUND")


def validate_proposal(raw_request: bytes, raw_response: bytes) -> dict[str, Any]:
    """Validate against the frozen schema and the supplied evidence references."""
    proposal = _object(raw_response)
    request = restore_request(raw_request)
    validator = Draft202012Validator(request.output_schema)
    if not validator.is_valid(proposal):
        raise InvalidModelOutput("OUTPUT_SCHEMA_INVALID")
    allowed = _manager_evidence(request)
    if allowed is not None:
        refs = proposal.get("evidence_refs", [])
        if (type(refs) is not list or any(type(ref) is not str or ref not in allowed for ref in refs)
                or len(set(refs)) != len(refs)
                or (proposal.get("action") == "read_receipt" and proposal.get("target_hint") not in refs)):
            raise InvalidModelOutput("MANAGER_EVIDENCE_UNBOUND")
    _validate_catalog_proposal(request, proposal)
    return proposal


def propose(request: InferenceRequest, adapter: InferenceAdapter) -> InferenceResult:
    """Return a proposal or a bounded failure state, never an approved operation."""
    if request.classification != "SYNTHETIC":
        return InferenceResult("BLOCKED_POLICY", "SYNTHETIC_ONLY")
    try:
        raw = freeze_request(request)
    except (ValueError, TypeError, SchemaError, RecursionError):
        return InferenceResult("BLOCKED_POLICY", "INVALID_REQUEST")
    digest = hashlib.sha256(raw).hexdigest()
    frozen = _object(raw)
    try:
        response = adapter.complete(payload=_canonical(frozen["payload"]), output_schema=frozen["output_schema"])
        proposal = validate_proposal(raw, response)
    except ModelUnavailable:
        return InferenceResult("WAITING_MODEL", "MODEL_UNAVAILABLE", digest)
    except ModelIdentityRejected:
        return InferenceResult("BLOCKED_POLICY", "INVALID_REQUEST", digest)
    except (InvalidModelOutput, ValueError, TypeError, RecursionError):
        return InferenceResult("INVALID_OUTPUT", "OUTPUT_REJECTED", digest)
    return InferenceResult("PROPOSAL_READY", "ADVISORY_ONLY", digest, proposal)


def prepare_agent_request(
    *, data_dir: Path, request_id: str, agent_ref: str,
    classification: str, context: dict[str, Any],
) -> InferenceRequest:
    """Load a versioned agent and output schema from trusted local configuration.

    The caller must establish the data classification and evidence provenance.
    This loader does not authorize access to any source or action.
    """
    if classification != "SYNTHETIC":
        raise ValueError("SYNTHETIC_ONLY")
    root = data_dir.resolve()
    registry = _object((root / "ironman_manager_agents_v1.json").read_bytes())
    if registry.get("schema") != "IRONMAN_AGENT_DEFINITIONS_V1":
        raise ValueError("AGENT_REGISTRY_INVALID")
    agents = registry.get("agents")
    if type(agents) is not list:
        raise ValueError("AGENT_REGISTRY_INVALID")
    matches = [a for a in agents if type(a) is dict and a.get("agent_ref") == agent_ref]
    if len(matches) != 1:
        raise ValueError("AGENT_REF_NOT_UNIQUE")
    agent = matches[0]
    schema_name = agent.get("output_contract")
    if not isinstance(schema_name, str) or Path(schema_name).name != schema_name:
        raise ValueError("AGENT_SCHEMA_PATH_INVALID")
    schema_path = (root / schema_name).resolve()
    if schema_path.parent != root:
        raise ValueError("AGENT_SCHEMA_PATH_INVALID")
    schema = _object(schema_path.read_bytes())
    payload = {
        "agent": {
            key: agent[key]
            for key in ("agent_ref", "role", "sources", "instructions", "capabilities", "escalate")
        },
        "context": context,
        "authority": "ADVISORY_ONLY",
    }
    if "routing_contract" in agent:
        payload["agent"]["routing_contract"] = agent["routing_contract"]
    request = InferenceRequest(request_id, agent_ref, classification, payload, schema)
    catalog = _manager_routing_catalog(request)
    if catalog is not None:
        request = InferenceRequest(request_id, agent_ref, classification, payload, _routing_schema(schema, catalog))
    return request


MODEL_SHA256 = re.compile(r"[a-f0-9]{64}")
LOCAL_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?")


def _model_name(name: object) -> str:
    if (type(name) is not str or len(name) > 120 or LOCAL_MODEL_NAME.fullmatch(name) is None
            or name.lower().endswith(("-cloud", ":cloud"))):
        raise ValueError("MODEL_CONFIGURATION_INVALID")
    return name if ":" in name else name + ":latest"


@dataclass(frozen=True)
class LocalOllamaAdapter:
    """Loopback-only adapter with a pinned, installed model; no pull or fallback.

    Inventory is an assertion by the configured daemon, not cryptographic
    attestation of the weights or proof of host egress isolation.
    """

    endpoint: str
    model: str
    timeout_seconds: float = 30.0
    expected_model_sha256: str | None = None

    def __post_init__(self) -> None:
        try:
            url = urlsplit(self.endpoint)
            loopback = ipaddress.ip_address(url.hostname or "").is_loopback
            port = url.port
        except (ValueError, TypeError) as exc:
            raise ValueError("LOCAL_ENDPOINT_REQUIRED") from exc
        if (
            url.scheme not in {"http", "https"} or not loopback or not port
            or url.username is not None or url.password is not None
            or url.path != "/api/chat" or url.query or url.fragment
            or self.endpoint != f"{url.scheme}://{url.netloc}/api/chat"
        ):
            raise ValueError("LOCAL_ENDPOINT_REQUIRED")
        _model_name(self.model)
        if (type(self.timeout_seconds) not in (int, float)
                or not 0 < self.timeout_seconds <= 120
                or (self.expected_model_sha256 is not None and
                    (type(self.expected_model_sha256) is not str
                     or MODEL_SHA256.fullmatch(self.expected_model_sha256) is None))):
            raise ValueError("MODEL_CONFIGURATION_INVALID")

    @property
    def model_ref(self) -> str:
        if self.expected_model_sha256 is None:
            raise ModelIdentityRejected("LOCAL_MODEL_PIN_REQUIRED")
        return "ollama:sha256:" + self.expected_model_sha256

    def _json_request(self, client, method: str, path: str, deadline: float, body=None) -> dict:
        if (method, path) not in {("GET", "/api/version"), ("GET", "/api/tags"), ("POST", "/api/chat")}:
            raise ModelIdentityRejected("LOCAL_MODEL_ROUTE_FORBIDDEN")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ModelUnavailable("LOCAL_MODEL_DEADLINE")
        origin = self.endpoint.removesuffix("/api/chat")
        try:
            with client.stream(method, origin + path, json=body, timeout=remaining) as response:
                response.raise_for_status()
                raw = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() > deadline:
                        raise ModelUnavailable("LOCAL_MODEL_DEADLINE")
                    raw.extend(chunk)
                    if len(raw) > MAX_JSON_BYTES:
                        raise InvalidModelOutput("OUTPUT_TOO_LARGE")
            if time.monotonic() > deadline:
                raise ModelUnavailable("LOCAL_MODEL_DEADLINE")
            return _object(bytes(raw))
        except httpx.HTTPError as exc:
            raise ModelUnavailable("LOCAL_MODEL_UNAVAILABLE") from exc

    def _inspect(self, client, deadline: float) -> dict[str, Any]:
        try:
            version = self._json_request(client, "GET", "/api/version", deadline).get("version")
            rows = self._json_request(client, "GET", "/api/tags", deadline).get("models")
            if (type(version) is not str or re.fullmatch(r"[A-Za-z0-9_.+-]{1,80}", version) is None
                    or type(rows) is not list):
                raise ModelIdentityRejected("LOCAL_MODEL_INVENTORY_INVALID")
            expected = _model_name(self.model)
            matches = []
            for row in rows:
                if type(row) is not dict:
                    raise ModelIdentityRejected("LOCAL_MODEL_INVENTORY_INVALID")
                # Ignore unrelated installed models (including unsupported names).
                names = [row[k] for k in ("name", "model") if k in row]
                normalized = []
                for name in names:
                    try:
                        normalized.append(_model_name(name))
                    except ValueError:
                        normalized.append(None)
                if expected in normalized:
                    if any(name != expected for name in normalized):
                        raise ModelIdentityRejected("LOCAL_MODEL_IDENTITY_MISMATCH")
                    matches.append(row)
            if not matches:
                raise ModelUnavailable("LOCAL_MODEL_NOT_INSTALLED")
            if len(matches) != 1:
                raise ModelIdentityRejected("LOCAL_MODEL_INVENTORY_AMBIGUOUS")
            row = matches[0]
            digest = row.get("digest")
            size = row.get("size")
            if (type(digest) is not str or MODEL_SHA256.fullmatch(digest) is None
                    or type(size) is not int or size <= 0
                    or any(row.get(k) not in (None, "") for k in ("remote_model", "remote_host"))
                    or (self.expected_model_sha256 is not None and digest != self.expected_model_sha256)):
                raise ModelIdentityRejected("LOCAL_MODEL_IDENTITY_MISMATCH")
            return {"model": expected, "model_sha256": digest, "installed_bytes": size,
                    "daemon_version": version, "inventory_only": True, "egress_verified": False}
        except (InvalidModelOutput, TypeError, RecursionError) as exc:
            raise ModelIdentityRejected("LOCAL_MODEL_INVENTORY_INVALID") from exc
        except ValueError as exc:
            if isinstance(exc, ModelIdentityRejected):
                raise
            raise ModelIdentityRejected("LOCAL_MODEL_INVENTORY_INVALID") from exc

    def inspect(self) -> dict[str, Any]:
        """Read only version and installed inventory; never call chat/pull/show."""
        deadline = time.monotonic() + self.timeout_seconds
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=self.timeout_seconds) as client:
            return self._inspect(client, deadline)

    def complete(self, *, payload: bytes, output_schema: dict[str, Any]) -> bytes:
        # The pin is mandatory even if a direct caller skips the benchmark CLI.
        _ = self.model_ref
        body = {
            "model": self.model,
            "stream": False,
            "format": output_schema,
            "messages": [
                {"role": "system", "content": "Return only the requested JSON proposal. No tools or actions."},
                {"role": "user", "content": payload.decode("utf-8")},
            ],
        }
        deadline = time.monotonic() + self.timeout_seconds
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=self.timeout_seconds) as client:
            before = self._inspect(client, deadline)
            try:
                envelope = self._json_request(client, "POST", "/api/chat", deadline, body)
                msg = envelope.get("message")
                if (_model_name(envelope.get("model")) != before["model"]
                        or envelope.get("done") is not True
                        or envelope.get("done_reason", "stop") != "stop"
                        or type(msg) is not dict or msg.get("role") != "assistant"
                        or msg.get("tool_calls") not in (None, [])
                        or not isinstance(msg.get("content"), str)):
                    raise InvalidModelOutput("MODEL_ENVELOPE_INVALID")
                if self._inspect(client, deadline) != before:
                    raise ModelIdentityRejected("LOCAL_MODEL_INVENTORY_CHANGED")
                return msg["content"].encode("utf-8")
            except ModelIdentityRejected:
                raise
            except (ValueError, TypeError, RecursionError) as exc:
                raise InvalidModelOutput("MODEL_ENVELOPE_INVALID") from exc
