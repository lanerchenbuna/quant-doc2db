"""Run the frozen CN cohort from recorded model replies, including final ledger receipts."""

from __future__ import annotations

import argparse
import json
import tempfile
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
from pathlib import Path

from cn_research_sources import ROOT, STUDY, WORK, Record, digest, read

from quant_doc2db.evaluation.benchmark import run_three_arm_benchmark


def replay_one(task: tuple[str, Path]) -> Record:
    doc, cache = task
    result = run_three_arm_benchmark(
        project_root=ROOT,
        market="cn",
        provider="openai",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model_name="qwen-plus",
        vision_model_name="qwen3-vl-plus",
        replay_only=True,
        cache_dir=cache,
        input_rate=Decimal("0.115"),
        output_rate=Decimal("0.287"),
        vision_input_rate=Decimal("0.143"),
        vision_output_rate=Decimal("1.434"),
        pricing_source="https://www.alibabacloud.com/help/en/model-studio/model-pricing",
        document_ids=[doc],
        corpus_dir=STUDY / "holdout",
        include_final_receipt=True,
    )
    row: Record = result["filings"][0]
    if row["error"] in {"MODEL_REPLAY_CACHE_MISSING", "VISION_REPLAY_CACHE_MISSING"}:
        raise ValueError(f"{doc}: {row['error']}")
    return row


def comparable(row: Record) -> Record:
    # Replay additionally captures the sealed ledger payload and marks calls as cached.
    out = {
        k: v
        for k, v in row.items()
        if k not in {"verified_payload", "extraction_calls", "repair_calls"}
    }
    for kind in ("extraction_calls", "repair_calls"):
        out[kind] = [{k: v for k, v in x.items() if k != "cached"} for x in row[kind]]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document-id", action="append")
    parser.add_argument("--cache-dir", type=Path, default=STUDY / "responses")
    parser.add_argument("--reference", type=Path, default=STUDY / "predictions.json")
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=2)
    args = parser.parse_args()
    ref = read(args.reference)
    if ref["corpus_sha256"] != digest((STUDY / "holdout" / "manifest.json").read_bytes()):
        raise ValueError("Foreign benchmark checkpoint")
    rows = {row["document_id"]: row for row in ref["filings"]}
    selected = args.document_id or list(rows)
    full = {r["document_id"] for r in read(STUDY / "holdout" / "manifest.json")["documents"]}
    if (
        len(selected) != len(set(selected))
        or set(selected) - full
        or (not args.document_id and set(rows) != full)
    ):
        raise ValueError("Incomplete or invalid study inventory")
    out = WORK / "replay"
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        # The benchmark writes geometry beside its cache. Keep the archive read-only.
        cache = Path(tmp) / "responses"
        cache.symlink_to(args.cache_dir.resolve(), target_is_directory=True)
        with ProcessPoolExecutor(max_workers=args.jobs) as executor:
            for row in executor.map(replay_one, [(doc, cache) for doc in selected]):
                doc = row["document_id"]
                expected = comparable(rows[doc])
                actual = comparable(row)
                different = [k for k in expected if expected[k] != actual[k]]
                if different:
                    raise ValueError(f"{doc}: replay differs in {different}")
                (out / (doc + ".json")).write_text(json.dumps(row, ensure_ascii=False) + "\n")
                print(f"Replayed {doc}", flush=True)


if __name__ == "__main__":
    main()
