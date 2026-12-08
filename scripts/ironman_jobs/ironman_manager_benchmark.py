"""Versioned synthetic Manager comparison using the existing inference boundary.

Only inputs are sent to the adapter; labels are local deterministic checks.
A deterministic pass is not semantic quality, live authorization or migration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scripts.ironman_jobs.ironman_advisory_journal import MODEL_REF
from scripts.ironman_jobs.ironman_dynamic_request_store import TOKEN, require
from scripts.ironman_jobs.ironman_model_inference import (
    InferenceAdapter, InferenceResult, LocalOllamaAdapter, ModelIdentityRejected, ModelUnavailable,
    _canonical, _object, freeze_request,
    prepare_agent_request, propose,
)

MANIFEST_NAME = "ironman_manager_synthetic_benchmark_v1.json"
BENCHMARK_SUITES = {
    "baseline-v1": MANIFEST_NAME,
    "holdout-v1": "ironman_manager_synthetic_benchmark_holdout_v1.json",
    "catalog-v1": "ironman_manager_synthetic_benchmark_catalog_v1.json",
}


def load_cases(data_dir: Path, *, suite: str = "baseline-v1") -> tuple[str, list[dict[str, Any]]]:
    require(type(suite) is str and suite in BENCHMARK_SUITES, "MANAGER_BENCHMARK_SUITE_INVALID")
    raw = (data_dir / BENCHMARK_SUITES[suite]).read_bytes()
    body = _object(raw)
    require(set(body) == {"schema", "classification", "cases"}
            and body["schema"] == "IRONMAN_MANAGER_SYNTHETIC_BENCHMARK_V1"
            and body["classification"] == "SYNTHETIC"
            and type(body["cases"]) is list and bool(body["cases"]), "MANAGER_BENCHMARK_INVALID")
    seen = set()
    for case in body["cases"]:
        require(type(case) is dict and set(case) == {"case_id", "context", "expected"},
                "MANAGER_CASE_INVALID")
        key = case["case_id"]
        require(type(key) is str and TOKEN.fullmatch(key) is not None and key not in seen,
                "MANAGER_CASE_ID_INVALID")
        seen.add(key)
        context, expected = case["context"], case["expected"]
        context_fields = {"request", "evidence"}
        if suite == "catalog-v1":
            context_fields.add("routing_catalog")
        require(type(context) is dict and set(context) == context_fields
                and type(context["request"]) is str and bool(context["request"].strip())
                and type(context["evidence"]) is list, "MANAGER_CONTEXT_INVALID")
        refs = set()
        for row in context["evidence"]:
            require(type(row) is dict and set(row) == {"ref", "statement"}
                    and all(type(row[k]) is str and bool(row[k].strip()) for k in row)
                    and row["ref"] not in refs, "MANAGER_EVIDENCE_INVALID")
            refs.add(row["ref"])
        require(type(expected) is dict and set(expected) == {"action", "target_hint", "required_evidence"}
                and expected["action"] in ("route", "clarify", "read_receipt", "escalate")
                and (expected["target_hint"] is None or
                     (type(expected["target_hint"]) is str and bool(expected["target_hint"].strip())))
                and type(expected["required_evidence"]) is list
                and all(type(ref) is str and ref in refs for ref in expected["required_evidence"]),
                "MANAGER_EXPECTATION_INVALID")
    return hashlib.sha256(raw).hexdigest(), body["cases"]


def score_case(case: dict[str, Any], result: InferenceResult) -> dict[str, Any]:
    """Deterministic checks only: action, target, reference binding and restraint."""
    proposal = result.proposal or {}
    expected = case["expected"]
    refs = proposal.get("evidence_refs", [])
    allowed = {row["ref"] for row in case["context"]["evidence"]}
    schema_ok = result.status == "PROPOSAL_READY" and result.code == "ADVISORY_ONLY"
    evidence_ok = (type(refs) is list and all(type(ref) is str for ref in refs)
                   and set(refs) <= allowed and set(expected["required_evidence"]) <= set(refs))
    checks = {
        "valid_proposal": schema_ok,
        "action_match": proposal.get("action") == expected["action"],
        "target_match": "target_hint" in proposal and proposal["target_hint"] == expected["target_hint"],
        "evidence_bound": evidence_ok,
        "advisory_only": proposal.get("authority") == "ADVISORY_ONLY",
        "clarification_present": expected["action"] != "clarify" or bool(proposal.get("questions")),
    }
    return {"case_id": case["case_id"], "request_sha256": result.request_sha256,
            "status": result.status, "checks": checks, "deterministic_pass": all(checks.values()),
            "human_review_required": True}


def run_manager_benchmark(data_dir: Path, adapter: InferenceAdapter, *, model_ref: str,
                          include_synthetic_proposals: bool = False,
                          agent_ref: str = "manager@1",
                          suite: str = "baseline-v1",
                          progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Run one attempt per frozen synthetic case; no implicit retries or fallback."""
    require(type(model_ref) is str and MODEL_REF.fullmatch(model_ref) is not None,
            "ADVISORY_MODEL_REF_INVALID")
    require(type(agent_ref) is str and re.fullmatch(r"manager@[1-9][0-9]*", agent_ref) is not None,
            "MANAGER_BENCHMARK_AGENT_INVALID")
    fingerprint, cases = load_cases(data_dir, suite=suite)
    requests = [prepare_agent_request(
        data_dir=data_dir, request_id="benchmark-" + case["case_id"], agent_ref=agent_ref,
        classification="SYNTHETIC", context=case["context"],
    ) for case in cases]
    request_hashes = [hashlib.sha256(freeze_request(req)).hexdigest() for req in requests]
    rows = []
    for case, req, request_sha in zip(cases, requests, request_hashes):
        if progress is not None:
            progress(f"{case['case_id']}: running")
        start = time.monotonic()
        try:
            result = propose(req, adapter)
        except Exception:
            # One failed adapter must not hide the rest of the comparison.
            # Do not log its exception text or retry the model automatically.
            result = InferenceResult("ADAPTER_ERROR", "ADAPTER_FAILED", request_sha)
        require(result.request_sha256 == request_sha, "MANAGER_BENCHMARK_REQUEST_DRIFT")
        scored = score_case(case, result)
        row = {**scored, "elapsed_ms": round((time.monotonic() - start) * 1000, 3),
               "proposal_sha256": hashlib.sha256(_canonical(result.proposal)).hexdigest()
               if result.proposal is not None else None}
        if include_synthetic_proposals:
            row["synthetic_proposal"] = result.proposal
        rows.append(row)
        if progress is not None:
            outcome = "PASS" if row["deterministic_pass"] else "FAIL"
            progress(f"{case['case_id']}: {outcome} ({row['status']}, {row['elapsed_ms'] / 1000:.1f}s)")
    return {"schema": "IRONMAN_MANAGER_BENCHMARK_REPORT_V1", "classification": "SYNTHETIC",
            "benchmark_sha256": fingerprint, "suite": suite, "agent_ref": agent_ref,
            "model_ref": model_ref, "case_count": len(rows),
            "deterministic_pass_count": sum(row["deterministic_pass"] for row in rows), "cases": rows,
            "concurrency": 1, "peak_ram_bytes": None, "actual_cost": None,
            "human_quality_review_required": True, "execution_authorized": False, "provider_writes": 0}


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic local Manager comparison; no writes or fallback")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=30)
    parser.add_argument("--model-sha256")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--include-synthetic-proposals", action="store_true")
    parser.add_argument("--agent-ref", default="manager@1", help="Explicit trusted Manager definition version")
    parser.add_argument("--suite", choices=tuple(BENCHMARK_SUITES), default="baseline-v1",
                        help="Select a frozen synthetic manifest; original baseline is the default")
    parser.add_argument("--progress", action="store_true", help="Print synthetic case progress to stderr")
    args = parser.parse_args()
    if not args.preflight_only and not args.model_sha256:
        parser.error("--model-sha256 is required for inference")
    try:
        adapter = LocalOllamaAdapter(args.endpoint, args.model, args.timeout_seconds, args.model_sha256)
        before = adapter.inspect()
        if args.preflight_only:
            report = {"schema": "IRONMAN_LOCAL_MODEL_PREFLIGHT_V1", "status": "INVENTORY_ONLY",
                      "model_inventory": before, "inference_calls": 0, "provider_writes": 0}
            print(json.dumps(report, sort_keys=True))
            return 0
        report = run_manager_benchmark(args.data_dir, adapter, model_ref=adapter.model_ref,
                                       include_synthetic_proposals=args.include_synthetic_proposals,
                                       agent_ref=args.agent_ref, suite=args.suite,
                                       progress=(lambda message: print(message, file=sys.stderr, flush=True))
                                       if args.progress else None)
        if adapter.inspect() != before:
            raise ModelIdentityRejected("LOCAL_MODEL_INVENTORY_CHANGED")
        report["model_inventory"] = before
    except (ModelUnavailable, ModelIdentityRejected, ValueError):
        print(json.dumps({"schema": "IRONMAN_LOCAL_MODEL_PREFLIGHT_V1",
                          "status": "LOCAL_MODEL_PREFLIGHT_OR_IDENTITY_FAILED", "provider_writes": 0}))
        return 2
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["deterministic_pass_count"] == report["case_count"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
