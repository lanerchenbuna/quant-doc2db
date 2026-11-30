"""Query the frozen 24-report A-share experiment by issuer, fiscal year, and historical cutoff."""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import pdfplumber
from cn_research_pit import boundary
from cn_research_sources import STUDY, Record, digest, read, source_file

from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    GeneralizedVerificationReport,
    StructuredAnchorSet,
)
from quant_doc2db.extraction.pdf_columns import bind_pdf_columns
from quant_doc2db.ports.generalized_ledger import GeneralizedLedgerPort
from quant_doc2db.sdk import load_default_segment_ruleset, open_generalized_ledger
from quant_doc2db.validation.generalized_verifier import GeneralizedVerifier


def check_release_evidence(receipts: Record) -> Record:
    filings = {r["document_id"]: r for r in read(STUDY / "filings.json")}
    sources = read(STUDY / "sources.json")
    checked = 0
    verifier = GeneralizedVerifier(load_default_segment_ruleset())
    for doc, payload in receipts.items():
        bundle = DimensionalFactBundle.model_validate(payload["bundle"])
        report = GeneralizedVerificationReport.model_validate(payload["report"])
        anchors = StructuredAnchorSet.model_validate(payload["anchors"])
        path = source_file(filings[doc])
        if digest(path.read_bytes()) != sources[doc]["sha256"]:
            raise ValueError("Changed annual report: " + doc)
        relevant = {
            (s.physical_page, s.section_id)
            for o in bundle.observations
            for s in (*o.span_evidence, *o.sign_evidence)
        }
        relevant.update(
            (s.physical_page, s.section_id)
            for f in bundle.semantic_findings
            for s in f.grounded_spans
        )
        with pdfplumber.open(path) as pdf:
            sections = {(pg, sec): pdf.pages[pg - 1].extract_text() or "" for pg, sec in relevant}
        _, geometry = bind_pdf_columns(bundle, path, sections)
        actual = verifier.verify(bundle, anchors=anchors, ir=geometry, section_texts=sections)
        if actual != report or actual.overall_status != "PASS":
            raise ValueError("Released bundle fails original-page revalidation: " + doc)
        checked += sum(
            o.value_status in {"observed", "not_applicable"} and o.metric_id == "revenue"
            for o in bundle.observations
        )
    return dict(released_items=checked, verified_items=checked, verified_reports=len(receipts))


def export(
    ledger: GeneralizedLedgerPort,
    cutoff: datetime,
    *,
    mode: str,
    issuers: set[str] | None = None,
    fiscal_year: int | None = None,
) -> Iterator[Record]:
    from cn_research_results import verify

    if cutoff.tzinfo is None:
        raise ValueError("Offset required for historical cutoff")
    if mode not in {"market", "operational"}:
        raise ValueError("Unknown cutoff contract")
    verify()
    snapshot = read(STUDY / "snapshot.json")
    snapshot_hash = digest((STUDY / "snapshot.json").read_bytes())
    sealed_at = datetime.fromisoformat(snapshot["sealed_at"])
    filings = [r for r in read(STUDY / "filings.json") if r["split"] == "holdout"]
    if issuers and issuers - {r["code"] for r in filings}:
        raise ValueError("Unknown held-out issuer")
    receipts = read(STUDY / "release-receipts.json")
    predictions = {r["document_id"]: r for r in read(STUDY / "predictions.json")["filings"]}
    pins = read(STUDY / "sources.json")
    releases: list[UUID] = []
    for r in filings:
        doc = r["document_id"]
        if doc not in receipts:
            continue
        payload = receipts[doc]
        bundle = DimensionalFactBundle.model_validate(payload["bundle"])
        report = GeneralizedVerificationReport.model_validate(payload["report"])
        anchors = StructuredAnchorSet.model_validate(payload["anchors"])
        if (
            report.overall_status != "PASS"
            or bundle.issuer_id != "CN:" + r["code"]
            or bundle.period_end != date(r["year"], 12, 31)
            or bundle.document_version_id
            != uuid5(NAMESPACE_URL, "benchmark:" + pins[doc]["sha256"])
        ):
            raise ValueError("Foreign or unverified receipt: " + doc)
        ledger.register_source(
            document_id=bundle.document_version_id,
            issuer_id=bundle.issuer_id,
            source_ref=r["source_url"],
            source_revision=1,
            bytes_sha256=pins[doc]["sha256"],
            public_available_at=boundary(r),
        )
        ledger.save_anchor_set(anchors)
        bid, rid, _ = ledger.seal_and_record_receipt(bundle, report)
        releases.append(ledger.publish(bid, rid, available_at=sealed_at).release_id)
    snapshot_id = ledger.create_frozen_snapshot(snapshot_hash, releases)[0] if releases else None
    for r in filings:
        if (issuers and r["code"] not in issuers) or (fiscal_year and fiscal_year != r["year"]):
            continue
        if cutoff < boundary(r) or (mode == "operational" and cutoff < sealed_at):
            continue
        doc = r["document_id"]
        pred = predictions[doc]
        period = date(r["year"], 12, 31)
        base = dict(
            document_id=doc,
            code=r["code"],
            issuer=r["name"],
            market="CN_A_SHARE",
            period_start=f"{r['year']}-01-01",
            period_end=period.isoformat(),
            scope="consolidated",
            source_sha256=pins[doc]["sha256"],
            source_url=r["source_url"],
            announcement_id=r["announcement_id"],
            disclosed_date=r["date"],
            public_available_at=r["public_available_at"],
            system_available_at=sealed_at.isoformat(),
            mode=mode,
            as_of=cutoff.isoformat(),
            study_snapshot_sha256=snapshot_hash,
        )
        if doc not in receipts:
            yield dict(
                base,
                record_type="review",
                gate=pred["final_gate"],
                reason_codes=pred.get("reason_codes")
                or [pred.get("error") or "NO_VERIFIED_RELEASE"],
            )
            continue
        if mode == "market":
            assert snapshot_id is not None
            result = ledger.query_market(
                snapshot_id=snapshot_id,
                issuer_id="CN:" + r["code"],
                domain_type="segment_disclosure",
                period_end=period,
                cutoff=cutoff,
            )
        else:
            result = ledger.query_operational(
                issuer_id="CN:" + r["code"],
                domain_type="segment_disclosure",
                period_end=period,
                cutoff=cutoff,
            )
        if result.bundle is None or result.verification_report is None:
            raise ValueError("Expected visible release")
        b = result.bundle
        observations = {o.item_id: o for o in b.observations}
        for item in result.verification_report.normalized_items:
            obs = observations[item.item_id]
            yield dict(
                base,
                record_type="fact" if item.value_status == "observed" else "disclosure_status",
                bundle_version_id=str(b.bundle_version_id),
                document_version_id=str(b.document_version_id),
                metric=item.metric_id,
                member=obs.member_label,
                role=item.semantic_role,
                value_status=item.value_status,
                raw_value=obs.raw_value,
                raw_unit=b.raw_unit,
                normalized_value=None
                if item.normalized_value is None
                else format(item.normalized_value, "f"),
                currency=b.currency,
                gate=result.verification_report.overall_status,
                span_evidence=[
                    s.model_dump(mode="json") for s in (*obs.span_evidence, *obs.sign_evidence)
                ],
                cell_evidence=[c.model_dump(mode="json") for c in obs.cell_evidence],
            )


