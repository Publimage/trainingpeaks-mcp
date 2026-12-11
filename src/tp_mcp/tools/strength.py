"""Structured strength / gym workouts via the Peaksware strength API.

Endurance workouts (`tp_create_workout`) use the main TrainingPeaks fitness API
with power/HR/pace interval structures. Strength workouts are a completely
different model — `workoutType: "StructuredStrength"` posted to the Peaksware
strength API (`api.peakswaresb.com`, same Bearer token we already use for
`tp_analyze_workout`). The built-in catalogue is cached in `tp_mcp/data/exercises.json`. The
Activity service also provides a live exercise index and individual exercise details.

Verified against the live API:
  • create  → POST   /rx/activity/v1/workouts/save        (returns numeric id)
  • update  → POST   /rx/activity/v1/workouts/save        (SAME endpoint — it is an
              UPSERT keyed on the numeric `id`; posting a document that carries an
              existing id edits in place and returns that same id, with no duplicate
              appearing on the calendar)
  • list    → GET    /rx/activity/v1/workouts/calendar/{calendarId}/{start}/{end}
              (bare JSON array of workout summaries — the ONLY discovery route;
              strength workouts never appear in the /fitness/v6 endpoints)
  • detail  → GET    /rx/activity/v1/workouts/{id}         (full blocks/sets, {data} wrapper)
  • summary → GET    /rx/activity/v1/workouts/{id}/summary
  • delete  → DELETE /rx/activity/v1/workouts/{id}
  • a prescription must declare its own `parameters` (the prescribed columns),
    distinct from the exercise's library parameters and each set's values;
  • parameter metadata may be minimal (`{parameter, inputFormat}`);
  • Superset/Circuit blocks require an equal number of sets across exercises.

Update semantics (probed 2026-08-02, live API):
  • PARTIAL PAYLOADS ARE REJECTED. Posting `{id, blocks}` alone returns 400 with
    `calendarId`, `workoutType` and `prescribedDate` all "required". An update
    must therefore GET the full document, mutate it, and post the whole thing
    back — which is also what makes updates non-destructive.
  • A full-document round-trip preserves EVERYTHING the server owns. Verified on
    a Garmin-synced workout: `completedTss`, `completedTssSource`,
    `completedIntensityFactor`, `completionSource`, `startDateTime`,
    `completedDateTime`, `executedDurationInSeconds` and the attached FIT `files`
    all survived untouched; `lastUpdatedAt` was the only field the server changed.
    This is why editing a device-synced workout must never be done as
    delete-then-recreate: the exercise detail is reconstructible, the HR-derived
    training load is not.
  • Completion is flagged with `isComplete` (on blocks, prescriptions AND sets) —
    NOT `completed`, which the server accepts with a 200 and silently ignores,
    leaving `complianceState: "NoCompletion"`. Set `isComplete` at all three
    levels plus each parameter's `executedValue`, and the server recomputes
    compliance correctly (`Compliant` / 100%).
  • Sets carry an undocumented `setOrigin` field; it round-trips harmlessly.

This tool is intentionally unit-agnostic: it passes through whatever weight
parameter the caller supplies (`WeightKg`, `WeightLb`, `WeightPercentage`, …).
Choosing a default unit (e.g. kg) is the caller's concern, not the connector's.
"""

import asyncio
import copy
import json
import logging
import math
import re
import unicodedata
import uuid
from datetime import date as calendar_date
from datetime import timedelta
from functools import lru_cache
from typing import Any

import httpx

from tp_mcp.client import TPClient
from tp_mcp.tools.exercise_media_gate import ExerciseMediaGateError, assert_exercise_media_ready

logger = logging.getLogger("tp-mcp")

STRENGTH_API_BASE = "https://api.peakswaresb.com"
STRENGTH_TIMEOUT = 30.0

# The full parameter catalogue (per exercise sets). Integer-format ones are
# whole counts; everything else is decimal. Anything outside this set is
# rejected so a typo can't silently produce an empty column.
_INTEGER_PARAMS = {"Reps", "RepsPerSide", "Cals"}
_KNOWN_PARAMS = _INTEGER_PARAMS | {
    "WeightKg", "WeightLb", "WeightPerSideKg", "WeightPerSideLb", "WeightPercentage",
    "Duration", "DistanceMeters", "DistanceKm", "DistanceFt", "DistanceYd",
    "DistanceMiles", "HeightCm", "HeightM", "HeightIn", "HeightFt",
    "RPE", "Watts", "VelocityMetersPerSec",
}
_BLOCK_TYPES = {"WarmUp", "SingleExercise", "Superset", "Circuit", "CoolDown"}
# Blocks where every exercise must share the same number of sets (verified
# server constraint — otherwise save returns 400).
_EQUAL_SET_BLOCKS = {"Superset", "Circuit"}


def _input_format(parameter: str) -> str:
    return "Integer" if parameter in _INTEGER_PARAMS else "Decimal"


def _err(code: str, message: str) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": message}


# ── Exercise catalogue (baked, offline) ─────────────────────────────────────
#
# PROVENANCE of `tp_mcp/data/exercises.json` (944 exercises):
#   Each exercise is readable by ID on the same Activity service as workouts. This
#   file is a one-time static snapshot built by fetching the exercises by id and
#   projecting each to the fields the tools use (id, title, videoUrl,
#   primary/secondary MuscleGroups, parameters). TP's library changes rarely;
#   the snapshot is refreshable by re-fetching by id if it ever drifts. It is
#   data, not code — reviewers can skip its contents.


@lru_cache(maxsize=1)
def _catalogue() -> dict[str, dict[str, Any]]:
    """The built-in exercise library, keyed by string id.

    Static snapshot baked from the per-id Peaksware endpoint — see the
    PROVENANCE note above for how it was generated / how to refresh it."""
    try:
        from importlib.resources import files

        text = files("tp_mcp").joinpath("data/exercises.json").read_text(encoding="utf-8")
    except Exception:  # dev / editable install fallback
        from pathlib import Path

        path = Path(__file__).resolve().parent.parent / "data" / "exercises.json"
        text = path.read_text(encoding="utf-8")
    return json.loads(text)


_ACTIVITY_ROOT = f"{STRENGTH_API_BASE}/rx/activity/v1"


class ExerciseCatalogueError(ValueError):
    """The provider did not supply a usable catalogue or exercise."""


