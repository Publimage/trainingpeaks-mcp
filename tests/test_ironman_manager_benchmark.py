"""Benchmark labels stay local; test doubles only, no real model."""
import json
from pathlib import Path

import pytest

from scripts.ironman_jobs.ironman_manager_benchmark import load_cases, run_manager_benchmark
from scripts.ironman_jobs.ironman_model_inference import ModelUnavailable

DATA = Path(__file__).parents[1] / "data"


class FixtureAdapter:
    def __init__(self, cases, fault=None):
        self.cases = iter(cases)
        self.calls = 0
        self.fault = fault

    def complete(self, *, payload, output_schema):
        case = next(self.cases)
        self.calls += 1
        decoded = json.loads(payload)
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
