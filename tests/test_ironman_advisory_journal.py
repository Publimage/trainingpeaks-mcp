"""Same DraftStore, synthetic requests, real SQLite and local exclusion."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from scripts.ironman_jobs.ironman_advisory_journal import AdvisoryInferenceJournal, create_advisory_task
from scripts.ironman_jobs.ironman_dynamic_request_store import OWNER, DraftStop, DraftStore, prepare_draft
from scripts.ironman_jobs.ironman_model_inference import InferenceRequest, ModelUnavailable


def request(key="fixture-inference", value="fixture"):
    return InferenceRequest(key, "manager@1", "SYNTHETIC", {"request": value}, {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {"action": {"enum": ["route", "clarify"]}},
    })


class Fake:
    def __init__(self, value):
        self.value = value
        self.calls = 0

    def complete(self, *, payload, output_schema):
        self.calls += 1
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


def test_reopen_waiting_and_resume_same_request_no_fallback(tmp_path):
    path = tmp_path / "drafts.sqlite3"
    req = request()
    store = DraftStore(path)
    try:
        journal = AdvisoryInferenceJournal(store)
        assert not journal.prepare(req)["reused"]
        assert journal.prepare(req)["reused"]
        assert journal.status(req.request_id)["state"] == "PENDING"
        model = Fake(ModelUnavailable())
        wait = journal.resume(req.request_id, adapter=model, model_ref="local-fixture-a")
        assert wait["state"] == "WAITING_MODEL"
        assert wait["attempt"] == 1 and model.calls == 1
        assert wait["execution_authorized"] is False
    finally:
        store.close()
    store = DraftStore(path)
    try:
        journal = AdvisoryInferenceJournal(store)
        assert journal.status(req.request_id)["state"] == "WAITING_MODEL"
        model = Fake(b'{"action":"route"}')
        done = journal.resume(req.request_id, adapter=model, model_ref="local-fixture-b")
        assert done["state"] == "PROPOSAL_READY"
        assert done["attempt"] == 2 and done["request_sha256"] == wait["request_sha256"]
        assert done["provider_writes"] == 0 and not done["execution_authorized"]
        replay = journal.resume(req.request_id, adapter=model, model_ref="local-fixture-b")
        assert replay["reused"] and model.calls == 1
        assert replay["proposal"] == done["proposal"]
        assert store.db.execute("SELECT COUNT(*) FROM advisory_inference_attempts_v1").fetchone()[0] == 2
        assert store.db.execute("SELECT COUNT(*) FROM preview_approvals").fetchone()[0] == 0
    finally:
        store.close()


def test_same_request_key_different_payload_rejected(tmp_path):
    store = DraftStore(tmp_path / "drafts.sqlite3")
    try:
        j = AdvisoryInferenceJournal(store)
        j.prepare(request())
        with pytest.raises(DraftStop, match="ADVISORY_REQUEST_DRIFT"):
            j.prepare(request(value="changed"))
        with pytest.raises(ValueError, match="SYNTHETIC_ONLY"):
            j.prepare(InferenceRequest("private-case", "manager@1", "PRIVATE", {}, request().output_schema))
        assert store.db.execute("SELECT COUNT(*) FROM advisory_inference_requests_v1").fetchone()[0] == 1
    finally:
        store.close()


def test_interrupted_invocation_keeps_history_and_resumes(tmp_path):
    path = tmp_path / "drafts.sqlite3"
    req = request()
    store = DraftStore(path)
    try:
        j = AdvisoryInferenceJournal(store)
        j.prepare(req)
        with pytest.raises(SystemExit):
            j.resume(req.request_id, adapter=Fake(SystemExit()), model_ref="local-fixture")
        assert j.status(req.request_id)["state"] == "RUNNING"
    finally:
        store.close()
    store = DraftStore(path)
    try:
        j = AdvisoryInferenceJournal(store)
        result = j.resume(req.request_id, adapter=Fake(b'{"action":"route"}'), model_ref="local-fixture")
        assert result["state"] == "PROPOSAL_READY" and result["attempt"] == 2
        rows = store.db.execute("SELECT state FROM advisory_inference_attempts_v1 ORDER BY attempt").fetchall()
        assert rows == [("INTERRUPTED",), ("PROPOSAL_READY",)]
    finally:
        store.close()


def test_live_attempt_not_duplicated_and_independent_draft_not_blocked(tmp_path):
    path = tmp_path / "drafts.sqlite3"
    req = request()
    started, release = Event(), Event()

    class Blocking:
        def complete(self, *, payload, output_schema):
            started.set()
            assert release.wait(10)
            return b'{"action":"route"}'

    def first():
        store = DraftStore(path)
        try:
            return AdvisoryInferenceJournal(store).resume(req.request_id, adapter=Blocking(), model_ref="local-fixture")
        finally:
            store.close()

    store = DraftStore(path)
    j = AdvisoryInferenceJournal(store)
    j.prepare(req)
    store.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first)
        try:
            assert started.wait(10)
            store = DraftStore(path)
            try:
                j = AdvisoryInferenceJournal(store)
                model = Fake(b'{"action":"route"}')
                assert j.resume(req.request_id, adapter=model, model_ref="local-fixture")["state"] == "BUSY"
                assert model.calls == 0
                draft = prepare_draft([{
                    "id": "test-item", "kind": "plan.workout.patch",
                    "target": {"provider": "trainingpeaks", "owner_id": OWNER,
                               "container_kind": "training_plan", "container_id": 1, "resource_id": 2},
                    "depends_on": [], "before_sha256": "a" * 64, "payload": {"title": "Synthetic"},
                }], request_key="independent-fixture")
                assert store.store(draft)["state"] == "DRAFT_ONLY"
                assert store.get(draft["request_id"]) == draft
            finally:
                store.close()
        finally:
            release.set()
        assert future.result(timeout=10)["state"] == "PROPOSAL_READY"


@pytest.mark.parametrize("raw,state", [(b'{"action":"write"}', "INVALID_OUTPUT"), (RuntimeError("fixture"), "ADAPTER_ERROR")])
def test_terminal_error_replay_does_not_invoke_another_model(tmp_path, raw, state):
    store = DraftStore(tmp_path / "drafts.sqlite3")
    try:
        j = AdvisoryInferenceJournal(store)
        req = request()
        j.prepare(req)
        result = j.resume(req.request_id, adapter=Fake(raw), model_ref="local-fixture")
        assert result["state"] == state and result["proposal"] is None
        model = Fake(b'{"action":"route"}')
        assert j.resume(req.request_id, adapter=model, model_ref="local-fixture")["state"] == state
        assert model.calls == 0
    finally:
        store.close()


def test_corrupt_receipt_rejected_even_with_recomputed_hash(tmp_path):
    store = DraftStore(tmp_path / "drafts.sqlite3")
    try:
        j = AdvisoryInferenceJournal(store)
        req = request()
        j.prepare(req)
        done = j.resume(req.request_id, adapter=Fake(b'{"action":"route"}'), model_ref="local-fixture")
        done.pop("reused")
        done["execution_authorized"] = True
        raw = json.dumps(done, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with store.write_transaction():
            store.db.execute("UPDATE advisory_inference_attempts_v1 SET receipt_json=?,receipt_sha=?",
                             (raw, hashlib.sha256(raw.encode()).hexdigest()))
        with pytest.raises(DraftStop, match="ADVISORY_RECEIPT_CORRUPT"):
            j.status(req.request_id)
    finally:
        store.close()


def test_existing_store_required_for_host_task(tmp_path):
    with pytest.raises(DraftStop, match="ADVISORY_EXISTING_STORE_REQUIRED"):
        create_advisory_task(draft_store_path=tmp_path / "missing.sqlite3",
                             adapter=Fake(b'{"action":"route"}'), model_ref="local-fixture")
