"""ONE Prefect entrypoint for generic IRONMAN plan/library changesets.

Provider-backed preview with all six resource categories. Bound execution
requires host-installed, independently gated adapters and exact current authority.
No live writer or production runtime binding is installed by this module.

Prefect owns flow/task history; the SQLite ledger owns item-level receipts.
Do not duplicate either for an individual plan, workout or attachment.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from prefect import flow, task

from scripts.ironman_jobs.ironman_unified_changeset_engine import (
    ChangeStop, Ledger, validate_manifest, run_changeset,
)
from scripts.ironman_jobs.ironman_unified_trainingpeaks_reads import (
    create_read_registry,
)
from scripts.ironman_jobs.ironman_dynamic_request_store import (
    DraftStore, prepare_draft, compile_preview_changeset,
)

from scripts.ironman_jobs.ironman_operation_contracts import get_review_authorizer

MAX_MANIFEST_BYTES = 2_000_000


def checked_execution_binding(manifest, requested_targets, *, recovery=False):
    """One immutable reservation/authority boundary for execution and recovery."""
    from scripts.ironman_jobs.ironman_operation_contracts import (
        BoundExecutionAuthorization, BoundRecoveryAuthorization,
    )
    store_path = os.environ.get("IRONMAN_OPERATION_DRAFT_STORE")
    if not store_path:
        raise ChangeStop("DRAFT_STORE_NOT_CONFIGURED")
    review = dict(approved_revision=manifest["reviewed_revision"], approval_scope=manifest["approval_scope"],
                  requested_targets=requested_targets)
    store = DraftStore(Path(store_path))
    try:
        bound = store.inspect_execution_binding(manifest["request_id"], manifest["preview_sha256"],
                                                manifest["approval_sha256"], allow_revoked=recovery, **review)
    finally:
        store.close()
    guard_type = BoundRecoveryAuthorization if recovery else BoundExecutionAuthorization
    guard = guard_type(Path(store_path), manifest["request_id"], manifest["preview_sha256"],
                       manifest["approval_sha256"], **review)
    if guard(bound["manifest"], None) is not True:
        raise ChangeStop("RECOVERY_AUTHORIZATION_DENIED" if recovery else "EXECUTION_AUTHORIZATION_DENIED")
    return bound, review, guard

def require_requested_targets(manifest: dict[str, Any],
                              requested_targets: list[dict[str, Any]] | None) -> None:
    """Bind the independent user-confirmed targets before any provider/ledger IO.

    Never use the previous manifest as the request selector: the caller must
    supply the resource identities resolved from the current request.
    This is one generic guard for every plan, workout, note, PDF and Library.
    """
    from scripts.ironman_jobs.ironman_operation_contracts import (
        TargetBindingError, require_target_binding,
    )
    try:
        require_target_binding(manifest, requested_targets)
    except TargetBindingError as exc:
        raise ChangeStop(str(exc)) from exc


@task(name="validate-one-ironman-changeset", retries=0, persist_result=False,
      log_prints=False)
def validate_change_request(manifest: dict[str, Any]) -> str:
    return validate_manifest(manifest)


@task(name="preview-one-ironman-changeset", retries=0, persist_result=False,
      log_prints=False)
def preview_change_request(manifest: dict[str, Any],
                           ledger_path: str,
                           read_transport: str = "local") -> dict[str, Any]:
    path = Path(ledger_path)
    if not path.is_absolute() or path.is_symlink():
        raise ChangeStop("LEDGER_PATH_NOT_ABSOLUTE_OR_SYMLINK")
    if not path.parent.is_dir():
        raise ChangeStop("LEDGER_PARENT_NOT_READY")
    # Read the actual provider object via an allowlisted resource adapter.
    # All adapters are READ-ONLY; there is no provider mutation here.
    # Preview is read-only and must not reserve the durable execution identity.
    # Each preview gets an isolated SQLite ledger; the persistent request store
    # remains the sole source of request identity across chats.
    ledger = Ledger(Path(":memory:"))
    try:
        result = run_changeset(
            manifest, create_read_registry(read_transport), ledger, execute=False,
        )
    finally:
        ledger.close()
    result["provider_writes"] = 0
    result["publication_enabled"] = False
    result["source"] = "trainingpeaks_live_read_only"
    return result


@flow(name="ironman-unified-changeset-v1", retries=0,
      log_prints=False, persist_result=False)
def unified_changeset_flow(
    manifest: dict[str, Any],
    ledger_path: str | None = None,
    *,
    mode: str = "preview",
    read_transport: str | None = None,
    requested_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from prefect.context import get_run_context
    try:
        deployed = getattr(getattr(get_run_context(), "flow_run", None), "deployment_id", None) is not None
    except RuntimeError:
        deployed = False  # Existing host-local .fn callers; remote runs have SDK context.
    if deployed or os.environ.get("IRONMAN_OPERATOR_WORKER_CONFIG") or ledger_path is None:
        if ledger_path is not None or read_transport is not None:
            raise PermissionError("WORKER_PRIVILEGED_PARAMETERS_FORBIDDEN")
        from scripts.ironman_jobs.ironman_worker_runtime import worker_request, publish_worker_receipt
        command = dict(mode=mode, manifest=manifest, requested_targets=requested_targets)
        with worker_request(command, flow_source=__file__) as runtime:
            result = _run_unified_request(manifest, runtime.ledger_path, mode=mode,
                read_transport=runtime.read_transport, requested_targets=requested_targets)
            publish_worker_receipt(command, result)
            return result
    return _run_unified_request(manifest, ledger_path, mode=mode,
        read_transport=read_transport or "local", requested_targets=requested_targets)


def _run_unified_request(manifest, ledger_path, *, mode, read_transport, requested_targets):
    """One generic flow: any plan/library resource type and any target ID.

    The current deployment stays preview-only. Bound execution requires host
    composition and per-capability gates; mode=publish remains denied.
    """
    # One shared flow now accepts an operation draft from any authorized chat.
    # Control actions persist decisions only after independent authorization.
    # No control action opens a provider or executes a changeset.
    from tp_mcp.operator_runtime import ADVISORY_MODE, current_bindings, valid_advisory_manifest
    runtime = current_bindings()
    if mode == "publish":
        raise ChangeStop("PUBLISHING_NOT_YET_ENABLED_FOR_UNIFIED_FLOW")
    if runtime is not None and runtime.on_flow_start is not None:
        runtime.on_flow_start(mode, json.loads(json.dumps(manifest)))
    if mode == ADVISORY_MODE:
        if not valid_advisory_manifest(manifest, requested_targets):
            raise ChangeStop("ADVISORY_INPUT_SHAPE")
        if runtime is None or not runtime.advisory_enabled or runtime.run_advisory is None:
            raise ChangeStop("ADVISORY_RUNTIME_NOT_CONFIGURED")
        from scripts.ironman_jobs.ironman_advisory_operator import validate_advisory_result

        result = runtime.run_advisory(manifest)
        validate_advisory_result(manifest, result)
        return {**result, "request_state": result["state"], "publication_enabled": False,
                "provider_readback_verified": False}
    if mode == "execute_bound":
        fields = {"schema", "request_id", "preview_sha256", "approval_sha256",
                  "reviewed_revision", "approval_scope"}
        if type(manifest) is not dict or set(manifest) != fields or manifest.get("schema") != "IRONMAN_REVIEW_INPUT_V1":
            raise ChangeStop("REVIEW_INPUT_SHAPE")
        if runtime is None or Path(ledger_path) != Path(runtime.ledger_path):
            raise ChangeStop("EXECUTION_RUNTIME_NOT_CONFIGURED")
        bound, review, guard = checked_execution_binding(manifest, requested_targets)
        adapters = runtime.execution_adapters(bound["manifest"])
        ledger = Ledger(Path(runtime.ledger_path), create=False)
        try:
            result = run_changeset(bound["manifest"], adapters, ledger, execute=True,
                                   reviewed_revision=review["approved_revision"],
                                   approval_scope=review["approval_scope"], authorize_execution=guard)
            return {**result, "mode": mode, "publication_enabled": False}
        finally:
            ledger.close()
    if mode == "recover_worker":
        from scripts.ironman_jobs.ironman_unified_changeset_engine import recover_execution_worker
        fields = {"schema", "request_id", "preview_sha256", "approval_sha256",
                  "reviewed_revision", "approval_scope", "worker_owner"}
        if type(manifest) is not dict or set(manifest) != fields or manifest.get("schema") != "IRONMAN_RECOVERY_INPUT_V1":
            raise ChangeStop("RECOVERY_INPUT_SHAPE")
        store_path = os.environ.get("IRONMAN_OPERATION_DRAFT_STORE")
        canonical_ledger = os.environ.get("IRONMAN_OPERATION_EXECUTION_LEDGER")
        if not store_path or not canonical_ledger or not Path(canonical_ledger).is_absolute():
            raise ChangeStop("RECOVERY_RUNTIME_NOT_CONFIGURED")
        if Path(ledger_path).resolve() != Path(canonical_ledger).resolve():
            raise ChangeStop("RECOVERY_LEDGER_MISMATCH")
        if read_transport not in {"local", "private_bridge"}:
            raise ChangeStop("UNIFIED_UNSUPPORTED_READ_TRANSPORT")
        bound, _, guard = checked_execution_binding(manifest, requested_targets, recovery=True)
        ledger = Ledger(Path(canonical_ledger), create=False)
        try:
            return recover_execution_worker(bound["manifest"], create_read_registry(read_transport), ledger,
                                            expected_owner=manifest["worker_owner"], authorize_recovery=guard)
        finally:
            ledger.close()
    if mode in {"approve_preview", "revoke_approval", "bind_execution"}:
        # The caller supplies selectors, never its own authority or principal.
        fields = {"schema", "request_id", "preview_sha256", "reviewed_revision", "approval_scope"}
        if mode != "approve_preview":
            fields.add("approval_sha256")
        if type(manifest) is not dict or set(manifest) != fields or manifest.get("schema") != "IRONMAN_REVIEW_INPUT_V1":
            raise ChangeStop("REVIEW_INPUT_SHAPE")
        store_path = os.environ.get("IRONMAN_OPERATION_DRAFT_STORE")
        if not store_path:
            raise ChangeStop("DRAFT_STORE_NOT_CONFIGURED")
        store = DraftStore(Path(store_path))
        try:
            snapshot = store.get_preview(manifest["request_id"], manifest["preview_sha256"])
            if snapshot is None:
                raise ChangeStop("PREVIEW_VERSION_NOT_FOUND")
            require_requested_targets(snapshot["manifest"], requested_targets)
            # A deep copy prevents an authorizer accidentally mutating the
            # persisted selectors subsequently used by the store.
            command = json.loads(json.dumps({
                "action": mode, "review": manifest,
                "manifest": snapshot["manifest"],
                "requested_targets": requested_targets,
            }))
            try:
                result = get_review_authorizer().run_control(command, store)
            except PermissionError as exc:
                raise ChangeStop("REVIEW_AUTHORIZATION_DENIED") from exc
            # Even an approved binding is only a reservation. Do not open the
            # execution ledger, install adapters or expose an executable mode.
            return {**result, "mode": mode, "publication_enabled": False, "provider_writes": 0}
        finally:
            store.close()
    if mode == "prepare":
        if type(manifest) is not dict or set(manifest) not in (
            {"schema", "items"}, {"schema", "items", "request_key"}
        ) or manifest.get("schema") != "IRONMAN_OPERATION_INPUT_V1":
            raise ChangeStop("OPERATION_INPUT_SHAPE")
        store_path = os.environ.get("IRONMAN_OPERATION_DRAFT_STORE")
        if not store_path:
            raise ChangeStop("DRAFT_STORE_NOT_CONFIGURED")
        draft = prepare_draft(
            manifest["items"], request_key=manifest.get("request_key"),
        )
        store = DraftStore(Path(store_path))
        try:
            receipt = store.store(draft)
        finally:
            store.close()
        return {
            **receipt, "adapter_readiness": {
                item["id"]: item["adapter_readiness"] for item in draft["items"]
            },
            "publication_enabled": False, "source": "request_draft_local_only",
        }
    if mode == "resume_preview":
        # Read one immutable preview from the existing request store.
        # The current request must supply the exact targets independently:
        # a previous chat's manifest is never accepted as the selector.
        if type(manifest) is not dict or set(manifest) != {
            "schema", "request_id", "preview_sha256",
        } or manifest.get("schema") != "IRONMAN_PREVIEW_RESUME_INPUT_V1":
            raise ChangeStop("PREVIEW_RESUME_INPUT_SHAPE")
        store_path = os.environ.get("IRONMAN_OPERATION_DRAFT_STORE")
        if not store_path:
            raise ChangeStop("DRAFT_STORE_NOT_CONFIGURED")
        store = DraftStore(Path(store_path))
        try:
            original = store.get(manifest["request_id"])
            if original is None:
                raise ChangeStop("DRAFT_REQUEST_NOT_FOUND")
            snapshot = store.get_preview(
                original["request_id"], manifest["preview_sha256"],
            )
        finally:
            store.close()
        if snapshot is None:
            raise ChangeStop("PREVIEW_VERSION_NOT_FOUND")
        saved_manifest = snapshot["manifest"]
        validate_change_request(saved_manifest)
        require_requested_targets(saved_manifest, requested_targets)
        receipt = snapshot["receipt"]
        return {
            "schema": "IRONMAN_PREVIEW_RESUME_RESULT_V1",
            "request_id": original["request_id"],
            "preview_sha256": snapshot["preview_sha256"],
            "manifest_sha256": receipt["manifest_sha256"],
            "mode": "resume_preview",
            "request_state": "PREVIEW_ONLY",
            "results": receipt["results"],
            "source": "stored_read_only_preview",
            "provider_writes": 0,
            "publication_enabled": False,
        }
    if mode == "preview_draft":
        # A stored operation request is NOT an authorization. Re-read it from
        # the private request store, verify its content hash and bind a second,
        # independent current-request target list before any provider I/O.
        if read_transport not in {"local", "private_bridge"}:
            raise ChangeStop("UNIFIED_UNSUPPORTED_READ_TRANSPORT")
        if type(manifest) is not dict or set(manifest) != {
            "schema", "request_id", "after_images", "pinned_revision"
        } or manifest.get("schema") != "IRONMAN_DRAFT_PREVIEW_INPUT_V1":
            raise ChangeStop("DRAFT_PREVIEW_INPUT_SHAPE")
        store_path = os.environ.get("IRONMAN_OPERATION_DRAFT_STORE")
        if not store_path:
            raise ChangeStop("DRAFT_STORE_NOT_CONFIGURED")
        store = DraftStore(Path(store_path))
        try:
            draft = store.get(manifest["request_id"])
        finally:
            store.close()
        if draft is None:
            raise ChangeStop("DRAFT_REQUEST_NOT_FOUND")
        compiled = compile_preview_changeset(
            draft, manifest["after_images"],
            pinned_revision=manifest["pinned_revision"],
        )
        preview_manifest = compiled["manifest"]
        validate_change_request(preview_manifest)
        require_requested_targets(preview_manifest, requested_targets)
        result = preview_change_request(preview_manifest, ledger_path, read_transport)
        result["request_id"] = draft["request_id"]
        result["approval_scope"] = preview_manifest["approval_scope"]
        result["publication_enabled"] = False
        result["provider_writes"] = 0
        # A passing provider-read preview is durable across chat restarts.
        # This is a separate immutable snapshot, not an execution receipt or
        # implicit approval. A failed preflight is returned but not promoted.
        if all(row.get("state") in ("PREFLIGHT_PASS", "DONE_VERIFIED")
               for row in result.get("results", [])):
            store = DraftStore(Path(store_path))
            try:
                preview_receipt = store.store_preview(preview_manifest, result)
            finally:
                store.close()
            result["preview_sha256"] = preview_receipt["preview_sha256"]
            result["preview_reused"] = preview_receipt["reused"]
            result["preview_persisted"] = True
        else:
            result["preview_persisted"] = False
        return result
    if mode != "preview":
        raise ChangeStop("PUBLISHING_NOT_YET_ENABLED_FOR_UNIFIED_FLOW")
    if read_transport not in {"local", "private_bridge"}:
        raise ChangeStop("UNIFIED_UNSUPPORTED_READ_TRANSPORT")
    validate_change_request(manifest)
    require_requested_targets(manifest, requested_targets)
    return preview_change_request(manifest, ledger_path, read_transport)


def compose_operator_runtime(**host_dependencies):
    """One host composition root; no Prefect dependency in MCP catalog startup.

    Only trusted host code calls this. Tool/flow parameters cannot install
    dependencies, identities or callbacks. The production host is not wired yet.
    """
    from tp_mcp.operator_runtime import OperatorBindings
    return OperatorBindings(invoke_flow=unified_changeset_flow, **host_dependencies)


def load_manifest(path: Path) -> dict[str, Any]:
    """Offline source parser. No arbitrary URL, Python code or shell commands."""
    if not path.is_file() or path.is_symlink():
        raise ChangeStop("MANIFEST_SOURCE_NOT_REGULAR_FILE")
    if path.stat().st_size > MAX_MANIFEST_BYTES:
        raise ChangeStop("MANIFEST_TOO_LARGE")
    data = json.loads(path.read_text(encoding="utf-8"))
    validate_manifest(data)
    return data
