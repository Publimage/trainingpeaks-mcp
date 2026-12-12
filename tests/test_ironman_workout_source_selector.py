import asyncio
from copy import deepcopy

import pytest

from scripts.ironman_jobs.ironman_workout_source_selector import (
    McpWorkoutReaders,
    ProductionAssessment,
    WorkoutIntent,
    discover_workout_sources,
    prepare_production_sources,
    resolve_selected_workout,
)


def archive():
    return {
        "TP_LIBRARY_ITEM_INDEX": [
            ["Library ID", "Item ID", "Libreria", "Titolo rilevato",
             "UID collegati", "Verifica editoriale e rilievi"],
            ["11", "21", "Corsa", "Facile 45", "A",
             "RIFERIMENTO_RU_20261212: CANDIDATO_GOLDEN"],
            ["11", "22", "Corsa", "Facile 40", "B", ""],
            ["11", "23", "Corsa", "Facile 45", "",
             "Diniego precedente – mantenuto in lettura"],
            ["11", "24", "Corsa", "Facile 45", "A",
             "RIFERIMENTO_RU_20261212: CANDIDATO_GOLDEN | "
             "CONSOLIDAMENTO_RU_20261212: ALIAS_ESATTO"],
        ],
        "CANONICAL_WORKOUTS": [
            ["canonical_uid", "sport", "workout_role", "workout_version",
             "status", "qa_status"],
            ["A", "running", "easy", "1.0", "PUBLISHED", "PASS"],
            ["B", "run", "easy", "1.0", "PUBLISHED", "PASS"],
        ],
        "STRENGTH_BUILDER_LIBRARY": [
            ["target_library_id", "provider_item_id", "representative_uid"],
        ],
        "PROVIDER_EXPORTS": [
            ["canonical_uid", "provider", "athlete_or_plan_ref",
             "provider_workout_id"],
        ],
    }


def test_new_model_available_without_code_change():
    book = archive()
    calls = []

    def read():
        calls.append(True)
        return deepcopy(book)

    first = discover_workout_sources(read, sport="run", role="easy")
    assert [item.item_id for item in first] == ["21", "22", "24", "23"]
    assert first[-2].preference == "alias"
    book["TP_LIBRARY_ITEM_INDEX"].append(
        ["11", "987654", "Corsa", "New easy", "C"]  # trailing blank omitted
    )
    book["CANONICAL_WORKOUTS"].append(
        ["C", "running", "easy", "1.0", "PUBLISHED", "PASS"]
    )
    second = discover_workout_sources(read, sport="run", role="easy")
    assert len(calls) == 2
    assert {source.item_id for source in second} == {
        "21", "22", "23", "24", "987654",
    }
    new = next(source for source in second if source.item_id == "987654")
    assert new.preference == "variant"
    assert new.roles == {"easy"}

    # A later revision comes from the same workbook, not a frozen list.
    book["CANONICAL_WORKOUTS"][-1][3] = "1.1"
    third = discover_workout_sources(read, sport="run", role="easy")
    assert next(s for s in third if s.item_id == "987654").canonical[0][
        "workout_version"
    ] == "1.1"


def test_review_is_required_and_reads_only_selected_item():
    sources = discover_workout_sources(archive, sport="run", role="easy")
    calls = []

    def native(library_id, item_id):
        calls.append((library_id, item_id))
        return {"library_id": library_id, "item_id": item_id}

    with pytest.raises(ValueError, match="NOT_ELIGIBLE"):
        resolve_selected_workout(
            sources, library_id="11", item_id="23", read_native=native,
            validate=lambda *_: True,
        )
    assert calls == []
    with pytest.raises(ValueError, match="REVIEW_REQUIRED"):
        resolve_selected_workout(
            sources, library_id="11", item_id="22", read_native=native,
            validate=lambda *_: False,
        )
    assert calls == [("11", "22")]
    result = resolve_selected_workout(
        sources, library_id="11", item_id="22", read_native=native,
        validate=lambda *_: True,
    )
    assert result.item_id == "22"


def test_native_strength_and_individual_scope():
    book = archive()
    book["TP_LIBRARY_ITEM_INDEX"] += [
        ["12", "31", "Forza nativa", "Core", "", ""],
        ["12", "32", "Forza nativa", "Individual", "",
         "ST_REFERENCE_SELECTION_20261212: INDIVIDUALE_NON_GENERALIZZARE"],
        ["13", "33", "Forza testuale", "Historic", "", ""],
    ]
    book["STRENGTH_BUILDER_LIBRARY"].append(["12", "31", "D"])
    book["CANONICAL_WORKOUTS"].append(
        ["D", "strength", "core", "1.0", "PUBLISHED", "PASS"]
    )
    found = discover_workout_sources(lambda: book, sport="strength", role="core")
    assert [source.item_id for source in found] == ["31", "32"]
    assert found[0].roles == {"core"}
    assert found[1].preference == "individual"


