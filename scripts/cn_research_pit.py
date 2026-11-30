"""Replay the five source-verified annual-report amendments through the production ledger."""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import pdfplumber
import pypdfium2 as pdfium  # type: ignore[import-untyped]
from cn_research_sources import WORK, Record, correction_chains, digest

from quant_doc2db.adapters.sqlite_ledger import GeneralizedPITResult, LedgerError, LedgerReleaseRef
from quant_doc2db.application.publication import interpret_publication
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    TextSpanRef,
)
from quant_doc2db.contracts.intake import PublicationInput
from quant_doc2db.ports.generalized_ledger import GeneralizedLedgerPort
from quant_doc2db.sdk import load_default_segment_ruleset, open_generalized_ledger
from quant_doc2db.validation.generalized_verifier import GeneralizedVerifier


def original_pages(path: Path, sha256: str, pages: set[int]) -> dict[int, str]:
    if digest(path.read_bytes()) != sha256:
        raise ValueError(f"Original bytes differ: {path.name}")
    with pdfium.PdfDocument(path) as document:
        result = {}
        for number in sorted(pages):
            if not 1 <= number <= len(document):
                raise ValueError(f"Invalid physical page: {number}")
            page = document[number - 1]
            text = page.get_textpage()
            try:
                result[number] = text.get_text_bounded().replace("\r\n", "\n")
            finally:
                text.close()
                page.close()
    return result


def verify_span(pages: dict[int, str], span: Record) -> None:
    start, end = span["char_start"], span["char_end"]
    page = pages[span["physical_page"]]
    if not 0 <= start < end <= len(page) or page[start:end] != span["verbatim_quote"]:
        raise ValueError(f"Unreadable source span on page {span['physical_page']}")


def boundary(source: Record) -> datetime:
    publication = interpret_publication(
        PublicationInput.model_validate(
            dict(
                raw=source["date"],
                precision=source["precision"],
                timezone="Asia/Shanghai",
                basis=source["disclosure_url"],
            )
        )
    )
    actual = publication.public_available_at
    if actual is None or actual != datetime.fromisoformat(source["public_available_at"]):
        raise ValueError("CNINFO publication time is unknown or conflicts with policy")
    return actual


def bounded_number(path: Path, cell: Record, raw: str, doc: UUID) -> TextSpanRef:
    # Keep the literal wrapped lines as page evidence. Join digits only inside this
    # one ruled cell after checking its printed row, header, and bounding box.
    pg = int(cell["physical_page"])
    with pdfplumber.open(path) as pdf:
        page = pdf.pages[pg - 1]
        for table in page.find_tables():
            grid = table.extract()
            for row_index, row in enumerate(table.rows):
                for col, box in enumerate(row.cells):
                    if not box or list(box) != cell["bbox"]:
                        continue
                    value = grid[row_index][col] or ""
                    if (
                        value != cell["raw_cell"]
                        or "".join(value.split()) != raw
                        or "".join((grid[0][col] or "").split()) != cell["header"]
                        or "".join((grid[row_index][0] or "").split()) != cell["row"]
                    ):
                        raise ValueError("Changed ruled-cell value, heading or row")
                    return TextSpanRef(
                        document_version_id=doc,
                        physical_page=pg,
                        section_id="pdfplumber_bounded_number_v1",
                        char_start=0,
                        char_end=len(raw),
                        verbatim_quote=raw,
                        bbox=(
                            box[0] / page.width,
                            box[1] / page.height,
                            box[2] / page.width,
                            box[3] / page.height,
                        ),
                    )
    raise ValueError("Registered PDF cell is missing")


