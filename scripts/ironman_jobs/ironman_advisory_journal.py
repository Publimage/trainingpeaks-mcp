"""Advisory inference checkpoint in the existing private DraftStore.

No new queue, deployment, execution mode, approval or provider capabilities.
Only trusted host code may construct the journal/task; synthetic requests only.
SQLite and POSIX locking reuse the existing IRONMAN primitives.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from scripts.ironman_jobs.ironman_dynamic_request_store import (
    DraftStop, DraftStore, TOKEN, require,
)
from scripts.ironman_jobs.ironman_file_lock import FileLockBusy, exclusive_file_lock
from scripts.ironman_jobs.ironman_model_inference import (
    InferenceAdapter, InferenceRequest, InferenceResult, _canonical, _object,
    freeze_request, propose, restore_request, validate_proposal,
)

MODEL_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,119}$")
TERMINAL = frozenset({"PROPOSAL_READY", "INVALID_OUTPUT", "BLOCKED_POLICY", "ADAPTER_ERROR"})
CODES = {
    "PROPOSAL_READY": "ADVISORY_ONLY",
    "WAITING_MODEL": "MODEL_UNAVAILABLE",
    "INVALID_OUTPUT": "OUTPUT_REJECTED",
    "BLOCKED_POLICY": "INVALID_REQUEST",
    "ADAPTER_ERROR": "ADAPTER_FAILED",
    "INTERRUPTED": "PREVIOUS_ATTEMPT_INTERRUPTED",
}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class AdvisoryInferenceJournal:
    """Additive tables in the SAME DraftStore; no operation draft is approved."""

    def __init__(self, store: DraftStore):
        self.store = store
        require(not store.db.in_transaction, "ADVISORY_OUTER_TRANSACTION_FORBIDDEN")
        with store.write_transaction():
            store.db.execute("""CREATE TABLE IF NOT EXISTS advisory_inference_requests_v1 (
                request_id TEXT PRIMARY KEY, request_sha TEXT NOT NULL,
                request_json TEXT NOT NULL, created_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            store.db.execute("""CREATE TABLE IF NOT EXISTS advisory_inference_attempts_v1 (
                request_id TEXT NOT NULL, attempt INTEGER NOT NULL, model_ref TEXT NOT NULL,
                state TEXT NOT NULL, receipt_json TEXT, receipt_sha TEXT,
                started_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_utc TEXT,
                PRIMARY KEY(request_id, attempt)
            )""")

    @staticmethod
    def _check_id(request_id: str) -> None:
        require(type(request_id) is str and TOKEN.fullmatch(request_id) is not None,
                "ADVISORY_REQUEST_ID_INVALID")

    def prepare(self, request: InferenceRequest) -> dict[str, Any]:
        require(not self.store.db.in_transaction, "ADVISORY_OUTER_TRANSACTION_FORBIDDEN")
        self._check_id(request.request_id)
        # Freeze and validate before SQLite sees any request payload.
        raw = freeze_request(request)
        sha, body = _sha(raw), raw.decode("utf-8")
        with self.store.write_transaction():
            row = self.store.db.execute(
                "SELECT request_sha, request_json FROM advisory_inference_requests_v1 WHERE request_id=?",
                (request.request_id,),
            ).fetchone()
            if row is not None:
                require(row == (sha, body), "ADVISORY_REQUEST_DRIFT")
            else:
                self.store.db.execute(
                    "INSERT INTO advisory_inference_requests_v1(request_id,request_sha,request_json) VALUES (?,?,?)",
                    (request.request_id, sha, body),
                )
        return {"request_id": request.request_id, "request_sha256": sha,
                "reused": row is not None, "execution_authorized": False, "provider_writes": 0}

    def _load(self, request_id: str) -> tuple[InferenceRequest, bytes, str]:
        self._check_id(request_id)
        self.store.verify_storage()
        row = self.store.db.execute(
            "SELECT request_sha, request_json FROM advisory_inference_requests_v1 WHERE request_id=?",
            (request_id,),
        ).fetchone()
        require(row is not None, "ADVISORY_REQUEST_NOT_FOUND")
        try:
            raw = row[1].encode("utf-8")
            request = restore_request(raw)
            require(request.request_id == request_id and _sha(raw) == row[0],
                    "ADVISORY_REQUEST_CORRUPT")
        except Exception as exc:
            raise DraftStop("ADVISORY_REQUEST_CORRUPT") from exc
        return request, raw, row[0]

    def _latest(self, request_id: str):
        return self.store.db.execute(
            """SELECT attempt, model_ref, state, receipt_json, receipt_sha
               FROM advisory_inference_attempts_v1 WHERE request_id=?
               ORDER BY attempt DESC LIMIT 1""", (request_id,),
        ).fetchone()

    @staticmethod
    def _view(request_id: str, sha: str, state: str, attempt: int = 0,
              model_ref: str | None = None, code: str | None = None,
              proposal: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"schema": "IRONMAN_ADVISORY_RECEIPT_V1", "request_id": request_id,
                "request_sha256": sha, "attempt": attempt, "model_ref": model_ref,
                "state": state, "code": code, "proposal": proposal,
                "execution_authorized": False, "provider_writes": 0}

    def status(self, request_id: str) -> dict[str, Any]:
        _, raw, sha = self._load(request_id)
        row = self._latest(request_id)
        if row is None:
            return self._view(request_id, sha, "PENDING")
        attempt, model_ref, state, receipt_json, receipt_sha = row
        require(type(attempt) is int and attempt >= 1 and
                isinstance(model_ref, str) and MODEL_REF.fullmatch(model_ref) is not None,
                "ADVISORY_RECEIPT_CORRUPT")
        if state == "RUNNING":
            require(receipt_json is None and receipt_sha is None, "ADVISORY_RECEIPT_CORRUPT")
            return self._view(request_id, sha, state, attempt, model_ref)
        try:
            require(state in CODES and isinstance(receipt_json, str), "ADVISORY_RECEIPT_CORRUPT")
            receipt_raw = receipt_json.encode("utf-8")
            receipt = _object(receipt_raw)
            require(_sha(receipt_raw) == receipt_sha and _canonical(receipt) == receipt_raw,
                    "ADVISORY_RECEIPT_CORRUPT")
            proposal = receipt.get("proposal")
            require((proposal is not None) == (state == "PROPOSAL_READY"),
                    "ADVISORY_RECEIPT_CORRUPT")
            if proposal is not None:
                validate_proposal(raw, _canonical(proposal))
            require(receipt_raw == _canonical(self._view(request_id, sha, state, attempt, model_ref, CODES[state], proposal)),
                    "ADVISORY_RECEIPT_CORRUPT")
        except Exception as exc:
            raise DraftStop("ADVISORY_RECEIPT_CORRUPT") from exc
        return receipt

    def _finish(self, request_id: str, sha: str, attempt: int, model_ref: str,
                state: str, proposal: dict[str, Any] | None = None) -> None:
        receipt = self._view(request_id, sha, state, attempt, model_ref, CODES[state], proposal)
        raw = _canonical(receipt)
        # Use the same JSON bound on stored receipts; don't persist oversized model output.
        _object(raw)
        with self.store.write_transaction():
            cur = self.store.db.execute(
                """UPDATE advisory_inference_attempts_v1
                   SET state=?, receipt_json=?, receipt_sha=?, finished_utc=CURRENT_TIMESTAMP
                   WHERE request_id=? AND attempt=? AND model_ref=? AND state='RUNNING'""",
                (state, raw.decode("utf-8"), _sha(raw), request_id, attempt, model_ref),
            )
            require(cur.rowcount == 1, "ADVISORY_ATTEMPT_FENCE_MISMATCH")

    def resume(self, request_id: str, *, adapter: InferenceAdapter, model_ref: str) -> dict[str, Any]:
        """One explicit attempt. No background retries or implicit model fallback.

        A crash may repeat local inference compute, but never a provider write.
        A terminal receipt is replayed without a model call.
        """
        require(not self.store.db.in_transaction, "ADVISORY_OUTER_TRANSACTION_FORBIDDEN")
        require(type(model_ref) is str and MODEL_REF.fullmatch(model_ref) is not None,
                "ADVISORY_MODEL_REF_INVALID")
        _, _, sha = self._load(request_id)
        path = self.store.path
        lock = path.parent / (path.name + ".advisory." + _sha(request_id.encode()) + ".lock")
        try:
            with exclusive_file_lock(lock):
                request, raw, sha = self._load(request_id)
                current = self.status(request_id)
                if current["state"] in TERMINAL:
                    return {**current, "reused": True}
                if current["state"] == "RUNNING":
                    # Lock acquired: no live cooperating worker owns this request.
                    # Only synthetic, no-write inference is eligible for this recovery.
                    self._finish(request_id, sha, current["attempt"], current["model_ref"], "INTERRUPTED")
                attempt = current["attempt"] + 1
                with self.store.write_transaction():
                    self.store.db.execute(
                        """INSERT INTO advisory_inference_attempts_v1(request_id,attempt,model_ref,state)
                           VALUES (?,?,?,'RUNNING')""",
                        (request_id, attempt, model_ref),
                    )
                try:
                    result = propose(request, adapter)
                except Exception:
                    result = InferenceResult("ADAPTER_ERROR", "ADAPTER_FAILED", sha)
                if result.request_sha256 != sha or result.status not in CODES or result.status == "INTERRUPTED":
                    result = InferenceResult("ADAPTER_ERROR", "ADAPTER_FAILED", sha)
                if result.status == "PROPOSAL_READY":
                    try:
                        validate_proposal(raw, _canonical(result.proposal))
                        _object(_canonical(self._view(request_id, sha, result.status, attempt,
                                                     model_ref, CODES[result.status], result.proposal)))
                    except Exception:
                        result = InferenceResult("INVALID_OUTPUT", "OUTPUT_REJECTED", sha)
                self._finish(request_id, sha, attempt, model_ref, result.status, result.proposal)
                return {**self.status(request_id), "reused": False}
        except FileLockBusy:
            return {**self._view(request_id, sha, "BUSY", code="ADVISORY_WORKER_ACTIVE"), "reused": False}


def create_advisory_task(*, draft_store_path: Path, adapter: InferenceAdapter, model_ref: str,
                         expected_request_sha256: str | None = None):
    """Trusted host composition for an existing Prefect flow, not remote ingress.

    Only the request ID is a task parameter. Adapter and path are host-bound.
    No new flow/deployment or production registration occurs here.
    """
    from prefect import task
    from prefect.cache_policies import NO_CACHE
    from scripts.ironman_jobs.ironman_local_state import LocalStateFile

    path = Path(draft_store_path)
    require(path.is_absolute() and path.is_file(), "ADVISORY_EXISTING_STORE_REQUIRED")
    info = path.lstat()
    anchor = LocalStateFile(path, (info.st_dev, info.st_ino))
    anchor.verify()

    @task(name="ironman-advisory-inference", retries=0, persist_result=False,
          cache_policy=NO_CACHE, log_prints=False)
    def resume_request(request_id: str) -> dict[str, Any]:
        anchor.verify()
        store = DraftStore(path)
        try:
            anchor.verify()
            journal = AdvisoryInferenceJournal(store)
            if expected_request_sha256 is not None:
                require(journal.status(request_id)["request_sha256"] == expected_request_sha256,
                        "ADVISORY_REQUEST_DIGEST_MISMATCH")
            return journal.resume(request_id, adapter=adapter, model_ref=model_ref)
        finally:
            store.close()

    return resume_request
