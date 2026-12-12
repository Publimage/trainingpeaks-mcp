"""Read-only discovery and field-test threshold proposals.

A candidate is not a validated test. Explicit actual FIT lap selections
prevent planned durations, whole-workout averages and unrelated peaks from
being silently substituted. Coaching judgement is required before application.
"""
import re
from typing import Any

from tp_mcp.client.context import athlete_override
from tp_mcp.tools.fit_reader import tp_get_workout_fit_data
from tp_mcp.tools.workouts import tp_get_workout, tp_get_workouts
from tp_mcp.tools.zone_restore import _digest, _error, _number

_PROTOCOLS = {
    "bike_2x8": ("Bike", "power", 2),
    "bike_20": ("Bike", "power", 1),
    "run_5k": ("Run", "speed", 1),
    "swim_css": ("Swim", "speed", 2),
    "swim_t1000": ("Swim", "speed", 1),
    "swim_t1500": ("Swim", "speed", 1),
    "swim_t2000": ("Swim", "speed", 1),
}
_CANDIDATE = re.compile(r"\b(?:retest|test|cp\s*8|cp\s*20|css|t\s*1000|t\s*1500|t\s*2000)\b", re.I)


async def tp_find_threshold_tests(
    expected_athlete_id: int, start_date: str, end_date: str,
) -> dict[str, Any]:
    if (type(expected_athlete_id) is not int or expected_athlete_id <= 0
            or athlete_override.get() != str(expected_athlete_id)):
        return _error("TARGET_MISMATCH", "Supply the exact numeric athlete ID.")
    result = await tp_get_workouts(start_date, end_date, "completed")
    if result.get("isError"):
        return result
    workouts = result.get("workouts")
    if not isinstance(workouts, list):
        return _error("INVALID_WORKOUTS", "Completed workout list unavailable.")
    candidates = [
        {k: w.get(k) for k in ("id", "date", "title", "sport", "duration_actual", "distance_actual_km")}
        for w in workouts
        if w.get("sport") in ("Bike", "Run", "Swim") and _CANDIDATE.search(w.get("title") or "")
    ]
    return {"athlete_id": expected_athlete_id, "candidates": candidates, "review_required": True,
            "provider_writes": 0, "scanned_count": len(workouts),
            "note": "Title-based candidates only; unlabelled tests require explicit workout ID."}


def _selected_lap(laps: list[Any], group: list[int], power: bool) -> dict[str, Any] | None:
    # Select one contiguous interval of recorded laps (zero-based indices).
    if not group or any(type(i) is not int or not 0 <= i < len(laps) for i in group):
        return None
    if group != list(range(group[0], group[-1] + 1)):
        return None
    elapsed = timer = distance = watt_seconds = 0.0
    for i in group:
        lap = laps[i]
        if not isinstance(lap, dict):
            return None
        t, e = lap.get("total_timer_time"), lap.get("total_elapsed_time")
        if not _number(t) or not _number(e):
            return None
        if float(t) <= 0 or float(e) <= 0 or abs(float(t) - float(e)) > 1:
            return None
        timer += float(t)
        elapsed += float(e)
        if power:
            watts = lap.get("avg_power")
            if not _number(watts) or float(watts) <= 0:
                return None
            watt_seconds += float(watts) * float(t)
        else:
            metres = lap.get("total_distance")
            if not _number(metres) or float(metres) <= 0:
                return None
            distance += float(metres)
    return {"lap_indices": group, "timer_seconds": timer, "elapsed_seconds": elapsed,
            "distance_m": None if power else distance,
            "mean_power_w": watt_seconds / timer if power else None}


