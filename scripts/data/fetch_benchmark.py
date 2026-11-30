"""Fetch pinned benchmark originals without overwriting existing bytes or manifests."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from quant_doc2db.evaluation.benchmark import source_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path("."))
    parser.add_argument("--market", choices=("us", "cn", "all"), default="us")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--corpus-dir", type=Path, default=Path("benchmarks/v2"))
    parser.add_argument(
        "--originals-dir",
        type=Path,
        default=os.environ.get("QUANT_DOC2DB_ORIGINALS_DIR"),
        help="Import files matching pinned SHA-256 from a local directory tree.",
    )
    args = parser.parse_args()
    imported: dict[str, Path] = {}
    if args.originals_dir:
        if not args.originals_dir.is_dir():
            parser.error("--originals-dir must name an existing directory")
        for candidate in args.originals_dir.rglob("*"):
            if candidate.is_file() and candidate.suffix.lower() in {
                ".htm",
                ".html",
                ".pdf",
                ".xhtml",
            }:
                with candidate.open("rb") as stream:
                    imported[hashlib.file_digest(stream, "sha256").hexdigest()] = candidate
    corpus_dir = (args.project_root / args.corpus_dir).resolve()
    corpus = json.loads((corpus_dir / "manifest.json").read_text())
    archive = Path(__file__).resolve().parents[2] / "benchmarks/v6"
    archive_cohorts = {
        archive / "blind": [],
        archive / "calibrated": [],
        archive / "confirmation": ["--confirmation"],
        archive / "qualification": ["--qualification"],
        archive / "qualification/caption-audit": ["--qualification"],
    }
    entries = [
        source
        for entry in corpus["documents"]
        for source in (
            [entry]
            + (
                [
                    {
                        **entry,
                        **entry["label_evidence_source"],
                        "document_id": entry["document_id"] + "_label_evidence",
                    }
                ]
                if "label_evidence_source" in entry
                else []
            )
        )
    ]
    for entry in entries:
        if args.market == "us" and entry["market"] != "US_SEC_10K":
            continue
        if args.market == "cn" and entry["market"] != "CN_A_SHARE_PDF":
            continue
        path = source_path(args.project_root, entry["source_path"])
        if path.is_file():
            if hashlib.sha256(path.read_bytes()).hexdigest() != entry["source_sha256"]:
                raise ValueError(f"Existing source hash mismatch: {entry['document_id']}")
            print(f"Verified {entry['document_id']}")
            continue
        if origin := imported.get(entry["source_sha256"]):
            from scripts.benchmarks.archive_holdout import verified_write

            raw_import = origin.read_bytes()
            if hashlib.sha256(raw_import).hexdigest() != entry["source_sha256"]:
                raise ValueError("Local original changed during import")
            verified_write(path, raw_import)
            print(f"Imported {entry['document_id']}")
            continue
        if args.check_only:
            raise FileNotFoundError(f"Missing source: {entry['document_id']}")
        if corpus_dir in archive_cohorts:
            subprocess.run(
                [
                    "uv",
                    "run",
                    "--no-project",
                    "--python",
                    "3.12",
                    "--with",
                    "duckdb==1.4.3",
                    "python",
                    str(Path(__file__).resolve().parents[1] / "benchmarks/archive_holdout.py"),
                    "--directory",
                    str(args.project_root / "artifacts/w53c-v6"),
                    *archive_cohorts[corpus_dir],
                ],
                check=True,
            )
            if hashlib.sha256(path.read_bytes()).hexdigest() != entry["source_sha256"]:
                raise ValueError(f"Restored archive source hash mismatch: {entry['document_id']}")
            print(f"Restored {entry['document_id']}")
            continue
        url = entry["source_url"]
        if urlparse(url).scheme != "https":
            raise ValueError("Only HTTPS source URLs are supported")
        user_agent = os.environ.get("SEC_EDGAR_USER_AGENT")
        if entry["market"] == "US_SEC_10K" and not user_agent:
            raise ValueError(
                "Historical original missing. Supply a local archive with --originals-dir or "
                "run the public mirror study with ./scripts/reproduce_benchmark.sh."
            )
        time.sleep(0.2)
        req = urllib.request.Request(
            url, headers={"User-Agent": user_agent or "quant-doc2db/0.2.5"}
        )
        with urllib.request.urlopen(req, timeout=60) as response:
            raw = response.read()
        if hashlib.sha256(raw).hexdigest() != entry["source_sha256"]:
            raise ValueError(f"Downloaded source hash mismatch: {entry['document_id']}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(raw)
        print(f"Fetched {entry['document_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
