"""Relocation and private-file boundary for the existing receipt sinks/readers."""
import json
from pathlib import Path

import pytest

from bridge_tls_fixture import tls_metadata
from scripts.ironman_jobs import prefect_admin_result_read_20261016 as admin_reader
from tp_mcp import private_bridge
from tp_mcp.bridge_result_storage import parse_result_storage, read_private_receipt, store_result_pair
from tp_mcp.tools import radar as radar_reader


@pytest.fixture
def relocated(tmp_path, monkeypatch):
    radar_dir, admin_dir = tmp_path / "radar", tmp_path / "admin"
    radar_dir.mkdir(mode=0o700)
    admin_dir.mkdir(mode=0o700)
    raw = {"host": "192.168.10.2", "port": 8787,
           "allowed_sources": ["192.168.10.3"], "result_writer_sources": ["192.168.10.3"],
           "allowed_athletes": ["123"], "max_window_days": 21, "tls": tls_metadata(),
           "result_storage": {"radar_directory": str(radar_dir), "admin_directory": str(admin_dir),
                              "admin_source_host": "internal-synthetic-manager"}}
    path = tmp_path / "bridge.json"
    path.write_text(json.dumps(raw))
    path.chmod(0o600)
    monkeypatch.setenv("IRONMAN_PRIVATE_BRIDGE_CONFIG", str(path))
    monkeypatch.setattr(private_bridge, "RADAR_RESULT_DIR", tmp_path / "legacy-radar")
    monkeypatch.setattr(private_bridge, "ADMIN_RESULT_DIR", tmp_path / "legacy-admin")
    monkeypatch.setattr(radar_reader, "RADAR_RESULT_DIR", tmp_path / "legacy-radar")
    monkeypatch.setattr(admin_reader, "LATEST", tmp_path / "legacy-admin" / "latest.json")
    return private_bridge._load_config(), radar_dir, admin_dir, path


def radar():
    return {"schema": "IRONMAN_COACHING_RADAR_V1", "athlete_id": "123", "as_of": "2026-01-02",
            "trainingpeaks_writes": 0, "status": "SYNTHETIC"}


def admin():
    return {"schema": "IRONMAN_PREFECT_ADMIN_RESULT_V1", "job_id": "fixture-status-001",
            "operation": "status", "state": "COMPLETED", "source_host": "internal-synthetic-manager",
            "trainingpeaks_writes": 0, "details": {"prefect_server": "active",
                "access_token": "DEMO_PRIVATE_TOKEN", "nested": {"client_secret": "DEMO_SECRET",
                "status": "Bearer DEMO_BEARER"}}}


async def test_existing_sinks_and_readers_share_protected_relocated_profile(relocated, capsys):
    config, radar_dir, admin_dir, _ = relocated
    assert private_bridge._persist_radar_result(radar(), config)["stored"]
    assert private_bridge._persist_admin_result(admin(), config)["stored"]
    assert await radar_reader.tp_get_coaching_radar("123") == radar()
    assert admin_reader.main() == 0
    captured = capsys.readouterr().out
    assert "PREFECT_ADMIN_RESULT_READ_PASS" in captured
    assert "DEMO_PRIVATE_TOKEN" not in captured and "DEMO_SECRET" not in captured and "DEMO_BEARER" not in captured
    for directory, filenames in [(radar_dir, ["latest_123.json", "radar_123_2026-01-02.json"]),
                                 (admin_dir, ["latest.json", "fixture-status-001.json"])]:
        for name in filenames:
            assert (directory / name).stat().st_mode & 0o777 == 0o600
        assert not list(directory.glob(".ironman-result-*"))
    assert not private_bridge.RADAR_RESULT_DIR.exists() and not private_bridge.ADMIN_RESULT_DIR.exists()
    assert (admin_dir / "latest.json").read_bytes() == (admin_dir / "fixture-status-001.json").read_bytes()


@pytest.mark.parametrize("as_of", ["2026-02-31", "20260102", "2026/01/02", "../fixture", "2026-01-02/"])
def test_malformed_date_cannot_select_receipt_path(relocated, as_of):
    config, radar_dir, _, _ = relocated
    with pytest.raises(ValueError, match="RADAR_RESULT_AS_OF_REQUIRED"):
        private_bridge._persist_radar_result({**radar(), "as_of": as_of}, config)
    assert not list(radar_dir.iterdir())


def test_wrong_logical_admin_source_rejected_before_receipt_write(relocated):
    config, _, admin_dir, _ = relocated
    with pytest.raises(ValueError, match="ADMIN_RESULT_SOURCE_HOST_INVALID"):
        private_bridge._persist_admin_result({**admin(), "source_host": "ironman-prefect-staging"}, config)
    assert not list(admin_dir.iterdir())


@pytest.mark.parametrize("kind", ["relative", "same", "symlink", "nonprivate", "nested"])
def test_invalid_directory_profile_fails_closed(relocated, tmp_path, kind):
    _, radar_dir, admin_dir, _ = relocated
    path = admin_dir
    if kind == "relative":
        path = Path("relative")
    elif kind == "same":
        path = radar_dir
    elif kind == "symlink":
        path = tmp_path / "linked"
        path.symlink_to(admin_dir, target_is_directory=True)
    elif kind == "nonprivate":
        path.chmod(0o755)
    elif kind == "nested":
        path = radar_dir / "nested"
        path.mkdir(mode=0o700)
    with pytest.raises((PermissionError, OSError)):
        parse_result_storage({"radar_directory": str(radar_dir), "admin_directory": str(path),
                              "admin_source_host": "fixture"})


async def test_missing_explicit_profile_never_falls_back_to_old_receipt(relocated):
    config, _, _, path = relocated
    private_bridge._persist_radar_result(radar(), config)
    path.unlink()
    assert (await radar_reader.tp_get_coaching_radar("123"))["error_code"] == "RADAR_STATE_ERROR"
    with pytest.raises(PermissionError, match="RESULT_STORAGE_CONFIG_MISSING"):
        admin_reader.main()


def test_symlink_or_unsafe_latest_refuses_both_replacements(tmp_path):
    directory = tmp_path / "sink"
    directory.mkdir(mode=0o700)
    victim = tmp_path / "victim"
    victim.write_text("unchanged")
    latest = directory / "latest.json"
    latest.symlink_to(victim)
    with pytest.raises(PermissionError, match="RESULT_FILE_UNSAFE"):
        store_result_pair(directory, "history.json", "latest.json", {"test": 1}, 10000)
    assert victim.read_text() == "unchanged" and not (directory / "history.json").exists()
    with pytest.raises(PermissionError, match="RESULT_FILE_UNSAFE"):
        read_private_receipt(directory, "latest.json", 10000)


def test_existing_world_readable_result_is_not_silently_repaired(tmp_path):
    directory = tmp_path / "sink"
    directory.mkdir(mode=0o700)
    target = directory / "latest.json"
    target.write_text("{}")
    target.chmod(0o644)
    with pytest.raises(PermissionError, match="RESULT_FILE_UNSAFE"):
        store_result_pair(directory, "history.json", "latest.json", {"test": 1}, 10000)
    assert target.stat().st_mode & 0o777 == 0o644 and not (directory / "history.json").exists()
