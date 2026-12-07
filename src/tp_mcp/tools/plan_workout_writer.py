"""Provider primitives shared by the reviewed workout editors."""

from typing import Any

from tp_mcp.tools.exercise_media_gate import assert_exercise_media_ready, normalize_media_sport


def stable(obj: Any) -> Any:
    """Ignore provider-maintained modification timestamps during readback."""
    if isinstance(obj, dict):
        return {key: stable(value) for key, value in obj.items()
                if key not in {"lastModifiedDate", "lastModified", "modifiedAt"}}
    if isinstance(obj, list):
        return [stable(value) for value in obj]
    return obj


def validate_reviewed_media_delta(
    current: dict[str, Any], fields_after: dict[str, Any], *, surface: str,
) -> None:
    if not ({"description", "structure", "structuredWorkout"} & fields_after.keys()):
        return
    proposed = {**current, **fields_after}
    assert_exercise_media_ready(
        proposed.get("description"),
        sport=normalize_media_sport(proposed.get("workoutTypeValueId")),
        surface=surface,
        title=str(proposed.get("title") or ""),
        structure=proposed.get("structure") or proposed.get("structuredWorkout"),
    )


async def put_plan_workout(client: Any, plan_id: int, workout_id: int, payload: dict[str, Any]) -> Any:
    return await client._request(
        "PUT", f"/plans/v1/plans/{plan_id}/workouts/{workout_id}",
        json=payload, _retry_on_401=False,
    )


def athlete_workout_path(athlete_id: int, workout_id: int | str) -> str:
    return f"/fitness/v6/athletes/{athlete_id}/workouts/{workout_id}"


async def put_athlete_workout(
    client: Any, athlete_id: int, workout_id: int | str, payload: dict[str, Any], *, retry_auth: bool,
) -> Any:
    path = athlete_workout_path(athlete_id, workout_id)
    if retry_auth:
        return await client.put(path, json=payload)
    return await client._request("PUT", path, json=payload, _retry_on_401=False)
