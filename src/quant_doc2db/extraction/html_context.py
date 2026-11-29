"""Bind visible filing-wide table conventions to already-grounded HTML cells."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import defaultdict

from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    TextSpanRef,
)
from quant_doc2db.extraction.html_sections import _safe_id

_SECTION = (1, "sec_filing_conventions")
_ROSTER = re.compile(r"\b(?:reportable|operating) segments(?:,? as follows)?\s*:\s*$", re.I)
_ITEM = re.compile(r"^(?:and\s*)?\(?(\d{1,2})[.)]\s*(.*)$", re.I)
_DEFINITION = re.compile(r"([A-Z][\w ,&’'/-]{1,100}?)\s+\(([A-Za-z][\w &/-]{1,30})\)(?=[,. ;]|$)")
_DECLARATION = re.compile(
    r"(?:^|(?<=\.)[ \t]+)(?:unless otherwise (?:noted|stated|indicated),\s*)?"
    r"(tabular dollars are\b[^.\n]*)",
    re.I | re.M,
)
_SCALE = re.compile(
    r"tabular dollars are (?:presented |stated |expressed )?(in (?:millions|thousands))"
    r"(?:,? except per[- ]share (?:amounts|data))?\s*$",
    re.I,
)
_LOCAL_UNIT = re.compile(
    r"\b(?:thousands?|millions?|billions?|in dollars|in units|unscaled|euros?|yuan|"
    r"CAD|AUD|HKD|CNY|EUR|GBP)\b|(?:000['’]?s)\b",
    re.I,
)


def _visible_prose(xhtml: str) -> str:
    # SEC originals are XHTML. Unsupported markup provides no supplemental evidence.
    try:
        root = ET.fromstring(xhtml)
    except ET.ParseError:
        return ""
    chunks: list[str] = []

    pending: list[ET.Element | str] = [root]
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            chunks.append(node)
            continue
        if node.tail:
            pending.append(node.tail)
        tag = node.tag.rsplit("}", 1)[-1].lower()
        style = re.sub(r"\s+", "", node.get("style", "").lower())
        if (
            tag in {"table", "head", "header", "hidden", "script", "style", "context", "unit"}
            or "hidden" in node.attrib
            or node.get("aria-hidden", "").lower() == "true"
            or "display:none" in style
            or "visibility:hidden" in style
        ):
            continue
        if node.text:
            chunks.append(node.text)
        if tag in {"div", "p", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6"}:
            pending.append("\n")
        pending.extend(reversed(node))

    lines = (" ".join(line.split()) for line in "".join(chunks).splitlines())
    return "\n".join(line for line in lines if line)


def _column_bound(obs: DimensionalObservation, sections: dict[tuple[int, str], str]) -> bool:
    """Require the exact, adjacent header and value lines in the same routed table."""
    if obs.raw_value is None:
        return False
    for ref in obs.span_evidence:
        section = sections.get((ref.physical_page, ref.section_id), "")
        if section[ref.char_start : ref.char_end] != ref.verbatim_quote:
            continue
        row = ref.verbatim_quote
        if "\n" in row or "|" not in row or section.count(row) != 1:
            continue
        lines = section.splitlines()
        if row not in lines or lines.index(row) == 0:
            continue
        header = lines[lines.index(row) - 1]
        if not any(
            h.section_id == ref.section_id
            and h.physical_page == ref.physical_page
            and header in h.verbatim_quote.splitlines()
            and section[h.char_start : h.char_end] == h.verbatim_quote
            for h in obs.span_evidence
        ):
            continue
        labels = [s.strip() for s in header.split("|")]
        values = [s.strip() for s in row.split("|")]
        if len(values) == len(labels) + 1 and labels.count(obs.member_label) == 1:
            if values[1 + labels.index(obs.member_label)] == obs.raw_value:
                return True
    return False


def _definitions(prose: str) -> dict[str, dict[str, tuple[int, str]]]:
    names: dict[str, dict[str, tuple[int, str]]] = defaultdict(dict)
    next_number = 0
    for row in re.finditer(r"[^\n]+", prose):
        line = row[0]
        if _ROSTER.search(line):
            next_number = 1
            continue
        item = _ITEM.match(line)
        if not next_number or not item or int(item[1]) != next_number:
            next_number = 0
            continue
        next_number += 1
        match = _DEFINITION.match(item[2])
        if match:
            start = row.start() + item.start(2) + match.start()
            names[match[2]].setdefault(match[1], (start, match[0]))
    return names


def bind_html_conventions(
    bundle: DimensionalFactBundle, sections: dict[tuple[int, str], str], xhtml: str
) -> tuple[DimensionalFactBundle, dict[tuple[int, str], str]]:
    """Read exact issuer-defined names and units. Never consult tags, gold or anchor values."""
    if _SECTION in sections:
        return bundle, sections
    prose = _visible_prose(xhtml)
    names = _definitions(prose)
    declarations = list(_DECLARATION.finditer(prose))
    unit = None
    raw_unit = bundle.raw_unit
    bare_dollars = (raw_unit or "").casefold() in {"", "$", "usd", "dollars"}
    if declarations and bundle.currency == "USD" and bare_dollars:
        matches = [_SCALE.fullmatch(d[1]) for d in declarations]
        scales = {m[1].casefold() if m else None for m in matches}
        if (
            len(scales) == 1
            and None not in scales
            and not any(_LOCAL_UNIT.search(s) for s in sections.values())
        ):
            unit = declarations[0]
            raw_unit = next(iter(scales))

    def span(start: int, quote: str) -> TextSpanRef:
        return TextSpanRef(
            document_version_id=bundle.document_version_id,
            physical_page=_SECTION[0],
            section_id=_SECTION[1],
            char_start=start,
            char_end=start + len(quote),
            verbatim_quote=quote,
        )

    # A bundle-wide unit can only apply when all its observed amounts are tabular.
    observed = [o for o in bundle.observations if o.value_status == "observed"]
    if unit and (not observed or not all(_column_bound(o, sections) for o in observed)):
        unit, raw_unit = None, bundle.raw_unit

    local_units: dict[str, TextSpanRef] = {}
    for o in observed:
        for ref in o.span_evidence:
            text = sections.get((ref.physical_page, ref.section_id), "")
            if text[ref.char_start : ref.char_end] != ref.verbatim_quote:
                continue
            headers = list(
                re.finditer(
                    r"(?im)^(?:net sales|revenues?) \((millions|thousands)\) \| [^\n]+$",
                    text[: ref.char_start],
                )
            )
            if len(headers) != 1:
                continue
            h = headers[0]
            between = text[h.end() : ref.char_start]
            if any(_LOCAL_UNIT.search(line) for line in between.splitlines()):
                continue
            local_units[o.item_id] = TextSpanRef(
                document_version_id=bundle.document_version_id,
                physical_page=ref.physical_page,
                section_id=ref.section_id,
                char_start=h.start(1),
                char_end=h.end(1),
                verbatim_quote=h[1],
            )
    scales_local = {s.verbatim_quote.casefold() for s in local_units.values()}
    if (
        len(local_units) != len(observed)
        or len(scales_local) != 1
        or bundle.currency != "USD"
        or not (
            bare_dollars
            or (bundle.raw_unit or "").casefold()
            in {"(millions)", "(thousands)", "net sales (millions)", "net sales (thousands)"}
        )
    ):
        local_units.clear()
    elif local_units:
        raw_unit = next(iter(scales_local))
    result = []
    for obs in bundle.observations:
        extra = []
        if obs.item_id in local_units:
            extra.append(local_units[obs.item_id])
        label = obs.member_label
        key = obs.member_key
        candidates = names.get(label, {})
        if (
            len(candidates) == 1
            and obs.semantic_role == "operating_segment"
            and _column_bound(obs, sections)
        ):
            label, (start, quote) = next(iter(candidates.items()))
            key = _safe_id(label)
            extra.append(span(start, quote))
        if unit and obs.value_status == "observed":
            extra.append(span(unit.start(1), unit[1]))
        if extra:
            obs = obs.model_copy(
                update={
                    "member_label": label,
                    "member_key": key,
                    "span_evidence": (*obs.span_evidence, *extra),
                }
            )
        result.append(obs)
    if result == list(bundle.observations):
        return bundle, sections
    return bundle.model_copy(update={"observations": tuple(result), "raw_unit": raw_unit}), {
        **sections,
        _SECTION: prose,
    }
