"""Read-only local inventory, exact model pin, and grounded proposal regressions."""
import json
from pathlib import Path

import httpx
import pytest

from scripts.ironman_jobs.ironman_model_inference import (
    LocalOllamaAdapter, freeze_request, prepare_agent_request, propose,
)
from test_ironman_model_inference import Fake, request

ENDPOINT = "http://127.0.0.1:11434/api/chat"
PIN = "a" * 64


def install_daemon(monkeypatch, fault=None):
    calls = []
    tag_reads = 0

    def handle(req):
        nonlocal tag_reads
        calls.append((req.method, req.url.path))
        assert req.url.host == "127.0.0.1"
        if req.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.0.0-fixture"})
        if req.url.path == "/api/tags":
            tag_reads += 1
            row = {"name": "fixture:latest", "model": "fixture:latest", "digest": PIN, "size": 123}
            if fault == "missing":
                return httpx.Response(200, json={"models": []})
            if fault == "wrong-pin" or (fault == "drift" and tag_reads > 1):
                row["digest"] = "b" * 64
            if fault == "remote":
                row["remote_host"] = "https://example.invalid"
            if fault == "duplicate":
                return httpx.Response(200, json={"models": [row, row]})
            return httpx.Response(200, json={"models": [row]})
        assert req.method == "POST" and req.url.path == "/api/chat"
        return httpx.Response(200, json={"model": "other" if fault == "wrong-response" else "fixture:latest",
            "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": '{"action":"route"}'}})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    return calls


def test_preflight_has_no_inference_and_requires_exact_pin_to_propose(monkeypatch):
    calls = install_daemon(monkeypatch)
    adapter = LocalOllamaAdapter(ENDPOINT, "fixture")
    assert adapter.inspect() == {"model": "fixture:latest", "model_sha256": PIN, "installed_bytes": 123,
                                 "daemon_version": "0.0.0-fixture", "inventory_only": True,
                                 "egress_verified": False}
    assert calls == [("GET", "/api/version"), ("GET", "/api/tags")]
    assert propose(request(), adapter).status == "BLOCKED_POLICY"
    assert len(calls) == 2


@pytest.mark.parametrize("fault,status,posts", [
    ("missing", "WAITING_MODEL", 0), ("wrong-pin", "BLOCKED_POLICY", 0),
    ("remote", "BLOCKED_POLICY", 0), ("duplicate", "BLOCKED_POLICY", 0),
    ("drift", "BLOCKED_POLICY", 1), ("wrong-response", "INVALID_OUTPUT", 1),
    (None, "PROPOSAL_READY", 1),
])
def test_local_identity_and_drift_before_publishing_proposal(monkeypatch, fault, status, posts):
    calls = install_daemon(monkeypatch, fault)
    adapter = LocalOllamaAdapter(ENDPOINT, "fixture", expected_model_sha256=PIN)
    assert adapter.model_ref == "ollama:sha256:" + PIN
    result = propose(request(), adapter)
    assert result.status == status
    assert (result.proposal is not None) == (status == "PROPOSAL_READY")
    assert calls.count(("POST", "/api/chat")) == posts


@pytest.mark.parametrize("refs,target,expected", [
    (["receipt"], "receipt", "PROPOSAL_READY"), (["invented"], "receipt", "INVALID_OUTPUT"),
    (["receipt", "receipt"], "receipt", "INVALID_OUTPUT"),
    (["receipt"], "other", "INVALID_OUTPUT"), ([], "receipt", "INVALID_OUTPUT"),
])
def test_manager_receipt_hint_and_evidence_refs_bound_to_supplied_context(refs, target, expected):
    req = prepare_agent_request(data_dir=Path("data"), request_id="fixture-evidence", agent_ref="manager@1",
        classification="SYNTHETIC", context={"request": "Read the fixture",
        "evidence": [{"ref": "receipt", "statement": "Synthetic receipt only"}]})
    answer = {"schema": "IRONMAN_MANAGER_PROPOSAL_V1", "authority": "ADVISORY_ONLY",
              "action": "read_receipt", "target_hint": target, "evidence_refs": refs,
              "rationale": "Synthetic", "uncertainty": "Unknown", "questions": []}
    assert propose(req, Fake(json.dumps(answer).encode())).status == expected


def test_malformed_evidence_stops_before_adapter():
    req = prepare_agent_request(data_dir=Path("data"), request_id="fixture-evidence", agent_ref="manager@1",
        classification="SYNTHETIC", context={"request": "Read the fixture", "evidence": [{"ref": "x"}]})
    with pytest.raises(ValueError, match="MANAGER_EVIDENCE_INVALID"):
        freeze_request(req)
    adapter = Fake(b'{}')
    assert propose(req, adapter).status == "BLOCKED_POLICY"
    assert adapter.calls == 0


@pytest.mark.parametrize("agent_ref", ["manager@1", "manager@2"])
def test_registry_agent_identity_mismatch_blocks_before_inference(agent_ref):
    from dataclasses import replace
    from scripts.ironman_jobs.ironman_model_inference import prepare_agent_request, propose

    req = prepare_agent_request(data_dir=Path("data"), request_id="fixture-agent-binding",
                                agent_ref=agent_ref, classification="SYNTHETIC",
                                context={"request": "fixture", "evidence": []})
    wrong = replace(req, payload={**req.payload, "agent": {**req.payload["agent"], "agent_ref": "other@1"}})

    class MustNotCall:
        def complete(self, **kwargs):
            raise AssertionError("invalid binding reached model")

    assert propose(wrong, MustNotCall()).status == "BLOCKED_POLICY"
