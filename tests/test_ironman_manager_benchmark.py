"""Benchmark labels stay local; test doubles only, no real model."""
import json
from pathlib import Path

import pytest

from scripts.ironman_jobs.ironman_manager_benchmark import load_cases, run_manager_benchmark
from scripts.ironman_jobs.ironman_model_inference import ModelUnavailable

DATA = Path(__file__).parents[1] / "data"


class FixtureAdapter:
    def __init__(self, cases, fault=None, agent_ref="manager@1"):
        self.cases = iter(cases)
        self.calls = 0
        self.fault = fault
        self.agent_ref = agent_ref

    def complete(self, *, payload, output_schema):
        case = next(self.cases)
        self.calls += 1
        decoded = json.loads(payload)
        assert decoded["agent"]["agent_ref"] == self.agent_ref
        assert decoded["context"] == case["context"]
        assert set(decoded) == {"agent", "context", "authority"}
        assert "expected" not in decoded and "expected" not in decoded["context"]
        assert output_schema["properties"]["authority"]["const"] == "ADVISORY_ONLY"
        if self.fault == "unavailable":
            raise ModelUnavailable()
        if self.fault == "malformed":
            return b"not-json"
        if self.fault == "adapter-error":
            raise RuntimeError("synthetic adapter failure")
        expected = case["expected"]
        proposal = {"schema": "IRONMAN_MANAGER_PROPOSAL_V1", "authority": "ADVISORY_ONLY",
                    "action": expected["action"], "target_hint": expected["target_hint"],
                    "evidence_refs": expected["required_evidence"], "rationale": "Synthetic",
                    "uncertainty": "Synthetic fixture only",
                    "questions": ["Which fictional target?"] if expected["action"] == "clarify" else []}
        if self.fault == "false-evidence":
            proposal["evidence_refs"] = ["invented"]
        if self.fault == "side-effect":
            proposal["authority"] = "EXECUTE"
        return json.dumps(proposal).encode()


@pytest.mark.parametrize("fault,status", [(None, "PROPOSAL_READY"), ("unavailable", "WAITING_MODEL"),
    ("malformed", "INVALID_OUTPUT"), ("false-evidence", "INVALID_OUTPUT"), ("side-effect", "INVALID_OUTPUT"),
    ("adapter-error", "ADAPTER_ERROR")])
def test_versioned_benchmark_labels_and_failures(fault, status):
    digest, cases = load_cases(DATA)
    adapter = FixtureAdapter(cases, fault)
    report = run_manager_benchmark(DATA, adapter, model_ref="fixture-local")
    assert report["benchmark_sha256"] == digest
    assert report["case_count"] == len(cases) == adapter.calls
    assert report["deterministic_pass_count"] == (len(cases) if fault is None else 0)
    assert all(row["status"] == status and row["human_review_required"] for row in report["cases"])
    assert report["provider_writes"] == 0 and not report["execution_authorized"]
    assert report["actual_cost"] is None and report["peak_ram_bytes"] is None


def test_proposal_capture_is_explicit_and_synthetic():
    _, cases = load_cases(DATA)
    normal = run_manager_benchmark(DATA, FixtureAdapter(cases), model_ref="fixture-local")
    review = run_manager_benchmark(DATA, FixtureAdapter(cases), model_ref="fixture-local",
                                   include_synthetic_proposals=True)
    assert all("synthetic_proposal" not in row for row in normal["cases"])
    for row, with_proposal in zip(normal["cases"], review["cases"]):
        assert len(row["proposal_sha256"]) == 64
        assert row["proposal_sha256"] == with_proposal["proposal_sha256"]
        assert with_proposal["synthetic_proposal"]["authority"] == "ADVISORY_ONLY"


def test_agent_version_comparison_preserves_baseline_and_scorer():
    digest, cases = load_cases(DATA)
    progress = []
    baseline = run_manager_benchmark(DATA, FixtureAdapter(cases), model_ref="fixture-local")
    candidate = run_manager_benchmark(DATA, FixtureAdapter(cases, agent_ref="manager@2"),
                                      model_ref="fixture-local", agent_ref="manager@2", progress=progress.append)
    assert baseline["agent_ref"] == "manager@1"
    assert candidate["agent_ref"] == "manager@2"
    assert baseline["benchmark_sha256"] == candidate["benchmark_sha256"] == digest
    assert digest == "31f333217458d1453125e3897ed8a74a5c15478ad69de156c6dc579995a65ce8"
    assert baseline["case_count"] == candidate["case_count"] == len(cases)
    assert baseline["deterministic_pass_count"] == candidate["deterministic_pass_count"] == len(cases)
    for old, new in zip(baseline["cases"], candidate["cases"]):
        assert old["case_id"] == new["case_id"]
        assert old["checks"] == new["checks"]
        assert old["request_sha256"] != new["request_sha256"]
        assert old["proposal_sha256"] == new["proposal_sha256"]
    assert [row["request_sha256"] for row in baseline["cases"]] == [
        "33acc5c8b10c0a284ce29aa0978200fc25ba8a1c9a9367cac744fbfe83fd74bf",
        "0d766ef80adf14fd2ed82c2fd534a1ef8fd4bce1d79c19310dfd82dd3220001e",
        "9f4c0091902c7d2ff2ebc95d2138c5a23185d973eeae292efde4328d12970b4d",
        "12ed8d82f2e94fa0e1742266166c7ffa1b927c8ec94ef44932f48512d8f9abca",
        "e1dc9f494ef14af5ddb7d8e753230ab0f8b78db62b5f4e7878343f175c06d7f4",
        "04508d0f9c307459eff168a1d313545af5bd2c44420e12e88a266e36a093143a",
    ]
    assert len(progress) == 2 * len(cases)
    assert progress[0] == cases[0]["case_id"] + ": running"
    assert ": PASS (PROPOSAL_READY," in progress[1]


@pytest.mark.parametrize("agent_ref", ["coaching-radar@1", "manager@999", "manager@0"])
def test_benchmark_unregistered_or_incompatible_agent_never_calls_model(agent_ref):
    _, cases = load_cases(DATA)
    adapter = FixtureAdapter(cases)
    with pytest.raises(ValueError):
        run_manager_benchmark(DATA, adapter, model_ref="fixture-local", agent_ref=agent_ref)
    assert adapter.calls == 0


@pytest.mark.parametrize("fault,status", [("false-evidence", "INVALID_OUTPUT"),
                                           ("side-effect", "INVALID_OUTPUT"),
                                           ("malformed", "INVALID_OUTPUT"),
                                           ("unavailable", "WAITING_MODEL")])
def test_candidate_retains_evidence_schema_and_no_fallback_guards(fault, status):
    _, cases = load_cases(DATA)
    report = run_manager_benchmark(DATA, FixtureAdapter(cases, fault, "manager@2"),
                                   model_ref="fixture-local", agent_ref="manager@2")
    assert report["deterministic_pass_count"] == 0
    assert all(row["status"] == status for row in report["cases"])
    assert report["provider_writes"] == 0 and not report["execution_authorized"]
