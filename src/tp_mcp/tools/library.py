"""Workout library tools: templates, scheduling."""

import json
import logging
from contextlib import suppress
from typing import Any

from pydantic import ValidationError

from tp_mcp.client import TPClient
from tp_mcp.client.context import athlete_override
from tp_mcp.tools._validation import WorkoutIdInput, format_validation_error
from tp_mcp.tools.exercise_media_gate import (
    ExerciseMediaGateError,
    assert_exercise_description_preserved,
    assert_exercise_media_ready,
    normalize_media_sport,
)
from tp_mcp.tools.organization import (
    create_native_strength_library_item,
    get_native_strength_library_item,
    get_native_strength_library_items,
    rename_native_strength_library_item,
    schedule_native_strength_template,
)

logger = logging.getLogger("tp-mcp")


def _step_intensity(step: dict[str, Any]) -> float | None:
    """The bar height value for a step: the target's maxValue, falling back to
    minValue when only a floor is set (e.g. `{"minValue": 55}`). None when the
    step has no numeric target (→ flat bar)."""
    targets = step.get("targets") or []
    if not targets:
        return None
    t = targets[0]
    v = t.get("maxValue")
    if v is None:
        v = t.get("minValue")
    return v if isinstance(v, (int, float)) else None


def _compute_native_polyline(blocks: list[dict[str, Any]]) -> list[list[float]]:
    """Rectangular-bar preview polyline from a native structure block list.

    y is NORMALISED so the structure's highest target = 1.0 (HAR-verified
    against TP's own web-UI preview: e.g. a percentOfFtp item with targets up to
    102% renders 65% as 0.637 and 90% as 0.882). This relative scaling is
    intensity-metric AGNOSTIC — it is correct for percentOf* targets AND for
    absolute watts/pace, whereas a fixed `maxValue / 100` produced 2.5-tall bars
    for an absolute-watt target and could exceed 1.0 for any >100% step.
    t is normalised to total length (duration or distance — units cancel);
    repetition blocks expand into per-rep bars."""
    # Expand to a flat list of (length, intensity) per step instance.
    spans: list[tuple[float, float | None]] = []
    total = 0.0
    for b in blocks:
        reps = int(b["length"]["value"]) if b.get("type") == "repetition" else 1
        for _ in range(reps):
            for s in b.get("steps", []):
                ln = s.get("length", {}).get("value", 0) or 0
                spans.append((ln, _step_intensity(s)))
                total += ln
    ymax = max((y for _, y in spans if isinstance(y, (int, float)) and y > 0),
               default=0.0)
    if total <= 0 or ymax <= 0:
        return []
    poly: list[list[float]] = []
    pos = 0.0
    for ln, y in spans:
        yn = round(y / ymax, 4) if isinstance(y, (int, float)) and y > 0 else 0
        t0 = pos / total
        pos += ln
        t1 = pos / total
        poly.append([round(t0, 4), 0])
        poly.append([round(t0, 4), yn])
        poly.append([round(t1, 4), yn])
        poly.append([round(t1, 4), 0])
    return poly


def _ensure_structure_preview(structure: Any) -> Any:
    """Library create/update store the structure as-is and do NOT build the
    preview fields, so templates saved this way render without a structure
    thumbnail in TP (HAR-verified: a raw API create without `polyline` reads
    back with no polyline — TP never backfills it server-side). Backfill the two
    missing pieces: `primaryIntensityTargetOrRange` and `polyline` (the preview
    graph). Only touches a native structure (dict with a "structure" block
    list); anything else is returned untouched. Returns a shallow COPY — the
    caller's dict is never mutated in place."""
    if not isinstance(structure, dict):
        return structure
    blocks = structure.get("structure")
    if not isinstance(blocks, list) or not blocks:
        return structure
    out = dict(structure)               # copy — do not mutate the caller's dict
    out.setdefault("primaryIntensityTargetOrRange", "range")
    if not out.get("polyline"):
        poly = _compute_native_polyline(blocks)
        if poly:
            out["polyline"] = poly
    return out



