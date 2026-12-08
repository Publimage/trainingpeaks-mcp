"""Synthetic relocation tests; no deploy, provider or AI network call."""
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import yaml

from scripts.ironman_jobs.ironman_installation_profile import InstallationProfile
from scripts.ironman_jobs.ironman_prefect_dispatch import DispatchIdentity, PrefectProcessLauncher
from tp_mcp import bridge_tls
from tp_mcp.private_bridge import _load_config
from bridge_tls_fixture import tls_metadata

TEMPLATE = Path(__file__).parents[1] / "prefect" / "ironman-unified-changeset-v1.yaml"


def write_private(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path


def test_relocate_existing_deployment_only_host_coordinates(tmp_path):
    profile = InstallationProfile.from_host_file(write_private(tmp_path / "host.json", {
        "schema": "IRONMAN_INSTALLATION_PROFILE_V1",
        "work_pool_name": "internal-synthetic-pool",
        "source_directory": str(tmp_path / "relocated"),
    }))
    expected = yaml.safe_load(TEMPLATE.read_text())
    actual = profile.render_deployment(TEMPLATE)
    expected["pull"][0]["prefect.deployments.steps.set_working_directory"]["directory"] = str(profile.source_directory)
    expected["deployments"][0]["work_pool"]["name"] = profile.work_pool_name
    assert actual == expected
    assert yaml.safe_load(TEMPLATE.read_text())["deployments"][0]["work_pool"]["name"] != profile.work_pool_name
    assert actual["deployments"][0]["schedules"] == []
    assert actual["deployments"][0]["parameters"] == {"mode": "preview"}


@pytest.mark.parametrize("extra", [{"work_pool_name": "bad/pool"}, {"source_directory": "relative"}, {"writer": True}])
def test_bad_protected_profile_refused(tmp_path, extra):
    cfg = {"schema": "IRONMAN_INSTALLATION_PROFILE_V1", "work_pool_name": "valid",
           "source_directory": str(tmp_path), **extra}
    with pytest.raises(PermissionError):
        InstallationProfile.from_host_file(write_private(tmp_path / "host.json", cfg))


@pytest.mark.parametrize("mutate", ["pool", "entrypoint", "parameters"])
async def test_relocated_launcher_keeps_pins_before_allocation(monkeypatch, mutate):
    calls = []

    class API:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def read_deployment(self, *_):
            return SimpleNamespace(
                work_pool_name="other" if mutate == "pool" else "internal-synthetic-pool",
                entrypoint="other.py:flow" if mutate == "entrypoint" else
                "scripts/ironman_jobs/ironman_unified_prefect_flow.py:unified_changeset_flow",
                parameters={"ledger_path": "/untrusted"} if mutate == "parameters" else {},
            )

        async def create_flow_run_from_deployment(self, *_args, **_kwargs):
            calls.append("allocate")
            raise AssertionError("MUST_NOT_ALLOCATE")

    monkeypatch.setattr("prefect.client.orchestration.get_client", lambda: API())
    launcher = PrefectProcessLauncher(UUID(int=1), lambda *_: calls.append("issue"),
        resolve_identity=lambda _: DispatchIdentity("issuer", "fixture", "intent"),
        work_pool_name="internal-synthetic-pool")
    with pytest.raises(PermissionError, match="PREFECT_DEPLOYMENT_NOT_PINNED|PREFECT_PRIVILEGED_DEFAULTS_FORBIDDEN"):
        await launcher._dispatch({"mode": "prepare", "manifest": {}, "requested_targets": []})
    assert calls == []


async def test_relocated_pool_reaches_same_existing_allocation_boundary(monkeypatch):
    calls = []

    class API:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def read_deployment(self, *_):
            return SimpleNamespace(work_pool_name="internal-synthetic-pool", parameters={},
                entrypoint="scripts/ironman_jobs/ironman_unified_prefect_flow.py:unified_changeset_flow")

        async def create_flow_run_from_deployment(self, *_args, **kwargs):
            calls.append(kwargs["parameters"])
            raise ConnectionError("synthetic transport uncertainty")

    monkeypatch.setattr("prefect.client.orchestration.get_client", lambda: API())
    launcher = PrefectProcessLauncher(UUID(int=1), lambda *_: pytest.fail("issuer not reached"),
        resolve_identity=lambda _: DispatchIdentity("issuer", "fixture", "intent"),
        work_pool_name="internal-synthetic-pool")
    command = {"mode": "prepare", "manifest": {}, "requested_targets": []}
    result = await launcher._dispatch(command)
    assert calls == [command]
    assert result["request_state"] == "DISPATCH_UNCERTAIN"
    assert result["provider_retry_allowed"] is False


@pytest.mark.parametrize("origin", [
    "http://192.168.4.20:8787", "https://8.8.8.8:8787", "https://localhost:8787",
    "https://0.0.0.0:8787", "https://169.254.169.254:8787", "https://192.168.4.20:8787/v1/other",
    "https://user@192.168.4.20:8787", "https://192.168.4.20:8787?x=1",
    "https://192.168.4.20:8787#fragment", "https://192.168.4.20", "https://192.168.4.20:99999",
])
def test_unsafe_bridge_destination_denied_before_tls(tmp_path, monkeypatch, origin):
    cfg = {key: f"/synthetic/{key}" for key in ("ca_file", "cert_file", "key_file")}
    cfg["bridge_origin"] = origin
    monkeypatch.setenv("IRONMAN_PRIVATE_BRIDGE_TLS_CONFIG", str(write_private(tmp_path / "client.json", cfg)))
    monkeypatch.setattr(bridge_tls, "tls_context", lambda *_: pytest.fail("TLS not reached"))
    with pytest.raises(bridge_tls.BridgeTLSError, match="BRIDGE_PRIVATE_ORIGIN_REQUIRED"):
        bridge_tls.bridge_client_transport("https://10.0.0.2:8787/v1/unified-resource-read")


@pytest.mark.parametrize("origin", [None, "https://192.168.4.20:8787", "https://172.20.1.2:8787"])
def test_origin_and_tls_share_host_config_snapshot(tmp_path, monkeypatch, origin):
    cfg = {key: f"/synthetic/{key}" for key in ("ca_file", "cert_file", "key_file")}
    file_cfg = cfg if origin is None else {**cfg, "bridge_origin": origin}
    monkeypatch.setenv("IRONMAN_PRIVATE_BRIDGE_TLS_CONFIG", str(write_private(tmp_path / "client.json", file_cfg)))
    observed = []
    sentinel = object()

    def opener(value):
        observed.append(value)
        return sentinel

    monkeypatch.setattr(bridge_tls, "_client_opener", opener)
    default = "https://10.0.0.2:8787/v1/unified-resource-read"
    assert bridge_tls.bridge_client_transport(default) == (sentinel, default if origin is None else origin + "/v1/unified-resource-read")
    assert observed == [cfg]
    if origin is not None:
        with pytest.raises(bridge_tls.BridgeTLSError, match="BRIDGE_RELOCATED_ROUTE_REQUIRED"):
            bridge_tls.bridge_client_opener()
    assert observed == [cfg]


@pytest.mark.parametrize("host,source", [
    ("192.168.4.20", "192.168.4.21"), ("172.20.1.2", "172.20.1.3"), ("127.0.0.1", "127.0.0.1"),
])
def test_private_listener_keeps_exact_network_and_mtls_policy(tmp_path, host, source):
    tls = tls_metadata()
    path = write_private(tmp_path / "bridge.json", {
        "host": host, "port": 8787, "allowed_sources": [source], "result_writer_sources": [source],
        "allowed_athletes": ["123"], "max_window_days": 21, "tls": tls,
    })
    cfg = _load_config(path)
    assert cfg["host"] == host and cfg["allowed_sources"] == {source} and cfg["tls"] == tls
    assert not cfg["allowed_unified_reads"]


@pytest.mark.parametrize("host,source", [
    ("0.0.0.0", "192.168.4.21"), ("8.8.8.8", "192.168.4.21"),
    ("192.168.4.20", "0.0.0.0"), ("192.168.4.20", "192.168.4.0/24"),
    ("192.168.4.20", "10.fake"), ("192.168.4.20", "8.8.8.8"),
])
def test_listener_refuses_public_wildcard_or_nonliteral_sources(tmp_path, host, source):
    path = write_private(tmp_path / "bridge.json", {
        "host": host, "port": 8787, "allowed_sources": [source], "result_writer_sources": [source],
        "allowed_athletes": ["123"], "max_window_days": 21, "tls": tls_metadata(),
    })
    with pytest.raises(RuntimeError, match="PRIVATE_BIND_REQUIRED|PRIVATE_SOURCE_ALLOWLIST_REQUIRED"):
        _load_config(path)
