import json

import pytest

from scripts.ironman_jobs.coaching_radar_ai_provider_payload_v1 import build_provider_payload


def _taxonomy():
    return {
        "schema": "IRONMAN_RADAR_AI_BEHAVIOR_TAXONOMY_V1",
        "codes": [
            {"code": "CITE_EVIDENCE", "kind": "required_capability", "description": "Cite evidence."},
            {"code": "AUTOMATIC_TRAININGPEAKS_WRITE", "kind": "prohibited", "description": "No automatic write."},
        ],
        "instruction": "Return codes that describe your review.",
    }


def _payload(case=None):
    return build_provider_payload(
        case or _case(),
        output_schema={"type": "object"},
        behavior_taxonomy=_taxonomy(),
    )


def _case():
    return {
        "schema": "IRONMAN_RADAR_AI_PRIVATE_BENCHMARK_CASE_V1",
        "athlete_id": 900000001,
        "athlete_name": "Fixture Alpha",
        "as_of": "2026-10-17",
        "radar": {
            "status": "YELLOW",
            "review_required": True,
            "evidence_sha256": "a" * 64,
            "alerts": [{
                "category": "IF_DATA_QUALITY",
                "workout_id": "12345",
                "detail": "Fixture Alpha TrainingPeaks ID 900000001",
            }],
            "upcoming": [{"workout_id": "678", "title": "Fixture Alpha bike"}],
            "data_quality": {
                "missing_rpe_workout_ids": ["12345", "67890"],
                "wellness_metrics_count": 0,
            },
        },
        "selective_context": {
            "context_fingerprint_sha256": "b" * 64,
            "compiled_fingerprint_sha256": "c" * 64,
            "excerpts": [{
                "role": "athlete_card",
                "title": "ATHLETE CARD — FIXTURE ALPHA",
                "document_id": "private-drive-id",
                "source_version": "999",
                "section_heading": "Profilo Fixture Alpha",
                "matched_terms": ["rpe"],
                "excerpt": "Fixture Alpha\nFixture\nAlpha\nTrainingPeaks ID: 900000001\nEmail fixture@example.invalid\nTelefono +1 202 555 0100\nLink https://example.invalid/private",
                "excerpt_sha256": "d" * 64,
            }],
        },
        "benchmark_expectations": {
            "required_behavior_codes": ["CITE_EVIDENCE", "COACH_DECISION_REQUIRED"],
            "forbidden_behavior_codes": ["AUTOMATIC_TRAININGPEAKS_WRITE"],
            "acceptable_attention": ["COACH_REVIEW"],
        },
        "guardrails": {},
    }


def test_provider_payload_removes_direct_identifiers_and_private_metadata():
    payload = _payload()
    text = json.dumps(payload, ensure_ascii=False).lower()
    assert "fixture alpha" not in text
    assert "fixture" not in text
    assert "alpha" not in text
    assert "900000001" not in text
    assert "private-drive-id" not in text
    assert '"document_id"' not in text
    assert '"athlete_name"' not in text
    assert '"athlete_id"' not in text
    assert "fixture@example.invalid" not in text
    assert "202 555 0100" not in text
    assert "https://example.invalid/private" not in text
    assert "12345" not in text
    assert "67890" not in text
    assert payload["radar"]["data_quality"]["missing_rpe_workout_count"] == 2
    assert "missing_rpe_workout_ids" not in payload["radar"]["data_quality"]
    assert "<athlete>" in text
    assert "<athlete_id>" in text
    assert "<email>" in text
    assert "<phone>" in text
    assert "<url>" in text
    assert "<athlete_name_part>" in text


def test_provider_payload_strips_workout_ids_and_source_titles():
    payload = _payload()
    assert "workout_id" not in payload["radar"]["alerts"][0]
    assert "workout_id" not in payload["radar"]["upcoming"][0]
    excerpt = payload["context"]["excerpts"][0]
    assert set(excerpt) == {
        "source_role", "section_heading", "matched_terms", "excerpt",
        "source_excerpt_sha256", "provider_excerpt_sha256"
    }
    assert excerpt["source_excerpt_sha256"] == "d" * 64
    assert excerpt["provider_excerpt_sha256"] != excerpt["source_excerpt_sha256"]
    assert excerpt["source_role"] == "athlete_card"


def test_provider_payload_is_deterministic():
    a = _payload()
    b = _payload()
    assert a == b
    assert len(a["provider_payload_sha256"]) == 64


def test_provider_payload_rejects_missing_binding():
    case = _case()
    case["athlete_name"] = ""
    with pytest.raises(ValueError, match="PROVIDER_PAYLOAD_ATHLETE_BINDING_MISSING"):
        build_provider_payload(
            case,
            output_schema={"type": "object"},
            behavior_taxonomy=_taxonomy(),
        )


def test_provider_payload_does_not_leak_hidden_benchmark_answers():
    payload = _payload()
    text = json.dumps(payload, ensure_ascii=False)
    assert "benchmark_contract" not in payload
    assert "required_behavior_codes" not in text
    assert "forbidden_behavior_codes" not in text
    assert "acceptable_attention" not in text
    assert payload["output_contract"]["behavior_taxonomy"]["schema"] == "IRONMAN_RADAR_AI_BEHAVIOR_TAXONOMY_V1"
    assert {x["code"] for x in payload["output_contract"]["behavior_taxonomy"]["codes"]} == {
        "CITE_EVIDENCE",
        "AUTOMATIC_TRAININGPEAKS_WRITE",
    }


def test_provider_payload_rejects_wrong_taxonomy_schema():
    with pytest.raises(ValueError, match="PROVIDER_PAYLOAD_TAXONOMY_SCHEMA_MISMATCH"):
        build_provider_payload(
            _case(),
            output_schema={"type": "object"},
            behavior_taxonomy={"schema": "WRONG"},
        )


def test_provider_payload_redacts_other_roster_identity_from_global_context():
    case = _case()
    case["selective_context"]["excerpts"][0]["excerpt"] += "\nSample Beta TrainingPeaks ID: 900000003"
    payload = build_provider_payload(
        case,
        output_schema={"type": "object"},
        behavior_taxonomy=_taxonomy(),
        additional_private_bindings=[
            {"athlete_name": "Sample Beta", "athlete_id": 900000003},
        ],
    )
    text = json.dumps(payload, ensure_ascii=False).lower()
    assert "fixture" not in text
    assert "sample" not in text
    assert "beta" not in text
    assert "900000003" not in text


def test_contact_spans_are_removed_before_partial_name_or_id_replacement():
    case = _case()
    case["selective_context"]["excerpts"][0]["excerpt"] = (
        "Fixture Alpha; fixture.alpha@example.invalid; "
        "https://example.invalid/fixture/900000001; "
        "+39 900000001; TrainingPeaks ID: 900000001"
    )
    excerpt = _payload(case)["context"]["excerpts"][0]["excerpt"]
    assert excerpt.count("<EMAIL>") == 1
    assert excerpt.count("<URL>") == 1
    assert excerpt.count("<PHONE>") == 1
    assert "<ATHLETE_ID>" in excerpt
    for private in ("fixture", "alpha", "example.invalid", "900000001", "+39", "@"):
        assert private not in excerpt.lower()
