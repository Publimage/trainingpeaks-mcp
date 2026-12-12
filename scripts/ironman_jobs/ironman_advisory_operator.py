"""Synthetic-only Manager advisory port on the existing authenticated flow.

Only trusted host code provisions a fixture. The command carries opaque selectors,
never a prompt, an endpoint, a claimed principal, tools, or execution authority.
The worker's already verified signed principal determines the durable namespace.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from scripts.ironman_jobs.ironman_advisory_journal import (
    CODES, MODEL_REF, AdvisoryInferenceJournal, create_advisory_task,
)
from scripts.ironman_jobs.ironman_authorization import Principal, require
from scripts.ironman_jobs.ironman_capability_catalog import prepare_catalog_manager_request
from scripts.ironman_jobs.ironman_dynamic_request_store import DraftStore, TOKEN, canonical
from scripts.ironman_jobs.ironman_model_inference import (
    InferenceAdapter, InferenceRequest, LocalOllamaAdapter, _canonical, prepare_agent_request,
)
from tp_mcp.operator_runtime import valid_advisory_manifest


def owned_request_id(issuer: str, subject: str, request_key: str) -> str:
    """Stable across sessions and token rotation, not across human principals."""
    require(all(type(s) is str and 0 < len(s) <= 256 for s in (issuer, subject)),
            "ADVISORY_OWNER_INVALID")
    require(type(request_key) is str and TOKEN.fullmatch(request_key) is not None,
            "ADVISORY_REQUEST_KEY_INVALID")
    return "advisory-" + hashlib.sha256(_canonical([
        "IRONMAN_ADVISORY_OWNER_V1", issuer, subject, request_key,
    ])).hexdigest()


def prepare_owned_fixture(
    store: DraftStore, *, data_dir: Path, issuer: str, subject: str,
    request_key: str, context: dict[str, Any], agent_ref: str = "manager@1",
) -> dict[str, Any]:
    """Trusted offline host provisioning, NOT an MCP mode or free-text ingress.

    The host must independently establish that context is entirely synthetic.
    No remote caller may set a classification, supply context or grant ownership.
    """
    request_id = owned_request_id(issuer, subject, request_key)
    request = prepare_agent_request(
        data_dir=data_dir, request_id=request_id, agent_ref=agent_ref,
        classification="SYNTHETIC", context=context,
    )
    return _store_owned_request(store, request_key=request_key, request=request)


def _store_owned_request(
    store: DraftStore, *, request_key: str, request: InferenceRequest,
) -> dict[str, Any]:
    receipt = AdvisoryInferenceJournal(store).prepare(request)
    return {
        "schema": "IRONMAN_ADVISORY_RESUME_V1", "request_key": request_key,
        "request_id": request.request_id, "request_sha256": receipt["request_sha256"],
    }


def prepare_owned_catalog_fixture(
    store: DraftStore, *, data_dir: Path, issuer: str, subject: str,
    request_key: str, project: str, scope_ref: str, catalog: dict[str, Any],
    request_text: str, query: str, now: int, intent_bindings: list[dict[str, Any]] | None = None,
    agent_ref: str = "manager@3",
) -> dict[str, Any]:
    """Trusted host only: freeze a synthetic catalog lookup in the existing journal.

    The caller independently establishes identity and classification. This is
    not a remote input format or a grant. Real connector metadata remains
    excluded from inference. An exact replay keeps the original selector;
    a changed search result needs a newly reviewed request key.
    """
    request_id = owned_request_id(issuer, subject, request_key)
    require(
        type(catalog) is dict and catalog.get("classification") == "SYNTHETIC"
        and catalog.get("principal") == canonical([issuer, subject])
        and catalog.get("project") == project and catalog.get("scope_ref") == scope_ref,
        "ADVISORY_CATALOG_SCOPE_INVALID",
    )
    request = prepare_catalog_manager_request(
        data_dir=data_dir, request_id=request_id, request_text=request_text, catalog=catalog,
        now=now, query=query, intent_bindings=intent_bindings, agent_ref=agent_ref,
    )
    return _store_owned_request(store, request_key=request_key, request=request)


def validate_advisory_result(manifest: dict, result: dict, *, published: bool = False) -> None:
    """Advisory receipts are never a provider success/approval/readback."""
    require(valid_advisory_manifest(manifest, []), "ADVISORY_INPUT_SHAPE")
    fields = {"schema", "request_id", "request_sha256", "attempt", "model_ref", "state",
              "code", "proposal", "execution_authorized", "provider_writes", "reused"}
    if published:
        fields |= {"request_state", "publication_enabled", "provider_readback_verified"}
    require(type(result) is dict and set(result) == fields
            and result["schema"] == "IRONMAN_ADVISORY_RECEIPT_V1"
            and result["request_id"] == manifest["request_id"]
            and result["request_sha256"] == manifest["request_sha256"]
            and result["execution_authorized"] is False
            and type(result["provider_writes"]) is int and result["provider_writes"] == 0
            and type(result["reused"]) is bool and type(result["attempt"]) is int
            and type(result["state"]) is str
            and result["state"] in (*CODES, "BUSY"),
            "ADVISORY_RECEIPT_BINDING_MISMATCH")
    state = result["state"]
    require(result["code"] == (CODES[state] if state != "BUSY" else "ADVISORY_WORKER_ACTIVE")
            and ((type(result["proposal"]) is dict) if state == "PROPOSAL_READY" else result["proposal"] is None)
            and ((result["attempt"] == 0 and result["model_ref"] is None and not result["reused"])
                 if state == "BUSY" else
                 (result["attempt"] > 0 and type(result["model_ref"]) is str
                  and MODEL_REF.fullmatch(result["model_ref"]) is not None)),
            "ADVISORY_RECEIPT_BINDING_MISMATCH")
    if published:
        require(result["request_state"] == state and result["provider_readback_verified"] is False
                and result["publication_enabled"] is False, "ADVISORY_RECEIPT_BINDING_MISMATCH")


def owned_advisory_runner(
    path: Path, *, principal: Principal, adapter: InferenceAdapter, model_ref: str,
):
    """Host-composed only, after signed-command and revocation admission."""
    require(isinstance(principal, Principal), "ADVISORY_SIGNED_PRINCIPAL_REQUIRED")
    require(type(model_ref) is str and MODEL_REF.fullmatch(model_ref) is not None,
            "ADVISORY_MODEL_REF_INVALID")

    def resume(manifest: dict) -> dict:
        require(valid_advisory_manifest(manifest, []), "ADVISORY_INPUT_SHAPE")
        expected = owned_request_id(principal.issuer, principal.subject, manifest["request_key"])
        # Before any request lookup or inference, bind to the verified principal.
        require(manifest["request_id"] == expected, "ADVISORY_REQUEST_UNAVAILABLE")
        task = create_advisory_task(
            draft_store_path=path, adapter=adapter, model_ref=model_ref,
            expected_request_sha256=manifest["request_sha256"],
        )
        result = task(expected)
        validate_advisory_result(manifest, result)
        return result

    return resume


def configured_advisory_runner(path: Path, *, principal: Principal, configuration: dict):
    """No client-selected adapter, model, credentials, or fallback."""
    require(type(configuration) is dict and set(configuration) == {"endpoint", "model", "timeout_seconds", "expected_model_sha256"}
            and type(configuration["endpoint"]) is str and type(configuration["model"]) is str
            and type(configuration["timeout_seconds"]) in (int, float)
            and type(configuration["expected_model_sha256"]) is str,
            "ADVISORY_WORKER_CONFIGURATION_INVALID")
    adapter = LocalOllamaAdapter(**configuration)
    return owned_advisory_runner(path, principal=principal, adapter=adapter, model_ref=adapter.model_ref)