async def _exercise_data(http: httpx.AsyncClient, access: str, path: str) -> dict[str, Any]:
    try:
        response = await http.get(f"{_ACTIVITY_ROOT}/{path}", headers=_headers(access))
        if response.status_code != 200:
            raise ExerciseCatalogueError(f"TrainingPeaks exercise read returned HTTP {response.status_code}.")
        data = response.json()
    except (httpx.RequestError, ValueError) as exc:
        if isinstance(exc, ExerciseCatalogueError):
            raise
        raise ExerciseCatalogueError("Could not read the TrainingPeaks exercise catalogue.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        raise ExerciseCatalogueError("Unexpected TrainingPeaks exercise response.")
    return data["data"]


async def _live_exercise_index(http: httpx.AsyncClient, access: str) -> dict[str, dict[str, Any]]:
    rows = (await _exercise_data(http, access, "libraryContent")).get("exercises")
    if not isinstance(rows, list) or not rows:
        raise ExerciseCatalogueError("TrainingPeaks returned an empty or malformed exercise index.")
    catalogue = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("exerciseId") or not isinstance(row.get("title"), str):
            raise ExerciseCatalogueError("TrainingPeaks returned an invalid exercise index entry.")
        eid = str(row["exerciseId"])
        if eid in catalogue:
            raise ExerciseCatalogueError("TrainingPeaks returned a duplicate exercise ID.")
        attrs = row.get("searchAttributes") or {}
        if not isinstance(attrs, dict):
            raise ExerciseCatalogueError("TrainingPeaks returned invalid exercise search metadata.")
        catalogue[eid] = {**attrs, "id": eid, "title": row["title"], "canEdit": row.get("canEdit") is True}
    return catalogue


async def _exercise_by_id(http: httpx.AsyncClient, access: str, eid: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", eid):
        raise ExerciseCatalogueError("Invalid TrainingPeaks exercise identifier.")
    exercise = await _exercise_data(http, access, f"exercises/{eid}")
    if str(exercise.get("id")) != eid or not isinstance(exercise.get("title"), str):
        raise ExerciseCatalogueError("TrainingPeaks returned a different or invalid exercise.")
    return exercise


async def _resolve_block_exercises(
    blocks: list[dict[str, Any]], http: httpx.AsyncClient, access: str,
) -> dict[str, dict[str, Any]]:
    catalogue = _catalogue()
    missing = dict.fromkeys(str(ex.get("id", "")).strip() for block in blocks
                            for ex in (block.get("exercises") or [])
                            if str(ex.get("id", "")).strip() not in catalogue)
    if not missing:
        return catalogue
    return {**catalogue, **{eid: await _exercise_by_id(http, access, eid) for eid in missing}}


async def tp_search_exercises(
    query: str,
    limit: int = 20,
    muscle_group: str | None = None,
    scope: str = "snapshot",
    exercise_id: str | None = None,
) -> dict[str, Any]:
    """Search by title or alias, or get authoritative detail by exercise ID."""
    q = (query or "").strip().casefold()
    mg = (muscle_group or "").strip().casefold()
    limit = max(1, min(int(limit or 20), 100))
    if scope not in {"snapshot", "all", "standard", "custom"}:
        return _err("VALIDATION_ERROR", "Invalid exercise catalogue scope.")
    if not q and not mg and not exercise_id and scope != "custom":
        return _err("VALIDATION_ERROR", "Provide a search query, muscle group or exercise_id.")

    if scope == "snapshot" and not exercise_id:
        return _filter_exercises(_catalogue(), q, mg, limit, scope)
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err or not access:
            return err or _err("AUTH_INVALID", "TrainingPeaks access unavailable.")
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as http:
                if exercise_id:
                    exercise = await _exercise_by_id(http, access, exercise_id)
                    return {"source": "trainingpeaks", "exercise": exercise}
                catalogue = await _live_exercise_index(http, access)
        except ExerciseCatalogueError as exc:
            return _err("EXERCISE_CATALOGUE_UNAVAILABLE", str(exc))
    return _filter_exercises(catalogue, q, mg, limit, scope)


def _filter_exercises(
    catalogue: dict[str, dict[str, Any]], q: str, mg: str, limit: int, scope: str,
) -> dict[str, Any]:
    out = []
    for ex in catalogue.values():
        custom = ex.get("canEdit") is True
        if (scope == "custom" and not custom) or (scope == "standard" and custom):
            continue
        aliases = ex.get("alternateTitles") or []
        names = [ex["title"].casefold(), *(name.casefold() for name in aliases if isinstance(name, str))]
        if q and not any(q in name for name in names):
            continue
        primary = ex.get("primaryMuscleGroups") or []
        secondary = ex.get("secondaryMuscleGroups") or []
        if mg and not any(mg in str(group).casefold() for group in primary + secondary):
            continue
        match = (q not in names, not any(name.startswith(q) for name in names))
        item = {"id": ex["id"], "title": ex["title"], "muscle_groups": primary}
        if scope == "snapshot":
            item.update(video_url=ex.get("videoUrl"), parameters=[p["parameter"] for p in ex.get("parameters", [])])
        else:
            item.update(alternate_titles=aliases, secondary_muscle_groups=secondary, custom=custom)
        out.append((match, item))
    if q:
        out.sort(key=lambda entry: entry[0])
    items = [item for _, item in out[:limit]]
    return {"count": len(items), "exercises": items, "source": scope if scope == "snapshot" else "trainingpeaks"}


_EXERCISE_SAVE_LOCK = asyncio.Lock()
_EXERCISE_FIELDS = {"title", "instructions", "videoUrl", "primaryMuscleGroups", "parameters"}


def _exercise_name_key(title: str) -> str:
    folded = unicodedata.normalize("NFKD", title.casefold())
    return "".join(c for c in folded if c.isalnum())


async def tp_save_custom_exercise(
    fields: dict[str, Any],
    exercise_id: str | None = None,
    equivalent_names: list[str] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Preview or save a Strength Builder exercise in the authenticated catalogue."""
    if not fields or fields.keys() - _EXERCISE_FIELDS:
        return _err("VALIDATION_ERROR", "Provide supported native exercise fields.")
    if "title" in fields and (not isinstance(fields["title"], str) or not _exercise_name_key(fields["title"])):
        return _err("VALIDATION_ERROR", "Exercise title must contain letters or numbers.")
    if exercise_id is None and "title" not in fields:
        return _err("VALIDATION_ERROR", "A title is required to create an exercise.")
    for key in ("instructions", "videoUrl"):
        if key in fields and fields[key] is not None and not isinstance(fields[key], str):
            return _err("VALIDATION_ERROR", f"{key} must be a string or null.")
    for key in ("primaryMuscleGroups", "parameters"):
        if key in fields and not isinstance(fields[key], list):
            return _err("VALIDATION_ERROR", f"{key} must be an array.")
    async with _EXERCISE_SAVE_LOCK, TPClient() as client:
        _, access, err = await _access(client)
        if err or not access:
            return err or _err("AUTH_INVALID", "TrainingPeaks access unavailable.")
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as http:
                return await _save_custom_exercise(http, access, fields, exercise_id, equivalent_names or [], dry_run)
        except ExerciseCatalogueError as exc:
            return _err("EXERCISE_CATALOGUE_UNAVAILABLE", str(exc))
        except (httpx.RequestError, ValueError):
            return _err("EXERCISE_SAVE_UNVERIFIED", "Check TrainingPeaks before attempting another save.")


async def _save_custom_exercise(
    http: httpx.AsyncClient, access: str, fields: dict[str, Any], exercise_id: str | None,
    equivalent_names: list[str], dry_run: bool,
) -> dict[str, Any]:
    catalogue = await _live_exercise_index(http, access)
    headers = _headers(access)
    previous = {}
    if exercise_id:
        if not (catalogue.get(exercise_id) or {}).get("canEdit"):
            return _err("PROTECTED_RESOURCE", "The exercise is not editable in this account.")
        previous = await _exercise_by_id(http, access, exercise_id)

    names = {_exercise_name_key(name) for name in equivalent_names}
    if "title" in fields:
        names.add(_exercise_name_key(fields["title"]))
    names.discard("")
    for eid, entry in catalogue.items():
        aliases = entry.get("alternateTitles") or []
        if eid != exercise_id and names.intersection(
            _exercise_name_key(name) for name in [entry["title"], *aliases] if isinstance(name, str)
        ):
            return {**_err("EXERCISE_ALREADY_EXISTS", "A matching title or alias exists in TrainingPeaks."),
                    "exercise_id": eid, "title": entry["title"]}

    if dry_run:
        return {"dry_run": True, "exercise_id": exercise_id, "fields": fields, "write_performed": False}

    if not previous:
        model = await http.post(f"{_ACTIVITY_ROOT}/exercises", headers=headers)
        if not model.is_success:
            return _err("EXERCISE_MODEL_REJECTED", f"TrainingPeaks returned HTTP {model.status_code}.")
        previous = model.json().get("data") or {}
        exercise_id = str(previous.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", exercise_id) or exercise_id in catalogue:
            return _err("EXERCISE_MODEL_INVALID", "TrainingPeaks did not supply a new exercise identity.")

    response = await http.put(f"{_ACTIVITY_ROOT}/exercises", headers=headers, json={**previous, **fields})
    if not response.is_success:
        return _err("EXERCISE_SAVE_UNVERIFIED", f"TrainingPeaks returned HTTP {response.status_code}.")
    try:
        persisted = await _exercise_by_id(http, access, str(exercise_id))
    except ExerciseCatalogueError:
        return _err("EXERCISE_SAVE_UNVERIFIED", "Save returned success but the exercise could not be read back.")
    if any(persisted.get(key) != value for key, value in fields.items()):
        return _err("EXERCISE_SAVE_UNVERIFIED", "Saved exercise differs from the requested fields.")
    return {"verified": True, "exercise": persisted}


# ── Payload construction ────────────────────────────────────────────────────


def _validate_blocks(
    blocks: list[dict[str, Any]], catalogue: dict[str, dict[str, Any]] | None = None,
    *, allow_unresolved: bool = False,
) -> str | None:
    """Return an error string if the blocks are invalid, else None."""
    if not blocks:
        return "At least one block with one exercise is required."
    catalogue = _catalogue() if catalogue is None else catalogue
    for bi, block in enumerate(blocks):
        if not isinstance(block, dict):
            return f"block[{bi}] must be an object."
        btype = block.get("type", "SingleExercise")
        if btype not in _BLOCK_TYPES:
            return f"block[{bi}].type {btype!r} is invalid. Allowed: {sorted(_BLOCK_TYPES)}."
        exercises = block.get("exercises") or []
        if not isinstance(exercises, list) or not exercises:
            return f"block[{bi}] ({btype}) has no exercises."
        set_counts = []
        for ei, ex in enumerate(exercises):
            if not isinstance(ex, dict):
                return f"block[{bi}].exercise[{ei}] must be an object."
            eid = str(ex.get("id", "")).strip()
            if eid in {"", "0", "None"} or (eid not in catalogue and not allow_unresolved):
                return f"block[{bi}].exercise[{ei}] id {eid!r} not in the exercise library."
            sets = ex.get("sets") or []
            if not sets:
                return f"block[{bi}].exercise[{ei}] ({eid}) has no sets."
            set_counts.append(len(sets))
            for si, s in enumerate(sets):
                if not isinstance(s, dict) or not s:
                    return f"block[{bi}].exercise[{ei}].set[{si}] must be a non-empty map of parameter→value."
                bad = [p for p in s if p not in _KNOWN_PARAMS]
                if bad:
                    return (
                        f"block[{bi}].exercise[{ei}].set[{si}] has unknown parameter(s) {bad}. "
                        f"Allowed: {sorted(_KNOWN_PARAMS)}."
                    )
        if btype in _EQUAL_SET_BLOCKS and len(set(set_counts)) > 1:
            return (
                f"block[{bi}] ({btype}) requires the same number of sets for every "
                f"exercise (got {set_counts})."
            )
    return None


def _u() -> str:
    return str(uuid.uuid4())


def _build_prescription(ex: dict[str, Any], catalogue: dict[str, Any]) -> dict[str, Any]:
    eid = str(ex["id"]).strip()
    meta = catalogue[eid]
    sets_in = ex.get("sets") or []
    # Prescribed columns = union of parameters used across this exercise's sets,
    # in first-seen order.
    columns: list[str] = []
    for s in sets_in:
        for p in s:
            if p not in columns:
                columns.append(p)
    sets_out = []
    for s in sets_in:
        values = [
            {
                "id": _u(),
                "parameter": p,
                "prescribedValue": str(v),
                "executedValue": None,
                "inputFormat": _input_format(p),
            }
            for p, v in s.items()
        ]
        sets_out.append({"id": _u(), "parameterValues": values})
    return {
        "id": _u(),
        # Send only id + title; the server enriches the exercise's parameter
        # metadata from its own library. (Our baked catalogue flattens `unit`
        # to a string for search, which the save API rejects.)
        "exercise": {"id": eid, "title": meta["title"], "parameters": []},
        "parameters": [{"parameter": p, "inputFormat": _input_format(p)} for p in columns],
        "sets": sets_out,
        "coachNotes": ex.get("notes"),
        "setSummaryTemplate": None,
    }



def _assert_native_strength_media(
    blocks: list[dict[str, Any]], catalogue: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Use the same shared gate, with provider-catalog exercise IDs and media."""
    catalogue = _catalogue() if catalogue is None else catalogue
    prescs = []
    for block in blocks:
        for exercise in block.get("exercises", []):
            eid = str(exercise["id"]).strip()
            meta = catalogue.get(eid) or {}
            prescs.append({
                "exercise_id": eid,
                "name": meta.get("title"),
                "video_verified": bool(meta.get("videoUrl")),
                # Exact provider ID resolves to the named exercise, no fuzzy alias.
                "variant_verified": str(meta.get("id", eid)) == eid and bool(meta.get("title")),
            })
    assert_exercise_media_ready(
        None, sport="strength", surface="strength-builder:write",
        native_exercises=prescs,
    )


def _build_strength_blocks(
    blocks: list[dict[str, Any]], catalogue: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    blocks_out = []
    for block in blocks:
        prescs = [_build_prescription(ex, catalogue) for ex in block["exercises"]]
        blocks_out.append(
            {
                "id": _u(),
                "blockType": block.get("type", "SingleExercise"),
                "title": block.get("title"),
                "coachNotes": block.get("notes"),
                "prescriptions": prescs,
            }
        )
    return blocks_out


def _authored_strength_blocks(
    blocks: list[dict[str, Any]], catalogue: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Compare authored prescription, filtering server-generated instance IDs."""
    result = []
    for block in blocks:
        exercises = []
        for prescription in block["prescriptions"]:
            exercise = prescription["exercise"]
            exercise_id = str(exercise["id"])
            media = catalogue[exercise_id] if catalogue is not None else exercise
            exercises.append({
                "id": exercise_id,
                "title": exercise["title"],
                "video": media.get("videoUrl"),
                "notes": prescription.get("coachNotes"),
                "sets": [
                    sorted(
                        (value["parameter"], str(value["prescribedValue"]))
                        for value in strength_set["parameterValues"]
                    )
                    for strength_set in prescription["sets"]
                ],
            })
        title = block.get("title")
        if title is None and len(exercises) == 1 and block.get("blockType") == "SingleExercise":
            title = exercises[0]["title"]
        result.append({
            "type": block["blockType"], "title": title,
            "notes": block.get("coachNotes"), "exercises": exercises,
        })
    return result


def _build_payload(
    athlete_id: int,
    date: str,
    title: str,
    blocks: list[dict[str, Any]],
    instructions: str | None,
    catalogue: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    catalogue = _catalogue() if catalogue is None else catalogue
    blocks_out = _build_strength_blocks(blocks, catalogue)
    total_sets = sum(len(p["sets"]) for b in blocks_out for p in b["prescriptions"])
    return {
        "id": _u(),
        "workoutType": "StructuredStrength",
        "calendarId": athlete_id,
        "title": title,
        "prescribedDate": date,
        "instructions": instructions,
        "blocks": blocks_out,
        "snapshot": {
            "totalBlocks": len(blocks_out),
            "completedBlocks": 0,
            "totalSets": total_sets,
            "completedSets": 0,
        },
    }


# ── Auth boilerplate (mirrors analyze.py — strength API is a different host) ──


async def _access(client: TPClient) -> tuple[int | None, str | None, dict[str, Any] | None]:
    athlete_id = await client.ensure_athlete_id()
    if not athlete_id:
        return None, None, _err("AUTH_INVALID", "Could not get athlete ID. Re-authenticate.")
    token = await client._ensure_access_token()
    if not token.success:
        return None, None, _err("AUTH_INVALID", token.message or "Failed to obtain access token.")
    access = client._token_cache.access_token
    if not access:
        return None, None, _err("AUTH_INVALID", "No access token available. Re-authenticate.")
    return athlete_id, access, None


def _headers(access: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://app.trainingpeaks.com",
        "Referer": "https://app.trainingpeaks.com/",
    }


def _map_status(status: int, body: str) -> dict[str, Any]:
    if status == 401:
        return _err("AUTH_EXPIRED", "Session expired. Run 'tp-mcp auth' to re-authenticate.")
    if status == 403:
        return _err("AUTH_INVALID", "Access denied. Check permissions or re-authenticate.")
    if status == 404:
        return _err("NOT_FOUND", "Strength workout not found.")
    if status == 429:
        return _err("RATE_LIMITED", "Rate limited. Please wait before retrying.")
    return _err("API_ERROR", f"Strength API error: {status} {body[:200]}")


# ── Tools ───────────────────────────────────────────────────────────────────


async def tp_create_strength_workout(
    date: str,
    title: str,
    blocks: list[dict[str, Any]],
    instructions: str | None = None,
    strength_duration_seconds: int | None = None,
    is_hidden: bool | None = None,
) -> dict[str, Any]:
    """Create a structured strength (gym) workout on the athlete's calendar.

    Args:
        date: Planned date, YYYY-MM-DD.
        title: Workout title (e.g. "Upper Body").
        blocks: Ordered list of blocks. Each block is
            {"type": "WarmUp"|"SingleExercise"|"Superset"|"Circuit"|"CoolDown",
             "title": optional, "notes": optional,
             "exercises": [{"id": "<library id from tp_search_exercises>",
                            "notes": optional,
                            "sets": [{"Reps": "10", "WeightKg": "60"}, ...]}]}.
            Set values are a map of parameter name → value (strings or numbers).
            Weight unit is the caller's choice (WeightKg / WeightLb / …).
            For Superset / Circuit blocks every exercise must have the same
            number of sets.
        instructions: Optional free-text instructions for the whole session.

    Returns:
        Dict with the created `workout_id`, date, title, and block/set counts.
    """
    if not _valid_calendar_date(date):
        return _err("VALIDATION_ERROR", "date is required (YYYY-MM-DD).")
    if strength_duration_seconds is not None and not _positive_duration(strength_duration_seconds):
        return _err("VALIDATION_ERROR", "strength_duration_seconds must be a positive integer.")
    if is_hidden is not None and type(is_hidden) is not bool:
        return _err("VALIDATION_ERROR", "is_hidden must be a boolean.")
    if not str(title).strip():
        return _err("VALIDATION_ERROR", "title is required.")
    if not isinstance(blocks, list):
        return _err("VALIDATION_ERROR", "blocks must be a list.")
    invalid = _validate_blocks(blocks, allow_unresolved=True)
    if invalid:
        return _err("VALIDATION_ERROR", invalid)

    async with TPClient() as client:
        athlete_id, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                catalogue = await _resolve_block_exercises(blocks, h, access)
                _assert_native_strength_media(blocks, catalogue)
                payload = _build_payload(athlete_id, date.strip(), title.strip(), blocks, instructions, catalogue)
                if strength_duration_seconds is not None:
                    payload["prescribedDurationInSeconds"] = strength_duration_seconds
                if is_hidden is not None:
                    payload["isHidden"] = is_hidden
                r = await h.post(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/save",
                    headers=_headers(access),
                    json=payload,
                )
        except ExerciseCatalogueError as exc:
            return _err("EXERCISE_CATALOGUE_UNAVAILABLE", str(exc))
        except ExerciseMediaGateError as exc:
            return _err("EXERCISE_MEDIA_NOT_READY", str(exc))
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength create timed out.")
        except httpx.RequestError:
            logger.exception("Network error creating strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            body = r.text
            # Surface the server's field-level validation verbatim — it is precise.
            try:
                errs = r.json().get("errors")
                if errs:
                    return _err("API_ERROR", f"Strength API rejected the workout: {errs}")
            except Exception:
                pass
            return _map_status(r.status_code, body)

        data = r.json().get("data", {})
        snap = data.get("snapshot") or payload["snapshot"]
        return {
            "workout_id": str(data.get("id")),
            "date": date.strip(),
            "title": title.strip(),
            "total_blocks": snap.get("totalBlocks"),
            "total_sets": snap.get("totalSets"),
        }


def _recount(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Recompute the snapshot counters from the blocks themselves.

    Counts actual `isComplete` flags rather than assuming, so the snapshot stays
    honest when a partially-completed workout is edited or appended to.
    """
    total_sets = completed_sets = 0
    total_pres = completed_pres = 0
    completed_blocks = 0
    for b in blocks:
        block_pres = b.get("prescriptions") or []
        total_pres += len(block_pres)
        block_sets = 0
        block_done = 0
        for p in block_pres:
            sets = p.get("sets") or []
            done = sum(1 for s in sets if s.get("isComplete"))
            total_sets += len(sets)
            completed_sets += done
            block_sets += len(sets)
            block_done += done
            if sets and done == len(sets):
                completed_pres += 1
        if block_sets and block_done == block_sets:
            completed_blocks += 1
    return {
        "totalBlocks": len(blocks),
        "completedBlocks": completed_blocks,
        "totalSets": total_sets,
        "completedSets": completed_sets,
        "totalPrescriptions": total_pres,
        "completedPrescriptions": completed_pres,
    }


def _mark_complete(blocks: list[dict[str, Any]]) -> None:
    """Mark every block/prescription/set complete, mirroring prescribed→executed.

    In-place. Used when logging a session that has already been performed, so
    TrainingPeaks shows executed sets/reps/volume rather than an unstarted plan.
    An existing `executedValue` is never overwritten — only blanks are filled.
    """
    for b in blocks:
        b["isComplete"] = True
        for p in b.get("prescriptions") or []:
            for s in p.get("sets") or []:
                s["isComplete"] = True
                for pv in s.get("parameterValues") or []:
                    if pv.get("executedValue") is None:
                        pv["executedValue"] = pv.get("prescribedValue")


def _apply_prescription_edits(
    doc: dict[str, Any], edits: list[dict[str, Any]]
) -> None:
    """Validate the full batch before modifying any prescribed value."""
    if not edits:
        raise ValueError("Provide at least one prescription edit.")
    updates = []
    seen = set()
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("Each prescription edit must be an object.")
        path = tuple(edit.get(key) for key in ("block_id", "prescription_id", "set_id", "parameter"))
        if any(not isinstance(key, str) or not key for key in path):
            raise ValueError("Each edit requires block_id, prescription_id, set_id and parameter.")
        if path in seen:
            raise ValueError("The same parameter is targeted more than once.")
        seen.add(path)
        value = edit.get("value")
        if type(value) not in (str, int, float) or not str(value).strip():
            raise ValueError("Each edit requires a non-empty numeric value.")
        try:
            finite = math.isfinite(float(value))
        except (ValueError, OverflowError):
            finite = False
        if not finite:
            raise ValueError("Each edit requires a finite numeric value.")
        rows = doc.get("blocks") or []
        for key, field, children in zip(
            path, ("id", "id", "id", "parameter"),
            ("prescriptions", "sets", "parameterValues", None),
            strict=True,
        ):
            matches = [row for row in rows if row.get(field) == key]
            if len(matches) != 1:
                raise ValueError(f"Prescription path could not be resolved uniquely: {path!r}.")
            target = matches[0]
            if children:
                rows = target.get(children) or []
        updates.append((target, str(value)))
    for target, value in updates:
        target["prescribedValue"] = value


_NATIVE_ACTIVITY = f"{STRENGTH_API_BASE}/rx/activity/v1"
_NATIVE_EDIT_LOCK = asyncio.Lock()


def _positive_duration(value: Any) -> bool:
    return type(value) is int and value > 0


def _valid_calendar_date(value: str) -> bool:
    try:
        return calendar_date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


async def _native_workout_detail(
    http: httpx.AsyncClient, headers: dict[str, str], workout_id: str,
) -> dict[str, Any] | None:
    try:
        response = await http.get(f"{_NATIVE_ACTIVITY}/workouts/{workout_id}", headers=headers)
        data = response.json().get("data") if response.status_code == 200 else None
    except (httpx.RequestError, ValueError, AttributeError):
        return None
    return data if isinstance(data, dict) else None


def _native_workout_in_scope(
    workout: dict[str, Any], workout_id: str, calendar_id: int, plan_id: int | None,
) -> bool:
    return (
        str(workout.get("id")) == workout_id
        and str(workout.get("calendarId")) == str(calendar_id)
        and workout.get("workoutType") == "StructuredStrength"
        and all(value is None or str(value) == str(plan_id)
                for value in (workout.get("planId"), workout.get("trainingPlanId")))
    )


def _has_strength_history(workout: dict[str, Any]) -> bool:
    return bool(workout.get("completionSource") or workout.get("completedDateTime")
                or workout.get("executedDurationInSeconds") or workout.get("files")
                or (workout.get("snapshot") or {}).get("completedSets"))


def _new_strength_blocks_match(
    expected: list[dict[str, Any]], actual: Any,
    catalogue: dict[str, dict[str, Any]], first_new_block: int,
) -> bool:
    """Compare only rebuilt blocks by prescription; existing blocks stay exact."""
    if (not isinstance(actual, list) or len(actual) != len(expected)
            or actual[:first_new_block] != expected[:first_new_block]):
        return False

    authored, persisted = expected[first_new_block:], actual[first_new_block:]
    try:
        if _authored_strength_blocks(authored, catalogue) != _authored_strength_blocks(persisted):
            return False
        for before_block, after_block in zip(authored, persisted, strict=True):
            if bool(before_block.get("isComplete")) != bool(after_block.get("isComplete")):
                return False
            for before_rx, after_rx in zip(before_block["prescriptions"], after_block["prescriptions"], strict=True):
                if (bool(before_rx.get("isComplete")) != bool(after_rx.get("isComplete"))
                        or [p["parameter"] for p in before_rx["parameters"]]
                        != [p["parameter"] for p in after_rx["parameters"]]):
                    return False
                for before_set, after_set in zip(before_rx["sets"], after_rx["sets"], strict=True):
                    if bool(before_set.get("isComplete")) != bool(after_set.get("isComplete")):
                        return False
                    before_values = {p["parameter"]: p.get("executedValue") for p in before_set["parameterValues"]}
                    after_values = {p["parameter"]: p.get("executedValue") for p in after_set["parameterValues"]}
                    if before_values != after_values:
                        return False
    except (KeyError, TypeError, AttributeError, ValueError):
        return False
    return True


async def _save_verified_strength_update(
    http: httpx.AsyncClient, headers: dict[str, str], workout: dict[str, Any], plan_id: int | None,
    *,
    authored_catalogue: dict[str, dict[str, Any]] | None = None,
    first_new_block: int = 0,
) -> dict[str, Any]:
    """Save once and verify the full object, even when the response is lost."""
    workout_id = str(workout["id"])
    path = "/workouts/save" if plan_id is None else f"/plans/{plan_id}/workouts/save"
    try:
        response = await http.post(_NATIVE_ACTIVITY + path, headers=headers, json=workout)
    except httpx.RequestError:
        response = None
    if response is not None and response.status_code in (401, 403):
        return {**_map_status(response.status_code, ""), "workout_id": workout_id}
    persisted = await _native_workout_detail(http, headers, workout_id)
    differences = [
        key for key in sorted(workout.keys() | (persisted or {}).keys())
        if key != "lastUpdatedAt" and (persisted is None or key not in persisted
                                      or key not in workout or persisted[key] != workout[key])
    ]
    if persisted is not None and authored_catalogue is not None:
        differences = [key for key in differences if key != "blocks"]
        if not _new_strength_blocks_match(
            workout["blocks"], persisted.get("blocks"), authored_catalogue, first_new_block,
        ):
            differences.append("blocks")
    if differences or persisted is None:
        return {
            **_err("READBACK_FAILED", "Native update could not be verified. Inspect before retrying."),
            "workout_id": workout_id, "changed_fields": differences,
            "provider_status": response.status_code if response is not None else None,
        }
    return {"workout_id": workout_id, "readback_verified": True}


async def _private_strength_plan(client: TPClient, plan_id: int) -> dict[str, Any] | None:
    owner = await client._get_user_data()
    response = await client.get(f"/plans/v1/plans/{plan_id}")
    plan = response.data if not response.is_error else None
    if not isinstance(owner, dict) or type(owner.get("personId")) is not int or not isinstance(plan, dict):
        return None
    calendar_id = plan.get("planPersonId")
    if (plan.get("planId") != plan_id or plan.get("ownerPersonId") != owner["personId"]
            or plan.get("isPublic") is not False or plan.get("price") not in (0, None)
            or type(calendar_id) is not int or calendar_id <= 0):
        return None
    return plan



def _relative_strength_date(plan: dict[str, Any], week: int, weekday: int) -> str | None:
    try:
        anchor = calendar_date.fromisoformat(str(plan.get("startDate"))[:10])
        return (anchor - timedelta(days=anchor.weekday()) + timedelta(weeks=week - 1, days=weekday)).isoformat()
    except (ValueError, OverflowError):
        return None


async def _set_strength_visibility(
    http: httpx.AsyncClient, headers: dict[str, str], calendar_id: int, is_hidden: bool,
    workout_ids: list[str] | None, start_date: str | None, end_date: str | None, dry_run: bool,
) -> dict[str, Any]:
    if workout_ids is None:
        if start_date is None or end_date is None or not (
            _valid_calendar_date(start_date) and _valid_calendar_date(end_date) and start_date <= end_date
        ):
            return _err("VALIDATION_ERROR", "Supply workout_ids or a valid inclusive date range.")
        url = f"{_NATIVE_ACTIVITY}/workouts/calendar/{calendar_id}/{start_date}/{end_date}"
        try:
            response = await http.get(url, headers=headers)
            raw = response.json() if response.status_code == 200 else None
            rows = raw.get("data") if isinstance(raw, dict) else raw
        except (httpx.RequestError, ValueError):
            rows = None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return _err("PREFLIGHT_UNAVAILABLE", "Could not verify the native calendar inventory.")
        workout_ids = [
            str(row.get("id")) for row in rows if row.get("workoutType") == "StructuredStrength"
            and start_date <= str(row.get("prescribedDate") or "")[:10] <= end_date
        ]
    elif start_date is not None or end_date is not None or not workout_ids:
        return _err("VALIDATION_ERROR", "Supply either workout_ids or an inclusive date range.")
    if any(not isinstance(wid, str) or not wid.isascii() or not wid.isdigit() or int(wid) <= 0
           for wid in workout_ids) or len(set(workout_ids)) != len(workout_ids):
        return _err("VALIDATION_ERROR", "Workout IDs must be unique positive IDs.")
    pending = []
    results = []
    for wid in workout_ids:
        doc = await _native_workout_detail(http, headers, wid)
        if doc is None or not _native_workout_in_scope(doc, wid, calendar_id, None):
            return {**_err("PROTECTED_RESOURCE", "Native workout is outside the selected calendar."),
                    "workout_id": wid, "provider_writes": 0}
        if type(doc.get("isHidden")) is not bool:
            return {**_err("VISIBILITY_UNAVAILABLE", "The provider did not return a visibility value."),
                    "workout_id": wid, "provider_writes": 0}
        if start_date is not None and end_date is not None and not (
            start_date <= str(doc.get("prescribedDate") or "")[:10] <= end_date
        ):
            return {**_err("PROVIDER_DRIFT", "A native workout moved outside the selected range."),
                    "workout_id": wid, "provider_writes": 0}
        if is_hidden and not doc["isHidden"] and _has_strength_history(doc):
            return {**_err("PROTECTED_RESOURCE", "An executed native workout cannot be hidden."),
                    "workout_id": wid, "provider_writes": 0}
        if doc["isHidden"] is is_hidden:
            results.append({"workout_id": wid, "already_current": True})
        else:
            pending.append(doc)
    result = {"calendar_id": calendar_id, "is_hidden": is_hidden, "dry_run": dry_run,
              "matching": len(workout_ids), "to_change": [str(doc["id"]) for doc in pending]}
    if dry_run:
        return {**result, "provider_writes": 0, "workouts": results}
    for doc in pending:
        wid = str(doc["id"])
        current = await _native_workout_detail(http, headers, wid)
        if current != doc:
            return {**result, **_err("PROVIDER_DRIFT", "Workout changed after preflight."),
                    "workout_id": wid, "workouts": results}
        saved = await _save_verified_strength_update(http, headers, {**doc, "isHidden": is_hidden}, None)
        if saved.get("isError"):
            return {**result, **saved, "workouts": results}
        results.append(saved)
    return {**result, "workouts": results, "readback_verified": True}


async def tp_update_strength_workout(
    workout_id: str | None = None,
    blocks: list[dict[str, Any]] | None = None,
    title: str | None = None,
    instructions: str | None = None,
    mode: str = "replace",
    mark_complete: bool = False,
    dry_run: bool = False,
    prescription_edits: list[dict[str, Any]] | None = None,
    strength_duration_seconds: int | None = None,
    is_hidden: bool | None = None,
    workout_ids: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    plan_id: int | None = None,
    move_to_date: str | None = None,
    move_to_week: int | None = None,
    move_to_weekday: int | None = None,
) -> dict[str, Any]:
    """Update an existing strength workout in place (blocks, title, instructions).

    Fetches the full workout, applies the requested changes, and posts the whole
    document back to the upsert endpoint. Everything not explicitly changed is
    preserved — including Garmin-derived training load and the attached FIT file
    — which makes this the correct way to fill in a device-synced workout that
    arrived with an empty structure. Never delete-and-recreate for that: the
    exercise detail can be rebuilt, the HR-derived TSS cannot.

    Args:
        workout_id: The strength workout ID (from tp_get_strength_workouts).
        blocks: Optional replacement/additional blocks, same shape as
            tp_create_strength_workout. Omit to leave the structure alone (e.g.
            when only retitling, or only marking an existing plan complete).
        title: Optional new title.
        instructions: Optional new session instructions.
        mode: "replace" (default) swaps the block list for `blocks`; "append"
            adds them after the existing blocks.
        mark_complete: Mark every set complete and copy prescribed values into
            executed ones, so the workout reports real volume and compliance.
            Use when logging a session already performed. Existing executed
            values are left untouched.
        dry_run: Validate the update and report changes without writing.
        prescription_edits: Batch of existing prescribed values to edit by
            block_id, prescription_id, set_id and parameter. The value changes
            independently of the executed value and completion state.

    Returns:
        Dict with the workout_id, before/after block and set counts, the fields
        changed, and (for dry runs) `dry_run: True` with nothing written.
    """
    batch = workout_ids is not None or start_date is not None or end_date is not None
    wid = str(workout_id or "").strip()
    if is_hidden is not None and type(is_hidden) is not bool:
        return _err("VALIDATION_ERROR", "is_hidden must be a boolean.")
    if strength_duration_seconds is not None and not _positive_duration(strength_duration_seconds):
        return _err("VALIDATION_ERROR", "strength_duration_seconds must be a positive integer.")
    if plan_id is not None and (type(plan_id) is not int or plan_id <= 0):
        return _err("VALIDATION_ERROR", "plan_id must be a positive integer.")
    plan_move = move_to_week is not None or move_to_weekday is not None
    if plan_move and (plan_id is None or move_to_date is not None or type(move_to_week) is not int
                      or move_to_week < 1 or type(move_to_weekday) is not int or not 0 <= move_to_weekday <= 6):
        return _err("VALIDATION_ERROR", "For plan moves, supply plan_id, move_to_week and move_to_weekday (Monday=0).")
    if move_to_date is not None and (plan_id is not None or not _valid_calendar_date(move_to_date)):
        return _err("VALIDATION_ERROR", "For calendar moves, supply move_to_date in YYYY-MM-DD format.")
    if batch:
        if (wid or plan_id is not None or is_hidden is None or blocks is not None
                or title is not None or instructions is not None or mark_complete
                or prescription_edits is not None or strength_duration_seconds is not None or move_to_date is not None):
            return _err("VALIDATION_ERROR", "Batch selectors support calendar visibility only.")
        async with TPClient() as client:
            athlete_id, access, err = await _access(client)
            if err:
                return err
            async with _NATIVE_EDIT_LOCK, httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as http:
                return await _set_strength_visibility(
                    http, _headers(access), athlete_id, is_hidden, workout_ids, start_date, end_date, dry_run,
                )
    if not wid or not wid.isascii() or not wid.isdigit() or int(wid) <= 0:
        return _err("VALIDATION_ERROR", "workout_id must be a positive ID.")
    if plan_id is not None and (is_hidden is not None or mark_complete):
        return _err("VALIDATION_ERROR", "Plan edits support prescription fields, not athlete visibility or completion.")
    if mode not in ("replace", "append"):
        return _err("VALIDATION_ERROR", f"mode must be 'replace' or 'append', got {mode!r}.")
    if blocks is not None:
        if not isinstance(blocks, list):
            return _err("VALIDATION_ERROR", "blocks must be a list.")
        invalid = _validate_blocks(blocks, allow_unresolved=True)
        if invalid:
            return _err("VALIDATION_ERROR", invalid)
    if prescription_edits is not None and (blocks is not None or mark_complete):
        return _err("VALIDATION_ERROR", "Prescription edits cannot be combined with blocks or mark_complete.")
    if all(value is None for value in (
        blocks, title, instructions, prescription_edits, strength_duration_seconds, is_hidden,
        move_to_date, move_to_week,
    )) and not mark_complete:
        return _err("VALIDATION_ERROR", "Nothing to update.")
    verified_update = any(value is not None for value in (
        prescription_edits, strength_duration_seconds, is_hidden, plan_id, move_to_date,
    ))

    async with TPClient() as client:
        athlete_id, access, err = await _access(client)
        if err:
            return err
        if plan_id is not None:
            plan = await _private_strength_plan(client, plan_id)
            if plan is None:
                return _err("PROTECTED_RESOURCE", "Could not verify ownership of a private Training Plan.")
            athlete_id = plan["planPersonId"]
            if move_to_week is not None and move_to_weekday is not None:
                move_to_date = _relative_strength_date(plan, move_to_week, move_to_weekday)
                if move_to_date is None:
                    return _err("PLAN_ANCHOR_UNAVAILABLE", "Could not resolve the relative plan date.")
        try:
            async with _NATIVE_EDIT_LOCK, httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.get(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}",
                    headers=_headers(access),
                )
                if r.status_code != 200:
                    return _map_status(r.status_code, r.text)
                doc = r.json().get("data") or {}
                if not doc:
                    return _err("NOT_FOUND", "Strength workout not found.")

                if verified_update and not _native_workout_in_scope(doc, wid, athlete_id, plan_id):
                    return _err("PROTECTED_RESOURCE", "Workout is outside the selected calendar or plan.")
                before = dict(doc.get("snapshot") or {})
                original = copy.deepcopy(doc)
                changed: list[str] = []
                historical = _has_strength_history(doc)
                if move_to_date is not None:
                    current_date = str(doc.get("prescribedDate") or "")
                    if historical or not _valid_calendar_date(current_date[:10]):
                        return _err("PROTECTED_RESOURCE", "Only planned native sessions can be moved.")
                    doc["prescribedDate"] = move_to_date + current_date[10:]
                    start = doc.get("prescribedStartTime")
                    if isinstance(start, str) and start.startswith(current_date[:10] + "T"):
                        doc["prescribedStartTime"] = move_to_date + start[10:]
                    changed.append("prescribedDate")
                if ((blocks is not None or prescription_edits is not None) and not historical
                        and strength_duration_seconds is None):
                    return _err("DURATION_REQUIRED", "Supply the recalculated strength_duration_seconds.")

                if prescription_edits is not None:
                    try:
                        _apply_prescription_edits(doc, prescription_edits)
                    except ValueError as exc:
                        return _err("VALIDATION_ERROR", str(exc))
                    changed.append("prescription_edits")

                first_new_block = 0
                authored_catalogue = None
                if blocks is not None:
                    catalogue = await _resolve_block_exercises(blocks, h, access)
                    authored_catalogue = catalogue
                    _assert_native_strength_media(blocks, catalogue)
                    new_blocks = _build_strength_blocks(blocks, catalogue)
                    if mode == "append":
                        previous_blocks = doc.get("blocks") or []
                        first_new_block = len(previous_blocks)
                        doc["blocks"] = previous_blocks + new_blocks
                    else:
                        doc["blocks"] = new_blocks
                    changed.append(f"blocks ({mode})")

                if title is not None:
                    doc["title"] = str(title).strip()
                    changed.append("title")
                if instructions is not None:
                    doc["instructions"] = instructions
                    changed.append("instructions")
                if mark_complete:
                    _mark_complete(doc.get("blocks") or [])
                    changed.append("mark_complete")

                if strength_duration_seconds is not None:
                    doc["prescribedDurationInSeconds"] = strength_duration_seconds
                    changed.append("prescribedDurationInSeconds")
                if is_hidden is not None:
                    if type(doc.get("isHidden")) is not bool:
                        return _err("VISIBILITY_UNAVAILABLE", "The provider did not return a visibility value.")
                    if historical and is_hidden and not doc["isHidden"]:
                        return _err("PROTECTED_RESOURCE", "An executed native workout cannot be hidden.")
                    doc["isHidden"] = is_hidden
                    changed.append("isHidden")
                if blocks is not None or mark_complete:
                    doc["snapshot"] = {**before, **_recount(doc.get("blocks") or [])}
                snapshot = doc.get("snapshot") or {}

                if dry_run:
                    return {
                        "workout_id": wid,
                        "dry_run": True,
                        "changed": changed,
                        "sets_before": before.get("totalSets"),
                        "sets_after": snapshot.get("totalSets"),
                        "blocks_before": before.get("totalBlocks"),
                        "blocks_after": snapshot.get("totalBlocks"),
                        "strength_duration_seconds": doc.get("prescribedDurationInSeconds"),
                        "is_hidden": doc.get("isHidden"),
                    }
                if verified_update:
                    verified = ({"workout_id": wid, "readback_verified": True, "already_current": True}
                                if doc == original else
                                await _save_verified_strength_update(
                                    h, _headers(access), doc, plan_id,
                                    authored_catalogue=authored_catalogue, first_new_block=first_new_block,
                                ))
                    return {**verified, "changed": changed, "title": doc.get("title"),
                            "strength_duration_seconds": doc.get("prescribedDurationInSeconds"),
                            "is_hidden": doc.get("isHidden"), "blocks_before": before.get("totalBlocks"),
                            "blocks_after": snapshot.get("totalBlocks"), "sets_before": before.get("totalSets"),
                            "sets_after": snapshot.get("totalSets"), "completed_sets": snapshot.get("completedSets")}


                r = await h.post(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/save",
                    headers=_headers(access),
                    json=doc,
                )
        except ExerciseCatalogueError as exc:
            return _err("EXERCISE_CATALOGUE_UNAVAILABLE", str(exc))
        except ExerciseMediaGateError as exc:
            return _err("EXERCISE_MEDIA_NOT_READY", str(exc))
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength update timed out.")
        except httpx.RequestError:
            logger.exception("Network error updating strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            try:
                errs = r.json().get("errors")
                if errs:
                    return _err("API_ERROR", f"Strength API rejected the update: {errs}")
            except Exception:
                pass
            return _map_status(r.status_code, r.text)

        data = r.json().get("data") or {}
        snap = data.get("snapshot") or snapshot
        returned = str(data.get("id")) if data.get("id") is not None else wid
        result = {
            "workout_id": returned,
            "title": doc.get("title"),
            "changed": changed,
            "blocks_before": before.get("totalBlocks"),
            "blocks_after": snap.get("totalBlocks"),
            "sets_before": before.get("totalSets"),
            "sets_after": snap.get("totalSets"),
            "completed_sets": snap.get("completedSets"),
        }
        # The upsert must edit in place; a different id means a duplicate was
        # created and the caller needs to know immediately.
        if returned != wid:
            result["warning"] = (
                f"Server returned id {returned}, expected {wid} — a duplicate may "
                f"have been created. Check the calendar for that date."
            )
        return result


async def tp_get_strength_summary(workout_id: str) -> dict[str, Any]:
    """Get a strength workout's compliance summary (blocks / sets completed).

    Args:
        workout_id: The strength workout ID (from tp_create_strength_workout).

    Returns:
        Dict with compliance state/percent and block/prescription/set totals.
    """
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.get(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}/summary",
                    headers=_headers(access),
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength summary timed out.")
        except httpx.RequestError:
            logger.exception("Network error reading strength summary")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            return _map_status(r.status_code, r.text)
        d = r.json().get("data", {})
        return {
            "workout_id": wid,
            "compliance_state": d.get("complianceState"),
            "compliance_percent": d.get("compliancePercent"),
            "total_blocks": d.get("totalBlocks"),
            "completed_blocks": d.get("completedBlocks"),
            "total_prescriptions": d.get("totalPrescriptions"),
            "completed_prescriptions": d.get("completedPrescriptions"),
            "total_sets": d.get("totalSets"),
            "completed_sets": d.get("completedSets"),
            "rpe": d.get("rpe"),
            "feel": d.get("feel"),
        }


def _min(seconds: Any) -> float | None:
    """Seconds → minutes (1 dp), or None."""
    if seconds is None:
        return None
    try:
        return round(float(seconds) / 60.0, 1)
    except (TypeError, ValueError):
        return None


def _fmt_set(s: dict[str, Any]) -> dict[str, Any]:
    """Flatten one set's parameterValues into prescribed/executed maps."""
    prescribed: dict[str, Any] = {}
    executed: dict[str, Any] = {}
    for pv in s.get("parameterValues") or []:
        p = pv.get("parameter")
        if not p:
            continue
        if pv.get("prescribedValue") is not None:
            prescribed[p] = pv["prescribedValue"]
        if pv.get("executedValue") is not None:
            executed[p] = pv["executedValue"]
    return {"set_id": s.get("id"), "prescribed": prescribed, "executed": executed,
            "complete": bool(s.get("isComplete"))}


def _fmt_prescription(p: dict[str, Any]) -> dict[str, Any]:
    """One prescription = one exercise + its sets."""
    ex = p.get("exercise") or {}
    return {
        "prescription_id": p.get("id"),
        "exercise_id": ex.get("id"),
        "exercise": ex.get("title"),
        "video_url": ex.get("videoUrl"),
        "notes": p.get("coachNotes"),
        "compliance_percent": p.get("compliancePercent"),
        "sets": [_fmt_set(s) for s in (p.get("sets") or [])],
    }


def _fmt_workout_detail(d: dict[str, Any]) -> dict[str, Any]:
    """Project a full strength workout detail payload to the fields tools expose."""
    blocks_out = []
    for b in d.get("blocks") or []:
        blocks_out.append(
            {
                "block_id": b.get("id"),
                "type": b.get("blockType"),
                "title": b.get("title"),
                "notes": b.get("coachNotes"),
                "compliance_percent": b.get("compliancePercent"),
                "exercises": [_fmt_prescription(p) for p in (b.get("prescriptions") or [])],
            }
        )
    snap = d.get("snapshot") or {}
    return {
        "workout_id": str(d.get("id")),
        # Read-only, native provider ownership fields. Essential to distinguish
        # a private Training Plan workout from an orphan or athlete-calendar
        # object after a plan-scoped save (e.g. 33969338).
        "calendar_id": d.get("calendarId"),
        "provider_plan_id": d.get("planId"),
        "provider_training_plan_id": d.get("trainingPlanId"),
        "date": d.get("prescribedDate"),
        "title": d.get("title"),
        "workout_type": d.get("workoutType"),
        "instructions": d.get("instructions"),
        "prescribed_duration_min": _min(d.get("prescribedDurationInSeconds")),
        "strength_duration_seconds": d.get("prescribedDurationInSeconds"),
        "is_hidden": d.get("isHidden"),
        "executed_duration_min": _min(d.get("executedDurationInSeconds")),
        "compliance_state": d.get("complianceState"),
        "compliance_percent": d.get("compliancePercent"),
        "rpe": d.get("rpe"),
        "feel": d.get("feel"),
        "total_sets": snap.get("totalSets"),
        "completed_sets": snap.get("completedSets"),
        "blocks": blocks_out,
    }


async def tp_get_strength_workouts(start_date: str, end_date: str) -> dict[str, Any]:
    """List structured strength (gym) workouts on the athlete's calendar in a date range.

    Strength workouts from TrainingPeaks' strength builder live on a separate API
    from endurance workouts and do NOT appear in `tp_get_workouts`. Use this to
    discover them (and their IDs), then `tp_get_strength_workout` for full detail.

    Args:
        start_date: Range start, YYYY-MM-DD.
        end_date: Range end, YYYY-MM-DD (inclusive).

    Returns:
        Dict with `count`, `date_range`, and `workouts` — each with workout_id,
        date, title, workout_type, planned duration, compliance, set totals, and
        an ordered `exercises` preview (from the workout's sequence summary).
    """
    start = str(start_date).strip()
    end = str(end_date).strip()
    if not start or not end:
        return _err("VALIDATION_ERROR", "start_date and end_date are required (YYYY-MM-DD).")

    async with TPClient() as client:
        athlete_id, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.get(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/calendar/{athlete_id}/{start}/{end}",
                    headers=_headers(access),
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength list timed out.")
        except httpx.RequestError:
            logger.exception("Network error listing strength workouts")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            return _map_status(r.status_code, r.text)

        # This endpoint returns a bare JSON array of workout summaries.
        items = r.json()
        if not isinstance(items, list):
            items = items.get("data") or []
        workouts = [
            {
                "workout_id": str(w.get("id")),
                "date": w.get("prescribedDate"),
                "title": w.get("title"),
                "workout_type": w.get("workoutType"),
                "prescribed_duration_min": _min(w.get("prescribedDurationInSeconds")),
                "strength_duration_seconds": w.get("prescribedDurationInSeconds"),
                "is_hidden": w.get("isHidden"),
                "compliance_state": w.get("complianceState"),
                "compliance_percent": w.get("compliancePercent"),
                "total_sets": w.get("totalSets"),
                "completed_sets": w.get("completedSets"),
                "exercises": [
                    s.get("title") for s in (w.get("sequenceSummary") or []) if s.get("title")
                ],
            }
            for w in items
        ]
        workouts.sort(key=lambda w: w["date"] or "")
        return {
            "count": len(workouts),
            "date_range": {"start": start, "end": end},
            "workouts": workouts,
        }


async def tp_get_strength_workout(workout_id: str) -> dict[str, Any]:
    """Get a strength workout's full detail: blocks, exercises, sets, weights.

    Args:
        workout_id: The strength workout ID (from tp_get_strength_workouts).

    Returns:
        Dict with the workout metadata (date, title, duration, compliance, RPE,
        feel) and `blocks` → `exercises` → `sets`, each set giving prescribed vs
        executed parameter values (Reps, WeightKg, …) and a completion flag.
    """
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.get(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}",
                    headers=_headers(access),
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength detail timed out.")
        except httpx.RequestError:
            logger.exception("Network error reading strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            return _map_status(r.status_code, r.text)
        d = r.json().get("data") or {}
        if not d:
            return _err("NOT_FOUND", "Strength workout not found.")
        return _fmt_workout_detail(d)


async def tp_delete_strength_workout(workout_id: str) -> dict[str, Any]:
    """Delete a strength workout.

    Args:
        workout_id: The strength workout ID to delete.

    Returns:
        Dict confirming deletion.
    """
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.delete(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}",
                    headers=_headers(access),
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength delete timed out.")
        except httpx.RequestError:
            logger.exception("Network error deleting strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code not in (200, 204):
            return _map_status(r.status_code, r.text)
        return {"deleted": True, "workout_id": wid}


# --- Plan-scope Strength pilot (strictly isolated) ---

# --- Plan-scope Strength pilot (strictly isolated) ---
async def tp_create_strength_plan_lab_probe(dry_run: bool = True) -> dict[str, Any]:
    """Inspect, then optionally attempt ONE new Strength Builder in lab plan 684543.

    The plan-specific POST path was observed in the coach's browser HAR.
    A create operation via that path is NOT yet proven. Never retries a POST.
    No athlete-calendar write route is used by this function.
    """
    plan_id = 684543
    plan_title = "[MCP TEST] TP Native Strength Plan Route 2026-10-09"
    sample_id = "33903234"
    trial_date = "2027-08-05"
    plan_person_id = 6678164
    expected_count = 6
    trial_title = "[MCP TEST] Native Strength Plan route - Goblet 1x7"
    if type(dry_run) is not bool:
        return _err("VALIDATION_ERROR", "dry_run must be boolean.")
    async with TPClient() as client:
        owner = await client._get_user_data()
        if not isinstance(owner, dict) or owner.get("personId") != 2116886:
            return _err("PROTECTED_RESOURCE", "Lab owner does not match.")
        detail = await client.get(f"/plans/v1/plans/{plan_id}")
        if detail.is_error or not isinstance(detail.data, dict):
            return _err("PLAN_UNAVAILABLE", "Lab plan cannot be verified; no write.")
        plan = detail.data
        if (plan.get("planId") != plan_id
            or plan.get("title") != plan_title
            or (plan.get("startDate") or "")[:10] != "2026-10-07"
            or plan.get("workoutCount") != expected_count
            or plan.get("isPublic") is not False
            or plan.get("planPersonId") != plan_person_id
            or plan.get("price") not in (None, 0)):
            return _err("PROTECTED_RESOURCE",
                        "Lab identity, privacy, anchor or prior count changed.")
        _, access, error = await _access(client)
        if error:
            return error
        async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
            source = await h.get(
                f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{sample_id}",
                headers=_headers(access),
            )
            if source.status_code != 200:
                return _err("SOURCE_UNAVAILABLE", "Lab Strength source not readable.")
            try:
                raw = source.json().get("data") or {}
            except (ValueError, TypeError):
                return _err("SOURCE_UNVERIFIED", "Lab Strength JSON invalid.")
            snap = raw.get("snapshot") or {}
            if (str(raw.get("id")) != sample_id
                or raw.get("workoutType") != "StructuredStrength"
                or (raw.get("prescribedDate") or "")[:10] != "2027-08-04"
                or (snap.get("totalSets") or 0) != 1):
                return _err("SOURCE_UNVERIFIED", "Source Strength pilot changed.")
            blocks = raw.get("blocks") or []
            try:
                pres = blocks[0]["prescriptions"][0]
                paramvals = pres["sets"][0]["parameterValues"]
                ex = pres.get("exercise") or {}
                correct = (
                    ex.get("title") == "Goblet Squat"
                    and any(p.get("parameter") == "Reps"
                            and str(p.get("prescribedValue")) == "7"
                            for p in paramvals)
                )
                calendar_id = int(raw.get("calendarId"))
            except (ValueError, TypeError, KeyError, IndexError):
                correct, calendar_id = False, 0
            if not correct or calendar_id != plan_person_id:
                return _err("SOURCE_UNVERIFIED",
                            "Source exercise, 1x7 dose or plan calendar ID not verified.")
            route = f"{STRENGTH_API_BASE}/rx/activity/v1/plans/{plan_id}/workouts"
            slot_url = f"{route}/{trial_date}/2027-08-06"
            slot_before = await h.get(slot_url, headers=_headers(access))
            if slot_before.status_code != 200:
                return _err("NATIVE_MEMBERSHIP_UNAVAILABLE", "Could not inspect the native LAB slot.")
            slot = slot_before.json()
            slot = slot.get("data") if isinstance(slot, dict) else slot
            if not isinstance(slot, list) or any(not isinstance(row, dict) for row in slot):
                return _err("NATIVE_MEMBERSHIP_BAD_SHAPE", "Unexpected native LAB slot format.")
            if any(row.get("title") == trial_title for row in slot):
                return _err("ALREADY_EXISTS_IN_TARGET", "The exact LAB trial already exists.")

            if dry_run:
                return {
                    "success": True, "dry_run": True, "plan_id": plan_id,
                    "source_workout_id": sample_id,
                    "source_calendar_matches_plan": True,
                    "observed_provider_route":
                        f"/rx/activity/v1/plans/{plan_id}/workouts/save",
                    "planned_date": trial_date, "planned_title": trial_title,
                    "write_performed": False,
                    "warning": "Creating a new Strength object on this route is not yet proven.",
                }
            trial = _build_payload(
                calendar_id, trial_date, trial_title,
                [{"type": "SingleExercise",
                  "title": "Plan-scoped route test",
                  "exercises": [{"id": "144", "sets": [{"Reps": 7}]}]}],
                "Private lab test only; not part of a product or athlete calendar.",
            )
            try:
                response = await h.post(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/plans/{plan_id}/workouts/save",
                    headers=_headers(access), json=trial,
                )
            except httpx.RequestError:
                return _err("AMBIGUOUS_POST",
                            "Network failure; never retry before checking lab UI.")
            if response.status_code != 200:
                return _err("PROVIDER_REJECTED",
                            f"Plan-specific Strength create returned HTTP {response.status_code}.")
            try:
                response_data = response.json().get("data") or {}
            except (ValueError, TypeError):
                return _err("AMBIGUOUS_POST", "Provider success but unreadable response.")
            new_id = str(response_data.get("id") or trial["id"])
            check = await h.get(
                f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{new_id}",
                headers=_headers(access),
            )
            if check.status_code != 200:
                return _err("AMBIGUOUS_POST",
                            "Provider acknowledged but native readback failed; do not retry.")
            native = check.json().get("data") or {}
            refreshed = await client.get(f"/plans/v1/plans/{plan_id}")
            updated = refreshed.data if not refreshed.is_error else {}
            member_response = await h.get(slot_url, headers=_headers(access))
            members = member_response.json() if member_response.status_code == 200 else None
            members = members.get("data") if isinstance(members, dict) else members
            return {
                "success": (
                    native.get("workoutType") == "StructuredStrength"
                    and native.get("title") == trial_title
                    and native.get("calendarId") == plan_person_id
                    and str(native.get("prescribedDate") or "")[:10] == trial_date
                    and (native.get("snapshot") or {}).get("totalSets") == 1
                    and isinstance(members, list)
                    and sum(isinstance(row, dict) and str(row.get("id")) == new_id for row in members) == 1
                    and isinstance(updated, dict)
                    and updated.get("workoutCount") == expected_count + 1
                ),
                "plan_id": plan_id, "workout_id": new_id,
                "native_type": native.get("workoutType"),
                "title": native.get("title"),
                "workout_count_after": (updated or {}).get("workoutCount"),
                "provider_acknowledged": True,
                "manual_plan_ui_confirmation_still_required": True,
                "never_retry_without_inspection": True,
            }

async def tp_batch_add_intermediate_strength(
    items: list[dict[str, Any]],
    expected_plan_count: int,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Add native Strength Builder sessions to private Intermediate 684602 only.

    Archive-authored structure and text are supplied by the caller. Plan scope,
    immutable source, expected count, exact postreadback, no automatic retries.
    Unlike standard workout endpoints, the legacy plan-workouts reader cannot
    see StructuredStrength, so GET plan.workoutCount and Strength GET are used.
    """
    from datetime import date as dt
    from datetime import timedelta

    plan_id = 684602
    plan_title = "[MCP TEST] IRONMAN Intermediate Assembly 24W"
    if type(dry_run) is not bool or type(expected_plan_count) is not int:
        return _err("VALIDATION_ERROR", "Require boolean dry_run and integer expected_plan_count.")
    if not isinstance(items, list) or not 1 <= len(items) <= 8:
        return _err("VALIDATION_ERROR", "Require 1-8 strength workouts per batch.")
    valid_days = {"TUE": 1, "WED": 2, "THU": 3, "FRI": 4}
    manifest = []
    signatures = set()
    for item in items:
        if not isinstance(item, dict):
            return _err("VALIDATION_ERROR", "Each item must be an object.")
        week = item.get("week")
        day = item.get("day")
        uid = item.get("uid")
        title = item.get("title")
        instructions = item.get("instructions")
        blocks = item.get("blocks")
        if (type(week) is not int or week < 1 or week > 22
            or day not in valid_days
            or not isinstance(uid, str)
            or uid != f"IMINT24W-W{week:02d}-{day}-STRENGTH-0{3 if day == 'TUE' or day == 'FRI' else 2}"
            or not isinstance(title, str)
            or not title.startswith(f"IRONMAN | STRENGTH | W{week:02d} {day} | ")
            or not isinstance(instructions, str)
            or len(instructions) < 180
            or len(instructions) > 1000):
            return _err("VALIDATION_ERROR", f"Invalid strength identity, title or notes for {uid}.")
        invalid = _validate_blocks(blocks)
        if invalid:
            return _err("VALIDATION_ERROR", f"{uid}: {invalid}")
        if (week, day) in signatures:
            return _err("VALIDATION_ERROR", "Duplicate week/day in batch.")
        signatures.add((week, day))
        date = (dt(2026, 10, 5) + timedelta(days=(week-1)*7 + valid_days[day])).isoformat()
        set_counts: list[int] = [len(e["sets"]) for b in blocks for e in b["exercises"]]
        total_sets = sum(set_counts)
        manifest.append({"uid": uid, "title": title, "date": date, "blocks": blocks,
                         "instructions": instructions,
                         "sets": total_sets})
    async with TPClient() as client:
        r = await client.get(f"/plans/v1/plans/{plan_id}")
        if r.is_error or not isinstance(r.data, dict):
            return _err("PLAN_UNAVAILABLE", "Intermediate staging plan could not be read.")
        plan = r.data
        if (plan.get("planId") != plan_id
            or (plan.get("title") or "").strip() != plan_title
            # Adding the two canonical W1 Monday notes moves the provider
            # startDate from Tue 2026-10-06 to Mon 2026-10-05. Both are
            # validated W1 anchors for the exact same private plan.
            or (plan.get("startDate") or "")[:10] not in ("2026-10-05", "2026-10-06")
            or plan.get("weekCount") != 24
            or plan.get("price") not in (None, 0)
            or plan.get("workoutCount") != expected_plan_count
            or expected_plan_count < 229 or expected_plan_count > 259):
            return _err("PROTECTED_RESOURCE", "Plan identity/count changed; stop before write.")
        if dry_run:
            return {"success": True, "dry_run": True, "plan_id": plan_id,
                    "expected_plan_count": expected_plan_count,
                    "batch_count": len(manifest), "total_sets": sum(x["sets"] for x in manifest),
                    "manifest": [{"uid": z["uid"], "title": z["title"],
                                  "date": z["date"], "sets": z["sets"]} for z in manifest],
                    "write_performed": False}
        _, access, err = await _access(client)
        if err:
            return err
        # Native Strength plan routing uses each plan's planPersonId as the
        # payload calendarId. Reusing the LAB workout's calendarId silently
        # attached Intermediate workout 33969338 to LAB plan 684543, even
        # when the URL named the Intermediate plan. Never repeat that.
        lab = await client.get("/plans/v1/plans/684543")
        lab_data = lab.data if not lab.is_error and isinstance(lab.data, dict) else {}
        try:
            calendar_id = int(plan.get("planPersonId"))
            lab_person_id = int(lab_data.get("planPersonId"))
            lab_owner = int(lab_data.get("ownerPersonId"))
            target_owner = int(plan.get("ownerPersonId"))
        except (TypeError, ValueError):
            return _err("PLAN_PERSON_UNAVAILABLE", "Provider plan-person mapping unavailable.")
        if (calendar_id <= 0 or lab_person_id <= 0
            or calendar_id == lab_person_id
            or lab_data.get("planId") != 684543
            or (lab_data.get("title") or "").strip()
                != "[MCP TEST] TP Native Strength Plan Route 2026-10-09"
            # A misrouted W01 native Strength expanded the sacrificial LAB
            # technical span (1 -> 44 weeks) without changing its actual
            # relative workout design. Confirm the observed abnormal state
            # instead of silently assuming it is still a one-week plan.
            or lab_data.get("weekCount") != 44
            or (lab_data.get("startDate") or "")[:10] != "2026-10-07"
            or lab_data.get("workoutCount") != 5
            or lab_owner <= 0 or lab_owner != target_owner):
            return _err("PLAN_PERSON_MISMATCH", "Protected plan-person mapping changed.")
        async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
            source = await h.get(f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/33903234",
                                 headers=_headers(access))
            if source.status_code != 200:
                return _err("SOURCE_UNAVAILABLE", "Lab native source not readable.")
            src = source.json().get("data") or {}
            try:
                source_calendar_id = int(src.get("calendarId"))
            except (TypeError, ValueError):
                source_calendar_id = 0
            if (str(src.get("id")) != "33903234"
                or src.get("workoutType") != "StructuredStrength"
                or (src.get("prescribedDate") or "")[:10] != "2027-08-04"
                or (src.get("snapshot") or {}).get("totalSets") != 1
                or source_calendar_id != lab_person_id):
                return _err("SOURCE_UNVERIFIED", "LAB Strength calendarId did not match LAB planPersonId.")
            saved: list[dict[str, Any]] = []
            for z in manifest:
                # Stop before each write if provider count has drifted.
                fresh = await client.get(f"/plans/v1/plans/{plan_id}")
                if (fresh.is_error or (fresh.data or {}).get("workoutCount")
                    != expected_plan_count + len(saved)):
                    return {"success": False, "partial_writes": saved,
                            "error_code": "PLAN_DRIFT", "never_retry_without_readback": True}
                # Check target plan's native Strength list at this relative
                # calendar slot; classic plan workouts reader omits Strength.
                slot_end = (dt.fromisoformat(z["date"]) + timedelta(days=1)).isoformat()
                slot_url = (f"{STRENGTH_API_BASE}/rx/activity/v1/plans/{plan_id}/workouts/"
                            f"{z['date']}/{slot_end}")
                slot_before = await h.get(slot_url, headers=_headers(access))
                if slot_before.status_code != 200:
                    return {"success": False, "partial_writes": saved,
                            "error_code": "NATIVE_MEMBERSHIP_UNAVAILABLE"}
                existing = slot_before.json()
                existing = existing.get("data") if isinstance(existing, dict) else existing
                if not isinstance(existing, list):
                    return {"success": False, "partial_writes": saved,
                            "error_code": "NATIVE_MEMBERSHIP_BAD_SHAPE"}
                if any(
                    isinstance(v, dict)
                    and (v.get("title") or "").strip() == z["title"]
                    for v in existing
                ):
                    return {"success": False, "partial_writes": saved,
                            "error_code": "ALREADY_EXISTS_IN_TARGET"}
                payload = _build_payload(calendar_id, z["date"], z["title"],
                                         z["blocks"], z["instructions"])
                try:
                    resp = await h.post(
                        f"{STRENGTH_API_BASE}/rx/activity/v1/plans/{plan_id}/workouts/save",
                        headers=_headers(access), json=payload,
                    )
                except httpx.RequestError:
                    return {"success": False, "partial_writes": saved,
                            "error_code": "AMBIGUOUS_POST",
                            "never_retry_without_readback": True}
                if resp.status_code != 200:
                    # A rejected request is not an ambiguous POST. Surface only
                    # bounded validation diagnostics, never headers or tokens.
                    validation: dict[str, Any] = {}
                    try:
                        problem = resp.json()
                        if isinstance(problem, dict):
                            for field in ("message", "error", "errorCode", "code"):
                                value = problem.get(field)
                                if isinstance(value, (str, int, float)):
                                    validation[field] = str(value)[:350]
                            issues = problem.get("errors")
                            if isinstance(issues, dict):
                                validation["fields"] = {
                                    str(k)[:80]: str(v)[:250]
                                    for k, v in list(issues.items())[:6]
                                }
                            elif isinstance(issues, list):
                                validation["issues"] = [str(v)[:250] for v in issues[:6]]
                    except (ValueError, TypeError):
                        pass
                    return {"success": False, "partial_writes": saved,
                            "error_code": "PROVIDER_REJECTED",
                            "http_status": resp.status_code,
                            "provider_validation": validation,
                            "never_retry_without_readback": True}
                try:
                    body = resp.json().get("data") or {}
                    workout_id = str(body.get("id") or payload["id"])
                except (ValueError, TypeError):
                    return {"success": False, "partial_writes": saved,
                            "error_code": "AMBIGUOUS_REPLY",
                            "never_retry_without_readback": True}
                check = await h.get(f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{workout_id}",
                                    headers=_headers(access))
                if check.status_code != 200:
                    return {"success": False, "partial_writes": saved,
                            "unverified_workout_id": workout_id,
                            "error_code": "READBACK_UNAVAILABLE",
                            "never_retry_without_readback": True}
                native = check.json().get("data") or {}
                expected_sets = z["sets"]
                actual_sets = (native.get("snapshot") or {}).get("totalSets")
                ref = await client.get(f"/plans/v1/plans/{plan_id}")
                count_after = (ref.data or {}).get("workoutCount") if not ref.is_error else None
                slot_after = await h.get(slot_url, headers=_headers(access))
                membership_verified = False
                if slot_after.status_code == 200:
                    listed = slot_after.json()
                    listed = listed.get("data") if isinstance(listed, dict) else listed
                    membership_verified = isinstance(listed, list) and any(
                        isinstance(v, dict)
                        and str(v.get("id") or v.get("workoutId")) == workout_id
                        for v in listed
                    )
                if (native.get("workoutType") != "StructuredStrength"
                    or native.get("title") != z["title"]
                    or (native.get("prescribedDate") or "")[:10] != z["date"]
                    or native.get("calendarId") != calendar_id
                    or native.get("instructions") != z["instructions"]
                    or actual_sets != expected_sets
                    or len(native.get("blocks") or []) != len(z["blocks"])
                    or not membership_verified
                    or count_after != expected_plan_count + len(saved) + 1):
                    return {"success": False, "partial_writes": saved,
                            "unverified_workout_id": workout_id,
                            "error_code": "READBACK_MISMATCH",
                            "actual_sets": actual_sets,
                            "plan_count": count_after,
                            "never_retry_without_readback": True}
                saved.append({"uid": z["uid"], "workout_id": workout_id,
                              "title": z["title"], "date": z["date"],
                              "blocks": len(z["blocks"]), "sets": actual_sets})
            return {"success": True, "dry_run": False, "plan_id": plan_id,
                    "written": len(saved), "native_exact": len(saved),
                    "workouts": saved, "count_after": expected_plan_count + len(saved)}


