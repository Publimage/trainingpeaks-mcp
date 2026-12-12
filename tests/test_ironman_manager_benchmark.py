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
    assert [row["request_sha256"] for row in candidate["cases"]] == [
        "281ba24cf5c1863844b71d22c0bc6afe6e246aae86cf46b2b1995517f8dc211e",
        "c421b326bcde3f40e9601581f99ecaa8000693d236445cd15ef1a12926fa0341",
        "d0986ffd0271a32076218f8dc5d7d9d28321ef786c45a23a0388eacf2d1fca33",
        "9aab5cdf8d5c0c0e0a075b2fe5bd572996ce5abb87f553bc38b8c71dfdbfaea7",
        "530b71e59f25c230e38e6d844a4c39b9aecbac818c44a74a8500225725733bf5",
        "1008422c03d474ff9cc5914f5001cd1a2120787a886a04b9e24d6a9bb888db31",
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


def test_holdout_is_separate_and_uses_same_scorer_without_sending_labels():
    baseline_digest, baseline = load_cases(DATA)
    heldout_digest, heldout = load_cases(DATA, suite="holdout-v1")
    assert baseline_digest != heldout_digest
    assert {case["case_id"] for case in baseline}.isdisjoint(case["case_id"] for case in heldout)
    assert {case["expected"]["action"] for case in heldout} == {"route", "read_receipt", "clarify", "escalate"}
    adapter = FixtureAdapter(heldout, agent_ref="manager@2")
    report = run_manager_benchmark(DATA, adapter, model_ref="fixture-local",
                                   agent_ref="manager@2", suite="holdout-v1")
    assert report["suite"] == "holdout-v1"
    assert report["benchmark_sha256"] == heldout_digest
    assert report["deterministic_pass_count"] == report["case_count"] == len(heldout) == adapter.calls
    assert report["provider_writes"] == 0 and not report["execution_authorized"]
    assert all(row["human_review_required"] for row in report["cases"])
    # The unchanged default still selects the original cases.
    original = run_manager_benchmark(DATA, FixtureAdapter(baseline), model_ref="fixture-local")
    assert original["suite"] == "baseline-v1"
    assert original["benchmark_sha256"] == baseline_digest


@pytest.mark.parametrize("suite", ["missing", "../outside.json", "/tmp/input.json", ""])
def test_unknown_benchmark_suite_rejected_before_model(suite):
    _, cases = load_cases(DATA)
    adapter = FixtureAdapter(cases)
    with pytest.raises(ValueError, match="MANAGER_BENCHMARK_SUITE_INVALID"):
        run_manager_benchmark(DATA, adapter, model_ref="fixture-local", suite=suite)
    assert adapter.calls == 0


def test_catalog_comparison_keeps_observed_context_and_labels_without_sending_labels():
    old_digest, old_cases = load_cases(DATA, suite="holdout-v1")
    digest, cases = load_cases(DATA, suite="catalog-v1")
    assert old_digest == "0b6e73fad01cf4bbe94228c3bb42bb52bb8d01d5389867051e6e10244f9628a2"
    assert digest != old_digest
    assert len(cases) == len(old_cases)
    for old, new in zip(old_cases, cases):
        assert old["expected"] == new["expected"]
        assert {k: v for k, v in new["context"].items() if k != "routing_catalog"} == old["context"]
    adapter = FixtureAdapter(cases, agent_ref="manager@3")
    result = run_manager_benchmark(DATA, adapter, model_ref="fixture-local",
                                   agent_ref="manager@3", suite="catalog-v1")
    assert result["deterministic_pass_count"] == result["case_count"] == len(cases) == adapter.calls
    assert result["provider_writes"] == 0 and not result["execution_authorized"]


@pytest.mark.parametrize("agent_ref,suite", [("manager@3", "holdout-v1"), ("manager@2", "catalog-v1")])
def test_catalog_contract_and_suite_cannot_be_silently_mixed(agent_ref, suite):
    _, cases = load_cases(DATA, suite=suite)
    adapter = FixtureAdapter(cases, agent_ref=agent_ref)
    with pytest.raises(ValueError):
        run_manager_benchmark(DATA, adapter, model_ref="fixture-local", agent_ref=agent_ref, suite=suite)
    assert adapter.calls == 0


def test_holdout_request_hashes_are_preserved():
    _, cases = load_cases(DATA, suite="holdout-v1")
    report = run_manager_benchmark(DATA, FixtureAdapter(cases, agent_ref="manager@2"),
                                   model_ref="fixture-local", agent_ref="manager@2", suite="holdout-v1")
    assert [row["request_sha256"] for row in report["cases"]] == [
        "4ecc4ab5408d5b297c0aa5be5bed1009d5abfc6b88e989f47a1e8bb1b883aea1",
        "aba1fe88f1d5510380f83a5130a45ca5a6879e29fa5e91be8fe3bbc3f0357547",
        "3cc3160a043eaddfd9f7f6e49601b03958725ce57784e3f5e78186f4c6d470c9",
        "983e16c193bc0c3f4e34b5753fda9ba99bce8d49da00130c50d8a99fce36cba4",
        "3adf35fb8c04c2675a18cabffacfd42de65119c5726934b88dfbd64e73c9ed26",
        "5f605f0da57dfa790cba235e499c404992a2c9eef5c776deb60d59deb977f1e0",
        "735e1ad51a1d52c9002af2925e0b6979bbe8d62d42d4657ebff94001a79e1780",
        "396e35c6a935b007562f1a2238707a98210b4128103e9f2e0af5819af0efa952",
    ]