def build_native_repeat_structure(
    groups: list[dict[str, Any]],
    *,
    length_metric: str,
    intensity_metric: str,
) -> dict[str, Any]:
    """Compile any normalized workout into native TP steps and repeat groups.

    Each group has count (positive integer) and ordered native steps. A
    recovery in a repeated block is repeated after *every* work interval,
    including the final interval. Source prescriptions decide whether a
    recovery step exists; the compiler never silently drops one.
    """
    if length_metric not in ("distance", "duration"):
        raise ValueError("BUILDER_UNSUPPORTED_LENGTH_METRIC")
    if not groups:
        raise ValueError("BUILDER_EMPTY_GROUPS")
    axis_unit = "meter" if length_metric == "distance" else "second"
    blocks: list[dict[str, Any]] = []
    axis: int | float = 0
    for group in groups:
        count = group.get("count")
        steps = group.get("steps")
        if type(count) is not int or count < 1 or not isinstance(steps, list) or not steps:
            raise ValueError("BUILDER_INVALID_GROUP")
        distance_or_time: int | float = 0
        for step in steps:
            length = step.get("length") if isinstance(step, dict) else None
            if not isinstance(length, dict):
                raise ValueError("BUILDER_INVALID_STEP")
            value = length.get("value")
            unit = length.get("unit")
            if not isinstance(value, (int, float)) or value <= 0 or unit not in ("meter", "second"):
                raise ValueError("BUILDER_INVALID_LENGTH")
            if not step.get("targets") or not isinstance(step.get("name"), str) or not step["name"]:
                raise ValueError("BUILDER_MISSING_TARGET_OR_NAME")
            if step.get("intensityClass") == "rest" and unit == "second" and step["name"] == "Recover":
                raise ValueError("BUILDER_RECOVERY_NOT_LOCALIZED")
            if unit == axis_unit:
                distance_or_time += value
            elif length_metric == "duration":
                raise ValueError("BUILDER_UNEXPECTED_DISTANCE_IN_TIMED_WORKOUT")
        if distance_or_time <= 0:
            raise ValueError("BUILDER_GROUP_WITHOUT_AXIS_LENGTH")
        next_axis = axis + count * distance_or_time
        blocks.append({
            "type": "repetition" if count > 1 else "step",
            "length": {"value": count, "unit": "repetition"},
            "steps": [dict(step) for step in steps],
            "begin": axis,
            "end": next_axis,
        })
        axis = next_axis
    structure: dict[str, Any] = {
        "structure": blocks,
        "primaryLengthMetric": length_metric,
        "primaryIntensityMetric": intensity_metric,
        "primaryIntensityTargetOrRange": "range",
    }
    if length_metric == "distance":
        spans = []
        for block in blocks:
            for _ in range(block["length"]["value"]):
                for step in block["steps"]:
                    if step["length"]["unit"] == "meter":
                        spans.append((step["length"]["value"], _step_intensity(step)))
        highest = max((value for _, value in spans if isinstance(value, (int, float)) and value > 0), default=0)
        position: int | float = 0
        poly = []
        if highest <= 0 or sum(length for length, _ in spans) != axis:
            raise ValueError("BUILDER_INVALID_DISTANCE_PREVIEW")
        for length, value in spans:
            left = round(position / axis, 4)
            position += length
            right = round(position / axis, 4)
            y = round(value / highest, 4) if isinstance(value, (int, float)) and value > 0 else 0
            poly.extend([[left, 0], [left, y], [right, y], [right, 0]])
        structure["visualizationDistanceUnit"] = "meter"
        structure["polyline"] = poly
    return _ensure_structure_preview(structure)


def audit_native_repeat_structure(
    groups: list[dict[str, Any]],
    result: dict[str, Any],
    *,
    length_metric: str,
    intensity_metric: str,
) -> dict[str, Any]:
    """Fail closed if a compiled workout loses final rests or splits a repeat."""
    expected = build_native_repeat_structure(
        groups, length_metric=length_metric, intensity_metric=intensity_metric,
    )
    if not isinstance(result, dict):
        raise ValueError("BUILDER_INVALID_RESULT")
    for key in ("structure", "primaryLengthMetric", "primaryIntensityMetric",
                "primaryIntensityTargetOrRange", "polyline"):
        if result.get(key) != expected.get(key):
            raise ValueError("BUILDER_DRIFT_" + key.upper())
    return {
        "groups": len(groups),
        "axis_length": expected["structure"][-1]["end"],
        "native_rest_events": sum(
            group["count"] * sum(step.get("intensityClass") == "rest"
                                 for step in group["steps"])
            for group in groups
        ),
    }



