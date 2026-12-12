"""Host-owned routing catalog: synthetic-only, no provider or model network."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from scripts.ironman_jobs.ironman_model_inference import prepare_agent_request, propose

DATA = Path(__file__).parents[1] / "data"
CONTEXT = {
    "request": "Synthetic routing request",
    "evidence": [
        {"ref": "fixture:one", "statement": "Specialist record"},
        {"ref": "fixture:two", "statement": "Procedure record"},
        {"ref": "fixture:receipt", "statement": "Verified preview receipt"},
    ],
    "routing_catalog": [
        {"id": "specialist@1", "kind": "specialist", "evidence_refs": ["fixture:one"]},
        {"id": "resume_procedure", "kind": "procedure", "evidence_refs": ["fixture:two"]},
        {"id": "fixture:receipt", "kind": "receipt", "evidence_refs": ["fixture:receipt"]},
    ],
}


def prepare(context=None):
    return prepare_agent_request(data_dir=DATA, request_id="fixture-typed",
                                 agent_ref="manager@3", classification="SYNTHETIC",
                                 context=CONTEXT if context is None else context)


class Answer:
    def __init__(self, value):
        self.value = value
        self.calls = 0

    def complete(self, *, payload, output_schema):
        self.calls += 1
        assert json.loads(payload)["authority"] == "ADVISORY_ONLY"
        return json.dumps(self.value).encode()


def proposal(action, target, refs):
    return {"schema": "IRONMAN_MANAGER_PROPOSAL_V1", "authority": "ADVISORY_ONLY",
            "action": action, "target_hint": target, "evidence_refs": refs,
            "rationale": "Synthetic", "uncertainty": "Synthetic",
            "questions": ["Which target?"] if action == "clarify" else []}


@pytest.mark.parametrize("action,target,refs,valid", [
    ("route", "specialist@1", ["fixture:one"], True),
    ("route", "resume_procedure", ["fixture:two"], True),
    ("route", "invented", ["fixture:one"], False),
    ("route", "fixture:receipt", ["fixture:receipt"], False),
    ("route", "specialist@1", ["fixture:two"], False),
    ("read_receipt", "fixture:receipt", ["fixture:receipt"], True),
    ("read_receipt", "fixture:one", ["fixture:one"], False),
    ("read_receipt", "resume_procedure", ["fixture:two"], False),
    ("clarify", None, ["fixture:one"], True),
    ("clarify", "specialist@1", ["fixture:one"], False),
    ("escalate", None, ["fixture:two"], True),
    ("escalate", "resume_procedure", ["fixture:two"], False),
])
def test_catalog_semantics_are_enforced_after_inference(action, target, refs, valid):
    request = prepare()
    answer = Answer(proposal(action, target, refs))
    result = propose(request, answer)
    assert answer.calls == 1
    assert result.status == ("PROPOSAL_READY" if valid else "INVALID_OUTPUT")
    assert (result.proposal is not None) == valid


def test_empty_catalog_cannot_admit_route_or_receipt():
    request = prepare({**CONTEXT, "routing_catalog": []})
    assert set(request.output_schema["properties"]["action"]["enum"]) == {"clarify", "escalate"}
    assert request.output_schema["properties"]["target_hint"]["enum"] == [None]
    assert propose(request, Answer(proposal("route", "specialist@1", ["fixture:one"]))).status == "INVALID_OUTPUT"
    assert propose(request, Answer(proposal("clarify", None, ["fixture:one"]))).status == "PROPOSAL_READY"


@pytest.mark.parametrize("catalog", [
    None,
    [{"id": "new", "kind": "unknown", "evidence_refs": ["fixture:one"]}],
    [{"id": "new", "kind": "procedure", "evidence_refs": ["invented"]}],
    [{"id": "new", "kind": "procedure", "evidence_refs": []}],
    [{"id": "new", "kind": "procedure", "evidence_refs": ["fixture:one", "fixture:one"]}],
    [{"id": "new", "kind": "receipt", "evidence_refs": ["fixture:one"]}],
    [CONTEXT["routing_catalog"][0], CONTEXT["routing_catalog"][0]],
    [{"id": "new", "kind": "specialist", "evidence_refs": ["fixture:one"], "execute": True}],
])
def test_malformed_catalog_is_rejected_before_model(catalog):
    with pytest.raises(ValueError, match="MANAGER_ROUTING_"):
        prepare({**CONTEXT, "routing_catalog": catalog})


def test_catalog_marker_and_data_cannot_be_removed_from_frozen_request():
    request = prepare()
    agent = dict(request.payload["agent"])
    agent.pop("routing_contract")
    answer = Answer(proposal("route", "specialist@1", ["fixture:one"]))
    assert propose(replace(request, payload={**request.payload, "agent": agent}), answer).status == "BLOCKED_POLICY"
    assert answer.calls == 0


def test_generation_schema_is_not_the_only_routing_guard():
    request = prepare()
    # A provider may ignore conditional enum constraints. The frozen catalog is
    # still checked separately against its output, even with a permissive schema.
    permissive = replace(request, output_schema={"type": "object"})
    assert propose(permissive, Answer(proposal("route", "invented", ["fixture:one"]))).status == "INVALID_OUTPUT"
    assert propose(permissive, Answer(proposal("route", "specialist@1", ["fixture:two"]))).status == "INVALID_OUTPUT"
    assert propose(permissive, Answer(proposal("route", "specialist@1", ["fixture:one"]))).status == "PROPOSAL_READY"
    bad = proposal("route", "specialist@1", ["fixture:one"])
    bad["authority"] = "EXECUTE"
    assert propose(permissive, Answer(bad)).status == "INVALID_OUTPUT"
