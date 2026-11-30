"""Version 2 paired experiment; old v1 results are immutable. Labels only enter scoring."""

from __future__ import annotations

import argparse
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from quant_doc2db.agent.model import (
    AgentStop,
    ModelSession,
    OpenAITransport,
    Reply,
    canonical,
    object_hash,
)
from quant_doc2db.agent.runtime import ResearchAgent, run_agent
from quant_doc2db.agent.source import Document, digest
from quant_doc2db.contracts.agent import AgentAction, AgentTask, DraftRecord

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "benchmarks/agent-real-v2/regression"
ARMS = ("rules", "fixed", "agent")


def read(path: Path) -> Any:
    return json.loads(path.read_bytes())


def validate_freeze(base: Path) -> dict[str, Any]:
    freeze: dict[str, Any] = read(base / "freeze.json")
    for name, expected in freeze["files"].items():
        path = (ROOT / name).resolve()
        if not path.is_relative_to(ROOT) or digest(path.read_bytes()) != expected:
            raise ValueError("FROZEN_FILE_CHANGED:" + name)
    return freeze


class SharedBudget:
    """Reserve worst-case tokens across concurrent requests, then reconcile reported use."""

    def __init__(self, transport: OpenAITransport, max_tokens: int, max_calls: int) -> None:
        self.transport = transport
        self.limit, self.call_limit = max_tokens, max_calls
        self.tokens = self.calls = 0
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


def setup_fixed(
    path: Path, task: AgentTask, dest: Path, model: str, transport: Any, replay: Path | None
) -> ResearchAgent:
    doc = Document(path)
    dest.mkdir(parents=True, exist_ok=False)
    (dest / ("source" + doc.suffix)).write_bytes(doc.raw)
    (dest / "pages.json").write_bytes(canonical(doc.pages))
    manifest = {
        "task": task.model_dump(mode="json"),
        "source_sha256": doc.sha256,
        "pages_sha256": object_hash(doc.pages),
        "model": model,
        "vision_model": None,
        "parser": "agent_document.v1",
        "original_name": path.name,
    }
    if replay and read(replay / "run.json") != manifest:
        raise ValueError("FIXED_REPLAY_SOURCE_OR_CONFIG_CHANGED")
    (dest / "run.json").write_bytes(canonical(manifest))
    session = ModelSession(transport, dest, task, model=model, replay=replay)
    return ResearchAgent(doc, task, session)


def batches(doc: Document) -> list[tuple[int, ...]]:
    result: list[tuple[int, ...]] = []
    current: list[int] = []
    size = 0
    for n, page in enumerate(doc.pages, 1):
        if current and (len(current) == 3 or size + len(page) > 24000):
            result.append(tuple(current))
            current, size = [], 0
        current.append(n)
        size += len(page)
    if current:
        result.append(tuple(current))
    return result


def fixed_run(agent: ResearchAgent) -> dict[str, Any]:
    """Cover every original page once; extract each batch, review once, never repair."""
    actions = [AgentAction(tool="inspect_document", reason="Frozen fixed inspection")]
    actions.extend(
        AgentAction(tool="extract_records", pages=p, reason="Frozen sequential page coverage")
        for p in batches(agent.document)
    )
    actions.append(AgentAction(tool="verify_records", reason="One support review, no revision"))
    for action in actions:
        try:
            observation = agent.execute(action)
        except AgentStop as exc:
            agent.log(action.model_dump(mode="json"), {"error": str(exc)})
            break
        except (ValueError, TypeError, KeyError, OSError) as exc:
            observation = {"error": type(exc).__name__}
        agent.log(action.model_dump(mode="json"), observation)
    return result_view(agent, "fixed")


def result_view(agent: ResearchAgent, arm: str) -> dict[str, Any]:
    active = agent.active()
    return {
        "arm": arm,
        "records": [r.model_dump(mode="json") for r in active],
        "all_versions": [r.model_dump(mode="json") for r in agent.records.values()],
        "checks": [c.model_dump(mode="json") for c in agent.checks.values()],
        "steps": len(agent.history),
        "journal_sha256": agent.last_hash,
        "model_calls": agent.model.calls,
        "live_calls": agent.model.live_calls,
        "budget_tokens": agent.model.tokens,
        "status": "COMPLETED"
        if active
        and all(
            agent.checks.get(r.record_id) and agent.checks[r.record_id].status == "SUPPORTED"
            for r in active
        )
        else "NEEDS_REVIEW",
    }


