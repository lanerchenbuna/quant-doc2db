"""Deterministic & hybrid Chinese A-share PDF Segment Note (`分部报告`) schedule extractor.

Extracts verbatim-grounded `DimensionalFactBundle`s (operating segments, intersegment eliminations,
unallocated corporate items, and narrative segment-basis / realignment notes) from native PDF
segment footnotes, ready for reconciliation against `PdfIncomeAnchorExtractor` consolidated revenue.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import date
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import pdfplumber

from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    GeneralIssue,
    SemanticFinding,
    SemanticRole,
    SignConvention,
    TextSpanRef,
)
from quant_doc2db.extraction.grounding import MultiPassTextGrounder
from quant_doc2db.extraction.router import SectionRouter

_SAFE_ID_RE = re.compile(r"[^a-z0-9_]+")
_UNIT_DECL_MAP: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?亿元|人民币亿元)"),
        "人民币亿元",
    ),
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?百万元|人民币百万元)"),
        "人民币百万元",
    ),
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?万元|人民币万元)"),
        "人民币万元",
    ),
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?千元|人民币千元)"),
        "人民币千元",
    ),
    (
        re.compile(
            r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?元|"
            r"(?<![千万亿])人民币元)(?!/股)"
        ),
        "人民币元",
    ),
)
# Matches formatted numbers like `89,649,834,178.86`, `-25,243,680,580.12`, `(30,095,572 )`, or `-`
_ROW_TOKEN_RE = re.compile(
    r"\(\s*\d{1,3}(?:,\d{3})*(?:\.\d+)?\s*\)|-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?|(?<=[\s])-(?=[\s]|$)"
)
_PRIOR_SECTION_HEADING_RE = re.compile(
    r"^(?:上年同期分部信息|同期分部信息|上期分部信息|2024\s*年(?:度)?)"
)
_REALIGNMENT_SENTENCE_RE = re.compile(
    r"[^。；\n]*(?:分部报告已作出更新|组织架构变革|重新划分报告分部|追溯调整比较期分部)[^。；\n]*[。]?"
)
_SINGLE_SEGMENT_SENTENCE_RE = re.compile(
    r"[^。；\n]*(?:仅有一个经营分部|无需按经营分部|无需披露分部|不设经营分部|未划分经营分部)[^。；\n]*[。]?"
)


def _safe_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw.lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"seg_{cleaned}" if cleaned else "seg_item"
    return cleaned[:63]


def _parse_Header_columns(lines_above: list[str], value_count: int) -> list[str]:
    """Recovers column labels (`[seg_1, ..., 分部间抵销/调整和抵销, 合计]`) above a segment row."""
    # Look backwards up to 4 lines for the column header line containing `抵销` and `合计`
    header_band: list[str] = []
    for ln in reversed(lines_above[-5:]):
        if any(k in ln for k in ("抵销", "合计", "分部信息", "智能家居", "汽车", "智慧")):
            header_band.insert(0, ln)
            if len(header_band) >= 3:
                break
    joined = " ".join(header_band)
    # Remove leading row-stub header tokens (`项目`, `项 目`, `分部信息`, date prefixes)
    joined = re.sub(
        r"(?:截至\s*\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|止\s*\d+\s*个月期间|"
        r"\(未经审计\)|（未经审计）|\d{4}\s*年(?:度)?|本期数|项\s*目|分部信息)",
        " ",
        joined,
    )
    tokens = [t.strip() for t in re.split(r"\s+", joined) if t.strip()]

    # Merge multi-line split column names so total columns == value_count (incl. trailing `合计`)
    # Last two columns in Chinese A-share segment schedules are `[调整和抵销/分部间抵销, 合计]`!
    if "合计" in tokens:
        tot_idx = len(tokens) - 1 - tokens[::-1].index("合计")
        tokens = tokens[: tot_idx + 1]

    # Collapse known wrapped modifiers (`及其他产品`, `未分配的金额`, `额`) into preceding token
    merged: list[str] = []
    for tok in tokens:
        if merged and (
            tok in {"额", "金额", "及其他", "及其他产品", "产品及其他产品"}
            or tok.startswith(("及其他", "未分配"))
        ):
            merged[-1] = f"{merged[-1]}{tok}"
        elif tok == "调整和抵销" or "抵销" in tok or tok == "合计":
            merged.append(tok)
        elif merged and merged[-1] in {"手机部件、组装", "汽车、汽车相关", "其他分部及"}:
            merged[-1] = f"{merged[-1]}{tok}"
        else:
            merged.append(tok)

    if len(merged) == value_count:
        return merged

    # Fallback deterministic naming preserving exact `抵销` and `合计` positions at the right
    out: list[str] = []
    seg_cols = max(0, value_count - 2)
    for idx in range(seg_cols):
        out.append(merged[idx] if idx < len(merged) - 2 else f"经营分部_{idx + 1}")
    if value_count >= 2:
        elim_lbl = next((t for t in merged if "抵销" in t), "分部间抵销")
        out.append(elim_lbl)
    if value_count >= 1:
        out.append("合计")
    return out[:value_count]


def _normalize_cell_token(raw_tok: str) -> tuple[str | None, SignConvention]:
    stripped = raw_tok.strip()
    if stripped in {"-", "—", "--", ""}:
        return None, "as_printed"
    # PDF word extraction occasionally inserts a space before closing `)` like `(30,095,572 )`
    compact = re.sub(r"\s+", "", stripped)
    if compact.startswith("(") and compact.endswith(")"):
        return compact, "parentheses_negative"
    return compact, "as_printed"


class PdfSegmentNoteExtractor:
    """Extracts grounded segment revenue & intersegment eliminations from A-share PDFs."""

    @classmethod
    def extract_from_pdf(
        cls,
        pdf_path: Path,
        *,
        document_version_id: UUID,
        issuer_id: str,
        period_end: date,
        currency: str = "CNY",
        fallback_raw_unit: str = "人民币元",
        naive_sign_mode: bool = False,
    ) -> tuple[DimensionalFactBundle, dict[tuple[int, str], str]]:
        from quant_doc2db.extraction.pdf_schedule import read_schedule

        schedule = read_schedule(
            pdf_path,
            hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
            document_version_id,
            issuer_id,
            period_end,
        )
        if schedule is not None:
            return schedule.bundle, dict(schedule.sections)
        pdfminer_logger = logging.getLogger("pdfminer")
        prev_lvl = pdfminer_logger.level
        pdfminer_logger.setLevel(logging.ERROR)
        try:
            with pdfplumber.open(pdf_path) as pdf:
                page_texts: dict[int, str] = {}
                fin_stmt_unit: str | None = None
                for idx, page in enumerate(pdf.pages, 1):
                    txt = page.extract_text() or ""
                    page_texts[idx] = txt
                    comp = re.sub(r"\s+", "", txt)
                    if "……" not in comp and "....." not in comp:
                        if any(
                            k in comp for k in ("合并资产负债表", "合并利润表", "合并及公司利润表")
                        ):
                            for pat, u_name in _UNIT_DECL_MAP:
                                if pat.search(comp):
                                    fin_stmt_unit = u_name
                                    break
                detected_unit = fin_stmt_unit
        finally:
            pdfminer_logger.setLevel(prev_lvl)

        routing = SectionRouter().route_pages(page_texts)
        seg_pages = sorted(
            {
                r.physical_page
                for r in routing.routed_sections
                if r.domain_type == "segment_disclosure"
            }
        )
        # Also include immediate preceding/continuation pages around each routed segment page
        expanded_pages: list[int] = []
        for pno in seg_pages:
            for cand in (pno - 1, pno, pno + 1):
                if cand in page_texts and cand not in expanded_pages:
                    expanded_pages.append(cand)
        expanded_pages.sort()

        section_texts: dict[tuple[int, str], str] = {
            (pno, f"note_segments_p{pno}"): page_texts[pno] for pno in expanded_pages
        }

        # Find the unit inside the segment note, before the next major note,
        # never letting an unrelated table on an adjacent page override `detected_unit`!
        raw_unit = detected_unit or fallback_raw_unit
        for pno in seg_pages:
            raw_pg = page_texts[pno]
            seg_pos = max(raw_pg.find("分部信息"), raw_pg.find("分部报告"))
            seg_slice = raw_pg[seg_pos:] if seg_pos >= 0 else raw_pg
            comp = re.sub(r"\s+", "", seg_slice[:600])
            matched_u = False
            for pat, u_name in _UNIT_DECL_MAP:
                if pat.search(comp):
                    raw_unit = u_name
                    matched_u = True
                    break
            if matched_u:
                break

        observations: list[DimensionalObservation] = []
        findings: list[SemanticFinding] = []

        # Extract narrative segment realignment findings if disclosed (e.g. haier_2026h1 p.171)
        for pno in expanded_pages:
            sec_id = f"note_segments_p{pno}"
            txt = page_texts[pno]
            m_realign = _REALIGNMENT_SENTENCE_RE.search(txt)
            if m_realign:
                quote = m_realign.group(0).strip()
                span = MultiPassTextGrounder.align_verbatim_span(
                    txt,
                    quote,
                    document_version_id=document_version_id,
                    physical_page=pno,
                    section_id=sec_id,
                )
                if span is not None:
                    findings.append(
                        SemanticFinding(
                            finding_id=f"seg_realignment_p{pno}",
                            category="segment_basis_note",
                            subject="报告分部结构更新",
                            direction="scope_change",
                            claim_text=re.sub(r"\s+", "", quote),
                            referenced_metrics=("revenue",),
                            grounded_spans=(span,),
                        )
                    )
                    break

        # Locate the primary current-period segment schedule page containing `抵销` and revenue rows
        for pno in expanded_pages:
            sec_id = f"note_segments_p{pno}"
            txt = page_texts[pno]
            if "抵销" not in txt:
                continue
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]

            # Truncate at prior-period comparative heading (`上年同期分部信息` / `2024年`)
            curr_lines: list[str] = []
            saw_rev = False
            for ln in lines:
                comp_ln = re.sub(r"\s+", "", ln)
                if saw_rev and _PRIOR_SECTION_HEADING_RE.match(comp_ln):
                    break
                curr_lines.append(ln)
                if any(k in comp_ln for k in ("对外交易收入", "分部收入", "对外收入")):
                    saw_rev = True

            # Pattern 1: Explicit `分部收入` or `合计` following `对外交易收入` + `分部间交易收入`
            target_row_idx: int | None = None
            ext_row_idx: int | None = None
            inter_row_idx: int | None = None
            for idx, ln in enumerate(curr_lines):
                comp_ln = re.sub(r"\s+", "", ln)
                if comp_ln.startswith("分部收入"):
                    target_row_idx = idx
                    break
                if comp_ln.startswith("对外交易收入"):
                    ext_row_idx = idx
                elif comp_ln.startswith("分部间交易收入") and ext_row_idx is not None:
                    inter_row_idx = idx
                elif (
                    comp_ln.startswith("合计")
                    and inter_row_idx is not None
                    and idx == inter_row_idx + 1
                ):
                    target_row_idx = idx
                    break

            if target_row_idx is not None:
                header_ref_idx = ext_row_idx if ext_row_idx is not None else target_row_idx
                row_line = curr_lines[target_row_idx]
                raw_tokens = _ROW_TOKEN_RE.findall(row_line)
                if len(raw_tokens) >= 3:
                    # Check if `pno - 1` holds the left half of a horizontal split segment table
                    # (e.g. Haier 2025FY p.223 left 4 segments + p.224 right 2 + 抵销 + 合计)
                    col_offset = 0
                    prev_pno = pno - 1
                    if prev_pno in page_texts and "抵销" not in page_texts[prev_pno]:
                        prev_txt = page_texts[prev_pno]
                        prev_sec_id = f"note_segments_p{prev_pno}"
                        section_texts[(prev_pno, prev_sec_id)] = prev_txt
                        prev_lines = [ln.strip() for ln in prev_txt.splitlines() if ln.strip()]
                        prev_rev_idx = next(
                            (
                                i
                                for i, pln in enumerate(prev_lines)
                                if re.sub(r"\s+", "", pln).startswith("分部收入")
                            ),
                            None,
                        )
                        if prev_rev_idx is not None:
                            prev_row = prev_lines[prev_rev_idx]
                            prev_toks = _ROW_TOKEN_RE.findall(prev_row)
                            prev_span = MultiPassTextGrounder.align_verbatim_span(
                                prev_txt,
                                prev_row,
                                document_version_id=document_version_id,
                                physical_page=prev_pno,
                                section_id=prev_sec_id,
                            )
                            if len(prev_toks) >= 2 and prev_span is not None:
                                for p_c_idx, p_tok in enumerate(prev_toks):
                                    p_val, _ = _normalize_cell_token(p_tok)
                                    if p_val is None:
                                        continue
                                    observations.append(
                                        cls._make_pdf_obs(
                                            item_id=_safe_id(f"seg_rev_{p_c_idx + 1}"),
                                            member_label=f"经营分部_{p_c_idx + 1}",
                                            role="operating_segment",
                                            raw_match=p_tok.strip(),
                                            row_span=prev_span,
                                            naive_sign_mode=naive_sign_mode,
                                        )
                                    )
                                col_offset = len(prev_toks)

                    col_labels = _parse_Header_columns(curr_lines[:header_ref_idx], len(raw_tokens))
                    row_span = MultiPassTextGrounder.align_verbatim_span(
                        txt,
                        row_line,
                        document_version_id=document_version_id,
                        physical_page=pno,
                        section_id=sec_id,
                    )
                    if row_span is not None:
                        # Exclude final column (`合计` consolidated total) — reconcile components!
                        for c_idx in range(len(raw_tokens) - 1):
                            lbl = col_labels[c_idx]
                            val_str, _sign_conv = _normalize_cell_token(raw_tokens[c_idx])
                            if val_str is None:
                                continue
                            verbatim_tok = raw_tokens[c_idx].strip()
                            role = cls._classify_column_role(lbl, c_idx, len(raw_tokens) - 1)
                            observations.append(
                                cls._make_pdf_obs(
                                    item_id=_safe_id(f"seg_rev_{col_offset + c_idx + 1}"),
                                    member_label=lbl,
                                    role=role,
                                    raw_match=verbatim_tok,
                                    row_span=row_span,
                                    naive_sign_mode=naive_sign_mode,
                                )
                            )
                        break

            # Pattern 2: Two-row External + Intersegment schedule without summed `合计` row
            # without a summed `合计` row (e.g. Midea 2025FY p.250 & Midea 2026H1 p.189)
            if ext_row_idx is not None and inter_row_idx is not None:
                ext_line = curr_lines[ext_row_idx]
                inter_line = curr_lines[inter_row_idx]
                ext_tokens = _ROW_TOKEN_RE.findall(ext_line)
                inter_tokens = _ROW_TOKEN_RE.findall(inter_line)
                if len(ext_tokens) >= 3 and len(ext_tokens) == len(inter_tokens):
                    col_labels = _parse_Header_columns(curr_lines[:ext_row_idx], len(ext_tokens))
                    ext_span = MultiPassTextGrounder.align_verbatim_span(
                        txt,
                        ext_line,
                        document_version_id=document_version_id,
                        physical_page=pno,
                        section_id=sec_id,
                    )
                    inter_span = MultiPassTextGrounder.align_verbatim_span(
                        txt,
                        inter_line,
                        document_version_id=document_version_id,
                        physical_page=pno,
                        section_id=sec_id,
                    )
                    if ext_span is not None and inter_span is not None:
                        for c_idx in range(len(ext_tokens) - 1):
                            lbl = col_labels[c_idx]
                            role = cls._classify_column_role(lbl, c_idx, len(ext_tokens) - 1)
                            e_tok = ext_tokens[c_idx].strip()
                            if e_tok not in {"-", "—", "--", ""}:
                                observations.append(
                                    cls._make_pdf_obs(
                                        item_id=_safe_id(f"ext_rev_{c_idx + 1}"),
                                        member_label=f"{lbl}（对外交易收入）",
                                        role=role,
                                        raw_match=e_tok,
                                        row_span=ext_span,
                                        naive_sign_mode=naive_sign_mode,
                                    )
                                )
                            i_tok = inter_tokens[c_idx].strip()
                            if i_tok not in {"-", "—", "--", ""}:
                                observations.append(
                                    cls._make_pdf_obs(
                                        item_id=_safe_id(f"inter_rev_{c_idx + 1}"),
                                        member_label=f"{lbl}（分部间交易收入）",
                                        role=role,
                                        raw_match=i_tok,
                                        row_span=inter_span,
                                        naive_sign_mode=naive_sign_mode,
                                    )
                                )
                        break

        # Pattern 3: Explicit Single Operating Segment Exemption (e.g. CATL 2025FY / 2026H1)
        if not observations:
            for pno in expanded_pages:
                sec_id = f"note_segments_p{pno}"
                txt = page_texts[pno]
                m_single = _SINGLE_SEGMENT_SENTENCE_RE.search(txt)
                if m_single:
                    quote = m_single.group(0).strip()
                    span = MultiPassTextGrounder.align_verbatim_span(
                        txt,
                        quote,
                        document_version_id=document_version_id,
                        physical_page=pno,
                        section_id=sec_id,
                    )
                    if span is not None:
                        findings.append(
                            SemanticFinding(
                                finding_id=f"single_segment_basis_p{pno}",
                                category="segment_basis_note",
                                subject="单一经营分部披露豁免",
                                direction="neutral",
                                claim_text=re.sub(r"\s+", "", quote),
                                referenced_metrics=("revenue",),
                                grounded_spans=(span,),
                            )
                        )
                        observations.append(
                            DimensionalObservation(
                                item_id="seg_rev_single_exempt",
                                metric_id="revenue",
                                semantic_role="operating_segment",
                                member_key="single_operating_segment",
                                member_label="单一经营分部",
                                value_status="not_applicable",
                                raw_value=None,
                                sign_convention="as_printed",
                                missing_reason="SINGLE_OPERATING_SEGMENT_DISCLOSED",
                                span_evidence=(span,),
                            )
                        )
                        break

        # Pattern 4: Filing contains no segment schedule and no single-segment exemption note
        # (e.g. Moutai 2025FY / 2026H1) -> record explicit `not_reported` observation (BS003/BS010)
        if not observations and not findings:
            p1_txt = page_texts.get(1, "") or issuer_id
            section_texts[(1, "filing_cover_p1")] = p1_txt
            first_line = next((ln.strip() for ln in p1_txt.splitlines() if ln.strip()), issuer_id)
            cov_span = MultiPassTextGrounder.align_verbatim_span(
                p1_txt,
                first_line[:80],
                document_version_id=document_version_id,
                physical_page=1,
                section_id="filing_cover_p1",
            )
            if cov_span is not None:
                observations.append(
                    DimensionalObservation(
                        item_id="seg_rev_not_reported",
                        metric_id="revenue",
                        semantic_role="operating_segment",
                        member_key="segment_schedule_absent",
                        member_label="报告分部",
                        value_status="not_reported",
                        raw_value=None,
                        sign_convention="as_printed",
                        missing_reason="SEGMENT_SCHEDULE_NOT_DISCLOSED",
                        span_evidence=(cov_span,),
                    )
                )

        p_start = date(period_end.year, 1, 1)
        bundle = DimensionalFactBundle(
            bundle_version_id=uuid5(
                NAMESPACE_URL,
                f"quant-doc2db:pdf-seg-bundle:{document_version_id}:{period_end.isoformat()}",
            ),
            document_version_id=document_version_id,
            issuer_id=issuer_id,
            domain_type="segment_disclosure",
            scope="consolidated",
            period_kind="duration",
            period_start=p_start,
            period_end=period_end,
            currency=currency,
            raw_unit=raw_unit,
            observations=tuple(observations),
            semantic_findings=tuple(findings),
            # Plain text loses horizontal column geometry. The heuristic header parser
            # can pair exact numbers with incorrect names while totals still reconcile.
            # Keep candidates inspectable, but never authorize release on that basis.
            issues=(
                GeneralIssue(
                    code="SEGMENT_COLUMN_IDENTITY_UNVERIFIED",
                    reason="PDF column labels require geometric header-to-value verification",
                    item_id=None,
                ),
            )
            if any(o.value_status == "observed" for o in observations)
            else (),
        )
        return bundle, section_texts

    @staticmethod
    def _classify_column_role(label: str, col_idx: int, non_total_count: int) -> SemanticRole:
        if "抵销" in label or col_idx == non_total_count - 1:
            return "inter_segment_elimination"
        if "未分配" in label or "总部" in label:
            return "corporate_unallocated"
        return "operating_segment"

    @staticmethod
    def _make_pdf_obs(
        *,
        item_id: str,
        member_label: str,
        role: SemanticRole,
        raw_match: str,
        row_span: TextSpanRef,
        naive_sign_mode: bool = False,
    ) -> DimensionalObservation:
        if raw_match.startswith("(") and raw_match.endswith(")"):
            inner = raw_match[1:-1].strip()
            if naive_sign_mode and role in {"inter_segment_elimination", "corporate_unallocated"}:
                # Simulates a naive Schema-only extractor that strips parentheses / reads positive
                # digits in the elimination column as +inner without sign-convention verification!
                return DimensionalObservation(
                    item_id=item_id,
                    metric_id="revenue",
                    semantic_role=role,
                    member_key=_safe_id(member_label),
                    member_label=member_label,
                    value_status="observed",
                    raw_value=inner,
                    sign_convention="as_printed",
                    span_evidence=(row_span,),
                )
            if " " in raw_match[1:-1]:
                if role in {"inter_segment_elimination", "corporate_unallocated"}:
                    return DimensionalObservation(
                        item_id=item_id,
                        metric_id="revenue",
                        semantic_role=role,
                        member_key=_safe_id(member_label),
                        member_label=member_label,
                        value_status="observed",
                        raw_value=inner,
                        sign_convention="elimination_deduction_positive_printed",
                        span_evidence=(row_span,),
                        sign_evidence=(row_span,),
                    )
            return DimensionalObservation(
                item_id=item_id,
                metric_id="revenue",
                semantic_role=role,
                member_key=_safe_id(member_label),
                member_label=member_label,
                value_status="observed",
                raw_value=f"({inner})",
                sign_convention="parentheses_negative",
                span_evidence=(row_span,),
            )
        return DimensionalObservation(
            item_id=item_id,
            metric_id="revenue",
            semantic_role=role,
            member_key=_safe_id(member_label),
            member_label=member_label,
            value_status="observed",
            raw_value=raw_match,
            sign_convention="as_printed",
            span_evidence=(row_span,),
        )
