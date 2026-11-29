"""W0.2 dataset integrity checks, with a separate human-adjudication gate."""

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from quant_doc2db.application.annotation import digest, validate_adjudication


def check_dataset(
    root: Path, *, metadata_only: bool = False, require_adjudicated: bool = False
) -> dict[str, Any]:
    if metadata_only and require_adjudicated:
        raise ValueError("gold check requires original PDF bytes")
    manifest = json.loads((root / "manifest.json").read_text())
    documents = manifest["documents"]
    mappings = json.loads((root / "issuer_mapping.json").read_text())["issuers"]
    by_issuer = {item["issuer_id"]: item for item in mappings}
    if len(by_issuer) != len(mappings):
        raise ValueError("duplicate issuer mapping")
    if len({d["document_id"] for d in documents}) != len(documents):
        raise ValueError("duplicate document identity")
    if len({d["sha256"] for d in documents}) != len(documents):
        raise ValueError("duplicate bytes must not inflate sample count")
    positives = [d for d in documents if d["group"] == "in_scope"]
    negatives = [d for d in documents if d["group"] == "negative"]
    if len(positives) < 20 or len(negatives) < 1:
        raise ValueError("need 20 in-scope documents and negatives")
    for doc in documents:
        if doc["group"] not in {"in_scope", "negative"}:
            raise ValueError("unknown sample group")
        if doc["status"] != "downloaded" or not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"]):
            raise ValueError("missing source bytes/hash")
        if doc["split"] != "development":
            raise ValueError("W0.2 working corpus is development only")
        host = urlparse(doc["source_url"]).hostname
        if host not in {"static.cninfo.com.cn", "www.hkexnews.hk", "www1.hkexnews.hk"}:
            raise ValueError("unexpected source host")
        if doc["issuer_id"] not in by_issuer:
            raise ValueError("unmapped issuer")
        observations = by_issuer[doc["issuer_id"]]["observations"]
        if not any(
            o["document_id"] == doc["document_id"]
            and o["sha256"] == doc["sha256"]
            and o["security_code"] == doc["security_code"]
            and o["exchange"] == doc["exchange"]
            for o in observations
        ):
            raise ValueError("issuer mapping lacks bound source observation")
        path = (root / doc["local_path"]).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError("source path escapes dataset root")
        if doc["page_count"] < 1 or (doc["group"] == "in_scope" and not doc["candidate_pages"]):
            raise ValueError("missing PDF inspection/candidate pages")
        if not metadata_only:
            raw = path.read_bytes()
            if len(raw) != doc["byte_length"] or digest(raw) != doc["sha256"]:
                raise ValueError("source bytes changed")
            if not raw.startswith(b"%PDF-"):
                raise ValueError("source is not a PDF")
    if require_adjudicated:
        roster = json.loads((root / "reviewer_roster.json").read_text())
        if len(set(roster["reviewers"])) < 2 or not roster["adjudicators"]:
            raise ValueError("two human reviewers and an adjudicator have not been assigned")
        for doc in documents:
            stem = doc["document_id"] + ".json"
            validate_adjudication(
                (root / "reviews/a" / stem).read_bytes(),
                (root / "reviews/b" / stem).read_bytes(),
                (root / "adjudications" / stem).read_bytes(),
                document_id=doc["document_id"],
                source_sha256=doc["sha256"],
                issuer_id=doc["issuer_id"],
                page_count=doc["page_count"],
                reviewers=set(roster["reviewers"]),
                adjudicators=set(roster["adjudicators"]),
                expected_route="in_scope" if doc["group"] == "in_scope" else "out_of_scope",
                report_period_end=doc["report_period_end"],
            )
    return {
        "status": "integrity_checks_passed",
        "in_scope": len(positives),
        "negative": len(negatives),
        "raw_bytes_checked": not metadata_only,
        "adjudication_records_checked": require_adjudicated,
        "human_semantic_audit": "requires_data_owner_verification",
    }