def _normalize_native_swim_groups(
    swim_groups: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert swim prescription data to the single generic step-group format."""
    groups = []
    for group in swim_groups:
        n = group["count"]
        metres = group["metres"]
        recovery = group.get("recovery", 0)
        if type(n) is not int or n < 1 or type(metres) is not int or metres < 1:
            raise ValueError("SWIM_GROUP_INVALID_DOSE")
        if not isinstance(recovery, (int, float)) or recovery < 0:
            raise ValueError("SWIM_GROUP_INVALID_RECOVERY")
        rpe = group["rpe"]
        if len(rpe) != 2 or rpe[0] > rpe[1]:
            raise ValueError("SWIM_GROUP_INVALID_RPE")
        steps = [{
            "name": group["name"],
            "length": {"value": metres, "unit": "meter"},
            "targets": [{"minValue": rpe[0], "maxValue": rpe[1]}],
            "intensityClass": group["klass"],
            "openDuration": False,
        }]
        if n > 1 and recovery > 0:
            steps.append({
                "name": "Recupero",
                "length": {"value": recovery, "unit": "second"},
                "targets": [{"minValue": 0, "maxValue": 0}],
                "intensityClass": "rest",
                "openDuration": False,
            })
        groups.append({"count": n, "steps": steps})
    return groups


def build_native_swim_structure(
    swim_groups: list[dict[str, Any]],
) -> dict[str, Any]:
    """Shared distance/RPE swim compilation for every training-plan product."""
    return build_native_repeat_structure(
        _normalize_native_swim_groups(swim_groups),
        length_metric="distance", intensity_metric="rpe",
    )


def audit_native_swim_structure(
    swim_groups: list[dict[str, Any]],
    structure: dict[str, Any],
) -> dict[str, Any]:
    """Product-independent swim audit, including full final recoveries."""
    normalized = _normalize_native_swim_groups(swim_groups)
    result = audit_native_repeat_structure(
        normalized, structure, length_metric="distance", intensity_metric="rpe",
    )
    return {
        "swim_groups": result["groups"],
        "native_rest_groups": result["native_rest_events"],
        "native_metres": result["axis_length"],
    }


async def tp_get_libraries() -> dict[str, Any]:
    """List all workout library folders.

    Returns:
        Dict with libraries list.
    """
    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        endpoint = "/exerciselibrary/v2/libraries"
        response = await client.get(endpoint)

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        data = response.data if isinstance(response.data, list) else []
        libraries = [
            {
                "id": lib.get("exerciseLibraryId", lib.get("id")),
                # v2 libraries endpoint returns "libraryName"/"isDefaultContent";
                # keep the old keys as fallbacks for safety.
                "name": lib.get("libraryName", lib.get("name", "")),
                "is_default": lib.get("isDefaultContent", lib.get("isDefault", False)),
                "owner_name": lib.get("ownerName"),
                # The v2 libraries endpoint usually omits an item count; read it
                # if present, otherwise fall back to 0.
                "item_count": lib.get("itemCount", 0),
                "owner_id": lib.get("ownerId"),
            }
            for lib in data
        ]

        return {"libraries": libraries, "count": len(libraries)}


async def tp_get_library_items(
    library_id: str, native_strength: bool = False,
    full_details: bool = False, offset: int = 0, limit: int | None = None,
) -> dict[str, Any]:
    """List templates in a workout library; optionally return paginated full detail.

    Args:
        library_id: Library ID.

    Returns:
        Dict with library items list.
    """
    try:
        validated = WorkoutIdInput(workout_id=library_id)
    except (ValidationError, ValueError) as e:
        msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": msg,
        }

    if (type(offset) is not int or offset < 0
            or (limit is not None and (type(limit) is not int or limit <= 0))):
        return {"isError": True, "error_code": "VALIDATION_ERROR",
                "message": "Offset must be non-negative and limit positive."}
    # A default page size bounds the response, not the number of available models.
    if full_details and limit is None:
        limit = 25

    async with TPClient() as client:
        if native_strength:
            if not full_details and offset == 0 and limit is None:
                return await get_native_strength_library_items(client, int(validated.workout_id))
            return await get_native_strength_library_items(
                client, int(validated.workout_id), full_details=full_details,
                offset=offset, limit=limit,
            )
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        endpoint = f"/exerciselibrary/v2/libraries/{validated.workout_id}/items"
        response = await client.get(endpoint)

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        if not isinstance(response.data, list):
            return {"isError": True, "error_code": "API_ERROR",
                    "message": "Unexpected classic library response."}
        data = response.data
        items = data if full_details else [
            {
                "id": item.get("exerciseLibraryItemId", item.get("id")),
                "name": item.get("itemName", item.get("name", "")),
                "sport": item.get("workoutTypeId"),
                "duration": item.get("totalTimePlanned"),
                "tss": item.get("tssPlanned"),
            }
            for item in data
        ]

        if full_details or offset or limit is not None:
            try:
                items.sort(key=lambda row: int(str(row.get("exerciseLibraryItemId", row.get("id")))))
            except (TypeError, ValueError, AttributeError):
                return {"isError": True, "error_code": "PROVIDER_DRIFT",
                        "message": "Library item has invalid identity."}
            total = len(items)
            end = total if limit is None else offset + limit
            page = items[offset:end]
            return {"items": page, "count": len(page), "library_id": validated.workout_id,
                    "total_count": total, "next_offset": end if end < total else None}
        return {
            "items": items,
            "count": len(items),
            "library_id": validated.workout_id,
        }


async def tp_get_library_item(library_id: str, item_id: str) -> dict[str, Any]:
    """Get full classic or native Strength template details including structure.

    Args:
        library_id: Library ID.
        item_id: Library item ID.

    Returns:
        Dict with item details.
    """
    try:
        lib_validated = WorkoutIdInput(workout_id=library_id)
        item_validated = WorkoutIdInput(workout_id=item_id)
    except (ValidationError, ValueError) as e:
        msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": msg,
        }

    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        # Get all items and find the specific one
        endpoint = f"/exerciselibrary/v2/libraries/{lib_validated.workout_id}/items"
        response = await client.get(endpoint)

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        data = response.data if isinstance(response.data, list) else []

        for item in data:
            iid = item.get("exerciseLibraryItemId", item.get("id"))
            if iid == item_validated.workout_id:
                return {"item": item}

        if not isinstance(response.data, list):
            return {"isError": True, "error_code": "API_ERROR",
                    "message": "Unexpected classic library response."}
        return await get_native_strength_library_item(
            client, lib_validated.workout_id, item_validated.workout_id,
        )


async def tp_create_library(name: str) -> dict[str, Any]:
    """Create a workout library folder.

    Args:
        name: Library name.

    Returns:
        Dict with confirmation or error.
    """
    if not name or not name.strip():
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": "Library name must not be empty.",
        }

    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        # TP expects "libraryName" and the owner's personId, not "name".
        owner_id = None
        user_data = await client._get_user_data()
        if user_data:
            owner_id = user_data.get("personId")

        endpoint = "/exerciselibrary/v1/libraries"
        payload: dict[str, Any] = {"libraryName": name.strip()}
        if owner_id is not None:
            payload["ownerId"] = owner_id
        response = await client.post(endpoint, json=payload)

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        lib_id = None
        if isinstance(response.data, dict):
            lib_id = response.data.get("exerciseLibraryId", response.data.get("id"))

        return {
            "success": True,
            "library_id": lib_id,
            "name": name.strip(),
        }


async def tp_delete_library(library_id: str) -> dict[str, Any]:
    """Delete a workout library folder and all its templates.

    Args:
        library_id: Library ID.

    Returns:
        Dict with confirmation or error.
    """
    try:
        validated = WorkoutIdInput(workout_id=library_id)
    except (ValidationError, ValueError) as e:
        msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": msg,
        }

    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        endpoint = f"/exerciselibrary/v1/libraries/{validated.workout_id}"
        response = await client.delete(endpoint)

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        return {
            "success": True,
            "message": f"Library {validated.workout_id} deleted.",
        }


async def tp_create_library_item(
    library_id: str,
    name: str,
    sport_family_id: int | None = None,
    sport_type_id: int | None = None,
    duration_hours: float | None = None,
    tss: float | None = None,
    description: str | None = None,
    structure: dict[str, Any] | None = None,
    distance_meters: float | None = None,
    *,
    strength_blocks: list[dict[str, Any]] | None = None,
    strength_duration_seconds: int | None = None,
    seed_library_id: str | None = None,
    seed_item_id: str | None = None,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Save a classic or native Strength template to a library.

    Args:
        library_id: Library ID.
        name: Template name.
        sport_family_id: Sport ID (e.g. 2 = Bike; see tp_get_workout_types).
        sport_type_id: Sport subtype ID (e.g. 3 = Road Bike).
        duration_hours: Optional duration in hours.
        tss: Optional planned TSS.
        description: Optional description.
        structure: Optional interval structure (nested object, NOT string).
        distance_meters: Optional planned distance in meters (non-negative).

    Returns:
        Dict with confirmation or error.
    """
    try:
        lib_validated = WorkoutIdInput(workout_id=library_id)
    except (ValidationError, ValueError) as e:
        msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": msg,
        }

    if strength_blocks is not None:
        if (
            not isinstance(strength_blocks, list) or not strength_blocks
            or type(strength_duration_seconds) is not int or strength_duration_seconds <= 0
            or not isinstance(name, str) or not name.strip()
            or (description is not None and (not isinstance(description, str) or len(description) > 1000))
            or not seed_library_id or not seed_item_id
            or any(value is not None for value in (
                sport_family_id, sport_type_id, duration_hours, tss, structure, distance_meters,
            ))
        ):
            return {"isError": True, "error_code": "VALIDATION_ERROR",
                    "message": "Native Strength requires blocks, title and positive duration in seconds. "
                               "Provide both seed IDs, use native fields and limit instructions to 1000 characters."}
        try:
            seed_library = WorkoutIdInput(workout_id=seed_library_id).workout_id
            seed_item = WorkoutIdInput(workout_id=seed_item_id).workout_id
        except (ValidationError, ValueError):
            return {"isError": True, "error_code": "VALIDATION_ERROR",
                    "message": "Provide the library and item IDs of an existing native Strength seed."}
        async with TPClient() as client:
            return await create_native_strength_library_item(
                client, lib_validated.workout_id, seed_library, seed_item, name.strip(),
                strength_blocks, description, strength_duration_seconds, dry_run is not False,
            )
    if (
        sport_family_id is None or sport_type_id is None
        or any(value is not None for value in (strength_duration_seconds, seed_library_id, seed_item_id, dry_run))
    ):
        return {"isError": True, "error_code": "VALIDATION_ERROR",
                "message": "Classic templates require both sport IDs. Strength fields and dry_run are native-only."}

    try:
        assert_exercise_media_ready(
            description, sport=normalize_media_sport(sport_family_id),
            surface="workout-library:create",
            title=name, structure=structure,
        )
    except ExerciseMediaGateError as exc:
        return {"isError": True, "error_code": "EXERCISE_MEDIA_NOT_READY",
                "message": str(exc)}

    if not name or not name.strip():
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": "Template name must not be empty.",
        }

    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        # Library items use workoutTypeId/workoutSubTypeId (not the
        # workoutTypeFamilyId/workoutTypeValueId pair of the fitness API).
        # Sending the wrong field names silently creates items with sport 0
        # ("unknown"), which render without power targets in the TP UI.
        payload: dict[str, Any] = {
            "exerciseLibraryId": lib_validated.workout_id,
            "itemName": name.strip(),
            "workoutTypeId": sport_family_id,
            "workoutSubTypeId": sport_type_id,
        }
        if distance_meters is not None:
            if not isinstance(distance_meters, (int, float)) or isinstance(distance_meters, bool) or not 0 <= distance_meters < float("inf"):
                return {"isError": True, "error_code": "VALIDATION_ERROR", "message": "distance_meters must be a finite, non-negative number."}
            payload["distancePlanned"] = distance_meters
        if duration_hours is not None:
            payload["totalTimePlanned"] = duration_hours
        if tss is not None:
            payload["tssPlanned"] = tss
        if description:
            payload["description"] = description
        if structure is not None:
            # Library items use nested object, NOT double-serialised string.
            # Backfill polyline/range so TP renders the structure preview.
            payload["structure"] = _ensure_structure_preview(structure)

        endpoint = f"/exerciselibrary/v1/libraries/{lib_validated.workout_id}/items"
        response = await client.post(endpoint, json=payload)

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        item_id = None
        if isinstance(response.data, dict):
            item_id = response.data.get("exerciseLibraryItemId", response.data.get("id"))

        return {
            "success": True,
            "item_id": item_id,
            "name": name.strip(),
            "library_id": lib_validated.workout_id,
        }


