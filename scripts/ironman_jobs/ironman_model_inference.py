"""Model-independent, proposal-only inference boundary; no execution authority.

Stage 1 accepts synthetic inputs only. No credentials, external tools, cloud
fallback, scheduler or ChangeSet mutations. Real data requires a separate gate.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

MAX_JSON_BYTES = 1_048_576


class ModelUnavailable(Exception):
    """The explicitly configured model cannot currently answer."""


class InvalidModelOutput(Exception):
    """The model did not return a valid proposal."""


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


def validate_proposal(raw_request: bytes, raw_response: bytes) -> dict[str, Any]:
    """Validate response against the frozen schema, never an adapter-mutated copy."""
    proposal = _object(raw_response)
    validator = Draft202012Validator(restore_request(raw_request).output_schema)
    if not validator.is_valid(proposal):
        raise InvalidModelOutput("OUTPUT_SCHEMA_INVALID")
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
    return InferenceRequest(request_id, agent_ref, classification, payload, schema)


@dataclass(frozen=True)
class LocalOllamaAdapter:
    """Explicit loopback-only Ollama adapter; no discovery or implicit fallback."""

    endpoint: str
    model: str
    timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        url = urlsplit(self.endpoint)
        try:
            loopback = ipaddress.ip_address(url.hostname or "").is_loopback
            port = url.port
        except ValueError as exc:
            raise ValueError("LOCAL_ENDPOINT_REQUIRED") from exc
        if (
            url.scheme not in {"http", "https"} or not loopback or not port
            or url.username is not None or url.password is not None
            or url.path != "/api/chat" or url.query or url.fragment
        ):
            raise ValueError("LOCAL_ENDPOINT_REQUIRED")
        if (
            not self.model.strip() or "/" in self.model or self.model.lower().endswith(("-cloud", ":cloud"))
            or not 0 < self.timeout_seconds <= 120
        ):
            raise ValueError("MODEL_CONFIGURATION_INVALID")

    def complete(self, *, payload: bytes, output_schema: dict[str, Any]) -> bytes:
        body = {
            "model": self.model,
            "stream": False,
            "format": output_schema,
            "messages": [
                {"role": "system", "content": "Return only the requested JSON proposal. No tools or actions."},
                {"role": "user", "content": payload.decode("utf-8")},
            ],
        }
        try:
            with httpx.Client(
                trust_env=False, follow_redirects=False, timeout=self.timeout_seconds
            ) as client, client.stream("POST", self.endpoint, json=body) as response:
                response.raise_for_status()
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > MAX_JSON_BYTES:
                        raise InvalidModelOutput("OUTPUT_TOO_LARGE")
        except httpx.HTTPError as exc:
            raise ModelUnavailable("LOCAL_MODEL_UNAVAILABLE") from exc
        try:
            envelope = _object(bytes(raw))
            msg = envelope.get("message")
            if (
                envelope.get("done") is not True
                or envelope.get("done_reason", "stop") != "stop"
                or type(msg) is not dict or msg.get("role") != "assistant"
                or msg.get("tool_calls") not in (None, [])
                or not isinstance(msg.get("content"), str)
            ):
                raise ValueError("MODEL_ENVELOPE_INVALID")
            return msg["content"].encode("utf-8")
        except (ValueError, TypeError, RecursionError) as exc:
            raise InvalidModelOutput("MODEL_ENVELOPE_INVALID") from exc
