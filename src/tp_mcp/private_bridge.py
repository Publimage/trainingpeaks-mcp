"""Private read-only TrainingPeaks bridge for the Prefect staging VPC.

The bridge is disabled unless an explicit server-local JSON config exists.
It binds only to the configured private interface, accepts only allowlisted
source IPs and athlete IDs, and requires an authenticated, pinned mTLS peer.
Swim reads require a separate server-local allowlist. Endpoint payload semantics
are preserved; existing clients need coordinated TLS migration.
No TrainingPeaks write tools are imported or reachable here.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tp_mcp.bridge_result_storage import (
    DEFAULT_BRIDGE_CONFIG,
    parse_result_storage,
    result_directory,
    store_result_pair,
)
from tp_mcp.bridge_tls import (
    BridgeHTTPServer,
    BridgeTLSError,
    authenticated_peer,
    private_bridge_ip,
    tls_context,
    validate_tls_config,
)
from tp_mcp.client.context import athlete_override
from tp_mcp.swim_audit_bridge import authorize_request, build_swim_input, validate_allowlist
from tp_mcp.tools.metrics import tp_get_metrics
from tp_mcp.tools.workouts import tp_get_workout, tp_get_workouts
from tp_mcp.unified_read_bridge import READ_PATH, build_private_read, validate_policy

DEFAULT_CONFIG = DEFAULT_BRIDGE_CONFIG
MAX_BODY_BYTES = 65536
ENDURANCE_SPORTS = {"Swim", "Bike", "Run", "Brick"}


class BridgeConfigError(RuntimeError):
    pass


def _load_config(path: Path | None = None) -> dict[str, Any] | None:
    config_path = path or Path(os.environ.get("IRONMAN_PRIVATE_BRIDGE_CONFIG", str(DEFAULT_CONFIG)))
    if not config_path.exists():
        return None
    from scripts.ironman_jobs.ironman_authorization import read_host_file
    from scripts.ironman_jobs.ironman_authorization import _json

    raw = _json(read_host_file(config_path, 65536))
    if type(raw) is not dict:
        raise BridgeConfigError("PRIVATE_BRIDGE_CONFIG_INVALID")
    host = str(raw.get("host") or "").strip()
    port = int(raw.get("port") or 0)
    allowed_sources = {str(x).strip() for x in raw.get("allowed_sources", []) if str(x).strip()}
    allowed_athletes = {str(x).strip() for x in raw.get("allowed_athletes", []) if str(x).strip()}
    result_writer_sources = {str(x).strip() for x in raw.get("result_writer_sources", []) if str(x).strip()}
    max_window_days = int(raw.get("max_window_days") or 0)
    if not private_bridge_ip(host) or not (1024 <= port <= 65535):
        raise BridgeConfigError("PRIVATE_BIND_REQUIRED")
    if not allowed_sources or not all(private_bridge_ip(x) for x in allowed_sources):
        raise BridgeConfigError("PRIVATE_SOURCE_ALLOWLIST_REQUIRED")
    if not allowed_athletes or not all(x.isdigit() for x in allowed_athletes):
        raise BridgeConfigError("ATHLETE_ALLOWLIST_REQUIRED")
    if not result_writer_sources or not all(private_bridge_ip(x) for x in result_writer_sources):
        raise BridgeConfigError("RESULT_WRITER_ALLOWLIST_REQUIRED")
    if not 1 <= max_window_days <= 31:
        raise BridgeConfigError("INVALID_MAX_WINDOW_DAYS")
    try:
        allowed_swim_templates = validate_allowlist(raw.get("allowed_swim_templates", []))
    except ValueError as exc:
        raise BridgeConfigError("INVALID_SWIM_TEMPLATE_ALLOWLIST") from exc
    try:
        allowed_unified_reads = validate_policy(raw.get("allowed_unified_reads", []))
    except ValueError as exc:
        raise BridgeConfigError("INVALID_UNIFIED_READ_ALLOWLIST") from exc
    try:
        tls = validate_tls_config(raw.get("tls"), server=True)
    except BridgeTLSError as exc:
        raise BridgeConfigError(str(exc)) from exc
    try:
        storage = parse_result_storage(raw["result_storage"]) if "result_storage" in raw else None
    except (OSError, ValueError, TypeError) as exc:
        raise BridgeConfigError("RESULT_STORAGE_PROFILE_INVALID") from exc
    return {
        "result_storage": storage,
        "tls": tls,
        "allowed_swim_templates": allowed_swim_templates,
        "allowed_unified_reads": allowed_unified_reads,
        "host": host,
        "port": port,
        "allowed_sources": allowed_sources,
        "allowed_athletes": allowed_athletes,
        "result_writer_sources": result_writer_sources,
        "max_window_days": max_window_days,
    }


def _validate_window(start_date: str, end_date: str, max_days: int) -> None:
    from datetime import date
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    if end < start:
        raise ValueError("END_BEFORE_START")
    if (end - start).days + 1 > max_days:
        raise ValueError("DATE_WINDOW_TOO_LARGE")


async def _build_radar_input(
    *,
    athlete_id: str,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    token = athlete_override.set(athlete_id)
    try:
        workouts_result = await tp_get_workouts(start_date, end_date, "all")
        if workouts_result.get("isError"):
            return workouts_result

        details: list[dict[str, Any]] = []
        for workout in workouts_result.get("workouts", []):
            if workout.get("type") != "completed" or workout.get("sport") not in ENDURANCE_SPORTS:
                continue
            detail = await tp_get_workout(str(workout["id"]))
            if detail.get("isError"):
                details.append({
                    "id": str(workout["id"]),
                    "isError": True,
                    "error_code": detail.get("error_code"),
                })
            else:
                details.append(detail)

        metrics_result = await tp_get_metrics(start_date, end_date)
        if metrics_result.get("isError"):
            metrics_result = {
                "metrics": [],
                "count": 0,
                "read_error": {
                    "error_code": metrics_result.get("error_code"),
                    "message": metrics_result.get("message"),
                },
            }

        return {
            "schema": "IRONMAN_TP_RADAR_INPUT_V1",
            "athlete_id": int(athlete_id),
            "start_date": start_date,
            "end_date": end_date,
            "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
            "workouts": workouts_result.get("workouts", []),
            "completed_details": details,
            "metrics": metrics_result,
            "trainingpeaks_writes": 0,
        }
    finally:
        athlete_override.reset(token)


RADAR_RESULT_DIR = Path("/home/ironman/.local/state/ironman-radar")
ADMIN_RESULT_DIR = Path("/home/ironman/.local/state/ironman-prefect-admin-results")
MAX_RESULT_BYTES = 1024 * 1024
ADMIN_RESULT_MAX_BYTES = 128 * 1024
ADMIN_OPERATIONS = {"status", "deploy_coaching_radar"}
ADMIN_STATES = {"COMPLETED", "FAILED", "NOOP"}


def _persist_radar_result(payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    if payload.get("schema") != "IRONMAN_COACHING_RADAR_V1":
        raise ValueError("RADAR_RESULT_SCHEMA_MISMATCH")
    athlete_id = str(payload.get("athlete_id") or "")
    if not athlete_id.isascii() or not athlete_id.isdigit() or athlete_id not in config["allowed_athletes"]:
        raise ValueError("RADAR_RESULT_ATHLETE_NOT_ALLOWED")
    if type(payload.get("trainingpeaks_writes")) is not int or payload["trainingpeaks_writes"] != 0:
        raise ValueError("RADAR_RESULT_WRITE_GUARD_FAILED")
    from datetime import date

    as_of = payload.get("as_of")
    try:
        if type(as_of) is not str or date.fromisoformat(as_of).isoformat() != as_of:
            raise ValueError
    except ValueError:
        raise ValueError("RADAR_RESULT_AS_OF_REQUIRED") from None
    directory = result_directory("radar", RADAR_RESULT_DIR, config.get("result_storage"))
    store_result_pair(directory, f"radar_{athlete_id}_{as_of}.json", f"latest_{athlete_id}.json",
                      payload, MAX_RESULT_BYTES)
    return {"stored": True, "athlete_id": int(athlete_id), "as_of": as_of}


def _redact_admin_text(value: str) -> str:
    """Redact credentials in Prefect admin logs before storing the receipt."""
    import re

    # CLI/admin transports can carry physical or escaped line separators.
    # Normalize only those separators (never unicode_escape arbitrary text)
    # before applying the one shared log redaction policy.
    clean = value[:12000].replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    # Values may contain spaces/multiple cookies or quoted JSON fields.
    # Redact the entire credential-bearing logical line, not just one word.
    clean = re.sub(
        r"(?im)\b(?:authorization|proxy-authorization|cookie|set-cookie|password|secret|token|"
        r"access[_-]?token|refresh[_-]?token|api[_-]?key)['\"]?\s*[:=][^\r\n]*",
        "[redacted]",
        clean,
    )
    # A bare Bearer token need not have a credential field name.
    return re.sub(
        r"(?i)\bbearer\s+\S+",
        "[redacted]",
        clean,
    )

def _sanitize_admin_details(value: Any, depth: int = 0) -> Any:
    import re

    if depth > 12:
        raise ValueError("ADMIN_RESULT_DETAILS_TOO_DEEP")
    if isinstance(value, dict):
        sensitive = {"authorization", "proxyauthorization", "cookie", "setcookie", "password",
                     "secret", "token", "accesstoken", "refreshtoken", "apikey", "clientsecret",
                     "privatekey", "credential", "credentials"}
        return {key: ("[redacted]" if re.sub(r"[^a-z0-9]", "", key.lower()) in sensitive
                      else _sanitize_admin_details(child, depth + 1))
                for key, child in value.items()}
    if isinstance(value, list):
        return [_sanitize_admin_details(child, depth + 1) for child in value]
    if isinstance(value, str):
        return _redact_admin_text(value)
    return value


def _persist_admin_result(payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    import re

    if payload.get("schema") != "IRONMAN_PREFECT_ADMIN_RESULT_V1":
        raise ValueError("ADMIN_RESULT_SCHEMA_MISMATCH")
    job_id = str(payload.get("job_id") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{7,95}", job_id):
        raise ValueError("ADMIN_RESULT_JOB_ID_INVALID")
    operation = str(payload.get("operation") or "")
    if operation not in ADMIN_OPERATIONS:
        raise ValueError("ADMIN_RESULT_OPERATION_INVALID")
    state = str(payload.get("state") or "")
    if state not in ADMIN_STATES:
        raise ValueError("ADMIN_RESULT_STATE_INVALID")
    if type(payload.get("trainingpeaks_writes")) is not int or payload["trainingpeaks_writes"] != 0:
        raise ValueError("ADMIN_RESULT_WRITE_GUARD_FAILED")
    storage = config.get("result_storage")
    directory = result_directory("admin", ADMIN_RESULT_DIR, storage)
    source_host = storage.admin_source_host if storage is not None else "ironman-prefect-staging"
    if payload.get("source_host") != source_host:
        raise ValueError("ADMIN_RESULT_SOURCE_HOST_INVALID")

    clean: dict[str, Any] = {
        "schema": "IRONMAN_PREFECT_ADMIN_RESULT_V1",
        "job_id": job_id,
        "operation": operation,
        "state": state,
        "source_host": source_host,
        "started_at_utc": payload.get("started_at_utc"),
        "finished_at_utc": payload.get("finished_at_utc"),
        "exit_code": payload.get("exit_code"),
        "revision": payload.get("revision"),
        "details": _sanitize_admin_details(payload["details"]) if isinstance(payload.get("details"), dict) else {},
        "output": _redact_admin_text(str(payload.get("output") or "")),
        "trainingpeaks_writes": 0,
    }

    store_result_pair(directory, f"{job_id}.json", "latest.json", clean, ADMIN_RESULT_MAX_BYTES)
    return {"stored": True, "job_id": job_id, "operation": operation, "state": state}


async def _build_unified_resource_input(payload: Any, config: dict[str, Any]) -> dict:
    # authorize() runs before read_trainingpeaks_item creates a provider session.
    return await build_private_read(payload, config.get("allowed_unified_reads", []))


async def _build_swim_audit_input(payload: Any, config: dict[str, Any]) -> dict:
    allowed = config.get("allowed_swim_templates", [])
    authorize_request(payload, allowed)  # Deny before opening the provider client.
    from tp_mcp.client import TPClient

    async with TPClient() as client:
        return await build_swim_input(payload, allowed, client=client)


def _handler_factory(config: dict[str, Any]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "IRONMANPrivateBridge/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _write_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _source_allowed(self) -> bool:
            return str(self.client_address[0]) in config["allowed_sources"]

        def do_GET(self) -> None:
            if not self._source_allowed():
                self._write_json(403, {"error": "SOURCE_NOT_ALLOWED"})
                return
            try:
                authenticated_peer(self.connection, str(self.client_address[0]), config)
            except BridgeTLSError:
                self._write_json(403, {"error": "BRIDGE_PEER_NOT_AUTHORIZED"})
                return
            if urlparse(self.path).path == "/health":
                self._write_json(200, {
                    "status": "ok",
                    "mode": "READ_ONLY",
                    "schema": "IRONMAN_PRIVATE_BRIDGE_V1",
                })
                return
            self._write_json(404, {"error": "NOT_FOUND"})

        def do_POST(self) -> None:
            if not self._source_allowed():
                self._write_json(403, {"error": "SOURCE_NOT_ALLOWED"})
                return
            try:
                peer = authenticated_peer(self.connection, str(self.client_address[0]), config)
            except BridgeTLSError:
                self._write_json(403, {"error": "BRIDGE_PEER_NOT_AUTHORIZED"})
                return
            path = urlparse(self.path).path
            if path not in {"/v1/radar-input", "/v1/radar-result", "/v1/admin-result",
                            "/v1/swim-audit-input", READ_PATH}:
                self._write_json(404, {"error": "NOT_FOUND"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if path in ("/v1/swim-audit-input", READ_PATH):
                    limit = 4096
                elif path == "/v1/radar-result":
                    limit = MAX_RESULT_BYTES
                elif path == "/v1/admin-result":
                    limit = ADMIN_RESULT_MAX_BYTES
                else:
                    limit = MAX_BODY_BYTES
                if length <= 0 or length > limit:
                    raise ValueError("INVALID_BODY_SIZE")
                payload = json.loads(self.rfile.read(length))
                if path == READ_PATH:
                    from scripts.ironman_jobs.ironman_unified_changeset_engine import SecurityDenied

                    try:
                        result = asyncio.run(_build_unified_resource_input(payload, config))
                    except SecurityDenied:
                        self._write_json(403, {"error": "UNIFIED_PROVIDER_ACCESS_DENIED"})
                    except PermissionError:
                        self._write_json(403, {"error": "UNIFIED_RESOURCE_NOT_ALLOWED"})
                    except (KeyError, TypeError, ValueError):
                        self._write_json(400, {"error": "UNIFIED_RESOURCE_UNVERIFIABLE"})
                    except (TimeoutError, ConnectionError):
                        self._write_json(503, {"error": "UNIFIED_PROVIDER_UNAVAILABLE"})
                    except Exception:
                        self._write_json(424, {"error": "UNIFIED_PROVIDER_READER_FAILED"})
                    else:
                        self._write_json(200, result)
                    return
                if path == "/v1/swim-audit-input":
                    try:
                        result = asyncio.run(_build_swim_audit_input(payload, config))
                    except PermissionError:
                        self._write_json(403, {"error": "SWIM_ACCESS_DENIED"})
                    except (KeyError, TypeError, ValueError):
                        self._write_json(400, {"error": "SWIM_INPUT_UNVERIFIABLE"})
                    except (TimeoutError, ConnectionError):
                        self._write_json(503, {"error": "SWIM_TRANSPORT_UNAVAILABLE"})
                    except Exception:
                        self._write_json(424, {"error": "SWIM_READER_REJECTED"})
                    else:
                        self._write_json(200, result)
                    return
                if path in {"/v1/radar-result", "/v1/admin-result"}:
                    if not peer["result_writer"] or str(self.client_address[0]) not in config["result_writer_sources"]:
                        self._write_json(403, {"error": "RESULT_WRITER_NOT_ALLOWED"})
                        return
                    try:
                        if path == "/v1/radar-result":
                            stored = _persist_radar_result(payload, config)
                        else:
                            stored = _persist_admin_result(payload, config)
                    except PermissionError:
                        self._write_json(403, {"error": "RESULT_STORAGE_DENIED"})
                        return
                    except ConnectionError:
                        self._write_json(503, {"error": "RESULT_STORAGE_BUSY"})
                        return
                    self._write_json(200, {**stored, "trainingpeaks_writes": 0})
                    return
                athlete_id = str(payload["athlete_id"])
                if athlete_id not in config["allowed_athletes"]:
                    self._write_json(403, {"error": "ATHLETE_NOT_ALLOWED"})
                    return
                start_date = str(payload["start_date"])
                end_date = str(payload["end_date"])
                _validate_window(start_date, end_date, config["max_window_days"])
                result = asyncio.run(_build_radar_input(
                    athlete_id=athlete_id,
                    start_date=start_date,
                    end_date=end_date,
                ))
                status = 502 if result.get("isError") else 200
                self._write_json(status, result)
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                self._write_json(400, {"error": "INVALID_REQUEST", "message": str(exc)})
            except Exception:
                self._write_json(500, {"error": "BRIDGE_INTERNAL_ERROR"})

    return Handler


class PrivateBridge:
    def __init__(self, server: ThreadingHTTPServer, thread: threading.Thread):
        self.server = server
        self.thread = thread

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def maybe_start_private_bridge(path: Path | None = None) -> PrivateBridge | None:
    config = _load_config(path)
    if config is None:
        return None
    context = tls_context(config["tls"], server=True)
    server = BridgeHTTPServer(
        (config["host"], config["port"]),
        _handler_factory(config),
        context,
    )
    thread = threading.Thread(
        target=server.serve_forever,
        name="ironman-private-bridge",
        daemon=True,
    )
    thread.start()
    return PrivateBridge(server, thread)