def revisions(
    ledger: GeneralizedLedgerPort, chain: Record, *, controlled: bool = False
) -> Iterator[LedgerReleaseRef]:
    issuer = "CN:" + chain["code"]
    previous = None
    verifier = GeneralizedVerifier(load_default_segment_ruleset())
    notice = chain["notice"]
    proof = original_pages(
        WORK / "corrections" / (notice["announcement_id"] + ".pdf"),
        notice["sha256"],
        {v["notice_evidence"]["physical_page"] for v in chain["versions"]},
    )
    for number, version in enumerate(chain["versions"], 1):
        verify_span(proof, version["notice_evidence"])
        source = version["source"]
        doc = uuid5(NAMESPACE_URL, source["source_url"] + "#" + source["sha256"])
        pub = boundary(source)
        if number == 2 and pub != boundary(notice):
            raise ValueError("Correction table and notice publication dates differ")
        path = WORK / "corrections" / (source["announcement_id"] + ".pdf")
        spans = version["evidence"]
        pages = original_pages(path, source["sha256"], {s["physical_page"] for s in spans})
        for s in spans:
            verify_span(pages, s)
        ledger.register_source(
            document_id=doc,
            issuer_id=issuer,
            source_ref=source["source_url"],
            source_revision=number,
            supersedes_document_id=previous,
            bytes_sha256=source["sha256"],
            public_available_at=pub,
        )
        previous = doc
        evidence = [TextSpanRef.model_validate(dict(s, document_version_id=doc)) for s in spans]
        sections = {(p, "pdfium_full_page_lf_v1"): t for p, t in pages.items()}
        if cell := version.get("bounded_cell"):
            bounded = bounded_number(path, cell, version["raw_value"], doc)
            evidence.append(bounded)
            sections[(bounded.physical_page, bounded.section_id)] = bounded.verbatim_quote
        obs = DimensionalObservation(
            item_id="as_disclosed",
            metric_id=chain["metric"],
            semantic_role="line_item",
            member_key="as_disclosed",
            member_label=chain["member"],
            value_status="observed",
            raw_value=version["raw_value"],
            sign_convention="as_printed",
            span_evidence=tuple(evidence),
        )
        bundle = DimensionalFactBundle(
            bundle_version_id=uuid5(doc, chain["metric"] + "|" + chain["member"]),
            document_version_id=doc,
            issuer_id=issuer,
            domain_type=chain.get("domain_type", "mda_attribution"),
            scope="consolidated",
            period_kind="duration",
            period_start=date.fromisoformat(chain["period_end"]).replace(month=1, day=1),
            period_end=date.fromisoformat(chain["period_end"]),
            currency="CNY",
            raw_unit=version["raw_unit"],
            observations=(obs,),
        )
        report = verifier.verify(bundle, section_texts=sections)
        if report.overall_status != "PASS" or report.normalized_items[
            0
        ].normalized_value != Decimal(version["normalized_value"]):
            raise ValueError(f"{issuer} failed source-based verification: {report.reason_codes}")
        bid, rid, _ = ledger.seal_and_record_receipt(bundle, report)
        yield ledger.publish(
            bid, rid, available_at=pub + timedelta(hours=6) if controlled else None
        )


def export_row(result: GeneralizedPITResult, chain: Record) -> Record:
    row: Record = dict(
        code=chain["code"],
        market="CN_A_SHARE",
        period_end=chain["period_end"],
        period_start=chain["period_end"][:4] + "-01-01",
        scope="consolidated",
        metric=chain["metric"],
        member=chain["member"],
        basis=chain["basis"],
        mode=result.mode,
        cutoff=result.cutoff.isoformat(),
        snapshot_id=str(result.snapshot_id) if result.snapshot_id else None,
    )
    if result.bundle is None or result.verification_report is None:
        return dict(row, status="unavailable", reason="NO_VISIBLE_VERIFIED_VERSION")
    obs = result.bundle.observations[0]
    for version_index, v in enumerate(chain["versions"], 1):
        m = v["source"]
        if uuid5(NAMESPACE_URL, m["source_url"] + "#" + m["sha256"]) == result.document_id:
            selected_version = version_index
            break
    else:
        raise ValueError("Foreign document in PIT result")
    assert result.public_available_at is not None and result.available_at is not None
    amount = result.verification_report.normalized_items[0].normalized_value
    assert amount is not None
    return dict(
        row,
        status="observed",
        version=selected_version,
        source_sha256=m["sha256"],
        source_url=m["source_url"],
        announcement_id=m["announcement_id"],
        document_version_id=str(result.document_id),
        bundle_version_id=str(result.bundle_id),
        raw_value=obs.raw_value,
        raw_unit=result.bundle.raw_unit,
        normalized_value=format(amount, "f"),
        currency=result.bundle.currency,
        disclosed_date=m["date"],
        public_available_at=result.public_available_at.isoformat(),
        system_available_at=result.available_at.isoformat(),
        evidence=[s.model_dump(mode="json") for s in obs.span_evidence],
    )


