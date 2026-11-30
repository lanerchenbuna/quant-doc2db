"""Rebuild the preregistered SEC sample using a pinned public Parquet shard.

Run with uv run --no-project --with duckdb==1.4.3 python -m scripts.benchmarks.archive_holdout.
The archive content field is the source for all hashes and character offsets.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "benchmarks/v6"


def verified_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(data)
        temp.flush()
        try:
            os.link(temp.name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError(
                    f"Existing file differs from frozen content: {path.name}"
                ) from None


def shard_path(plan: dict[str, Any], directory: Path) -> Path:
    target = directory / "holdout.parquet"
    directory.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        url = (
            f"https://huggingface.co/datasets/{plan['dataset']}/resolve/"
            f"{plan['revision']}/{plan['shard']}?download=true"
        )
        with tempfile.NamedTemporaryFile(dir=directory) as tmp:
            with urllib.request.urlopen(url, timeout=120) as response:
                shutil.copyfileobj(response, tmp)
            tmp.flush()
            tmp.seek(0)
            if hashlib.file_digest(tmp, "sha256").hexdigest() != plan["shard_sha256"]:
                raise ValueError("Downloaded archive checksum mismatch")
            try:
                os.link(tmp.name, target)
            except FileExistsError:
                pass
    with target.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != plan["shard_sha256"]:
            raise ValueError("Local archive checksum mismatch")
    return target


def cover_facts(content: str) -> dict[str, str]:
    # The cover page is independent of the target disclosures.
    try:
        root = ET.fromstring(content.lstrip())
    except ET.ParseError:
        return {}
    names = {
        "DocumentType",
        "EntityFilerCategory",
        "TradingSymbol",
        "DocumentReportingCurrencyISOCode",
    }
    fields: dict[str, str] = {}
    for el in root.iter():
        name = el.get("name", "").removeprefix("dei:")
        if name in names:
            fields.setdefault(name, " ".join("".join(el.itertext()).split()))
    if any("us-gaap:" in el.get("name", "") for el in root.iter()):
        fields["us_gaap"] = "yes"
    if any(el.tag.endswith("}measure") and el.text == "iso4217:USD" for el in root.iter()):
        fields["usd_unit"] = "yes"
    return fields


def rebuild(archive: Path, plan: dict[str, Any], destination: Path) -> dict[str, Any]:
    import importlib

    duckdb = importlib.import_module("duckdb")

    db = duckdb.connect()
    db.execute("SET threads=1")
    cursor = db.execute(
        "SELECT file_row_number, * EXCLUDE (content, text, file_row_number) "
        "FROM read_parquet(?, file_row_number=true) ORDER BY file_row_number",
        [str(archive)],
    )
    columns = [field[0] for field in cursor.description]
    meta = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    candidates: dict[int, dict[str, Any]] = {}
    excluded: dict[str, int] = {}
    log: list[dict[str, Any]] = []
    for index, record in enumerate(meta):
        filed = record["metadata_filing-date"] or ""
        if not "20220101" <= filed <= "20251231":
            excluded["outside_date_range"] = excluded.get("outside_date_range", 0) + 1
            continue
        filer = json.loads(record["metadata_filer"] or "{}")
        company = filer.get("company-data", {}) if isinstance(filer, dict) else {}
        accession = record["metadata_accession-number"]
        cik = str(company.get("cik", "")).zfill(10)
        item: dict[str, Any] = dict(
            row=index,
            accession=accession,
            filed=filed,
            issuer_id=f"CIK:{cik}",
            company=company.get("conformed-name"),
            sic=company.get("assigned-sic"),
        )
        reason = ""
        if item["issuer_id"] in plan["excluded_previous_issuers"]:
            reason = "previous_issuer"
        elif not 2000 <= int(item["sic"] or 0) <= 3999:
            reason = "outside_manufacturing"
        elif filer["filing-values"]["form-type"] != "10-K":
            reason = "other_form"
        if reason:
            log.append({**item, "disposition": reason})
        else:
            candidates[index] = item
    eligible = []
    with tempfile.TemporaryDirectory(dir=destination) as spool:
        result = db.execute(
            "SELECT file_row_number, content FROM read_parquet(?, file_row_number=true) "
            "WHERE file_row_number IN (SELECT unnest(?))",
            [str(archive), list(candidates)],
        )
        while batch := result.fetchmany(4):
            for index, content in batch:
                item = candidates[index]
                cover = cover_facts(content)
                if cover.get("DocumentType") != "10-K" or cover.get("us_gaap") != "yes":
                    reason = "no_original_inline_us_gaap_cover"
                elif cover.get("EntityFilerCategory", "").casefold() != "large accelerated filer":
                    reason = "other_filer_category"
                elif cover.get("DocumentReportingCurrencyISOCode", "USD") != "USD" or not cover.get(
                    "usd_unit"
                ):
                    reason = "other_currency"
                else:
                    raw = content.encode("utf-8")
                    (Path(spool) / str(index)).write_bytes(raw)
                    eligible.append(
                        {
                            **item,
                            "symbol": cover.get("TradingSymbol"),
                            "source_sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    )
                    continue
                log.append({**item, "disposition": reason})
        seen: set[str] = set()
        selected: list[dict[str, Any]] = []
        for item in sorted(eligible, key=lambda r: (-int(r["filed"]), r["accession"])):
            if item["issuer_id"] in seen:
                reason = "duplicate_issuer"
            elif len(selected) == plan.get("remaining", 10):
                reason = "after_cutoff"
            else:
                seen.add(item["issuer_id"])
                filename = item["accession"] + ".htm"
                verified_write(
                    destination / filename, (Path(spool) / str(item["row"])).read_bytes()
                )
                selected.append({**item, "filename": filename})
                reason = "selected"
            log.append({**item, "disposition": reason})
    db.close()
    return {
        "rows": len(meta),
        "excluded_outside_window": excluded,
        "selected": selected,
        "selection_log": sorted(log, key=lambda r: (-int(r["filed"]), r["accession"])),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--directory", type=Path, default=ROOT / "artifacts/w53c-v6")
    p.add_argument(
        "--confirmation",
        action="store_true",
        help="Rebuild the second, prospectively frozen sample from shard three.",
    )
    p.add_argument(
        "--qualification",
        action="store_true",
        help="Rebuild the third sequential, frozen archive sample.",
    )
    args = p.parse_args()
    if args.confirmation or args.qualification:
        folder = BASE / ("qualification" if args.qualification else "confirmation")
        config = json.loads((folder / "selection.json").read_bytes())
        originals = args.directory / "originals"
        originals.mkdir(parents=True, exist_ok=True)
        next_shards = (
            json.loads((folder / "continuation.json").read_bytes())["shards"]
            if args.qualification
            else []
        )
        selected: list[dict[str, Any]] = []
        logs = []
        for number, spec in enumerate([config, *next_shards], 3):
            cfg = {
                **config,
                **spec,
                "remaining": 10 - len(selected),
                "excluded_previous_issuers": [
                    *config["excluded_previous_issuers"],
                    *[r["issuer_id"] for r in selected],
                ],
            }
            receipt = rebuild(shard_path(cfg, args.directory / f"shard-{number}"), cfg, originals)
            if not args.qualification:
                break
            selected.extend({**r, "shard": number} for r in receipt["selected"])
            logs.append({"shard": number, **receipt})
            if len(selected) == 10:
                break
        if args.qualification:
            receipt = {"selected": selected, "shards": logs}
        if len(receipt["selected"]) != 10:
            raise ValueError("Sequential archive sample incomplete")
        verified_write(
            folder / "receipt.json",
            (json.dumps(receipt, indent=2, ensure_ascii=False) + "\n").encode(),
        )
        print(f"Verified ten {folder.name} issuers.")
        return
    plan = json.loads((BASE / "selection.json").read_bytes())
    originals = args.directory / "originals"
    originals.mkdir(parents=True, exist_ok=True)
    shards = [plan] + json.loads((BASE / "continuation.json").read_bytes())["shards"]
    chosen: list[str] = []
    for number, shard in enumerate(shards, 1):
        directory = args.directory if number == 1 else args.directory / f"shard-{number}"
        config = {
            **plan,
            **shard,
            "remaining": 10 - len(chosen),
            "excluded_previous_issuers": [*plan["excluded_previous_issuers"], *chosen],
        }
        receipt = rebuild(shard_path(config, directory), config, originals)
        content = (json.dumps(receipt, indent=2, ensure_ascii=False) + "\n").encode()
        name = "selection-receipt.json" if number == 1 else f"selection-receipt-{number}.json"
        verified_write(BASE / name, content)
        chosen.extend(s["issuer_id"] for s in receipt["selected"])
        print(f"Verified {len(chosen)}/10 distinct issuers after shard {number}.", flush=True)
        if len(chosen) == 10:
            return
    raise ValueError("Registered shards exhausted before reaching ten issuers")


if __name__ == "__main__":
    main()
