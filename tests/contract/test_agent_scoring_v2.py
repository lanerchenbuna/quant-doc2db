"""Frozen-before-inference cross-field meaning without posthoc relabelling."""

import importlib.util
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/agent_optimized_benchmark.py"


def scorer() -> Any:
    spec = importlib.util.spec_from_file_location("agent_scoring_v2", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_relationship_may_use_sibling_concept_without_repeating_it() -> None:
    score = scorer()
    spec = {
        "aliases": [],
        "normalized_numbers": [],
        "all_groups": [["召回"]],
        "context_groups": [{"fields": ["concept", "relationship"], "any": ["充电宝"]}],
        "forbidden": ["未召回", "否认召回"],
    }
    record = {"fields": {"concept": {"value": "充电宝"}, "relationship": {"value": "主体执行召回"}}}
    assert score.record_field_matches(record, "relationship", spec)
    record["fields"]["relationship"]["value"] = "主体否认召回"
    assert not score.record_field_matches(record, "relationship", spec)
    record["fields"]["relationship"]["value"] = "主体执行召回"
    record["fields"]["concept"]["value"] = "锂矿"
    assert not score.record_field_matches(record, "relationship", spec)


def test_context_does_not_credit_absent_field_or_use_source_quotes_as_prediction() -> None:
    score = scorer()
    spec = {
        "aliases": [],
        "normalized_numbers": [],
        "all_groups": [["燃油泄漏"]],
        "context_groups": [],
    }
    record = {
        "fields": {"reason": {"value": "销量增长", "evidence": {"verbatim_quote": "燃油泄漏"}}}
    }
    assert not score.record_field_matches(record, "reason", spec)
    assert not score.record_field_matches(record, "relationship", spec)


def test_period_is_part_of_prediction_identity() -> None:
    score = scorer()

    def literal(value: str) -> dict[str, Any]:
        return {"aliases": [value], "normalized_numbers": [], "all_groups": []}

    gold = [
        {
            "record_type": "earnings_forecast",
            "identity_fields": ["subject", "period"],
            "fields": {"subject": literal("甲"), "period": literal("2025"), "value": literal("10")},
        }
    ]
    prediction = [
        {
            "record_type": "earnings_forecast",
            "fields": {
                "subject": {"value": "甲"},
                "period": {"value": "2024"},
                "value": {"value": "10"},
            },
        }
    ]
    assert score.match_records(gold, prediction) == {}
