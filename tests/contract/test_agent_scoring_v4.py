"""Unit and contract tests for AG5b benchmark_v4 variance aggregation and freeze gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from scripts.agent.benchmark_v3 import validate_freeze_v3
from scripts.agent.benchmark_v4 import _scheduled_jobs, compute_variance_summary


def _mock_case(
    doc_id: str,
    targets: int,
    correct: int,
    qualified: int,
    in_tok: int,
    out_tok: int,
) -> dict[str, Any]:
    return {
        "document_id": doc_id,
        "targets": targets,
        "predicted_fields": targets,
        "correct_fields": correct,
        "correct_and_grounded": qualified,
        "correct_and_supported": qualified,
        "locatable_fields": targets,
        "supported_fields": qualified,
        "supported_wrong_fields": 0,
        "human_confirmed_targets": targets,
        "human_confirmed_correct": correct,
        "human_confirmed_supported_ok": qualified,
        "model_calls": 4,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "unknown_usage_calls": 0,
        "repair_added": 0,
        "repair_lost": 0,
        "status": "COMPLETED" if qualified == targets else "NEEDS_REVIEW",
        "details": [
            {"target": f"{doc_id}:1", "field": f"f{i}", "correct_and_supported": i < qualified}
            for i in range(targets)
        ],
    }


def test_variance_summary_exact_and_fluctuating_cases() -> None:
    doc_a_runs = [_mock_case("doc_a", 8, 8, 8, 3000, 500) for _ in range(3)]
    doc_b_runs = [
        _mock_case("doc_b", 15, 15, q, 40000 + idx * 1000, 2000)
        for idx, q in enumerate((15, 12, 15))
    ]
    slot_cases = {
        f"run_{i + 1}": {"doc_a": doc_a_runs[i], "doc_b": doc_b_runs[i]} for i in range(3)
    }
    summary = compute_variance_summary(["doc_a", "doc_b"], 3, slot_cases)
    assert summary["total_variance_targets"] == 23
    assert summary["exact_qualified_match_documents"] == 1
    assert summary["subset_qualified_totals_by_run"] == [23, 20, 23]
    assert summary["subset_supported_wrong_by_run"] == [0, 0, 0]
    assert summary["subset_qualified_stats"]["min"] == 20.0
    assert summary["subset_qualified_stats"]["max"] == 23.0
    assert summary["subset_qualified_stats"]["range"] == 3.0
    doc_a_stat = summary["per_document"][0]
    doc_b_stat = summary["per_document"][1]
    assert doc_a_stat["exact_qualified_set_match"] is True
    assert doc_a_stat["qualified_jaccard"] == 1.0
    assert doc_b_stat["exact_qualified_set_match"] is False
    assert doc_b_stat["qualified_jaccard"] == 0.8


def test_ag5b_requires_human_review_before_online_run(tmp_path: Path) -> None:
    suite = tmp_path / "ag5b"
    suite.mkdir()
    (suite / "freeze.json").write_text(json.dumps({"files": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="MISSING_HUMAN_REVIEW_JSON"):
        validate_freeze_v3(suite, require_human_review=True)


def test_scheduled_jobs_includes_primary_variance_and_legacy_control() -> None:
    manifest = {"documents": [{"id": "d1"}, {"id": "d2"}, {"id": "d3"}]}
    protocol = {
        "primary_model": "qwen3.7-plus",
        "legacy_control_model": "qwen-plus",
        "variance_subset": ["d1", "d2"],
        "variance_repeats": 3,
    }
    jobs = _scheduled_jobs(manifest, protocol)
    # 3 primary + 2*2 variance repeats + 3 legacy = 10 jobs
    assert len(jobs) == 10
    assert sum(1 for s, m, _ in jobs if s == "run_1" and m == "qwen3.7-plus") == 3
    assert sum(1 for s, m, _ in jobs if s in {"run_2", "run_3"} and m == "qwen3.7-plus") == 4
    assert sum(1 for s, m, _ in jobs if s == "legacy_qwen_plus" and m == "qwen-plus") == 3
