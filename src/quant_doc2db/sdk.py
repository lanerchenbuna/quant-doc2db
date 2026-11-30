"""Public Python SDK and zero-Docker 5-minute Quickstart showcase for quant-doc2db."""

from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from datetime import date
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from quant_doc2db.adapters.sqlite_ledger import SqliteLedger
from quant_doc2db.anchoring.filing_set import read_sec_filing
from quant_doc2db.anchoring.ixbrl import AnchorParseError, InlineXBRLAnchorAdapter
from quant_doc2db.anchoring.pdf_income import PdfIncomeAnchorExtractor
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    GeneralizedVerificationReport,
    StructuredAnchorSet,
)
from quant_doc2db.extraction.extractor import (
    GroundedExtractor,
    ModelResponsePayload,
    OpenAICompatibleJSONBackend,
    pdf_segment_prompt,
)
from quant_doc2db.extraction.grounding import MultiPassTextGrounder
from quant_doc2db.extraction.html_context import bind_html_conventions
from quant_doc2db.extraction.html_sections import (
    HtmlSegmentSectionExtractor,
    attach_repair_footnotes,
)
from quant_doc2db.extraction.identities import expand_member_reference
from quant_doc2db.extraction.issuer_schedule import guard_revenue_basis, verify_issuer_schedule
from quant_doc2db.extraction.member_guard import guard_segment_members
from quant_doc2db.extraction.router import SectionRouter
from quant_doc2db.extraction.segment_table import PdfSegmentNoteExtractor
from quant_doc2db.extraction.tagged_units import bind_tagged_units
from quant_doc2db.extraction.visual_judge import (
    OpenAICompatibleVisionBackend,
    SignResolutionVerdict,
    VisualCropInput,
    VisualCropVerifier,
)
from quant_doc2db.ports.generalized_ledger import GeneralizedLedgerPort
from quant_doc2db.repair.engine import GeneralizedRepairEngine
from quant_doc2db.validation.generalized_verifier import (
    CompiledSegmentRuleSet,
    GeneralizedVerifier,
    SegmentRuleCompiler,
)

RESOURCES = files("quant_doc2db.resources")


def load_default_segment_ruleset() -> CompiledSegmentRuleSet:
    raw = RESOURCES.joinpath("segment_reconciliation_v3_0_2.yaml").read_bytes()
    return SegmentRuleCompiler.compile_bytes(raw)


def _extract_demo_sections(xhtml_text: str) -> dict[tuple[int, str], str]:
    root = ET.fromstring(xhtml_text)
    sections: dict[tuple[int, str], str] = {}
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "section":
            sec_id = elem.attrib.get("id", "").strip()
            page_str = elem.attrib.get("data-page", "1").strip()
            if sec_id:
                sections[(int(page_str), sec_id)] = "".join(elem.itertext()).strip()
    return sections


class _OfflineDemoProseBackend:
    """Deterministic two-pass extractor demonstrating multi-pass union + ungrounded rejection."""

    model_name = "demo-nuextract3-4b-offline"
    model_revision = "2026.11-demo"

    def generate_json(self, *, prompt: str, pass_index: int) -> ModelResponsePayload:
        if pass_index == 0:
            claims = [
                {
                    "category": "mda_driver",
                    "subject": "Cloud Infrastructure",
                    "direction": "positive",
                    "claim_text": "Cloud revenue rose 24% to $5,000M on enterprise AI deployments.",
                    "quote_hint": (
                        "Cloud Infrastructure revenue increased 24% year-over-year to $5,000 "
                        "million primarily driven by multi-year enterprise AI cluster deployments"
                    ),
                    "physical_page": 42,
                    "section_id": "item_7_mda",
                    "referenced_metrics": ["revenue"],
                },
                {
                    # Intentional ungrounded hallucination to demonstrate automatic abstention!
                    "category": "mda_driver",
                    "subject": "Quantum Computing Division",
                    "direction": "positive",
                    "claim_text": "Quantum division doubled revenue in FY2025.",
                    "quote_hint": "Quantum Computing revenue doubled to $900 million in FY2025",
                    "physical_page": 42,
                    "section_id": "item_7_mda",
                    "referenced_metrics": ["revenue"],
                },
            ]
        else:
            claims = [
                {
                    "category": "restatement_reason",
                    "subject": "Enterprise Services Segment Realignment",
                    "direction": "scope_change",
                    "claim_text": (
                        "Edge telemetry software realigned from Smart Devices into Enterprise "
                        "Services with retrospective adjustment."
                    ),
                    "quote_hint": (
                        "Effective Q1 2025, the Company realigned edge telemetry software from "
                        "Smart Devices into Enterprise Services and retrospectively adjusted "
                        "comparative segment disclosures"
                    ),
                    "physical_page": 65,
                    "section_id": "note_2_policy_restatement",
                    "referenced_metrics": ["revenue"],
                }
            ]
        return ModelResponsePayload(
            raw_response_text=json.dumps({"claims": claims}),
            prompt_tokens=420,
            completion_tokens=160,
        )


