"""Read one complete issuer-designated revenue schedule as a bounded repair candidate."""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from decimal import Decimal, localcontext
from typing import Any
from uuid import uuid4

from quant_doc2db.anchoring.ixbrl import CONCEPT_METRIC_MAP
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    GeneralIssue,
    GeneralizedVerificationReport,
    SemanticRole,
    StructuredAnchorSet,
    TextSpanRef,
)
from quant_doc2db.extraction.html_sections import _TABLE_RE, _TR_RE, _clean_cell_text
from quant_doc2db.extraction.member_guard import member_identity
from quant_doc2db.extraction.single_segment import _note_ranges, note_exemption
from quant_doc2db.extraction.tagged_units import _ATTR, _FACT
from quant_doc2db.validation.compiler import ARITHMETIC_CONTEXT
from quant_doc2db.validation.generalized_verifier import GeneralizedVerifier

_BLOCKS = {
    "SegmentReportingDisclosureTextBlock",
    "ScheduleOfSegmentReportingInformationBySegmentTextBlock",
}
_CELL = re.compile(r"<t[dh]\b[^>]*(?<!/)>(.*?)</t[dh]>", re.I | re.S)
_REVENUE = {k for k, v in CONCEPT_METRIC_MAP.items() if v[0] == "consolidated_revenue"}
_AGGREGATE = re.compile(
    r"Total|Subtotal|Aggregation|MaterialReconcilingItems|ReportableSegmentsMember", re.I
)
_GENERIC = re.compile(
    r"(?:net |total |external |segment )?(?:sales|revenues?)|total|consolidated", re.I
)
_SCALES = {"6": "USD millions", "3": "USD thousands", "0": "USD"}


def _schedules(root: ET.Element) -> set[int]:
    tables = {table: i for i, table in enumerate(root.iterfind(".//{*}table"))}
    continuations = {e.get("id"): e for e in root.iterfind(".//{*}continuation")}
    indices: set[int] = set()
    for block in root.iterfind(".//{*}nonNumeric"):
        if block.get("name", "").removeprefix("us-gaap:") not in _BLOCKS:
            continue
        node: ET.Element | None = block
        seen = set()
        while node is not None and node not in seen:
            seen.add(node)
            indices.update(tables[t] for t in node.iterfind(".//{*}table"))
            node = continuations.get(node.get("continuedAt", ""))
    return indices