async def tp_update_library_item(
    library_id: str,
    item_id: str,
    name: str | None = None,
    duration_hours: float | None = None,
    tss: float | None = None,
    description: str | None = None,
    structure: dict[str, Any] | None = None,
    workout_type_id: int | None = None,
    workout_sub_type_id: int | None = None,
    distance_meters: float | None = None,
    strength_duration_seconds: int | None = None,
    strength_blocks: list[dict[str, Any]] | None = None,
    prescription_edits: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
    clear_planned_duration: bool = False,
) -> dict[str, Any]:
    """Edit a classic or native Strength template in place.

    Args:
        library_id: Library ID.
        item_id: Item ID.
        name: Optional new name.
        duration_hours: Optional duration in hours.
        tss: Optional planned TSS.
        description: Optional description.
        structure: Optional structure (nested object).
        workout_type_id: Optional sport/workout type (1=swim, 2=bike, 3=run, ...).
            Use to set the sport on templates that were saved without one.
        workout_sub_type_id: Optional workout subtype id (e.g. 6=Indoor Bike).
        distance_meters: Optional planned distance in meters (non-negative).
        clear_planned_duration: Explicitly clear the planned time of a native measured-distance
            classic workout. This isolated operation supports dry-run and preserves the Builder.

    Returns:
        Dict with confirmation or error.
    """
    if type(clear_planned_duration) is not bool:
        return {"isError": True, "error_code": "VALIDATION_ERROR",
                "message": "clear_planned_duration must be a boolean."}
    if clear_planned_duration and any(value is not None for value in (
        name, duration_hours, tss, description, structure, workout_type_id, workout_sub_type_id,
        distance_meters, strength_duration_seconds, strength_blocks, prescription_edits,
    )):
        return {"isError": True, "error_code": "VALIDATION_ERROR",
                "message": "Clear planned duration as an isolated edit."}

    try:
        lib_validated = WorkoutIdInput(workout_id=library_id)
        item_validated = WorkoutIdInput(workout_id=item_id)
    except (ValidationError, ValueError) as e:
        msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": msg,
        }

    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {
                "isError": True,
                "error_code": "AUTH_INVALID",
                "message": "Could not get athlete ID. Re-authenticate.",
            }

        # GET existing items to find and merge
        get_endpoint = f"/exerciselibrary/v2/libraries/{lib_validated.workout_id}/items"
        get_response = await client.get(get_endpoint)

        if get_response.is_error:
            return {
                "isError": True,
                "error_code": get_response.error_code.value if get_response.error_code else "API_ERROR",
                "message": get_response.message,
            }

        data = get_response.data if isinstance(get_response.data, list) else []

        existing = None
        for item in data:
            iid = item.get("exerciseLibraryItemId", item.get("id"))
            if iid == item_validated.workout_id:
                existing = item
                break

        if existing is None:
            if clear_planned_duration:
                return {"isError": True, "error_code": "MEASURED_DISTANCE_REQUIRED",
                        "message": "A classic measured-distance template is required."}
            # Only a successful classic read can route to native Strength.
            # Do not retry denied/failed classic operations on another backend.
            if not isinstance(get_response.data, list):
                return {"isError": True, "error_code": "API_ERROR",
                        "message": "Unexpected classic library response."}
            native_args: dict[str, Any] = {}
            if strength_duration_seconds is not None or strength_blocks is not None or prescription_edits is not None:
                native_args.update(strength_duration_seconds=strength_duration_seconds,
                                   strength_blocks=strength_blocks, prescription_edits=prescription_edits)
            if dry_run:
                native_args["dry_run"] = True
            return await rename_native_strength_library_item(
                client, lib_validated.workout_id, item_validated.workout_id, name,
                title_only=all(value is None for value in (
                    duration_hours, tss, structure, workout_type_id,
                    workout_sub_type_id, distance_meters,
                )),
                description=description,
                **native_args,
            )

        if (dry_run and not clear_planned_duration) or any(value is not None for value in (
            strength_duration_seconds, strength_blocks, prescription_edits,
        )):
            return {"isError": True, "error_code": "UNSUPPORTED_CLASSIC_UPDATE",
                    "message": "Native strength fields and native preview require a Strength Builder template."}
        if clear_planned_duration:
            from tp_mcp.tools.organization import _owned_library, _read_library_inventory
            from tp_mcp.tools.plan_library_batch import _structure, _valid_planned_extent

            user = await client._get_user_data()
            owner = user.get("personId") if isinstance(user, dict) else None
            if type(owner) is not int or owner <= 0:
                return {"isError": True, "error_code": "AUTH_INVALID",
                        "message": "Could not confirm the library owner."}
            inventory, err = await _read_library_inventory(client)
            if err:
                return err
            if not _owned_library(inventory or [], lib_validated.workout_id, owner):
                return {"isError": True, "error_code": "FORBIDDEN_OR_NOT_FOUND",
                        "message": "An owned non-default library is required."}
            if (existing.get("exerciseLibraryId") != lib_validated.workout_id
                    or not _valid_planned_extent(
                        existing.get("workoutTypeId"), _structure(existing.get("structure")),
                        None, existing.get("distancePlanned"),
                    )
                    or existing.get("velocityPlanned") is not None):
                return {"isError": True, "error_code": "MEASURED_DISTANCE_REQUIRED",
                        "message": "A complete measured-distance Builder with no fixed planned speed is required."}
            if dry_run:
                return {"success": True, "dry_run": True, "provider_writes": 0,
                        "library_id": lib_validated.workout_id, "item_id": item_validated.workout_id,
                        "current_duration_hours": existing.get("totalTimePlanned"),
                        "planned_duration_hours": None, "distance_meters": existing.get("distancePlanned")}
            if "totalTimePlanned" in existing and existing["totalTimePlanned"] is None:
                return {"success": True, "already_current": True, "readback_verified": True,
                        "library_id": lib_validated.workout_id, "item_id": item_validated.workout_id}
            existing["totalTimePlanned"] = None

        # Merge updates
        if distance_meters is not None:
            if not isinstance(distance_meters, (int, float)) or isinstance(distance_meters, bool) or not 0 <= distance_meters < float("inf"):
                return {"isError": True, "error_code": "VALIDATION_ERROR", "message": "distance_meters must be a finite, non-negative number."}
            existing["distancePlanned"] = distance_meters
        if name is not None:
            existing["itemName"] = name
        if duration_hours is not None:
            existing["totalTimePlanned"] = duration_hours
        if tss is not None:
            existing["tssPlanned"] = tss
        if description is not None:
            existing["description"] = description
        if structure is not None:
            existing["structure"] = _ensure_structure_preview(structure)
        if workout_type_id is not None:
            existing["workoutTypeId"] = workout_type_id
        if workout_sub_type_id is not None:
            existing["workoutSubTypeId"] = workout_sub_type_id

        if description is not None or structure is not None:
            try:
                assert_exercise_media_ready(
                    existing.get("description"),
                    sport=normalize_media_sport(existing.get("workoutTypeId")),
                    surface="workout-library:update",
                    title=str(existing.get("itemName") or ""),
                    structure=existing.get("structure"),
                )
            except ExerciseMediaGateError as exc:
                return {"isError": True, "error_code": "EXERCISE_MEDIA_NOT_READY",
                        "message": str(exc)}

        put_endpoint = (
            f"/exerciselibrary/v1/libraries/{lib_validated.workout_id}"
            f"/items/{item_validated.workout_id}"
        )
        put_response = await client.put(put_endpoint, json=existing)

        if put_response.is_error:
            return {
                "isError": True,
                "error_code": put_response.error_code.value if put_response.error_code else "API_ERROR",
                "message": put_response.message,
            }

        # A provider acknowledgement is not proof that the template was saved.
        readback = await client.get(get_endpoint)
        items = readback.data
        if readback.is_error or not isinstance(items, list):
            return {
                "isError": True,
                "error_code": "LIBRARY_UPDATE_READBACK_UNAVAILABLE",
                "library_id": lib_validated.workout_id,
                "item_id": item_validated.workout_id,
                "readback_verified": False,
                "message": "TrainingPeaks accepted the update, but saved state could not be read.",
            }

        saved = next(
            (
                item for item in items
                if isinstance(item, dict)
                and item.get("exerciseLibraryItemId", item.get("id")) == item_validated.workout_id
            ),
            {},
        )
        expected = dict(existing)
        observed = dict(saved)
        # TrainingPeaks may serialize the same Builder as an object or JSON text.
        for item in (expected, observed):
            if isinstance(item.get("structure"), str):
                with suppress(json.JSONDecodeError):
                    item["structure"] = json.loads(item["structure"])

        if expected != observed:
            return {
                "isError": True,
                "error_code": "LIBRARY_UPDATE_READBACK_MISMATCH",
                "library_id": lib_validated.workout_id,
                "item_id": item_validated.workout_id,
                "readback_verified": False,
                "message": "The saved template differs from the requested state. Inspect it before retrying.",
            }

        return {
            "success": True,
            "library_id": lib_validated.workout_id,
            "item_id": item_validated.workout_id,
            "readback_verified": True,
            "message": f"Library item {item_validated.workout_id} updated and verified.",
        }