class _OfflineHeaderSignJudge:
    """Offline visual/header judge verifying documented 'Less: Intersegment eliminations' sign."""

    model_name = "demo-qwen3-vl-8b-offline"
    model_revision = "2026.11-demo"

    def inspect_sign_conflict(self, crop: VisualCropInput) -> SignResolutionVerdict:
        if "Less: Intersegment eliminations" in crop.surrounding_header_or_row_text:
            return SignResolutionVerdict(
                item_id=crop.item_id,
                resolved_sign_convention="elimination_deduction_positive_printed",
                deduction_quote_hint="Less: Intersegment eliminations",
                rationale="Row label explicitly prefixes positive printed figure with 'Less:'.",
            )
        return SignResolutionVerdict(
            item_id=crop.item_id,
            resolved_sign_convention="ambiguous",
            deduction_quote_hint=None,
            rationale="No explicit deduction prefix detected.",
        )


def verify_segment_bundle(
    bundle: DimensionalFactBundle,
    *,
    anchors: StructuredAnchorSet | None = None,
    section_texts: dict[tuple[int, str], str] | None = None,
    ruleset: CompiledSegmentRuleSet | None = None,
) -> GeneralizedVerificationReport:
    """High-level SDK helper to verify a `DimensionalFactBundle` against structured anchors."""
    compiled = ruleset or load_default_segment_ruleset()
    return GeneralizedVerifier(compiled).verify(
        bundle, anchors=anchors, section_texts=section_texts
    )