class ReadSession:
    def __init__(self, book=None, native=None):
        self.book = book
        self.native = native or {}
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "get_spreadsheet_metadata":
            return {"result": {
                "spreadsheetId": "archive",
                "sheets": [{"properties": {
                    "title": tab,
                    "gridProperties": {
                        "rowCount": len(rows) + 1, "columnCount": len(rows[0]),
                    },
                }} for tab, rows in self.book.items()],
            }}
        if name == "get_spreadsheet_range":
            tab = arguments["sheet_name"]
            value = arguments["range"]
            import re
            start, end = [int(x) for x in re.findall(r"\d+", value)]
            return {"result": {
                "range": f"{tab}!{value}", "values": self.book[tab][start - 1:end],
            }}
        if name == "tp_get_library_item":
            return {"item": self.native[arguments["item_id"]]}
        raise AssertionError("Unexpected tool")


def readers(book, native):
    drive, tp = ReadSession(book=book), ReadSession(native=native)
    port = McpWorkoutReaders(
        drive=drive, trainingpeaks=tp, spreadsheet_id="archive",
        metadata_tool="get_spreadsheet_metadata", range_tool="get_spreadsheet_range",
        item_tool="tp_get_library_item", cells_per_read=12,
    )
    return port, drive, tp


def classic_item(item_id, *, sport=3, hours=0.75, distance=None, length="duration"):
    return {
        "exerciseLibraryId": "11", "exerciseLibraryItemId": item_id,
        "workoutTypeId": sport, "itemName": "Aerobico | Example",
        "description": "Approved fixture description",
        "totalTimePlanned": hours, "distancePlanned": distance,
        "structure": {
            "structure": [{"steps": [{"targets": [{"minValue": 2, "maxValue": 3}]}]}],
            "primaryLengthMetric": length, "primaryIntensityMetric": "rpe",
        },
    }


def intent(key, *, duration=2700, distance=None, sport="run", metric="rpe"):
    return WorkoutIntent(
        key, sport, "easy", "Continuity", duration, distance, metric, {"level": "test"},
    )


def approve(*_):
    return ProductionAssessment(True, "reuse", "Synthetic reviewed source")


def test_production_uses_live_shape_and_dynamic_rows():
    book = archive()
    port, drive, tp = readers(book, {"21": classic_item("21")})

    def choose(req, sources):
        return next((s.library_id, s.item_id) for s in sources if s.item_id == "21")

    result = asyncio.run(prepare_production_sources(
        port, [intent("A"), intent("B")], choose=choose, review=approve,
    ))
    assert len(result) == 2
    assert result[0].classic_plan_item(week=2, day=0) == {
        "library_id": "11", "item_id": "21", "week": 2, "day": 0,
        "expected_title": "Aerobico | Example",
    }
    assert len(tp.calls) == 1
    assert sum(n == "get_spreadsheet_metadata" for n, _ in drive.calls) == 1
    book["TP_LIBRARY_ITEM_INDEX"].append(["11", "9000", "Corsa", "New", "C"])
    book["CANONICAL_WORKOUTS"].append(
        ["C", "run", "easy", "1.0", "PUBLISHED", "PASS"]
    )
    tp.native["9000"] = classic_item("9000")

    def choose_new(req, sources):
        assert "23" not in [s.item_id for s in sources]
        return next((s.library_id, s.item_id) for s in sources if s.item_id == "9000")

    result = asyncio.run(prepare_production_sources(
        port, [intent("C")], choose=choose_new, review=approve,
    ))
    assert result[0].source.item_id == "9000"
    assert result[0].classic_plan_item(week=1, day=1)["item_id"] == "9000"


def test_production_rejects_unreviewed_and_preserves_derive():
    port, _, tp = readers(archive(), {"21": classic_item("21")})

    def choose(req, sources):
        return "11", "21"

    rejected = asyncio.run(prepare_production_sources(
        port, [intent("A")], choose=choose,
        review=lambda *_: ProductionAssessment(False, "review", "Draft"),
    ))[0]
    assert rejected.native is None
    with pytest.raises(ValueError, match="DIRECT_REUSE_REQUIRED"):
        rejected.classic_plan_item(week=1, day=0)
    with pytest.raises(ValueError, match="DOSE_MISMATCH"):
        asyncio.run(prepare_production_sources(
            port, [intent("B", duration=3000)], choose=choose, review=approve,
        ))
    derived = asyncio.run(prepare_production_sources(
        port, [intent("C", duration=3000)], choose=choose,
        review=lambda *_: ProductionAssessment(True, "derive", "Extend aerobic block"),
    ))[0]
    assert derived.assessment.disposition == "derive"
    with pytest.raises(ValueError, match="DIRECT_REUSE_REQUIRED"):
        derived.classic_plan_item(week=1, day=0)
    count = len(tp.calls)
    with pytest.raises(ValueError, match="NOT_ELIGIBLE"):
        asyncio.run(prepare_production_sources(
            port, [intent("D")], choose=lambda *_: ("11", "23"), review=approve,
        ))
    assert len(tp.calls) == count