def _estimate(protocol: str, laps: list[Any], selections: list[list[int]]) -> dict[str, Any]:
    sport, metric, count = _PROTOCOLS[protocol]
    if len(selections) != count or any(not isinstance(g, list) for g in selections):
        return _error("INVALID_INTERVALS", "Select the exact actual lap groups for this protocol.")
    if any(not g or any(type(i) is not int for i in g) for g in selections):
        return _error("INVALID_INTERVALS", "Lap indices must be nonempty integer lists.")
    if any(left[-1] >= right[0] for left, right in zip(selections, selections[1:], strict=False)):
        return _error("INVALID_INTERVALS", "Intervals must be chronological and nonoverlapping.")
    intervals = [_selected_lap(laps, g, metric == "power") for g in selections]
    if any(x is None for x in intervals):
        return _error("INVALID_INTERVALS", "Actual lap metrics missing, invalid or paused.")
    efforts = [x for x in intervals if x is not None]
    if metric == "power":
        target = 480 if count == 2 else 1200
        if any(abs(x["timer_seconds"] - target) > 1 for x in efforts):
            return _error("INVALID_TEST_DURATION", "Actual selected intervals must match protocol duration (±1 s).")
        if count == 2:
            recovery = laps[selections[0][-1] + 1:selections[1][0]]
            times = [x.get("total_elapsed_time") if isinstance(x, dict) else None for x in recovery]
            if not times or any(not _number(t) or float(t) <= 0 for t in times):
                return _error("RECOVERY_NOT_VERIFIED", "Cannot verify recorded inter-test recovery.")
            rest: float = 0.0
            for recorded_time in times:
                rest += float(recorded_time)
            if not 540 <= rest <= 660:
                return _error("RECOVERY_NOT_VERIFIED", "Recorded recovery outside 9–11 min screening tolerance.")
        factor = 0.90 if count == 2 else 0.95
        raw = max(float(x["mean_power_w"]) for x in efforts) * factor
        threshold = int(raw + 0.5)
        formula = "0.90 × best actual 8-minute mean power" if count == 2 else "0.95 × actual 20-minute mean power"
    else:
        distances = {
            "run_5k": [5000], "swim_css": [400, 200],
            "swim_t1000": [1000], "swim_t1500": [1500], "swim_t2000": [2000],
        }[protocol]
        # Allow small measurement error on a 5k; pool tests require prescribed metres.
        for x, metres in zip(efforts, distances, strict=True):
            tolerance = 50 if protocol == "run_5k" else 0.01
            if abs(float(x["distance_m"]) - metres) > tolerance:
                return _error("INVALID_TEST_DISTANCE", "Selected actual distance differs from the protocol.")
        if protocol == "swim_css":
            delta = efforts[0]["elapsed_seconds"] - efforts[1]["elapsed_seconds"]
            if delta <= 0:
                return _error("INVALID_TEST", "400m time must exceed 200m time.")
            threshold = 200 / delta
            formula = "200 / (actual 400m seconds − actual 200m seconds)"
        else:
            factor = 0.93 if protocol == "run_5k" else 1.0
            threshold = factor * distances[0] / efforts[0]["elapsed_seconds"]
            formula = "0.93 × 5000 / elapsed seconds" if protocol == "run_5k" else "test metres / elapsed seconds"
        raw = threshold
    return {"success": True, "protocol": protocol, "sport": sport, "metric": metric,
            "threshold": threshold, "unrounded_threshold": raw, "formula": formula,
            "unit": "W" if metric == "power" else "m/s", "actual_intervals": efforts,
            "review_required": True, "provider_writes": 0,
            "limitations": "Field estimate; confirm course, equipment, pacing, maximal effort and recovery with coach."}


async def tp_propose_test_threshold(
    expected_athlete_id: int, workout_id: str, protocol: str,
    lap_groups: list[list[int]], file_id: str | None = None,
) -> dict[str, Any]:
    if (type(expected_athlete_id) is not int or expected_athlete_id <= 0
            or athlete_override.get() != str(expected_athlete_id)):
        return _error("TARGET_MISMATCH", "Supply the exact numeric athlete ID.")
    if protocol not in _PROTOCOLS:
        return _error("VALIDATION_ERROR", "Select an approved test protocol.")
    workout = await tp_get_workout(workout_id)
    if workout.get("isError"):
        return workout
    if str(workout.get("id")) != workout_id or workout.get("sport") != _PROTOCOLS[protocol][0]:
        return _error("TARGET_MISMATCH", "Workout ID or sport does not match the selected protocol.")
    if not workout.get("completed") and not (workout.get("metrics") or {}).get("duration_actual"):
        return _error("NOT_COMPLETED", "No actual completed workout evidence.")
    # The FIT reader selects the unique source or a supplied attachment ID.
    if file_id is not None and not any(
        str(f.get("file_id", f.get("id"))) == file_id
        for key in ("device_files", "attachment_files")
        for f in (workout.get(key) or []) if isinstance(f, dict)
    ):
        return _error("FIT_FILE_SELECTION_REQUIRED", "Selected FIT ID must belong to this workout.")
    fit = await tp_get_workout_fit_data(workout_id, file_id=file_id, max_records=1)
    if fit.get("isError"):
        return fit
    laps = fit.get("laps")
    if not isinstance(laps, list) or not laps:
        return _error("LAPS_UNAVAILABLE", "No actual FIT lap evidence; inspect workout manually.")
    proposal = _estimate(protocol, laps, lap_groups)
    if not proposal.get("success"):
        return proposal
    proposal.update(athlete_id=expected_athlete_id, workout_id=workout_id,
                    date=workout.get("date"), title=workout.get("title"), file_id=fit.get("file_id"))
    proposal["evidence_digest"] = _digest(proposal)
    return proposal
