"""Advisory selectors, owner binding and existing ingress, synthetic only."""
from pathlib import Path

import pytest

from scripts.ironman_jobs.ironman_advisory_operator import (
    configured_advisory_runner, owned_advisory_runner, prepare_owned_catalog_fixture,
    prepare_owned_fixture, validate_advisory_result,
)
from scripts.ironman_jobs.ironman_authorization import Principal
from scripts.ironman_jobs.ironman_advisory_journal import AdvisoryInferenceJournal
from scripts.ironman_jobs.ironman_capability_catalog import compile_capability_catalog, prepare_catalog_manager_request
from scripts.ironman_jobs.ironman_model_inference import _canonical, _object
from scripts.ironman_jobs.ironman_dynamic_request_store import DraftStop, DraftStore, canonical
from tp_mcp.operator_runtime import OperatorBindings, bind_operator_runtime, dispatch_operator_request
from test_ironman_advisory_journal import Fake

DATA = Path(__file__).parents[1] / "data"
ISSUER = "https://synthetic-idp.invalid"


def principal(subject="owner", issuer=ISSUER):
    return Principal(issuer, subject, "token", 2_000_000_000, "run")


@pytest.fixture
def prepared(tmp_path):
    store = DraftStore(tmp_path / "drafts.sqlite3")
    try:
        selector = prepare_owned_fixture(store, data_dir=DATA, issuer=ISSUER, subject="owner",
                                         request_key="synthetic-key", context={"request": "fixture"})
        assert prepare_owned_fixture(store, data_dir=DATA, issuer=ISSUER, subject="owner",
                                     request_key="synthetic-key", context={"request": "fixture"}) == selector
        yield store.path, selector
    finally:
        store.close()


@pytest.mark.parametrize("subject,issuer", [("other", ISSUER), ("owner", "https://other.invalid")])
def test_owner_namespace_rejected_before_task_or_model(prepared, monkeypatch, subject, issuer):
    path, selector = prepared
    fake = Fake(b'{}')
    monkeypatch.setattr("scripts.ironman_jobs.ironman_advisory_operator.create_advisory_task",
                        lambda **_: pytest.fail("task must not open"))
    runner = owned_advisory_runner(path, principal=principal(subject, issuer), adapter=fake, model_ref="fixture")
    with pytest.raises(PermissionError, match="ADVISORY_REQUEST_UNAVAILABLE"):
        runner(selector)
    assert fake.calls == 0


@pytest.mark.parametrize("change", [{"context": {}}, {"model": "other"}, {"endpoint": "https://example.invalid"},
                                    {"request_id": "advisory-" + "a" * 64}, {"request_sha256": "invalid"}])
def test_selector_injection_or_owner_mismatch_rejected(prepared, change):
    path, selector = prepared
    fake = Fake(b'{}')
    runner = owned_advisory_runner(path, principal=principal(), adapter=fake, model_ref="fixture")
    with pytest.raises(PermissionError, match="ADVISORY_INPUT_SHAPE|ADVISORY_REQUEST_UNAVAILABLE"):
        runner({**selector, **change})
    assert fake.calls == 0


async def test_ingress_disabled_by_default_and_empty_targets_required(prepared):
    path, selector = prepared
    calls = []

    def authorize(command):
        calls.append(("admit", command))
        return True

    def invoke(*args, **kwargs):
        calls.append(("invoke", kwargs))
        return {"fixture": True}

    command = {"mode": "advisory_resume", "manifest": selector, "requested_targets": []}
    with bind_operator_runtime(OperatorBindings(str(path), authorize, invoke)):
        assert (await dispatch_operator_request(command))["error_code"] == "OPERATOR_REQUEST_DENIED"
    assert calls == []
    with bind_operator_runtime(OperatorBindings(str(path), authorize, invoke, advisory_enabled=True)):
        assert (await dispatch_operator_request({**command, "requested_targets": [{}]}))["error_code"] == "OPERATOR_REQUEST_SHAPE"
        assert calls == []
        assert await dispatch_operator_request(command) == {"fixture": True}
    assert [row[0] for row in calls] == ["admit", "invoke"]


