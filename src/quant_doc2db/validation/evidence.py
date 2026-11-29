"""Deterministic 8-step source evidence verification against DocumentIR (DESIGN §5.4)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date
from decimal import Decimal

from quant_doc2db.contracts.candidate import RawCandidate, RawObservation
from quant_doc2db.contracts.common import CheckState, FieldId
from quant_doc2db.contracts.evidence import CellRef
from quant_doc2db.contracts.ir import DocumentIR, IRCell, IRTable
from quant_doc2db.contracts.reports import EvidenceCheck, EvidenceReport, NormalizationResult
from quant_doc2db.validation.compiler import CompiledRuleSet

VALIDATOR_VERSION = "evidence_validator.v1"
WHOLE_PAGE_SPAN_THRESHOLD = 0.95
DATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(20\d{2}|19\d{2})\s*年\s*(1[0-2]|0?[1-9])\s*月\s*(3[01]|[12]\d|0?[1-9])\s*日"),
    re.compile(
        r"(?<![\d])(20\d{2}|19\d{2})[-./](1[0-2]|0?[1-9])[-./](3[01]|[12]\d|0?[1-9])(?![\d])"
    ),
)
CNY_MARKERS: tuple[str, ...] = ("人民币", "CNY", "RMB")
FOREIGN_CURRENCY_MARKERS: tuple[str, ...] = (
    "美元",
    "USD",
    "港元",
    "港币",
    "HKD",
    "欧元",
    "EUR",
    "日元",
    "JPY",
    "英镑",
    "GBP",
    "加元",
    "CAD",
    "澳元",
    "AUD",
    "新元",
    "SGD",
    "新台币",
    "台币",
    "TWD",
    "韩元",
    "KRW",
    "卢布",
    "RUB",
    "瑞士法郎",
    "CHF",
)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _is_whole_page_bbox(bbox: tuple[float, float, float, float]) -> bool:
    return (bbox[2] - bbox[0]) >= WHOLE_PAGE_SPAN_THRESHOLD and (
        bbox[3] - bbox[1]
    ) >= WHOLE_PAGE_SPAN_THRESHOLD


def _extract_dates(text: str) -> set[date]:
    normalized = unicodedata.normalize("NFKC", text)
    found: set[date] = set()
    for pattern in DATE_PATTERNS:
        for match in pattern.finditer(normalized):
            year, month, day = (int(part) for part in match.groups())
            try:
                found.add(date(year, month, day))
            except ValueError:
                continue
    return found


def _classify_scope_text(text: str) -> str:
    compact = _compact(text)
    if re.search(r"合并(?:及|与|和)(?:母)?公司", compact):
        return "ambiguous"
    has_consolidated = "合并" in compact or "本集团" in compact
    cleaned = re.sub(r"[\u4e00-\u9fff]{2,}(?:股份)?有限公司", "", compact)
    has_parent = "母公司" in cleaned or bool(
        re.search(
            r"(?:^|[：:(（/]|日)(?:本公司|公司|本行)(?:资产负债表|$|[)）/\d]|期末|期初)",
            compact,
        )
    )
    if has_parent and not has_consolidated:
        return "parent"
    if has_consolidated and not has_parent:
        return "consolidated"
    return "ambiguous"


def _extract_units_and_currency(
    unit_text: str,
    currency_context_text: str,
    ruleset: CompiledRuleSet,
) -> tuple[str | None, Decimal | None, str | None]:
    """Longest-alias-first unit scan so '千元'/'万元' never false-matches '元'."""
    combined_currency = _compact(unit_text + " " + currency_context_text).upper()
    if any(marker.upper() in combined_currency for marker in FOREIGN_CURRENCY_MARKERS):
        return None, None, "CURRENCY_MISMATCH"

    working = _compact(unit_text)
    matched_units: dict[Decimal, str] = {}
    for alias in sorted(ruleset.normalization.unit_scale, key=len, reverse=True):
        if alias in working:
            scale = ruleset.normalization.unit_scale[alias]
            matched_units.setdefault(scale, alias)
            working = working.replace(alias, " ")

    if len(matched_units) > 1:
        return None, None, "UNIT_CONFLICT_IN_EVIDENCE"
    if not matched_units:
        return None, None, "UNIT_EVIDENCE_UNRESOLVED"

    scale, matched_alias = next(iter(matched_units.items()))
    has_cny = (
        "人民币" in matched_alias
        or any(marker.upper() in combined_currency for marker in CNY_MARKERS)
        or ("单位" in working or "单位" in _compact(unit_text) and "元" in matched_alias)
    )
    if not has_cny:
        return None, None, "CURRENCY_EVIDENCE_UNRESOLVED"
    return matched_alias, scale, None


def _root_table_title(ir: DocumentIR, selected_table: IRTable) -> str | None:
    if selected_table.title:
        return selected_table.title
    tables = {t.table_id: t for p in ir.pages for t in p.tables}
    curr = selected_table
    while curr.continuation_of is not None and curr.continuation_of in tables:
        curr = tables[curr.continuation_of]
        if curr.title:
            return curr.title
    return None


def _statement_table_family(
    ir: DocumentIR, selected_table_id: str
) -> tuple[IRTable | None, set[str]]:
    tables: dict[str, IRTable] = {
        table.table_id: table for page in ir.pages for table in page.tables
    }
    selected = tables.get(selected_table_id)
    if selected is None or selected.kind != "statement":
        return None, set()

    # Walk up to root table of continuation_of chain, then collect all descendants in chain.
    root_id = selected.table_id
    while tables[root_id].continuation_of is not None:
        parent_id = tables[root_id].continuation_of
        assert parent_id is not None
        root_id = parent_id

    family: set[str] = {root_id}
    changed = True
    while changed:
        changed = False
        for tid, tbl in tables.items():
            if tid not in family and tbl.continuation_of in family:
                family.add(tid)
                changed = True
    return selected, family


def _aggregate_state(checks: list[EvidenceCheck]) -> CheckState:
    states = {c.state for c in checks}
    if "FAIL" in states:
        return "FAIL"
    if "UNKNOWN" in states:
        return "UNKNOWN"
    return "PASS"


class EvidenceValidator:
    """Verifies candidate cell coordinates, labels, column dates, units, scope, and raw math."""

    def __init__(
        self,
        ruleset: CompiledRuleSet,
        *,
        validator_version: str = VALIDATOR_VERSION,
    ) -> None:
        self.ruleset = ruleset
        self.validator_version = validator_version

    def verify(
        self,
        ir: DocumentIR,
        candidate: RawCandidate,
        normalization: NormalizationResult,
        *,
        raw_ir_bytes: bytes | None = None,
    ) -> EvidenceReport:
        if (
            normalization.candidate_version_id != candidate.candidate_version_id
            or normalization.document_version_id != candidate.document_version_id
        ):
            raise ValueError("candidate and normalization bindings differ")

        checks: list[EvidenceCheck] = []
        if ir.document_version_id != candidate.document_version_id:
            checks.append(
                EvidenceCheck(
                    field_id=None,
                    role="reference",
                    evidence_id=None,
                    state="FAIL",
                    reason_code="DOCUMENT_VERSION_MISMATCH",
                )
            )
            return self._build_report(normalization, checks)

        if (
            raw_ir_bytes is not None
            and hashlib.sha256(raw_ir_bytes).hexdigest() != candidate.ir_sha256
        ):
            checks.append(
                EvidenceCheck(
                    field_id=None,
                    role="reference",
                    evidence_id=None,
                    state="FAIL",
                    reason_code="IR_HASH_MISMATCH",
                )
            )
            return self._build_report(normalization, checks)

        cell_index = ir.cell_index()
        selected_table, table_family = _statement_table_family(ir, candidate.column.table_id)
        if selected_table is None or candidate.column.column_index >= selected_table.column_count:
            checks.append(
                EvidenceCheck(
                    field_id=None,
                    role="reference",
                    evidence_id=None,
                    state="FAIL",
                    reason_code="SELECTED_TABLE_OR_COLUMN_INVALID",
                )
            )
            return self._build_report(normalization, checks)

        # Verify candidate column and context CellRefs exist in IR and avoid whole-page boxes.
        for ref in (
            *candidate.column.evidence,
            *(r for refs in candidate.context_evidence.values() for r in refs),
        ):
            err = self._check_ref(ir, ref, cell_index)
            if err is not None:
                checks.append(
                    EvidenceCheck(
                        field_id=None,
                        role="context",
                        evidence_id=None,
                        state="FAIL",
                        reason_code=err,
                    )
                )
                return self._build_report(normalization, checks)

        currency_ctx_text = " ".join(
            ref.raw_text for ref in candidate.context_evidence.get("currency", ())
        )
        date_ctx_dates: set[date] = set()
        for ref in candidate.context_evidence.get("as_of_date", ()):
            date_ctx_dates |= _extract_dates(ref.raw_text)

        for field_id in self.ruleset.field_labels:
            raw_obs = candidate.fields[field_id]
            norm_obs = normalization.fields[field_id]
            checks.extend(
                self._verify_field(
                    field_id=field_id,
                    raw_obs=raw_obs,
                    norm_obs=norm_obs,
                    ir=ir,
                    cell_index=cell_index,
                    selected_table=selected_table,
                    table_family=table_family,
                    candidate=candidate,
                    currency_ctx_text=currency_ctx_text,
                    date_ctx_dates=date_ctx_dates,
                )
            )

        return self._build_report(normalization, checks)

    def _build_report(
        self, normalization: NormalizationResult, checks: list[EvidenceCheck]
    ) -> EvidenceReport:
        return EvidenceReport(
            schema_version="evidence_report.v1",
            candidate_version_id=normalization.candidate_version_id,
            candidate_sha256=normalization.candidate_sha256,
            document_version_id=normalization.document_version_id,
            validator_version=self.validator_version,
            state=_aggregate_state(checks),
            checks=tuple(checks),
        )

    @staticmethod
    def _check_ref(
        ir: DocumentIR,
        ref: CellRef,
        cell_index: dict[tuple[int, str, str], IRCell],
    ) -> str | None:
        if _is_whole_page_bbox(ref.bbox):
            return "WHOLE_PAGE_BBOX_FORBIDDEN"
        try:
            ir.resolve_indexed(ref, cell_index)
        except ValueError:
            return "CELL_REFERENCE_MISMATCH"
        return None

    def _resolve_role_cells(
        self,
        ir: DocumentIR,
        refs: tuple[CellRef, ...],
        cell_index: dict[tuple[int, str, str], IRCell],
    ) -> tuple[tuple[IRCell, ...] | None, CheckState, str]:
        if not refs:
            return None, "UNKNOWN", "EVIDENCE_ROLE_EMPTY"
        cells: list[IRCell] = []
        for ref in refs:
            err = self._check_ref(ir, ref, cell_index)
            if err is not None:
                return None, "FAIL", err
            cells.append(cell_index[(ref.physical_page, ref.table_id, ref.cell_id)])
        return tuple(cells), "PASS", "OK"

    def _verify_field(
        self,
        *,
        field_id: FieldId,
        raw_obs: RawObservation,
        norm_obs: NormalizationResult | object,
        ir: DocumentIR,
        cell_index: dict[tuple[int, str, str], IRCell],
        selected_table: IRTable,
        table_family: set[str],
        candidate: RawCandidate,
        currency_ctx_text: str,
        date_ctx_dates: set[date],
    ) -> list[EvidenceCheck]:
        from quant_doc2db.contracts.reports import NormalizedObservation
        from quant_doc2db.normalization.normalizer import normalize_token, resolve_field_label

        assert isinstance(norm_obs, NormalizedObservation)
        ev_id = raw_obs.evidence.evidence_id

        # Non-observed in RawCandidate: verify all supplied CellRefs; allow BS009 absent equity.
        if raw_obs.value_status != "observed":
            for ref in raw_obs.evidence.references():
                err = self._check_ref(ir, ref, cell_index)
                if err is not None:
                    return [
                        EvidenceCheck(
                            field_id=field_id,
                            role="reference",
                            evidence_id=ev_id,
                            state="FAIL",
                            reason_code=err,
                        )
                    ]
            if (
                raw_obs.value_status in {"not_reported", "not_applicable"}
                and field_id in {"minority_interest", "equity_attr_parent"}
                and candidate.context.equity_breakdown == "absent"
                and bool(candidate.context_evidence.get("equity_breakdown"))
            ):
                return [
                    EvidenceCheck(
                        field_id=field_id,
                        role="context",
                        evidence_id=ev_id,
                        state="PASS",
                        reason_code="ABSENT_EQUITY_BREAKDOWN_VERIFIED",
                    )
                ]
            return [
                EvidenceCheck(
                    field_id=field_id,
                    role="context",
                    evidence_id=ev_id,
                    state="UNKNOWN",
                    reason_code="NON_OBSERVED_FIELD_UNRESOLVED",
                )
            ]

        field_checks: list[EvidenceCheck] = []
        col_idx = candidate.column.column_index

        # 1. value_cells: IR resolution, statement table/column alignment, raw token match.
        v_refs = raw_obs.evidence.value_cells
        v_cells, v_state, v_reason = self._resolve_role_cells(ir, v_refs, cell_index)
        if v_cells is not None:
            if any(ref.table_id not in table_family for ref in v_refs):
                v_state, v_reason = "FAIL", "VALUE_TABLE_MISMATCH"
            elif any(
                not (cell.column_index <= col_idx < cell.column_index + cell.column_span)
                for cell in v_cells
            ):
                v_state, v_reason = "FAIL", "column_date_mismatch"
            else:
                expected_token = (raw_obs.raw_value or "").strip()
                joined_text = "".join(c.raw_text for c in v_cells).strip()
                if joined_text != expected_token and not any(
                    c.raw_text.strip() == expected_token for c in v_cells
                ):
                    v_state, v_reason = "FAIL", "VALUE_TOKEN_MISMATCH"
                elif norm_obs.missing_reason in {
                    "NUMERIC_FORMAT_INVALID",
                    "DISPLAY_DECIMALS_EXCEEDED",
                    "SIGNIFICANT_PRECISION_EXCEEDED",
                }:
                    v_state, v_reason = "FAIL", "NUMERIC_FORMAT_INVALID"
                elif norm_obs.missing_reason == "SIGN_PARENTHESES_CONFLICT":
                    v_state, v_reason = "UNKNOWN", "SIGN_PARENTHESES_CONFLICT"
                else:
                    v_state, v_reason = "PASS", "VALUE_CELL_VERIFIED"
        field_checks.append(
            EvidenceCheck(
                field_id=field_id,
                role="value_cells",
                evidence_id=ev_id,
                state=v_state,
                reason_code=v_reason,
            )
        )

        # 2. row_label_cells: row alignment + exact audited alias match.
        l_refs = raw_obs.evidence.row_label_cells
        l_cells, l_state, l_reason = self._resolve_role_cells(ir, l_refs, cell_index)
        if l_cells is not None:
            if v_cells is not None and any(
                l_ref.table_id == v_ref.table_id
                and not (
                    l_cell.row_index < v_cell.row_index + v_cell.row_span
                    and v_cell.row_index < l_cell.row_index + l_cell.row_span
                )
                for l_ref, l_cell in zip(l_refs, l_cells, strict=True)
                for v_ref, v_cell in zip(v_refs, v_cells, strict=True)
            ):
                l_state, l_reason = "FAIL", "ROW_LABEL_ROW_MISMATCH"
            else:
                label_text = "".join(c.raw_text for c in l_cells).strip()
                matched_fid, _ = resolve_field_label(label_text, self.ruleset)
                if matched_fid == field_id:
                    l_state, l_reason = "PASS", "ROW_LABEL_VERIFIED"
                elif matched_fid is not None:
                    l_state, l_reason = "FAIL", "ROW_LABEL_FIELD_MISMATCH"
                else:
                    l_state, l_reason = "UNKNOWN", "ROW_LABEL_UNVERIFIED_ALIAS"
        field_checks.append(
            EvidenceCheck(
                field_id=field_id,
                role="row_label_cells",
                evidence_id=ev_id,
                state=l_state,
                reason_code=l_reason,
            )
        )

        # 3. column_header_cells: column alignment + explicit date check (BS006).
        h_refs = raw_obs.evidence.column_header_cells
        h_cells, h_state, h_reason = self._resolve_role_cells(ir, h_refs, cell_index)
        header_combined_text = ""
        if h_cells is not None:
            header_combined_text = " ".join(c.raw_text for c in h_cells)
            if any(ref.table_id not in table_family for ref in h_refs) or any(
                not (cell.column_index <= col_idx < cell.column_index + cell.column_span)
                for cell in h_cells
            ):
                h_state, h_reason = "FAIL", "column_date_mismatch"
            elif candidate.context.as_of_date is None:
                h_state, h_reason = "UNKNOWN", "AS_OF_DATE_UNKNOWN"
            else:
                header_dates = _extract_dates(header_combined_text)
                if header_dates:
                    if header_dates == {candidate.context.as_of_date}:
                        h_state, h_reason = "PASS", "COLUMN_DATE_VERIFIED"
                    else:
                        h_state, h_reason = "FAIL", "column_date_mismatch"
                else:
                    compact_hdr = _compact(header_combined_text)
                    comparative_word = any(
                        w in compact_hdr for w in ("期初", "上年", "上期", "年初")
                    )
                    current_word = any(w in compact_hdr for w in ("期末", "本期"))
                    if (
                        (candidate.column.role == "current" and comparative_word)
                        or (candidate.column.role == "comparative" and current_word)
                        or (
                            comparative_word
                            and bool(date_ctx_dates)
                            and candidate.context.as_of_date >= min(date_ctx_dates)
                        )
                    ):
                        h_state, h_reason = "FAIL", "column_date_mismatch"
                    elif (
                        candidate.column.role == "current"
                        and current_word
                        and date_ctx_dates == {candidate.context.as_of_date}
                    ):
                        h_state, h_reason = "PASS", "COLUMN_DATE_VERIFIED_VIA_CONTEXT"
                    else:
                        h_state, h_reason = "UNKNOWN", "COLUMN_DATE_UNRESOLVED"
        field_checks.append(
            EvidenceCheck(
                field_id=field_id,
                role="column_header_cells",
                evidence_id=ev_id,
                state=h_state,
                reason_code=h_reason,
            )
        )

        # 4. unit_cells + Step 8 recomputation from raw token & source unit (BS005).
        u_refs = raw_obs.evidence.unit_cells
        u_cells, u_state, u_reason = self._resolve_role_cells(ir, u_refs, cell_index)
        if u_cells is not None:
            unit_text = " ".join(c.raw_text for c in u_cells)
            source_unit, source_scale, u_err = _extract_units_and_currency(
                unit_text, currency_ctx_text, self.ruleset
            )
            if u_err == "CURRENCY_MISMATCH" or u_err == "UNIT_CONFLICT_IN_EVIDENCE":
                u_state, u_reason = "FAIL", u_err
            elif u_err is not None or source_unit is None or source_scale is None:
                u_state, u_reason = "UNKNOWN", u_err or "UNIT_EVIDENCE_UNRESOLVED"
            elif candidate.context.raw_unit is None:
                u_state, u_reason = "UNKNOWN", "UNIT_UNKNOWN"
            else:
                declared_scale = self.ruleset.normalization.unit_scale.get(
                    unicodedata.normalize("NFKC", candidate.context.raw_unit).strip()
                )
                if declared_scale != source_scale:
                    u_state, u_reason = "FAIL", "normalized_value_disagrees_with_source"
                elif norm_obs.value_status == "observed":
                    recomputed = normalize_token(
                        raw_obs.raw_value,
                        source_unit,
                        self.ruleset.normalization,
                        rounding_mode=norm_obs.rounding_mode or "unspecified",
                        rounding_basis=norm_obs.rounding_basis,
                    )
                    if (
                        recomputed.value_status != "observed"
                        or recomputed.normalized_value != norm_obs.normalized_value
                        or recomputed.unit_scale != norm_obs.unit_scale
                        or recomputed.quantum != norm_obs.quantum
                        or recomputed.rounding_error_bound != norm_obs.rounding_error_bound
                    ):
                        u_state, u_reason = "FAIL", "normalized_value_disagrees_with_source"
                    else:
                        u_state, u_reason = "PASS", "UNIT_AND_RECOMPUTATION_VERIFIED"
                else:
                    u_state, u_reason = "PASS", "UNIT_CELL_VERIFIED"
        field_checks.append(
            EvidenceCheck(
                field_id=field_id,
                role="unit_cells",
                evidence_id=ev_id,
                state=u_state,
                reason_code=u_reason,
            )
        )

        # 5. scope_cells: table title, column header, and scope cell verification (BS007).
        s_refs = raw_obs.evidence.scope_cells
        s_cells, s_state, s_reason = self._resolve_role_cells(ir, s_refs, cell_index)
        if s_cells is not None:
            requested_scope = candidate.context.scope
            resolved_title = _root_table_title(ir, selected_table)
            table_title_scope = (
                _classify_scope_text(resolved_title) if resolved_title else "ambiguous"
            )
            header_scope = _classify_scope_text(header_combined_text)
            scope_text = " ".join(c.raw_text for c in s_cells)
            cell_scope = _classify_scope_text(scope_text)

            if requested_scope is None:
                s_state, s_reason = "UNKNOWN", "SCOPE_UNKNOWN"
            elif (
                (
                    table_title_scope in {"consolidated", "parent"}
                    and table_title_scope != requested_scope
                )
                or (header_scope in {"consolidated", "parent"} and header_scope != requested_scope)
                or (cell_scope in {"consolidated", "parent"} and cell_scope != requested_scope)
            ):
                s_state, s_reason = "FAIL", "scope_mismatch"
            elif cell_scope == requested_scope or (
                cell_scope == "ambiguous"
                and header_scope == requested_scope
                and table_title_scope
                != ("parent" if requested_scope == "consolidated" else "consolidated")
            ):
                s_state, s_reason = "PASS", "SCOPE_VERIFIED"
            else:
                s_state, s_reason = "UNKNOWN", "SCOPE_EVIDENCE_AMBIGUOUS"
        field_checks.append(
            EvidenceCheck(
                field_id=field_id,
                role="scope_cells",
                evidence_id=ev_id,
                state=s_state,
                reason_code=s_reason,
            )
        )

        return field_checks
