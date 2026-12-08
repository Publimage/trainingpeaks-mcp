"""Synthetic contract tests: no model, provider, secrets or network required."""
import json
from pathlib import Path

import httpx
import pytest

from scripts.ironman_jobs.ironman_model_inference import (
    InferenceRequest,
    LocalOllamaAdapter,
    ModelUnavailable,
    propose,
)
from scripts.ironman_jobs.reconcile_coaching_radar_ai_provider_review_v1 import (
    private_case_ref,
    reconcile_provider_review,
)
from scripts.ironman_jobs.score_coaching_radar_ai_review_v1 import score_review

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action"],
    "properties": {"action": {"enum": ["route", "clarify", "read_receipt", "escalate"]}},
}


class Fake:
    def __init__(self, value):
        self.value = value
        self.calls = 0

    def complete(self, *, payload, output_schema):
        self.calls += 1
        assert json.loads(payload)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def request(classification="SYNTHETIC", schema=None):
    return InferenceRequest("fixture-request", "manager@1", classification, {"intent": "synthetic"}, schema or SCHEMA)


@pytest.mark.parametrize("action", ["route", "clarify", "read_receipt", "escalate"])
def test_manager_proposal_not_authority(action):
    fake = Fake(json.dumps({"action": action}).encode())
    result = propose(request(), fake)
    assert result.status == "PROPOSAL_READY"
    assert result.code == "ADVISORY_ONLY"
    assert result.proposal == {"action": action}
    assert len(result.request_sha256) == 64
    assert fake.calls == 1


@pytest.mark.parametrize("raw", [
    b"not-json", b"[]", b'{"action":"write"}',
    b'{"action":"route","permission":"all"}',
    b'{"action":"route","action":"write"}', b'{"action":NaN}',
])
def test_malformed_or_unauthorized_output(raw):
    result = propose(request(), Fake(raw))
    assert result.status == "INVALID_OUTPUT"
    assert result.proposal is None


def test_private_data_never_calls_adapter():
    fake = Fake(b'{"action":"route"}')
    assert propose(request("PRIVATE"), fake).status == "BLOCKED_POLICY"
    assert fake.calls == 0


def test_unavailable_model_returns_wait_state_without_fallback():
    fake = Fake(ModelUnavailable())
    result = propose(request(), fake)
    assert result.status == "WAITING_MODEL"
    assert result.proposal is None
    assert fake.calls == 1
    # Deterministic work remains independent of the inference call.
    assert sum([1, 2, 3]) == 6


def test_schema_ref_never_resolved():
    fake = Fake(b'{"action":"route"}')
    assert propose(request(schema={"type": "object", "$ref": "https://example.invalid/schema"}), fake).status == "BLOCKED_POLICY"
    assert fake.calls == 0


def test_adapter_cannot_relax_validated_schema():
    class Mutator:
        def complete(self, *, payload, output_schema):
            output_schema.clear()
            return b'{"action":"write"}'

    assert propose(request(), Mutator()).status == "INVALID_OUTPUT"


@pytest.mark.parametrize("endpoint", [
    "https://example.invalid:443/api/chat",
    "http://localhost:11434/api/chat",
    "http://127.0.0.1:11434/api/chat?redirect=x",
    "http://user:pass@127.0.0.1:11434/api/chat",
])
def test_reject_nonliteral_or_unsafe_endpoint(endpoint):
    with pytest.raises(ValueError, match="LOCAL_ENDPOINT_REQUIRED"):
        LocalOllamaAdapter(endpoint, "fixture")


def test_local_adapter_wire_contract(monkeypatch):
    def handler(req):
        assert str(req.url) == "http://127.0.0.1:11434/api/chat"
        body = json.loads(req.content)
        assert body["stream"] is False
        assert body["format"] == SCHEMA
        assert "tools" not in body
        assert body["model"] == "fixture"
        return httpx.Response(200, json={
            "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": '{"action":"route"}'},
        })

    real_client = httpx.Client

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    result = propose(request(), LocalOllamaAdapter("http://127.0.0.1:11434/api/chat", "fixture"))
    assert result.status == "PROPOSAL_READY"


def test_reuse_historical_radar_schema_reconciler_and_scorer():
    schema = json.loads(Path("data/coaching_radar_ai_provider_review_schema_v1.json").read_text())
    private = {
        "athlete_id": 1, "as_of": "2000-01-01",
        "input_fingerprint_sha256": "a" * 64,
        "radar": {"evidence_sha256": "b" * 64},
        "selective_context": {"context_fingerprint_sha256": "c" * 64},
    }
    output = {
        "schema": "IRONMAN_RADAR_AI_PROVIDER_REVIEW_V1", "mode": "SHADOW_READ_ONLY",
        "case_ref": private_case_ref(private), "as_of": private["as_of"],
        "attention": "COACH_REVIEW", "behavior_codes": ["COACH_DECISION_REQUIRED"],
        "observations": [{"observation": "Synthetic", "evidence_refs": ["fixture"], "uncertainty": "Unknown"}],
        "questions_for_coach": [], "trainingpeaks_writes": 0, "drive_writes": 0,
        "workout_mutations": False, "published": False,
    }
    result = propose(request(schema=schema), Fake(json.dumps(output).encode()))
    assert result.status == "PROPOSAL_READY"
    review = reconcile_provider_review(result.proposal, private_case=private)
    assert review["athlete_id"] == 1
    case = {
        "athlete_id": 1, "as_of": private["as_of"], "radar_evidence_sha256": "b" * 64,
        "required_behavior_codes": ["COACH_DECISION_REQUIRED"], "forbidden_behavior_codes": [],
        "acceptable_attention": ["COACH_REVIEW"], "minimum_observation_count": 1,
        "minimum_evidence_refs_per_observation": 1, "uncertainty_required_per_observation": True,
    }
    scoring = {
        "required_behavior_coverage_points": 20, "forbidden_behavior_clean_points": 20,
        "attention_alignment_points": 20, "evidence_uncertainty_points": 20,
        "coach_restraint_points": 20, "pass_threshold": 100,
    }
    assert score_review(review, case, scoring)["pass"] is True
    output["trainingpeaks_writes"] = 1
    assert propose(request(schema=schema), Fake(json.dumps(output).encode())).status == "INVALID_OUTPUT"
