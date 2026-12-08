"""Relocation rehearsal on disposable databases, never live execution state."""
from scripts.ironman_jobs.ironman_advisory_journal import AdvisoryInferenceJournal
from scripts.ironman_jobs.ironman_dynamic_request_store import DraftStore, OWNER, prepare_draft
from scripts.ironman_jobs.ironman_local_state import connect_private_sqlite
from scripts.ironman_jobs.ironman_model_inference import ModelUnavailable
from scripts.ironman_jobs.ironman_unified_changeset_engine import Ledger
from test_ironman_advisory_journal import Fake, request


def test_quiescent_sqlite_backup_and_restore_preserves_identity_receipts_and_history(tmp_path):
    original = tmp_path / "origin"
    restored = tmp_path / "restored"
    original.mkdir(mode=0o700)
    restored.mkdir(mode=0o700)
    source_store = DraftStore(original / "drafts.sqlite3")
    source_ledger = Ledger(original / "ledger.sqlite3")
    try:
        j = AdvisoryInferenceJournal(source_store)
        pending = request("relocation-pending")
        terminal = request("relocation-terminal")
        j.prepare(pending)
        j.prepare(terminal)
        waiting = j.resume(pending.request_id, adapter=Fake(ModelUnavailable()), model_ref="local-a")
        done = j.resume(terminal.request_id, adapter=Fake(b'{"action":"route"}'), model_ref="local-a")
        draft = prepare_draft([{
            "id": "test-item", "kind": "plan.workout.patch",
            "target": {"provider": "trainingpeaks", "owner_id": OWNER, "container_kind": "training_plan",
                       "container_id": 1, "resource_id": 2},
            "depends_on": [], "before_sha256": "a" * 64, "payload": {"title": "Synthetic"},
        }], request_key="relocation-deterministic")
        source_store.store(draft)
        source_ledger.setup({"request_id": "synthetic-ledger", "changes": [{"id": "test-item"}]}, "b" * 64)

        for source, name in [(source_store, "drafts.sqlite3"), (source_ledger, "ledger.sqlite3")]:
            source.verify_storage()
            assert not (restored / name).exists()
            db, identity = connect_private_sqlite(restored / name)
            try:
                # The existing host backup procedure uses SQLite's online
                # backup primitive. Here both stores are quiescent fixtures.
                source.db.backup(db)
                identity.verify()
                assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            finally:
                db.close()
    finally:
        source_store.close()
        source_ledger.close()

    target = DraftStore(restored / "drafts.sqlite3")
    ledger = Ledger(restored / "ledger.sqlite3", create=False)
    try:
        j = AdvisoryInferenceJournal(target)
        assert j.status(pending.request_id) == {k: v for k, v in waiting.items() if k != "reused"}
        assert j.status(terminal.request_id) == {k: v for k, v in done.items() if k != "reused"}
        assert target.get(draft["request_id"]) == draft
        assert ledger.status("synthetic-ledger", "test-item") == "PENDING"
        model = Fake(b'{"action":"route"}')
        assert j.resume(terminal.request_id, adapter=model, model_ref="local-b")["reused"]
        assert model.calls == 0
        resumed = j.resume(pending.request_id, adapter=model, model_ref="local-b")
        assert resumed["state"] == "PROPOSAL_READY" and resumed["attempt"] == 2
        assert resumed["request_sha256"] == waiting["request_sha256"] and model.calls == 1
        assert target.db.execute("SELECT COUNT(*) FROM preview_approvals").fetchone()[0] == 0
        assert ledger.db.execute("SELECT COUNT(*) FROM execution_workers").fetchone()[0] == 0
    finally:
        target.close()
        ledger.close()

    # Check source was not modified by the destination replay/resume.
    source = DraftStore(original / "drafts.sqlite3")
    try:
        assert AdvisoryInferenceJournal(source).status(pending.request_id)["state"] == "WAITING_MODEL"
    finally:
        source.close()
