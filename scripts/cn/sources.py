"""Freeze the registered CNINFO issuer sample and restore its hash-pinned annual reports."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
STUDY = ROOT / "benchmarks/cn_research"
WORK = ROOT / "artifacts/cn-research"
ZONE = ZoneInfo("Asia/Shanghai")
API = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
STATIC = "https://static.cninfo.com.cn/"
Record = dict[str, Any]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(path: Path) -> Any:
    return json.loads(path.read_bytes())


def freeze(path: Path, obj: Any) -> None:
    data = (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError(f"Frozen record changed: {path}")
        return
    with path.open("xb") as out:
        out.write(data)


def download(url: str, target: Path, form: dict[str, str] | None = None) -> bytes:
    if target.exists():
        return target.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent) as tmp:
        args = [
            "curl",
            "-fsSL",
            "--retry",
            "3",
            "--retry-all-errors",
            "--connect-timeout",
            "12",
            "--max-time",
            "120",
            "-H",
            "User-Agent: Mozilla/5.0",
            "-H",
            "Referer: https://www.cninfo.com.cn/",
        ]
        if form is not None:
            args.extend(["--data", urlencode(form)])
        subprocess.run([*args, url, "-o", tmp.name], check=True)
        data = Path(tmp.name).read_bytes()
        if form is not None:
            if not isinstance(json.loads(data).get("announcements"), list):
                raise ValueError("Invalid announcement catalogue")
        elif not data.startswith(b"%PDF-") or b"%%EOF" not in data[-65536:]:
            raise ValueError(f"Incomplete PDF for {url}")
        try:
            os.link(tmp.name, target)
        except FileExistsError:
            if target.read_bytes() != data:
                raise ValueError(f"Concurrent source revision: {target.name}") from None
    return data


def query(key: str, fields: dict[str, str], *, max_pages: int | None = None) -> list[Record]:
    rows = []
    page = 1
    while True:
        form = dict(column="szse", tabName="fulltext", pageSize="30", isHLtitle="false")
        form.update(fields, pageNum=str(page))
        raw = download(API, WORK / "catalog" / key / f"{page}.json", form)
        result = json.loads(raw)
        rows.extend(result["announcements"])
        if page * 30 >= result["totalAnnouncement"] or (max_pages and page >= max_pages):
            return rows
        if not result["announcements"]:
            raise ValueError(f"Incomplete catalogue {key} at page {page}")
        page += 1


def metadata(row: Record) -> Record:
    path = row["adjunctUrl"]
    if not re.fullmatch(r"finalpage/[\d-]+/[0-9]+\.pdf", path, re.I):
        raise ValueError(f"Unexpected source path: {path}")
    day = datetime.fromtimestamp(row["announcementTime"] / 1000, UTC).astimezone(ZONE).date()
    code = row["secCode"]
    aid = row["announcementId"]
    return dict(
        code=code,
        name=row["secName"],
        announcement_id=aid,
        title=row["announcementTitle"],
        exchange="SH" if code.startswith("6") else "SZ",
        date=day.isoformat(),
        precision="date",
        public_available_at=f"{day + timedelta(days=1)}T00:00:00+08:00",
        announcement_time_ms=row["announcementTime"],
        disclosure_url=f"https://www.cninfo.com.cn/new/disclosure/detail?stockCode={code}&announcementId={aid}",
        source_url=STATIC + path,
    )


def select() -> None:
    p = read(STUDY / "protocol.json")
    jobs = [(s, y) for s in p["industries"] for y in p["fiscal_years"]]

    def catalogue(pair: tuple[str, int]) -> tuple[str, int, list[Record]]:
        s, y = pair
        rows = query(
            f"{s}-{y}",
            {
                "category": "category_ndbg_szsh;",
                "trade": s + ";",
                "seDate": f"{y + 1}-01-01~{y + 1}-05-31",
            },
        )
        return s, y, rows

    pool: dict[str, dict[str, dict[int, Record]]] = defaultdict(lambda: defaultdict(dict))
    log: list[Record] = []
    with ThreadPoolExecutor(max_workers=3) as ex:
        for s, y, rows in ex.map(catalogue, jobs):
            for row in sorted(rows, key=lambda r: (r["announcementTime"], r["announcementId"])):
                code = row["secCode"]
                title = re.sub(r"<[^>]+>|\s+", "", row["announcementTitle"])
                reason = ""
                if not re.fullmatch(r"(?:00|30|60|68)\d{4}", code):
                    reason = "outside_sh_sz_a"
                elif code in p["excluded_codes"]:
                    reason = "previous_issuer"
                elif (
                    not re.search(rf"{y}年?(?:度)?年?度?报告(?:全文)?$", title) or "半年度" in title
                ):
                    reason = "not_initial_full_annual"
                elif y in pool[s][code]:
                    reason = "duplicate_annual_announcement"
                else:
                    pool[s][code][y] = metadata(row)
                log.append(
                    dict(
                        industry=s,
                        year=y,
                        code=code,
                        title=title,
                        id=row["announcementId"],
                        disposition=reason or "candidate",
                    )
                )
    selected = []
    ranks = []
    used: set[str] = set()
    for industry in p["industries"]:
        eligible = [c for c, v in pool[industry].items() if set(v) == set(p["fiscal_years"])]
        ordered = sorted(eligible, key=lambda c: digest((p["seed"] + "|" + c).encode()))
        count = 0
        for code in ordered:
            chosen = code not in used and count < p["per_industry"]
            split = ("development" if count % 2 == 0 else "holdout") if chosen else None
            ranks.append(
                dict(
                    industry=industry,
                    code=code,
                    rank_sha256=digest((p["seed"] + "|" + code).encode()),
                    split=split,
                )
            )
            if not chosen:
                continue
            used.add(code)
            count += 1
            for year, meta in sorted(pool[industry][code].items()):
                selected.append(
                    dict(
                        **meta,
                        industry=industry,
                        year=year,
                        split=split,
                        document_id=f"cn_{code}_{year}",
                    )
                )
        if count != p["per_industry"]:
            raise ValueError(f"{industry}: only {count} eligible issuers")
    pages = {
        str(k.relative_to(WORK / "catalog")): digest(k.read_bytes())
        for s, y in jobs
        for k in sorted((WORK / "catalog" / f"{s}-{y}").glob("*.json"))
    }
    missing = [
        dict(industry=s, code=c, available_years=sorted(v), reason="missing_year")
        for s, issuers in pool.items()
        for c, v in issuers.items()
        if len(v) != 2
    ]
    freeze(
        STUDY / "selection.json",
        dict(
            protocol_sha256=digest((STUDY / "protocol.json").read_bytes()),
            raw_page_hashes=pages,
            rankings=ranks,
            excluded_incomplete=missing,
            announcements=log,
        ),
    )
    freeze(STUDY / "filings.json", selected)
    print(f"Frozen {len(selected)} filings from {len(used)} issuers")


def pdf_path(row: Record, folder: str) -> Path:
    aid = str(row["announcement_id"])
    if not re.fullmatch(r"\d+", aid) or not re.fullmatch(
        rf"https://static\.cninfo\.com\.cn/finalpage/[\d-]+/{aid}\.pdf", row["source_url"], re.I
    ):
        raise ValueError("Invalid CNINFO original reference")
    return WORK / folder / (aid + ".pdf")


def source_file(row: Record) -> Path:
    return pdf_path(row, "originals")


def correction_chains() -> list[Record]:
    return [
        *read(STUDY / "corrections.json")["chains"],
        *read(STUDY / "segment-correction.json")["chains"],
    ]


def restore_corrections() -> None:
    sources = {}
    for chain in correction_chains():
        for row in [chain["notice"], *(v["source"] for v in chain["versions"])]:
            sources[row["announcement_id"]] = row
    for row in sources.values():
        if digest(download(row["source_url"], pdf_path(row, "corrections"))) != row["sha256"]:
            raise ValueError(f"Correction source changed: {row['announcement_id']}")
    print(f"Verified {len(sources)} original, notice and revised PDFs")


def restore() -> None:
    rows = read(STUDY / "filings.json")
    pinned = read(STUDY / "sources.json") if (STUDY / "sources.json").exists() else {}

    def acquire(row: Record) -> tuple[str, Record]:
        url = row["source_url"]
        if not re.fullmatch(
            r"https://static\.cninfo\.com\.cn/finalpage/[\d-]+/\d+\.pdf", url, re.I
        ):
            raise ValueError("Untrusted source URL")
        data = download(url, source_file(row))
        result = dict(sha256=digest(data), bytes=len(data))
        key = row["document_id"]
        if pinned and result != pinned[key]:
            raise ValueError(f"Source changed: {key}")
        return key, result

    pilot = [x for x in rows if x["split"] == "development"][:4]
    for r in pilot:
        acquire(r)
    with ThreadPoolExecutor(max_workers=4) as ex:
        receipts = dict(ex.map(acquire, rows))
    freeze(STUDY / "sources.json", receipts)
    print(f"Verified {len(receipts)} original PDFs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = {"select": select, "restore": restore, "restore-corrections": restore_corrections}
    parser.add_argument("action", choices=list(actions))
    args = parser.parse_args()
    actions[args.action]()
