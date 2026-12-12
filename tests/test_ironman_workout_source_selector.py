from copy import deepcopy

import pytest

from scripts.ironman_jobs.ironman_workout_source_selector import (
    discover_workout_sources,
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