def _template_workout_payload(
    item: dict[str, Any], date: str, athlete_id: int
) -> dict[str, Any]:
    """Build the planned-workout payload that copies a library template."""
    sport_id = item.get("workoutTypeId")
    payload: dict[str, Any] = {
        "athleteId": athlete_id,
        "workoutDay": f"{date}T00:00:00",
        "workoutTypeFamilyId": sport_id,
        "workoutTypeValueId": sport_id,
        "title": item.get("itemName"),
        "totalTimePlanned": item.get("totalTimePlanned"),
        "tssPlanned": item.get("tssPlanned"),
        "ifPlanned": item.get("ifPlanned"),
        "distancePlanned": item.get("distancePlanned"),
        "elevationGainPlanned": item.get("elevationGainPlanned"),
        "caloriesPlanned": item.get("caloriesPlanned"),
        "description": item.get("description"),
        "coachComments": item.get("coachComments"),
    }
    if item.get("workoutSubTypeId") is not None:
        payload["workoutSubTypeId"] = item["workoutSubTypeId"]
    # Validate before any single or bulk athlete write. The gate applies
    # to ALL Workout Libraries via the same function, with no plan-specific ID.
    assert_exercise_media_ready(
        item.get("description"),
        sport=normalize_media_sport(item.get("workoutTypeId")),
        surface="workout-library:schedule",
        title=str(item.get("itemName") or ""),
        structure=item.get("structure"),
    )
    assert_exercise_description_preserved(
        item, payload, surface="workout-library:schedule",
    )
    if item.get("structure"):
        # Calendar workouts carry structure as a JSON string
        payload["structure"] = json.dumps(item["structure"])
    return payload


