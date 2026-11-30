"""Measure the existing deterministic PDF table parser alongside the anchor-only arm."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor

from cn_research_sources import ROOT, STUDY, WORK, Record, freeze, read

from quant_doc2db.evaluation.benchmark import ARMS, run_three_arm_benchmark


def measure(doc: str) -> Record:
    result = run_three_arm_benchmark(
        project_root=ROOT,
        market="cn",
        provider="untagged_table",
        corpus_dir=STUDY / "holdout",
        document_ids=[doc],
        cache_dir=WORK / "control" / "unused",
    )
    row = result["filings"][0]
    raw = row["scores"][ARMS[1]]
    return dict(
        document_id=doc,
        source_sha256=row["source_sha256"],
        error=row["error"],
        initial_gate=row["initial_gate"],
        scores={ARMS[1]: dict(raw, released=row["initial_gate"] == "PASS")},
        monetary_cost_usd="0",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=2)
    args = parser.parse_args()
    selected = read(STUDY / "holdout" / "manifest.json")["documents"]
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(measure, [d["document_id"] for d in selected]))
    freeze(STUDY / "pdf-control.json", rows)
    print(f"Verified {len(rows)} deterministic PDF control reports")
