"""Build a closed menu of single, source-backed edits for failed reconciliation rules."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Literal
from uuid import uuid4

from quant_doc2db.contracts.evidence import CellRef
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    GeneralizedRuleCheck,
    GeneralizedVerificationReport,
    SemanticRole,
    TextSpanRef,
)
from quant_doc2db.contracts.ir import DocumentIR
from quant_doc2db.extraction.grounding import linked_deduction_note, numeric_token_in_text
from quant_doc2db.extraction.member_guard import member_identity
from quant_doc2db.validation.compiler import ARITHMETIC_CONTEXT

Action = Literal[
    "PRUNE_DUPLICATE_OR_SUBTOTAL",
    "RECLASSIFY_ROLE",
    "RESOLVE_DEDUCTION_SIGN",
    "RECOVER_MISSING_COMPONENT",
]
Sections = Mapping[tuple[int, str], str]
_EXCESS = {"SEGMENT_SUM_EXCEEDS_CONSOLIDATED_ANCHOR", "SEGMENT_PROFIT_EXCEEDS_CONSOLIDATED_ANCHOR"}
_SHORT = {"SEGMENT_SUM_BELOW_CONSOLIDATED_ANCHOR", "SEGMENT_PROFIT_BELOW_CONSOLIDATED_ANCHOR"}
_SIGN = "INTER_SEGMENT_ELIMINATION_POSITIVE_SIGN_ERROR"
_DEDUCT = re.compile(r"^(?:less\s*:|减[：:]|inter[- ]?segment eliminations?\b)|抵销", re.I)
_FOOTNOTE = re.compile(r"\(([a-z]|\d{1,2})\)\s*$", re.I)
_SUBTOTAL = re.compile(
    r"(?:subtotal(?: of .+)?|total (?:reportable |operating )?segments?(?: revenues?| earnings)?|"
    r"segment earnings before tax)",
    re.I,
)
_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?|\(\s*\d[\d,]*(?:\.\d+)?\s*\)")


@dataclass(frozen=True)
class RepairOption:
    action: Action
    check: GeneralizedRuleCheck
    item: DimensionalObservation  # new/revised item, or the item being pruned
    proof: tuple[TextSpanRef, ...]

    @property
    def key(self) -> str:
        return f"{self.action}/{self.item.item_id}"

    def apply(self, bundle: DimensionalFactBundle) -> DimensionalFactBundle:
        items = list(bundle.observations)
        if self.action == "RECOVER_MISSING_COMPONENT":
            if self.check.rid.startswith("pdf_source_coverage_"):
                items = [o for o in items if o.missing_reason != "NO_GROUNDED_SEGMENT_OBSERVATIONS"]
            items.append(self.item)
        elif self.action == "PRUNE_DUPLICATE_OR_SUBTOTAL":
            items = [o for o in items if o.item_id != self.item.item_id]
        else:
            items = [self.item if o.item_id == self.item.item_id else o for o in items]
        return bundle.model_copy(
            update={
                "bundle_version_id": uuid4(),
                "parent_bundle_version_id": bundle.bundle_version_id,
                "observations": tuple(items),
            }
        )


def _span(
    bundle: DimensionalFactBundle, key: tuple[int, str], text: str, quote: str
) -> TextSpanRef | None:
    if not quote or text.count(quote) != 1:
        return None
    start = text.index(quote)
    return TextSpanRef(
        document_version_id=bundle.document_version_id,
        physical_page=key[0],
        section_id=key[1],
        char_start=start,
        char_end=start + len(quote),
        verbatim_quote=quote,
    )


def _source_rows(obs: DimensionalObservation, sections: Sections, year: int) -> list[TextSpanRef]:
    # Bind the member and its *own* numeric cell. A label and a number elsewhere
    # in the same page or a positive comparative cell cannot authorize an edit.
    result = []
    for s in obs.span_evidence:
        text = sections.get((s.physical_page, s.section_id), "")
        left = text.rfind("\n", 0, s.char_start) + 1
        end = text.find("\n", s.char_end)
        full_row = text[left : end if end >= 0 else len(text)].strip()
        if full_row != s.verbatim_quote.strip():
            continue
        cells = [v.strip() for v in full_row.split("|")]
        headings = [
            re.findall(r"(?<![\d,])(?:FY)?(20\d{2})(?![\d,])", line)
            for line in text[:left].splitlines()
            if re.search(r"(?:^|\|)\s*(?:FY)?20\d{2}\s*(?:\||$)", line)
        ]
        years = next((h for h in reversed(headings) if h), [])
        if len(cells) > 2 and not years:
            continue
        if years and (str(year) not in years or len(cells) <= 1 + years.index(str(year))):
            continue
        column = 1 + years.index(str(year)) if years else 1
        if (
            text[s.char_start : s.char_end] == s.verbatim_quote
            and "\n" not in s.verbatim_quote
            and len(cells) >= 2
            and cells[0] == obs.member_label
            and cells[column] == obs.raw_value
        ):
            result.append(s)
    return result


def _subtotal_proof(
    bundle: DimensionalFactBundle,
    subtotal: DimensionalObservation,
    row: TextSpanRef,
    sections: Sections,
) -> tuple[TextSpanRef, ...]:
    """Corroborate the printed subtotal against its contiguous, retained detail rows."""
    if not _SUBTOTAL.fullmatch(subtotal.member_label) or not subtotal.raw_value:
        return ()
    key = row.physical_page, row.section_id
    by_line = {
        s.verbatim_quote: (s, o.raw_value)
        for o in bundle.observations
        if o.metric_id == subtotal.metric_id
        and o.item_id != subtotal.item_id
        and o.raw_value
        and _NUM.fullmatch(o.raw_value)
        and o.sign_convention == "as_printed"
        for s in _source_rows(o, sections, bundle.period_end.year)
        if (s.physical_page, s.section_id) == key
    }
    proof = []
    with localcontext(ARITHMETIC_CONTEXT):
        total = Decimal(0)
        for line in reversed(sections[key][: row.char_start].rstrip("\n").splitlines()):
            detail = by_line.get(line)
            if not detail:
                break
            span, raw = detail
            total += Decimal(
                raw.replace(",", "").replace("(", "-").replace(")", "").replace(" ", "")
            )
            proof.append(span)
        if not _NUM.fullmatch(subtotal.raw_value) or total != Decimal(
            subtotal.raw_value.replace(",", "").replace("(", "-").replace(")", "").replace(" ", "")
        ):
            return ()
    return tuple(reversed(proof)) if len(proof) >= 2 else ()


def _horizontal_subtotal(
    bundle: DimensionalFactBundle, subtotal: DimensionalObservation, sections: Sections
) -> tuple[TextSpanRef, ...]:
    if not subtotal.member_label.startswith("Total ") or not subtotal.raw_value:
        return ()
    group = subtotal.member_label.removeprefix("Total ")
    for row in subtotal.span_evidence:
        key = row.physical_page, row.section_id
        text = sections.get(key, "")
        if text[row.char_start : row.char_end] != row.verbatim_quote:
            continue
        cells = row.verbatim_quote.split(" | ")
        if cells[0].casefold() not in {"revenue", "net sales", "revenues"}:
            continue
        before = text[: row.char_start].rstrip().splitlines()
        if len(before) < 3 or before[-2] != group:
            continue
        if set(re.findall(r"\b20\d{2}\b", before[-3])) != {str(bundle.period_end.year)}:
            continue
        headers = before[-1].split(" | ")
        if len(set(headers)) != len(headers) or len(headers) + 1 != len(cells):
            continue
        if subtotal.member_label not in headers:
            continue
        index = headers.index(subtotal.member_label)
        if index < 2 or cells[index + 1] != subtotal.raw_value:
            continue
        peers = {
            (o.member_label, o.raw_value)
            for o in bundle.observations
            if o.metric_id == subtotal.metric_id
            and o.semantic_role == "operating_segment"
            and row in o.span_evidence
            and o.sign_convention == "as_printed"
        }
        printed = cells[1 : index + 1]
        if not all(
            (name, raw) in peers for name, raw in zip(headers[:index], printed, strict=True)
        ):
            continue
        if not all(
            re.fullmatch(r"\d[\d,]*(?:\.\d+)?", raw) for raw in [*printed, subtotal.raw_value]
        ):
            continue
        with localcontext(ARITHMETIC_CONTEXT):
            if sum(Decimal(v.replace(",", "")) for v in printed) != Decimal(
                subtotal.raw_value.replace(",", "")
            ):
                continue
        header = _span(bundle, key, text, "\n".join(before[-3:]))
        if header:
            return (header, row)
    return ()


def _change_options(
    bundle: DimensionalFactBundle,
    check: GeneralizedRuleCheck,
    sections: Sections,
    ir: DocumentIR | None,
) -> list[RepairOption]:
    result = []
    for obs in bundle.observations:
        if (
            obs.item_id not in check.suspect_item_ids
            or obs.metric_id != check.metric_id
            or not obs.raw_value
        ):
            continue
        rows = _source_rows(obs, sections, bundle.period_end.year)
        # PDF horizontal rows carry an independently read-back header/value pair.
        if ir and len(obs.cell_evidence) == 2:
            h, v = obs.cell_evidence
            hc, vc = ir.resolve(h), ir.resolve(v)
            if (
                h.physical_page == v.physical_page
                and h.table_id == v.table_id
                and hc.row_index == 0
                and hc.column_index == vc.column_index
                and h.raw_text == obs.member_label
                and v.raw_text == obs.raw_value
            ):
                rows.extend(
                    s
                    for s in obs.span_evidence
                    if numeric_token_in_text(obs.raw_value, s.verbatim_quote)
                    and sections.get((s.physical_page, s.section_id), "")[s.char_start : s.char_end]
                    == s.verbatim_quote
                )
        if not rows:
            if check.reason_code in _EXCESS and not ir:
                proof = _horizontal_subtotal(bundle, obs, sections)
                if proof:
                    result.append(RepairOption("PRUNE_DUPLICATE_OR_SUBTOTAL", check, obs, proof))
            continue
        row = rows[0]
        key = row.physical_page, row.section_id
        text = sections[key]
        if check.reason_code in _EXCESS and len(bundle.observations) > 1:
            twin = next(
                (
                    other
                    for other in bundle.observations
                    if other.item_id < obs.item_id
                    and other.metric_id == obs.metric_id
                    and other.semantic_role == obs.semantic_role
                    and other.raw_value == obs.raw_value
                    and member_identity(other.member_label) == member_identity(obs.member_label)
                    and any(
                        (s.physical_page, s.section_id) != key
                        for s in _source_rows(other, sections, bundle.period_end.year)
                    )
                ),
                None,
            )
            proof = (
                tuple(_source_rows(twin, sections, bundle.period_end.year))
                if twin
                else _subtotal_proof(bundle, obs, row, sections)
            )
            if proof:
                result.append(
                    RepairOption("PRUNE_DUPLICATE_OR_SUBTOTAL", check, obs, (row, *proof))
                )
        if (
            obs.semantic_role not in {"corporate_unallocated", "inter_segment_elimination"}
            or not _NUM.fullmatch(obs.raw_value)
            or obs.raw_value.startswith(("(", "-"))
        ):
            continue
        foot = _FOOTNOTE.search(obs.member_label)
        sign_proof = [row] if _DEDUCT.search(obs.member_label) else []
        if foot and not sign_proof:
            notes = [line for line in text.splitlines() if line.startswith(foot[0].strip())]
            if len(notes) == 1 and linked_deduction_note(obs.member_label, notes[0]):
                note = _span(bundle, key, text, notes[0])
                if note:
                    sign_proof = [row, note]
        if sign_proof and obs.sign_convention == "as_printed":
            revised = obs.model_copy(
                update={
                    "sign_convention": "elimination_deduction_positive_printed",
                    "sign_evidence": tuple(sign_proof),
                }
            )
            result.append(RepairOption("RESOLVE_DEDUCTION_SIGN", check, revised, tuple(sign_proof)))
        elif check.reason_code == _SIGN and obs.semantic_role == "inter_segment_elimination":
            role: SemanticRole | None = None
            if re.fullmatch(
                r"(?:corporate(?: and unallocated)?|unallocated)(?:\s*\(\w+\))?",
                obs.member_label,
                re.I,
            ):
                role = "corporate_unallocated"
            elif re.fullmatch(r".+ operating segment", obs.member_label, re.I):
                role = "operating_segment"
            elif obs.member_label.casefold() == "other" and _sales_bridge(text, row.verbatim_quote):
                role = "corporate_unallocated"
            if role:
                result.append(
                    RepairOption(
                        "RECLASSIFY_ROLE",
                        check,
                        obs.model_copy(update={"semantic_role": role}),
                        (row,),
                    )
                )
    return result


def _sales_bridge(text: str, row: str) -> bool:
    lines = text.splitlines()
    if lines.count(row) != 1:
        return False
    i = lines.index(row)
    return (
        0 < i < len(lines) - 1
        and lines[i - 1].split("|")[0].strip().lower()
        in {"total", "total segments", "total segment sales"}
        and lines[i + 1].split("|")[0].strip().lower()
        in {"net sales", "consolidated revenues", "consolidated revenue"}
    )


def _recovery(
    bundle: DimensionalFactBundle,
    check: GeneralizedRuleCheck,
    label: str,
    raw: str,
    role: SemanticRole,
    spans: tuple[TextSpanRef, ...],
    cells: tuple[CellRef, ...] = (),
) -> RepairOption:
    token = hashlib.sha256(
        f"{check.metric_id}/{spans[-1].section_id}/{spans[-1].char_start}/{label}".encode()
    ).hexdigest()[:16]
    item = DimensionalObservation(
        item_id="recovered_" + token,
        metric_id=check.metric_id,
        member_key="member_" + token,
        member_label=label,
        raw_value=raw,
        value_status="observed",
        semantic_role=role,
        sign_convention="parentheses_negative" if raw.startswith("(") else "as_printed",
        span_evidence=spans,
        cell_evidence=cells,
    )
    return RepairOption("RECOVER_MISSING_COMPONENT", check, item, spans)


def _revenue_bridge(
    bundle: DimensionalFactBundle, check: GeneralizedRuleCheck, sections: Sections
) -> list[RepairOption]:
    """Recover a printed adjusting row between a segment subtotal and entity total."""
    options = []
    year = str(bundle.period_end.year)
    for key, text in sections.items():
        lines = text.splitlines()
        for i, heading in enumerate(lines):
            if not re.fullmatch(r"Reconciliation of (?:segment )?revenues?:", heading, re.I):
                continue
            if i + 3 >= len(lines):
                continue
            subtotal, other, total = (s.split(" | ") for s in lines[i + 1 : i + 4])
            period_headers = [
                s.split(" | ") for s in lines[:i] if re.fullmatch(r"20\d\d(?: \| 20\d\d)+", s)
            ]
            if not period_headers or len({tuple(h) for h in period_headers}) != 1:
                continue
            years = period_headers[0]
            if years.count(year) != 1 or any(
                len(r) != len(years) + 1 for r in (subtotal, other, total)
            ):
                continue
            if not (
                re.fullmatch(r"Total .+ revenues?", subtotal[0], re.I)
                and re.fullmatch(r"(?:Other|Unallocated) revenues?(?:\s*\(\d+\))?", other[0], re.I)
                and re.fullmatch(r"Total consolidated revenues?", total[0], re.I)
            ):
                continue
            col = years.index(year) + 1
            if any(not _NUM.fullmatch(r[col]) for r in (subtotal, other, total)):
                continue
            with localcontext(ARITHMETIC_CONTEXT):
                amounts = [
                    Decimal(r[col].replace(",", "").replace("(", "-").replace(")", ""))
                    for r in (subtotal, other, total)
                ]
                if (
                    amounts[0] + amounts[1] != amounts[2]
                    or not amounts[0]
                    or check.lhs_value is None
                    or check.rhs_value is None
                ):
                    continue
                if check.lhs_value * amounts[2] != check.rhs_value * amounts[0]:
                    continue
            if any(o.member_label.casefold() == other[0].casefold() for o in bundle.observations):
                continue
            proof = [
                _span(bundle, key, text, s)
                for s in [" | ".join(years), heading, lines[i + 1], lines[i + 3], lines[i + 2]]
            ]
            if all(proof):
                options.append(
                    _recovery(
                        bundle,
                        check,
                        other[0],
                        other[col],
                        "corporate_unallocated",
                        tuple(s for s in proof if s),
                    )
                )
    return options


def _recover_html(
    bundle: DimensionalFactBundle, check: GeneralizedRuleCheck, sections: Sections
) -> list[RepairOption]:
    # A compact corporate bridge may follow a multi-year/multi-metric segment
    # schedule. Bind both the sales header and its year group before selecting a cell.
    result = _revenue_bridge(bundle, check, sections)
    for key, text in sections.items():
        if not any(
            (s.physical_page, s.section_id) == key
            for o in bundle.observations
            for s in _source_rows(o, sections, bundle.period_end.year)
        ):
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.split("|")[0].strip().lower() != "other" or not _sales_bridge(text, line):
                continue
            headers = [
                j
                for j in range(1, i)
                if re.match(
                    r"(?:Net sales|Revenue)s? (?:to|from) external customers", lines[j - 1], re.I
                )
            ]
            if len(headers) != 1:
                continue
            j = headers[0]
            years = [x.strip() for x in lines[j].split("|")[1:]]
            parts = [x.strip() for x in line.split("|")]
            group = years[: len(parts) - 1]
            if (
                not group
                or len(set(group)) != len(group)
                or not all(re.fullmatch(r"20\d\d", y) for y in group)
                or str(bundle.period_end.year) not in group
            ):
                continue
            raw = parts[1 + group.index(str(bundle.period_end.year))]
            if not _NUM.fullmatch(raw) or any(
                o.member_label.casefold() == "other" and o.metric_id == check.metric_id
                for o in bundle.observations
            ):
                continue
            refs = [
                _span(bundle, key, text, v)
                for v in (lines[j - 1], lines[j], lines[i - 1], lines[i + 1], line)
            ]
            if all(refs):
                result.append(
                    _recovery(
                        bundle,
                        check,
                        parts[0],
                        raw,
                        "corporate_unallocated",
                        tuple(s for s in refs if s),
                    )
                )
    return result


def _recover_pdf(
    bundle: DimensionalFactBundle, check: GeneralizedRuleCheck, sections: Sections, ir: DocumentIR
) -> list[RepairOption]:
    result = []
    for page in ir.pages:
        for table in page.tables:
            pg = page.physical_page
            existing = [
                o
                for o in bundle.observations
                if o.metric_id == check.metric_id
                and any(
                    c.table_id == table.table_id and c.physical_page == pg for c in o.cell_evidence
                )
            ]
            if not existing:
                continue
            key = (pg, f"note_segments_p{pg}")
            text = sections.get(key, "")
            current_rows = {
                s.verbatim_quote
                for o in existing
                for s in o.span_evidence
                if s.verbatim_quote.startswith(
                    ("对外交易收入 ", "分部间交易收入 ", "分部收入 ", "合计 ")
                )
            }
            for v in table.cells:
                if not v.cell_id.startswith("detail_"):
                    continue
                _, basis, _col = v.cell_id.split("_")
                # Never mix a printed total row with the detail basis.
                if not current_rows or (
                    any(r.startswith(("合计 ", "分部收入 ")) for r in current_rows)
                    != (basis in {"分部收入", "合计"})
                ):
                    continue
                h = next(
                    (
                        c
                        for c in table.cells
                        if c.row_index == 0 and c.column_index == v.column_index
                    ),
                    None,
                )
                if not h or h.raw_text in {"合计", "总计"}:
                    continue
                matches = [
                    line
                    for line in text.splitlines()
                    if line.startswith(basis + " ") and numeric_token_in_text(v.raw_text, line)
                ]
                if len(matches) != 1:
                    continue
                row_ref = _span(bundle, key, text, matches[0])
                if not row_ref:
                    continue
                if any(any(c.bbox == v.bbox for c in o.cell_evidence) for o in existing):
                    continue
                label = h.raw_text + ("（" + basis + "）" if basis == "分部间交易收入" else "")
                if any(o.member_label == label for o in existing):
                    continue
                role: SemanticRole = (
                    "inter_segment_elimination" if "抵销" in h.raw_text else "operating_segment"
                )
                cells = tuple(
                    CellRef(
                        document_version_id=bundle.document_version_id,
                        physical_page=pg,
                        table_id=table.table_id,
                        cell_id=c.cell_id,
                        bbox=c.bbox,
                        raw_text=c.raw_text,
                    )
                    for c in (h, v)
                )
                result.append(_recovery(bundle, check, label, v.raw_text, role, (row_ref,), cells))
    return result


def repair_options(
    bundle: DimensionalFactBundle,
    report: GeneralizedVerificationReport,
    sections: Sections,
    ir: DocumentIR | None,
) -> tuple[RepairOption, ...]:
    options: dict[str, RepairOption] = {}
    for check in report.rule_checks:
        if check.state != "FAIL" or report.grounding_state != "PASS":
            continue
        if ir is not None and ir.parser_name == "segment_ruled_grid" and check.reason_code == _SIGN:
            for obs in bundle.observations:
                if (
                    obs.item_id in check.suspect_item_ids
                    and obs.metric_id == "revenue"
                    and obs.semantic_role == "inter_segment_elimination"
                    and obs.sign_convention == "as_printed"
                    and any("抵销" in c.raw_text for c in obs.cell_evidence)
                ):
                    item = obs.model_copy(
                        update={
                            "sign_convention": "elimination_deduction_positive_printed",
                            "sign_evidence": obs.span_evidence,
                        }
                    )
                    option = RepairOption("RESOLVE_DEDUCTION_SIGN", check, item, obs.span_evidence)
                    options.setdefault(option.key, option)
            continue
        if (
            check.reason_code == "PDF_SOURCE_COMPONENT_MISSING"
            and ir is not None
            and ir.parser_name == "segment_ruled_grid"
        ):
            from quant_doc2db.extraction.pdf_schedule import schedule_observations

            present = {o.item_id for o in bundle.observations}
            for obs in schedule_observations(ir):
                if obs.item_id not in present and obs.metric_id == check.metric_id:
                    option = RepairOption(
                        "RECOVER_MISSING_COMPONENT", check, obs, obs.span_evidence
                    )
                    options.setdefault(option.key, option)
            continue
        if check.reason_code in _EXCESS or check.reason_code == _SIGN:
            candidates = _change_options(bundle, check, sections, ir)
        else:
            candidates = []
        if check.reason_code in (_SHORT | _EXCESS) and check.metric_id == "revenue":
            recovered = (
                _recover_pdf(bundle, check, sections, ir)
                if ir
                else _recover_html(bundle, check, sections)
            )
            for option in recovered:
                raw = option.item.raw_value
                if raw is None or not _NUM.fullmatch(raw) or check.residual is None:
                    continue
                value = Decimal(
                    raw.replace(",", "").replace("(", "-").replace(")", "").replace(" ", "")
                )
                if (value > 0 and check.residual < 0) or (value < 0 and check.residual > 0):
                    candidates.append(option)
        for option in candidates:
            options.setdefault(option.key, option)
    return tuple(options.values())
