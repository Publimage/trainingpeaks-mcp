"""Request-time resolution of workout sources from the existing Archive Master.

This is not a second catalog or a writer. The caller supplies an authorized
reader of the current workbook and the existing provider reader. Discovery
does not constitute approval, physiological suitability or permission to
publish. The coaching layer evaluates the actual prescription; the existing
copy/adaptation and publishing gates remain responsible for execution.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

Table = Sequence[Sequence[Any]]
Workbook = Mapping[str, Table]
Reader = Callable[[], Workbook]

_INDEX = (
    "Library ID", "Item ID", "Libreria", "Titolo rilevato",
    "UID collegati", "Verifica editoriale e rilievi",
)
_SPORT = {
    "nuoto": "swim", "swimming": "swim", "swim": "swim",
    "bici": "bike", "cycling": "bike", "bike": "bike",
    "corsa": "run", "running": "run", "run": "run",
    "forza nativa": "strength", "strength": "strength",
}
_MARKER = re.compile(
    r"\b(?:RIFERIMENTO_[A-Z]+|ST_REFERENCE(?:_SELECTION)?|"
    r"CONSOLIDAMENTO_[A-Z]+)_\d{8}\s*:\s*([A-Z_]+)"
)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _rows(table: Table, required: Sequence[str]) -> list[dict[str, Any]]:
    if not table:
        raise ValueError("ARCHIVE_TABLE_MISSING")
    header = [_text(value) for value in table[0]]
    if len(set(header)) != len(header) or not set(required) <= set(header):
        raise ValueError("ARCHIVE_SCHEMA_MISMATCH")
    return [
        {field: row[i] if i < len(row) else "" for i, field in enumerate(header)}
        for row in table[1:]
        if any(_text(value) for value in row)
    ]


def _table(workbook: Workbook, name: str, required: Sequence[str]):
    return _rows(workbook.get(name, ()), required)


def _uids(value: Any) -> set[str]:
    return {part.strip() for part in re.split(r"[|,;\n]", _text(value)) if part.strip()}


@dataclass(frozen=True)
class WorkoutSource:
    library_id: str
    item_id: str
    sport: str
    title: str
    notes: str
    preference: str
    canonical: tuple[dict[str, Any], ...]
    strength: tuple[dict[str, Any], ...]
    exports: tuple[dict[str, Any], ...]

    @property
    def roles(self) -> frozenset[str]:
        return frozenset(
            _text(row.get("workout_role")).casefold()
            for row in self.canonical if _text(row.get("workout_role"))
        )


def _preference(notes: str) -> str:
    normalized = notes.casefold()
    markers = set(_MARKER.findall(notes))
    # An explicit unresolved hold or athlete-only source cannot be selected
    # for generic production. Historical QA prose is otherwise evidence for
    # review, not a machine-readable approval or a permanent veto.
    if ("diniego precedente" in normalized and "mantenuto in lettura" in normalized):
        return "held"
    if "INDIVIDUALE_NON_GENERALIZZARE" in markers:
        return "individual"
    if markers & {"ALIAS_ESATTO", "ALIAS_EQUIVALENTE", "ALIAS_CONTESTUALE"}:
        return "alias"
    if markers & {"CANDIDATO_GOLDEN", "CANDIDATO_RIFERIMENTO"}:
        return "reference"
    return "variant"


def _published_canonical(row: Mapping[str, Any]) -> bool:
    # These are existing archive lifecycle fields, not preference labels.
    return (
        _text(row.get("status")).upper() in {
            "APPROVED", "PUBLISHED", "PUBLISHED_LIBRARY_AND_PLAN",
        }
        and _text(row.get("qa_status")).upper().startswith("PASS")
        and bool(_text(row.get("workout_version")))
    )


def _verified_export(row: Mapping[str, Any]) -> bool:
    return (
        _text(row.get("export_status")).upper() == "PUBLISHED_TEMPLATE"
        and _text(row.get("qa_result")).upper().startswith("PASS")
    )


def _verified_strength(row: Mapping[str, Any]) -> bool:
    return (
        _text(row.get("approval_status")).upper() == "APPROVED"
        and _text(row.get("provider_sync_status")).upper()
        == "PUBLISHED_NATIVE_LIBRARY_VERIFIED"
        and _text(row.get("qa_status")).upper().startswith("PASS")
        and bool(_text(row.get("version")))
    )


def _reviewable(source: WorkoutSource) -> bool:
    if source.preference in {"held", "individual"}:
        return False
    # A mapped draft alone cannot be made eligible by a choice callback.
    # A pending future revision does not invalidate an existing approved
    # model; the review gate must bind the current provider prescription.
    if source.canonical and not any(_published_canonical(r) for r in source.canonical):
        return False
    # Unmapped legacy sources are reviewable, not automatically approved.
    # Their current canonical approval evidence must be checked by review.
    return True


def discover_workout_sources(
    read_archive: Reader, *, sport: str, role: str
) -> tuple[WorkoutSource, ...]:
    """Read the current archive on every request; no stored ID list or cache.

    The indexed library/item pair is the operational identity. Canonical
    source records, strength prescriptions and exports are attached as
    evidence, not silently collapsed or treated as current native equality.
    Unmapped legacy models remain discoverable for review. A newly validated
    model registered by the normal archive/library lifecycle is visible on
    the very next call, including from a verified export or native strength
    mapping in an existing shared library before index refresh.
    """
    target_sport = _SPORT.get(sport.casefold())
    if target_sport is None or not role.strip():
        raise ValueError("WORKOUT_INTENT_REQUIRED")
    workbook = read_archive()
    index = _table(workbook, "TP_LIBRARY_ITEM_INDEX", _INDEX)
    canonical = _table(
        workbook, "CANONICAL_WORKOUTS", ("canonical_uid", "sport", "workout_role")
    )
    strength = _table(
        workbook, "STRENGTH_BUILDER_LIBRARY",
        ("target_library_id", "provider_item_id", "representative_uid"),
    )
    exports = _table(
        workbook, "PROVIDER_EXPORTS",
        ("canonical_uid", "provider", "athlete_or_plan_ref", "provider_workout_id"),
    )

    by_uid: dict[str, list[dict[str, Any]]] = {}
    for row in canonical:
        by_uid.setdefault(_text(row["canonical_uid"]), []).append(row)
    by_strength: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in strength:
        key = (_text(row["target_library_id"]), _text(row["provider_item_id"]))
        by_strength.setdefault(key, []).append(row)
    by_export: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in exports:
        ref = _text(row["athlete_or_plan_ref"])
        if _text(row["provider"]).casefold() == "trainingpeaks" and ref.startswith(
            "workout_library:"
        ):
            key = (ref.split(":", 1)[1], _text(row["provider_workout_id"]))
            by_export.setdefault(key, []).append(row)

    # The index remains the authority for the shared library scope and
    # historical holds/aliases. New verified publications in those libraries
    # can be discovered from the existing export/native strength records,
    # even before the denormalized index is refreshed. Never resurrect an
    # old export from a library outside the current indexed scope.
    indexed_keys = {
        (_text(row["Library ID"]), _text(row["Item ID"])) for row in index
    }
    libraries = {
        _text(row["Library ID"]) for row in index
        if _SPORT.get(_text(row["Libreria"]).casefold()) == target_sport
    }
    source_rows = list(index)
    for key, records in by_export.items():
        if key in indexed_keys or key[0] not in libraries or not all(key):
            continue
        verified = [
            (export, record)
            for export in records
            if _verified_export(export)
            for record in by_uid.get(_text(export["canonical_uid"]), ())
            if _SPORT.get(_text(record["sport"]).casefold()) == target_sport
            and _published_canonical(record)
            and _text(record.get("workout_version")) == _text(export.get("workout_version"))
        ]
        if verified:
            export, record = verified[0]
            source_rows.append({
                "Library ID": key[0], "Item ID": key[1], "Libreria": target_sport,
                "Titolo rilevato": export.get("provider_title") or record.get("title"),
                "UID collegati": record["canonical_uid"],
                "Verifica editoriale e rilievi": "Verified archive publication; native review required.",
            })
            indexed_keys.add(key)
    if target_sport == "strength":
        for key, records in by_strength.items():
            if key in indexed_keys or key[0] not in libraries or not all(key):
                continue
            verified_strength = [r for r in records if _verified_strength(r)]
            if verified_strength:
                row = verified_strength[0]
                source_rows.append({
                    "Library ID": key[0], "Item ID": key[1], "Libreria": "strength",
                    "Titolo rilevato": row.get("EDITABLE_LIBRARY_TITLE"),
                    "UID collegati": row["representative_uid"],
                    "Verifica editoriale e rilievi": "Verified native publication; native review required.",
                })
                indexed_keys.add(key)

    found: list[WorkoutSource] = []
    seen: set[tuple[str, str]] = set()
    for row in source_rows:
        row_sport = _SPORT.get(_text(row["Libreria"]).casefold())
        if row_sport != target_sport:
            continue
        key = (_text(row["Library ID"]), _text(row["Item ID"]))
        if not all(key) or key in seen:
            raise ValueError("ARCHIVE_ITEM_IDENTITY_INVALID")
        seen.add(key)
        notes = _text(row["Verifica editoriale e rilievi"])
        strength_rows = tuple(by_strength.get(key, ()))
        export_rows = tuple(by_export.get(key, ()))
        uids = _uids(row["UID collegati"])
        for record in strength_rows:
            uids.update(_uids(record["representative_uid"]))
        for record in export_rows:
            uids.update(_uids(record["canonical_uid"]))
        sources = tuple(
            record
            for uid in sorted(uids)
            for record in by_uid.get(uid, ())
            if _SPORT.get(_text(record["sport"]).casefold()) == row_sport
        )
        found.append(WorkoutSource(
            key[0], key[1], row_sport, _text(row["Titolo rilevato"]), notes,
            _preference(notes), sources, strength_rows, export_rows,
        ))
    # Role and preference are retrieval hints, not a physiological match or
    # permission. Preserve variants and aliases instead of hiding them.
    preference_order = {
        "reference": 0, "variant": 1, "alias": 2, "individual": 3, "held": 4,
    }
    return tuple(sorted(found, key=lambda source: (
        source.preference in {"individual", "held"},
        role.casefold() not in source.roles,
        preference_order[source.preference], source.library_id, source.item_id,
    )))


def resolve_selected_workout(
    sources: Sequence[WorkoutSource], *, library_id: str, item_id: str,
    read_native: Callable[[str, str], Mapping[str, Any]],
    validate: Callable[[WorkoutSource, Mapping[str, Any]], bool],
) -> WorkoutSource:
    """Reread only the selected model and apply the existing coaching/QA gate.

    The host adapter must normalize the native provider identity to
    library_id/item_id; the validator is the existing approval, current
    prescription and request-fit gate. A true result is not write authority.
    """
    selected = [
        source for source in sources
        if (source.library_id, source.item_id) == (library_id, item_id)
    ]
    if len(selected) != 1 or not _reviewable(selected[0]):
        raise ValueError("WORKOUT_SOURCE_NOT_ELIGIBLE")
    source = selected[0]
    native = read_native(library_id, item_id)
    if (_text(native.get("library_id")), _text(native.get("item_id"))) != (
        library_id, item_id
    ):
        raise ValueError("WORKOUT_SOURCE_IDENTITY_MISMATCH")
    if validate(source, native) is not True:
        raise ValueError("WORKOUT_SOURCE_REVIEW_REQUIRED")
    return source


# Host bindings to the existing read tools. These accept already connected
# SDK sessions, never credentials, endpoints or a tool name from a workout.
_ARCHIVE_TABS = (
    "TP_LIBRARY_ITEM_INDEX", "CANONICAL_WORKOUTS",
    "STRENGTH_BUILDER_LIBRARY", "PROVIDER_EXPORTS",
)


def _read_payload(result: Any) -> dict[str, Any]:
    """Normalize existing MCP structured or JSON-text read responses."""
    if getattr(result, "isError", False):
        raise ValueError("WORKOUT_READ_FAILED")
    if hasattr(result, "structuredContent"):
        payload = result.structuredContent
        if payload is None:
            content = result.content
            if len(content) != 1 or getattr(content[0], "type", None) != "text":
                raise ValueError("WORKOUT_READ_RESPONSE_INVALID")
            payload = json.loads(content[0].text)
    else:
        payload = result
    if isinstance(payload, Mapping) and "result" in payload:
        payload = payload["result"]
    if isinstance(payload, Mapping) and set(payload) == {"text"}:
        payload = json.loads(payload["text"])
    if not isinstance(payload, dict) or payload.get("isError") or payload.get("error"):
        raise ValueError("WORKOUT_READ_FAILED")
    return payload


def _column_name(number: int) -> str:
    value = ""
    while number:
        number, rem = divmod(number - 1, 26)
        value = chr(65 + rem) + value
    return value


class McpWorkoutReaders:
    """Read through host-owned Google Sheets and TP MCP sessions.

    Names are resolved by the trusted host's existing capability inventory.
    The suffix check prevents accidentally binding a write tool. The archive
    ID is installation configuration, not a workout ID allowlist.
    """

    def __init__(
        self, *, drive: Any, trainingpeaks: Any, spreadsheet_id: str,
        metadata_tool: str, range_tool: str, item_tool: str,
        cells_per_read: int = 20000,
    ):
        names = (
            (metadata_tool, "get_spreadsheet_metadata"),
            (range_tool, "get_spreadsheet_range"),
            (item_tool, "tp_get_library_item"),
        )
        if any(name.rsplit("__", 1)[-1] != suffix for name, suffix in names):
            raise ValueError("WORKOUT_READ_TOOL_MISMATCH")
        if not spreadsheet_id or type(cells_per_read) is not int or cells_per_read < 1:
            raise ValueError("WORKOUT_READ_CONFIGURATION_INVALID")
        self._drive = drive
        self._tp = trainingpeaks
        self._id = spreadsheet_id
        self._metadata_tool = metadata_tool
        self._range_tool = range_tool
        self._item_tool = item_tool
        self._cells = cells_per_read

    async def read_archive(self) -> Workbook:
        meta = _read_payload(await self._drive.call_tool(
            self._metadata_tool, {"spreadsheet_id": self._id},
        ))
        if _text(meta.get("spreadsheetId")) != self._id:
            raise ValueError("WORKOUT_ARCHIVE_IDENTITY_MISMATCH")
        sheets = {s["properties"]["title"]: s["properties"] for s in meta["sheets"]}
        workbook: dict[str, list[list[Any]]] = {}
        revision = meta.get("modified_time")
        for name in _ARCHIVE_TABS:
            grid = sheets[name]["gridProperties"]
            rows, cols = grid["rowCount"], grid["columnCount"]
            if min(rows, cols) < 1:
                raise ValueError("WORKOUT_ARCHIVE_GRID_INVALID")
            # A page is a transport budget, never a total item limit. The
            # current grid bounds are read again on the next plan request.
            per_page = max(1, self._cells // cols)
            last_col = _column_name(cols)
            result: list[list[Any]] = []
            for start in range(1, rows + 1, per_page):
                end = min(rows, start + per_page - 1)
                requested = f"A{start}:{last_col}{end}"
                page = _read_payload(await self._drive.call_tool(
                    self._range_tool, {
                        "spreadsheet_id": self._id, "sheet_name": name,
                        "range": requested,
                    },
                ))
                if page.get("range") not in (
                    f"{name}!{requested}", f"'{name}'!{requested}",
                ):
                    raise ValueError("WORKOUT_ARCHIVE_RANGE_MISMATCH")
                observed = page.get("modified_time")
                if revision is not None and observed is not None and revision != observed:
                    raise ValueError("WORKOUT_ARCHIVE_CHANGED_DURING_READ")
                if revision is None:
                    revision = observed
                values = page.get("values") or []
                if not isinstance(values, list) or len(values) > end - start + 1:
                    raise ValueError("WORKOUT_ARCHIVE_PAGE_INVALID")
                if any(not isinstance(row, list) or len(row) > cols for row in values):
                    raise ValueError("WORKOUT_ARCHIVE_PAGE_INVALID")
                if start == 1 and (not values or not values[0]):
                    raise ValueError("WORKOUT_ARCHIVE_HEADER_MISSING")
                result.extend(values)
            workbook[name] = result
        return workbook

    async def read_native(self, source: WorkoutSource) -> dict[str, Any]:
        response = _read_payload(await self._tp.call_tool(self._item_tool, {
            "library_id": source.library_id, "item_id": source.item_id,
        }))
        return normalize_native_workout(source, response)


def _positive_number(value: Any) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("WORKOUT_NATIVE_DOSE_INVALID")
    return float(value)


def normalize_native_workout(
    source: WorkoutSource, response: Mapping[str, Any],
) -> dict[str, Any]:
    """Read both actual TP response shapes without rebuilding the Builder."""
    item = response.get("item")
    if not isinstance(item, dict):
        raise ValueError("WORKOUT_NATIVE_ITEM_MISSING")
    if source.sport == "strength":
        library_id, item_id = item.get("libraryId"), item.get("id")
        workout = item.get("workout")
        if (not isinstance(workout, dict)
                or workout.get("workoutType") != "StructuredStrength"
                or not workout.get("blocks")):
            raise ValueError("WORKOUT_NATIVE_STRENGTH_INVALID")
        title = item.get("title")
        duration = _positive_number(workout.get("prescribedDurationInSeconds"))
        distance, metric = None, None
        if duration is None or not _text(workout.get("instructions")):
            raise ValueError("WORKOUT_NATIVE_STRENGTH_INCOMPLETE")
    else:
        library_id = item.get("exerciseLibraryId")
        item_id = item.get("exerciseLibraryItemId")
        if item.get("workoutTypeId") != {"swim": 1, "bike": 2, "run": 3}[source.sport]:
            raise ValueError("WORKOUT_NATIVE_SPORT_MISMATCH")
        title = item.get("itemName")
        structure = item.get("structure")
        if not isinstance(structure, dict) or not structure.get("structure"):
            raise ValueError("WORKOUT_NATIVE_STRUCTURE_MISSING")
        if not _text(item.get("description")):
            raise ValueError("WORKOUT_NATIVE_DESCRIPTION_MISSING")
        hours = _positive_number(item.get("totalTimePlanned"))
        duration = None if hours is None else hours * 3600
        distance = _positive_number(item.get("distancePlanned"))
        metric = structure.get("primaryIntensityMetric")
        if not _text(metric):
            raise ValueError("WORKOUT_NATIVE_METRIC_MISSING")
        if duration is None and (
            source.sport == "swim"
            or structure.get("primaryLengthMetric") != "distance"
            or distance is None
        ):
            raise ValueError("WORKOUT_NATIVE_DOSE_MISSING")
        if source.sport == "swim" and distance is None:
            raise ValueError("WORKOUT_NATIVE_SWIM_DISTANCE_MISSING")
    if (_text(library_id), _text(item_id)) != (source.library_id, source.item_id):
        raise ValueError("WORKOUT_SOURCE_IDENTITY_MISMATCH")
    if not _text(title):
        raise ValueError("WORKOUT_NATIVE_TITLE_MISSING")
    return {
        "library_id": source.library_id, "item_id": source.item_id,
        "title": title, "duration_sec": duration, "distance_m": distance,
        "metric": metric, "provider_item": item,
    }


@dataclass(frozen=True)
class WorkoutIntent:
    """Produced by the existing methodology, not inferred from a title."""
    key: str
    sport: str
    role: str
    objective: str
    duration_sec: float | None
    distance_m: float | None
    metric: str | None
    context: Mapping[str, Any]


@dataclass(frozen=True)
class ProductionAssessment:
    # The host's current approval + methodology gate must supply this
    # assessment; no model-generated claim is approval or write authority.
    approved: bool
    disposition: str
    reason: str


@dataclass(frozen=True)
class ProductionSelection:
    intent: WorkoutIntent
    source: WorkoutSource | None
    native: Mapping[str, Any] | None
    assessment: ProductionAssessment

    def classic_plan_item(self, *, week: int, day: int) -> dict[str, Any]:
        """Prepare the existing TP classic batch input, not a provider write."""
        if (not self.assessment.approved or self.assessment.disposition != "reuse"
                or self.source is None or self.native is None
                or self.source.sport == "strength"):
            raise ValueError("WORKOUT_CLASSIC_DIRECT_REUSE_REQUIRED")
        if type(week) is not int or week < 1 or type(day) is not int or not 0 <= day <= 6:
            raise ValueError("WORKOUT_PLAN_PLACEMENT_INVALID")
        return {
            "library_id": self.source.library_id, "item_id": self.source.item_id,
            "week": week, "day": day, "expected_title": self.native["title"],
        }


async def prepare_production_sources(
    readers: McpWorkoutReaders, intents: Sequence[WorkoutIntent], *,
    choose: Callable[[WorkoutIntent, tuple[WorkoutSource, ...]], tuple[str, str] | None],
    review: Callable[[WorkoutIntent, WorkoutSource, Mapping[str, Any]], ProductionAssessment],
) -> tuple[ProductionSelection, ...]:
    """Planning entrypoint: one fresh archive per request, one read per source.

    The existing coaching layer supplies function/dose/context and chooses
    the candidate, then validates the current full prescription, approvals,
    compatibility and any requested derivation. It may choose a variant
    before a reference. This port creates no training plan or calendar data.
    A derived result is an input to the existing copy/adaptation path, never
    a direct-reuse batch entry. Normal publishing authorization still applies.
    """
    if not intents or len({i.key for i in intents}) != len(intents):
        raise ValueError("WORKOUT_INTENTS_INVALID")
    book = await readers.read_archive()
    cached: dict[tuple[str, str], dict[str, Any]] = {}
    results = []
    groups: dict[tuple[str, str], tuple[WorkoutSource, ...]] = {}
    for intent in intents:
        if not intent.objective.strip() or not intent.key.strip():
            raise ValueError("WORKOUT_INTENT_REQUIRED")
        _positive_number(intent.duration_sec)
        _positive_number(intent.distance_m)
        group = (intent.sport.casefold(), intent.role.casefold())
        if group not in groups:
            sources = discover_workout_sources(
                lambda: book, sport=intent.sport, role=intent.role,
            )
            groups[group] = tuple(s for s in sources if _reviewable(s))
        candidates = groups[group]
        selected = choose(intent, candidates)
        if selected is None:
            results.append(ProductionSelection(
                intent, None, None,
                ProductionAssessment(False, "review", "No source selected"),
            ))
            continue
        matches = [s for s in candidates if (s.library_id, s.item_id) == selected]
        if len(matches) != 1:
            raise ValueError("WORKOUT_SOURCE_NOT_ELIGIBLE")
        source = matches[0]
        if selected not in cached:
            cached[selected] = await readers.read_native(source)
        native = cached[selected]
        assessment = review(intent, source, native)
        if (not isinstance(assessment, ProductionAssessment)
                or type(assessment.approved) is not bool
                or assessment.disposition not in {"reuse", "derive", "review"}
                or not assessment.reason.strip()):
            raise ValueError("WORKOUT_ASSESSMENT_INVALID")
        if not assessment.approved or assessment.disposition == "review":
            results.append(ProductionSelection(
                intent, source, None,
                ProductionAssessment(False, "review", assessment.reason),
            ))
            continue
        resolve_selected_workout(
            candidates, library_id=source.library_id, item_id=source.item_id,
            read_native=lambda *_: native, validate=lambda *_: assessment.approved,
        )
        if assessment.disposition == "reuse":
            for wanted, actual in (
                (intent.duration_sec, native["duration_sec"]),
                (intent.distance_m, native["distance_m"]),
            ):
                if wanted is not None and (
                    actual is None or not math.isclose(wanted, actual, rel_tol=0, abs_tol=1e-6)
                ):
                    raise ValueError("WORKOUT_DIRECT_REUSE_DOSE_MISMATCH")
            if intent.metric is not None and intent.metric != native["metric"]:
                raise ValueError("WORKOUT_DIRECT_REUSE_METRIC_MISMATCH")
        results.append(ProductionSelection(intent, source, native, assessment))
    return tuple(results)
