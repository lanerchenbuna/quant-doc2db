"""Contract checks for the frozen AG5b validation, legacy-control, and 3-run variance archive."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.agent.benchmark_v3 import validate_freeze_v3

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "benchmarks/ag5b"


def test_ag5b_freeze_and_human_review_integrity() -> None:
    freeze = validate_freeze_v3(SUITE, require_human_review=True)
    assert len(freeze["files"]) >= 123
    hr = json.loads((SUITE / "human_review.json").read_text(encoding="utf-8"))
    assert hr["reviewer_type"] == "human"
    assert hr["annotation_status"] == "human_verified_pre_inference"
    assert hr["confirmed_records_count"] == 13
    assert hr["confirmed_fields_count"] == 72
    assert len(set(hr["confirmed_field_ids"])) == 72
    assert len(hr["pre_freeze_corrections_applied"]) >= 1


def test_ag5b_results_variance_and_legacy_control_consistency() -> None:
    results = json.loads((SUITE / "results.json").read_text(encoding="utf-8"))
    diagnostics = json.loads((SUITE / "diagnostics.json").read_text(encoding="utf-8"))
    snapshot = json.loads((SUITE / "archive-snapshot.json").read_text(encoding="utf-8"))

    assert results["schema"] == "agent_validation_results.v4"
    assert results["primary_model"] == "qwen3.7-plus"
    assert results["legacy_control_model"] == "qwen-plus"
    assert results["documents"] == 7
    assert results["total_target_fields"] == 72
    assert results["independent_human_reviewed_fields"] == 72
    assert snapshot["total_runs"] == 22

    p_tot = results["primary"]["totals"]
    l_tot = results["legacy_control"]["totals"]
    var = results["variance"]

    assert p_tot["correct_fields"] == 72
    assert p_tot["correct_and_supported"] == 54
    assert p_tot["qualified_recall"] == 0.75
    assert l_tot["correct_and_supported"] == 21
    assert l_tot["supported_wrong_fields"] == 0

    assert results["model_comparison"]["primary_vs_legacy_control"]["qualified_fields_delta"] == 33
    assert var["subset_qualified_totals_by_run"] == [40, 46, 46]
    assert var["exact_qualified_match_documents"] == 3
    assert diagnostics["key_findings"]["unmatched_supported_audit"]["factual_errors_count"] == 0
    assert diagnostics["key_findings"]["implied_three_run_mean_qualified_recall"] > 0.80