def issuer_schedule_candidate(
    bundle: DimensionalFactBundle, xhtml: str, anchors: StructuredAnchorSet
) -> DimensionalFactBundle | None:
    """Require one unambiguous printed reconciliation in the actual segment disclosure.

    Only leaf operating members and explicitly tagged consolidation adjustments
    are admitted. Alternative schedules with different members or values cause abstention.
    """
    if bundle.currency != "USD" or anchors.document_version_id != bundle.document_version_id:
        return None
    anchor_values = {
        f.normalized_value
        for f in anchors.facts
        if f.metric_id == "consolidated_revenue"
        and not f.dimensions
        and f.period_start == bundle.period_start
        and f.period_end == bundle.period_end
    }
    if len(anchor_values) != 1:
        return None
    entity = next(iter(anchor_values))
    try:
        root = ET.fromstring(xhtml)
    except ET.ParseError:
        return None
    native = list(_TABLE_RE.finditer(xhtml))
    if len(native) != len(root.findall(".//{*}table")):
        return None
    units = {
        u.get("id")
        for u in root.iterfind(".//{*}unit")
        if len(u) == 1 and u[0].tag.endswith("}measure") and u[0].text == "iso4217:USD"
    }
    contexts = {
        c.get("id"): {
            m.get("dimension", ""): m.text or "" for m in c.iterfind(".//{*}explicitMember")
        }
        for c in root.iterfind(".//{*}context")
        if c.findtext(".//{*}startDate") == str(bundle.period_start)
        and c.findtext(".//{*}endDate") == str(bundle.period_end)
        and c.find(".//{*}typedMember") is None
    }

    def proof(start: int, end: int) -> TextSpanRef:
        return TextSpanRef(
            document_version_id=bundle.document_version_id,
            physical_page=1,
            section_id="ixbrl_filing",
            char_start=start,
            char_end=end,
            verbatim_quote=xhtml[start:end],
        )

    coherent: dict[
        tuple[tuple[str, str, Decimal], ...], tuple[str, tuple[DimensionalObservation, ...]]
    ] = {}
    note_ranges = None
    for index in sorted(_schedules(root)):
        table = native[index]
        items: dict[str, tuple[DimensionalObservation, Decimal]] = {}
        scales = set()
        total_seen = ambiguous = False
        gross_members: set[str] = set()
        deduction_header: TextSpanRef | None = None
        headers: list[TextSpanRef] = []
        for row in _TR_RE.finditer(table[1]):
            cells = list(_CELL.finditer(row[1]))
            caption = next(
                (c for c in cells if re.search(r"[a-z]", _clean_cell_text(c[1]), re.I)), None
            )
            label = _clean_cell_text(caption[1]) if caption else ""
            row_start = table.start(1) + row.start(1)
            if (
                re.fullmatch(
                    r"less\s*:\s*inter.?segment (?:net )?(?:sales|revenues?):?", label, re.I
                )
                and caption
            ):
                deduction_header = proof(row_start + caption.start(1), row_start + caption.end(1))
            elif caption and not _FACT.search(row[1]) and label.endswith(":"):
                deduction_header = None
            texts = [(c, _clean_cell_text(c[1])) for c in cells]
            populated = [(c, v) for c, v in texts if v and v not in {"$", "(", ")"}]
            if len(populated) >= 3 and not _FACT.search(row[1]):
                possible = [
                    (c, v)
                    for c, v in populated
                    if not re.search(
                        r"\b(?:millions?|thousands?|year ended|years ended)\b", v, re.I
                    )
                ]
                if len(possible) >= 3 and all(
                    re.search(r"[a-z]", v, re.I) and not re.search(r"\d", v) for _, v in possible
                ):
                    headers = [
                        proof(row_start + c.start(1), row_start + c.end(1)) for c, _ in possible
                    ]
            # External and gross sales can describe different decompositions of
            # the same total. Only the gross row belongs in a gross bridge.
            if (
                re.search(r"external customers|third.party", label, re.I)
                and "intersegment" in _clean_cell_text(table[1]).casefold()
            ):
                continue
            amount_cells = [
                c for c, v in populated if re.fullmatch(r"[(]?[-]?[0-9][0-9,.]*[)]?|[-—–]", v)
            ]
            for fact in _FACT.finditer(row[1]):
                attrs = dict(_ATTR.findall(fact[1]))
                dims = contexts.get(attrs.get("contextRef"))
                scale = attrs.get("scale", "0")
                if (
                    dims is None
                    or attrs.get("unitRef") not in units
                    or scale not in _SCALES
                    or attrs.get("name", "").removeprefix("us-gaap:") not in _REVENUE
                ):
                    continue
                raw = _clean_cell_text(fact[2])
                if not re.fullmatch(r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?", raw):
                    continue
                amount_cell = next(
                    (c for c in cells if c.start(1) <= fact.start() < c.end(1)), None
                )
                if amount_cell is None:
                    continue
                printed = _clean_cell_text(amount_cell[1])
                parentheses = printed == f"({raw})"
                negative = parentheses or attrs.get("sign") == "-"
                with localcontext(ARITHMETIC_CONTEXT):
                    value = Decimal(raw.replace(",", "")).scaleb(int(scale)) * (
                        -1 if negative else 1
                    )
                cons = next(
                    (
                        v.split(":")[-1]
                        for k, v in dims.items()
                        if k.endswith(":ConsolidationItemsAxis")
                    ),
                    "",
                )
                seg = next(
                    (
                        v.split(":")[-1]
                        for k, v in dims.items()
                        if k.endswith(":StatementBusinessSegmentsAxis")
                    ),
                    "",
                )
                # Continuing operations is an explicit scope on both sides of
                # some statements. Accept only a printed same-table consolidated
                # total that also matches the undimensioned primary anchor.
                dims = {
                    k: v
                    for k, v in dims.items()
                    if not (
                        k.endswith(":StatementOperatingActivitiesSegmentAxis")
                        and v.endswith(":SegmentContinuingOperationsMember")
                    )
                }
                if any(
                    not k.endswith((":ConsolidationItemsAxis", ":StatementBusinessSegmentsAxis"))
                    for k in dims
                ):
                    continue
                if not seg and cons in {"", "OperatingSegmentsMember"}:
                    # A horizontal consolidated column is identified by its bound
                    # header, even when its row caption is simply "Sales".
                    if (
                        len(headers) == len(amount_cells)
                        and amount_cell in amount_cells
                        and _clean_cell_text(
                            headers[amount_cells.index(amount_cell)].verbatim_quote
                        ).casefold()
                        in {"total", "consolidated"}
                        and value == entity
                    ):
                        total_seen = True
                    if value == entity and (
                        "total" in label.lower()
                        or "consolidated" in label.lower()
                        or label.casefold() in {"net sales", "net revenues"}
                        or not label
                    ):
                        total_seen = True
                    continue
                role: SemanticRole
                if seg and not cons and seg in gross_members:
                    continue
                if seg and cons == "OperatingSegmentsMember":
                    gross_members.add(seg)
                if seg and cons in {"", "OperatingSegmentsMember"} and not _AGGREGATE.search(seg):
                    role, member = "operating_segment", seg
                elif not seg and cons == "MaterialReconcilingItemsMember" and negative:
                    role, member = "inter_segment_elimination", cons
                elif not seg and "Elimination" in cons:
                    role, member = "inter_segment_elimination", cons
                elif not seg and cons == "CorporateNonSegmentMember":
                    role, member = "corporate_unallocated", cons
                else:
                    continue
                if (
                    label
                    and not _GENERIC.fullmatch(label)
                    and caption
                    and caption.end() <= fact.start()
                ):
                    if (
                        len(amount_cells) >= 2
                        and headers
                        and label.casefold()
                        in {"revenues from external customers", "intersegment revenues"}
                    ):
                        continue
                    cell_label = label
                    label_ref = proof(row_start + caption.start(1), row_start + caption.end(1))
                elif len(headers) == len(amount_cells) and amount_cell in amount_cells:
                    label_ref = headers[amount_cells.index(amount_cell)]
                    cell_label = _clean_cell_text(label_ref.verbatim_quote)
                else:
                    continue
                if (
                    len(cell_label) > 100
                    or _GENERIC.fullmatch(cell_label)
                    or (
                        role == "operating_segment"
                        and re.match(r"^(?:total|subtotal)\b", cell_label, re.I)
                    )
                ):
                    continue
                if (
                    role == "operating_segment"
                    and "Elimination" in member
                    and re.search(r"eliminations?", cell_label, re.I)
                ):
                    role = "inter_segment_elimination" if negative else "corporate_unallocated"
                if cons == "MaterialReconcilingItemsMember" and not re.search(
                    "eliminat", cell_label, re.I
                ):
                    continue
                deduction = (
                    role == "inter_segment_elimination"
                    and value > 0
                    and deduction_header is not None
                    and "intersegment" in cell_label.casefold()
                )
                if deduction:
                    negative = True
                    value = -value
                if role == "inter_segment_elimination" and value > 0:
                    ambiguous = True
                    continue
                printed_id = member_identity(cell_label)
                tagged_id = member_identity(member)
                if printed_id and printed_id != tagged_id and tagged_id.endswith(printed_id):
                    # A wrapped header can leave only the last word above a data cell.
                    ambiguous = True
                    continue
                role_ref: tuple[TextSpanRef, ...] = ()
                footnote = re.fullmatch(r"(.+?)\s*\(([0-9a-z]+)\)", cell_label, re.I)
                if role == "operating_segment" and footnote:
                    literal = re.escape(footnote[1].strip())
                    marker = re.escape(footnote[2])
                    pattern = re.compile(
                        rf"\({marker}\)(?:<[^>]+>|\s)*{literal} is not considered "
                        r"an operating segment\.",
                        re.I,
                    )
                    if note_ranges is None:
                        note_ranges = _note_ranges(xhtml, {k for k, v in contexts.items() if not v})
                    statement = next(
                        (m for a, b in note_ranges if (m := pattern.search(xhtml, a, b))), None
                    )
                    if statement:
                        role = "corporate_unallocated"
                        role_ref = (proof(statement.start(), statement.end()),)
                ref = proof(row_start + amount_cell.start(1), row_start + amount_cell.end(1))
                member_key = "member_" + hashlib.sha256(member.encode()).hexdigest()[:20]
                obs = DimensionalObservation(
                    item_id=f"schedule_{member_key}",
                    metric_id="revenue",
                    semantic_role=role,
                    member_key=member_key,
                    member_label=cell_label,
                    value_status="observed",
                    raw_value=printed if parentheses else raw,
                    sign_convention="parentheses_negative"
                    if parentheses
                    else "elimination_deduction_positive_printed"
                    if negative
                    else "as_printed",
                    span_evidence=(
                        label_ref,
                        *role_ref,
                        *((deduction_header,) if deduction and deduction_header else ()),
                        ref,
                    ),
                    sign_evidence=(
                        (deduction_header,) if deduction and deduction_header else (ref,)
                    )
                    if negative
                    else (),
                )
                if member in items and (
                    items[member][1] != value or items[member][0].member_label != cell_label
                ):
                    ambiguous = True
                items[member] = (obs, value)
                scales.add(scale)
        if (
            not total_seen
            or ambiguous
            or len(scales) != 1
            or sum(o.semantic_role == "operating_segment" for o, _ in items.values()) < 2
        ):
            continue
        scale = scales.pop()
        with localcontext(ARITHMETIC_CONTEXT):
            residual = abs(sum((v for _, v in items.values()), Decimal(0)) - entity)
            if residual > Decimal("0.5").scaleb(int(scale)) * (len(items) + 1):
                continue
        key = tuple(
            sorted((member, o.semantic_role, value) for member, (o, value) in items.items())
        )
        if len({o.member_label.casefold() for o, _ in items.values()}) != len(items):
            continue
        coherent.setdefault(key, (scale, tuple(o for o, _ in items.values())))
    if len(coherent) != 1:
        return None
    scale, observations = next(iter(coherent.values()))
    # Preserve all other claims only when their display unit is already identical.
    other = tuple(o for o in bundle.observations if o.metric_id != "revenue")
    equivalent_units = {
        scale_name.casefold()
        for scale_name in (
            _SCALES[scale],
            {"6": "$ in millions", "3": "$ in thousands", "0": "USD"}[scale],
            {"6": "in millions", "3": "in thousands", "0": "dollars"}[scale],
        )
    }
    if other and (bundle.raw_unit or "").casefold() not in equivalent_units:
        return None
    return bundle.model_copy(
        update={
            "parent_bundle_version_id": bundle.bundle_version_id,
            "bundle_version_id": uuid4(),
            "raw_unit": _SCALES[scale],
            "observations": (*observations, *other),
            "issues": tuple(
                i
                for i in bundle.issues
                if (i.item_id is None and i.code != "NO_GROUNDED_SEGMENT_OBSERVATIONS")
                or i.item_id in {o.item_id for o in other}
            ),
        }
    )


def guard_revenue_basis(
    bundle: DimensionalFactBundle, sections: dict[tuple[int, str], str]
) -> DimensionalFactBundle:
    """A third-party row cannot stand for gross segment sales in the same bridge."""
    issues = list(bundle.issues)
    for obs in bundle.observations:
        if obs.metric_id != "revenue" or obs.value_status != "observed":
            continue
        for span in obs.span_evidence:
            text = sections.get((span.physical_page, span.section_id), "")
            if text[span.char_start : span.char_end] != span.verbatim_quote:
                continue
            caption = span.verbatim_quote.split("|", 1)[0]
            if (
                re.search(r"external (?:customers?|sales|revenues?)|third.party", caption, re.I)
                and re.search(r"(?im)^inter.?segment (?:net )?(?:sales|revenues?) *\|", text)
                and re.search(r"(?im)^(?:net sales|total (?:sales|revenues?)|revenues?) *\|", text)
            ):
                issues.append(
                    GeneralIssue(
                        code="SEGMENT_EXTERNAL_VERSUS_GROSS_BASIS",
                        item_id=obs.item_id,
                        reason="The schedule prints both external and gross segment sales.",
                    )
                )
                break
    return (
        bundle.model_copy(update={"issues": tuple(issues)})
        if len(issues) != len(bundle.issues)
        else bundle
    )


def verify_issuer_schedule(
    bundle: DimensionalFactBundle,
    report: GeneralizedVerificationReport,
    sections: dict[tuple[int, str], str],
    xhtml: str,
    anchors: StructuredAnchorSet,
    verifier: GeneralizedVerifier,
) -> tuple[DimensionalFactBundle, GeneralizedVerificationReport, dict[str, Any] | None]:
    if report.overall_status == "PASS":
        return bundle, report, None
    child = issuer_schedule_candidate(bundle, xhtml, anchors)
    texts = {**sections, (1, "ixbrl_filing"): xhtml}
    method = "issuer_tagged_schedule"
    if child is None:
        # Never replace other metric claims or ignore a current multi-member roster.
        if any(o.metric_id != "revenue" for o in bundle.observations) or any(
            f.period_start == bundle.period_start
            and f.period_end == bundle.period_end
            and any(k.endswith(":StatementBusinessSegmentsAxis") for k in f.dimensions)
            for f in anchors.facts
        ):
            return bundle, report, None
        exemption = note_exemption(bundle, xhtml)
        if exemption is None:
            return bundle, report, None
        child, evidence = exemption
        texts.update(evidence)
        method = "issuer_single_segment_declaration"
    enriched = []
    for obs in child.observations:
        if obs.item_id.startswith("schedule_") and obs.sign_convention == "parentheses_negative":
            cell = obs.span_evidence[-1]
            visible = _clean_cell_text(xhtml[cell.char_start : cell.char_end])
            if visible != obs.raw_value:
                return bundle, report, None
            section = f"sec_visible_cell_{cell.char_start}"
            texts[(1, section)] = visible
            span = TextSpanRef(
                document_version_id=child.document_version_id,
                physical_page=1,
                section_id=section,
                char_start=0,
                char_end=len(visible),
                verbatim_quote=visible,
            )
            obs = obs.model_copy(update={"span_evidence": (*obs.span_evidence, span)})
        enriched.append(obs)
    child = child.model_copy(update={"observations": tuple(enriched)})
    candidate_report = verifier.verify(child, anchors=anchors, section_texts=texts)
    audit = {
        "method": method,
        "base_version": str(bundle.bundle_version_id),
        "candidate_version": str(child.bundle_version_id),
        "after_gate": candidate_report.overall_status,
        "proof": {
            o.item_id: [s.model_dump(mode="json") for s in o.span_evidence]
            for o in child.observations
            if o.item_id.startswith("schedule_") or o.item_id == "issuer_single_segment"
        },
    }
    if candidate_report.overall_status != "PASS":
        return bundle, report, audit
    return child, candidate_report, audit
