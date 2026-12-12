"""Request-time resolution of workout sources from the existing Archive Master.

This is not a second catalog or a writer. The caller supplies an authorized
reader of the current workbook and the existing provider reader. Discovery
does not constitute approval, physiological suitability or permission to
publish. The coaching layer evaluates the actual prescription; the existing
copy/adaptation and publishing gates remain responsible for execution.
"""
from __future__ import annotations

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


def discover_workout_sources(
    read_archive: Reader, *, sport: str, role: str
) -> tuple[WorkoutSource, ...]:
    """Read the current archive on every request; no stored ID list or cache.

    The indexed library/item pair is the operational identity. Canonical
    source records, strength prescriptions and exports are attached as
    evidence, not silently collapsed or treated as current native equality.
    Unmapped legacy models remain discoverable for review. A newly validated
    model registered by the normal archive/library lifecycle is visible on
    the very next call, even without any reference-priority marker.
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

    found: list[WorkoutSource] = []
    seen: set[tuple[str, str]] = set()
    for row in index:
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
    if len(selected) != 1 or selected[0].preference in {"individual", "held"}:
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
