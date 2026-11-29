"""W3.2 multi-row header trees, Consolidated/Parent column selection, and 5-role localization."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from quant_doc2db.contracts.candidate import (
    ColumnSelection,
    ContextKey,
    RawCandidate,
    RawObservation,
    StatementContext,
)
from quant_doc2db.contracts.common import Contract, FieldId, Issue, ValueStatus
from quant_doc2db.contracts.evidence import CellRef, EvidenceDraft, EvidenceSet
from quant_doc2db.contracts.ir import DocumentIR, HeaderNode, IRCell, IRPage, IRTable
from quant_doc2db.normalization.normalizer import resolve_field_label
from quant_doc2db.parsing.backproject import Backprojector
from quant_doc2db.validation.compiler import CompiledRuleSet
from quant_doc2db.validation.evidence import (
    _classify_scope_text,
    _extract_dates,
    _extract_units_and_currency,
    _is_whole_page_bbox,
)

LOCALIZER_VERSION = "statement_localizer.v1"

_NUMERIC_VALUE_RE = re.compile(r"^(?:\(?[−-]?\d[\d,]*(?:\.\d+)?\)?|—|--|-|－|不适用|/)$")
_BODY_SECTION_PREFIX_RE = re.compile(
    r"^(?:流动资产|非流动资产|流动负债|非流动负债|所有者权益|股东权益|"
    r"货币资金|短期借款|应付账款|长期借款|长期应付款|实收资本|股本|未分配利润|"
    r"其他非流动|无形资产|在建工程|结算备付金|衍生金融|租赁负债|专项储备|"
    r"预计负债|一般风险准备|代理买卖证券款|应收|存货|固定资产|负债合计|资产总计)"
)
_UNIT_DECL_RE = re.compile(
    r"(?:单位\s*[:：为]|金额单位|货币单位|(?:人民币)(?:元|千元|万元|百万元|亿元))"
)
_PROSE_NOISE_RE = re.compile(r"(?:不超过|不低于|回购|元/股|审议通过|股份总数)")
_DEFAULT_UNIT_ALIASES: tuple[str, ...] = (
    "人民币百万元",
    "人民币万元",
    "人民币千元",
    "人民币元",
    "百万元",
    "亿元",
    "万元",
    "千元",
    "元",
)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _cell_ref(doc_ver_id: UUID, page_no: int, table_id: str, cell: IRCell) -> CellRef:
    return CellRef(
        document_version_id=doc_ver_id,
        physical_page=page_no,
        table_id=table_id,
        cell_id=cell.cell_id,
        bbox=cell.bbox,
        raw_text=cell.raw_text,
    )


def _det_uuid(doc_ver_id: UUID, tag: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"quant-doc2db:{doc_ver_id}:{tag}")


def _detect_header_row_limit(
    cells: tuple[IRCell, ...] | list[IRCell],
    row_count: int,
    column_count: int,
) -> int:
    by_row: dict[int, list[IRCell]] = {}
    for cell in cells:
        by_row.setdefault(cell.row_index, []).append(cell)

    max_scan = min(5, row_count)
    header_limit = 0
    for r_idx in range(max_scan):
        row_cells = sorted(by_row.get(r_idx, ()), key=lambda c: c.column_index)
        if not row_cells:
            break
        first_col_texts = [_compact(c.raw_text) for c in row_cells if c.column_index == 0]
        if any(
            _BODY_SECTION_PREFIX_RE.match(t) or t.endswith(("合计", "总计"))
            for t in first_col_texts
            if t
        ):
            break
        # A row whose value columns contain non-year amounts is already a data row.
        val_cells = [
            c
            for c in row_cells
            if c.column_index >= (1 if column_count <= 3 else 2) and c.raw_text.strip()
        ]
        has_pure_amount = any(
            _NUMERIC_VALUE_RE.fullmatch(_compact(c.raw_text))
            and not re.fullmatch(r"20\d{2}", _compact(c.raw_text))
            for c in val_cells
        )
        if has_pure_amount:
            break
        header_limit = r_idx + 1
    return header_limit


def build_hierarchical_header_tree(
    cells: tuple[IRCell, ...] | list[IRCell],
    row_count: int,
    column_count: int,
) -> tuple[HeaderNode, ...]:
    """Constructs a multi-row nested column HeaderNode tree satisfying IRTable.cell_grid."""
    hdr_rows = _detect_header_row_limit(cells, row_count, column_count)
    if hdr_rows == 0:
        return ()

    hdr_cells = sorted(
        (c for c in cells if c.row_index < hdr_rows and c.raw_text.strip()),
        key=lambda c: (c.row_index, c.column_index, -c.column_span),
    )
    if not hdr_cells:
        return ()

    class _MutableNode:
        def __init__(self, start: int, span: int, cell_id: str) -> None:
            self.start = start
            self.span = span
            self.cell_ids: list[str] = [cell_id]
            self.children: list[_MutableNode] = []

        def contains(self, start: int, span: int) -> bool:
            return self.start <= start and start + span <= self.start + self.span

        def freeze(self) -> HeaderNode:
            return HeaderNode(
                axis="column",
                start_index=self.start,
                span=self.span,
                cell_ids=tuple(self.cell_ids),
                children=tuple(ch.freeze() for ch in self.children),
            )

    roots: list[_MutableNode] = []

    def _insert(nodes: list[_MutableNode], cell: IRCell) -> bool:
        for node in nodes:
            if node.contains(cell.column_index, cell.column_span):
                if not _insert(node.children, cell):
                    node.children.append(
                        _MutableNode(cell.column_index, cell.column_span, cell.cell_id)
                    )
                return True
        return False

    for cell in hdr_cells:
        if not _insert(roots, cell):
            roots.append(_MutableNode(cell.column_index, cell.column_span, cell.cell_id))

    return tuple(r.freeze() for r in roots)


def _header_cells_for_column(
    table_page: int,
    table: IRTable,
    col_idx: int,
    doc_ver_id: UUID,
) -> tuple[CellRef, ...]:
    by_id = {c.cell_id: c for c in table.cells}
    collected_ids: list[str] = []

    def _walk(nodes: tuple[HeaderNode, ...]) -> None:
        for node in nodes:
            if node.axis == "column" and node.start_index <= col_idx < node.start_index + node.span:
                for cid in node.cell_ids:
                    if cid not in collected_ids:
                        collected_ids.append(cid)
                _walk(node.children)

    _walk(table.header_tree)
    return tuple(
        _cell_ref(doc_ver_id, table_page, table.table_id, by_id[cid]) for cid in collected_ids
    )


class LocalizedColumn(Contract):
    table_id: str
    column_index: int
    raw_column_header: str | None
    header_cells: tuple[CellRef, ...]
    role: Literal["current", "comparative"] | None
    basis: Literal["as_reported", "adjusted"] | None
    column_scope: Literal["consolidated", "parent", "ambiguous"]
    as_of_date: date | None
    date_evidence: tuple[CellRef, ...]
    scope_evidence: tuple[CellRef, ...]
    selection_eligible: bool
    disqualification_reason: str | None


class LocalizedFieldBinding(Contract):
    field_id: FieldId
    matched: bool
    audited_exact: bool
    physical_page: int | None
    table_id: str | None
    row_index: int | None
    row_label_cell: CellRef | None
    suggested_label_cell: CellRef | None
    extra_label_cells: tuple[CellRef, ...] = ()


class StatementChainLocalization(Contract):
    root_table_id: str
    chain_table_ids: tuple[str, ...]
    pages: tuple[int, ...]
    inferred_title: str | None
    raw_unit: str | None
    unit_cells: tuple[CellRef, ...]
    currency_cells: tuple[CellRef, ...]
    table_scope_cells: tuple[CellRef, ...]
    context_date_cells: tuple[CellRef, ...]
    equity_breakdown: Literal["present", "absent"] | None
    equity_breakdown_evidence: tuple[CellRef, ...]
    columns: tuple[LocalizedColumn, ...]
    selected_current_consolidated_column: int | None
    selected_comparative_consolidated_column: int | None
    fields: dict[FieldId, LocalizedFieldBinding]
    issues: tuple[Issue, ...]


class LocalizationReport(Contract):
    schema_version: Literal["localization_report.v1"] = "localization_report.v1"
    document_version_id: UUID
    ir_sha256: str
    localizer_version: str = LOCALIZER_VERSION
    status: Literal["READY", "AMBIGUOUS_OR_INCOMPLETE", "OUT_OF_SCOPE"]
    chains: tuple[StatementChainLocalization, ...]
    primary_chain_index: int | None
    issues: tuple[Issue, ...]


def _is_unit_cell_text(text: str) -> bool:
    compact = _compact(text)
    if not compact or _PROSE_NOISE_RE.search(compact):
        return False
    return bool(_UNIT_DECL_RE.search(compact))


def _is_scope_title_text(text: str) -> bool:
    compact = _compact(text)
    return "资产负债表" in compact and not _PROSE_NOISE_RE.search(compact)


class StatementLocalizer:
    """Deterministic W3.2 localizer for multi-level headers, context inheritance, and candidates."""

    @staticmethod
    def _collect_chains(ir: DocumentIR) -> list[list[tuple[int, IRTable]]]:
        stmt_entries: list[tuple[int, IRTable]] = [
            (p.physical_page, t) for p in ir.pages for t in p.tables if t.kind == "statement"
        ]
        by_id = {t.table_id: (pno, t) for pno, t in stmt_entries}
        children_map: dict[str, list[tuple[int, IRTable]]] = {}
        roots: list[tuple[int, IRTable]] = []
        for pno, tbl in stmt_entries:
            if tbl.continuation_of is not None and tbl.continuation_of in by_id:
                children_map.setdefault(tbl.continuation_of, []).append((pno, tbl))
            else:
                roots.append((pno, tbl))

        chains: list[list[tuple[int, IRTable]]] = []
        for root_entry in roots:
            chain: list[tuple[int, IRTable]] = [root_entry]
            queue = [root_entry[1].table_id]
            while queue:
                curr_id = queue.pop(0)
                for child in children_map.get(curr_id, ()):
                    chain.append(child)
                    queue.append(child[1].table_id)
            chains.append(chain)
        return chains

    @staticmethod
    def _context_cells_for_chain(
        ir: DocumentIR,
        chain: list[tuple[int, IRTable]],
    ) -> list[tuple[int, IRTable, IRCell]]:
        page_map: dict[int, IRPage] = {p.physical_page: p for p in ir.pages}
        chain_pages = sorted({pno for pno, _ in chain})
        first_page = chain_pages[0]
        candidate_pages: list[int] = []
        # Include immediately preceding selected context-only page (e.g. haier_2026q3 p.9 -> p.10).
        if first_page > 1 and (first_page - 1) in page_map:
            prev_pg = page_map[first_page - 1]
            if prev_pg.tables and all(t.kind == "context" for t in prev_pg.tables):
                candidate_pages.append(first_page - 1)
        candidate_pages.extend(chain_pages)

        out: list[tuple[int, IRTable, IRCell]] = []
        for pno in candidate_pages:
            pg = page_map[pno]
            for tbl in pg.tables:
                if tbl.kind != "context":
                    continue
                # Skip large multi-column non-BS context tables (e.g. shareholder or income table).
                if tbl.column_count >= 3 and tbl.row_count >= 2:
                    continue
                for cell in tbl.cells:
                    if cell.raw_text.strip():
                        out.append((pno, tbl, cell))
        return out

    @classmethod
    def bind_ir_context(cls, ir: DocumentIR) -> DocumentIR:
        """Populates IRTable unit/scope evidence IDs and inherits them across continuations."""
        chains = cls._collect_chains(ir)
        if not chains:
            return ir

        ev_drafts: list[EvidenceDraft | EvidenceSet] = list(ir.evidence_sets)
        existing_ids = {e.evidence_id for e in ev_drafts}
        table_updates: dict[str, tuple[tuple[UUID, ...], tuple[UUID, ...]]] = {}
        extra_issues: list[Issue] = list(ir.issues)

        for chain in chains:
            root_id = chain[0][1].table_id
            ctx_entries = cls._context_cells_for_chain(ir, chain)

            unit_refs: list[CellRef] = []
            scope_refs: list[CellRef] = []
            for pno, tbl, cell in ctx_entries:
                if _is_whole_page_bbox(cell.bbox):
                    extra_issues.append(
                        Issue(
                            code="WHOLE_PAGE_BBOX_FORBIDDEN",
                            reason=f"context cell {cell.cell_id} spans whole page",
                            field_id=None,
                            evidence_ids=(),
                        )
                    )
                    continue
                if _is_unit_cell_text(cell.raw_text):
                    unit_refs.append(_cell_ref(ir.document_version_id, pno, tbl.table_id, cell))
                if _is_scope_title_text(cell.raw_text):
                    scope_refs.append(_cell_ref(ir.document_version_id, pno, tbl.table_id, cell))

            # Deduplicate repeated context texts across continuation pages, keeping earliest
            # page's physical evidence (root declaration) while rejecting conflicting units.
            matched_scales: set[str] = set()
            dedup_unit_refs: list[CellRef] = []
            seen_u_compact: set[str] = set()
            for u_ref in unit_refs:
                u_comp = _compact(u_ref.raw_text)
                for alias in _DEFAULT_UNIT_ALIASES:
                    if alias in u_comp:
                        matched_scales.add(alias.replace("人民币", ""))
                        break
                if u_comp not in seen_u_compact:
                    seen_u_compact.add(u_comp)
                    dedup_unit_refs.append(u_ref)

            unit_ev_ids: tuple[UUID, ...] = ()
            if len(matched_scales) > 1:
                extra_issues.append(
                    Issue(
                        code="UNIT_CONFLICT_IN_EVIDENCE",
                        reason=f"chain {root_id} has conflicting units: {sorted(matched_scales)}",
                        field_id=None,
                        evidence_ids=(),
                    )
                )
            elif dedup_unit_refs:
                u_id = _det_uuid(ir.document_version_id, f"{root_id}:unit")
                if u_id not in existing_ids:
                    ev_drafts.append(
                        EvidenceDraft(
                            schema_version="evidence_draft.v1",
                            evidence_id=u_id,
                            document_version_id=ir.document_version_id,
                            value_cells=(),
                            row_label_cells=(),
                            column_header_cells=(),
                            unit_cells=tuple(dedup_unit_refs[:2]),
                            scope_cells=(),
                        )
                    )
                    existing_ids.add(u_id)
                unit_ev_ids = (u_id,)

            scope_ev_ids: tuple[UUID, ...] = ()
            if scope_refs:
                s_id = _det_uuid(ir.document_version_id, f"{root_id}:scope")
                if s_id not in existing_ids:
                    ev_drafts.append(
                        EvidenceDraft(
                            schema_version="evidence_draft.v1",
                            evidence_id=s_id,
                            document_version_id=ir.document_version_id,
                            value_cells=(),
                            row_label_cells=(),
                            column_header_cells=(),
                            unit_cells=(),
                            scope_cells=(scope_refs[0],),
                        )
                    )
                    existing_ids.add(s_id)
                scope_ev_ids = (s_id,)

            for _, stmt_tbl in chain:
                table_updates[stmt_tbl.table_id] = (unit_ev_ids, scope_ev_ids)

        new_pages: list[IRPage] = []
        for pg in ir.pages:
            updated_tables: list[IRTable] = []
            for tbl in pg.tables:
                if tbl.table_id in table_updates:
                    u_ids, s_ids = table_updates[tbl.table_id]
                    updated_tables.append(
                        tbl.model_copy(
                            update={
                                "unit_evidence_ids": u_ids,
                                "scope_evidence_ids": s_ids,
                            }
                        )
                    )
                else:
                    updated_tables.append(tbl)
            new_pages.append(pg.model_copy(update={"tables": tuple(updated_tables)}))

        return ir.model_copy(
            update={
                "pages": tuple(new_pages),
                "evidence_sets": tuple(ev_drafts),
                "issues": tuple(extra_issues),
            }
        )

    @classmethod
    def localize(
        cls,
        ir: DocumentIR,
        ruleset: CompiledRuleSet,
        *,
        raw_ir_bytes: bytes | None = None,
    ) -> LocalizationReport:
        ir_bytes = (
            raw_ir_bytes if raw_ir_bytes is not None else ir.model_dump_json().encode("utf-8")
        )
        ir_sha = hashlib.sha256(ir_bytes).hexdigest()
        doc_issues: list[Issue] = list(ir.issues)

        # Reject whole-page placeholder bboxes anywhere in IR cells.
        for pg in ir.pages:
            for tbl in pg.tables:
                for cell in tbl.cells:
                    if _is_whole_page_bbox(cell.bbox):
                        doc_issues.append(
                            Issue(
                                code="WHOLE_PAGE_BBOX_FORBIDDEN",
                                reason=f"{tbl.table_id}/{cell.cell_id} covers entire page",
                                field_id=None,
                                evidence_ids=(),
                            )
                        )

        chains = cls._collect_chains(ir)
        if not chains:
            return LocalizationReport(
                document_version_id=ir.document_version_id,
                ir_sha256=ir_sha,
                status="OUT_OF_SCOPE",
                chains=(),
                primary_chain_index=None,
                issues=tuple(doc_issues),
            )

        localized_chains: list[StatementChainLocalization] = []
        for chain in chains:
            localized_chains.append(cls._localize_chain(ir, chain, ruleset))

        primary_idx: int | None = None
        for idx, ch in enumerate(localized_chains):
            if ch.selected_current_consolidated_column is not None:
                primary_idx = idx
                break
        if primary_idx is None and localized_chains:
            primary_idx = 0

        primary = localized_chains[primary_idx] if primary_idx is not None else None
        all_issues = list(doc_issues)
        if primary is not None:
            all_issues.extend(primary.issues)

        blocking_codes = {
            "WHOLE_PAGE_BBOX_FORBIDDEN",
            "CONTINUATION_COLUMN_COUNT_MISMATCH",
            "UNIT_CONFLICT_IN_EVIDENCE",
            "UNIT_EVIDENCE_MISSING",
            "CURRENCY_MISMATCH",
            "CURRENCY_EVIDENCE_UNRESOLVED",
            "SCOPE_AMBIGUOUS",
            "PARENT_ONLY_STATEMENT",
            "COLUMN_ALIGNMENT_UNKNOWN",
            "COLUMN_BASIS_AMBIGUOUS",
            "AS_OF_DATE_UNRESOLVED",
            "DUPLICATE_FIELD_ROW_CONFLICT",
            "REQUIRED_TOTAL_ROW_MISSING",
            "ROW_LABEL_UNVERIFIED_ALIAS",
        }
        has_blocking = (
            primary is None
            or primary.selected_current_consolidated_column is None
            or any(iss.code in blocking_codes for iss in all_issues)
        )
        status: Literal["READY", "AMBIGUOUS_OR_INCOMPLETE", "OUT_OF_SCOPE"] = (
            "AMBIGUOUS_OR_INCOMPLETE" if has_blocking else "READY"
        )
        return LocalizationReport(
            document_version_id=ir.document_version_id,
            ir_sha256=ir_sha,
            status=status,
            chains=tuple(localized_chains),
            primary_chain_index=primary_idx,
            issues=tuple(all_issues),
        )

    @classmethod
    def _localize_chain(
        cls,
        ir: DocumentIR,
        chain: list[tuple[int, IRTable]],
        ruleset: CompiledRuleSet,
    ) -> StatementChainLocalization:
        root_page, root_tbl = chain[0]
        chain_issues: list[Issue] = []
        ctx_entries = cls._context_cells_for_chain(ir, chain)

        inferred_title = root_tbl.title
        table_scope_refs: list[CellRef] = []
        unit_refs: list[CellRef] = []
        currency_refs: list[CellRef] = []
        date_ctx_refs: list[CellRef] = []

        for pno, tbl, cell in ctx_entries:
            if _is_whole_page_bbox(cell.bbox):
                continue
            ref = _cell_ref(ir.document_version_id, pno, tbl.table_id, cell)
            comp = _compact(cell.raw_text)
            if _is_scope_title_text(cell.raw_text):
                if inferred_title is None:
                    inferred_title = cell.raw_text
                if not table_scope_refs:
                    table_scope_refs.append(ref)
            if _is_unit_cell_text(cell.raw_text):
                if not any(_compact(r.raw_text) == comp for r in unit_refs):
                    unit_refs.append(ref)
                if any(k in comp.upper() for k in ("人民币", "CNY", "RMB", "元")):
                    if not any(_compact(r.raw_text) == comp for r in currency_refs):
                        currency_refs.append(ref)
            if _extract_dates(cell.raw_text) and not _PROSE_NOISE_RE.search(comp):
                if not any(_compact(r.raw_text) == comp for r in date_ctx_refs):
                    date_ctx_refs.append(ref)

        unit_text = " ".join(r.raw_text for r in unit_refs)
        curr_text = " ".join(r.raw_text for r in currency_refs)
        raw_unit, _, u_err = _extract_units_and_currency(unit_text, curr_text, ruleset)
        if not unit_refs:
            chain_issues.append(
                Issue(
                    code="UNIT_EVIDENCE_MISSING",
                    reason=f"no out-of-table or header unit declaration for {root_tbl.table_id}",
                    field_id=None,
                    evidence_ids=(),
                )
            )
        elif u_err is not None:
            chain_issues.append(
                Issue(
                    code=u_err,
                    reason=f"unit/currency localization unresolved: {u_err}",
                    field_id=None,
                    evidence_ids=(),
                )
            )

        title_scope = _classify_scope_text(inferred_title) if inferred_title else "ambiguous"
        ctx_dates: set[date] = set()
        for d_ref in date_ctx_refs:
            ctx_dates |= _extract_dates(d_ref.raw_text)

        # Resolve multi-level headers per column (inheriting from root or first header page).
        header_source_page = root_page
        header_source_tbl = root_tbl
        if not root_tbl.header_tree:
            for pno, tbl in chain[1:]:
                if tbl.header_tree:
                    header_source_page, header_source_tbl = pno, tbl
                    break

        # Detect data columns (exclude label column 0 and optional note column "附注").
        raw_col_data: list[tuple[int, tuple[CellRef, ...], str]] = []
        for c_idx in range(root_tbl.column_count):
            h_refs = _header_cells_for_column(
                header_source_page, header_source_tbl, c_idx, ir.document_version_id
            )
            joined = " / ".join(r.raw_text.replace("\n", "") for r in h_refs).strip()
            raw_col_data.append((c_idx, h_refs, joined))

        # Collect explicit dates per scope to rank current > comparative.
        prelim_cols: list[
            tuple[
                int,
                tuple[CellRef, ...],
                str | None,
                Literal["consolidated", "parent", "ambiguous"],
                Literal["as_reported", "adjusted"] | None,
                date | None,
                tuple[CellRef, ...],
                tuple[CellRef, ...],
            ]
        ] = []
        for c_idx, h_refs, joined in raw_col_data:
            comp_hdr = _compact(joined)
            if c_idx == 0 or (
                "附注" in comp_hdr and not _extract_dates(joined) and "余额" not in comp_hdr
            ):
                continue
            if not h_refs:
                prelim_cols.append(
                    (c_idx, (), None, "ambiguous", None, None, (), tuple(table_scope_refs))
                )
                continue

            hdr_scope = _classify_scope_text(" ".join(r.raw_text for r in h_refs))
            if hdr_scope in {"consolidated", "parent"}:
                col_scope: Literal["consolidated", "parent", "ambiguous"] = (
                    "consolidated" if hdr_scope == "consolidated" else "parent"
                )
            elif title_scope in {"consolidated", "parent"}:
                col_scope = "consolidated" if title_scope == "consolidated" else "parent"
            else:
                col_scope = "ambiguous"

            # Column-specific scope cells: prefer column header cell ("合并"/"公司"), else title.
            col_scope_cells: list[CellRef] = [
                r for r in h_refs if _classify_scope_text(r.raw_text) in {"consolidated", "parent"}
            ]
            if not col_scope_cells:
                col_scope_cells = list(table_scope_refs)

            has_adj = any(w in comp_hdr for w in ("调整后", "重述后"))
            has_orig = any(w in comp_hdr for w in ("调整前", "重述前"))
            if has_adj and has_orig:
                basis: Literal["as_reported", "adjusted"] | None = None
            elif has_adj:
                basis = "adjusted"
            else:
                basis = "as_reported"

            hdr_dates = _extract_dates(" ".join(r.raw_text for r in h_refs))
            as_of: date | None = None
            d_ev: tuple[CellRef, ...] = ()
            if len(hdr_dates) == 1:
                as_of = next(iter(hdr_dates))
                d_ev = h_refs
            elif len(hdr_dates) == 0 and any(w in comp_hdr for w in ("期末", "本期")):
                if len(ctx_dates) == 1:
                    as_of = next(iter(ctx_dates))
                    d_ev = tuple(date_ctx_refs) + h_refs

            prelim_cols.append(
                (
                    c_idx,
                    h_refs,
                    joined or None,
                    col_scope,
                    basis,
                    as_of,
                    d_ev,
                    tuple(col_scope_cells),
                )
            )

        # Determine role ("current" vs "comparative") within each column_scope group.
        max_date_by_scope: dict[str, date] = {}
        for _, _, _, col_scope, _, as_of, _, _ in prelim_cols:
            if as_of is not None:
                prev = max_date_by_scope.get(col_scope)
                if prev is None or as_of > prev:
                    max_date_by_scope[col_scope] = as_of

        localized_cols: list[LocalizedColumn] = []
        for c_idx, h_refs, joined_opt, col_scope, basis, as_of, d_ev, s_ev in prelim_cols:
            comp_hdr = _compact(joined_opt or "")
            role: Literal["current", "comparative"] | None = None
            if any(w in comp_hdr for w in ("期末", "本期")):
                role = "current"
            elif any(w in comp_hdr for w in ("期初", "年初", "上年", "上期")):
                role = "comparative"
            elif as_of is not None and col_scope in max_date_by_scope:
                role = "current" if as_of == max_date_by_scope[col_scope] else "comparative"

            disq: str | None = None
            if not h_refs:
                disq = "COLUMN_HEADER_MISSING"
            elif col_scope == "ambiguous":
                disq = "SCOPE_AMBIGUOUS"
            elif basis is None:
                disq = "COLUMN_BASIS_AMBIGUOUS"
            elif role is None:
                disq = "COLUMN_ROLE_UNRESOLVED"
            elif role == "current" and as_of is None:
                disq = "AS_OF_DATE_UNRESOLVED"

            localized_cols.append(
                LocalizedColumn(
                    table_id=root_tbl.table_id,
                    column_index=c_idx,
                    raw_column_header=joined_opt,
                    header_cells=h_refs,
                    role=role,
                    basis=basis,
                    column_scope=col_scope,
                    as_of_date=as_of,
                    date_evidence=d_ev if d_ev else h_refs,
                    scope_evidence=s_ev,
                    selection_eligible=(disq is None and col_scope == "consolidated"),
                    disqualification_reason=disq,
                )
            )

        # Select primary current & comparative consolidated columns (preferring adjusted over
        # as_reported when both are labeled on the same as_of_date, per DESIGN §5.3).
        def _pick_consolidated(target_role: Literal["current", "comparative"]) -> int | None:
            pool = [
                c
                for c in localized_cols
                if c.column_scope == "consolidated"
                and c.role == target_role
                and c.disqualification_reason in {None, "AS_OF_DATE_UNRESOLVED"}
            ]
            if not pool:
                return None
            if target_role == "current":
                pool = [c for c in pool if c.disqualification_reason is None]
                if not pool:
                    return None
            adjusted = [c for c in pool if c.basis == "adjusted"]
            chosen_pool = adjusted if adjusted else pool
            if len(chosen_pool) > 1:
                dates = {c.as_of_date for c in chosen_pool}
                if len(dates) == 1:
                    chain_issues.append(
                        Issue(
                            code="COLUMN_BASIS_AMBIGUOUS",
                            reason=(
                                f"multiple {target_role} consolidated columns "
                                "without clear adjusted distinction"
                            ),
                            field_id=None,
                            evidence_ids=(),
                        )
                    )
                    return None
            return chosen_pool[0].column_index

        sel_curr = _pick_consolidated("current")
        sel_comp = _pick_consolidated("comparative")
        if sel_curr is None:
            if any(c.column_scope == "parent" for c in localized_cols) and not any(
                c.column_scope == "consolidated" for c in localized_cols
            ):
                chain_issues.append(
                    Issue(
                        code="PARENT_ONLY_STATEMENT",
                        reason="table contains only parent/company columns",
                        field_id=None,
                        evidence_ids=(),
                    )
                )
            elif any(c.column_scope == "ambiguous" for c in localized_cols):
                chain_issues.append(
                    Issue(
                        code="SCOPE_AMBIGUOUS",
                        reason=(
                            "column scope could not be disambiguated "
                            "between consolidated and parent"
                        ),
                        field_id=None,
                        evidence_ids=(),
                    )
                )
            elif any(c.disqualification_reason == "AS_OF_DATE_UNRESOLVED" for c in localized_cols):
                chain_issues.append(
                    Issue(
                        code="AS_OF_DATE_UNRESOLVED",
                        reason=(
                            "current column as_of_date could not be bound "
                            "to explicit header or context date"
                        ),
                        field_id=None,
                        evidence_ids=(),
                    )
                )
            else:
                chain_issues.append(
                    Issue(
                        code="COLUMN_ALIGNMENT_UNKNOWN",
                        reason="unable to select a unique current consolidated column",
                        field_id=None,
                        evidence_ids=(),
                    )
                )

        # Detect cross-page split row labels across continuation boundaries (e.g. moutai_2025fy
        # p.58 row 47 "归属于母公司所有者权益" + p.59 row 0 "（或股东权益）合计" where the row's
        # numeric values reside on p.58 row 47 and p.59 row 0 has empty value columns).
        split_label_map: dict[tuple[str, str], tuple[str, tuple[CellRef, ...]]] = {}
        consumed_continuation_cells: set[tuple[str, str]] = set()
        for (_p_prev, tbl_prev), (p_next, tbl_next) in zip(chain, chain[1:], strict=False):
            if tbl_next.continuation_of != tbl_prev.table_id or tbl_prev.row_count == 0:
                continue
            prev_last_r = tbl_prev.row_count - 1
            prev_col0 = next(
                (
                    c
                    for c in tbl_prev.cells
                    if c.row_index == prev_last_r and c.column_index == 0 and c.raw_text.strip()
                ),
                None,
            )
            prev_has_vals = any(
                c.raw_text.strip()
                for c in tbl_prev.cells
                if c.row_index == prev_last_r and c.column_index >= 1
            )
            next_first_r = _detect_header_row_limit(
                tbl_next.cells, tbl_next.row_count, tbl_next.column_count
            )
            next_col0 = next(
                (
                    c
                    for c in tbl_next.cells
                    if c.row_index == next_first_r and c.column_index == 0 and c.raw_text.strip()
                ),
                None,
            )
            next_has_vals = any(
                c.raw_text.strip()
                for c in tbl_next.cells
                if c.row_index == next_first_r and c.column_index >= 1
            )
            if prev_col0 is None or next_col0 is None or not prev_has_vals or next_has_vals:
                continue
            prev_comp = _compact(prev_col0.raw_text)
            next_comp = _compact(next_col0.raw_text)
            if prev_comp.endswith((":", "：")) or next_comp.endswith((":", "：")):
                continue
            combined_txt = f"{prev_col0.raw_text}{next_col0.raw_text}"
            if resolve_field_label(prev_col0.raw_text, ruleset)[0] is None and resolve_field_label(
                combined_txt, ruleset
            ) != (None, ()):
                next_ref = _cell_ref(ir.document_version_id, p_next, tbl_next.table_id, next_col0)
                split_label_map[(tbl_prev.table_id, prev_col0.cell_id)] = (
                    combined_txt,
                    (next_ref,),
                )
                consumed_continuation_cells.add((tbl_next.table_id, next_col0.cell_id))

        # Scan rows across all tables in the continuation chain for the 9 balance-sheet fields.
        exact_hits: dict[FieldId, list[tuple[int, str, IRCell, tuple[CellRef, ...]]]] = {}
        raw_suggested_rows: list[
            tuple[int, str, IRCell, tuple[CellRef, ...], tuple[FieldId, ...]]
        ] = []
        classified_proof_refs: list[CellRef] = []
        equity_total_ref: CellRef | None = None

        for pno, tbl in chain:
            for cell in tbl.cells:
                if (
                    cell.column_index != 0
                    or not cell.raw_text.strip()
                    or (tbl.table_id, cell.cell_id) in consumed_continuation_cells
                ):
                    continue
                eff_text, extra_refs = split_label_map.get(
                    (tbl.table_id, cell.cell_id), (cell.raw_text, ())
                )
                fid, suggestions = resolve_field_label(eff_text, ruleset)
                if fid is not None:
                    exact_hits.setdefault(fid, []).append((pno, tbl.table_id, cell, extra_refs))
                    if fid in {
                        "current_assets",
                        "non_current_assets",
                        "current_liabilities",
                        "non_current_liabilities",
                    }:
                        classified_proof_refs.append(
                            _cell_ref(ir.document_version_id, pno, tbl.table_id, cell)
                        )
                    if fid == "total_equity" and equity_total_ref is None:
                        equity_total_ref = _cell_ref(
                            ir.document_version_id, pno, tbl.table_id, cell
                        )
                elif suggestions:
                    comp_lbl = _compact(eff_text)
                    if "合计" in comp_lbl or "总计" in comp_lbl or "少数股东权益" in comp_lbl:
                        raw_suggested_rows.append(
                            (pno, tbl.table_id, cell, extra_refs, suggestions)
                        )

        suggested_hits: dict[FieldId, list[tuple[int, str, IRCell, tuple[CellRef, ...]]]] = {}
        for pno, tid, cell, extra_refs, suggestions in raw_suggested_rows:
            unclaimed = [s for s in suggestions if s not in exact_hits]
            if len(unclaimed) == 1:
                suggested_hits.setdefault(unclaimed[0], []).append((pno, tid, cell, extra_refs))

        field_bindings: dict[FieldId, LocalizedFieldBinding] = {}
        for fid in ruleset.field_labels:
            e_list = exact_hits.get(fid, [])
            if len(e_list) > 1:
                chain_issues.append(
                    Issue(
                        code="DUPLICATE_FIELD_ROW_CONFLICT",
                        reason=(
                            f"field {fid} matched {len(e_list)} distinct rows "
                            f"in chain {root_tbl.table_id}"
                        ),
                        field_id=fid,
                        evidence_ids=(),
                    )
                )
            if len(e_list) == 1:
                pno, tid, l_cell, e_extra = e_list[0]
                field_bindings[fid] = LocalizedFieldBinding(
                    field_id=fid,
                    matched=True,
                    audited_exact=True,
                    physical_page=pno,
                    table_id=tid,
                    row_index=l_cell.row_index,
                    row_label_cell=_cell_ref(ir.document_version_id, pno, tid, l_cell),
                    suggested_label_cell=None,
                    extra_label_cells=e_extra,
                )
            else:
                s_list = suggested_hits.get(fid, [])
                s_ref = (
                    _cell_ref(ir.document_version_id, s_list[0][0], s_list[0][1], s_list[0][2])
                    if len(s_list) == 1
                    else None
                )
                s_extra = s_list[0][3] if len(s_list) == 1 else ()
                s_pno = s_list[0][0] if len(s_list) == 1 else None
                s_tid = s_list[0][1] if len(s_list) == 1 else None
                s_row = s_list[0][2].row_index if len(s_list) == 1 else None
                if s_ref is not None:
                    joined_lbl = "".join((s_ref.raw_text, *(r.raw_text for r in s_extra)))
                    chain_issues.append(
                        Issue(
                            code="ROW_LABEL_UNVERIFIED_ALIAS",
                            reason=f"field {fid} only matched unverified label {joined_lbl!r}",
                            field_id=fid,
                            evidence_ids=(),
                        )
                    )
                field_bindings[fid] = LocalizedFieldBinding(
                    field_id=fid,
                    matched=False,
                    audited_exact=False,
                    physical_page=s_pno,
                    table_id=s_tid,
                    row_index=s_row,
                    row_label_cell=None,
                    suggested_label_cell=s_ref,
                    extra_label_cells=s_extra,
                )

        for req_fid in ruleset.required_fields:
            if (
                not field_bindings[req_fid].matched
                and field_bindings[req_fid].suggested_label_cell is None
            ):
                chain_issues.append(
                    Issue(
                        code="REQUIRED_TOTAL_ROW_MISSING",
                        reason=f"required field {req_fid} not found in chain {root_tbl.table_id}",
                        field_id=req_fid,
                        evidence_ids=(),
                    )
                )

        has_parent_eq = (
            field_bindings["equity_attr_parent"].matched
            or field_bindings["equity_attr_parent"].suggested_label_cell is not None
        )
        has_mi = field_bindings["minority_interest"].matched
        eq_ev: list[CellRef] = []
        if has_parent_eq or has_mi:
            eq_breakdown: Literal["present", "absent"] | None = "present"
            for efid in ("equity_attr_parent", "minority_interest"):
                fb = field_bindings[efid]
                ref_cand = fb.row_label_cell or fb.suggested_label_cell
                if ref_cand is not None:
                    eq_ev.extend((ref_cand, *fb.extra_label_cells))
        elif equity_total_ref is not None:
            eq_breakdown = "absent"
            eq_ev.append(equity_total_ref)
        else:
            eq_breakdown = None

        return StatementChainLocalization(
            root_table_id=root_tbl.table_id,
            chain_table_ids=tuple(t.table_id for _, t in chain),
            pages=tuple(sorted({pno for pno, _ in chain})),
            inferred_title=inferred_title,
            raw_unit=raw_unit,
            unit_cells=tuple(unit_refs[:2]),
            currency_cells=tuple((currency_refs or unit_refs)[:2]),
            table_scope_cells=tuple(table_scope_refs[:2]),
            context_date_cells=tuple(date_ctx_refs[:2]),
            equity_breakdown=eq_breakdown,
            equity_breakdown_evidence=tuple(eq_ev),
            columns=tuple(localized_cols),
            selected_current_consolidated_column=sel_curr,
            selected_comparative_consolidated_column=sel_comp,
            fields=field_bindings,
            issues=tuple(chain_issues),
        )

    @classmethod
    def extract_localized_candidate(
        cls,
        ir: DocumentIR,
        ruleset: CompiledRuleSet,
        *,
        raw_ir_bytes: bytes | None = None,
        issuer_id: UUID | None = None,
        target_role: Literal["current", "comparative"] = "current",
        target_scope: Literal["consolidated", "parent"] = "consolidated",
        column_index_override: int | None = None,
        chain_index: int | None = None,
        pdf_path: Path | None = None,
    ) -> tuple[RawCandidate, LocalizationReport]:
        """Builds a 5-role RawCandidate.v1 from DocumentIR (with optional PDF readback)."""
        ir_bytes = (
            raw_ir_bytes if raw_ir_bytes is not None else ir.model_dump_json().encode("utf-8")
        )
        report = cls.localize(ir, ruleset, raw_ir_bytes=ir_bytes)
        if not report.chains:
            raise ValueError("cannot build candidate from DocumentIR without statement chains")

        c_idx_chain = chain_index if chain_index is not None else (report.primary_chain_index or 0)
        chain_loc = report.chains[c_idx_chain]

        chosen_col: LocalizedColumn | None = None
        if column_index_override is not None:
            chosen_col = next(
                (c for c in chain_loc.columns if c.column_index == column_index_override),
                None,
            )
        else:
            chosen_col = next(
                (
                    c
                    for c in chain_loc.columns
                    if c.column_scope == target_scope and c.role == target_role
                ),
                None,
            )
            if chosen_col is None and chain_loc.columns:
                chosen_col = chain_loc.columns[0]
        if chosen_col is None:
            raise ValueError("no candidate value column found in statement chain")

        table_lookup: dict[str, tuple[int, IRTable]] = {
            t.table_id: (p.physical_page, t) for p in ir.pages for t in p.tables
        }
        cand_issues: list[Issue] = list(chain_loc.issues)
        if issuer_id is None:
            cand_issues.append(
                Issue(
                    code="ISSUER_ID_UNASSIGNED",
                    reason="issuer_id not supplied during standalone IR localization",
                    field_id=None,
                    evidence_ids=(),
                )
            )
        if chosen_col.disqualification_reason is not None:
            cand_issues.append(
                Issue(
                    code=chosen_col.disqualification_reason,
                    reason=f"selected column {chosen_col.column_index} is unresolved",
                    field_id=None,
                    evidence_ids=(),
                )
            )

        scope_refs = chosen_col.scope_evidence or chain_loc.table_scope_cells
        unit_refs = chain_loc.unit_cells
        curr_refs = chain_loc.currency_cells or unit_refs
        date_refs = chosen_col.date_evidence or chosen_col.header_cells

        # Find a classified-presentation anchor cell (e.g. 流动资产合计 or 非流动资产合计).
        cls_fids: tuple[FieldId, ...] = (
            "current_assets",
            "non_current_assets",
            "current_liabilities",
        )
        classified_refs: tuple[CellRef, ...] = tuple(
            fb.row_label_cell
            for fid in cls_fids
            if (fb := chain_loc.fields.get(fid)) is not None and fb.row_label_cell is not None
        )[:2]

        if chosen_col.column_scope == "consolidated":
            ctx_scope_val: Literal["consolidated", "parent"] | None = "consolidated"
        elif chosen_col.column_scope == "parent":
            ctx_scope_val = "parent"
        else:
            ctx_scope_val = None
        ctx = StatementContext(
            industry_profile="non_financial" if classified_refs else None,
            statement_type="balance_sheet" if (scope_refs or classified_refs) else None,
            scope=ctx_scope_val,
            period_kind="instant" if date_refs else None,
            currency="CNY" if (chain_loc.raw_unit is not None and curr_refs) else None,
            presentation="classified" if classified_refs else None,
            equity_breakdown=chain_loc.equity_breakdown
            if chain_loc.equity_breakdown_evidence
            else None,
            as_of_date=chosen_col.as_of_date if date_refs else None,
            raw_unit=chain_loc.raw_unit if unit_refs else None,
        )

        ctx_ev: dict[ContextKey, tuple[CellRef, ...]] = {}
        if ctx.industry_profile is not None:
            ctx_ev["industry_profile"] = classified_refs
        if ctx.statement_type is not None:
            ctx_ev["statement_type"] = scope_refs or classified_refs
        if ctx.scope is not None and scope_refs:
            ctx_ev["scope"] = scope_refs
        if ctx.period_kind is not None:
            ctx_ev["period_kind"] = date_refs
        if ctx.currency is not None:
            ctx_ev["currency"] = curr_refs
        if ctx.presentation is not None:
            ctx_ev["presentation"] = classified_refs
        if ctx.equity_breakdown is not None:
            ctx_ev["equity_breakdown"] = chain_loc.equity_breakdown_evidence
        if ctx.as_of_date is not None:
            ctx_ev["as_of_date"] = date_refs
        if ctx.raw_unit is not None:
            ctx_ev["raw_unit"] = unit_refs

        null_markers = set(ruleset.normalization.null_markers)
        fields_out: dict[FieldId, RawObservation] = {}
        col_idx = chosen_col.column_index

        for fid in ruleset.field_labels:
            fb = chain_loc.fields[fid]
            ev_id = _det_uuid(
                ir.document_version_id,
                f"{chain_loc.root_table_id}:col{col_idx}:{fid}",
            )
            label_ref = fb.row_label_cell or fb.suggested_label_cell
            if label_ref is not None and fb.table_id is not None and fb.row_index is not None:
                pno, row_tbl = table_lookup[fb.table_id]
                val_cell = next(
                    (
                        c
                        for c in row_tbl.cells
                        if c.row_index <= fb.row_index < c.row_index + c.row_span
                        and c.column_index <= col_idx < c.column_index + c.column_span
                    ),
                    None,
                )
                if val_cell is None:
                    status: ValueStatus = "not_reported"
                    raw_val: str | None = None
                    miss_reason: str | None = "目标列在该行无单元格（稀疏空值）"
                    val_refs: tuple[CellRef, ...] = ()
                else:
                    v_ref = _cell_ref(ir.document_version_id, pno, row_tbl.table_id, val_cell)
                    val_refs = (v_ref,)
                    stripped = val_cell.raw_text.strip()
                    if stripped in null_markers:
                        status = "not_reported"
                        raw_val = stripped if stripped else None
                        miss_reason = f"原文空值标记 {stripped!r}"
                    else:
                        status = "observed"
                        raw_val = stripped
                        miss_reason = None

                draft = EvidenceDraft(
                    schema_version="evidence_draft.v1",
                    evidence_id=ev_id,
                    document_version_id=ir.document_version_id,
                    value_cells=val_refs,
                    row_label_cells=(label_ref, *fb.extra_label_cells),
                    column_header_cells=chosen_col.header_cells,
                    unit_cells=unit_refs,
                    scope_cells=scope_refs,
                )
                if status != "observed":
                    code = (
                        "INFO_NON_OBSERVED_FIELD"
                        if ctx.equity_breakdown == "absent"
                        and fid in {"minority_interest", "equity_attr_parent"}
                        else "FIELD_NOT_REPORTED"
                    )
                    cand_issues.append(
                        Issue(
                            code=code,
                            reason=miss_reason or f"{fid} not observed",
                            field_id=fid,
                            evidence_ids=(ev_id,),
                        )
                    )
                fields_out[fid] = RawObservation(
                    value_status=status,
                    raw_value=raw_val,
                    missing_reason=miss_reason,
                    evidence=draft,
                )
            else:
                miss_reason = (
                    "原表未列示权益分解子项"
                    if ctx.equity_breakdown == "absent"
                    and fid in {"minority_interest", "equity_attr_parent"}
                    else f"未定位到已审核科目行 {fid}"
                )
                draft = EvidenceDraft(
                    schema_version="evidence_draft.v1",
                    evidence_id=ev_id,
                    document_version_id=ir.document_version_id,
                    value_cells=(),
                    row_label_cells=(),
                    column_header_cells=chosen_col.header_cells,
                    unit_cells=unit_refs,
                    scope_cells=scope_refs,
                )
                code = (
                    "INFO_NON_OBSERVED_FIELD"
                    if ctx.equity_breakdown == "absent"
                    and fid in {"minority_interest", "equity_attr_parent"}
                    else "FIELD_ROW_UNLOCALIZED"
                )
                cand_issues.append(
                    Issue(
                        code=code,
                        reason=miss_reason,
                        field_id=fid,
                        evidence_ids=(ev_id,),
                    )
                )
                fields_out[fid] = RawObservation(
                    value_status="not_reported",
                    raw_value=None,
                    missing_reason=miss_reason,
                    evidence=draft,
                )

        col_ev = chosen_col.header_cells or scope_refs or unit_refs
        if not col_ev:
            # Fallback to first cell of root table so ColumnSelection NonemptyRefs holds.
            first_c = table_lookup[chain_loc.root_table_id][1].cells[0]
            col_ev = (
                _cell_ref(
                    ir.document_version_id,
                    table_lookup[chain_loc.root_table_id][0],
                    chain_loc.root_table_id,
                    first_c,
                ),
            )

        if any(v is None for v in ctx.model_dump().values()) and not cand_issues:
            cand_issues.append(
                Issue(
                    code="CONTEXT_UNRESOLVED",
                    reason="one or more StatementContext fields could not be localized",
                    field_id=None,
                    evidence_ids=(),
                )
            )

        cand = RawCandidate(
            schema_version="raw_candidate.v1",
            candidate_version_id=_det_uuid(
                ir.document_version_id,
                f"cand:{chain_loc.root_table_id}:col{col_idx}",
            ),
            document_version_id=ir.document_version_id,
            ir_sha256=report.ir_sha256,
            issuer_id=issuer_id,
            parent_candidate_id=None,
            parent_candidate_sha256=None,
            processing_mode="pdf",
            context=ctx,
            context_evidence=ctx_ev,
            column=ColumnSelection(
                table_id=chosen_col.table_id,
                column_index=col_idx,
                raw_column_header=chosen_col.raw_column_header,
                role=chosen_col.role,
                basis=chosen_col.basis,
                selection_reason=(
                    f"W3.2 deterministic column localization "
                    f"(scope={chosen_col.column_scope}, role={chosen_col.role}, "
                    f"basis={chosen_col.basis})"
                ),
                evidence=col_ev,
            ),
            fields=fields_out,
            issues=tuple(cand_issues),
        )

        # Optional original-PDF backprojection verification across all bound CellRefs.
        if pdf_path is not None:
            checked_keys: set[tuple[int, str, str]] = set()
            readback_failures: list[Issue] = []
            for ref in cand.references():
                key = (ref.physical_page, ref.table_id, ref.cell_id)
                if key in checked_keys:
                    continue
                checked_keys.add(key)
                bp = Backprojector.verify_cell(
                    pdf_path,
                    ir,
                    physical_page=ref.physical_page,
                    table_id=ref.table_id,
                    cell_id=ref.cell_id,
                )
                if not bp.text_verified:
                    readback_failures.append(
                        Issue(
                            code="BACKPROJECT_TEXT_READBACK_MISMATCH",
                            reason=f"{ref.table_id}/{ref.cell_id} readback mismatch",
                            field_id=None,
                            evidence_ids=(),
                        )
                    )
            if readback_failures:
                cand = cand.model_copy(update={"issues": cand.issues + tuple(readback_failures)})
                report = report.model_copy(
                    update={
                        "status": "AMBIGUOUS_OR_INCOMPLETE",
                        "issues": report.issues + tuple(readback_failures),
                    }
                )

        return cand, report