def silver_rows(
    cutoff: datetime, *, mode: str, issuers: set[str], fiscal_year: int | None
) -> Iterator[Record]:
    """Expose the separately frozen source transcriptions, with explicit label provenance."""
    from cn_research_results import verify

    verify()
    snap = STUDY / "snapshot.json"
    sealed = datetime.fromisoformat(read(snap)["sealed_at"])
    if cutoff.tzinfo is None or mode not in {"market", "operational"}:
        raise ValueError("An aware cutoff and a named query mode are required")
    filings = {r["document_id"]: r for r in read(STUDY / "filings.json") if r["split"] == "holdout"}
    if issuers - {r["code"] for r in filings.values()}:
        raise ValueError("Unknown held-out issuer")
    snapshot_sha = digest(snap.read_bytes())
    docs = read(STUDY / "holdout" / "manifest.json")["documents"]
    for doc in docs:
        r = filings[doc["document_id"]]
        if (issuers and r["code"] not in issuers) or (fiscal_year and r["year"] != fiscal_year):
            continue
        if cutoff < boundary(r) or (mode == "operational" and cutoff < sealed):
            continue
        for field in doc["gold"]:
            yield dict(
                document_id=doc["document_id"],
                code=r["code"],
                issuer=r["name"],
                market=doc["market"],
                period_start=doc["period_start"],
                period_end=doc["period_end"],
                scope=doc["scope"],
                metric=field["metric_id"],
                basis=field["basis"],
                member=field["member"],
                role=field["semantic_role"],
                raw_value=field["raw_value"],
                raw_unit=field["raw_unit"],
                normalized_value=field["value"],
                value_status=field["value_status"],
                currency=doc["currency"],
                label_quality=doc["label_quality"],
                record_type="source_label",
                source_sha256=doc["source_sha256"],
                source_url=doc["source_url"],
                announcement_id=r["announcement_id"],
                public_available_at=r["public_available_at"],
                system_available_at=sealed.isoformat(),
                mode=mode,
                as_of=cutoff.isoformat(),
                source_span=field["source_span"],
                header_span=field["header_span"],
                study_snapshot_sha256=snapshot_sha,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issuer", action="append")
    parser.add_argument("--year", type=int)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    parser.add_argument("--mode", choices=["market", "operational"], default="market")
    parser.add_argument(
        "--view",
        choices=["verified", "source-labels"],
        default="verified",
        help="Use model gate results or the agent-transcribed silver inventory",
    )
    args = parser.parse_args()
    if args.as_of.tzinfo is None:
        parser.error("Include a UTC offset in --as-of")
    if args.view == "source-labels":
        for row in silver_rows(
            args.as_of, mode=args.mode, issuers=set(args.issuer or []), fiscal_year=args.year
        ):
            print(json.dumps(row, ensure_ascii=False))
        return
    with tempfile.TemporaryDirectory() as tmp:
        ledger = open_generalized_ledger(sqlite_path=Path(tmp) / "study.sqlite")
        try:
            for row in export(
                ledger,
                args.as_of,
                mode=args.mode,
                issuers=set(args.issuer or []),
                fiscal_year=args.year,
            ):
                print(json.dumps(row, ensure_ascii=False))
        finally:
            ledger.close()


if __name__ == "__main__":
    main()
