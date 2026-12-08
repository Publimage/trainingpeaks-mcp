"""Host-only composition of MCP requests and the existing Prefect lifecycle.

No production binding, identity, writer or launcher is installed here. Trusted
transport middleware owns request admission; serialized tool arguments cannot
choose principals, callbacks, runtime paths or writer capabilities.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import UUID

from tp_mcp.client.context import athlete_override

ADVISORY_MODE = "advisory_resume"
MODES = ("prepare", "preview_draft", "resume_preview", "approve_preview",
         "bind_execution", "revoke_approval", "execute_bound", "recover_worker", "read_status", ADVISORY_MODE)


def valid_advisory_manifest(manifest: object, requested_targets: object) -> bool:
    """Only an existing server-prepared advisory selector can cross ingress."""
    return (
        type(manifest) is dict
        and set(manifest) == {"schema", "request_key", "request_id", "request_sha256"}
        and manifest.get("schema") == "IRONMAN_ADVISORY_RESUME_V1"
        and type(manifest.get("request_key")) is str
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,119}", manifest["request_key"]) is not None
        and type(manifest.get("request_id")) is str
        and re.fullmatch(r"advisory-[a-f0-9]{64}", manifest["request_id"]) is not None
        and type(manifest.get("request_sha256")) is str
        and re.fullmatch(r"[a-f0-9]{64}", manifest["request_sha256"]) is not None
        and type(requested_targets) is list and not requested_targets
    )


@dataclass(frozen=True)
class OperatorBindings:
    """Code-installed dependencies. Missing bindings/capabilities deny.

    Request admission is separate from exact-preview review authority. The host
    hook runs inside the actual flow context, where its run ID is available.
    Writers require both installation and an explicit independent kind gate.
    """
    ledger_path: str
    authorize_request: Callable[[dict[str, Any]], bool]
    invoke_flow: Callable[..., dict[str, Any]]
    read_transport: str = "private_bridge"
    writers: Mapping[str, Any] = field(default_factory=dict)
    enabled_write_kinds: frozenset[str] = frozenset()
    on_flow_start: Callable[[str, dict[str, Any]], None] | None = None
    revocation_max_age_seconds: int | None = None
    read_flow_status: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    advisory_enabled: bool = False
    run_advisory: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if (not Path(self.ledger_path).is_absolute() or not callable(self.authorize_request)
                or not callable(self.invoke_flow)
                or type(self.advisory_enabled) is not bool
                or (self.run_advisory is not None and
                    (not self.advisory_enabled or not callable(self.run_advisory)))):
            raise ValueError("OPERATOR_HOST_CONFIGURATION_INVALID")
        object.__setattr__(self, "writers", MappingProxyType(dict(self.writers)))
        object.__setattr__(self, "enabled_write_kinds", frozenset(self.enabled_write_kinds))

    def execution_adapters(self, manifest: dict[str, Any]) -> Mapping[str, Any]:
        kinds = {item["kind"] for item in manifest["changes"]}
        if not kinds or not kinds <= self.enabled_write_kinds or not kinds <= self.writers.keys():
            raise PermissionError("OPERATOR_WRITER_CAPABILITY_NOT_ENABLED")
        return {kind: self.writers[kind] for kind in kinds}


_bindings: ContextVar[OperatorBindings | None] = ContextVar("ironman_operator_bindings", default=None)


def current_bindings(*, required: bool = False) -> OperatorBindings | None:
    result = _bindings.get()
    if required and result is None:
        raise PermissionError("OPERATOR_RUNTIME_NOT_CONFIGURED")
    return result


@contextmanager
def bind_operator_runtime(bindings: OperatorBindings) -> Iterator[None]:
    """Trusted host composition only; reset prevents cross-request leakage."""
    if not isinstance(bindings, OperatorBindings):
        raise TypeError("OPERATOR_HOST_CONFIGURATION_INVALID")
    token = _bindings.set(bindings)
    try:
        yield
    finally:
        _bindings.reset(token)


async def dispatch_operator_request(command: dict[str, Any]) -> dict[str, Any]:
    """MCP ingress to the existing flow; no alternative scheduler/provider."""
    if (type(command) is not dict or set(command) != {"mode", "manifest", "requested_targets"}
            or type(command.get("mode")) is not str or command["mode"] not in MODES
            or type(command.get("manifest")) is not dict
            or type(command.get("requested_targets")) is not list):
        return {"isError": True, "error_code": "OPERATOR_REQUEST_SHAPE"}
    if athlete_override.get() is not None:
        return {"isError": True, "error_code": "OPERATOR_ATHLETE_OVERRIDE_FORBIDDEN"}
    try:
        bindings = current_bindings(required=True)
        assert bindings is not None
        if command["mode"] == ADVISORY_MODE:
            if not bindings.advisory_enabled:
                raise PermissionError("ADVISORY_DISABLED")
            if not valid_advisory_manifest(command["manifest"], command["requested_targets"]):
                return {"isError": True, "error_code": "OPERATOR_REQUEST_SHAPE"}
        raw = json.dumps(command, allow_nan=False)
        if len(raw.encode()) > 2_000_000:
            return {"isError": True, "error_code": "OPERATOR_REQUEST_TOO_LARGE"}
        if bindings.authorize_request(json.loads(raw)) is not True:
            raise PermissionError("OPERATOR_REQUEST_UNAUTHORIZED")
        admitted = json.loads(raw)
        if admitted["mode"] == "read_status":
            manifest = admitted["manifest"]
            if set(manifest) != {"flow_run_id"} or admitted["requested_targets"]:
                return {"isError": True, "error_code": "OPERATOR_REQUEST_SHAPE"}
            flow_id = manifest["flow_run_id"]
            try:
                if type(flow_id) is not str or str(UUID(flow_id)) != flow_id:
                    raise ValueError
            except ValueError:
                return {"isError": True, "error_code": "OPERATOR_REQUEST_SHAPE"}
            if bindings.read_flow_status is None:
                raise PermissionError("OPERATOR_STATUS_READER_NOT_CONFIGURED")
            return await asyncio.to_thread(bindings.read_flow_status, admitted)

        def invoke() -> dict[str, Any]:
            return bindings.invoke_flow(
                admitted["manifest"], bindings.ledger_path, mode=admitted["mode"],
                read_transport=bindings.read_transport,
                requested_targets=admitted["requested_targets"])

        return await asyncio.to_thread(invoke)
    except PermissionError:
        return {"isError": True, "error_code": "OPERATOR_REQUEST_DENIED"}
