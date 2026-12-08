from __future__ import annotations

import json

import pytest

from tp_mcp.tools import radar


@pytest.mark.asyncio
async def test_radar_latest_readback(tmp_path, monkeypatch):
    monkeypatch.setattr(radar, "RADAR_RESULT_DIR", tmp_path)
    monkeypatch.delenv("IRONMAN_PRIVATE_BRIDGE_CONFIG", raising=False)
    monkeypatch.setattr("tp_mcp.bridge_result_storage.DEFAULT_BRIDGE_CONFIG", tmp_path / "no-config.json")
    tmp_path.chmod(0o700)
    payload = {
        "schema": "IRONMAN_COACHING_RADAR_V1",
        "athlete_id": 900000001,
        "as_of": "2026-10-16",
        "trainingpeaks_writes": 0,
        "alerts": [],
    }
    receipt = tmp_path / "latest_900000001.json"
    receipt.write_text(json.dumps(payload))
    receipt.chmod(0o600)
    result = await radar.tp_get_coaching_radar("900000001")
    assert result == payload
    # The producer has always persisted receipts as owner-only files.
    # The reader must reject an unsafe legacy file, not silently repair it.
    receipt.chmod(0o644)
    denied = await radar.tp_get_coaching_radar("900000001")
    assert denied["error_code"] == "RADAR_STATE_ERROR"
    assert receipt.stat().st_mode & 0o777 == 0o644


@pytest.mark.asyncio
async def test_radar_invalid_athlete():
    result = await radar.tp_get_coaching_radar("abc")
    assert result["isError"] is True
    assert result["error_code"] == "VALIDATION_ERROR"