def rules_run(agent: ResearchAgent) -> dict[str, Any]:
    """Small disclosed baseline: literal broker rating/target-price regex; abstain semantics."""
    doc = agent.document
    if agent.task.kind == "research":
        for page, text in enumerate(doc.pages, 1):
            if page != 1:
                continue
            inst = re.search(r"[\u4e00-\u9fff]{2,12}证券[（(]香港[）)]", text)
            subject = re.search(r"\n([^\n]{2,18})[（(]\d{4}\.HK[）)]", text)
            if not inst or not subject:
                continue
            drafts = []
            for kind, match in (
                (
                    "rating",
                    re.search(
                        r"(买入|增持|中性|减持|卖出|推荐)[（(](维持|首次|上调|下调)[）)]", text
                    ),
                ),
                ("target_price", re.search(r"目标价为\s*([\d.]+)(港元)", text)),
            ):
                if match is None:
                    continue
                fields: dict[str, Any] = {}
                pairs = [
                    ("subject", subject.group(1).strip(), subject.group(0)),
                    ("institution", inst.group(0), inst.group(0)),
                ]
                if kind == "rating":
                    pairs.append(("rating", match.group(1), match.group(0)))
                else:
                    pairs.extend(
                        (
                            ("price", match.group(1), match.group(0)),
                            ("currency", match.group(2), match.group(0)),
                        )
                    )
                for name, value, quote in pairs:
                    fields[name] = {
                        "value": value,
                        "page": page,
                        "quote": quote,
                        "start": text.index(quote),
                    }
                drafts.append(
                    DraftRecord.model_validate_json(
                        json.dumps({"record_type": kind, "fields": fields})
                    )
                )
            agent.add(tuple(drafts))
    agent.log({"tool": "frozen_literal_rules"}, {"created_ids": sorted(agent.records)})
    # Literal regex has no semantic reviewer. Do not manufacture SUPPORTED receipts.
    return result_view(agent, "rules")


def run_case(row: dict[str, Any], arm: str, out: Path, transport: Any, replay: Path | None) -> None:
    dest = out / arm / row["id"]
    source = ROOT / row["path"]
    if digest(source.read_bytes()) != row["sha256"]:
        raise ValueError("SOURCE_HASH_CHANGED")
    task = AgentTask.model_validate_json(json.dumps(row["task"]))
    prior = replay / arm / row["id"] if replay else None
    if arm == "agent":
        result = run_agent(
            source,
            task=task,
            output_dir=dest,
            model="qwen-plus",
            vision_model="qwen3-vl-plus",
            transport=transport,
            replay_from=prior,
        )
    else:
        agent = setup_fixed(source, task, dest, "qwen-plus", transport, prior)
        result = rules_run(agent) if arm == "rules" else fixed_run(agent)
        (dest / "result.json").write_bytes(canonical(result))
    if prior:
        expected = read(prior / "result.json")
        for key in (
            "records",
            "all_versions",
            "checks",
            "model_calls",
            "steps",
            "journal_sha256",
            "status",
        ):
            if result[key] != expected[key]:
                raise ValueError("TRAJECTORY_REPLAY_MISMATCH:" + arm + ":" + row["id"] + ":" + key)
    print(
        arm,
        row["id"],
        result["status"],
        len(result["records"]),
        "records",
        len(result["model_calls"]),
        "calls",
        flush=True,
    )


def normalized(text: str) -> str:
    return re.sub(r"[\s,，。；;:：()（）\"'“”]", "", text).casefold()