def test_distance_test_with_null_duration_and_native_strength():
    book = archive()
    book["TP_LIBRARY_ITEM_INDEX"] += [
        ["11", "30", "Corsa", "Test", "", ""],
        ["12", "31", "Forza nativa", "Core", "", ""],
    ]
    native = {
        "30": classic_item("30", hours=None, distance=10000, length="distance"),
        "31": {
            "id": "31", "libraryId": 12, "title": "CORE | Base",
            "workout": {
                "workoutType": "StructuredStrength", "blocks": [{"title": "Core"}],
                "prescribedDurationInSeconds": 1200, "instructions": "Core",
            },
        },
    }
    port, _, _ = readers(book, native)
    result = asyncio.run(prepare_production_sources(
        port, [intent("A", duration=None, distance=10000),
               intent("B", duration=1200, sport="strength", metric=None)],
        choose=lambda req, sources: (
            ("11", "30") if req.sport == "run" else ("12", "31")
        ),
        review=approve,
    ))
    assert result[0].native["duration_sec"] is None
    assert result[0].native["distance_m"] == 10000
    assert result[1].native["duration_sec"] == 1200
    with pytest.raises(ValueError, match="DIRECT_REUSE_REQUIRED"):
        result[1].classic_plan_item(week=1, day=0)


def test_verified_publication_is_discovered_without_index_edit():
    book = archive()
    book["CANONICAL_WORKOUTS"] += [
        ["C", "run", "easy", "1.0", "PUBLISHED", "PASS"],
        ["D", "run", "easy", "1.0", "DRAFT", "PENDING"],
        ["E", "run", "easy", "1.0", "PUBLISHED", "PASS"],
    ]
    book["PROVIDER_EXPORTS"] = [
        ["canonical_uid", "provider", "athlete_or_plan_ref", "provider_workout_id",
         "workout_version", "export_status", "qa_result", "provider_title"],
        ["C", "trainingpeaks", "workout_library:11", "1001", "1.0",
         "PUBLISHED_TEMPLATE", "PASS_PRIVATE_PLAN_NATIVE_EXACT", "New workout"],
        ["D", "trainingpeaks", "workout_library:11", "1002", "1.0",
         "PUBLISHED_TEMPLATE", "PASS_PRIVATE_PLAN_NATIVE_EXACT", "Draft"],
        ["E", "trainingpeaks", "workout_library:99", "1003", "1.0",
         "PUBLISHED_TEMPLATE", "PASS_PRIVATE_PLAN_NATIVE_EXACT", "Other library"],
        ["E", "trainingpeaks", "workout_library:11", "1004", "0.9",
         "PUBLISHED_TEMPLATE", "PASS_PRIVATE_PLAN_NATIVE_EXACT", "Wrong version"],
    ]
    port, _, tp = readers(book, {"1001": classic_item("1001")})

    def choose(req, candidates):
        ids = {s.item_id for s in candidates}
        assert "1001" in ids
        assert not {"1002", "1003", "1004"} & ids
        return "11", "1001"

    result = asyncio.run(prepare_production_sources(
        port, [intent("A")], choose=choose, review=approve,
    ))
    assert result[0].classic_plan_item(week=1, day=0)["item_id"] == "1001"
    assert len(tp.calls) == 1
    assert "1001" not in [row[1] for row in book["TP_LIBRARY_ITEM_INDEX"]]


def test_mapped_draft_cannot_be_selected_even_with_positive_callback():
    book = archive()
    book["TP_LIBRARY_ITEM_INDEX"].append(["11", "1000", "Corsa", "Draft", "D", ""])
    book["CANONICAL_WORKOUTS"].append(
        ["D", "run", "easy", "1.0", "DRAFT", "PENDING"]
    )
    port, _, tp = readers(book, {"1000": classic_item("1000")})
    with pytest.raises(ValueError, match="NOT_ELIGIBLE"):
        asyncio.run(prepare_production_sources(
            port, [intent("A")], choose=lambda *_: ("11", "1000"), review=approve,
        ))
    assert tp.calls == []


def test_verified_native_strength_is_discovered_without_index_edit():
    book = archive()
    book["TP_LIBRARY_ITEM_INDEX"].append(["12", "31", "Forza nativa", "Base", "", ""])
    book["CANONICAL_WORKOUTS"].append(
        ["S", "strength", "core", "1.0", "PUBLISHED_LIBRARY_AND_PLAN", "PASS"]
    )
    book["STRENGTH_BUILDER_LIBRARY"] = [
        ["target_library_id", "provider_item_id", "representative_uid",
         "approval_status", "provider_sync_status", "qa_status", "version",
         "EDITABLE_LIBRARY_TITLE"],
        ["12", "32", "S", "APPROVED", "PUBLISHED_NATIVE_LIBRARY_VERIFIED",
         "PASS_NATIVE_LIBRARY_READBACK", "1.0", "Core new"],
    ]
    found = discover_workout_sources(lambda: book, sport="strength", role="core")
    assert [s.item_id for s in found] == ["32", "31"]
    assert found[0].roles == {"core"}
