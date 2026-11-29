"""Production native-PDF ParserAdapter with ruled-grid extraction and sparse-table fallback."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import UUID

import pdfplumber

from quant_doc2db.application.contracts import MAX_CONTRACT_BYTES
from quant_doc2db.contracts.common import Contract, Issue
from quant_doc2db.contracts.errors import ErrorCode, ErrorReport
from quant_doc2db.contracts.ir import DocumentIR, HeaderNode, IRCell, IRPage, IRTable
from quant_doc2db.parsing.geometry import PageGeometry, normalize_rotation
from quant_doc2db.parsing.prefilter import PREFILTER_VERSION, PagePrefilter, PrefilterResult

_NUMERIC_OR_NULL_RE = re.compile(r"^(?:\(?[−-]?\d[\d,]*(?:\.\d+)?\)?|—|--|-|－|不适用)$")
_HEADER_HINT_RE = re.compile(
    r"项目|资产|负债|权益|附注|期末|期初|年初|年末|调整|合并|公司|本集团|20\d{2}\s*年|\d{1,2}\s*月\s*\d{1,2}\s*日"
)
_CONTEXT_HINT_RE = re.compile(
    r"资产负债表|单位\s*[:：为]|金额单位|货币单位|人民币|千元|万元|百万元|亿元|"
    r"币种|编制单位|公司名称|（续）|\(续\)|^20\d{2}年0?\d{1,2}月0?\d{1,2}日$"
)
_STANDALONE_OTHER_STMT_RE = re.compile(
    r"(?:^|[123456789一二三四五六七八九十][、.．]\s*)"
    r"(?:母公司资产负债表|公司资产负债表|"
    r"(?:合并)?[^\n]{0,12}(?:利润表|现金流量表|所有者权益变动表|股东权益变动表))"
)
_BS_START_HEADING_RE = re.compile(
    r"(?:^|[123456789一二三四五六七八九十][、.．]\s*|(?:未经审计))(?:合并资产负债表|合并及公司资产负债表)$"
)
_PURE_PAGE_NO_RE = re.compile(r"^(?:第\s*)?\d{1,4}(?:\s*页|\s*/\s*\d{1,4})?$")
_GRID_X_SNAP_PT = 8.0
_GRID_Y_SNAP_PT = 3.0


class ParseError(Exception):
    def __init__(self, reason_code: str, *, retryable: bool = False) -> None:
        self.report = ErrorReport(
            error_code=ErrorCode.PARSE_FAILED,
            stage="parse",
            retryable=retryable,
            reason_code=reason_code,
        )
        super().__init__(reason_code)


class ParserConfig(Contract):
    schema_version: Literal["parser_config.v1"] = "parser_config.v1"
    parser_name: Literal["pdfplumber"] = "pdfplumber"
    prefilter_version: str = PREFILTER_VERSION
    max_selected_pages: int = 8
    enable_sparse_fallback: bool = True
    line_y_tolerance_pt: float = 3.0
    column_gap_pt: float = 4.5

    def config_hash(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class ParseDiagnostics:
    total_pages: int
    selected_pages: tuple[int, ...]
    ruled_table_pages: tuple[int, ...]
    sparse_fallback_pages: tuple[int, ...]
    continuation_links: tuple[tuple[str, str], ...]
    ir_byte_length: int


class ParserAdapter(Protocol):
    def parse(
        self,
        pdf_path: Path,
        *,
        document_version_id: UUID,
        source_bytes_sha256: str | None = None,
    ) -> tuple[DocumentIR, ParseDiagnostics]: ...


@dataclass
class _WordLine:
    words: list[dict[str, Any]]
    x0: float
    top: float
    x1: float
    bottom: float

    @property
    def text(self) -> str:
        return " ".join(w["text"] for w in self.words).strip()

    @property
    def compact(self) -> str:
        return re.sub(r"\s+", "", self.text)


def _group_words_into_lines(words: list[dict[str, Any]], y_tol: float) -> list[_WordLine]:
    sorted_words = sorted(words, key=lambda w: ((w["top"] + w["bottom"]) / 2.0, w["x0"]))
    lines: list[_WordLine] = []
    for w in sorted_words:
        if not str(w.get("text", "")).strip():
            continue
        w_mid = (float(w["top"]) + float(w["bottom"])) / 2.0
        placed = False
        for ln in reversed(lines[-4:]):
            ln_mid = (ln.top + ln.bottom) / 2.0
            if abs(w_mid - ln_mid) <= y_tol:
                ln.words.append(w)
                ln.x0 = min(ln.x0, float(w["x0"]))
                ln.top = min(ln.top, float(w["top"]))
                ln.x1 = max(ln.x1, float(w["x1"]))
                ln.bottom = max(ln.bottom, float(w["bottom"]))
                placed = True
                break
        if not placed:
            lines.append(
                _WordLine(
                    words=[w],
                    x0=float(w["x0"]),
                    top=float(w["top"]),
                    x1=float(w["x1"]),
                    bottom=float(w["bottom"]),
                )
            )
    for ln in lines:
        ln.words.sort(key=lambda w: float(w["x0"]))
    return sorted(lines, key=lambda ln: (ln.top, ln.x0))


def _as_box4(raw: Any) -> tuple[float, float, float, float]:
    return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))


def _box_overlaps(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> bool:
    return a[0] < b[2] - 1.0 and b[0] < a[2] - 1.0 and a[1] < b[3] - 1.0 and b[1] < a[3] - 1.0


def _build_header_tree(
    cells: list[IRCell], row_count: int, column_count: int
) -> tuple[HeaderNode, ...]:
    from quant_doc2db.parsing.localizer import build_hierarchical_header_tree

    return build_hierarchical_header_tree(cells, row_count, column_count)


def _infer_title(
    context_lines: list[_WordLine], *, max_bottom_y: float | None = None
) -> str | None:
    for ln in context_lines:
        if max_bottom_y is not None and ln.bottom > max_bottom_y + 4.0:
            continue
        if "资产负债表" in ln.compact:
            return ln.text
    return None


class PdfPlumberParserAdapter:
    """Deterministic native PDF parser producing strict DocumentIR.v1 with reversible bboxes."""

    def __init__(self, config: ParserConfig | None = None) -> None:
        self.config = config or ParserConfig()
        self.prefilter = PagePrefilter(max_selected_pages=self.config.max_selected_pages)
        self.parser_revision = pkg_version("pdfplumber")
        self.parse_config_hash = self.config.config_hash()

    @staticmethod
    def _is_usable_ruled_table(table: Any, geom: PageGeometry) -> bool:
        boxes = [tuple(float(v) for v in b) for b in table.cells if b is not None]
        if not boxes:
            return False
        xs = sorted({round(b[i], 3) for b in boxes for i in (0, 2)})
        ys = sorted({round(b[i], 3) for b in boxes for i in (1, 3)})
        col_count = len(xs) - 1
        row_count = len(ys) - 1
        if col_count < 2 or row_count < 2:
            return False
        tbl_x0, _, tbl_x1, _ = (float(v) for v in table.bbox)
        span_ratio = (tbl_x1 - tbl_x0) / geom.width
        left_rel = (tbl_x0 - geom.origin_x) / geom.width
        # Reject narrow underline strips on the right half of the page (e.g. byd_2025fy p.123).
        return span_ratio >= 0.42 and left_rel <= 0.40

    @staticmethod
    def _snap_axis(coords: list[float], tol: float) -> list[float]:
        if not coords:
            return []
        clusters: list[list[float]] = [[coords[0]]]
        for val in coords[1:]:
            if val - clusters[-1][-1] < tol and val - clusters[-1][0] < tol * 2.0:
                clusters[-1].append(val)
            else:
                clusters.append([val])
        if len(clusters) == 1:
            return [coords[0], coords[-1]] if coords[-1] > coords[0] else [coords[0]]
        snapped: list[float] = [clusters[0][0]]
        for cl in clusters[1:-1]:
            snapped.append(sum(cl) / len(cl))
        snapped.append(clusters[-1][-1])
        return snapped

    def _convert_ruled_table(
        self,
        table: Any,
        geom: PageGeometry,
        table_id: str,
        *,
        title: str | None,
        force_kind: Literal["statement", "context"] | None = None,
    ) -> IRTable:
        raw_boxes = sorted({_as_box4(b) for b in table.cells if b is not None})
        raw_xs = sorted({round(b[i], 3) for b in raw_boxes for i in (0, 2)})
        raw_ys = sorted({round(b[i], 3) for b in raw_boxes for i in (1, 3)})
        xs = self._snap_axis(raw_xs, _GRID_X_SNAP_PT)
        ys = self._snap_axis(raw_ys, _GRID_Y_SNAP_PT)
        if len(xs) < 2:
            xs = [raw_xs[0], raw_xs[-1]]
        if len(ys) < 2:
            ys = [raw_ys[0], raw_ys[-1]]

        def _nearest_idx(grid: list[float], val: float) -> int:
            return min(range(len(grid)), key=lambda idx: abs(grid[idx] - val))

        texts: dict[tuple[float, float, float, float], str] = {}
        for row_obj, values in zip(table.rows, table.extract(), strict=True):
            for box, value in zip(row_obj.cells, values, strict=True):
                if box is not None:
                    key = _as_box4(box)
                    texts[key] = (value or "").strip()

        # Deduplicate cells collapsing onto identical snapped grid slots (e.g. 5pt border slivers).
        candidates: list[tuple[int, int, int, int, tuple[float, float, float, float], str]] = []
        for box in raw_boxes:
            raw_txt = texts.get(box, "")
            c0_raw = _nearest_idx(xs, box[0])
            c1_raw = _nearest_idx(xs, box[2])
            r0_raw = _nearest_idx(ys, box[1])
            r1_raw = _nearest_idx(ys, box[3])
            if (c0_raw == c1_raw or r0_raw == r1_raw) and not raw_txt:
                continue
            r0 = min(r0_raw, len(ys) - 2)
            r1 = max(r0 + 1, r1_raw)
            c0 = min(c0_raw, len(xs) - 2)
            c1 = max(c0 + 1, c1_raw)
            candidates.append((r0, r1, c0, c1, box, raw_txt))

        # Sort so non-empty, larger-area cells win if a sliver overlaps a real cell after snapping.
        candidates.sort(
            key=lambda item: (
                item[0],
                item[2],
                0 if item[5] else 1,
                -((item[4][2] - item[4][0]) * (item[4][3] - item[4][1])),
            )
        )
        occupied: set[tuple[int, int]] = set()
        cells: list[IRCell] = []
        numeric_cell_hits = 0
        header_cell_hits = 0
        for r0, r1, c0, c1, box, raw_txt in candidates:
            slots = {(r, c) for r in range(r0, r1) for c in range(c0, c1)}
            if slots & occupied:
                continue
            occupied |= slots
            compact_txt = re.sub(r"\s+", "", raw_txt)
            if _NUMERIC_OR_NULL_RE.fullmatch(compact_txt):
                numeric_cell_hits += 1
            if _HEADER_HINT_RE.search(compact_txt):
                header_cell_hits += 1
            native_box, norm_box = geom.clamp_and_project(box)
            cells.append(
                IRCell(
                    cell_id=f"{table_id}.c{len(cells)}",
                    row_index=r0,
                    column_index=c0,
                    row_span=r1 - r0,
                    column_span=c1 - c0,
                    raw_text=raw_txt,
                    bbox=norm_box,
                    native_bbox=native_box,
                    transform=geom.transform,
                )
            )
        cells.sort(key=lambda c: (c.row_index, c.column_index))

        if force_kind is not None:
            kind: Literal["statement", "context"] = force_kind
        else:
            is_stmt = (len(ys) - 1 >= 4 and numeric_cell_hits >= 2) or (
                len(ys) - 1 >= 2 and numeric_cell_hits >= 1 and header_cell_hits >= 2
            )
            kind = "statement" if is_stmt else "context"
        return IRTable(
            table_id=table_id,
            kind=kind,
            title=title if kind == "statement" else None,
            continuation_of=None,
            row_count=len(ys) - 1,
            column_count=len(xs) - 1,
            header_tree=(
                _build_header_tree(cells, len(ys) - 1, len(xs) - 1) if kind == "statement" else ()
            ),
            unit_evidence_ids=(),
            scope_evidence_ids=(),
            cells=tuple(cells),
        )

    def _build_context_table(
        self,
        lines: list[_WordLine],
        geom: PageGeometry,
        table_id: str,
    ) -> IRTable | None:
        kept = [
            ln
            for ln in lines
            if ln.compact
            and not _PURE_PAGE_NO_RE.fullmatch(ln.compact)
            and _CONTEXT_HINT_RE.search(ln.compact)
        ]
        if not kept:
            return None
        cells: list[IRCell] = []
        for idx, ln in enumerate(kept):
            native_box, norm_box = geom.clamp_and_project((ln.x0, ln.top, ln.x1, ln.bottom))
            cells.append(
                IRCell(
                    cell_id=f"{table_id}.ctx{idx}",
                    row_index=idx,
                    column_index=0,
                    row_span=1,
                    column_span=1,
                    raw_text=ln.text,
                    bbox=norm_box,
                    native_bbox=native_box,
                    transform=geom.transform,
                )
            )
        return IRTable(
            table_id=table_id,
            kind="context",
            title=None,
            continuation_of=None,
            row_count=len(cells),
            column_count=1,
            header_tree=(),
            unit_evidence_ids=(),
            scope_evidence_ids=(),
            cells=tuple(cells),
        )

    def _reconstruct_sparse_page(
        self,
        all_lines: list[_WordLine],
        geom: PageGeometry,
        page_stem: str,
    ) -> list[IRTable]:
        """Reconstructs borderless/sparse statement tables via X-band clustering of word tokens."""
        # Filter running top banner and bare bottom page numbers.
        body_lines: list[_WordLine] = []
        for idx, ln in enumerate(all_lines):
            rel_top = (ln.top - geom.origin_y) / geom.height
            rel_bot = (ln.bottom - geom.origin_y) / geom.height
            if (
                idx == 0
                and rel_top < 0.075
                and ("报告全文" in ln.compact or "季度报告" in ln.compact)
            ):
                continue
            if rel_bot > 0.92 and _PURE_PAGE_NO_RE.fullmatch(ln.compact):
                continue
            body_lines.append(ln)

        if not body_lines:
            return []

        # If an explicit Consolidated Balance Sheet title appears on this page, ignore preceding
        # narrative/tables from earlier report sections, while preserving immediate section-level
        # unit declarations right above the title (e.g. byd_2025fy p.123, byd_2026h1 p.66).
        bs_heading_idx: int | None = None
        pre_section_unit_lines: list[_WordLine] = []
        for idx, ln in enumerate(body_lines):
            if _BS_START_HEADING_RE.search(ln.compact):
                bs_heading_idx = idx
                break
        if bs_heading_idx is not None:
            for prev_ln in body_lines[max(0, bs_heading_idx - 4) : bs_heading_idx]:
                if re.search(r"(?:单位\s*[:：为]|金额单位|货币单位)", prev_ln.compact):
                    pre_section_unit_lines.append(prev_ln)
            body_lines = body_lines[bs_heading_idx:]

        # Locate the first table header or data row.
        table_start = 0
        found_table_start = False
        for idx, ln in enumerate(body_lines):
            has_num = (
                sum(
                    1
                    for w in ln.words
                    if _NUMERIC_OR_NULL_RE.fullmatch(w["text"].strip())
                    and (float(w["x0"]) - geom.origin_x) / geom.width >= 0.35
                )
                >= 1
            )
            is_hdr = bool(
                re.search(r"(?:20\d{2}\s*年|期末|期初|附注)", ln.compact)
                and not ln.compact.startswith(("单位", "(除特别", "（除特别", "财务附注中报表"))
                and not re.fullmatch(r"20\d{2}年\d{1,2}月\d{1,2}日", ln.compact)
            )
            if is_hdr or has_num:
                table_start = idx
                found_table_start = True
                break

        if not found_table_start:
            ctx_only = self._build_context_table(body_lines, geom, f"{page_stem}.context")
            return [ctx_only] if ctx_only is not None else []

        pre_lines = body_lines[:table_start]
        # Exclude trailing sign-off lines and any subsequent financial statement starting below.
        stmt_lines: list[_WordLine] = []
        post_lines: list[_WordLine] = []
        hit_footer = False
        for ln in body_lines[table_start:]:
            if _STANDALONE_OTHER_STMT_RE.search(ln.compact) and "续" not in ln.compact:
                hit_footer = True
            if any(
                k in ln.compact
                for k in ("法定代表人", "主管会计工作负责人", "会计机构负责人", "企业负责人")
            ):
                hit_footer = True
            if hit_footer:
                post_lines.append(ln)
            else:
                stmt_lines.append(ln)

        out_tables: list[IRTable] = []
        ctx_tbl = self._build_context_table(
            pre_section_unit_lines + pre_lines + post_lines, geom, f"{page_stem}.context"
        )
        if ctx_tbl is not None:
            out_tables.append(ctx_tbl)

        # Discover value-column X intervals from numeric/null tokens in data rows.
        num_intervals: list[tuple[float, float]] = []
        data_row_count = 0
        for ln in stmt_lines:
            # Skip wrapped narrative sentences whose right-hand tokens sit next to prose words.
            non_num_right = [
                w
                for w in ln.words
                if not _NUMERIC_OR_NULL_RE.fullmatch(w["text"].strip())
                and (float(w["x0"]) - geom.origin_x) / geom.width >= 0.45
                and not _HEADER_HINT_RE.search(w["text"])
            ]
            if non_num_right:
                continue
            row_nums = [
                (float(w["x0"]), float(w["x1"]))
                for w in ln.words
                if _NUMERIC_OR_NULL_RE.fullmatch(w["text"].strip())
                and (float(w["x0"]) - geom.origin_x) / geom.width >= 0.35
            ]
            if len(row_nums) >= 2 or (
                len(row_nums) == 1 and float(ln.words[0]["x0"]) < row_nums[0][0] - 30.0
            ):
                num_intervals.extend(row_nums)
                data_row_count += 1

        if not num_intervals or data_row_count < 2:
            return out_tables

        # Cluster right-aligned numeric/null tokens primarily by right-edge x1 so wide 9-12 digit
        # totals never merge adjacent columns (e.g. midea_2025fy p.132-133 4 value columns).
        num_intervals.sort(key=lambda iv: iv[1])
        x1_clusters: list[list[tuple[float, float]]] = []
        x1_tol = max(12.0, self.config.column_gap_pt * 2.5)
        for x0, x1 in num_intervals:
            placed = False
            for cl in x1_clusters:
                mean_x1 = sum(iv[1] for iv in cl) / len(cl)
                if abs(x1 - mean_x1) <= x1_tol:
                    cl.append((x0, x1))
                    placed = True
                    break
            if not placed:
                x1_clusters.append([(x0, x1)])
        merged_val_bands: list[tuple[float, float]] = sorted(
            ((min(iv[0] for iv in cl), max(iv[1] for iv in cl)) for cl in x1_clusters),
            key=lambda b: b[1],
        )

        first_val_x0 = merged_val_bands[0][0]
        # Detect optional Note ("附注") column between row labels and first_val_x0.
        note_words = [
            (float(w["x0"]), float(w["x1"]))
            for ln in stmt_lines
            for w in ln.words
            if float(w["x1"]) < first_val_x0 - 4.0
            and (float(w["x0"]) - geom.origin_x) / geom.width >= 0.36
            and (
                "附注" in w["text"]
                or re.fullmatch(r"(?:\d{1,3}|[一二三四五六七八九十]+[\(（]\d+[\)）])", w["text"])
            )
        ]

        col_anchors: list[tuple[float, float]] = []
        min_page_x = min(ln.x0 for ln in stmt_lines)
        if note_words:
            note_x0 = min(nw[0] for nw in note_words)
            note_x1 = max(nw[1] for nw in note_words)
            col_anchors.append((min_page_x, max(min_page_x + 20.0, note_x0 - 4.0)))
            col_anchors.append((note_x0, note_x1))
        else:
            col_anchors.append((min_page_x, max(min_page_x + 20.0, first_val_x0 - 6.0)))
        col_anchors.extend(merged_val_bands)

        # Assign words on each line to the best column index in [0 .. len(col_anchors) - 1].
        first_val_col = len(col_anchors) - len(merged_val_bands)
        left_boundaries: list[float] = [
            (col_anchors[i][1] + col_anchors[i + 1][0]) / 2.0 for i in range(first_val_col)
        ]
        val_right_edges: list[float] = [b[1] for b in merged_val_bands]

        def _col_for_word(w: dict[str, Any]) -> int:
            wx0 = float(w["x0"])
            wx1 = float(w["x1"])
            wx_mid = (wx0 + wx1) / 2.0
            for c_idx, split_x in enumerate(left_boundaries):
                if wx_mid < split_x:
                    return c_idx
            for offset, rx1 in enumerate(val_right_edges[:-1]):
                next_rx1 = val_right_edges[offset + 1]
                # Right-aligned columns: assign to column offset if word ends near or before rx1
                if wx1 <= rx1 + min(6.0, (next_rx1 - rx1) * 0.25):
                    return first_val_col + offset
            return len(col_anchors) - 1

        cells: list[IRCell] = []
        stmt_table_id = f"{page_stem}.sparse.0"
        cell_seq = 0
        for r_idx, ln in enumerate(stmt_lines):
            by_col: dict[int, list[dict[str, Any]]] = {}
            for w in ln.words:
                by_col.setdefault(_col_for_word(w), []).append(w)
            for c_idx in sorted(by_col):
                c_words = by_col[c_idx]
                txt = " ".join(w["text"] for w in c_words).strip()
                if not txt:
                    continue
                cx0 = min(float(w["x0"]) for w in c_words)
                cy0 = min(float(w["top"]) for w in c_words)
                cx1 = max(float(w["x1"]) for w in c_words)
                cy1 = max(float(w["bottom"]) for w in c_words)
                native_box, norm_box = geom.clamp_and_project((cx0, cy0, cx1, cy1))
                cells.append(
                    IRCell(
                        cell_id=f"{stmt_table_id}.c{cell_seq}",
                        row_index=r_idx,
                        column_index=c_idx,
                        row_span=1,
                        column_span=1,
                        raw_text=txt,
                        bbox=norm_box,
                        native_bbox=native_box,
                        transform=geom.transform,
                    )
                )
                cell_seq += 1

        if cells:
            out_tables.append(
                IRTable(
                    table_id=stmt_table_id,
                    kind="statement",
                    title=_infer_title(pre_lines),
                    continuation_of=None,
                    row_count=len(stmt_lines),
                    column_count=len(col_anchors),
                    header_tree=_build_header_tree(cells, len(stmt_lines), len(col_anchors)),
                    unit_evidence_ids=(),
                    scope_evidence_ids=(),
                    cells=tuple(cells),
                )
            )
        return out_tables

    def parse(
        self,
        pdf_path: Path,
        *,
        document_version_id: UUID,
        source_bytes_sha256: str | None = None,
        selected_pages_override: tuple[int, ...] | None = None,
        section_scope: Literal["consolidated_bs", "parent_bs"] = "consolidated_bs",
    ) -> tuple[DocumentIR, ParseDiagnostics]:
        if not pdf_path.is_file():
            raise ParseError("PDF_FILE_NOT_FOUND")
        raw_pdf_bytes = pdf_path.read_bytes()
        if not raw_pdf_bytes.startswith(b"%PDF-"):
            raise ParseError("PDF_SIGNATURE_INVALID")
        actual_sha = hashlib.sha256(raw_pdf_bytes).hexdigest()
        if source_bytes_sha256 is not None and source_bytes_sha256 != actual_sha:
            raise ParseError("PDF_SOURCE_HASH_MISMATCH")

        prefilter_res: PrefilterResult = self.prefilter.select(pdf_path)
        active_pages = (
            selected_pages_override
            if selected_pages_override is not None
            else prefilter_res.selected_pages
        )
        issues: list[Issue] = (
            [] if selected_pages_override is not None else list(prefilter_res.issues)
        )

        pages_by_no: dict[int, IRPage] = {
            item.physical_page: IRPage(
                physical_page=item.physical_page,
                printed_page=item.printed_page,
                width=item.width,
                height=item.height,
                rotation=item.rotation,
                tables=(),
            )
            for item in prefilter_res.inventory
        }

        ruled_pages: list[int] = []
        sparse_pages: list[int] = []
        continuation_links: list[tuple[str, str]] = []
        prev_stmt_page: int | None = None
        prev_stmt_table_id: str | None = None
        prev_stmt_cols: int | None = None

        if active_pages:
            pdfminer_logger = logging.getLogger("pdfminer")
            prev_lvl = pdfminer_logger.level
            pdfminer_logger.setLevel(logging.ERROR)
            try:
                with pdfplumber.open(pdf_path) as pdf:
                    for page_no in active_pages:
                        page = pdf.pages[page_no - 1]
                        px0, py0, px1, py1 = (float(v) for v in page.bbox)
                        rot = normalize_rotation(page.rotation)
                        geom = PageGeometry(
                            origin_x=px0,
                            origin_y=py0,
                            width=float(page.width),
                            height=float(page.height),
                            rotation=rot,
                        )
                        page_stem = f"p{page_no}"
                        words = page.extract_words(
                            x_tolerance=2, y_tolerance=2, keep_blank_chars=False
                        )
                        all_lines = _group_words_into_lines(words, self.config.line_y_tolerance_pt)

                        raw_ruled = page.find_tables(
                            {"vertical_strategy": "lines", "horizontal_strategy": "lines"}
                        )
                        usable_ruled = [
                            t for t in raw_ruled if self._is_usable_ruled_table(t, geom)
                        ]

                        page_tables: list[IRTable] = []
                        bs_start_y: float | None = None
                        other_stmt_y: float | None = None
                        if section_scope == "parent_bs":
                            parent_start_re = re.compile(
                                r"(?:^|[123456789一二三四五六七八九十][、.．]\s*)(?:母公司资产负债表|公司资产负债表)$"
                            )
                            after_parent_re = re.compile(
                                r"(?:^|[123456789一二三四五六七八九十][、.．]\s*)"
                                r"(?:合并)?[^\n]{0,12}(?:利润表|现金流量表|所有者权益变动表|股东权益变动表)"
                            )
                            for ln in all_lines:
                                if bs_start_y is None and parent_start_re.search(ln.compact):
                                    bs_start_y = ln.top
                                elif after_parent_re.search(ln.compact) and "续" not in ln.compact:
                                    other_stmt_y = ln.top
                                    break
                        else:
                            for ln in all_lines:
                                if bs_start_y is None and _BS_START_HEADING_RE.search(ln.compact):
                                    bs_start_y = ln.top
                                elif (
                                    _STANDALONE_OTHER_STMT_RE.search(ln.compact)
                                    and "续" not in ln.compact
                                ):
                                    other_stmt_y = ln.top
                                    break

                        if usable_ruled:
                            ruled_boxes = [_as_box4(t.bbox) for t in usable_ruled]
                            outside_lines = [
                                ln
                                for ln in all_lines
                                if not any(
                                    _box_overlaps((ln.x0, ln.top, ln.x1, ln.bottom), rb)
                                    for rb in ruled_boxes
                                )
                                and (bs_start_y is None or ln.bottom >= bs_start_y - 36.0)
                                and (other_stmt_y is None or ln.top < other_stmt_y)
                            ]
                            ctx_tbl = self._build_context_table(
                                outside_lines, geom, f"{page_stem}.context"
                            )
                            if ctx_tbl is not None:
                                page_tables.append(ctx_tbl)
                            assigned_title = False
                            for t_idx, r_tbl in enumerate(usable_ruled):
                                tbl_top = float(r_tbl.bbox[1])
                                tbl_bot = float(r_tbl.bbox[3])
                                outside_target_band = (
                                    bs_start_y is not None and tbl_bot < bs_start_y
                                ) or (other_stmt_y is not None and tbl_top > other_stmt_y)
                                tbl_title = (
                                    _infer_title(outside_lines, max_bottom_y=tbl_top)
                                    if not outside_target_band and not assigned_title
                                    else None
                                )
                                converted = self._convert_ruled_table(
                                    r_tbl,
                                    geom,
                                    f"{page_stem}.lines.{t_idx}",
                                    title=tbl_title,
                                    force_kind="context" if outside_target_band else None,
                                )
                                if converted.kind == "statement":
                                    assigned_title = True
                                page_tables.append(converted)
                            if any(t.kind == "statement" for t in page_tables):
                                ruled_pages.append(page_no)

                        has_stmt = any(t.kind == "statement" for t in page_tables)
                        if not has_stmt and self.config.enable_sparse_fallback:
                            reconstructed = self._reconstruct_sparse_page(
                                all_lines, geom, page_stem
                            )
                            if reconstructed:
                                page_tables = reconstructed
                                if any(t.kind == "statement" for t in page_tables):
                                    sparse_pages.append(page_no)

                        # Link cross-page continuation_of for the primary statement table when
                        # consecutive pages belong to the same consolidated balance sheet.
                        stmt_indices = [
                            idx for idx, t in enumerate(page_tables) if t.kind == "statement"
                        ]
                        if stmt_indices:
                            first_idx = stmt_indices[0]
                            first_stmt = page_tables[first_idx]
                            first_stmt_top = min(c.native_bbox[1] for c in first_stmt.cells)
                            top_compact = "".join(
                                ln.compact for ln in all_lines if ln.bottom <= first_stmt_top + 2.0
                            )
                            if section_scope == "parent_bs":
                                starts_other_stmt = bool(
                                    re.search(
                                        r"(?:合并)?[^\n]{0,12}(?:利润表|现金流量表|所有者权益变动表|股东权益变动表)",
                                        top_compact,
                                    )
                                    and "续" not in top_compact
                                )
                            else:
                                starts_other_stmt = bool(
                                    _STANDALONE_OTHER_STMT_RE.search(top_compact)
                                    and "续" not in top_compact
                                )
                            if (
                                prev_stmt_page is not None
                                and prev_stmt_table_id is not None
                                and prev_stmt_cols is not None
                                and page_no == prev_stmt_page + 1
                                and not starts_other_stmt
                            ):
                                if first_stmt.column_count == prev_stmt_cols:
                                    page_tables[first_idx] = first_stmt.model_copy(
                                        update={"continuation_of": prev_stmt_table_id}
                                    )
                                    continuation_links.append(
                                        (prev_stmt_table_id, first_stmt.table_id)
                                    )
                                else:
                                    issues.append(
                                        Issue(
                                            code="CONTINUATION_COLUMN_COUNT_MISMATCH",
                                            reason=(
                                                f"page {page_no} statement columns "
                                                f"({first_stmt.column_count}) differ from prior "
                                                f"page {prev_stmt_page} ({prev_stmt_cols})"
                                            ),
                                            field_id=None,
                                            evidence_ids=(),
                                        )
                                    )
                            prev_stmt_page = page_no
                            prev_stmt_table_id = page_tables[first_idx].table_id
                            prev_stmt_cols = page_tables[first_idx].column_count

                        inv_entry = prefilter_res.inventory[page_no - 1]
                        pages_by_no[page_no] = IRPage(
                            physical_page=page_no,
                            printed_page=inv_entry.printed_page,
                            width=geom.width,
                            height=geom.height,
                            rotation=geom.rotation,
                            tables=tuple(page_tables),
                        )
                        page.close()
            finally:
                pdfminer_logger.setLevel(prev_lvl)

        ordered_pages = tuple(pages_by_no[i] for i in range(1, prefilter_res.total_pages + 1))
        ir = DocumentIR(
            schema_version="document_ir.v1",
            document_version_id=document_version_id,
            source_bytes_sha256=actual_sha,
            parser_name=self.config.parser_name,
            parser_revision=self.parser_revision,
            parse_config_hash=self.parse_config_hash,
            pages=ordered_pages,
            evidence_sets=(),
            issues=tuple(issues),
        )
        from quant_doc2db.parsing.localizer import StatementLocalizer

        ir = StatementLocalizer.bind_ir_context(ir)
        ir_bytes = ir.model_dump_json().encode("utf-8")
        if len(ir_bytes) > MAX_CONTRACT_BYTES:
            raise ParseError("IR_EXCEEDS_MAX_CONTRACT_BYTES")
        # Full JSON roundtrip re-validation to guarantee strict transport conformance.
        ir = DocumentIR.model_validate_json(ir_bytes)
        diagnostics = ParseDiagnostics(
            total_pages=prefilter_res.total_pages,
            selected_pages=active_pages,
            ruled_table_pages=tuple(ruled_pages),
            sparse_fallback_pages=tuple(sparse_pages),
            continuation_links=tuple(continuation_links),
            ir_byte_length=len(ir_bytes),
        )
        return ir, diagnostics
