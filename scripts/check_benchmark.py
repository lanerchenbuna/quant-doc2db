"""Check frozen benchmark metadata, and optionally read every label span from originals."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pdfplumber

from quant_doc2db.evaluation.benchmark import load_corpus, source_path


def check_span(text: str, span: dict[str, Any]) -> None:
    start, end = span["char_start"], span["char_end"]
    if not 0 <= start < end <= len(text) or text[start:end] != span["verbatim_quote"]:
        raise ValueError("BENCHMARK_LABEL_SPAN_MISMATCH")


def check_selection(directory: Path, entries: list[dict[str, Any]], corpus_hash: str) -> None:
    if directory.name in {"calibrated", "caption-audit"}:
        if directory.name == "calibrated":
            ledger = json.loads((directory.parent / "label-erratum.json").read_bytes())
            original = directory.parent / "blind/manifest.json"
            old_hash, new_hash = ledger["prior_manifest_sha256"], ledger["amended_manifest_sha256"]
        else:
            ledger = json.loads((directory.parent / "caption-erratum.json").read_bytes())
            original = directory.parent / "manifest.json"
            old_hash, new_hash = ledger["frozen_manifest_sha256"], ledger["audited_manifest_sha256"]
        if hashlib.sha256(original.read_bytes()).hexdigest() != old_hash or corpus_hash != new_hash:
            raise ValueError("BENCHMARK_ERRATUM_MANIFEST_MISMATCH")
        return
    if (
        directory.name in {"confirmation", "qualification"}
        and (directory / "protocol.json").exists()
    ):
        protocol = json.loads((directory / "protocol.json").read_bytes())
        selection = json.loads((directory / "selection.json").read_bytes())
        receipts = json.loads((directory / "receipt.json").read_bytes())["selected"]
        if (
            "continuation_sha256" in protocol
            and hashlib.sha256((directory / "continuation.json").read_bytes()).hexdigest()
            != protocol["continuation_sha256"]
        ):
            raise ValueError("SELECTION_CONTINUATION_MISMATCH")
        excluded = set(selection["excluded_previous_issuers"])
        if (
            protocol["manifest_sha256"] != corpus_hash
            or any(
                hashlib.sha256((directory / filename).read_bytes()).hexdigest() != protocol[key]
                for filename, key in (
                    ("selection.json", "selection_sha256"),
                    ("receipt.json", "receipt_sha256"),
                )
            )
            or len({r["issuer_id"] for r in receipts}) != 10
            or len(entries) != 10
            or any(r["issuer_id"] in excluded for r in entries)
            or [(r["issuer_id"], r["source_sha256"], r["accession"]) for r in receipts]
            != [(r["issuer_id"], r["source_sha256"], r["accession"]) for r in entries]
        ):
            raise ValueError("CONFIRMATION_SELECTION_MISMATCH")
        return
    folder = directory.parent
    protocol_path = folder / "protocol.json"
    if not protocol_path.is_file() or directory.name != "blind":
        return
    protocol = json.loads(protocol_path.read_bytes())
    raw = (folder / "selection.json").read_bytes()
    selection = json.loads(raw)
    if selection.get("schema_version") == "prospective_archive_selection.v1":
        if (
            protocol["label_sha256"] != corpus_hash
            or hashlib.sha256(raw).hexdigest() != protocol["selection_sha256"]
        ):
            raise ValueError("BENCHMARK_FROZEN_SELECTION_MISMATCH")
        for name, checksum in protocol["selection_files"].items():
            if hashlib.sha256((folder / name).read_bytes()).hexdigest() != checksum:
                raise ValueError("BENCHMARK_ARCHIVE_RECEIPT_MISMATCH")
        records = [
            row
            for name in (
                "selection-receipt.json",
                "selection-receipt-2.json",
                "selection-receipt-3.json",
            )
            for row in json.loads((folder / name).read_bytes())["selected"]
        ]
        frozen = [(r["issuer_id"], r["source_sha256"], r["accession"]) for r in records]
        if (
            len(frozen) != 10
            or len({r[0] for r in frozen}) != 10
            or any(r[0] in selection["excluded_previous_issuers"] for r in frozen)
            or frozen != [(e["issuer_id"], e["source_sha256"], e["accession"]) for e in entries]
        ):
            raise ValueError("BENCHMARK_FROZEN_SELECTION_MISMATCH")
        return
    download = json.loads((folder / "download.json").read_bytes())
    expected = [row["cik"] for row in selection["candidates"]]
    issuers = [f"CIK:{cik:010}" for cik in expected]
    if (
        protocol["label_sha256"] != corpus_hash
        or hashlib.sha256(raw).hexdigest() != protocol["selection_sha256"]
        or protocol["selection_sha256"] != download["selection_sha256"]
        or len(set(expected)) != len(expected)
        or set(issuers).intersection(selection["development_issuers"])
        or issuers != [e["issuer_id"] for e in entries]
        or expected != [r["cik"] for r in download["records"]]
        or [e["source_sha256"] for e in entries]
        != [r.get("source_sha256") for r in download["records"]]
    ):
        raise ValueError("BENCHMARK_FROZEN_SELECTION_MISMATCH")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path("."))
    parser.add_argument("--metadata-only", action="store_true")
    parser.add_argument("--corpus-dir", type=Path, default=None)
    args = parser.parse_args()
    entries, fingerprint, _ = load_corpus(args.project_root, "all", args.corpus_dir)
    if args.corpus_dir:
        check_selection(args.corpus_dir, entries, fingerprint)
    fields = headers = 0
    for entry in entries:
        fields += len(entry["gold"])
        headers += sum(bool(g.get("header_span")) for g in entry["gold"])
        if args.metadata_only:
            continue
        path = source_path(args.project_root, entry["source_path"])
        if entry["market"] == "US_SEC_10K":
            if extra := entry.get("label_evidence_source"):
                path = source_path(args.project_root, extra["source_path"])
                if hashlib.sha256(path.read_bytes()).hexdigest() != extra["source_sha256"]:
                    raise ValueError("BENCHMARK_LABEL_EVIDENCE_SOURCE_MISMATCH")
            text = path.read_text(encoding="utf-8")
            if entry.get("printed_total_span"):
                check_span(text, entry["printed_total_span"])
            for gold in entry["gold"]:
                check_span(text, gold["source_span"])
                for key in (
                    "sign_span",
                    "header_span",
                    "alias_source_span",
                    "alias_amount_span",
                    "alias_year_span",
                ):
                    if gold.get(key):
                        check_span(text, gold[key])
        else:
            with pdfplumber.open(path) as pdf:
                pages: dict[int, str] = {}
                for gold in entry["gold"]:
                    for name in ("source_span", "header_span"):
                        span = gold.get(name)
                        if span is None:
                            continue
                        page = span["physical_page"]
                        if page not in pages:
                            pages[page] = pdf.pages[page - 1].extract_text() or ""
                        check_span(pages[page], span)
    print(
        f"Verified {len(entries)} filings, {fields} fields, {headers} header spans; "
        f"original_readback={not args.metadata_only}; corpus_sha256={fingerprint}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
