"""Deterministic sequential extraction pipeline with bounded targeted repair."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from quant_doc2db.agent.ledger import ResearchLedger
from quant_doc2db.agent.model import AgentStop, Transport
from quant_doc2db.agent.prompts import (
    PIPELINE_BATCH_MAX_CHARS,
    PIPELINE_BATCH_MAX_PAGES,
    PIPELINE_DEFAULT_REPAIR_ROUNDS,
)
from quant_doc2db.agent.runtime import ResearchAgent, prepare_agent_session
from quant_doc2db.agent.source import Document
from quant_doc2db.contracts.agent import AgentAction, AgentTask, ExtractionRecord


def page_batches(document: Document) -> list[tuple[int, ...]]:
    """Deterministic page batches bounded by page count and total characters."""
    batches: list[tuple[int, ...]] = []
    current: list[int] = []
    size = 0
    for page_num, text in enumerate(document.pages, 1):
        if current and (
            len(current) >= PIPELINE_BATCH_MAX_PAGES or size + len(text) > PIPELINE_BATCH_MAX_CHARS
        ):
            batches.append(tuple(current))
            current, size = [], 0
        current.append(page_num)
        size += len(text)
    if current:
        batches.append(tuple(current))
    return batches


def _record_pages(record: ExtractionRecord, total_pages: int) -> tuple[int, ...]:
    pages = sorted(
        {
            field.evidence.physical_page
            for field in record.fields.values()
            if field.evidence is not None and 1 <= field.evidence.physical_page <= total_pages
        }
    )
    if not pages:
        return (1,) if total_pages >= 1 else ()
    return tuple(pages[:6])


def _repairable_groups(agent: ResearchAgent) -> list[tuple[tuple[int, ...], tuple[str, ...]]]:
    """Group unresolved active records by minimal source pages, skipping value conflicts."""
    by_pages: dict[tuple[int, ...], list[str]] = {}
    total_pages = len(agent.document.pages)
    for record in agent.active():
        if any(i.startswith("CONFLICTING_DUPLICATE_CANDIDATE:") for i in record.issues):
            continue
        check = agent.checks.get(record.record_id)
        needs_repair = bool(record.issues) or (check is not None and check.status != "SUPPORTED")
        if not needs_repair:
            continue
        pages = _record_pages(record, total_pages)
        if pages:
            by_pages.setdefault(pages, []).append(record.record_id)
    return [(pages, tuple(ids[:32])) for pages, ids in by_pages.items()]


def execute_pipeline(
    agent: ResearchAgent, *, max_repair_rounds: int = PIPELINE_DEFAULT_REPAIR_ROUNDS
) -> dict[str, Any]:
    if max_repair_rounds < 0 or max_repair_rounds > 3:
        raise ValueError("INVALID_MAX_REPAIR_ROUNDS")

    stop = "PIPELINE_COMPLETED"

    def run_step(action: AgentAction) -> dict[str, Any] | None:
        nonlocal stop
        if len(agent.history) >= agent.task.max_steps:
            stop = "STEP_BUDGET_EXHAUSTED"
            return None
        try:
            obs = agent.execute(action)
            agent.log(action.model_dump(mode="json"), obs)
            return obs
        except AgentStop as exc:
            stop = str(exc)
            agent.log(action.model_dump(mode="json"), {"error": stop})
            return None
        except (ValueError, TypeError, KeyError, OSError) as exc:
            code = (
                str(exc)
                if isinstance(exc, ValueError) and str(exc).replace("_", "").isalnum()
                else type(exc).__name__
            )
            obs = {"error": code[:160]}
            agent.log(action.model_dump(mode="json"), obs)
            return obs

    # 1. Inspect document metadata deterministically.
    if (
        run_step(AgentAction(tool="inspect_document", reason="Pipeline document inspection"))
        is None
    ):
        return agent.finalize_run(stop)

    # 2. Extract across deterministic sequential page batches.
    for batch in page_batches(agent.document):
        obs = run_step(
            AgentAction(
                tool="extract_records",
                pages=batch,
                reason="Pipeline sequential page-batch extraction",
            )
        )
        if obs is None:
            return agent.finalize_run(stop)

    # 3. Verify all deterministically clean active records.
    verifiable = tuple(r.record_id for r in agent.active() if not r.issues)
    if verifiable:
        obs = run_step(
            AgentAction(
                tool="verify_records",
                record_ids=verifiable,
                reason="Pipeline initial support verification",
            )
        )
        if obs is None:
            return agent.finalize_run(stop)

    # 4. Bounded targeted repair on unresolved records (minimal affected pages only).
    for round_index in range(1, max_repair_rounds + 1):
        groups = _repairable_groups(agent)
        if not groups:
            break
        newly_clean: list[str] = []
        for pages, record_ids in groups:
            if len(agent.model.calls) + 2 > agent.task.max_model_calls:
                break
            obs = run_step(
                AgentAction(
                    tool="extract_records",
                    pages=pages,
                    record_ids=record_ids,
                    reason=f"Pipeline targeted repair round {round_index}",
                )
            )
            if obs is None:
                return agent.finalize_run(stop)
            for item in obs.get("created", []):
                if not item.get("issues"):
                    newly_clean.append(item["record_id"])
        active_ids = {r.record_id for r in agent.active()}
        to_verify = tuple(
            rid
            for rid in dict.fromkeys(newly_clean)
            if rid in active_ids and rid not in agent.checks
        )
        if to_verify:
            obs = run_step(
                AgentAction(
                    tool="verify_records",
                    record_ids=to_verify,
                    reason=f"Pipeline verification after targeted repair round {round_index}",
                )
            )
            if obs is None:
                return agent.finalize_run(stop)

    # 5. Authorized publication when all active records are current and SUPPORTED.
    active = agent.active()
    if (
        agent.task.allow_publish
        and agent.ledger is not None
        and active
        and all(
            not r.issues
            and r.record_id in agent.checks
            and agent.checks[r.record_id].status == "SUPPORTED"
            for r in active
        )
    ):
        obs = run_step(
            AgentAction(
                tool="publish_records",
                reason="Pipeline authorized publication of verified records",
            )
        )
        if obs is None:
            return agent.finalize_run(stop)

    return agent.finalize_run(stop)


def run_pipeline(
    path: Path,
    *,
    task: AgentTask,
    output_dir: Path,
    model: str,
    transport: Transport | None = None,
    vision_model: str | None = None,
    replay_from: Path | None = None,
    ledger: ResearchLedger | None = None,
    max_repair_rounds: int = PIPELINE_DEFAULT_REPAIR_ROUNDS,
    target_subjects: tuple[str, ...] = (),
) -> dict[str, Any]:
    if max_repair_rounds < 0 or max_repair_rounds > 3:
        raise ValueError("INVALID_MAX_REPAIR_ROUNDS")
    agent = prepare_agent_session(
        path,
        task=task,
        output_dir=output_dir,
        model=model,
        transport=transport,
        vision_model=vision_model,
        replay_from=replay_from,
        ledger=ledger,
        mode="pipeline",
        max_repair_rounds=max_repair_rounds,
        target_subjects=target_subjects,
    )
    return execute_pipeline(agent, max_repair_rounds=max_repair_rounds)
