"""AG4b three-arm ablation runner and Scorer v3 (ticker aliases, cross-field, SUPPORTED first)."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from quant_doc2db.agent.candidates import (
    ACCOUNTING_LINE_ITEMS,
    DOCUMENT_PLACEHOLDERS,
    canonical_entity_key,
    canonical_period_slot,
    is_product_model_sku,
    strip_parenthetical_ticker,
)
from quant_doc2db.agent.model import AgentStop, OpenAITransport, Reply, canonical
from quant_doc2db.agent.pipeline import run_pipeline
from quant_doc2db.agent.runtime import run_agent
from quant_doc2db.agent.source import Document, digest
from quant_doc2db.contracts.agent import AgentTask

ROOT = Path(__file__).resolve().parents[2]
ARMS = ("pipeline_base", "pipeline_repair", "agent")
SCORING_VERSION = "entity_context_supported_priority.v3"

ENTITY_IDENTITY_FIELDS = frozenset(
    {
        "subject",
        "institution",
        "pledgor",
        "pledgee",
        "counterparty",
        "previous_controller",
        "new_controller",
    }
)

UNIT_SCALES: dict[str, str] = {
    "元": "1",
    "人民币元": "1",
    "港元": "1",
    "港币": "1",
    "美元": "1",
    "股": "1",
    "千元": "1000",
    "人民币千元": "1000",
    "千港元": "1000",
    "千美元": "1000",
    "万元": "10000",
    "人民币万元": "10000",
    "万港元": "10000",
    "万美元": "10000",
    "万股": "10000",
    "百万元": "1000000",
    "人民币百万元": "1000000",
    "百万": "1000000",
    "百万港元": "1000000",
    "百万港币": "1000000",
    "港币百万": "1000000",
    "百万美元": "1000000",
    "亿元": "100000000",
    "人民币亿元": "100000000",
    "亿港元": "100000000",
    "亿港币": "100000000",
    "亿美元": "100000000",
    "亿股": "100000000",
}


def read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def normalized_text(text: str) -> str:
    return re.sub(r"[\s,，。；;:：()（）\[\]【】\"'“”‘’]", "", text).casefold()


class SharedExperimentBudget:
    """Thread-safe shared call and token ceiling across all arms in a single online study."""

    def __init__(self, transport: OpenAITransport, max_tokens: int, max_calls: int) -> None:
        self.transport = transport
        self.limit = max_tokens
        self.call_limit = max_calls
        self.tokens = 0
        self.calls = 0
        self.lock = threading.Lock()

    def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply:
        reserve = len(canonical(request)) + 4096 + (8192 if image else 0)
        with self.lock:
            if self.calls >= self.call_limit or self.tokens + reserve > self.limit:
                raise AgentStop("EXPERIMENT_BUDGET_EXHAUSTED")
            self.calls += 1
            self.tokens += reserve
        reply = self.transport.complete(request, image)
        if reply.usage_reported:
            with self.lock:
                self.tokens += reply.input_tokens + reply.output_tokens - reserve
        return reply


def validate_freeze_v3(suite: Path, *, require_human_review: bool = True) -> dict[str, Any]:
    freeze_path = suite / "freeze.json"
    if not freeze_path.is_file():
        raise ValueError("MISSING_PREREGISTERED_FREEZE_JSON")
    freeze: dict[str, Any] = read_json(freeze_path)
    for name, expected in freeze["files"].items():
        path = (ROOT / name).resolve()
        if not path.is_relative_to(ROOT) or not path.is_file():
            raise ValueError("MISSING_FROZEN_FILE:" + name)
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("FROZEN_FILE_CHANGED:" + name)
    if require_human_review:
        hr_path = suite / "human_review.json"
        if not hr_path.is_file():
            raise ValueError("MISSING_HUMAN_REVIEW_JSON")
        hr = read_json(hr_path)
        if hr.get("reviewer_type") != "human" or int(hr.get("confirmed_fields_count", 0)) <= 0:
            raise ValueError("HUMAN_REVIEW_NOT_CONFIRMED")
    return freeze


def entity_alias_matches(raw_value: str, aliases: list[str]) -> bool:
    """Match legal entity names and parenthetical stock tickers while rejecting SKUs/line items."""
    stripped = raw_value.strip()
    if not stripped:
        return False
    compact = re.sub(r"\s+", "", stripped)
    if compact in DOCUMENT_PLACEHOLDERS or compact in ACCOUNTING_LINE_ITEMS:
        return False
    if is_product_model_sku(stripped):
        return False
    norm_val = normalized_text(stripped)
    norm_no_ticker = normalized_text(strip_parenthetical_ticker(stripped))
    canon_val = canonical_entity_key(stripped)
    for alias in aliases:
        if norm_val == normalized_text(alias) or norm_no_ticker == normalized_text(alias):
            return True
        if canon_val and canon_val == canonical_entity_key(alias):
            return True
    return False


def field_matches_v3(
    field_name: str,
    field: dict[str, Any] | None,
    spec: dict[str, Any],
    unit: str = "",
) -> bool:
    if not field or field.get("value") is None:
        return False
    raw_str = str(field["value"])
    text = normalized_text(raw_str)
    if any(normalized_text(term) in text for term in spec.get("forbidden", [])):
        return False

    if spec.get("normalized_numbers"):
        token = raw_str.replace(",", "").replace("，", "").strip()
        if token.startswith("(") and token.endswith(")"):
            token = "-" + token[1:-1]
        clean_unit = re.sub(r"\s+", "", unit)
        try:
            num = Decimal(token)
            if field_name not in {"price", "proportion"} and clean_unit:
                if clean_unit not in UNIT_SCALES:
                    return False
                num *= Decimal(UNIT_SCALES[clean_unit])
            return any(num == Decimal(target) for target in spec["normalized_numbers"])
        except InvalidOperation:
            return False

    aliases: list[str] = spec.get("aliases", [])
    if field_name == "period" and aliases:
        pred_slot = canonical_period_slot(raw_str)
        if pred_slot and any(pred_slot == canonical_period_slot(a) for a in aliases):
            return True

    if field_name in ENTITY_IDENTITY_FIELDS and aliases:
        return entity_alias_matches(raw_str, aliases)

    if text in {normalized_text(v) for v in aliases}:
        return True

    all_groups: list[list[str]] = spec.get("all_groups", [])
    if all_groups:
        return all(any(normalized_text(term) in text for term in group) for group in all_groups)
    # When a field relies purely on record-level context_groups (with non-empty own text),
    # allow own check to pass iff context_groups are present and non-empty.
    return bool(text and spec.get("context_groups") and not aliases and not all_groups)


def record_field_matches_v3(record: dict[str, Any], name: str, spec: dict[str, Any]) -> bool:
    """Preregistered cross-field equivalence; never reads source quotes as model predictions."""
    fields = record["fields"]
    unit_val = str((fields.get("unit") or {}).get("value") or "")
    if not field_matches_v3(name, fields.get(name), spec, unit_val):
        return False
    for group in spec.get("context_groups", []):
        combined = " ".join(str((fields.get(k) or {}).get("value") or "") for k in group["fields"])
        norm_combined = normalized_text(combined)
        if "any" in group and not any(
            normalized_text(term) in norm_combined for term in group["any"]
        ):
            return False
        if "all_groups" in group and not all(
            any(normalized_text(term) in norm_combined for term in sub)
            for sub in group["all_groups"]
        ):
            return False
    return True


WeightTuple = tuple[int, int, int, int]


def _add_weight(a: WeightTuple, b: WeightTuple) -> WeightTuple:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2], a[3] + b[3])


def _field_readable(doc: Document | None, field: dict[str, Any]) -> bool:
    if doc is None:
        return True
    span = field.get("evidence")
    if not span:
        return False
    try:
        return bool(
            doc.page(span["physical_page"])[span["char_start"] : span["char_end"]]
            == span["verbatim_quote"]
            and span["document_version_id"] == str(doc.document_id)
        )
    except (KeyError, ValueError):
        return False


def match_records_v3(
    labels: list[dict[str, Any]],
    records: list[dict[str, Any]],
    checks_by_id: dict[str, dict[str, Any]] | None = None,
    doc: Document | None = None,
) -> dict[int, int]:
    """One-to-one assignment prioritizing SUPPORTED + grounded fields over unverified drafts."""
    checks = checks_by_id or {}
    zero: WeightTuple = (0, 0, 0, 0)
    neg: WeightTuple = (-1, -1, -1, -1)
    states: dict[int, tuple[WeightTuple, dict[int, int]]] = {0: (zero, {})}

    for r_idx, record in enumerate(records):
        is_supported = int(checks.get(record.get("record_id", ""), {}).get("status") == "SUPPORTED")
        no_issues = not record.get("issues")
        updated = dict(states)
        for mask, (score, assigned) in states.items():
            for g_idx, label in enumerate(labels):
                if mask & (1 << g_idx) or record.get("record_type") != label["record_type"]:
                    continue
                if not all(
                    record_field_matches_v3(record, k, label["fields"][k])
                    for k in label["identity_fields"]
                ):
                    continue
                correct_cnt = 0
                grounded_cnt = 0
                sup_grounded_cnt = 0
                for fname, fspec in label["fields"].items():
                    if record_field_matches_v3(record, fname, fspec):
                        correct_cnt += 1
                        f_obj = record["fields"].get(fname, {})
                        if no_issues and _field_readable(doc, f_obj):
                            grounded_cnt += 1
                            if is_supported:
                                sup_grounded_cnt += 1
                if correct_cnt == 0:
                    continue
                edge: WeightTuple = (sup_grounded_cnt, grounded_cnt, correct_cnt, is_supported)
                cand_score = _add_weight(score, edge)
                new_mask = mask | (1 << g_idx)
                if cand_score > updated.get(new_mask, (neg, {}))[0]:
                    updated[new_mask] = (cand_score, {**assigned, g_idx: r_idx})
        states = updated
    return max(states.values(), key=lambda item: item[0])[1]


def score_case_v3(
    row: dict[str, Any],
    labels: list[dict[str, Any]],
    result: dict[str, Any],
    human_confirmed_ids: set[str] | None = None,
) -> dict[str, Any]:
    confirmed = human_confirmed_ids or set()
    records = result["records"]
    checks = {c["record_id"]: c for c in result["checks"]}
    doc = Document(ROOT / row["path"])
    assigned = match_records_v3(labels, records, checks, doc)
    reverse = {r: g for g, r in assigned.items()}

    correct = grounded_ok = sup_ok = supported = supported_wrong = predicted = locatable = 0
    hr_targets = hr_correct = hr_sup_ok = 0
    for label in labels:
        for fname in label["fields"]:
            if f"{label['id']}:{fname}" in confirmed:
                hr_targets += 1

    target_keys: dict[str, set[str]] = {}
    for label in labels:
        target_keys.setdefault(label["record_type"], set()).update(label["fields"])

    hits: set[str] = set()
    details: list[dict[str, Any]] = []
    for r_idx, record in enumerate(records):
        matched_label: dict[str, Any] | None = labels[reverse[r_idx]] if r_idx in reverse else None
        receipt = checks.get(record["record_id"], {})
        eligible = receipt.get("status") == "SUPPORTED" and not record.get("issues")
        for name, field in record["fields"].items():
            if name not in target_keys.get(record["record_type"], set()):
                continue
            predicted += 1
            good = bool(
                matched_label
                and name in matched_label["fields"]
                and record_field_matches_v3(record, name, matched_label["fields"][name])
            )
            readable = _field_readable(doc, field)
            grounded = good and readable and not record.get("issues")
            qual_ok = grounded and eligible

            correct += int(good)
            locatable += int(readable)
            grounded_ok += int(grounded)
            sup_ok += int(qual_ok)
            supported += int(eligible)
            supported_wrong += int(eligible and not grounded)

            target_field_id = f"{matched_label['id']}:{name}" if matched_label else None
            if good and target_field_id:
                hits.add(target_field_id)
                if target_field_id in confirmed:
                    hr_correct += 1
                    hr_sup_ok += int(qual_ok)
            details.append(
                {
                    "record_id": record["record_id"],
                    "target": matched_label["id"] if matched_label else None,
                    "field": name,
                    "value": field["value"],
                    "correct": good,
                    "locatable": readable,
                    "correct_and_grounded": grounded,
                    "supported": eligible,
                    "correct_and_supported": qual_ok,
                    "human_confirmed_target": bool(
                        target_field_id and target_field_id in confirmed
                    ),
                }
            )

    gold_count = sum(len(label["fields"]) for label in labels)
    calls = result["model_calls"]
    initial = [r for r in result["all_versions"] if r.get("replaces") is None]
    initial_assign = match_records_v3(labels, initial, checks, doc)
    initial_hits = {
        f"{labels[g]['id']}:{k}"
        for g, r in initial_assign.items()
        for k, v in labels[g]["fields"].items()
        if record_field_matches_v3(initial[r], k, v)
    }
    return {
        "document_id": row["id"],
        "kind": row["kind"],
        "length_tier": row.get("length_tier", "unspecified"),
        "page_count": row.get("page_count", len(doc.pages)),
        "targets": gold_count,
        "predicted_fields": predicted,
        "correct_fields": correct,
        "correct_and_grounded": grounded_ok,
        "correct_and_supported": sup_ok,
        "locatable_fields": locatable,
        "supported_fields": supported,
        "supported_wrong_fields": supported_wrong,
        "human_confirmed_targets": hr_targets,
        "human_confirmed_correct": hr_correct,
        "human_confirmed_supported_ok": hr_sup_ok,
        "status": result["status"],
        "stop_reason": result.get("stop_reason", ""),
        "model_calls": len(calls),
        "input_tokens": sum(c.get("input_tokens", 0) for c in calls),
        "output_tokens": sum(c.get("output_tokens", 0) for c in calls),
        "unknown_usage_calls": sum(not c.get("usage_reported", False) for c in calls),
        "repair_added": len(hits - initial_hits),
        "repair_lost": len(initial_hits - hits),
        "correct_target_ids": sorted(hits),
        "details": details,
    }


def _aggregate_cases(cases: list[dict[str, Any]]) -> dict[str, Any]:
    sum_keys = (
        "targets",
        "predicted_fields",
        "correct_fields",
        "correct_and_grounded",
        "correct_and_supported",
        "locatable_fields",
        "supported_fields",
        "supported_wrong_fields",
        "human_confirmed_targets",
        "human_confirmed_correct",
        "human_confirmed_supported_ok",
        "model_calls",
        "input_tokens",
        "output_tokens",
        "unknown_usage_calls",
        "repair_added",
        "repair_lost",
    )
    totals: dict[str, Any] = {k: sum(c[k] for c in cases) for k in sum_keys}
    targets = totals["targets"]
    pred = totals["predicted_fields"]
    sup = totals["supported_fields"]
    hr_t = totals["human_confirmed_targets"]
    totals.update(
        {
            "documents": len(cases),
            "total_tokens": totals["input_tokens"] + totals["output_tokens"],
            "field_recall": totals["correct_fields"] / targets if targets else None,
            "qualified_recall": totals["correct_and_supported"] / targets if targets else None,
            "field_precision": totals["correct_fields"] / pred if pred else None,
            "qualified_precision": totals["correct_and_supported"] / sup if sup else None,
            "unmatched_supported_rate": totals["supported_wrong_fields"] / sup if sup else None,
            "human_confirmed_recall": totals["human_confirmed_correct"] / hr_t if hr_t else None,
            "human_confirmed_qualified_recall": (
                totals["human_confirmed_supported_ok"] / hr_t if hr_t else None
            ),
            "repair_net_gain": totals["repair_added"] - totals["repair_lost"],
            "completed_documents": sum(c["status"] == "COMPLETED" for c in cases),
        }
    )
    return totals


def run_arm_case(
    row: dict[str, Any],
    arm: str,
    out: Path,
    transport: Any,
    replay: Path | None,
) -> None:
    dest = out / arm / row["id"]
    source = ROOT / row["path"]
    if digest(source.read_bytes()) != row["sha256"]:
        raise ValueError("SOURCE_HASH_CHANGED:" + row["id"])
    task = AgentTask.model_validate_json(json.dumps(row["task"]))
    target_subjects = tuple(row.get("target_subjects", ()))
    prior = replay / arm / row["id"] if replay else None
    model_name = row.get("model", "qwen-plus")
    vision_name = row.get("vision_model", "qwen3-vl-plus")

    if arm == "pipeline_base":
        result = run_pipeline(
            source,
            task=task,
            output_dir=dest,
            model=model_name,
            vision_model=vision_name,
            transport=transport,
            replay_from=prior,
            max_repair_rounds=0,
            target_subjects=target_subjects,
        )
    elif arm == "pipeline_repair":
        result = run_pipeline(
            source,
            task=task,
            output_dir=dest,
            model=model_name,
            vision_model=vision_name,
            transport=transport,
            replay_from=prior,
            max_repair_rounds=1,
            target_subjects=target_subjects,
        )
    elif arm == "agent":
        result = run_agent(
            source,
            task=task,
            output_dir=dest,
            model=model_name,
            vision_model=vision_name,
            transport=transport,
            replay_from=prior,
            mode="agent",
            target_subjects=target_subjects,
        )
    else:
        raise ValueError("UNKNOWN_ARM:" + arm)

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
                raise ValueError(f"TRAJECTORY_REPLAY_MISMATCH:{arm}:{row['id']}:{key}")

    print(
        f"{arm:15s} {row['id']:24s} {result['status']:12s} "
        f"{len(result['records'])} records {len(result['model_calls'])} calls "
        f"{result['budget_tokens']} tokens",
        flush=True,
    )


def score_suite_v3(suite: Path, out: Path) -> dict[str, Any]:
    manifest = read_json(suite / "manifest.json")
    gold = read_json(suite / "labels.json")["records"]
    hr_path = suite / "human_review.json"
    hr = read_json(hr_path) if hr_path.is_file() else {}
    confirmed_ids = set(hr.get("confirmed_field_ids", []))

    arms_out: dict[str, Any] = {}
    for arm in ARMS:
        cases = [
            score_case_v3(
                row,
                [lbl for lbl in gold if lbl["document_id"] == row["id"]],
                read_json(out / arm / row["id"] / "result.json"),
                confirmed_ids,
            )
            for row in manifest["documents"]
        ]
        by_tier = {}
        for tier in ("short", "long"):
            tier_cases = [c for c in cases if c["length_tier"] == tier]
            if tier_cases:
                by_tier[tier] = _aggregate_cases(tier_cases)
        arms_out[arm] = {
            "totals": _aggregate_cases(cases),
            "by_length_tier": by_tier,
            "cases": cases,
        }

    base_t = arms_out["pipeline_base"]["totals"]
    rep_t = arms_out["pipeline_repair"]["totals"]
    agt_t = arms_out["agent"]["totals"]
    comparisons = {
        "targeted_repair_vs_base_pipeline": {
            "qualified_fields_delta": rep_t["correct_and_supported"]
            - base_t["correct_and_supported"],
            "correct_fields_delta": rep_t["correct_fields"] - base_t["correct_fields"],
            "calls_delta": rep_t["model_calls"] - base_t["model_calls"],
            "tokens_delta": rep_t["total_tokens"] - base_t["total_tokens"],
        },
        "agent_vs_repaired_pipeline": {
            "qualified_fields_delta": agt_t["correct_and_supported"]
            - rep_t["correct_and_supported"],
            "correct_fields_delta": agt_t["correct_fields"] - rep_t["correct_fields"],
            "calls_delta": agt_t["model_calls"] - rep_t["model_calls"],
            "tokens_delta": agt_t["total_tokens"] - rep_t["total_tokens"],
        },
    }
    return {
        "schema": "agent_ablation_results.v3",
        "scoring_version": SCORING_VERSION,
        "documents": len(manifest["documents"]),
        "annotation": hr.get("annotation_status", "agent_draft_pending_human_review"),
        "independent_human_reviewed_fields": len(confirmed_ids),
        "total_target_fields": sum(len(lbl["fields"]) for lbl in gold),
        "arms": arms_out,
        "paired_comparisons": comparisons,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "replay", "score"))
    parser.add_argument("--suite", type=Path, default=ROOT / "benchmarks/ag4b")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--base-url", default="https://dashscope.aliyuncs.com/compatible-mode/v1")
    parser.add_argument("--api-key-env", default="MODEL_API_KEY")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()

    suite = args.suite.resolve()
    validate_freeze_v3(suite, require_human_review=(args.mode == "run"))
    if args.mode != "score":
        if args.output.exists():
            parser.error("output must be a new directory")
        if args.mode == "replay" and args.archive is None:
            parser.error("replay requires --archive")
        args.output.mkdir(parents=True)
        manifest = read_json(suite / "manifest.json")
        protocol = read_json(suite / "protocol.json")
        exp_budget = protocol["experiment_budget"]
        transport = (
            SharedExperimentBudget(
                OpenAITransport(args.base_url, args.api_key_env),
                max_tokens=int(exp_budget["tokens"]),
                max_calls=int(exp_budget["calls"]),
            )
            if args.mode == "run"
            else None
        )
        jobs = [(row, arm) for row in manifest["documents"] for arm in ARMS]
        with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 4))) as pool:
            futures = [
                pool.submit(run_arm_case, row, arm, args.output, transport, args.archive)
                for row, arm in jobs
            ]
            for fut in futures:
                fut.result()

    report = score_suite_v3(suite, args.output)
    (args.output / "summary.json").write_bytes(canonical(report))
    print(
        json.dumps(
            {
                "arms": {arm: data["totals"] for arm, data in report["arms"].items()},
                "paired_comparisons": report["paired_comparisons"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
