import asyncio

from tp_mcp.tools import plan_library_batch as batch


def test_new_relative_lab_places_week_two_and_replays(monkeypatch, tmp_path):
    anchor = "2027-01-04"
    title = "[MCP TEST] Relative calendar QA"
    plan_id = 123
    plan = {
        "ownerPersonId": 10, "planId": plan_id, "title": title,
        "isPublic": False, "price": None, "workoutCount": 0,
        "startDate": None, "weekCount": 0,
    }
    template = {
        "exerciseLibraryItemId": 20, "itemName": "Bike", "workoutTypeId": 2,
        "totalTimePlanned": 1.0, "structure": {"structure": [{}]},
    }
    writes = {}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def _get_user_data(self):
            return {"personId": 10}

    async def get(client, path):
        if "/workouts/" in path:
            date = path.split("/")[-2]
            return [writes[date]] if date in writes else []
        if path == f"/plans/v1/plans/{plan_id}":
            return plan
        if path.endswith("/items"):
            return [template]
        assert path == "/exerciselibrary/v2/libraries"
        return [{"exerciseLibraryId": 30}]

    async def insert(client, plan_id, directory, item, rows, existing):
        date = item["date"]
        if existing:
            return {"workout_id": existing, "created": False}
        assert date not in writes
        workout_id = 100 + len(writes)
        writes[date] = {
            "workoutId": workout_id, "workoutDay": date,
            "title": template["itemName"], "workoutTypeValueId": 2,
            "totalTimePlanned": 1.0, "structure": template["structure"],
        }
        plan.update(startDate=anchor, workoutCount=len(writes), weekCount=1)
        return {"workout_id": str(workout_id), "created": True}

    monkeypatch.setattr(batch, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(batch, "TPClient", Client)
    monkeypatch.setattr(batch, "_get", get)
    monkeypatch.setattr(batch, "_insert", insert)
    batch.register_relative_lab(plan_id, title, anchor, weeks=2)
    item = {"library_id": 30, "item_id": 20, "expected_title": "Bike"}
    items = [{**item, "week": 2, "day": 2}, {**item, "week": 1, "day": 0}]

    async def run():
        blocked = await batch.apply_library_batch(plan_id, title, items[:1], True, None)
        assert blocked["error_code"] == "FIRST_WORKOUT_REQUIRED"
        preview = await batch.apply_library_batch(plan_id, title, items, True, None)
        digest = preview["preview_digest"]
        assert not writes
        result = await batch.apply_library_batch(plan_id, title, items, False, digest)
        assert result["success"], result
        assert list(writes) == ["2027-01-04", "2027-01-13"]
        replay = await batch.apply_library_batch(plan_id, title, items, False, digest)
        assert replay["success"], replay
        assert [row["workout_id"] for row in replay["items"]] == [
            row["workout_id"] for row in result["items"]
        ]
        assert all(not row["created"] for row in replay["items"])

    asyncio.run(run())