@pytest.mark.parametrize("config", [
    {},
    {"endpoint": "https://example.invalid/api/chat", "model": "fixture", "timeout_seconds": 10,
     "expected_model_sha256": "a" * 64},
    {"endpoint": "http://127.0.0.1:11434/api/chat", "model": "fixture:cloud", "timeout_seconds": 10,
     "expected_model_sha256": "a" * 64},
    {"endpoint": "http://127.0.0.1:11434/api/chat", "model": "fixture", "timeout_seconds": True,
     "expected_model_sha256": "a" * 64},
    {"endpoint": "http://127.0.0.1:11434/api/chat", "model": "fixture", "timeout_seconds": 10},
    {"endpoint": "http://127.0.0.1:11434/api/chat", "model": "fixture", "timeout_seconds": 10,
     "expected_model_sha256": None},
])
def test_worker_cannot_configure_untrusted_endpoint_or_adapter(prepared, config):
    with pytest.raises((PermissionError, ValueError)):
        configured_advisory_runner(prepared[0], principal=principal(), configuration=config)


@pytest.mark.parametrize("change", [{"execution_authorized": True}, {"provider_writes": 1},
                                    {"provider_readback_verified": True}, {"publication_enabled": True},
                                    {"request_sha256": "a" * 64}, {"request_state": "WORK_COMPLETE"},
                                    {"proposal": {"action": "write"}}, {"code": "OTHER"}])
def test_advisory_receipt_cannot_claim_provider_success(prepared, change):
    _, selector = prepared
    result = {"schema": "IRONMAN_ADVISORY_RECEIPT_V1", "request_id": selector["request_id"],
              "request_sha256": selector["request_sha256"], "state": "WAITING_MODEL",
              "code": "MODEL_UNAVAILABLE", "proposal": None, "execution_authorized": False, "provider_writes": 0,
              "attempt": 1, "model_ref": "fixture", "reused": False}
    validate_advisory_result(selector, result)
    with pytest.raises(PermissionError, match="ADVISORY_RECEIPT_BINDING_MISMATCH"):
        validate_advisory_result(selector, {**result, **change})


def test_expected_digest_is_checked_inside_bound_task_before_inference(prepared):
    from scripts.ironman_jobs.ironman_advisory_journal import create_advisory_task
    from scripts.ironman_jobs.ironman_dynamic_request_store import DraftStop

    path, selector = prepared
    fake = Fake(b'{}')
    task = create_advisory_task(draft_store_path=path, adapter=fake, model_ref="fixture",
                               expected_request_sha256="0" * 64)
    with pytest.raises(DraftStop, match="ADVISORY_REQUEST_DIGEST_MISMATCH"):
        task.fn(selector["request_id"])
    assert fake.calls == 0


def _catalog_fixture():
    owner = canonical([ISSUER, "owner"])
    return compile_capability_catalog(
        project="fixture.project", principal=owner, scope_ref="fixture.scope", now=100,
        max_age_seconds=10, classification="SYNTHETIC", bindings=[], assessments=[],
        agent_registry=_object((DATA / "ironman_manager_agents_v1.json").read_bytes()),
        snapshots=[{
            "project": "fixture.project", "principal": owner, "connector": "fixture",
            "stage": "exposed", "revision": None, "observed_at": 100,
            "evidence_ref": "fixture:list", "complete": True,
            "items": [
                {"kind": "tool", "name": "move_session", "description": "Move session",
                 "inputSchema": {"type": "object", "properties": {"move_to_date": {"type": "string"}}}},
                {"kind": "tool", "name": "unrelated", "description": "Read notes",
                 "inputSchema": {"type": "object", "properties": {"note_id": {"type": "string"}}}},
            ],
        }],
    )


def _catalog_arguments(catalog):
    return dict(data_dir=DATA, issuer=ISSUER, subject="owner", request_key="fixture-catalog",
                project="fixture.project", scope_ref="fixture.scope", catalog=catalog,
                request_text="Find the move capability", query="move_to_date", now=100)


