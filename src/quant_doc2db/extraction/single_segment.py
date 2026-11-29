"""Read affirmative single-segment declarations inside the current issuer's tagged note."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from uuid import uuid4

from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    TextSpanRef,
)
from quant_doc2db.extraction.html_sections import _HIDDEN_DIV_RE, _clean_cell_text

DECLARATION = re.compile(
    r"\b(?:the (?:company|group)|we) (?:operates?|is (?:operated and )?managed|has|have|"
    r"view our operations and manage our business)"
    r" (?:as |in |under )?(?:a single|one) (?:(?:operating and reportable|operating|"
    r"reportable|reporting|business) )?segment\b",
    re.I,
)
_SECTION = (1, "sec_single_segment")
_SPACE = r"(?:\s|&#(?:160|xa0);|&nbsp;|</?(?:span|b|i|strong|ix:nonFraction)\b[^>]*>)*"


def _note_ranges(xhtml: str, current: set[str | None]) -> list[tuple[int, int]]:
    """Map issuer-designated note and continuation nodes to original character offsets."""
    from xml.parsers import expat

    raw = xhtml.encode()
    parser = expat.ParserCreate()
    notes = []
    continuations: dict[str, tuple[int, int, str]] = {}
    stack: list[tuple[str, int, dict[str, str]]] = []

    def opening(name: str, attrs: dict[str, str]) -> None:
        stack.append((name, parser.CurrentByteIndex, attrs))

    def closing(name: str) -> None:
        _, begin, attrs = stack.pop()
        record = (begin, parser.CurrentByteIndex, attrs.get("continuedAt", ""))
        if (
            name == "ix:nonNumeric"
            and attrs.get("name")
            in {
                "us-gaap:SegmentReportingDisclosureTextBlock",
                "us-gaap:SignificantAccountingPoliciesTextBlock",
                "us-gaap:SegmentReportingPolicyPolicyTextBlock",
                "us-gaap:OrganizationConsolidationBasisOfPresentation"
                "BusinessDescriptionAndAccountingPoliciesTextBlock",
            }
            and attrs.get("contextRef") in current
        ):
            notes.append(record)
        elif name == "ix:continuation" and attrs.get("id"):
            continuations[attrs["id"]] = record

    parser.StartElementHandler = opening
    parser.EndElementHandler = closing
    parser.Parse(raw, True)
    ranges = set()
    for record in notes:
        seen = set()
        while record not in seen:
            seen.add(record)
            ranges.add(record[:2])
            if record[2] not in continuations:
                break
            record = continuations[record[2]]
    boundaries = sorted({v for pair in ranges for v in pair})
    offsets = {}
    last = chars = 0
    for offset in boundaries:
        chars += len(raw[last:offset].decode())
        offsets[offset] = chars
        last = offset
    return [(offsets[a], offsets[b]) for a, b in sorted(ranges)]


def note_exemption(
    bundle: DimensionalFactBundle, xhtml: str
) -> tuple[DimensionalFactBundle, dict[tuple[int, str], str]] | None:
    try:
        root = ET.fromstring(xhtml)
    except ET.ParseError:
        return None
    current = {
        c.get("id")
        for c in root.iterfind(".//{*}context")
        if c.findtext(".//{*}startDate") == str(bundle.period_start)
        and c.findtext(".//{*}endDate") == str(bundle.period_end)
        and c.find(".//{*}explicitMember") is None
        and c.find(".//{*}typedMember") is None
    }
    visible = _HIDDEN_DIV_RE.sub(lambda m: " " * len(m[0]), xhtml)
    for begin, end in _note_ranges(xhtml, current):
        native = visible[begin:end]
        prose = _clean_cell_text(native)
        if re.search(
            r"\b(?:two|three|four|five|six|multiple|[2-9]) (?:operating|reportable) segments\b",
            prose,
            re.I,
        ):
            continue
        for sentence in DECLARATION.finditer(prose):
            if re.match(
                r"\s+(?:in|within|for|until|of|at|was|during)\b", prose[sentence.end() :], re.I
            ):
                continue
            pattern = _SPACE.join(re.escape(word) for word in sentence[0].split())
            match = re.search(pattern, native, re.I)
            if not match:
                continue
            start = begin + match.start()
            raw = xhtml[start : start + len(match[0])]
            if raw != match[0] or not DECLARATION.fullmatch(_clean_cell_text(raw)):
                continue
            printable = _clean_cell_text(raw)
            original = TextSpanRef(
                document_version_id=bundle.document_version_id,
                physical_page=1,
                section_id="ixbrl_filing",
                char_start=start,
                char_end=start + len(raw),
                verbatim_quote=raw,
            )
            span = TextSpanRef(
                document_version_id=bundle.document_version_id,
                physical_page=1,
                section_id=_SECTION[1],
                char_start=0,
                char_end=len(printable),
                verbatim_quote=printable,
            )
            obs = DimensionalObservation(
                item_id="issuer_single_segment",
                metric_id="revenue",
                semantic_role="operating_segment",
                member_key="single_segment",
                member_label="Single operating segment",
                value_status="not_applicable",
                raw_value=None,
                sign_convention="as_printed",
                missing_reason="SINGLE_OPERATING_SEGMENT_DISCLOSED",
                span_evidence=(span, original),
            )
            # No numerical component is supplied. The full release gate must replay both slices.
            child = bundle.model_copy(
                update={
                    "parent_bundle_version_id": bundle.bundle_version_id,
                    "bundle_version_id": uuid4(),
                    "observations": (obs,),
                    "issues": tuple(
                        i
                        for i in bundle.issues
                        if i.item_id is None and i.code != "NO_GROUNDED_SEGMENT_OBSERVATIONS"
                    ),
                }
            )
            return child, {_SECTION: printable, (1, "ixbrl_filing"): xhtml}
    return None