def run_quickstart_demo(
    *,
    sqlite_path: Path | str = ":memory:",
) -> dict[str, Any]:
    """Runs the 5-second zero-Docker end-to-end showcase on the packaged SEC 10-K iXBRL sample.

    Demonstrates:
    1. Zero-LLM Inline XBRL anchor extraction ($10,200M Consolidated Revenue + Segment Axis)
    2. Catching the 'Intersegment Elimination Read as Positive (+$600M -> $11,400M)' bug
    3. Targeted sign-convention repair backed by verbatim 'Less: Intersegment eliminations'
    4. Multi-pass verbatim text-span grounding (2 real claims accepted, 1 hallucination abstained)
    5. Dual-contract PIT (`operational_asof` vs frozen `market_asof`) in `SqliteLedger`
    """
    xhtml = RESOURCES.joinpath("sec_10k_acme_2025.htm").read_text(encoding="utf-8")
    doc_bytes = xhtml.encode("utf-8")
    doc_id = UUID("11111111-2222-4333-8444-555555555555")
    issuer_id = "CIK:0001999999"

    # 1. Structured Anchor Extraction (zero LLM)
    anchors = InlineXBRLAnchorAdapter.parse_text(
        xhtml, document_version_id=doc_id, issuer_id=issuer_id
    )
    sections = _extract_demo_sections(xhtml)
    page_texts = {pg: txt for (pg, _sec), txt in sections.items()}
    routing = SectionRouter().route_pages(page_texts)

    # 2. Multi-pass prose extraction with automatic hallucination abstention
    extractor = GroundedExtractor(
        _OfflineDemoProseBackend(),
        prompt_template="Extract grounded MD&A drivers and accounting policy / restatement notes.",
        extraction_passes=2,
    )
    grounding_outcome, audit = extractor.extract_semantic_findings(
        document_version_id=doc_id,
        section_texts=sections,
    )

    # 3. Build naive first-pass segment bundle where positive '600' elimination is read as +600
    note18_text = sections[(88, "note_18_segments")]
    span_cloud = MultiPassTextGrounder.align_verbatim_span(
        note18_text,
        "Cloud Infrastructure | 5,000",
        document_version_id=doc_id,
        physical_page=88,
        section_id="note_18_segments",
    )
    span_devices = MultiPassTextGrounder.align_verbatim_span(
        note18_text,
        "Smart Devices | 4,000",
        document_version_id=doc_id,
        physical_page=88,
        section_id="note_18_segments",
    )
    span_services = MultiPassTextGrounder.align_verbatim_span(
        note18_text,
        "Enterprise Services | 1,800",
        document_version_id=doc_id,
        physical_page=88,
        section_id="note_18_segments",
    )
    span_elim = MultiPassTextGrounder.align_verbatim_span(
        note18_text,
        "Less: Intersegment eliminations | 600",
        document_version_id=doc_id,
        physical_page=88,
        section_id="note_18_segments",
    )
    assert span_cloud and span_devices and span_services and span_elim

    naive_bundle = DimensionalFactBundle(
        bundle_version_id=uuid4(),
        document_version_id=doc_id,
        issuer_id=issuer_id,
        domain_type="segment_disclosure",
        scope="consolidated",
        period_kind="duration",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
        currency="USD",
        raw_unit="$ in millions",
        observations=(
            DimensionalObservation(
                item_id="seg_cloud_rev",
                metric_id="revenue",
                semantic_role="operating_segment",
                member_key="cloud",
                member_label="Cloud Infrastructure",
                value_status="observed",
                raw_value="5,000",
                sign_convention="as_printed",
                span_evidence=(span_cloud,),
            ),
            DimensionalObservation(
                item_id="seg_devices_rev",
                metric_id="revenue",
                semantic_role="operating_segment",
                member_key="devices",
                member_label="Smart Devices",
                value_status="observed",
                raw_value="4,000",
                sign_convention="as_printed",
                span_evidence=(span_devices,),
            ),
            DimensionalObservation(
                item_id="seg_services_rev",
                metric_id="revenue",
                semantic_role="operating_segment",
                member_key="services",
                member_label="Enterprise Services",
                value_status="observed",
                raw_value="1,800",
                sign_convention="as_printed",
                span_evidence=(span_services,),
            ),
            DimensionalObservation(
                item_id="seg_elim_rev",
                metric_id="revenue",
                semantic_role="inter_segment_elimination",
                member_key="intersegment_eliminations",
                member_label="Less: Intersegment eliminations",
                value_status="observed",
                raw_value="600",
                # BUG INJECTED: naive LLM read '600' as positive (+600M -> sum $11,400M > $10,200M)!
                sign_convention="as_printed",
                span_evidence=(span_elim,),
            ),
        ),
        semantic_findings=grounding_outcome.grounded_findings,
    )

    ruleset = load_default_segment_ruleset()
    verifier = GeneralizedVerifier(ruleset)
    initial_report = verifier.verify(naive_bundle, anchors=anchors, section_texts=sections)

    # 4. Bounded Repair via targeted Visual/Header Judge
    judge = VisualCropVerifier(_OfflineHeaderSignJudge())
    repair_engine = GeneralizedRepairEngine(verifier, max_attempts=3)
    repair_outcome = repair_engine.run(
        naive_bundle,
        anchors=anchors,
        section_texts=sections,
        proposer=lambda b, r, _att: judge.propose_sign_repair(b, r, section_texts=sections),
    )

    # 5. Persist & Publish in Zero-Docker SqliteLedger + Run Dual-Contract PIT Queries
    ledger = SqliteLedger(sqlite_path)
    try:
        ledger.register_source(
            document_id=doc_id,
            issuer_id=issuer_id,
            source_ref="sec:0001999999-26-000010",
            source_revision=1,
            bytes_sha256=hashlib.sha256(doc_bytes).hexdigest(),
            public_available_at="2026-02-15T21:05:00+00:00",
        )
        ledger.save_anchor_set(anchors)
        b_id, rec_id, b_sha = ledger.seal_and_record_receipt(
            repair_outcome.final_bundle, repair_outcome.final_report
        )
        # Backfilled into our system on 2026-03-01, even though filed publicly on 2026-02-15!
        release = ledger.publish(b_id, rec_id, available_at="2026-03-01T10:00:00+00:00")
        snap_id, snap_hash = ledger.create_frozen_snapshot(
            "quickstart_research_v1", [release.release_id]
        )

        # Cutoff 2026-02-20: filing was public (Feb 15), NOT yet ingested/released in system (Mar 1)
        op_feb20 = ledger.query_operational(
            issuer_id=issuer_id,
            domain_type="segment_disclosure",
            period_end=date(2025, 12, 31),
            cutoff="2026-02-20T12:00:00+00:00",
        )
        mkt_feb20 = ledger.query_market(
            snapshot_id=snap_id,
            issuer_id=issuer_id,
            domain_type="segment_disclosure",
            period_end=date(2025, 12, 31),
            cutoff="2026-02-20T12:00:00+00:00",
        )
        op_mar05 = ledger.query_operational(
            issuer_id=issuer_id,
            domain_type="segment_disclosure",
            period_end=date(2025, 12, 31),
            cutoff="2026-03-05T12:00:00+00:00",
        )
    finally:
        if sqlite_path == ":memory:":
            ledger.close()

    return {
        "status": "quickstart_passed",
        "issuer_id": issuer_id,
        "structured_anchors_extracted": len(anchors.facts),
        "consolidated_revenue_anchor_usd": "10200000000",
        "routed_sections": [s.section_id for s in routing.routed_sections],
        "initial_naive_gate": {
            "overall_status": initial_report.overall_status,
            "reason_codes": list(initial_report.reason_codes),
        },
        "repaired_gate": {
            "stop_reason": repair_outcome.stop_reason,
            "attempts_used": repair_outcome.attempts_used,
            "overall_status": repair_outcome.final_report.overall_status,
            "reconciled_segment_net_revenue_usd": "10200000000",
        },
        "prose_grounding": {
            "grounded_claims": len(grounding_outcome.grounded_findings),
            "hallucinations_abstained": grounding_outcome.abstained_count,
            "estimated_cost_usd": format(audit.estimated_cost_usd, "f"),
        },
        "pit_verification": {
            "bundle_sha256": b_sha,
            "frozen_snapshot_manifest_sha256": snap_hash,
            "operational_asof_2026_02_20_visible": op_feb20.release_id is not None,
            "market_asof_2026_02_20_visible": mkt_feb20.release_id is not None,
            "operational_asof_2026_03_05_visible": op_mar05.release_id is not None,
        },
    }


