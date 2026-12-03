"""AG5b prospective evaluation, legacy-model control, and 3-run variance benchmark."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
from pathlib import Path
from typing import Any

from quant_doc2db.agent.model import OpenAITransport
from quant_doc2db.agent.pipeline import run_pipeline
from quant_doc2db.agent.source import digest
from quant_doc2db.contracts.agent import AgentTask
from scripts.agent.benchmark_v3 import (
    ROOT,
    SCORING_VERSION,
    SharedExperimentBudget,
    _aggregate_cases,
    read_json,
    score_case_v3,
    validate_freeze_v3,
)


def _stats(values: list[int | float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "min": 0.0, "max": 0.0, "range": 0.0, "stdev": 0.0}
    n = len(values)
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / n
    return {
        "mean": round(mean, 6),
        "min": float(min(values)),
        "max": float(max(values)),
        "range": round(float(max(values) - min(values)), 6),
        "stdev": round(math.sqrt(variance), 6),
    }


def run_slot_case(
    row: dict[str, Any],
    slot: str,
    model_override: str | None,
    out: Path,
    transport: Any,
    replay: Path | None,
) -> None:
    dest = out / slot / row["id"]
    source = ROOT / row["path"]
    if digest(source.read_bytes()) != row["sha256"]:
        raise ValueError("SOURCE_HASH_CHANGED:" + row["id"])
    task = AgentTask.model_validate_json(json.dumps(row["task"]))
    target_subjects = tuple(row.get("target_subjects", ()))
    prior = replay / slot / row["id"] if replay else None
    model_name = model_override or str(row.get("model", "qwen3.7-plus"))
    vision_name = str(row.get("vision_model", "qwen3-vl-plus"))

    result = run_pipeline(
        source,
        task=task,
        output_dir=dest,
        model=model_name,
        transport=transport,
        vision_model=vision_name,
        replay_from=prior,
        max_repair_rounds=1,
        target_subjects=target_subjects,
    )

    if prior is not None:
        expected = read_json(prior / "result.json")
        for key in (
            "records",
            "all_versions",
            "checks",
            "model_calls",
            "steps",
            "journal_sha256",
            "status",
            "stop_reason",
        ):
            if result[key] != expected[key]:
                raise ValueError(f"TRAJECTORY_REPLAY_MISMATCH:{slot}:{row['id']}:{key}")

    print(
        f"{slot:18s} {model_name:14s} {row['id']:16s} {result['status']:12s} "
        f"{len(result['records'])} records {len(result['model_calls'])} calls "
        f"{result['budget_tokens']} tokens",
        flush=True,
    )


def compute_variance_summary(
    variance_ids: list[str],
    repeats: int,
    slot_cases: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    slots = [f"run_{i}" for i in range(1, repeats + 1)]
    per_document: list[dict[str, Any]] = []
    exact_qual_docs = 0

    for doc_id in variance_ids:
        runs = [slot_cases[s][doc_id] for s in slots]
        qual_sets = [
            frozenset(
                f"{d['target']}:{d['field']}"
                for d in r["details"]
                if d.get("correct_and_supported") and d.get("target")
            )
            for r in runs
        ]
        exact_same = len(set(qual_sets)) == 1
        exact_qual_docs += int(exact_same)
        union_q = frozenset().union(*qual_sets)
        inter_q = qual_sets[0].intersection(*qual_sets[1:]) if qual_sets else frozenset()
        jaccard = (len(inter_q) / len(union_q)) if union_q else 1.0

        per_document.append(
            {
                "document_id": doc_id,
                "targets": runs[0]["targets"],
                "repeats": repeats,
                "qualified_fields": [r["correct_and_supported"] for r in runs],
                "correct_fields": [r["correct_fields"] for r in runs],
                "supported_wrong_fields": [r["supported_wrong_fields"] for r in runs],
                "total_tokens": [r["input_tokens"] + r["output_tokens"] for r in runs],
                "statuses": [r["status"] for r in runs],
                "qualified_stats": _stats([r["correct_and_supported"] for r in runs]),
                "correct_stats": _stats([r["correct_fields"] for r in runs]),
                "tokens_stats": _stats([r["input_tokens"] + r["output_tokens"] for r in runs]),
                "exact_qualified_set_match": exact_same,
                "qualified_jaccard": round(jaccard, 6),
            }
        )

    subset_totals_per_slot = [
        _aggregate_cases([slot_cases[s][doc_id] for doc_id in variance_ids]) for s in slots
    ]
    return {
        "subset_document_ids": variance_ids,
        "repeats": repeats,
        "total_variance_targets": subset_totals_per_slot[0]["targets"]
        if subset_totals_per_slot
        else 0,
        "exact_qualified_match_documents": exact_qual_docs,
        "subset_qualified_totals_by_run": [
            t["correct_and_supported"] for t in subset_totals_per_slot
        ],
        "subset_qualified_recall_by_run": [
            round(t["qualified_recall"], 6) if t["qualified_recall"] is not None else 0.0
            for t in subset_totals_per_slot
        ],
        "subset_supported_wrong_by_run": [
            t["supported_wrong_fields"] for t in subset_totals_per_slot
        ],
        "subset_qualified_stats": _stats(
            [t["correct_and_supported"] for t in subset_totals_per_slot]
        ),
        "subset_correct_stats": _stats([t["correct_fields"] for t in subset_totals_per_slot]),
        "subset_tokens_stats": _stats([t["total_tokens"] for t in subset_totals_per_slot]),
        "per_document": per_document,
    }


def _summarize_cases(cases: list[dict[str, Any]]) -> dict[str, Any]:
    by_tier: dict[str, Any] = {}
    for tier in ("short", "long"):
        tier_cases = [c for c in cases if c["length_tier"] == tier]
        if tier_cases:
            by_tier[tier] = _aggregate_cases(tier_cases)
    by_kind: dict[str, Any] = {}
    for kind in ("announcement", "research", "financial", "news"):
        kind_cases = [c for c in cases if c["kind"] == kind]
        if kind_cases:
            by_kind[kind] = _aggregate_cases(kind_cases)
    return {
        "totals": _aggregate_cases(cases),
        "by_length_tier": by_tier,
        "by_kind": by_kind,
        "cases": cases,
    }


def score_suite_v4(suite: Path, out: Path) -> dict[str, Any]:
    manifest = read_json(suite / "manifest.json")
    protocol = read_json(suite / "protocol.json")
    gold = read_json(suite / "labels.json")["records"]
    hr_path = suite / "human_review.json"
    hr = read_json(hr_path) if hr_path.is_file() else {}
    confirmed_ids = set(hr.get("confirmed_field_ids", []))

    primary_model = str(protocol.get("primary_model", "qwen3.7-plus"))
    legacy_model = protocol.get("legacy_control_model")
    variance_ids: list[str] = list(protocol.get("variance_subset", []))
    repeats = int(protocol.get("variance_repeats", 3))
    docs_by_id = {row["id"]: row for row in manifest["documents"]}

    primary_cases = [
        score_case_v3(
            row,
            [lbl for lbl in gold if lbl["document_id"] == row["id"]],
            read_json(out / "run_1" / row["id"] / "result.json"),
            confirmed_ids,
        )
        for row in manifest["documents"]
    ]
    primary_block = {"model": primary_model, **_summarize_cases(primary_cases)}

    slot_cases: dict[str, dict[str, dict[str, Any]]] = {
        "run_1": {c["document_id"]: c for c in primary_cases}
    }
    for rep_idx in range(2, repeats + 1):
        slot = f"run_{rep_idx}"
        slot_cases[slot] = {}
        for doc_id in variance_ids:
            row = docs_by_id[doc_id]
            slot_cases[slot][doc_id] = score_case_v3(
                row,
                [lbl for lbl in gold if lbl["document_id"] == doc_id],
                read_json(out / slot / doc_id / "result.json"),
                confirmed_ids,
            )

    variance = compute_variance_summary(variance_ids, repeats, slot_cases)
    result_out: dict[str, Any] = {
        "schema": "agent_validation_results.v4",
        "scoring_version": SCORING_VERSION,
        "arm": "pipeline_repair",
        "primary_model": primary_model,
        "legacy_control_model": legacy_model,
        "documents": len(manifest["documents"]),
        "annotation": hr.get("annotation_status", "agent_draft_pending_human_review"),
        "independent_human_reviewed_fields": len(confirmed_ids),
        "total_target_fields": sum(len(lbl["fields"]) for lbl in gold),
        "primary": primary_block,
        "variance": variance,
    }

    if legacy_model:
        legacy_cases = [
            score_case_v3(
                row,
                [lbl for lbl in gold if lbl["document_id"] == row["id"]],
                read_json(out / "legacy_qwen_plus" / row["id"] / "result.json"),
                confirmed_ids,
            )
            for row in manifest["documents"]
        ]
        legacy_block = {"model": str(legacy_model), **_summarize_cases(legacy_cases)}
        p_tot = primary_block["totals"]
        l_tot = legacy_block["totals"]
        result_out["legacy_control"] = legacy_block
        result_out["model_comparison"] = {
            "primary_vs_legacy_control": {
                "primary_model": primary_model,
                "legacy_model": str(legacy_model),
                "qualified_fields_delta": p_tot["correct_and_supported"]
                - l_tot["correct_and_supported"],
                "qualified_recall_delta": round(
                    (p_tot["qualified_recall"] or 0.0) - (l_tot["qualified_recall"] or 0.0), 6
                ),
                "correct_fields_delta": p_tot["correct_fields"] - l_tot["correct_fields"],
                "calls_delta": p_tot["model_calls"] - l_tot["model_calls"],
                "tokens_delta": p_tot["total_tokens"] - l_tot["total_tokens"],
            }
        }
    return result_out


def _scheduled_jobs(
    manifest: dict[str, Any], protocol: dict[str, Any]
) -> list[tuple[str, str, dict[str, Any]]]:
    primary_model = str(protocol.get("primary_model", "qwen3.7-plus"))
    legacy_model = protocol.get("legacy_control_model")
    jobs: list[tuple[str, str, dict[str, Any]]] = [
        ("run_1", primary_model, row) for row in manifest["documents"]
    ]
    variance_set = set(protocol.get("variance_subset", []))
    repeats = int(protocol.get("variance_repeats", 3))
    for rep_idx in range(2, repeats + 1):
        slot = f"run_{rep_idx}"
        for row in manifest["documents"]:
            if row["id"] in variance_set:
                jobs.append((slot, primary_model, row))
    if legacy_model:
        for row in manifest["documents"]:
            jobs.append(("legacy_qwen_plus", str(legacy_model), row))
    return jobs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "replay", "score"))
    parser.add_argument("--suite", type=Path, default=ROOT / "benchmarks/ag5b")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--base-url", default="https://dashscope.aliyuncs.com/compatible-mode/v1")
    parser.add_argument("--api-key-env", default="DASHSCOPE_API_KEY")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()

    suite = args.suite.resolve()
    manifest = read_json(suite / "manifest.json")
    protocol = read_json(suite / "protocol.json")
    jobs = _scheduled_jobs(manifest, protocol)

    if args.mode in {"run", "replay"}:
        validate_freeze_v3(suite, require_human_review=True)

    if args.mode == "run":
        exp_budget = protocol["experiment_budget"]
        raw_transport = OpenAITransport(args.base_url, args.api_key_env)
        transport: Any = SharedExperimentBudget(
            raw_transport,
            max_tokens=int(exp_budget["tokens"]),
            max_calls=int(exp_budget["calls"]),
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = [
                pool.submit(run_slot_case, row, slot, mdl, args.output, transport, None)
                for slot, mdl, row in jobs
            ]
            for fut in concurrent.futures.as_completed(futures):
                fut.result()

    if args.mode == "replay":
        if not args.archive:
            raise SystemExit("--archive is required for replay")
        for slot, mdl, row in jobs:
            run_slot_case(row, slot, mdl, args.output, None, args.archive)

    summary = score_suite_v4(suite, args.output)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    preview: dict[str, Any] = {
        "primary_totals": summary["primary"]["totals"],
        "variance_subset_totals_by_run": summary["variance"]["subset_qualified_totals_by_run"],
        "variance_qualified_stats": summary["variance"]["subset_qualified_stats"],
    }
    if "legacy_control" in summary:
        preview["legacy_control_totals"] = summary["legacy_control"]["totals"]
        preview["model_comparison"] = summary["model_comparison"]
    print(json.dumps(preview, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