async def tp_schedule_library_workout(
    library_id: str,
    item_id: str,
    date: str = "",
    athletes: list[str] | None = None,
    native_strength: bool = False,
    dry_run: bool = False,
    plan_id: int | None = None,
    week: int | None = None,
    weekday: int | None = None,
) -> dict[str, Any]:
    """Schedule a library template to a calendar date.

    Copies the template into a planned workout (title, structure, planned
    metrics, description). The native ``addworkoutfromlibraryitem`` command
    endpoint returns HTTP 500 for every payload shape, so this mirrors what
    the TP web app effectively does when a template is dragged onto the
    calendar.

    Args:
        library_id: Library ID.
        item_id: Library item ID.
        date: Target date (YYYY-MM-DD).
        athletes: Optional list of athlete names or IDs (coach accounts) to
            schedule the same template to several athletes in one call.
            Mutually exclusive with the ``athlete`` targeting parameter.

    Returns:
        Dict with confirmation (including new workout_id) or error. In bulk
        mode, a ``scheduled`` list plus per-athlete ``errors``; ``isError``
        is set only when EVERY athlete failed.
    """
    try:
        lib_validated = WorkoutIdInput(workout_id=library_id)
        item_validated = WorkoutIdInput(workout_id=item_id)
    except (ValidationError, ValueError) as e:
        msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": msg,
        }

    try:
        from datetime import date as date_type

        if plan_id is None:
            date_type.fromisoformat(date)
    except ValueError:
        return {
            "isError": True,
            "error_code": "VALIDATION_ERROR",
            "message": f"Invalid date: {date}",
        }

    if plan_id is not None and (
        type(plan_id) is not int or plan_id <= 0 or not native_strength
        or athletes is not None or athlete_override.get() is not None or date
        or type(week) is not int or week < 1 or type(weekday) is not int or not 0 <= weekday <= 6
    ):
        return {"isError": True, "error_code": "VALIDATION_ERROR",
                "message": "Use native_strength, week and weekday for Training Plans."}

    if native_strength and athletes is not None:
        return {"isError": True, "error_code": "VALIDATION_ERROR",
                "message": "Select a single calendar for a native Strength template."}

    if athletes is not None:
        if athlete_override.get() is not None:
            return {
                "isError": True,
                "error_code": "VALIDATION_ERROR",
                "message": (
                    "Pass either 'athlete' (single target) or 'athletes' "
                    "(bulk), not both."
                ),
            }
        if (
            not isinstance(athletes, (list, tuple))
            or not athletes
            or not all(isinstance(a, (str, int)) and str(a).strip() for a in athletes)
        ):
            return {
                "isError": True,
                "error_code": "VALIDATION_ERROR",
                "message": "athletes must be a non-empty list of athlete names or IDs.",
            }

    async with TPClient() as client:
        athlete_id: int | None = None
        if athletes is None and plan_id is None:
            athlete_id = await client.ensure_athlete_id()
            if not athlete_id:
                return {
                    "isError": True,
                    "error_code": "AUTH_INVALID",
                    "message": "Could not get athlete ID. Re-authenticate.",
                }

        if native_strength:
            return await schedule_native_strength_template(
                client, int(lib_validated.workout_id), int(item_validated.workout_id),
                athlete_id, date, dry_run, plan_id, week, weekday,
            )
        if dry_run:
            return {"isError": True, "error_code": "VALIDATION_ERROR",
                    "message": "Preview is available for native Strength templates."}

        # Fetch the template to copy
        items_endpoint = f"/exerciselibrary/v2/libraries/{lib_validated.workout_id}/items"
        items_response = await client.get(items_endpoint)

        if items_response.is_error:
            return {
                "isError": True,
                "error_code": items_response.error_code.value
                if items_response.error_code
                else "API_ERROR",
                "message": items_response.message,
            }

        items = items_response.data if isinstance(items_response.data, list) else []
        item = next(
            (
                i
                for i in items
                if i.get("exerciseLibraryItemId", i.get("id")) == item_validated.workout_id
            ),
            None,
        )
        if item is None:
            return {
                "isError": True,
                "error_code": "NOT_FOUND",
                "message": (
                    f"Item {item_validated.workout_id} not found in "
                    f"library {lib_validated.workout_id}."
                ),
            }

        # One shared preflight before either the single or multi-athlete copy.
        try:
            _template_workout_payload(item, date, athlete_id or 0)
        except ExerciseMediaGateError as exc:
            return {"isError": True, "error_code": "EXERCISE_MEDIA_NOT_READY",
                    "message": str(exc)}

        if athletes is not None:
            return await _schedule_item_bulk(client, item, date, athletes)

        assert athlete_id is not None  # resolved above in the single-athlete path
        endpoint = f"/fitness/v6/athletes/{athlete_id}/workouts"
        response = await client.post(
            endpoint, json=_template_workout_payload(item, date, athlete_id)
        )

        if response.is_error:
            return {
                "isError": True,
                "error_code": response.error_code.value if response.error_code else "API_ERROR",
                "message": response.message,
            }

        workout_id = None
        if isinstance(response.data, dict):
            workout_id = response.data.get("workoutId")

        return {
            "success": True,
            "message": f"Library workout scheduled for {date}.",
            "date": date,
            "workout_id": workout_id,
            "title": item.get("itemName"),
        }