def field_matches(field: dict[str, Any] | None, spec: dict[str, Any], unit: str = "") -> bool:
    if not field or field.get("value") is None:
        return False
    if spec["normalized_numbers"]:
        raw = str(field["value"]).replace(",", "")
        scales = {
            "万元": "10000",
            "百万元": "1000000",
            "百万": "1000000",
            "百万港币": "1000000",
            "港币百万": "1000000",
            "人民币万元": "10000",
            "亿元": "100000000",
            "亿港元": "100000000",
            "百万港元": "1000000",
            "万股": "10000",
        }
        # Independent score of printed number+unit; runtime rejection is reported separately.
        if unit in scales:
            try:
                raw = str(Decimal(raw) * Decimal(scales[unit]))
            except InvalidOperation:
                return False
        try:
            return any(Decimal(raw) == Decimal(n) for n in spec["normalized_numbers"])
        except InvalidOperation:
            return False
    text = normalized(str(field["value"]))
    if any(normalized(term) in text for term in spec.get("forbidden", [])):
        return False
    return (
        text in {normalized(v) for v in spec["aliases"]}
        or bool(spec["all_groups"])
        and all(any(normalized(term) in text for term in group) for group in spec["all_groups"])
    )


def record_field_matches(record: dict[str, Any], name: str, spec: dict[str, Any]) -> bool:
    """Preregistered cross-field equivalence, not source-quote copying or posthoc rescue."""
    fields = record["fields"]
    if not field_matches(fields.get(name), spec, fields.get("unit", {}).get("value", "")):
        return False
    for group in spec.get("context_groups", []):
        context = " ".join(str(fields.get(k, {}).get("value") or "") for k in group["fields"])
        if not any(normalized(term) in normalized(context) for term in group["any"]):
            return False
    return True


def match_records(labels: list[dict[str, Any]], records: list[dict[str, Any]]) -> dict[int, int]:
    """Maximum-weight one-to-one assignment; no credit for duplicate predictions."""
    states: dict[int, tuple[int, dict[int, int]]] = {0: (0, {})}
    for r, record in enumerate(records):
        updated = dict(states)
        for mask, (score, assigned) in states.items():
            for g, label in enumerate(labels):
                if mask & (1 << g) or record["record_type"] != label["record_type"]:
                    continue
                if not all(
                    field_matches(record["fields"].get(k), label["fields"][k])
                    for k in label["identity_fields"]
                ):
                    continue
                weight = sum(record_field_matches(record, k, v) for k, v in label["fields"].items())
                new_mask = mask | (1 << g)
                if weight and score + weight > updated.get(new_mask, (-1, {}))[0]:
                    updated[new_mask] = (score + weight, {**assigned, g: r})
        states = updated
    return max(states.values(), key=lambda v: v[0])[1]


def score_case(
    row: dict[str, Any], labels: list[dict[str, Any]], result: dict[str, Any]
) -> dict[str, Any]:
    records = result["records"]
    assigned = match_records(labels, records)
    reverse = {r: g for g, r in assigned.items()}
    check = {c["record_id"]: c for c in result["checks"]}
    doc = Document(ROOT / row["path"])
    correct = evidence_correct = supported = supported_wrong = predicted = locatable = 0
    details = []
    target_keys = {label["record_type"]: set(label["fields"]) for label in labels}
    hits: set[str] = set()
    for r, record in enumerate(records):
        label = labels[reverse[r]] if r in reverse else None
        receipt = check.get(record["record_id"], {})
        eligible = receipt.get("status") == "SUPPORTED"
        for name, field in record["fields"].items():
            if name not in target_keys.get(record["record_type"], set()):
                continue
            predicted += 1
            good = bool(
                label
                and name in label["fields"]
                and record_field_matches(record, name, label["fields"][name])
            )
            correct += good
            span = field.get("evidence")
            readable = False
            if span:
                try:
                    readable = doc.page(span["physical_page"])[
                        span["char_start"] : span["char_end"]
                    ] == span["verbatim_quote"] and span["document_version_id"] == str(
                        doc.document_id
                    )
                except (KeyError, ValueError):
                    pass
            locatable += readable
            grounded = good and readable and not record["issues"]
            evidence_correct += grounded
            supported += eligible
            supported_wrong += eligible and not grounded
            if good and label:
                hits.add(label["id"] + ":" + name)
            details.append(
                {
                    "record_id": record["record_id"],
                    "target": label["id"] if label else None,
                    "field": name,
                    "value": field["value"],
                    "correct": good,
                    "locatable": readable,
                    "correct_and_grounded": grounded,
                    "supported": eligible,
                }
            )
    gold_count = sum(len(label["fields"]) for label in labels)
    calls = result["model_calls"]
    initial = [r for r in result["all_versions"] if r.get("replaces") is None]
    initial_assignment = match_records(labels, initial)
    initial_hits = {
        labels[g]["id"] + ":" + k
        for g, r in initial_assignment.items()
        for k, v in labels[g]["fields"].items()
        if record_field_matches(initial[r], k, v)
    }
    return {
        "document_id": row["id"],
        "kind": row["kind"],
        "targets": gold_count,
        "predicted_fields": predicted,
        "correct_fields": correct,
        "correct_and_grounded": evidence_correct,
        "locatable_fields": locatable,
        "supported_fields": supported,
        "supported_wrong_fields": supported_wrong,
        "status": result["status"],
        "model_calls": len(calls),
        "input_tokens": sum(c.get("input_tokens", 0) for c in calls),
        "output_tokens": sum(c.get("output_tokens", 0) for c in calls),
        "unknown_usage_calls": sum(not c.get("usage_reported", False) for c in calls),
        "repair_added": len(hits - initial_hits),
        "repair_lost": len(initial_hits - hits),
        "correct_target_ids": sorted(hits),
        "details": details,
    }


