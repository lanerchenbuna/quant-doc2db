"""Scoring denominators, duplicate controls and evidence checks for frozen AG2 studies."""

import importlib.util
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/agent_real_benchmark.py"
spec = importlib.util.spec_from_file_location("agent_real_benchmark_test", SCRIPT)
assert spec and spec.loader
bench: Any = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


def label() -> dict[str, Any]:
    return {
        "id": "doc:1",
        "record_type": "news_sentiment",
        "identity_fields": [],
        "fields": {"subject": {"aliases": ["甲公司"], "all_groups": [], "normalized_numbers": []}},
    }


def test_one_to_one_matching_never_rewards_duplicate_records() -> None:
    record: dict[str, Any] = {
        "record_type": "news_sentiment",
        "fields": {"subject": {"value": "甲公司"}},
    }
    result = bench.match_records([label()], [record, record])
    assert len(result) == 1


@pytest.mark.parametrize(
    "amount,unit,good", [("20", "万元", True), ("20", "元", False), ("200", "万元", False)]
)
def test_numeric_evaluation_respects_raw_unit(amount: str, unit: str, good: bool) -> None:
    assert bench.field_matches({"value": amount}, {"normalized_numbers": ["200000"]}, unit) is good


def test_evidence_binding_and_abstentions_keep_frozen_denominator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "doc.txt"
    source.write_text("甲公司发布公告。")
    monkeypatch.setattr(bench, "ROOT", tmp_path)
    doc = bench.Document(source)
    result: dict[str, Any] = {
        "records": [],
        "all_versions": [],
        "checks": [],
        "model_calls": [],
        "status": "NEEDS_REVIEW",
    }
    empty = bench.score_case({"path": "doc.txt", "id": "doc", "kind": "news"}, [label()], result)
    assert empty["targets"] == 1 and empty["correct_fields"] == 0
    record: dict[str, Any] = {
        "record_type": "news_sentiment",
        "record_id": "r1",
        "issues": [],
        "replaces": None,
        "fields": {
            "subject": {
                "value": "甲公司",
                "evidence": {
                    "physical_page": 1,
                    "char_start": 0,
                    "char_end": 3,
                    "verbatim_quote": "甲公司",
                    "document_version_id": str(doc.document_id),
                },
            }
        },
    }
    result.update(
        records=[record], all_versions=[record], checks=[{"record_id": "r1", "status": "SUPPORTED"}]
    )
    correct = bench.score_case({"path": "doc.txt", "id": "doc", "kind": "news"}, [label()], result)
    assert correct["correct_and_grounded"] == 1 and correct["supported_wrong_fields"] == 0
    record["fields"]["subject"]["evidence"]["char_end"] = 4
    tampered = bench.score_case({"path": "doc.txt", "id": "doc", "kind": "news"}, [label()], result)
    assert tampered["correct_fields"] == 1 and tampered["correct_and_grounded"] == 0
    assert tampered["supported_wrong_fields"] == 1


def test_semantic_matching_requires_every_predeclared_factor() -> None:
    criteria = {
        "aliases": [],
        "normalized_numbers": [],
        "all_groups": [["并购", "收购"], ["绿十字"]],
    }
    assert bench.field_matches({"value": "收购绿十字导致增长"}, criteria)
    assert not bench.field_matches({"value": "收购导致增长"}, criteria)
