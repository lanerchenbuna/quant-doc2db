"""Compare the frozen SEC model pipelines to structured anchors with the same schedule repair."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from quant_doc2db.anchoring.filing_set import read_sec_filing
from quant_doc2db.anchoring.ixbrl import InlineXBRLAnchorAdapter
from quant_doc2db.evaluation.benchmark import load_corpus, source_path
from quant_doc2db.evaluation.scoring import ArmCounts, score_output
from quant_doc2db.extraction.issuer_schedule import verify_issuer_schedule
from quant_doc2db.sdk import load_default_segment_ruleset
from quant_doc2db.validation.generalized_verifier import GeneralizedVerifier

ROOT = Path(__file__).resolve().parents[2]
COHORT = ROOT / "benchmarks/v6/qualification"


def compare() -> dict[str, Any]:
    entries, manifest_hash, _ = load_corpus(ROOT, "us", COHORT)
    protocol = json.loads((COHORT / "protocol.json").read_bytes())
    references = {}
    report_hashes = {}
    for model in ("plus", "open"):
        raw = (COHORT / "results" / f"current-qualification-{model}.json").read_bytes()
        run = json.loads(raw)
        if run["corpus_sha256"] != manifest_hash or run["code_sha256"] != protocol["code_sha256"]:
            raise ValueError("CONTROL_PROTOCOL_MISMATCH")
        references[model] = {r["document_id"]: r for r in run["filings"]}
        report_hashes[model] = hashlib.sha256(raw).hexdigest()

    verifier = GeneralizedVerifier(load_default_segment_ruleset())
    counts = ArmCounts()
    rows = []
    for entry in entries:
        doc = entry["document_id"]
        path = source_path(ROOT, entry["source_path"])
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry["source_sha256"]:
            raise ValueError(f"Original changed: {doc}")
        uid = uuid5(NAMESPACE_URL, f"benchmark:{entry['source_sha256']}")
        anchors, xhtml, _ = read_sec_filing(path, raw.decode("utf-8"), uid, entry["issuer_id"])
        bundle, sections = InlineXBRLAnchorAdapter.build_segment_bundle_from_anchors(
            anchors, xhtml_text=xhtml, period_end=date.fromisoformat(entry["period_end"])
        )
        baseline = verifier.verify(bundle, anchors=anchors, section_texts=sections)
        candidate, final, audit = verify_issuer_schedule(
            bundle, baseline, sections, xhtml, anchors, verifier
        )
        # Labels are used only after both deterministic release decisions.
        initial = score_output(entry, bundle, baseline)
        frozen = references["plus"][doc]["scores"]["anchor_only"]
        if (
            sorted(initial.correct) != frozen["correct"]
            or (baseline.overall_status == "PASS") != frozen["released"]
        ):
            raise ValueError(f"Frozen structured baseline drift: {doc}")
        score = score_output(entry, candidate, final)
        released = final.overall_status == "PASS"
        counts.add(
            score, required=len(entry["gold"]), routed=True, release=released, cost=Decimal(0)
        )
        pair = {}
        for model, ref in references.items():
            arm = ref[doc]["scores"]["anchored_verified_repaired"]
            model_correct = set(arm["correct"])
            pair[model] = {
                "only_with_model": sorted(model_correct - score.correct),
                "only_with_structured_control": sorted(score.correct - model_correct),
                "additional_correct_releases_with_model": sorted(
                    (model_correct if arm["released"] else set())
                    - (score.correct if released else set())
                ),
                "additional_correct_releases_with_control": sorted(
                    (score.correct if released else set())
                    - (model_correct if arm["released"] else set())
                ),
            }
        if (
            audit
            and candidate is not bundle
            and audit["candidate_version"] == audit["base_version"]
        ):
            raise ValueError(f"Missing repair lineage: {doc}")
        rows.append(
            {
                "document_id": doc,
                "initial_gate": baseline.overall_status,
                "final_gate": final.overall_status,
                "schedule_method": audit["method"] if audit else None,
                "correct": sorted(score.correct),
                "incorrect_predictions": score.bad,
                "repair_evidence": audit["proof"] if audit else None,
                "paired_fields": pair,
            }
        )
    differences = {
        model: {
            k: sum(len(row["paired_fields"][model][k]) for row in rows)
            for k in rows[0]["paired_fields"][model]
        }
        for model in references
    }
    return {
        "design": (
            "Post-study attribution control. Apply the same gated issuer-schedule repair "
            "to the original structured arm. Use the registered labels and source files. "
            "No model calls."
        ),
        "manifest_sha256": manifest_hash,
        "paired_report_sha256": report_hashes,
        "metrics": counts.report(),
        "paired_differences": differences,
        "filings": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    result = compare()
    output = COHORT / "schedule-control.json"
    if args.write:
        with output.open("x", encoding="utf-8") as target:
            target.write(json.dumps(result, indent=2) + "\n")
    elif json.loads(output.read_bytes()) != result:
        raise ValueError("Frozen source-only schedule control differs from replay")
    print(json.dumps({k: result[k] for k in ("metrics", "paired_differences")}, indent=2))
