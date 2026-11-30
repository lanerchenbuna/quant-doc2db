"""Three-arm experiments on hash-pinned original filings, with frozen external labels.

The anchor arm uses available structured facts. The paired extraction arms share exactly
one grounded extraction; only the third arm gates release and attempts bounded repair.
CN silver labels are reported separately from SEC automatic iXBRL gold.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from quant_doc2db.anchoring.filing_set import read_sec_filing
from quant_doc2db.anchoring.ixbrl import InlineXBRLAnchorAdapter
from quant_doc2db.anchoring.pdf_income import PdfIncomeAnchorExtractor
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    GeneralizedVerificationReport,
    StructuredAnchorSet,
)
from quant_doc2db.evaluation.model_audit import (
    CachedJSONBackend,
    CachedVisionBackend,
    digest,
    token_cost,
)
from quant_doc2db.evaluation.scoring import ArmCounts, ScoredOutput, score_output
from quant_doc2db.extraction.extractor import (
    CN_PROTOCOL,
    DEFAULT_SEGMENT_EXTRACTION_PROMPT,
    PDF_TOTAL_PROTOCOL,
    ExtractionEgressError,
    GroundedExtractor,
    OpenAICompatibleJSONBackend,
    pdf_segment_prompt,
)
from quant_doc2db.extraction.html_context import bind_html_conventions
from quant_doc2db.extraction.html_sections import (
    HtmlSegmentSectionExtractor,
    attach_repair_footnotes,
)
from quant_doc2db.extraction.identities import expand_member_reference
from quant_doc2db.extraction.issuer_schedule import guard_revenue_basis, verify_issuer_schedule
from quant_doc2db.extraction.member_guard import guard_segment_members
from quant_doc2db.extraction.segment_table import PdfSegmentNoteExtractor
from quant_doc2db.extraction.tagged_units import bind_tagged_units
from quant_doc2db.extraction.visual_judge import (
    OpenAICompatibleVisionBackend,
    VisualCropVerifier,
)
from quant_doc2db.repair.actions import RepairOption
from quant_doc2db.repair.engine import GeneralizedRepairEngine
from quant_doc2db.sdk import load_default_segment_ruleset
from quant_doc2db.validation.generalized_verifier import GeneralizedVerifier

ARMS = ("anchor_only", "extraction_without_gate_or_repair", "anchored_verified_repaired")
# Restrict this experiment to one metric. Profit/prose need their own complete gold denominators.
BENCHMARK_PROMPT = (
    DEFAULT_SEGMENT_EXTRACTION_PROMPT
    + """
