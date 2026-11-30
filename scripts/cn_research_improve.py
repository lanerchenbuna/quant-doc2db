"""Run the fixed 24-report A-share regression with frozen labels and source-cell controls.

This previously unblinded cohort is a regression, not a fresh generalization experiment.
Live requests require --live and DASHSCOPE_API_KEY; the default uses recorded replies only.
"""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
from pathlib import Path

from cn_research_results import metrics
from cn_research_sources import ROOT, STUDY, WORK, Record, digest, read

from quant_doc2db.evaluation.benchmark import ARMS, run_three_arm_benchmark

ARCHIVE = STUDY / "improvement"
RUN = WORK.parent / "cn-research-improvement"


def run_one(task: tuple[str, bool, bool], *, cache_dir: Path | None = None) -> Record:
    doc, live, control = task
    cache = cache_dir or RUN / "responses"
    result = run_three_arm_benchmark(
        project_root=ROOT,
        market="cn",
        provider="untagged_table" if control else "openai",
        corpus_dir=STUDY / "holdout",
        document_ids=[doc],
        cache_dir=cache,
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model_name="qwen-plus",
        vision_model_name=None if control else "qwen3-vl-plus",
        api_key_env="DASHSCOPE_API_KEY" if live else None,
        replay_only=not live,
        input_rate=Decimal(".115"),
        output_rate=Decimal(".287"),
        vision_input_rate=Decimal(".143"),
        vision_output_rate=Decimal("1.434"),
        pricing_source="frozen comparative tariff, not invoice",
        include_final_receipt=True,
    )
    row: Record = result["filings"][0]
    row["code_sha256"] = result["code_sha256"]
    return row


def summarize(rows: list[Record]) -> Record:
    labels = {d["document_id"]: d for d in read(STUDY / "holdout" / "manifest.json")["documents"]}
    if len(rows) != len(labels) or {r["document_id"] for r in rows} != set(labels):
        raise ValueError("Every registered report must remain in the regression")
    fixed = sum(
        len(set(r["scores"][ARMS[2]]["correct"]) - set(r["scores"][ARMS[1]]["correct"]))
        for r in rows
    )
    lost = sum(
        len(set(r["scores"][ARMS[1]]["correct"]) - set(r["scores"][ARMS[2]]["correct"]))
        for r in rows
    )
    calls = [c for r in rows for c in r["extraction_calls"] + r["repair_calls"]]
    return dict(
        evaluation_partition="unblinded_regression",
        independent_human_reviews=0,
        corpus_sha256=digest((STUDY / "holdout" / "manifest.json").read_bytes()),
        arms={arm: metrics(rows, labels, arm) for arm in ARMS},
        repair=dict(
            fixed=fixed,
            lost=lost,
            net_gain=fixed - lost,
            new_passes=sum(r["initial_gate"] != "PASS" and r["final_gate"] == "PASS" for r in rows),
        ),
        calls=dict(
            total=len(calls),
            live=sum(not c["cached"] for c in calls),
            images=sum(bool(c["used_image_crop"]) for c in calls),
            input_tokens=sum(c["prompt_tokens"] for c in calls),
            output_tokens=sum(c["completion_tokens"] for c in calls),
        ),
        errors={r["document_id"]: r["error"] for r in rows if r["error"]},
    )


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true")
    p.add_argument("--control", action="store_true")
    p.add_argument("--jobs", type=int, choices=range(1, 5), default=2)
    p.add_argument("--document-id", action="append")
    args = p.parse_args()
    docs = [d["document_id"] for d in read(STUDY / "holdout" / "manifest.json")["documents"]]
    selected = args.document_id or docs
    if set(selected) - set(docs) or len(selected) != len(set(selected)):
        raise ValueError("Unknown/duplicate filing")
    kind = "control" if args.control else "qwen"
    destination = RUN / kind
    destination.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for row in pool.map(run_one, [(doc, args.live, args.control) for doc in selected]):
            doc = row["document_id"]
            path = destination / (doc + ".json")
            # A live measurement must never overwrite an earlier successful response.
            if args.live and path.exists() and not read(path)["error"]:
                from cn_research_improvement_check import compare_rows

                compare_rows(read(path), row)
            path.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n")
            s = row["scores"][ARMS[2]]
            print(doc, row["final_gate"], len(s["correct"]), s["bad"], row["error"], flush=True)
    if args.document_id:
        return
    rows = [read(destination / (doc + ".json")) for doc in docs]
    summary = summarize(rows)
    output = dict(summary=summary, filings=rows)
    (RUN / (kind + ".json")).write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
