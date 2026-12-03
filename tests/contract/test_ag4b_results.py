"""Contract checks for the frozen AG4b human-reviewed 3-arm ablation archive."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from scripts.agent.benchmark_v3 import ARMS
from scripts.agent.financial_compat import AG5_TRANSITION, agent_v4_registration, code_hash
from scripts.benchmarks.replay_archive import source_trees

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "benchmarks/ag4b"


def test_ag4b_freeze_and_human_review_integrity() -> None:
    freeze = json.loads((SUITE / "freeze.json").read_text(encoding="utf-8"))
    assert len(freeze["files"]) >= 121
    v4 = agent_v4_registration()
    with tempfile.TemporaryDirectory(prefix="ag4b-freeze-check-") as tmp:
        reconstructed_src = source_trees(ROOT, Path(tmp), (AG5_TRANSITION,))["agent_v3"]
        assert code_hash(reconstructed_src) == v4["predecessor_code_sha256"]
        for name, expected in freeze["files"].items():
            if name.startswith("src/"):
                target = reconstructed_src / name.removeprefix("src/")
            else:
                target = ROOT / name
            assert target.is_file(), f"Missing frozen file: {name}"
            assert hashlib.sha256(target.read_bytes()).hexdigest() == expected, (
                f"Frozen hash mismatch: {name}"
            )

    hr = json.loads((SUITE / "human_review.json").read_text(encoding="utf-8"))
    assert hr["reviewer_type"] == "human"
    assert hr["annotation_status"] == "human_verified_pre_inference"
    assert hr["confirmed_records_count"] == 13
    assert hr["confirmed_fields_count"] == 61
    assert len(set(hr["confirmed_field_ids"])) == 61


def test_ag4b_results_and_diagnostics_consistency() -> None:
    results = json.loads((SUITE / "results.json").read_text(encoding="utf-8"))
    diagnostics = json.loads((SUITE / "diagnostics.json").read_text(encoding="utf-8"))
    snapshot = json.loads((SUITE / "archive-snapshot.json").read_text(encoding="utf-8"))

    assert results["schema"] == "agent_ablation_results.v3"
    assert results["annotation"] == "human_verified_pre_inference"
    assert results["documents"] == 6
    assert results["total_target_fields"] == 61
    assert results["independent_human_reviewed_fields"] == 61
    assert snapshot["total_runs"] == 18

    for arm in ARMS:
        arm_data = results["arms"][arm]
        totals = arm_data["totals"]
        cases = arm_data["cases"]
        assert len(cases) == 6
        assert totals["targets"] == 61
        assert totals["human_confirmed_targets"] == 61
        assert totals["supported_wrong_fields"] == 0
        assert totals["unmatched_supported_rate"] == 0.0
        assert totals["qualified_precision"] == 1.0
        assert totals["correct_fields"] == sum(c["correct_fields"] for c in cases)
        assert totals["correct_and_supported"] == sum(c["correct_and_supported"] for c in cases)
        assert totals["predicted_fields"] == sum(c["predicted_fields"] for c in cases)
        assert totals["model_calls"] == sum(c["model_calls"] for c in cases)
        assert totals["total_tokens"] == sum(c["input_tokens"] + c["output_tokens"] for c in cases)

    assert results["arms"]["pipeline_base"]["totals"]["correct_and_supported"] == 26
    assert results["arms"]["pipeline_repair"]["totals"]["correct_and_supported"] == 26
    assert results["arms"]["agent"]["totals"]["correct_and_supported"] == 23
    assert results["arms"]["pipeline_repair"]["totals"]["predicted_fields"] == 61
    assert (
        results["paired_comparisons"]["agent_vs_repaired_pipeline"]["qualified_fields_delta"] == -3
    )
    assert (
        diagnostics["decision_gate_evaluation"]["verdict"]
        == "CONFIRM_PIPELINE_REPAIR_DEFAULT_KEEP_AGENT_EXPERIMENTAL"
    )
