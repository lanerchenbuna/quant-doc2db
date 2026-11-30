"""Validate issuer splits, frozen labels and their original-page evidence."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from decimal import Decimal, localcontext
from pathlib import Path

from cn_research_pit import boundary, original_pages, verify_span
from cn_research_sources import ROOT, STUDY, Record, correction_chains, digest, read, source_file


def verify_fields(doc: Record, fields: list[Record], path: Path, originals: bool) -> None:
    spans = [s for f in fields for s in (f["source_span"], f.get("header_span")) if s]
    pages = (
        original_pages(path, doc["source_sha256"], {s["physical_page"] for s in spans})
        if originals
        else {}
    )
    for s in spans:
        if s["char_end"] - s["char_start"] != len(s["verbatim_quote"]) or not s["verbatim_quote"]:
            raise ValueError(f"Bad character offsets: {doc['document_id']}")
        if originals:
            verify_span(pages, s)
    for f in fields:
        if f["value"] is None:
            if f.get("raw_value", f.get("raw")) is not None:
                raise ValueError("Absent amount with numeric text")
            continue
        raw = f.get("raw_value", f.get("raw"))
        token = re.sub(r"\s", "", str(raw))
        pattern = r"(?<![\d.,])" + r"\s*".join(re.escape(ch) for ch in token) + r"(?![\d.,])"
        if not re.search(pattern, f["source_span"]["verbatim_quote"]):
            raise ValueError(f"Source lacks amount: {doc['document_id']} {raw}")
        unit = f.get("raw_unit", f.get("unit"))
        with localcontext() as ctx:
            ctx.prec = 68
            number = Decimal(token.replace(",", "").replace("(", "-").replace(")", ""))
            amount = number * {"元": 1, "千元": 1000, "万元": 10000}[str(unit)]
            if f.get("signed_as") == "deduction":
                amount = -amount
            if amount != Decimal(f["value"]):
                raise ValueError(f"Wrong source scale/sign: {doc['document_id']}")


def check(originals: bool) -> Record:
    protocol = read(STUDY / "protocol.json")
    selection = read(STUDY / "selection.json")
    docs = read(STUDY / "filings.json")
    pins = read(STUDY / "sources.json")
    frozen = read(STUDY / "preregistration.json")["hashes"]
    for path in (
        STUDY / "protocol.json",
        STUDY / "filings.json",
        STUDY / "sources.json",
        STUDY / "holdout" / "manifest.json",
    ):
        if digest(path.read_bytes()) != frozen[str(path.relative_to(ROOT))]:
            raise ValueError(f"Registered input changed: {path.name}")
    by_code = {s: {r["code"] for r in docs if r["split"] == s} for s in ("development", "holdout")}
    a, b = by_code.values()
    if (
        len(a) != 12
        or len(b) != 12
        or a & b
        or set(protocol["excluded_codes"]) & (a | b)
        or len(docs) != 48
        or len({r["announcement_id"] for r in docs}) != 48
    ):
        raise ValueError("Issuer split or initial filing inventory changed")
    if {r["exchange"] for r in docs} != {"SH", "SZ"}:
        raise ValueError("Missing exchange")
    for sector in protocol["industries"]:
        pool = sorted(
            (r for r in selection["rankings"] if r["industry"] == sector),
            key=lambda r: digest((protocol["seed"] + "|" + r["code"]).encode()),
        )
        for pos, r in enumerate(pool[: protocol["per_industry"]]):
            if r["code"] not in by_code[("development", "holdout")[pos % 2]]:
                raise ValueError("Ranked issuer assignment changed")
    for c in a | b:
        if {d["year"] for d in docs if d["code"] == c} != set(protocol["fiscal_years"]):
            raise ValueError("Incomplete issuer fiscal-year pair")
    for r in docs:
        boundary(r)
        if originals:
            data = source_file(r).read_bytes()
            if (
                len(data) != pins[r["document_id"]]["bytes"]
                or digest(data) != pins[r["document_id"]]["sha256"]
            ):
                raise ValueError(f"Bytes mismatch: {r['document_id']}")
    holdout = read(STUDY / "holdout" / "manifest.json")["documents"]
    if {r["document_id"] for r in holdout} != {
        r["document_id"] for r in docs if r["split"] == "holdout"
    }:
        raise ValueError("Missing held-out document")
    for d in holdout:
        if len({x["field_id"] for x in d["gold"]}) != len(d["gold"]) or not d["gold"]:
            raise ValueError("Missing or duplicate field identities")
        verify_fields(d, d["gold"], ROOT / d["source_path"], originals)
    legacy = read(STUDY / "legacy-review.json")["documents"]
    for d in legacy:
        verify_fields(d, d["fields"], ROOT / d["source_path"], originals)
    old = {
        d["document_id"]: d
        for d in read(ROOT / "benchmarks/v3/development/manifest.json")["documents"]
        if d["market"] == "CN_A_SHARE_PDF"
    }
    for d in legacy:
        before = {g["field_id"]: g["value"] for g in old[d["document_id"]]["gold"]}
        after = {f["legacy_field_id"]: f["value"] for f in d["fields"] if "legacy_field_id" in f}
        if before != after:
            raise ValueError(f"Historical targets differ: {d['document_id']}")
    if {c["code"] for c in correction_chains()} & b:
        raise ValueError("Correction study overlaps sealed issuers")
    return dict(
        new_issuers=len(a | b),
        annual_originals=len(docs),
        development=len(a),
        holdout=len(b),
        catalogue_rows=len(selection["announcements"]),
        catalogue_dispositions=dict(Counter(r["disposition"] for r in selection["announcements"])),
        incomplete_issuer_pairs=len(selection["excluded_incomplete"]),
        legacy_reports=len(legacy),
        legacy_matched=sum(len(d["gold"]) for d in old.values()),
        legacy_expanded_fields=sum(len(d["fields"]) for d in legacy),
        holdout_reports=len(holdout),
        holdout_targets=sum(len(d["gold"]) for d in holdout),
        by_metric_status=dict(
            Counter(f["metric_id"] + "/" + f["value_status"] for d in holdout for f in d["gold"])
        ),
        independent_human_reviews=0,
        read_from_originals=originals,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--originals", action="store_true")
    print(json.dumps(check(parser.parse_args().originals), ensure_ascii=False, indent=2))