def score(out: Path) -> dict[str, Any]:
    manifest = read(BASE / "manifest.json")
    gold = read(BASE / "labels.json")["records"]
    arms = {}
    for arm in ARMS:
        cases = [
            score_case(
                row,
                [label for label in gold if label["document_id"] == row["id"]],
                read(out / arm / row["id"] / "result.json"),
            )
            for row in manifest["documents"]
        ]
        totals = {
            key: sum(c[key] for c in cases)
            for key in (
                "targets",
                "predicted_fields",
                "correct_fields",
                "correct_and_grounded",
                "locatable_fields",
                "supported_fields",
                "supported_wrong_fields",
                "model_calls",
                "input_tokens",
                "output_tokens",
                "unknown_usage_calls",
                "repair_added",
                "repair_lost",
            )
        }
        totals.update(
            {
                "field_recall": totals["correct_fields"] / totals["targets"],
                "field_precision": totals["correct_fields"] / totals["predicted_fields"]
                if totals["predicted_fields"]
                else None,
                "evidence_accuracy_proxy": totals["correct_and_grounded"]
                / totals["predicted_fields"]
                if totals["predicted_fields"]
                else None,
                "silent_bad_release_rate": totals["supported_wrong_fields"]
                / totals["supported_fields"]
                if totals["supported_fields"]
                else None,
                "review_target_lower_bound": max(
                    0,
                    totals["targets"]
                    - totals["supported_fields"]
                    + totals["supported_wrong_fields"],
                )
                / totals["targets"],
                "repair_net_gain": totals["repair_added"] - totals["repair_lost"],
                "invoice_usd": None,
                "vaf_per_usd": None,
                "completed_documents": sum(c["status"] == "COMPLETED" for c in cases),
            }
        )
        arms[arm] = {"totals": totals, "cases": cases}
    return {
        "schema": "agent_real_results.v2",
        "documents": len(manifest["documents"]),
        "annotation": "agent_source_silver",
        "independent_human_reviews": 0,
        "evaluation": manifest["evaluation"],
        "scoring_version": manifest["scoring_version"],
        "arms": arms,
    }


def main() -> None:
    global BASE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "replay", "score"))
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--api-key-env", default="DASHSCOPE_API_KEY")
    args = parser.parse_args()
    BASE = args.suite.resolve()
    validate_freeze(BASE)
    if args.mode != "score":
        if args.output.exists():
            parser.error("output must be a new directory")
        if args.mode == "replay" and args.archive is None:
            parser.error("replay requires archive")
        args.output.mkdir(parents=True)
        # No label file is read along this inference path.
        manifest = read(BASE / "manifest.json")
        transport = (
            SharedBudget(
                OpenAITransport(
                    "https://dashscope.aliyuncs.com/compatible-mode/v1", args.api_key_env
                ),
                2000000,
                240,
            )
            if args.mode == "run"
            else None
        )
        jobs = [(row, arm) for row in manifest["documents"] for arm in ARMS]
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(run_case, row, arm, args.output, transport, args.archive)
                for row, arm in jobs
            ]
            for future in futures:
                future.result()
    report = score(args.output)
    (args.output / "summary.json").write_bytes(canonical(report))
    print(
        json.dumps(
            {arm: data["totals"] for arm, data in report["arms"].items()},
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
