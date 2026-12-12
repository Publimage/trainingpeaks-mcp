"""MCP stdio process -> real Prefect API/process worker -> separate flow process.

One isolated pool/deployment uses the existing universal entrypoint. No six
previous in-process scenarios are replayed. All signing/provider state is lab-only.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from prefect.client.orchestration import get_client
from prefect.client.schemas.actions import DeploymentUpdate, WorkPoolCreate
from prefect.settings import PREFECT_API_URL
from test_ironman_authorization import signed
from test_ironman_prefect_runtime import prefect_runtime
from test_ironman_unified_plan_workout_adapter import workout

from scripts.ironman_jobs.ironman_unified_changeset_engine import digest
from scripts.ironman_jobs.ironman_unified_prefect_flow import unified_changeset_flow


def test_worker_domain_envelope_preserves_preview_without_privileged_parameters():
    import pytest

    from scripts.ironman_jobs.ironman_worker_runtime import validate_worker_command
    command = {"mode": "preview", "manifest": {}, "requested_targets": []}
    validate_worker_command(command)
    for injection in ({"ledger_path": "/tmp/elsewhere"}, {"principal": "admin"},
                      {"writers": {}}, {"mode": "publish"}):
        with pytest.raises(PermissionError, match="WORKER_COMMAND_SHAPE"):
            validate_worker_command({**command, **injection})


async def start_process_lab(tmp_path, *, advisory=None):
    repo = Path(__file__).parents[1]
    home = tmp_path / "lab"
    home.mkdir(mode=0o700)
    (home / "assertions").mkdir(mode=0o700)
    from scripts.ironman_jobs.ironman_unified_changeset_engine import Ledger
    Ledger(home / "execution.sqlite3").close()  # Explicit trusted host initialization, never request recovery.
    key = ed25519.Ed25519PrivateKey.generate()
    config = {"issuer": "https://synthetic-worker.invalid", "audience": "worker-lab",
        "required_scope": "ironman:operator", "administrators": ["test-admin"],
        "keys": {"test-key": {"algorithm": "EdDSA", "public_key_pem": key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()}}}
    def private(name, data):
        path = home / name
        path.write_text(data)
        path.chmod(0o600)
        return path
    private("trust.json", json.dumps(config))
    private("issuer.pem", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()).decode())
    private("control.json", "{}")
    with sqlite3.connect(home / "provider.sqlite3") as db:
        db.executescript("CREATE TABLE object(payload TEXT); CREATE TABLE writes(pid INTEGER);")
        db.execute("INSERT INTO object VALUES (?)", (json.dumps(workout(101)),))
    pool = "ironman-prefect-staging-process" if advisory is None else "ironman-advisory-synthetic-process"
    async with get_client() as api:
        await api.create_work_pool(WorkPoolCreate(name=pool, type="process"))
    deployment = await unified_changeset_flow.to_deployment(
        name="scoped-plan-preview-once" if advisory is None else "advisory-synthetic-once",
        work_pool_name=pool,
    )
    deployment_id = await deployment.apply()
    async with get_client() as api:
        await api.update_deployment(deployment_id, DeploymentUpdate(pull_steps=[
            {"prefect.deployments.steps.set_working_directory": {"directory": str(repo)}}]))
    private("deployment.id", str(deployment_id))
    private("pool.name", pool)
    worker_config = {"deployment_id": str(deployment_id), "flow_sha256": hashlib.sha256(
        (repo / "scripts/ironman_jobs/ironman_unified_prefect_flow.py").read_bytes()).hexdigest(),
        "draft_store": str(home / "drafts.sqlite3"), "ledger_path": str(home / "execution.sqlite3"),
        "trust_config": str(home / "trust.json"), "assertion_directory": str(home / "assertions"),
        "read_transport": "local", "revocation_max_age_seconds": 300,
        "enabled_write_kinds": ["plan.workout.patch"]}
    if advisory is not None:
        worker_config["advisory"] = advisory
    private("worker.json", json.dumps(worker_config))
    env = dict(os.environ, PREFECT_API_URL=str(PREFECT_API_URL.value()), IRONMAN_LAB_HOME=str(home),
               PREFECT_WORKER_QUERY_SECONDS="1", PREFECT_WORKER_PREFETCH_SECONDS="1",
               TP_MCP_SKIP_STARTUP_VALIDATION="1")
    env.pop("PREFECT_API_KEY", None)
    env.pop("IRONMAN_OPERATOR_WORKER_CONFIG", None)
    for variable, name in {"IRONMAN_OPERATION_DRAFT_STORE": "drafts.sqlite3",
        "IRONMAN_OPERATION_EXECUTION_LEDGER": "execution.sqlite3", "IRONMAN_REVIEW_TRUST_CONFIG": "trust.json",
        "IRONMAN_REVIEW_ASSERTION_DIRECTORY": "assertions"}.items():
        env[variable] = str(home / name)
    env.pop("IRONMAN_REVIEW_ASSERTION_FILE", None)
    bootstrap = home / "bootstrap"
    bootstrap.mkdir(mode=0o700)
    (bootstrap / "sitecustomize.py").write_text("from worker_process_fixture import install_worker; install_worker()\n")
    basepath = os.pathsep.join([str(repo / "tests"), str(repo / "src"), str(repo), env.get("PYTHONPATH", "")])
    env["PYTHONPATH"] = basepath
    worker_env = dict(env, PYTHONPATH=str(bootstrap) + os.pathsep + basepath,
                      IRONMAN_OPERATOR_WORKER_CONFIG=str(home / "worker.json"))
    log = (home / "worker.log").open("w")
    process = subprocess.Popen([sys.executable, "-c",
        "import asyncio; from prefect.workers.process import ProcessWorker; "
        f"asyncio.run(ProcessWorker(work_pool_name={pool!r}).start())"],
        cwd=repo, env=worker_env, stdout=log, stderr=subprocess.STDOUT)
    from types import SimpleNamespace
    return SimpleNamespace(repo=repo, home=home, key=key, config=config, private=private,
                           deployment_id=deployment_id, env=env, process=process, log=log)


def stop_process_lab(lab):
    lab.process.terminate()
    try:
        lab.process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        lab.process.kill()
        lab.process.wait(timeout=5)
    lab.log.close()


async def test_separate_mcp_and_prefect_worker_restore_trusted_context(prefect_runtime, tmp_path):
    lab = await start_process_lab(tmp_path)
    repo, home, config, key, private = lab.repo, lab.home, lab.config, lab.key, lab.private
    env, deployment_id, process = lab.env, lab.deployment_id, lab.process
    seen = []
    async def call(client, mode, payload):
        command = {"mode": mode, "manifest": payload, "requested_targets": [{"kind": "plan.workout.patch",
            "target": {"provider": "trainingpeaks", "owner_id": 2116886, "container_kind": "training_plan",
                       "container_id": 501, "resource_id": 101}}]}
        now = int(time.time())
        proof = {"iss": config["issuer"], "aud": config["audience"], "scope": config["required_scope"],
            # Each call here is a separately admitted operation. The transport
            # retransmission case holds intent stable in its dedicated test.
            "sub": "test-user", "jti": "ingress", "run_id": str(uuid4()), "iat": now - 1,
            "nbf": now - 1, "exp": now + 600, "command_sha256": digest(command)}
        private("ingress.jwt", signed(key, proof))
        result = await client.call_tool("tp_ironman_request", command)
        decoded = json.loads(result.content[0].text)
        seen.append(decoded)
        return decoded
    try:
        transport = stdio_client(StdioServerParameters(command=sys.executable,
            args=["-c", "from worker_process_fixture import run_mcp; run_mcp()"], env=env, cwd=repo))
        async with Client(transport, read_timeout_seconds=120) as client:
            before, after = workout(101), {**workout(101), "title": "Multiprocess reviewed"}
            draft = {"schema": "IRONMAN_OPERATION_INPUT_V1", "request_key": "separate-process-request",
                "items": [{"id": "patch01", "kind": "plan.workout.patch",
                    "target": {"provider": "trainingpeaks", "owner_id": 2116886, "container_kind": "training_plan",
                               "container_id": 501, "resource_id": 101}, "depends_on": [],
                    "before_sha256": digest(before), "payload": {"desired": after, "fields": ["title"]}}]}
            prepared = await call(client, "prepare", draft)
            assert not prepared.get("isError"), (prepared, (home / "worker.log").read_text()[-4000:])
            preview = await call(client, "preview_draft", {"schema": "IRONMAN_DRAFT_PREVIEW_INPUT_V1",
                "request_id": prepared["request_id"], "after_images": {"patch01": after}, "pinned_revision": "b" * 40})
            assert not preview.get("isError"), preview
            review = {"schema": "IRONMAN_REVIEW_INPUT_V1", "request_id": prepared["request_id"],
                "preview_sha256": preview["preview_sha256"], "reviewed_revision": "b" * 40,
                "approval_scope": "approved:worker-lab"}
            approved = await call(client, "approve_preview", review)
            review["approval_sha256"] = approved["approval_sha256"]
            assert (await call(client, "bind_execution", review))["state"] == "EXECUTION_BOUND"
            assert (await call(client, "execute_bound", review))["request_state"] == "WORK_COMPLETE"
            assert (await call(client, "execute_bound", review))["request_state"] == "WORK_COMPLETE"
            for flag in ("wrong_command", "wrong_origin", "omit_assertion", "stale_revocations"):
                private("control.json", json.dumps({flag: True}))
                if flag == "stale_revocations":
                    with sqlite3.connect(home / "drafts.sqlite3") as db:
                        db.execute("UPDATE authority_revocation_checkpoint SET observed_at=0")
                assert (await call(client, "prepare", draft))["isError"]
            private("control.json", "{}")
            (home / "worker.json").rename(home / "worker.off")
            assert (await call(client, "prepare", draft))["isError"]
        with sqlite3.connect(home / "provider.sqlite3") as db:
            pids = db.execute("SELECT pid FROM writes").fetchall()
            assert len(pids) == 1
            assert pids[0][0] not in {os.getpid(), process.pid, int((home / "mcp.pid").read_text())}
        async with get_client() as api:
            import asyncio

            from prefect.client.schemas.filters import FlowRunFilter, FlowRunFilterDeploymentId
            from prefect.client.schemas.sorting import FlowRunSort
            from prefect.states import Scheduled
            (home / "worker.off").rename(home / "worker.json")
            injected = await api.create_flow_run_from_deployment(deployment_id, parameters={
                "mode": "prepare", "manifest": draft, "requested_targets": [],
                "ledger_path": str(home / "forbidden.sqlite3")}, state=Scheduled())
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                injected = await api.read_flow_run(injected.id)
                if injected.state and injected.state.is_final():
                    break
                await asyncio.sleep(0.25)
            assert injected.state.is_failed()
            assert "WORKER_PRIVILEGED_PARAMETERS_FORBIDDEN" in injected.state.message
            assert not (home / "forbidden.sqlite3").exists()
            runs = await api.read_flow_runs(flow_run_filter=FlowRunFilter(
                deployment_id=FlowRunFilterDeploymentId(any_=[deployment_id])), limit=20, sort=FlowRunSort.ID_DESC)
            assert len(runs) == 12
            assert sum(run.state.is_completed() for run in runs) == 6
            assert sum(run.state.is_failed() for run in runs) == 6
            messages = "\n".join(run.state.message or "" for run in runs)
            for code in ("ASSERTION_COMMAND_MISMATCH", "ASSERTION_INVOCATION_MISMATCH",
                         "REVOCATIONS_MISSING_OR_STALE", "UNSAFE_AUTH_FILE"):
                assert code in messages
            for run in runs:
                if run.id == injected.id:
                    continue
                assert set(run.parameters) == {"mode", "manifest", "requested_targets"}
                assert "issuer.pem" not in json.dumps(run.parameters)
        print("MULTIPROCESS_PASS: distinct MCP/worker/flow PIDs; one synthetic PUT; six worker admission denials")
    finally:
        stop_process_lab(lab)


async def test_advisory_same_worker_same_identity_and_recovery_without_provider_writes(prefect_runtime, tmp_path):
    """Actual existing MCP -> signed dispatch -> Prefect process -> loopback test double."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from scripts.ironman_jobs.ironman_advisory_operator import prepare_owned_fixture
    from scripts.ironman_jobs.ironman_dynamic_request_store import DraftStore

    calls = []
    available = threading.Event()
    proposal = {"schema": "IRONMAN_MANAGER_PROPOSAL_V1", "authority": "ADVISORY_ONLY",
                "action": "clarify", "target_hint": None, "evidence_refs": [],
                "rationale": "Synthetic ambiguous request", "uncertainty": "No target",
                "questions": ["Which synthetic target?"]}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/version":
                value = {"version": "0.0.0-fixture"}
            elif self.path == "/api/tags":
                value = {"models": [{"name": "fixture-local:latest", "model": "fixture-local:latest",
                                     "digest": "a" * 64, "size": 1}]}
            else:
                self.send_error(404)
                return
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append((self.path, json.loads(raw)))
            if not available.is_set():
                self.send_error(503)
                return
            body = json.dumps({"model": "fixture-local", "done": True, "done_reason": "stop",
                               "message": {"role": "assistant", "content": json.dumps(proposal)}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    endpoint = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=endpoint.serve_forever, daemon=True)
    thread.start()
    lab = None
    try:
        lab = await start_process_lab(tmp_path, advisory={
            "endpoint": f"http://127.0.0.1:{endpoint.server_port}/api/chat",
            "model": "fixture-local", "timeout_seconds": 10, "expected_model_sha256": "a" * 64,
        })
        store = DraftStore(lab.home / "drafts.sqlite3")
        try:
            selector = prepare_owned_fixture(store, data_dir=lab.repo / "data",
                issuer=lab.config["issuer"], subject="test-user", request_key="advisory-fixture",
                context={"request": "synthetic ambiguous target"})
            foreign = prepare_owned_fixture(store, data_dir=lab.repo / "data",
                issuer=lab.config["issuer"], subject="other-user", request_key="advisory-fixture",
                context={"request": "other synthetic fixture"})
        finally:
            store.close()

        async def call(client, manifest, *, mode="advisory_resume", intent=None):
            command = {"mode": mode, "manifest": manifest, "requested_targets": []}
            now = int(time.time())
            proof = {"iss": lab.config["issuer"], "aud": lab.config["audience"],
                "scope": lab.config["required_scope"], "sub": "test-user", "jti": "ingress",
                "run_id": intent or str(uuid4()), "iat": now - 1, "nbf": now - 1,
                "exp": now + 600, "command_sha256": digest(command)}
            lab.private("ingress.jwt", signed(lab.key, proof))
            result = await client.call_tool("tp_ironman_request", command)
            return json.loads(result.content[0].text)

        transport = stdio_client(StdioServerParameters(command=sys.executable,
            args=["-c", "from worker_process_fixture import run_mcp; run_mcp()"], env=lab.env, cwd=lab.repo))
        async with Client(transport, read_timeout_seconds=120) as client:
            # Unknown owner is rejected before contacting the local model.
            assert (await call(client, foreign))["isError"]
            assert not calls
            # A stale/mismatched assertion cannot reach the journal or model.
            lab.private("control.json", json.dumps({"wrong_command": True}))
            assert (await call(client, selector))["isError"]
            assert not calls
            lab.private("control.json", "{}")
            intent = str(uuid4())
            waiting = await call(client, selector, intent=intent)
            assert waiting["request_state"] == "WAITING_MODEL", waiting
            assert waiting["provider_writes"] == 0 and not waiting["execution_authorized"]
            assert len(calls) == 1
            available.set()
            historical = await call(client, selector, intent=intent)
            assert historical["request_state"] == "DISPATCH_RESULT_REUSED"
            assert historical["historical_result"]["state"] == "WAITING_MODEL"
            assert len(calls) == 1
            status = await call(client, {"flow_run_id": historical["flow_run_id"]}, mode="read_status")
            assert status["request_state"] == "WAITING_MODEL" and status["receipt_verified"]
            assert not status["provider_readback_verified"]
            done = await call(client, selector)
            assert done["request_state"] == "PROPOSAL_READY" and done["attempt"] == 2, done
            assert done["proposal"] == proposal and done["request_sha256"] == selector["request_sha256"]
            assert done["model_ref"] == "ollama:sha256:" + "a" * 64
            assert len(calls) == 2
            replay = await call(client, selector)
            assert replay["request_state"] == "PROPOSAL_READY" and replay["reused"]
            assert len(calls) == 2
            assert all(path == "/api/chat" and body["model"] == "fixture-local" and "tools" not in body
                       for path, body in calls)
        with sqlite3.connect(lab.home / "provider.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 0
        with sqlite3.connect(lab.home / "drafts.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM preview_approvals").fetchone()[0] == 0
            assert db.execute("SELECT state FROM advisory_inference_attempts_v1 ORDER BY attempt").fetchall() == [
                ("WAITING_MODEL",), ("PROPOSAL_READY",)]
        with sqlite3.connect(lab.home / "execution.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM change_events").fetchone()[0] == 0
    finally:
        if lab is not None:
            stop_process_lab(lab)
        endpoint.shutdown()
        endpoint.server_close()
        thread.join(timeout=5)
