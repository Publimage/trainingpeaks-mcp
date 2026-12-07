"""Merge a revised prescription without replacing local changes."""

import json
from typing import Any

BUILDER_FIELDS = frozenset({"structure", "totalTimePlanned", "distancePlanned", "tssPlanned", "ifPlanned"})
TRANSFER_BUILDER_FIELDS = BUILDER_FIELDS | {"structuredWorkout", "velocityPlanned"}
TRANSFER_FIELDS = TRANSFER_BUILDER_FIELDS | {"title", "description"}
TRANSFER_IDENTITY_FIELDS = frozenset({"workoutTypeValueId", "workoutSubTypeId", "poolLengthOptionId"})


def structure_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def projection(row: dict[str, Any], fields: set[str] | frozenset[str]) -> dict[str, Any]:
    return {field: structure_value(row.get(field)) if field in {"structure", "structuredWorkout"}
            else row.get(field) for field in fields}


def merge_revision(
    source: dict[str, Any], target: dict[str, Any], baseline: dict[str, Any],
    *, builder_fields: frozenset[str] = BUILDER_FIELDS,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    changes: dict[str, Any] = {}
    conflicts: list[str] = []
    next_baseline = dict(baseline)
    for group in ({"title"}, {"description"}, builder_fields):
        if not group <= baseline.keys():
            continue
        old = projection(baseline, group)
        local = projection(target, group)
        new = projection(source, group)
        if old != new and local not in (new, old):
            conflicts.extend(sorted(field for field in group if local[field] != old[field]))
            continue
        next_baseline.update(new)
        if local == old:
            changes.update({field: new[field] for field in group if new[field] != old[field]})
    return changes, conflicts, next_baseline
