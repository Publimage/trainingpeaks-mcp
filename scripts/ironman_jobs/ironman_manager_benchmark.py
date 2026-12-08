"""Versioned synthetic Manager comparison using the existing inference boundary.

Only inputs are sent to the adapter; labels are local deterministic checks.
A deterministic pass is not semantic quality, live authorization or migration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path
from typing import Any

from scripts.ironman_jobs.ironman_advisory_journal import MODEL_REF
from scripts.ironman_jobs.ironman_dynamic_request_store import TOKEN, require
from scripts.ironman_jobs.ironman_model_inference import (
    InferenceAdapter, InferenceResult, LocalOllamaAdapter, _object, freeze_request,
    prepare_agent_request, propose,
)

MANIFEST_NAME = "ironman_manager_synthetic_benchmark_v1.json"


def load_cases(data_dir: Path) -> tuple[str, list[dict[str, Any]]]:
    raw = (data_dir / MANIFEST_NAME).read_bytes()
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
        require(type(context) is dict and set(context) == {"request", "evidence"}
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


def run_manager_benchmark(data_dir: Path, adapter: InferenceAdapter, *, model_ref: str) -> dict[str, Any]:
    """Run one attempt per frozen synthetic case; no implicit retries or fallback."""
    require(type(model_ref) is str and MODEL_REF.fullmatch(model_ref) is not None,
            "ADVISORY_MODEL_REF_INVALID")
    fingerprint, cases = load_cases(data_dir)
    requests = [prepare_agent_request(
        data_dir=data_dir, request_id="benchmark-" + case["case_id"], agent_ref="manager@1",
        classification="SYNTHETIC", context=case["context"],
    ) for case in cases]
    request_hashes = [hashlib.sha256(freeze_request(req)).hexdigest() for req in requests]
    rows = []
    for case, req, request_sha in zip(cases, requests, request_hashes):
        start = time.monotonic()
        try:
            result = propose(req, adapter)
        except Exception:
            # One failed adapter must not hide the rest of the comparison.
            # Do not log its exception text or retry the model automatically.
            result = InferenceResult("ADAPTER_ERROR", "ADAPTER_FAILED", request_sha)
        require(result.request_sha256 == request_sha, "MANAGER_BENCHMARK_REQUEST_DRIFT")
        scored = score_case(case, result)
        rows.append({**scored, "elapsed_ms": round((time.monotonic() - start) * 1000, 3)})
    return {"schema": "IRONMAN_MANAGER_BENCHMARK_REPORT_V1", "classification": "SYNTHETIC",
            "benchmark_sha256": fingerprint, "model_ref": model_ref, "case_count": len(rows),
            "deterministic_pass_count": sum(row["deterministic_pass"] for row in rows), "cases": rows,
            "concurrency": 1, "peak_ram_bytes": None, "actual_cost": None,
            "human_quality_review_required": True, "execution_authorized": False, "provider_writes": 0}


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic local Manager comparison; no writes or fallback")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=30)
    args = parser.parse_args()
    adapter = LocalOllamaAdapter(args.endpoint, args.model, args.timeout_seconds)
    report = run_manager_benchmark(args.data_dir, adapter, model_ref=args.model)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["deterministic_pass_count"] == report["case_count"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
