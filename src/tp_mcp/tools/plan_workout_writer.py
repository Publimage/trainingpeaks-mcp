"""Provider primitives shared by the reviewed and library-driven plan editors."""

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
    if not ({"description", "structure"} & fields_after.keys()):
        return
    proposed = {**current, **fields_after}
    assert_exercise_media_ready(
        proposed.get("description"),
        sport=normalize_media_sport(proposed.get("workoutTypeValueId")),
        surface=surface,
        title=str(proposed.get("title") or ""),
        structure=proposed.get("structure"),
    )


async def put_plan_workout(client: Any, plan_id: int, workout_id: int, payload: dict[str, Any]) -> Any:
    return await client._request(
        "PUT", f"/plans/v1/plans/{plan_id}/workouts/{workout_id}",
        json=payload, _retry_on_401=False,
    )
