"""Resolve a locally available, explicitly incorporated inline-XBRL annual report."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from uuid import UUID, uuid5

from quant_doc2db.anchoring.ixbrl import AnchorParseError, InlineXBRLAnchorAdapter
from quant_doc2db.contracts.generalized import StructuredAnchorSet


def read_sec_filing(
    path: Path, primary: str, uid: UUID, issuer: str
) -> tuple[StructuredAnchorSet, str, dict[str, str]]:
    try:
        return (
            InlineXBRLAnchorAdapter.parse_text(primary, document_version_id=uid, issuer_id=issuer),
            primary,
            {},
        )
    except AnchorParseError as exc:
        if exc.reason_code != "IXBRL_NO_SUPPORTED_ANCHOR_FACTS":
            raise
    links = set()
    for href, body in re.findall(
        r'<a\b[^>]*?\bhref=["\']([^"\']+)["\'][^>]*>(.*?)</a>', primary, re.I | re.S
    ):
        caption = re.sub("<[^>]+>", "", body).strip()
        if re.fullmatch(
            r"Annual Report to (?:Security Holders|Shareholders|Stockholders)", caption, re.I
        ):
            if re.fullmatch(r"[\w.-]+\.html?", href, re.I):
                links.add(href)
    if len(links) != 1:
        raise AnchorParseError("IXBRL_NO_SUPPORTED_ANCHOR_FACTS")
    sibling = path.parent / links.pop()
    if sibling.is_symlink() or not sibling.is_file():
        raise AnchorParseError("INCORPORATED_ANNUAL_REPORT_MISSING")
    raw = sibling.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8")
    anchors = InlineXBRLAnchorAdapter.parse_text(
        text, document_version_id=uuid5(uid, sha), issuer_id=issuer, resource_document=primary
    )
    return anchors, text, {"filename": sibling.name, "sha256": sha}
