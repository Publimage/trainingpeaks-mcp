"""Read-only reviewed plan transfer manifest preview smoke tests."""
from __future__ import annotations

import json

import pytest

from scripts.ironman_jobs import plan_transfer_manifest_preview as preview


def test_manifest_scoped_and_no_cli_or_writer():
    m = preview._manifest()
    assert m["owner_id"] == 2116886
    assert m["source_plan_id"] == 685173
    assert m["athlete_id"] == 4480273
    assert m["start_date"] == "2026-11-30"
    assert m["visible_through"] == "2026-11-29"
    assert m["operation"] == "PREVIEW_ONLY"


@pytest.mark.asyncio
async def test_preview_only_and_correct_target(monkeypatch, capsys):
    args = {}
    async def mock_copy(**kwargs):
        args.update(kwargs)
        return {"status": "PREVIEW", "source_digest": "a" * 64, "ready": False,
                "counts": {"classic": 249, "strength": 27, "note": 31, "attachment": 3},
                "collisions": [{"kind": "note", "id": "1", "date": "2026-11-30"}]}
    monkeypatch.setattr(preview, "tp_copy_training_plan_to_athlete", mock_copy)
    monkeypatch.setattr(preview.sys, "argv", ["plan_transfer_manifest_preview.py"])
    assert await preview.main() == 0
    assert args["athlete_id"] == 4480273 and args["plan_id"] == 685173
    assert args["execute"] is False
    assert len(args["protected_notes"]) == 6
    assert len(args["protected_events"]) == 1
    assert args["protected_events"][0]["id"] == 41281972
    printed = json.loads(capsys.readouterr().out)
    assert printed["provider_writes"] == 0 and printed["collision_count"] == 1
