"""Offline zero-API regression audit of AG4a P0 gates on the 16 unblinded AG2/AG3 real documents."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from quant_doc2db.agent.model import ModelSession, canonical
from quant_doc2db.agent.runtime import ResearchAgent
from quant_doc2db.agent.source import Document
from quant_doc2db.contracts.agent import AgentTask, DraftRecord

ROOT = Path(__file__).resolve().parents[2]
SUITES = (
    ("ag3_regression_8docs", ROOT / "artifacts/agent-real-v2/regression-3"),
    ("ag3_holdout_unblinded_8docs", ROOT / "artifacts/agent-real-v2/holdout-first"),
)


def _record_to_draft(record: dict[str, Any], doc: Document) -> DraftRecord:
    fields: dict[str, Any] = {}
    for name, field in record["fields"].items():
        ev = field.get("evidence")
        if ev is not None:
            page = ev["physical_page"]
            quote = ev["verbatim_quote"]
            start = ev["char_start"]
        else:
            page = 1
            quote = doc.page(1)[:200] or " "
            start = 0
        fields[name] = {
            "value": field["value"],
            "value_status": field["value_status"],
            "page": page,
            "quote": quote,
            "start": start,
        }
    return DraftRecord.model_validate_json(
        json.dumps(
            {
                "record_type": record["record_type"],
                "fields": fields,
                "replaces": None,
            }
        )
    )


def audit_suite(name: str, archive_root: Path, work_dir: Path) -> dict[str, Any]:
    if not archive_root.is_dir():
        raise FileNotFoundError(f"Missing local archive: {archive_root}")
    runs_summary: list[dict[str, Any]] = []
    totals = {
        "runs": 0,
        "before_active_records": 0,
        "after_active_records": 0,
        "deduplicated_or_superseded": 0,
        "newly_intercepted_supported_errors": 0,
        "conflicts_flagged": 0,
    }
    intercepted_details: list[dict[str, Any]] = []

    for arm in ("fixed", "agent"):
        for doc_dir in sorted((archive_root / arm).iterdir()):
            if not doc_dir.is_dir():
                continue
            run_meta = json.loads((doc_dir / "run.json").read_bytes())
            res = json.loads((doc_dir / "result.json").read_bytes())
            src_suffix = Path(run_meta["original_name"]).suffix.lower()
            source_path = doc_dir / ("source" + src_suffix)
            doc = Document(source_path)
            task = AgentTask.model_validate_json(json.dumps(run_meta["task"]))

            case_dir = work_dir / name / arm / doc_dir.name
            case_dir.mkdir(parents=True, exist_ok=True)
            agent = ResearchAgent(
                doc, task, ModelSession(None, case_dir, task, model=run_meta["model"])
            )
            old_checks = {c["record_id"]: c for c in res["checks"]}

            # Replay active candidates through AG4a deterministic grounding + slot resolution.
            for raw_rec in res["records"]:
                old_id = raw_rec["record_id"]
                old_status = old_checks.get(old_id, {}).get("status", "UNCHECKED")
                draft = _record_to_draft(raw_rec, doc)
                # Inspect standalone deterministic gate result first:
                from quant_doc2db.agent.verification import ground_record

                grounded = ground_record(draft, doc, task.kind)
                new_issues = set(grounded.issues) - set(raw_rec["issues"])
                if new_issues and old_status == "SUPPORTED":
                    totals["newly_intercepted_supported_errors"] += 1
                    intercepted_details.append(
                        {
                            "suite": name,
                            "arm": arm,
                            "document": doc_dir.name,
                            "old_record_id": old_id,
                            "record_type": raw_rec["record_type"],
                            "old_status": old_status,
                            "new_deterministic_issues": sorted(new_issues),
                            "subject": (raw_rec["fields"].get("subject") or {}).get("value"),
                        }
                    )
                added = agent.add((draft,))
                if added.get("conflicting_record_ids"):
                    totals["conflicts_flagged"] += len(added["conflicting_record_ids"])

            before_cnt = len(res["records"])
            after_cnt = len(agent.active())
            totals["runs"] += 1
            totals["before_active_records"] += before_cnt
            totals["after_active_records"] += after_cnt
            totals["deduplicated_or_superseded"] += max(0, before_cnt - after_cnt)
            runs_summary.append(
                {
                    "arm": arm,
                    "document": doc_dir.name,
                    "before_active": before_cnt,
                    "after_active": after_cnt,
                }
            )

    return {
        "suite": name,
        "totals": totals,
        "intercepted_supported_records": intercepted_details,
        "runs": runs_summary,
    }


def main() -> None:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="ag4a-reg-") as tmp:
        tmp_path = Path(tmp)
        reports = [audit_suite(name, path, tmp_path) for name, path in SUITES]
    output = {
        "schema": "ag4a_offline_gate_regression.v1",
        "date": "2026-12-01",
        "live_model_calls": 0,
        "scope_note": (
            "Offline deterministic & slot-versioning regression over the 16 unblinded AG2/AG3 "
            "documents (32 runs across fixed and agent arms). Frozen benchmark scores in "
            "benchmarks/agent-real-v1 and benchmarks/agent-real-v2 remain untouched; this report "
            "is regression evidence only, never a new holdout claim."
        ),
        "suites": reports,
    }
    out_dir = ROOT / "benchmarks/ag4a"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "regression-audit.json").write_bytes(
        json.dumps(output, ensure_ascii=False, indent=2).encode() + b"\n"
    )
    _ = canonical(output)
    print(json.dumps({s["suite"]: s["totals"] for s in reports}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