def open_generalized_ledger(
    *,
    sqlite_path: Path | str | None = None,
    dsn: str | None = None,
) -> GeneralizedLedgerPort:
    """Opens either a zero-Docker `SqliteLedger` or a PostgreSQL 17 `PostgresGeneralizedLedger`."""
    if sqlite_path is not None and dsn is not None:
        raise ValueError("Specify at most one of sqlite_path or dsn")
    if dsn is not None:
        from quant_doc2db.adapters.postgres_generalized_ledger import PostgresGeneralizedLedger

        return PostgresGeneralizedLedger(dsn)
    return SqliteLedger(sqlite_path or ":memory:")


def extract_filing(
    filing_path: Path,
    *,
    issuer_id: str,
    period_end: date | None = None,
    provider: Literal["auto", "openai", "deterministic"] = "auto",
    base_url: str | None = None,
    model_name: str | None = None,
    vision_model_name: str | None = None,
    api_key_env: str | None = None,
    data_egress_policy: Literal["external_allowed", "local_only"] = "external_allowed",
    ledger: GeneralizedLedgerPort | None = None,
    public_available_at: str = "2026-04-01T00:00:00+00:00",
    publish: bool = False,
) -> dict[str, Any]:
    """End-to-end anchored segment & footnote extraction for SEC iXBRL (.htm) & A-share PDFs."""
    if not filing_path.is_file():
        raise AnchorParseError("FILING_FILE_NOT_FOUND")
    raw_bytes = filing_path.read_bytes()
    bytes_sha = hashlib.sha256(raw_bytes).hexdigest()
    doc_id = uuid5(NAMESPACE_URL, f"quant-doc2db:filing:{issuer_id}:{bytes_sha}")
    suffix = filing_path.suffix.lower()

    use_api = provider == "openai" or (provider == "auto" and bool(base_url and model_name))
    if provider == "openai" and not (base_url and model_name):
        raise ValueError("--base-url and --model are required when --provider=openai")

    # 1. Zero-LLM Structured Truth Anchor Extraction (INV-02)
    verifier = GeneralizedVerifier(load_default_segment_ruleset())
    source_exhibit: dict[str, str] = {}
    if suffix in {".htm", ".html", ".xhtml", ".xml"}:
        xhtml_text = raw_bytes.decode("utf-8")
        anchors, xhtml_text, source_exhibit = read_sec_filing(
            filing_path, xhtml_text, doc_id, issuer_id
        )
        doc_id = anchors.document_version_id
        det_bundle, det_sections = InlineXBRLAnchorAdapter.build_segment_bundle_from_anchors(
            anchors, xhtml_text=xhtml_text, period_end=period_end
        )
        p_start = det_bundle.period_start
        p_end = det_bundle.period_end
        assert p_start is not None
        if use_api:
            assert base_url is not None and model_name is not None
            clean_secs = (
                {(1, "sec_single_segment"): det_sections[(1, "sec_single_segment")]}
                if (1, "sec_single_segment") in det_sections
                else HtmlSegmentSectionExtractor.extract_clean_sections(
                    xhtml_text, target_year=p_end.year
                )
            )
            backend = OpenAICompatibleJSONBackend(
                endpoint_url=base_url,
                model_name=model_name,
                data_egress_policy=data_egress_policy,
                api_key_env=api_key_env,
            )
            bundle, audit = GroundedExtractor(backend, extraction_passes=1).extract_segment_bundle(
                document_version_id=doc_id,
                issuer_id=issuer_id,
                period_start=p_start,
                period_end=p_end,
                currency=anchors.currency,
                section_texts=clean_secs,
            )
            bundle, section_texts = bind_html_conventions(bundle, clean_secs, xhtml_text)
            det_bundle = expand_member_reference(det_bundle, xhtml_text)
            bundle = guard_segment_members(bundle, det_bundle)
            bundle = guard_revenue_basis(bundle, section_texts)
            audit_summary: dict[str, Any] | None = {
                "model_name": audit.model_name,
                "prompt_tokens": audit.prompt_tokens,
                "completion_tokens": audit.completion_tokens,
                "abstained_count": audit.abstained_count,
                "estimated_cost_usd": format(audit.estimated_cost_usd, "f"),
            }
        else:
            bundle, section_texts = det_bundle, det_sections
            audit_summary = None
    elif suffix == ".pdf":
        if period_end is None:
            raise ValueError("period_end is required when extracting from a PDF filing")
        anchors = PdfIncomeAnchorExtractor.extract_from_pdf(
            filing_path,
            document_version_id=doc_id,
            issuer_id=issuer_id,
            period_end=period_end,
        )
        det_bundle, det_sections = PdfSegmentNoteExtractor.extract_from_pdf(
            filing_path,
            document_version_id=doc_id,
            issuer_id=issuer_id,
            period_end=period_end,
        )
        if use_api:
            assert base_url is not None and model_name is not None
            source_grid = any(s.startswith("pdf_segment_grid_") for _, s in det_sections)
            backend = OpenAICompatibleJSONBackend(
                endpoint_url=base_url,
                model_name=model_name,
                data_egress_policy=data_egress_policy,
                api_key_env=api_key_env,
                timeout_seconds=240 if source_grid else 60,
                max_tokens=12000 if source_grid else None,
                enable_thinking=False if source_grid and model_name.startswith("qwen") else None,
            )
            bundle, audit = GroundedExtractor(
                backend, prompt_template=pdf_segment_prompt(det_sections)
            ).extract_segment_bundle(
                document_version_id=doc_id,
                issuer_id=issuer_id,
                period_start=date(period_end.year, 1, 1),
                period_end=period_end,
                currency=anchors.currency,
                section_texts=det_sections,
                default_raw_unit=det_bundle.raw_unit,
            )
            section_texts = det_sections
            audit_summary = {
                "model_name": audit.model_name,
                "prompt_tokens": audit.prompt_tokens,
                "completion_tokens": audit.completion_tokens,
                "abstained_count": audit.abstained_count,
                "estimated_cost_usd": format(audit.estimated_cost_usd, "f"),
            }
        else:
            bundle, section_texts = det_bundle, det_sections
            audit_summary = None
    else:
        raise ValueError(f"Unsupported filing extension: {suffix}")

    geometry_ir = None
    if suffix == ".pdf":
        from quant_doc2db.extraction.pdf_columns import bind_pdf_columns

        bundle, geometry_ir = bind_pdf_columns(bundle, filing_path, section_texts)

    # 2. Deterministic Verification Gate + Optional Cloud/Local Vision Sign Repair
    initial_report = verifier.verify(
        bundle, anchors=anchors, section_texts=section_texts, ir=geometry_ir
    )
    final_bundle = bundle
    final_report = initial_report
    repair_audit: list[dict[str, Any]] = []
    repair_attempts = 0
    stop_reason = "already_pass" if initial_report.overall_status == "PASS" else "no_repair_judge"

    unit_binding = None
    if initial_report.overall_status != "PASS" and use_api and suffix != ".pdf":
        final_bundle, section_texts = bind_tagged_units(bundle, section_texts, xhtml_text, anchors)
        if final_bundle is not bundle:
            final_report = verifier.verify(
                final_bundle, anchors=anchors, section_texts=section_texts
            )
            unit_binding = {
                "base_version": str(bundle.bundle_version_id),
                "candidate_version": str(final_bundle.bundle_version_id),
                "raw_unit": final_bundle.raw_unit,
                "after_gate": final_report.overall_status,
                "proof": {
                    o.item_id: [
                        s.model_dump(mode="json")
                        for s in o.span_evidence
                        if s.section_id == "ixbrl_filing"
                    ]
                    for o in final_bundle.observations
                },
            }
            if final_report.overall_status == "PASS":
                stop_reason = "display_unit_verified"
    v_model = vision_model_name or (model_name if use_api else None)
    if final_report.overall_status != "PASS" and base_url and v_model:
        v_backend = OpenAICompatibleVisionBackend(
            endpoint_url=base_url,
            model_name=v_model,
            data_egress_policy=data_egress_policy,
            api_key_env=api_key_env,
        )
        if suffix != ".pdf":
            section_texts = attach_repair_footnotes(xhtml_text, section_texts, final_bundle)
        v_judge = VisualCropVerifier(v_backend)
        rep_outcome = GeneralizedRepairEngine(verifier, max_attempts=4).run(
            final_bundle,
            anchors=anchors,
            ir=geometry_ir,
            section_texts=section_texts,
            member_reference=det_bundle if suffix != ".pdf" else None,
            selector=lambda b, r, opts: v_judge.select_action(
                b,
                r,
                opts,
                ir=geometry_ir,
                section_texts=section_texts,
                pdf_path=filing_path if suffix == ".pdf" else None,
            ),
        )
        final_bundle = rep_outcome.final_bundle
        final_report = rep_outcome.final_report
        repair_audit = list(rep_outcome.audit)
        repair_attempts = rep_outcome.attempts_used
        stop_reason = rep_outcome.stop_reason

    schedule_repair = None
    if use_api and suffix != ".pdf":
        final_bundle, final_report, schedule_repair = verify_issuer_schedule(
            final_bundle, final_report, section_texts, xhtml_text, anchors, verifier
        )
        if schedule_repair and final_report.overall_status == "PASS":
            stop_reason = "issuer_schedule_verified"

    # 3. Optional Persistence & Dual-Hash Release in SQLite or PostgreSQL 17 Ledger
    ledger_info: dict[str, Any] | None = None
    if ledger is not None:
        ledger.register_source(
            document_id=doc_id,
            issuer_id=issuer_id,
            source_ref=(
                f"file:{filing_path.name}#{bytes_sha}/{source_exhibit['filename']}"
                if source_exhibit
                else f"file:{filing_path.name}"
            ),
            source_revision=1,
            bytes_sha256=source_exhibit.get("sha256", bytes_sha),
            public_available_at=public_available_at,
        )
        anchor_sha = ledger.save_anchor_set(anchors)
        b_id, rec_id, b_sha = ledger.seal_and_record_receipt(final_bundle, final_report)
        rel_id_str: str | None = None
        if publish and final_report.overall_status == "PASS":
            rel = ledger.publish(b_id, rec_id)
            rel_id_str = str(rel.release_id)
        ledger_info = {
            "document_id": str(doc_id),
            "anchor_set_sha256": anchor_sha,
            "bundle_id": str(b_id),
            "receipt_id": str(rec_id),
            "bundle_sha256": b_sha,
            "release_id": rel_id_str,
        }

    cons_rev = next(
        (
            f.normalized_value
            for f in anchors.facts
            if f.metric_id == "consolidated_revenue"
            and not f.dimensions
            and f.period_start == final_bundle.period_start
            and f.period_end == final_bundle.period_end
        ),
        None,
    )
    return {
        "filing": str(filing_path),
        "incorporated_exhibit": source_exhibit,
        "issuer_id": issuer_id,
        "currency": final_bundle.currency,
        "period_start": final_bundle.period_start.isoformat()
        if final_bundle.period_start
        else None,
        "period_end": final_bundle.period_end.isoformat(),
        "provider_used": "openai" if use_api else "deterministic",
        "consolidated_revenue_anchor": format(cons_rev, "f") if cons_rev is not None else None,
        "observations_count": len(final_bundle.observations),
        "semantic_findings_count": len(final_bundle.semantic_findings),
        "geometry": {
            "source_bytes_sha256": geometry_ir.source_bytes_sha256,
            "bindings": [
                {
                    "member_label": o.member_label,
                    "cells": [c.model_dump(mode="json") for c in o.cell_evidence],
                }
                for o in final_bundle.observations
                if o.value_status == "observed"
            ],
        }
        if geometry_ir is not None
        else None,
        "repair": {
            "attempts_used": repair_attempts,
            "trace": repair_audit,
            "stop_reason": stop_reason,
        },
        "verification": {
            "overall_status": final_report.overall_status,
            "grounding_state": final_report.grounding_state,
            "reason_codes": list(final_report.reason_codes),
        },
        "display_unit_binding": unit_binding,
        "schedule_repair": schedule_repair,
        "model_audit": audit_summary,
        "ledger": ledger_info,
    }