def test_discovery_to_existing_journal_and_replay(tmp_path):
    catalog = _catalog_fixture()
    args = _catalog_arguments(catalog)
    path = tmp_path / "drafts.sqlite3"
    store = DraftStore(path)
    try:
        selector = prepare_owned_catalog_fixture(store, **args)
        assert prepare_owned_catalog_fixture(store, **args) == selector
        request = prepare_catalog_manager_request(
            data_dir=DATA, request_id=selector["request_id"], request_text=args["request_text"],
            catalog=catalog, query=args["query"], now=args["now"],
        )
        routes = request.payload["context"]["routing_catalog"]
        assert len(routes) == 1
        assert routes[0]["id"] == next(r["id"] for r in catalog["capabilities"] if r["name"] == "move_session")
        journal = AdvisoryInferenceJournal(store)
        assert journal.status(selector["request_id"])["state"] == "PENDING"
        model = Fake(_canonical({
            "schema": "IRONMAN_MANAGER_PROPOSAL_V1", "authority": "ADVISORY_ONLY",
            "action": "route", "target_hint": routes[0]["id"], "evidence_refs": routes[0]["evidence_refs"],
            "rationale": "Matches the requested parameter.", "uncertainty": "Authorization unknown.", "questions": [],
        }))
        receipt = journal.resume(selector["request_id"], adapter=model, model_ref="fixture")
        validate_advisory_result(selector, receipt)
        assert receipt["state"] == "PROPOSAL_READY" and model.calls == 1
        assert receipt["provider_writes"] == 0 and not receipt["execution_authorized"]
        with pytest.raises(DraftStop, match="ADVISORY_REQUEST_DRIFT"):
            prepare_owned_catalog_fixture(store, **{**args, "now": 111})
    finally:
        store.close()

    store = DraftStore(path)
    try:
        replay_model = Fake(RuntimeError("must not be called"))
        replay = AdvisoryInferenceJournal(store).resume(
            selector["request_id"], adapter=replay_model, model_ref="fixture",
        )
        assert replay["reused"] and replay["proposal"] == receipt["proposal"] and replay_model.calls == 0
        assert store.db.execute("SELECT COUNT(*) FROM advisory_inference_requests_v1").fetchone()[0] == 1
        assert store.db.execute("SELECT COUNT(*) FROM advisory_inference_attempts_v1").fetchone()[0] == 1
        assert store.db.execute("SELECT COUNT(*) FROM preview_approvals").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize("changes", [
    {"project": "another.project"}, {"scope_ref": "another.scope"},
    {"principal": canonical([ISSUER, "another-owner"])}, {"classification": "CONNECTOR_METADATA"},
])
def test_catalog_scope_and_classification_rejected_before_journal(tmp_path, changes):
    catalog = {**_catalog_fixture(), **changes}
    store = DraftStore(tmp_path / "drafts.sqlite3")
    try:
        with pytest.raises(PermissionError, match="ADVISORY_CATALOG_SCOPE_INVALID"):
            prepare_owned_catalog_fixture(store, **_catalog_arguments(catalog))
        assert store.db.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='advisory_inference_requests_v1'"
        ).fetchone()[0] == 0
    finally:
        store.close()


def test_expired_catalog_cannot_admit_old_candidate(tmp_path):
    catalog = _catalog_fixture()
    args = {**_catalog_arguments(catalog), "now": 111}
    store = DraftStore(tmp_path / "drafts.sqlite3")
    try:
        selector = prepare_owned_catalog_fixture(store, **args)
        request = prepare_catalog_manager_request(
            data_dir=DATA, request_id=selector["request_id"], request_text=args["request_text"],
            catalog=catalog, query=args["query"], now=args["now"],
        )
        assert request.payload["context"]["routing_catalog"] == []
        assert "route" not in request.output_schema["properties"]["action"]["enum"]
    finally:
        store.close()


def test_empty_search_cannot_reuse_key_across_scopes(tmp_path):
    catalog = _catalog_fixture()
    args = {**_catalog_arguments(catalog), "query": "missing"}
    store = DraftStore(tmp_path / "drafts.sqlite3")
    try:
        selector = prepare_owned_catalog_fixture(store, **args)
        assert prepare_owned_catalog_fixture(store, **args) == selector
        other = {**catalog, "scope_ref": "another.scope"}
        with pytest.raises(DraftStop, match="ADVISORY_REQUEST_DRIFT"):
            prepare_owned_catalog_fixture(store, **{**args, "catalog": other, "scope_ref": "another.scope"})
        with pytest.raises(ValueError, match="CATALOG_MANAGER_INPUT_INVALID"):
            prepare_owned_catalog_fixture(store, **{**args, "agent_ref": "coaching-radar@1"})
    finally:
        store.close()