This experiment evaluates ONLY reportable operating-segment REVENUE for TARGET_PERIOD.
Do not emit operating profit, expense, product-line/geographic cross-tab duplicates, or claims.
Use each reportable segment once. Include corporate/hedging/elimination reconciling revenue
where disclosed. Keep signs and all digits exactly as the source states; never infer a number.
For a vertical table, use the segment heading as member_label and bind a quote including
that heading and the revenue row. For a horizontal table, bind its header AND revenue row.
Choose the correct year column; some tables are chronological rather than reverse chronological.
"""
)


def _offline_sign_selection(
    bundle: DimensionalFactBundle,
    report: GeneralizedVerificationReport,
    options: tuple[RepairOption, ...],
) -> str | None:
    return next((o.key for o in options if o.action == "RESOLVE_DEDUCTION_SIGN"), None)


def source_path(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("BENCHMARK_PATH_ESCAPES_PROJECT")
    return path


def load_corpus(
    root: Path, market: str, corpus_dir: Path | None = None
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    directory = corpus_dir or root / "benchmarks/v2"
    path = directory / "manifest.json"
    data = path.read_bytes()
    corpus = json.loads(data)
    if corpus["schema_version"] != "benchmark_corpus.v2":
        raise ValueError("UNSUPPORTED_BENCHMARK_CORPUS")
    entries = corpus["documents"]
    corpus_hash = hashlib.sha256(data).hexdigest()
    corrections_path = directory / "label_corrections.json"
    if corrections_path.exists():
        correction_bytes = corrections_path.read_bytes()
        corrections = json.loads(correction_bytes)
        if corrections["schema_version"] != "benchmark_label_corrections.v1":
            raise ValueError("UNSUPPORTED_LABEL_CORRECTION_SCHEMA")
        if corrections["base_manifest_sha256"] != corpus_hash:
            raise ValueError("LABEL_CORRECTION_BASELINE_MISMATCH")
        by_id = {e["document_id"]: e for e in entries}
        for correction in corrections["documents"]:
            entry = by_id[correction["document_id"]]
            if entry["source_sha256"] != correction["source_sha256"]:
                raise ValueError("LABEL_CORRECTION_SOURCE_MISMATCH")
            gold_by_id = {g["field_id"]: g for g in entry["gold"]}
            for field in correction["fields"]:
                gold = gold_by_id[field["field_id"]]
                if gold["aliases"] != field["old_aliases"]:
                    raise ValueError("LABEL_CORRECTION_IDENTITY_MISMATCH")
                gold["aliases"] = field["aliases"]
                gold["evidence_row_marker"] = field["evidence_row_marker"]
                gold["header_span"] = field["header_span"]
            entry["label_quality"] = "agent_visual_checked_silver_not_human_gold"
        corpus_hash = digest(
            {"manifest": corpus_hash, "corrections": hashlib.sha256(correction_bytes).hexdigest()}
        )
        corpus["cn_labels"] = corrections["review_method"]
    ids = [e["document_id"] for e in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("DUPLICATE_BENCHMARK_DOCUMENT")
    selected = [
        e
        for e in entries
        if market in {"all", "auto"}
        or (market == "us" and e["market"] == "US_SEC_10K")
        or (market == "cn" and e["market"] == "CN_A_SHARE_PDF")
    ]
    if not selected:
        raise ValueError("EMPTY_BENCHMARK_CORPUS")
    for entry in selected:
        field_ids = [g["field_id"] for g in entry["gold"]]
        if not field_ids or len(field_ids) != len(set(field_ids)):
            raise ValueError("INVALID_GOLD_FIELD_IDENTITIES")
        path = source_path(root, entry["source_path"])
        if (
            path.is_file()
            and hashlib.sha256(path.read_bytes()).hexdigest() != entry["source_sha256"]
        ):
            raise ValueError("BENCHMARK_SOURCE_HASH_MISMATCH")
    return selected, corpus_hash, corpus


def _empty_score(entry: dict[str, Any]) -> ScoredOutput:
    return ScoredOutput(
        frozenset(), frozenset(), frozenset(g["field_id"] for g in entry["gold"]), 0, 0, 0, 0
    )


def _anchors(entry: dict[str, Any], path: Path) -> StructuredAnchorSet:
    uid = uuid5(NAMESPACE_URL, f"benchmark:{entry['source_sha256']}")
    if entry["market"] == "US_SEC_10K":
        return InlineXBRLAnchorAdapter.parse_file(
            path, document_version_id=uid, issuer_id=entry["issuer_id"]
        )
    return PdfIncomeAnchorExtractor.extract_from_pdf(
        path,
        document_version_id=uid,
        issuer_id=entry["issuer_id"],
        period_end=date.fromisoformat(entry["period_end"]),
    )


def run_three_arm_benchmark(
    *,
    project_root: Path,
    market: Literal["auto", "all", "us", "cn"] = "all",
    provider: Literal["untagged_table", "openai"] = "untagged_table",
    base_url: str | None = None,
    model_name: str | None = None,
    vision_model_name: str | None = None,
    api_key_env: str | None = None,
    data_egress_policy: Literal["external_allowed", "local_only"] = "external_allowed",
    input_rate: Decimal | None = None,
    output_rate: Decimal | None = None,
    vision_input_rate: Decimal | None = None,
    vision_output_rate: Decimal | None = None,
    pricing_source: str | None = None,
    max_filings: int | None = None,
    cache_dir: Path | None = None,
    checkpoint: Path | None = None,
    replay_only: bool = False,
    document_ids: list[str] | None = None,
    corpus_dir: Path | None = None,
    include_final_receipt: bool = False,
) -> dict[str, Any]:
    if provider == "openai" and not (base_url and model_name):
        raise ValueError("MODEL_AND_ENDPOINT_REQUIRED")
    if not replay_only and api_key_env and not os.environ.get(api_key_env, "").strip():
        raise ExtractionEgressError("MISSING_MODEL_API_KEY_ENV")
    rates = (input_rate, output_rate, vision_input_rate, vision_output_rate)
    if any(r is not None and (not r.is_finite() or r < 0) for r in rates):
        raise ValueError("INVALID_TOKEN_PRICE")
    if max_filings is not None and max_filings < 1:
        raise ValueError("INVALID_MAX_FILINGS")
    corpus, corpus_hash, metadata = load_corpus(project_root, market, corpus_dir)
    total_selected = len(corpus)
    if document_ids:
        if set(document_ids) - {e["document_id"] for e in corpus}:
            raise ValueError("UNKNOWN_BENCHMARK_DOCUMENT")
        corpus = [e for e in corpus if e["document_id"] in document_ids]
    if max_filings:
        corpus = corpus[:max_filings]
    verifier = GeneralizedVerifier(load_default_segment_ruleset())
    accum = {arm: ArmCounts() for arm in ARMS}
    by_market = {m: {arm: ArmCounts() for arm in ARMS} for m in {e["market"] for e in corpus}}
    cache_dir = cache_dir or project_root / "artifacts/benchmark-cache"
    rows: list[dict[str, Any]] = []
    fixed = introduced = 0
    started = datetime.now(UTC).isoformat()
    t0 = time.monotonic()
    for entry in corpus:
        empty = _empty_score(entry)
        scores = [empty, empty, empty]
        releases = [False, False, False]
        routed = [False, False, False]
        costs: list[Decimal | None] = [Decimal("0"), Decimal("0"), Decimal("0")]
        audits: list[dict[str, Any]] = []
        vision_audits: list[dict[str, Any]] = []
        row: dict[str, Any] = {
            "document_id": entry["document_id"],
            "market": entry["market"],
            "label_quality": entry["label_quality"],
            "source_sha256": entry["source_sha256"],
            "required_fields": len(entry["gold"]),
            "error": None,
            "initial_gate": None,
            "final_gate": None,
            "repair_attempts": 0,
        }
        text_backend: CachedJSONBackend | None = None
        vision_backend: CachedVisionBackend | None = None
        try:
            path = source_path(project_root, entry["source_path"])
            text = ""
            if entry["market"] == "US_SEC_10K":
                uid = uuid5(NAMESPACE_URL, f"benchmark:{entry['source_sha256']}")
                full_anchors, text, exhibit = read_sec_filing(
                    path, path.read_text(), uid, entry["issuer_id"]
                )
                if exhibit:
                    row["incorporated_exhibit"] = exhibit
            else:
                full_anchors = _anchors(entry, path)
            entity_anchors = full_anchors.model_copy(
                update={"facts": tuple(f for f in full_anchors.facts if not f.dimensions)}
            )
            uid = full_anchors.document_version_id
            period_end = date.fromisoformat(entry["period_end"])
            if entry["market"] == "US_SEC_10K":
                a1_bundle, a1_sections = InlineXBRLAnchorAdapter.build_segment_bundle_from_anchors(
                    full_anchors,
                    xhtml_text=text,
                    period_end=period_end,
                )
                a1_report = verifier.verify(
                    a1_bundle, anchors=full_anchors, section_texts=a1_sections
                )
                scores[0] = score_output(entry, a1_bundle, a1_report)
                releases[0] = a1_report.overall_status == "PASS"
                routed[0] = True
                sections = (
                    {(1, "sec_single_segment"): a1_sections[(1, "sec_single_segment")]}
                    if (1, "sec_single_segment") in a1_sections
                    else HtmlSegmentSectionExtractor.extract_clean_sections(
                        text, target_year=period_end.year
                    )
                )
                default_unit = None
                initial: DimensionalFactBundle | None = None
                if provider == "untagged_table":
                    initial, sections = HtmlSegmentSectionExtractor.extract_untagged_table_bundle(
                        text,
                        document_version_id=uid,
                        issuer_id=entry["issuer_id"],
                        period_start=date.fromisoformat(entry["period_start"]),
                        period_end=period_end,
                        currency=entry["currency"],
                        naive_sign_mode=False,
                    )
            else:
                initial, sections = PdfSegmentNoteExtractor.extract_from_pdf(
                    path,
                    document_version_id=uid,
                    issuer_id=entry["issuer_id"],
                    period_end=period_end,
                    naive_sign_mode=False,
                )
                default_unit = initial.raw_unit
            routed[1] = routed[2] = bool(sections)
            row["sections_sha256"] = digest(
                [[pg, sec, txt] for (pg, sec), txt in sorted(sections.items())]
            )
            if provider == "openai":
                assert base_url is not None and model_name is not None
                text_backend = CachedJSONBackend(
                    OpenAICompatibleJSONBackend(
                        endpoint_url=base_url,
                        model_name=model_name,
                        api_key_env=api_key_env,
                        data_egress_policy=data_egress_policy,
                        timeout_seconds=240
                        if any(s.startswith("pdf_segment_grid_") for _, s in sections)
                        else 120,
                        max_tokens=12000
                        if any(s.startswith("pdf_segment_grid_") for _, s in sections)
                        else 6000,
                        enable_thinking=False if model_name.startswith("qwen") else None,
                    ),
                    cache_dir,
                    replay_only=replay_only,
                )
                initial, _ = GroundedExtractor(
                    text_backend,
                    extraction_passes=1,
                    prompt_template=(
                        pdf_segment_prompt(sections)
                        if entry["market"] == "CN_A_SHARE_PDF"
                        else BENCHMARK_PROMPT
                    ),
                ).extract_segment_bundle(
                    document_version_id=uid,
                    issuer_id=entry["issuer_id"],
                    period_start=date.fromisoformat(entry["period_start"]),
                    period_end=period_end,
                    currency=entry["currency"],
                    section_texts=sections,
                    default_raw_unit=default_unit,
                )
                audits = text_backend.audits
                costs[1] = costs[2] = token_cost(audits, input_rate, output_rate)
            assert initial is not None
            if entry["market"] == "US_SEC_10K":
                initial, sections = bind_html_conventions(initial, sections, text)
                if (1, "sec_filing_conventions") in sections:
                    row["convention_evidence"] = [
                        {
                            "item_id": o.item_id,
                            "member_label": o.member_label,
                            "raw_value": o.raw_value,
                            "raw_unit": initial.raw_unit,
                            "spans": [s.model_dump(mode="json") for s in o.span_evidence],
                        }
                        for o in initial.observations
                        if any(s.section_id == "sec_filing_conventions" for s in o.span_evidence)
                    ]
                member_reference = (
                    expand_member_reference(a1_bundle, text)
                    if metadata.get("identity_protocol") == "source_table_captions_v1"
                    else a1_bundle
                )
                initial = guard_segment_members(initial, member_reference)
                initial = guard_revenue_basis(initial, sections)
            geometry_ir = None
            if entry["market"] == "CN_A_SHARE_PDF":
                from quant_doc2db.extraction.pdf_columns import bind_pdf_columns

                initial, geometry_ir = bind_pdf_columns(initial, path, sections)
                ir_data = geometry_ir.model_dump(mode="json")
                ir_path = cache_dir.parent / "benchmark-geometry" / f"{entry['source_sha256']}.json"
                ir_path.parent.mkdir(parents=True, exist_ok=True)
                ir_path.write_text(json.dumps(ir_data, ensure_ascii=False, indent=2) + "\n")
                row["geometry"] = {
                    "ir_sha256": digest(ir_data),
                    "source_sha256": geometry_ir.source_bytes_sha256,
                    "bindings": [
                        {
                            "item_id": o.item_id,
                            "member_label": o.member_label,
                            "cells": [c.model_dump(mode="json") for c in o.cell_evidence],
                            "spans": [s.model_dump(mode="json") for s in o.span_evidence],
                        }
                        for o in initial.observations
                    ],
                }
            first = verifier.verify(
                initial, anchors=entity_anchors, section_texts=sections, ir=geometry_ir
            )
            scores[1] = score_output(entry, initial, first)
            scores[2] = scores[1]
            releases[1] = scores[1].predicted > 0  # shared grounding, no release gate
            final, final_report = initial, first
            row["initial_gate"] = first.overall_status
            row["final_gate"] = first.overall_status
            row["initial_reason_codes"] = list(first.reason_codes)
            row["initial_failed_rules"] = [
                c.model_dump(mode="json") for c in first.rule_checks if c.state == "FAIL"
            ]
            if first.overall_status != "PASS" and entry["market"] == "US_SEC_10K":
                candidate, enriched = bind_tagged_units(initial, sections, text, full_anchors)
                if candidate is not initial:
                    final, sections = candidate, enriched
                    final_report = verifier.verify(
                        final, anchors=entity_anchors, section_texts=sections
                    )
                    row["display_unit_binding"] = {
                        "base_version": str(initial.bundle_version_id),
                        "candidate_version": str(final.bundle_version_id),
                        "raw_unit": final.raw_unit,
                        "after_gate": final_report.overall_status,
                        "proof": {
                            o.item_id: [
                                s.model_dump(mode="json")
                                for s in o.span_evidence
                                if s.section_id == "ixbrl_filing"
                            ]
                            for o in final.observations
                        },
                    }
            if final_report.overall_status != "PASS":
                if entry["market"] == "US_SEC_10K":
                    sections = attach_repair_footnotes(text, sections, final)
                if provider == "openai" and vision_model_name:
                    assert base_url is not None
                    vision_backend = CachedVisionBackend(
                        OpenAICompatibleVisionBackend(
                            endpoint_url=base_url,
                            model_name=vision_model_name,
                            api_key_env=api_key_env,
                            data_egress_policy=data_egress_policy,
                            timeout_seconds=120,
                        ),
                        cache_dir,
                        replay_only=replay_only,
                    )
                    judge = VisualCropVerifier(vision_backend)
                repaired = GeneralizedRepairEngine(verifier, max_attempts=4).run(
                    final,
                    ir=geometry_ir,
                    anchors=entity_anchors,
                    section_texts=sections,
                    member_reference=member_reference if entry["market"] == "US_SEC_10K" else None,
                    selector=partial(
                        judge.select_action,
                        section_texts=sections,
                        pdf_path=path if geometry_ir else None,
                        ir=geometry_ir,
                    )
                    if vision_backend
                    else _offline_sign_selection,
                )
                final, final_report = repaired.final_bundle, repaired.final_report
                row["repair_attempts"] = repaired.attempts_used
                row["repair_trace"] = list(repaired.audit)
                row["repair_stop"] = repaired.stop_reason
            if entry["market"] == "US_SEC_10K" and provider == "openai":
                final, final_report, schedule = verify_issuer_schedule(
                    final, final_report, sections, text, full_anchors, verifier
                )
                if schedule:
                    row["schedule_repair"] = schedule
            scores[2] = score_output(entry, final, final_report)
            releases[2] = final_report.overall_status == "PASS"
            row["final_gate"] = final_report.overall_status
            row["reason_codes"] = list(final_report.reason_codes)
            row["final_observations"] = [
                n.model_dump(mode="json")
                for n in final_report.normalized_items
                if n.metric_id == "revenue"
                or (geometry_ir and geometry_ir.parser_name == "segment_ruled_grid")
            ]
            if include_final_receipt:
                row["verified_payload"] = {
                    "bundle": final.model_dump(mode="json"),
                    "report": final_report.model_dump(mode="json"),
                    "anchors": entity_anchors.model_dump(mode="json"),
                }
            newly_correct = sorted(scores[2].correct - scores[1].correct)
            lost_correct = sorted(scores[1].correct - scores[2].correct)
            fixed += len(newly_correct)
            introduced += len(lost_correct)
            row["repaired_field_ids"] = newly_correct
            row["regressed_field_ids"] = lost_correct
        except (OSError, ValueError, KeyError, TypeError, AssertionError) as exc:
            # Never drop failed filings from any denominator, or leak HTTP bodies/secrets.
            row["error"] = getattr(exc, "reason_code", type(exc).__name__)
            if str(exc) in {"MODEL_REPLAY_CACHE_MISSING", "VISION_REPLAY_CACHE_MISSING"}:
                row["error"] = str(exc)
            if text_backend:
                audits = text_backend.audits
                costs[1] = costs[2] = (
                    token_cost(audits, input_rate, output_rate) if audits else None
                )
        if vision_backend:
            vision_audits = vision_backend.audits
            vcost = token_cost(vision_audits, vision_input_rate, vision_output_rate)
            costs[2] = costs[1] + vcost if costs[1] is not None and vcost is not None else None
        for i, arm in enumerate(ARMS):
            for target in (accum[arm], by_market[entry["market"]][arm]):
                target.add(
                    scores[i],
                    required=len(entry["gold"]),
                    routed=routed[i],
                    release=releases[i],
                    cost=costs[i],
                )
        row["scores"] = {
            arm: {
                **{
                    k: sorted(v) if isinstance(v, frozenset) else v
                    for k, v in asdict(scores[i]).items()
                },
                "released": releases[i],
                "api_cost_usd": str(costs[i]) if costs[i] is not None else None,
            }
            for i, arm in enumerate(ARMS)
        }
        row["extraction_calls"] = audits
        row["repair_calls"] = vision_audits
        rows.append(row)
        if checkpoint:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            checkpoint.write_text(
                json.dumps(
                    {"corpus_sha256": corpus_hash, "filings": rows}, ensure_ascii=False, indent=2
                )
                + "\n"
            )
    code_dir = Path(__file__).resolve().parents[1]
    code_hash = digest(
        {
            str(p.relative_to(code_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(code_dir.rglob("*.py"))
        }
    )
    calls = [a for r in rows for a in r["extraction_calls"] + r["repair_calls"]]
    acceptance = {
        "all_selected_documents_evaluated": len(corpus) == total_selected,
        "no_execution_errors": all(r["error"] is None for r in rows),
        "at_least_20_sec_filings": sum(e["market"] == "US_SEC_10K" for e in corpus) >= 20,
        "nonempty_zero_bad_release": accum[ARMS[2]].released > 0
        and accum[ARMS[2]].released_bad == 0,
        "positive_repair_net_gain": fixed > introduced,
        "live_model_responses_available": bool(calls) and provider == "openai",
        "image_repair_exercised": any(a["used_image_crop"] for a in calls),
        "known_api_cost": accum[ARMS[2]].cost_known,
        "independent_cn_labels": bool([e for e in corpus if e["market"] == "CN_A_SHARE_PDF"])
        and all(
            e["label_quality"] == "independent_gold"
            for e in corpus
            if e["market"] == "CN_A_SHARE_PDF"
        ),
        "heldout_corpus": metadata.get("evaluation_partition") == "heldout",
    }
    us = by_market.get("US_SEC_10K", {}).get(ARMS[2], ArmCounts())
    cn = by_market.get("CN_A_SHARE_PDF", {}).get(ARMS[2], ArmCounts())
    w53a = {
        "all_30_originals_without_errors": len(rows) == 30
        and all(r["error"] is None for r in rows),
        "sec_recall_at_least_82_percent": us.gold == 75
        and Decimal(us.correct) / Decimal(us.gold) >= Decimal("0.82"),
        "sec_at_least_14_documents_released": us.released_documents >= 14,
        "zero_bad_release": accum[ARMS[2]].released > 0 and accum[ARMS[2]].released_bad == 0,
        "cn_silver_recall_at_least_75_percent": cn.gold == 37
        and Decimal(cn.correct) / Decimal(cn.gold) >= Decimal("0.75"),
    }
    transitions = sum(
        r["initial_gate"] in {"QUARANTINED", "NEEDS_REVIEW"}
        and r["final_gate"] == "PASS"
        and r["error"] is None
        for r in rows
    )
    w53b = {
        "all_30_originals_without_errors": w53a["all_30_originals_without_errors"],
        "net_gain_at_least_6": fixed - introduced >= 6,
        "zero_correct_fields_lost": introduced == 0,
        "at_least_3_repaired_passes": transitions >= 3,
        "zero_bad_release": w53a["zero_bad_release"],
        "applied_pdf_image_repair": any(
            r["market"] == "CN_A_SHARE_PDF"
            and any(a["used_image_crop"] for a in r["repair_calls"])
            and any(a["outcome"] == "applied" for a in r.get("repair_trace", []))
            for r in rows
        ),
    }
    return {
        "schema_version": "benchmark_ablation_report.v2",
        "started_at": started,
        "elapsed_seconds": str(round(time.monotonic() - t0, 3)),
        "corpus_sha256": corpus_hash,
        "code_sha256": code_hash,
        "prompt_sha256": digest(
            {
                "us": BENCHMARK_PROMPT,
                "cn": DEFAULT_SEGMENT_EXTRACTION_PROMPT + CN_PROTOCOL,
                "pdf_total": PDF_TOTAL_PROTOCOL,
            }
        ),
        "rules_sha256": hashlib.sha256(
            Path(__file__)
            .resolve()
            .parents[1]
            .joinpath("resources/segment_reconciliation_v3_0_2.yaml")
            .read_bytes()
        ).hexdigest(),
        "provider": provider,
        "replay_only": replay_only,
        "model": model_name,
        "vision_model": vision_model_name,
        "pricing": {
            "currency": "USD",
            "basis": "reported tokens times supplied list prices; not invoice",
            "source": pricing_source,
            "per_million": [str(r) if r is not None else None for r in rates],
        },
        "corpus": {
            "filings": len(corpus),
            "selected_filings": total_selected,
            "requested_document_ids": document_ids,
            "selection": metadata.get(
                "selection", metadata.get("evaluation_partition", "unspecified")
            ),
            "cn_labels": metadata.get("cn_labels", sorted({e["label_quality"] for e in corpus})),
        },
        "completed_without_errors": all(r["error"] is None for r in rows),
        "live_calls": sum(not a["cached"] for a in calls),
        "cached_calls": sum(a["cached"] for a in calls),
        "image_crop_calls": sum(a["used_image_crop"] for a in calls),
        "arms": {arm: a.report() for arm, a in accum.items()},
        "by_market": {
            m: {arm: a.report() for arm, a in arms.items()} for m, arms in by_market.items()
        },
        "repair_ablation": {
            "fields_corrected": fixed,
            "correct_fields_lost": introduced,
            "net_gain": fixed - introduced,
        },
        "acceptance": acceptance,
        "w53b_acceptance": w53b,
        "w53b_achieved": all(w53b.values()),
        "repaired_pass_documents": transitions,
        "w53a_acceptance": w53a,
        "w53a_achieved": all(w53a.values()),
        "m3_achieved": all(acceptance.values()),
        "filings": rows,
    }


def render_benchmark_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# Three-arm benchmark run",
        "",
        f"Corpus: {summary['corpus']['filings']} original filings. "
        f"Provider: `{summary['provider']}`.",
        f"Model: `{summary['model']}`; judge: `{summary['vision_model']}`.",
        f"Corpus SHA-256: `{summary['corpus_sha256']}`.",
        "",
        "SEC labels: automatic iXBRL. CN labels: visually checked silver, not human gold.",
        "`N/A` means undefined or unknown, including VAF/$ when API cost is zero.",
        "",
    ]
    for market, arms in summary["by_market"].items():
        lines += [
            f"## {market}",
            "",
            "| Metric | Anchors | Extraction | Gate + repair |",
            "|---|---:|---:|---:|",
        ]
        for metric in (
            "gold_fields",
            "correct_fields",
            "predictions",
            "field_recall",
            "output_precision",
            "evidence_accuracy",
            "source_readback_rate",
            "silent_bad_release_rate",
            "human_review_rate",
            "auto_released_bad_facts",
            "auto_released_documents",
            "verified_auditable_released_facts",
            "total_api_cost_usd",
            "cost_per_filing_usd",
            "verified_auditable_facts_per_dollar",
        ):
            cells = [str(arms[a][metric]) if arms[a][metric] is not None else "N/A" for a in ARMS]
            lines.append(f"| `{metric}` | " + " | ".join(cells) + " |")
        lines.append("")
    lines += [
        f"Repair net gain: `{summary['repair_ablation']['net_gain']}`.",
        f"Completed without execution errors: `{summary['completed_without_errors']}`.",
        f"Live calls: {summary['live_calls']}; cached calls: {summary['cached_calls']}; "
        f"image crop calls: {summary['image_crop_calls']}.",
        "",
        "## Per-filing results",
        "",
        "| Filing | Gold | Initial | Final | Correct | Bad | Error |",
        "|---|---:|---|---|---:|---:|---|",
    ]
    for row in summary["filings"]:
        s = row["scores"][ARMS[2]]
        lines.append(
            f"| {row['document_id']} | {row['required_fields']} | {row['initial_gate']} | "
            f"{row['final_gate']} | {len(s['correct'])} | {s['bad']} | {row['error'] or ''} |"
        )
    return "\n".join(lines) + "\n"
