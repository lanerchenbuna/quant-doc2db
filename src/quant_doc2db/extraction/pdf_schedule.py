"""Read native ruled segment schedules without using labels, residuals or model output.

The grid is a serialization of bounded PDF cells, not PDF text reading order. Original
cell text and rectangles remain in DocumentIR. Only whitespace inside a whole numeric
cell is removed; adjacent cells are never concatenated. Ambiguous layouts abstain.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pdfplumber
import pypdfium2  # type: ignore[import-untyped]

from quant_doc2db.contracts.evidence import CellRef
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    GeneralIssue,
    GeneralizedRuleCheck,
    SemanticRole,
    TextSpanRef,
)
from quant_doc2db.contracts.ir import DocumentIR, IRCell, IRPage, IRTable

PARSER = "segment_ruled_grid"
GRID_PREFIX = "pdf_segment_grid_"
_NUMBER = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\(\d[\d,]*(?:\.\d+)?\)")
_HEADING = re.compile(
    r"(?:^|\n)\s*(?:[（(]?[\d一二三四五六七八九十]+[、.．）)]\s*)?分部(?:信息|报告)\s*(?:\n|$)"
)
_FINANCIAL = re.compile(r"报告分部的财务信息")
_END = re.compile(r"公司无报告分部的|其他对投资者决策|母公司财务报表主要项目")
_METRICS = {
    "营业收入": "revenue",
    "主营业务收入": "revenue",
    "主营营业收入": "revenue",
    "分部收入": "revenue",
    "对外交易收入": "revenue",
    "对外收入": "revenue",
    "分部间交易收入": "revenue",
    "营业利润": "operating_profit",
    "净利润": "net_profit",
    "利润总额": "profit_before_tax",
}


def compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def caption(text: str) -> str:
    return re.sub(r"^减[：:]", "", compact(text))


def metric(label: str) -> str | None:
    return _METRICS.get(re.sub(r"^[一二三四五六七八九十\d]+[、.．]", "", compact(label)))


def number(text: str) -> str | None:
    value = compact(text)
    return value if _NUMBER.fullmatch(value) else None


def single_segment(text: str) -> bool:
    """Explicit issuer exemption; a blank checkbox/policy definition is insufficient."""
    text = compact(text)
    return bool(
        re.search(
            r"仅有一个经营分部|唯一经营分部|单一经营分部|无需按经营分部|无需披露分部|不设经营分部|未划分经营分部",
            text,
        )
    ) or (
        bool(re.search(r"(?:视为|视作为|作为)一个整体(?:实施)?管理", text))
        and bool(re.search(r"不(?:呈报|披露|提供)分部(?:信息|报告)|无需披露分部", text))
    )


@dataclass(frozen=True)
class PdfSchedule:
    bundle: DimensionalFactBundle
    sections: dict[tuple[int, str], str]
    ir: DocumentIR


def _span(uid: UUID, key: tuple[int, str], text: str, quote: str) -> TextSpanRef:
    start = text.index(quote)
    return TextSpanRef(
        document_version_id=uid,
        physical_page=key[0],
        section_id=key[1],
        char_start=start,
        char_end=start + len(quote),
        verbatim_quote=quote,
    )


def _cell(page: Any, row: int, col: int, raw: str, box: tuple[float, ...]) -> IRCell:
    x0, y0, x1, y1 = box
    return IRCell(
        cell_id=f"r{row}c{col}",
        row_index=row,
        column_index=col,
        row_span=1,
        column_span=1,
        raw_text=raw,
        native_bbox=(x0, y0, x1, y1),
        bbox=(x0 / page.width, y0 / page.height, x1 / page.width, y1 / page.height),
        transform=(1 / page.width, 0, 0, 1 / page.height, 0, 0),
    )


def _tables(
    page: Any,
    low: float,
    high: float,
    year: int,
    previous: IRTable | None = None,
    following: Any = None,
) -> list[IRTable]:
    result = []
    for ti, table in enumerate(page.find_tables()):
        if table.bbox[1] < low - 2 or table.bbox[3] > high + 2:
            continue
        rows = table.extract()
        first = next(
            (
                i
                for i, row in enumerate(rows)
                if row
                and (metric(row[0] or "") or compact(row[0] or "") in {"资产总额", "负债总额"})
            ),
            None,
        )
        if first is None:
            # A page can end halfway through its header. Use the next page's
            # actual ruled numeric cells for the shared x intervals. Every header
            # fragment retains its own physical-page coordinates.
            if following is not None and rows and compact(rows[0][0] or "") == "项目":
                profiles = []
                for other in following.find_tables():
                    for values, native in zip(other.extract(), other.rows, strict=True):
                        if values and metric(values[0] or ""):
                            profiles.append([b for b in native.cells if b is not None])
                            break
                if len(profiles) == 1:
                    boxes = profiles[0]
                    if (
                        abs(boxes[0][0] - table.bbox[0]) < 2
                        and abs(boxes[-1][2] - table.bbox[2]) < 2
                    ):
                        header_cells = tuple(
                            _cell(
                                page,
                                0,
                                c,
                                page.crop((b[0], table.bbox[1], b[2], table.bbox[3])).extract_text()
                                or "",
                                (b[0], table.bbox[1], b[2], table.bbox[3]),
                            )
                            for c, b in enumerate(boxes)
                        )
                        result.append(
                            IRTable(
                                table_id=f"segment_ruled_p{page.page_number}_t{ti}",
                                kind="context",
                                title=f"Reportable segments {year}",
                                continuation_of=None,
                                row_count=1,
                                column_count=len(boxes),
                                header_tree=(),
                                unit_evidence_ids=(),
                                scope_evidence_ids=(),
                                cells=header_cells,
                            )
                        )
            continue
        # A header must name segments, not fiscal years or numeric columns. A current
        # year heading is allowed above it; a prior-year-only schedule is excluded.
        boundaries = [box for box in table.rows[first].cells if box is not None]
        if len(boundaries) < 3:
            continue
        continuation = None
        partial_header = first > 0 and not any(
            compact(x or "") == "项目" for row in rows[:first] for x in row
        )
        if first == 0 or partial_header:
            if previous is None or previous.column_count != len(boundaries):
                continue
            prior = sorted(
                (c for c in previous.cells if c.row_index == 0), key=lambda c: c.column_index
            )
            if len(prior) != len(boundaries) or any(
                abs(c.native_bbox[0] - b[0]) > min(3, (b[2] - b[0]) * 0.05)
                or abs(c.native_bbox[2] - b[2]) > min(3, (b[2] - b[0]) * 0.05)
                for c, b in zip(prior, boundaries, strict=True)
            ):
                continue
            header_boxes = (
                [(b[0], table.bbox[1], b[2], table.rows[first].bbox[1]) for b in boundaries]
                if partial_header
                else []
            )
            fragments = [(page.crop(b).extract_text() or "") for b in header_boxes]
            header = [c.raw_text + (fragments[i] if fragments else "") for i, c in enumerate(prior)]
            continuation = previous.table_id
        else:
            header_top = table.rows[first - 1].bbox[1]
            header_bottom = table.rows[first].bbox[1]
            header_boxes = [(b[0], header_top, b[2], header_bottom) for b in boundaries]
            header = [(page.crop(b).extract_text() or "") for b in header_boxes]
        labels = [compact(x) for x in header]
        if any(re.fullmatch(r"20\d{2}年.*|本期.*|上期.*|金额|比例.*", x) for x in labels[1:]):
            continue
        if len(set(labels[1:])) != len(labels[1:]) or any(not x or number(x) for x in labels[1:]):
            continue
        # Only registered reportable-segment tables. A geography/product cross-tab
        # outside the authoritative note never reaches this function.
        cells = [
            _cell(page, 0, c, raw, box)
            for c, (raw, box) in enumerate(
                zip(
                    fragments if continuation and header_boxes else header if header_boxes else [],
                    header_boxes,
                    strict=True,
                )
            )
        ]
        for ri, (row, native) in enumerate(zip(rows[first:], table.rows[first:], strict=True), 1):
            for raw, box in zip(row, native.cells, strict=True):
                if box is not None:
                    matching = [
                        c
                        for c, b in enumerate(boundaries)
                        if abs(b[0] - box[0]) < 1 and abs(b[2] - box[2]) < 1
                    ]
                    if len(matching) == 1:
                        cells.append(_cell(page, ri, matching[0], raw or "", box))
        result.append(
            IRTable(
                table_id=f"segment_ruled_p{page.page_number}_t{ti}",
                kind="context",
                title=f"Reportable segments {year}",
                continuation_of=continuation,
                row_count=len(rows) - first + 1,
                column_count=len(header),
                header_tree=(),
                unit_evidence_ids=(),
                scope_evidence_ids=(),
                cells=tuple(cells),
            )
        )
    return result


def _headers(ir: DocumentIR, table: IRTable) -> dict[int, list[tuple[int, str, IRCell]]]:
    index = {t.table_id: (p.physical_page, t) for p in ir.pages for t in p.tables}
    pg, current = index[table.table_id]
    result = _headers(ir, index[current.continuation_of][1]) if current.continuation_of else {}
    for c in current.cells:
        if c.row_index == 0 and compact(c.raw_text):
            result.setdefault(c.column_index, []).append((pg, current.table_id, c))
    return result


def grid_sections(ir: DocumentIR) -> dict[tuple[int, str], str]:
    out = {}
    for page in ir.pages:
        for table in page.tables:
            cells = {(c.row_index, c.column_index): c for c in table.cells}
            headers = _headers(ir, table)
            lines = []
            for row in range(1, table.row_count):
                stub = cells.get((row, 0))
                if not stub:
                    continue
                for col in range(1, table.column_count):
                    value, head_ref = cells.get((row, col)), headers.get(col)
                    if value and head_ref:
                        header_text = "".join(c.raw_text for _, _, c in head_ref)
                        lines.append(
                            f"{value.cell_id} | {compact(stub.raw_text)} | "
                            f"{compact(header_text)} | {compact(value.raw_text)}"
                        )
            out[(page.physical_page, GRID_PREFIX + table.table_id)] = "\n".join(lines)
    return out


def schedule_observations(ir: DocumentIR) -> tuple[DimensionalObservation, ...]:
    """Reconstruct the permitted source cells, including blanks, independently of a model."""
    result = []
    sections = grid_sections(ir)
    for page in ir.pages:
        for table in page.tables:
            cells = {(c.row_index, c.column_index): c for c in table.cells}
            headers = _headers(ir, table)
            stubs = {r: compact(c.raw_text) for (r, col), c in cells.items() if col == 0}
            printed_total = next(
                (
                    r
                    for r, s in stubs.items()
                    if s == "合计"
                    and stubs.get(r - 1) == "分部间交易收入"
                    and stubs.get(r - 2) == "对外交易收入"
                ),
                None,
            )
            double = (
                "对外交易收入" in stubs.values()
                and "分部间交易收入" in stubs.values()
                and printed_total is None
            )
            for (row, col), value in cells.items():
                if row == 0 or col == 0:
                    continue
                stub, head_ref = cells.get((row, 0)), headers.get(col)
                if not stub or not head_ref:
                    continue
                header_text = "".join(c.raw_text for _, _, c in head_ref)
                row_caption, label = compact(stub.raw_text), caption(header_text)
                m = "revenue" if row == printed_total else metric(row_caption)
                if not m or label in {"合计", "总计"}:
                    continue
                if printed_total and row_caption in {"对外交易收入", "分部间交易收入"}:
                    continue
                if double and m == "revenue":
                    label += f"（{row_caption}）"
                raw = number(value.raw_text)
                if raw is None and compact(value.raw_text) not in {"", "-", "—", "--", "/"}:
                    continue
                key = (page.physical_page, GRID_PREFIX + table.table_id)
                line = next(
                    x for x in sections[key].splitlines() if x.startswith(value.cell_id + " |")
                )
                refs = tuple(
                    CellRef(
                        document_version_id=ir.document_version_id,
                        physical_page=pg,
                        table_id=tid,
                        cell_id=c.cell_id,
                        bbox=c.bbox,
                        raw_text=c.raw_text,
                    )
                    for pg, tid, c in [
                        *head_ref,
                        (page.physical_page, table.table_id, stub),
                        (page.physical_page, table.table_id, value),
                    ]
                )
                role: SemanticRole = (
                    "inter_segment_elimination"
                    if re.search(r"抵销|抵消", label)
                    else "operating_segment"
                )
                proof = (_span(ir.document_version_id, key, sections[key], line),)
                deduct = (
                    raw is not None
                    and not raw.startswith(("-", "("))
                    and compact(header_text).startswith(("减：", "减:"))
                )
                result.append(
                    DimensionalObservation(
                        item_id=f"pdf_p{page.physical_page}_"
                        f"{table.table_id.rsplit('_', 1)[-1]}_{value.cell_id}",
                        metric_id=m,
                        semantic_role=role,
                        member_key=f"column_{col}",
                        member_label=label,
                        value_status="observed" if raw is not None else "not_reported",
                        raw_value=raw,
                        sign_convention="parentheses_negative"
                        if raw and raw.startswith("(")
                        else "elimination_deduction_positive_printed"
                        if deduct
                        else "as_printed",
                        missing_reason=None if raw is not None else "SOURCE_CELL_BLANK",
                        cell_evidence=refs,
                        span_evidence=proof,
                        sign_evidence=proof if deduct else (),
                    )
                )
    return tuple(result)


def _read_pages(path: Path) -> dict[int, str]:
    result = {}
    with pypdfium2.PdfDocument(path) as pdf:
        for i in range(len(pdf)):
            page = pdf[i]
            textpage = page.get_textpage()
            result[i + 1] = textpage.get_text_bounded().replace("\r\n", "\n")
            textpage.close()
            page.close()
    return result


@lru_cache(maxsize=4)
def read_schedule(
    path: Path, source_hash: str, uid: UUID, issuer: str, end: date
) -> PdfSchedule | None:
    if hashlib.sha256(path.read_bytes()).hexdigest() != source_hash:
        raise ValueError("PDF_SOURCE_HASH_CHANGED")
    texts = _read_pages(path)
    # Existing unruled external/intersegment and printed-total layouts have their
    # own hierarchical-header reader. Preserve that path and its narrative findings.
    if any(
        "抵销" in t
        and (
            ("对外交易收入" in t and "分部间交易收入" in t)
            or re.search(r"(?:^|\n)分部收入\s*[\d(]", t)
        )
        for t in texts.values()
    ):
        return None
    headings = [(p, m.start()) for p, t in texts.items() for m in _HEADING.finditer(t)]
    financials = [(p, m.start()) for p, t in texts.items() for m in _FINANCIAL.finditer(t)]
    no_note = not headings and not financials
    if no_note and any(single_segment(t) for t in texts.values()):
        # Preserve the legacy explicit exemption reader, including unnumbered prose.
        return None
    first_text_page = next((p for p, t in texts.items() if t.strip()), None)
    if first_text_page is None:
        return None

    # Prefer the final explicit note over policies, MD&A, percentages and TOC references.
    def route_score(candidate: tuple[int, int]) -> tuple[int, int, int]:
        page, pos = candidate
        window = "\n".join(
            [texts[page][pos:], *[texts[p] for p in range(page + 1, min(page + 4, len(texts) + 1))]]
        )
        stop = _END.search(window)
        window = window[: stop.start()] if stop else window
        numeric = len(re.findall(r"\d[\d,]+\.\d{2}", window))
        score = (
            100
            if _FINANCIAL.search(window) and numeric >= 3
            else 20
            if single_segment(window)
            else 10
        )
        return score, page, pos

    start, offset = (
        max(headings or financials, key=route_score) if not no_note else (first_text_page, 0)
    )
    selected = {}
    for p in range(start, min(start + (1 if no_note else 6), len(texts) + 1)):
        t = texts[p][offset:] if p == start else texts[p]
        stop = _END.search(t)
        if stop:
            # Keep the explicit explanation after the "no reportable segments" heading.
            if stop[0] == "公司无报告分部的":
                later = re.search(
                    r"其他对投资者决策|母公司财务报表主要项目|[（(]4[）)]", t[stop.end() :]
                )
                if later:
                    t = t[: stop.end() + later.start()]
            else:
                t = t[: stop.start()]
        # A failed note search is an abstention, not permission to substitute MD&A.
        # Keep the cover as source identity; it does not prove global non-disclosure.
        selected[p] = t[:500] if no_note else t
        if stop:
            break
    sections = {(p, f"pdf_segment_note_p{p}"): t for p, t in selected.items()}
    combined = "\n".join(selected.values())
    exempt = single_segment(combined)
    pages = []
    raw_unit = None
    # Import locally to keep the legacy parser as a fallback for unruled layouts.
    from quant_doc2db.extraction.segment_table import _UNIT_DECL_MAP

    with pdfplumber.open(path) as pdf:
        previous_table = None
        previous_page = 0
        for p, selected_text in selected.items():
            page = pdf.pages[p - 1]
            lines = page.extract_text_lines()
            relevant = [line for line in lines if _FINANCIAL.search(compact(line["text"]))]
            low = relevant[-1]["bottom"] if relevant else 0
            endings = [line["top"] for line in lines if _END.search(compact(line["text"]))]
            high = min(endings) if endings else page.height
            before = page.extract_text() or ""
            for pat, name in _UNIT_DECL_MAP:
                if pat.search(compact(selected_text)):
                    if raw_unit is not None and raw_unit != name:
                        return None
                    raw_unit = name
                    break
            prior = [
                line["top"]
                for line in lines
                if re.match(r"(?:上年|上期|同期)分部|(?:上年|上期)同期分部", compact(line["text"]))
            ]
            if prior:
                high = min(high, min(prior))
            tables = (
                []
                if exempt or no_note
                else _tables(
                    page,
                    low,
                    high,
                    end.year,
                    previous_table if p == previous_page + 1 else None,
                    pdf.pages[p] if p + 1 in selected else None,
                )
            )
            if tables:
                previous_table, previous_page = tables[-1], p
            pages.append(
                IRPage(
                    physical_page=p,
                    printed_page=None,
                    width=page.width,
                    height=page.height,
                    rotation=page.rotation,
                    tables=tuple(tables),
                )
            )
            # Preserve raw native text for every routed page, including unit declarations.
            sections[(p, f"pdf_segment_native_p{p}")] = before
        selected_pages = {page.physical_page: page for page in pages}
        pages = [
            selected_pages.get(
                i,
                IRPage(
                    physical_page=i,
                    printed_page=None,
                    width=page.width,
                    height=page.height,
                    rotation=page.rotation,
                    tables=(),
                ),
            )
            for i, page in enumerate(pdf.pages, 1)
        ]
    ir = DocumentIR(
        schema_version="document_ir.v1",
        document_version_id=uid,
        source_bytes_sha256=source_hash,
        parser_name=PARSER,
        parser_revision="1",
        parse_config_hash=hashlib.sha256(b"segment-ruled-grid-v1").hexdigest(),
        pages=tuple(pages),
        evidence_sets=(),
        issues=(),
    )
    sections.update(grid_sections(ir))
    observations = schedule_observations(ir)
    if observations and raw_unit is None:
        # Bind an actual financial-statement unit declaration. No magnitude inference.
        for p, text in texts.items():
            if "合并利润表" not in compact(text) or re.search(r"……|\.{5,}", text):
                continue
            for pat, name in _UNIT_DECL_MAP:
                if pat.search(compact(text)):
                    raw_unit = name
                    sections[(p, f"pdf_segment_unit_p{p}")] = text
                    break
            if raw_unit:
                break
    if not observations:
        # Let the mature geometry reader handle unruled numeric schedules, but never
        # silently substitute MD&A product or geographic tables for a missing note.
        if any(re.search(r"(?:对外交易收入|分部收入)\s+[\d(]", t) for t in selected.values()):
            return None
        unreadable = bool(
            re.search(r"营业收入|主营业务|净利润", compact(combined))
            and re.search(r"\d[\d,]+\.\d{2}", combined)
        )
        key = next(
            (
                k
                for k, t in sections.items()
                if k[1].startswith("pdf_segment_note_") and single_segment(t)
            ),
            next(iter(sections)),
        )
        quote = sections[key]
        observations = (
            DimensionalObservation(
                item_id="segment_status",
                metric_id="revenue",
                semantic_role="operating_segment",
                member_key="single_operating_segment" if exempt else "segment_not_reported",
                member_label="单一经营分部" if exempt else "报告分部",
                value_status="not_applicable"
                if exempt
                else "unreadable"
                if unreadable
                else "not_reported",
                raw_value=None,
                sign_convention="as_printed",
                missing_reason="SINGLE_OPERATING_SEGMENT_DISCLOSED"
                if exempt
                else "UNSUPPORTED_SEGMENT_TABLE_GEOMETRY"
                if unreadable
                else "NO_VERIFIABLE_SEGMENT_NOTE"
                if no_note
                else "NO_REPORTED_SEGMENT_TABLE",
                span_evidence=(_span(uid, key, sections[key], quote),),
            ),
        )
    bundle = DimensionalFactBundle(
        bundle_version_id=uuid4(),
        document_version_id=uid,
        issuer_id=issuer,
        domain_type="segment_disclosure",
        scope="consolidated",
        period_kind="duration",
        period_start=date(end.year, 1, 1),
        period_end=end,
        currency="CNY",
        raw_unit=raw_unit,
        observations=observations,
    )
    return PdfSchedule(bundle, sections, ir)


def bind_schedule(bundle: DimensionalFactBundle, schedule: PdfSchedule) -> DimensionalFactBundle:
    reference = schedule.bundle.observations
    if all(o.value_status != "observed" for o in reference):
        return bundle.model_copy(
            update={"observations": reference, "issues": (), "raw_unit": schedule.bundle.raw_unit}
        )
    result: list[DimensionalObservation] = []
    abstained = 0
    for obs in bundle.observations:
        choices = [
            o
            for o in reference
            if o.metric_id == obs.metric_id
            and caption(o.member_label) == caption(obs.member_label)
            and o.raw_value == (number(obs.raw_value) if obs.raw_value else None)
        ]
        if len(choices) != 1:
            abstained += 1
            continue
        ref = choices[0]
        # The model must name this source page; identical values on different pages
        # are not enough to establish an unambiguous binding.
        if obs.span_evidence and not any(
            s.physical_page == ref.span_evidence[0].physical_page for s in obs.span_evidence
        ):
            abstained += 1
            continue
        if ref.item_id not in {o.item_id for o in result}:
            result.append(
                ref.model_copy(
                    update={
                        "sign_convention": ref.sign_convention
                        if ref.sign_evidence
                        or ref.metric_id != "revenue"
                        or (
                            ref.semantic_role == "inter_segment_elimination"
                            and obs.sign_convention == "ambiguous"
                        )
                        else obs.sign_convention,
                        "sign_evidence": ref.sign_evidence
                        or (ref.span_evidence if obs.sign_evidence else ()),
                    }
                )
            )
    if not result:
        result = [
            DimensionalObservation(
                item_id="segment_not_reported",
                metric_id="revenue",
                semantic_role="operating_segment",
                member_key="segment_not_reported",
                member_label="报告分部",
                value_status="not_reported",
                raw_value=None,
                sign_convention="as_printed",
                missing_reason="NO_GROUNDED_SEGMENT_OBSERVATIONS",
            )
        ]
    issues = (
        (
            GeneralIssue(
                code="INFO_UNGROUNDED_OBSERVATION_ABSTAINED",
                reason=f"{abstained} candidates outside the authoritative source grid",
            ),
        )
        if abstained
        else ()
    )
    return bundle.model_copy(
        update={
            "observations": tuple(result),
            "issues": issues,
            "raw_unit": schedule.bundle.raw_unit,
        }
    )


def coverage_checks(bundle: DimensionalFactBundle, ir: DocumentIR) -> list[GeneralizedRuleCheck]:
    expected = schedule_observations(ir)
    result = []
    for m in sorted({o.metric_id for o in expected}):
        needed = {o.item_id: o for o in expected if o.metric_id == m}
        actual = {o.item_id: o for o in bundle.observations if o.metric_id == m}
        matched = set()
        mismatched = []
        for key, obs in actual.items():
            ref = needed.get(key)
            if (
                not ref
                or (
                    obs.metric_id != "revenue"
                    and obs.sign_convention
                    in {"elimination_deduction_positive_printed", "ambiguous"}
                    and obs.sign_convention != ref.sign_convention
                )
                or (
                    obs.member_label,
                    obs.metric_id,
                    obs.semantic_role,
                    obs.raw_value,
                    obs.value_status,
                    obs.cell_evidence,
                )
                != (
                    ref.member_label,
                    ref.metric_id,
                    ref.semantic_role,
                    ref.raw_value,
                    ref.value_status,
                    ref.cell_evidence,
                )
            ):
                # Empty placeholders can be replaced by source-backed recovery.
                if obs.missing_reason != "NO_GROUNDED_SEGMENT_OBSERVATIONS":
                    mismatched.append(key)
            else:
                matched.add(key)
        count = len(needed) - len(matched)
        result.append(
            GeneralizedRuleCheck(
                rid=f"pdf_source_coverage_{m}",
                metric_id=m,
                state="FAIL" if count or mismatched else "PASS",
                lhs_value=Decimal(len(matched)),
                rhs_value=Decimal(len(needed)),
                residual=Decimal(-count),
                allowed_error=Decimal(0),
                suspect_item_ids=tuple(mismatched),
                reason_code="PDF_SOURCE_CELL_IDENTITY_MISMATCH"
                if mismatched
                else "PDF_SOURCE_COMPONENT_MISSING"
                if count
                else "PDF_SOURCE_COVERAGE_VERIFIED",
            )
        )
    return result