def exercise(ledger: GeneralizedLedgerPort, chain: Record) -> list[Record]:
    """Real publications; six-hour ingestion lag and the withdrawal are controlled test clocks."""
    sequence = revisions(ledger, chain, controlled=True)
    first = next(sequence)
    issuer = "CN:" + chain["code"]
    period = date.fromisoformat(chain["period_end"])
    old, _ = ledger.create_frozen_snapshot(issuer + "/original", [first.release_id])
    t1, t2 = (boundary(v["source"]) for v in chain["versions"])
    before = ledger.query_market(
        snapshot_id=old,
        issuer_id=issuer,
        domain_type=chain.get("domain_type", "mda_attribution"),
        period_end=period,
        cutoff=t2,
    )
    (second,) = sequence
    releases = [first.release_id, second.release_id]
    times = [first.available_at, second.available_at]
    new, _ = ledger.create_frozen_snapshot(issuer + "/revised", releases)
    tick = timedelta(microseconds=1)
    cases: list[tuple[str, UUID | None, datetime, int]] = [
        ("before_original", new, t1 - tick, 0),
        ("original", new, t1, 1),
        ("before_revision", new, t2 - tick, 1),
        ("revision", new, t2, 2),
        ("system_before_ingestion", None, times[0] - tick, 0),
        ("system_original", None, times[0], 1),
        ("system_revision_pending", None, t2, 1),
        ("system_revision", None, times[1], 2),
        ("old_snapshot_after_revision", old, times[1], 1),
    ]
    # Explicit withdrawal in this sandbox, never an assertion about issuer behaviour.
    withdrawn = times[1] + timedelta(hours=1)
    ledger.withdraw(
        releases[1], reason="controlled PIT regression", actor_id="cn_study", withdrawn_at=withdrawn
    )
    cases.extend(
        [
            ("system_after_withdrawal", None, withdrawn, 1),
            ("market_after_withdrawal", new, withdrawn, 2),
            ("old_snapshot_after_withdrawal", old, withdrawn, 1),
        ]
    )
    audit = []
    for name, snap, cutoff, expected in cases:
        if snap:
            res = ledger.query_market(
                snapshot_id=snap,
                issuer_id=issuer,
                domain_type=chain.get("domain_type", "mda_attribution"),
                period_end=period,
                cutoff=cutoff,
            )
        else:
            res = ledger.query_operational(
                issuer_id=issuer,
                domain_type=chain.get("domain_type", "mda_attribution"),
                period_end=period,
                cutoff=cutoff,
            )
        row = export_row(res, chain)
        if row.get("version", 0) != expected:
            raise ValueError(f"{issuer} {name}: wrong vintage")
        if expected:
            v = chain["versions"][expected - 1]
            if (
                Decimal(row["normalized_value"]) != Decimal(v["normalized_value"])
                or row["source_sha256"] != v["source"]["sha256"]
                or row["evidence"][0]["verbatim_quote"] != v["evidence"][0]["verbatim_quote"]
            ):
                raise ValueError(f"{issuer} {name}: wrong amount or proof")
        audit.append(dict(scenario=name, expected_version=expected, **row))
    try:
        ledger.register_source(
            document_id=uuid5(old, "conflict"),
            issuer_id=issuer,
            source_ref="controlled:unordered",
            source_revision=1,
            bytes_sha256="a" * 64,
            public_available_at=t1,
        )
    except LedgerError as exc:
        if exc.reason_code != "SOURCE_PUBLICATION_ORDER_CONFLICT":
            raise
    else:
        raise ValueError("Equal-time unordered source accepted")
    # Repeated query after withdrawal checks payload stability, including the evidence and version.
    after = ledger.query_market(
        snapshot_id=old,
        issuer_id=issuer,
        domain_type=chain.get("domain_type", "mda_attribution"),
        period_end=period,
        cutoff=t2,
    )
    if before != after or after.bundle_id != first.bundle_id:
        raise ValueError("Original snapshot drifted")
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issuer", action="append", help="Six-digit issuer code (repeatable)")
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    parser.add_argument(
        "--snapshot", choices=["original", "revised", "operational"], default="revised"
    )
    parser.add_argument(
        "--exercise", action="store_true", help="Validate the controlled timing scenarios"
    )
    args = parser.parse_args()
    if not args.exercise and (args.as_of is None or args.as_of.tzinfo is None):
        parser.error("--as-of requires an ISO timestamp with UTC offset")
    chains = correction_chains()
    if args.issuer and set(args.issuer) - {c["code"] for c in chains}:
        parser.error("Unknown issuer")
    with tempfile.TemporaryDirectory() as tmp:
        ledger = open_generalized_ledger(sqlite_path=Path(tmp) / "research.sqlite")
        try:
            for c in chains:
                if args.issuer and c["code"] not in args.issuer:
                    continue
                if args.exercise:
                    rows = exercise(ledger, c)
                else:
                    releases = [r.release_id for r in revisions(ledger, c)]
                    period = date.fromisoformat(c["period_end"])
                    issuer = "CN:" + c["code"]
                    if args.snapshot == "operational":
                        res = ledger.query_operational(
                            issuer_id=issuer,
                            period_end=period,
                            domain_type=c.get("domain_type", "mda_attribution"),
                            cutoff=args.as_of,
                        )
                    else:
                        snap, _ = ledger.create_frozen_snapshot(
                            args.snapshot, releases[:1] if args.snapshot == "original" else releases
                        )
                        res = ledger.query_market(
                            snapshot_id=snap,
                            issuer_id=issuer,
                            period_end=period,
                            domain_type=c.get("domain_type", "mda_attribution"),
                            cutoff=args.as_of,
                        )
                    rows = [export_row(res, c)]
                for row in rows:
                    print(json.dumps(row, ensure_ascii=False))
        finally:
            ledger.close()


if __name__ == "__main__":
    main()
