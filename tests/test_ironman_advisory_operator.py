"""Advisory selectors, owner binding and existing ingress, synthetic only."""
from pathlib import Path

import pytest

from scripts.ironman_jobs.ironman_advisory_operator import (
    configured_advisory_runner, owned_advisory_runner, prepare_owned_fixture, validate_advisory_result,
)
from scripts.ironman_jobs.ironman_authorization import Principal
from scripts.ironman_jobs.ironman_dynamic_request_store import DraftStore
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
