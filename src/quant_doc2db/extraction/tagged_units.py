"""Recover a missing display scale from the original tagged cells of a grounded SEC row."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from uuid import uuid4

from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    StructuredAnchorSet,
    TextSpanRef,
)
from quant_doc2db.extraction.html_sections import (
    _HIDDEN_DIV_RE,
    _TABLE_RE,
    _TR_RE,
    HtmlSegmentSectionExtractor,
    _clean_cell_text,
)

_FACT = re.compile(r"<ix:nonFraction\b([^>]*)>(.*?)</ix:nonFraction>", re.I | re.S)
_ATTR = re.compile(r"""([\w:]+)\s*=\s*["']([^"']*)["']""")
_UNITS = {"3": "USD thousands", "6": "USD millions"}
_SECTION = (1, "ixbrl_filing")


def bind_tagged_units(
    bundle: DimensionalFactBundle,
    sections: dict[tuple[int, str], str],
    xhtml: str,
    anchors: StructuredAnchorSet,
) -> tuple[DimensionalFactBundle, dict[tuple[int, str], str]]:
    """Require a single common scale and independent readback for every observed amount."""
    if bundle.currency != "USD" or (bundle.raw_unit or "").strip().lower() not in {
        "",
        "usd",
        "$",
        "dollars",
    }:
        return bundle, sections
    observed = [o for o in bundle.observations if o.value_status == "observed"]
    if (
        not observed
        or anchors.document_version_id != bundle.document_version_id
        or anchors.issuer_id != bundle.issuer_id
        or anchors.currency != bundle.currency
    ):
        return bundle, sections
    wanted: dict[int, dict[str, list[tuple[str, str]]]] = {}
    for obs in observed:
        for span in obs.span_evidence:
            text = sections.get((span.physical_page, span.section_id), "")
            if (
                span.section_id != f"sec_segment_table_{span.physical_page}"
                or text[span.char_start : span.char_end] != span.verbatim_quote
            ):
                continue
            for line in span.verbatim_quote.splitlines():
                # Only bind a vertical row to its own printed caption.
                if line.split(" | ")[0] == obs.member_label and obs.raw_value:
                    wanted.setdefault(span.physical_page, {}).setdefault(line, []).append(
                        (obs.item_id, obs.raw_value)
                    )
    if not wanted:
        return bundle, sections
    try:
        root = ET.fromstring(xhtml)
    except ET.ParseError:
        return bundle, sections
    unit_ids = {
        u.get("id")
        for u in root.findall(".//{*}unit")
        if len(u) == 1
        and u[0].tag.endswith("}measure")
        and (u[0].text or "").strip() == f"iso4217:{bundle.currency}"
    }
    period_contexts = {
        f.provenance_locator.removeprefix("ixbrl://").partition("#")[0]
        for f in anchors.facts
        if f.period_start == bundle.period_start and f.period_end == bundle.period_end
    }
    proofs: dict[str, set[tuple[str, TextSpanRef]]] = {}
    visible = _HIDDEN_DIV_RE.sub(lambda match: " " * len(match[0]), xhtml)
    for page, table in enumerate(_TABLE_RE.finditer(visible), 1):
        if page not in wanted:
            continue
        for row in _TR_RE.finditer(table[1]):
            rendered = HtmlSegmentSectionExtractor._render_single_table(row[0])
            if rendered not in wanted[page]:
                continue
            for item_id, printed in wanted[page][rendered]:
                # Repeated numbers in different year columns cannot identify a single cell.
                if rendered.split(" | ")[1:].count(printed) != 1:
                    continue
                matched = [
                    f
                    for f in _FACT.finditer(row[0])
                    if _clean_cell_text(f[2]) == printed.strip("()")
                ]
                if len(matched) != 1:
                    continue
                fact = matched[0]
                attrs = dict(_ATTR.findall(fact[1]))
                scale = attrs.get("scale", "")
                if (
                    scale not in _UNITS
                    or attrs.get("unitRef") not in unit_ids
                    or attrs.get("contextRef") not in period_contexts
                ):
                    continue
                start = table.start(1) + row.start() + fact.start()
                quote = xhtml[start : start + len(fact[0])]
                if quote != fact[0]:
                    continue
                proof = TextSpanRef(
                    document_version_id=bundle.document_version_id,
                    physical_page=1,
                    section_id=_SECTION[1],
                    char_start=start,
                    char_end=start + len(quote),
                    verbatim_quote=quote,
                )
                proofs.setdefault(item_id, set()).add((_UNITS[scale], proof))
    if any(len(proofs.get(o.item_id, ())) != 1 for o in observed):
        return bundle, sections
    scales = {scale for items in proofs.values() for scale, _ in items}
    if len(scales) != 1:
        return bundle, sections
    observations = tuple(
        o.model_copy(update={"span_evidence": (*o.span_evidence, next(iter(proofs[o.item_id]))[1])})
        if o.item_id in proofs
        else o
        for o in bundle.observations
    )
    child = bundle.model_copy(
        update={
            "raw_unit": scales.pop(),
            "observations": observations,
            "parent_bundle_version_id": bundle.bundle_version_id,
            "bundle_version_id": uuid4(),
        }
    )
    return child, {**sections, _SECTION: xhtml}