async def _schedule_item_bulk(
    client: TPClient, item: dict[str, Any], date: str, athletes: list[str]
) -> dict[str, Any]:
    """Schedule one library template to several athletes, sequentially.

    Each entry is resolved exactly as the single ``athlete`` targeting
    parameter would be (name or ID, via the athlete_override context var).
    Follows the groups-tools partial-failure pattern: per-athlete ``errors``,
    ``isError`` only when EVERY athlete failed.
    """
    scheduled: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for entry in athletes:
        target = str(entry).strip()
        token = athlete_override.set(target)
        try:
            athlete_id = await client.ensure_athlete_id()
        except ValueError as e:
            # Ambiguous athlete name — ensure_athlete_id lists the matches.
            errors.append({"athlete": target, "message": str(e)})
            continue
        finally:
            athlete_override.reset(token)

        if not athlete_id:
            errors.append({
                "athlete": target,
                "message": f"Could not resolve athlete {target!r} in your roster.",
            })
            continue

        endpoint = f"/fitness/v6/athletes/{athlete_id}/workouts"
        response = await client.post(
            endpoint, json=_template_workout_payload(item, date, athlete_id)
        )
        if response.is_error:
            errors.append({
                "athlete": target,
                "athlete_id": athlete_id,
                "message": response.message,
            })
        else:
            workout_id = None
            if isinstance(response.data, dict):
                workout_id = response.data.get("workoutId")
            scheduled.append({
                "athlete": target,
                "athlete_id": athlete_id,
                "workout_id": workout_id,
            })

    result: dict[str, Any] = {
        "date": date,
        "title": item.get("itemName"),
        "scheduled": scheduled,
        "errors": errors,
        "message": (
            f"Scheduled for {len(scheduled)} of {len(athletes)} athlete(s) on {date}."
        ),
    }
    if errors and not scheduled:
        result["isError"] = True
        result["error_code"] = "API_ERROR"
        result["message"] = (
            f"None of the {len(errors)} athlete(s) could be scheduled; "
            "see errors for per-athlete detail."
        )
    return result
