"""Deterministic Consolidated Income Statement anchor extractor for Chinese A-share PDFs.

Extracts authoritative `consolidated_revenue` (`一、营业总收入` / `一、营业收入` / `营业收入`) from
primary Consolidated Income Statements (`合并利润表` / `合并及公司利润表`, strictly excluding
standalone Parent Income Statements `母公司利润表` and TOC pages) with zero LLM calls.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import pdfplumber

from quant_doc2db.anchoring.ixbrl import AnchorParseError, _safe_key, _trim_dec
from quant_doc2db.contracts.generalized import AnchorFact, StructuredAnchorSet
from quant_doc2db.validation.compiler import ARITHMETIC_CONTEXT

_TOC_RE = re.compile(r"(?:……|\.{5,})")
_INCOME_HEADING_LINE_RE = re.compile(
    r"^(?:[123456789一二三四五六七八九十][、.．])?"
    r"(?:\d{4}年(?:半年度|年度|度|第一季度|第三季度)?)?"
    r"合并(?:及公司)?利润表$"
)
_PARENT_INCOME_ONLY_RE = re.compile(
    r"^(?:[123456789一二三四五六七八九十][、.．])?"
    r"(?:\d{4}年(?:半年度|年度|度)?)?母公司利润表$"
)
_REV_LINE_RE = re.compile(r"^(?:[一1][、.．]\s*)?(?:营业总收入|营业收入)(?:\s|$)")
_AMOUNT_TOKEN_RE = re.compile(r"\(?-?\d{1,3}(?:,\d{3})+(?:\.\d+)?\)?|\(?-?\d{5,}(?:\.\d+)?\)?")
_UNIT_PATTERNS: tuple[tuple[re.Pattern[str], str, Decimal], ...] = (
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?亿元|人民币亿元)"),
        "人民币亿元",
        Decimal("100000000"),
    ),
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?百万元|人民币百万元)"),
        "人民币百万元",
        Decimal("1000000"),
    ),
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?万元|人民币万元)"),
        "人民币万元",
        Decimal("10000"),
    ),
    (
        re.compile(r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?千元|人民币千元)"),
        "人民币千元",
        Decimal("1000"),
    ),
    (
        re.compile(
            r"(?:(?:金额|货币)?单位(?:\s*为)?\s*[:：]?\s*(?:人民币)?元|"
            r"(?<![千万亿])人民币元)(?!/股)"
        ),
        "人民币元",
        Decimal("1"),
    ),
)


def _infer_period_start(period_end: date) -> date:
    return date(period_end.year, 1, 1)


def _detect_unit_scale(text: str) -> Decimal | None:
    compact = re.sub(r"\s+", "", text)
    for pat, _name, scale in _UNIT_PATTERNS:
        if pat.search(compact):
            return scale
    return None


class PdfIncomeAnchorExtractor:
    """Extracts `consolidated_revenue` truth anchors from native A-share PDF Income Statements."""

    @classmethod
    def extract_from_pdf(
        cls,
        pdf_path: Path,
        *,
        document_version_id: UUID,
        issuer_id: str,
        period_end: date,
        currency: str = "CNY",
    ) -> StructuredAnchorSet:
        if not pdf_path.is_file():
            raise AnchorParseError("PDF_FILE_NOT_FOUND")

        pdfminer_logger = logging.getLogger("pdfminer")
        prev_lvl = pdfminer_logger.level
        pdfminer_logger.setLevel(logging.ERROR)
        try:
            with pdfplumber.open(pdf_path) as pdf:
                heading_page_idx: int | None = None
                recent_unit_scale: Decimal | None = None

                for idx, page in enumerate(pdf.pages, 1):
                    txt = page.extract_text() or ""
                    compact = re.sub(r"\s+", "", txt)
                    if _TOC_RE.search(compact):
                        continue
                    pg_scale = _detect_unit_scale(txt)
                    if pg_scale is not None:
                        recent_unit_scale = pg_scale

                    if "合并利润表" not in compact and "合并及公司利润表" not in compact:
                        continue
                    lines = [re.sub(r"\s+", "", ln) for ln in txt.splitlines() if ln.strip()]
                    if any(_INCOME_HEADING_LINE_RE.match(cl) for cl in lines):
                        heading_page_idx = idx
                        break

                if heading_page_idx is None:
                    raise AnchorParseError("PDF_CONSOLIDATED_INCOME_STATEMENT_NOT_FOUND")

                candidate_pages: list[tuple[int, str]] = []
                for pno in range(heading_page_idx, min(len(pdf.pages), heading_page_idx + 2) + 1):
                    candidate_pages.append((pno, pdf.pages[pno - 1].extract_text() or ""))

                # Resolve unit scale from the income statement page or nearby statement pages
                unit_scale: Decimal | None = None
                nearby_pages = [
                    heading_page_idx,
                    min(len(pdf.pages), heading_page_idx + 1),
                    *(max(1, heading_page_idx - d) for d in range(1, 6)),
                ]
                for pno in nearby_pages:
                    u_cand = _detect_unit_scale(pdf.pages[pno - 1].extract_text() or "")
                    if u_cand is not None:
                        unit_scale = u_cand
                        break
                if unit_scale is None:
                    unit_scale = recent_unit_scale or Decimal("1")

                # Scan lines after `合并利润表` (and before any standalone `母公司利润表`)
                rev_token: str | None = None
                rev_page: int | None = None
                in_cons_income = False
                for pno, txt in candidate_pages:
                    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
                    for ln in lines:
                        comp_ln = re.sub(r"\s+", "", ln)
                        if _INCOME_HEADING_LINE_RE.match(comp_ln):
                            in_cons_income = True
                            continue
                        if _PARENT_INCOME_ONLY_RE.match(comp_ln):
                            in_cons_income = False
                            break
                        if not in_cons_income:
                            continue
                        if _REV_LINE_RE.search(ln):
                            tokens = _AMOUNT_TOKEN_RE.findall(ln)
                            if tokens:
                                rev_token = tokens[0]
                                rev_page = pno
                                break
                    if rev_token is not None and rev_page is not None:
                        break

                if rev_token is None or rev_page is None:
                    raise AnchorParseError("PDF_OPERATING_REVENUE_LINE_NOT_FOUND")
                profits: dict[str, tuple[str, int]] = {}
                in_cons_income = False
                for pno, txt in candidate_pages:
                    for line in txt.splitlines():
                        comp = re.sub(r"\s+", "", line)
                        if _INCOME_HEADING_LINE_RE.match(comp):
                            in_cons_income = True
                        if _PARENT_INCOME_ONLY_RE.match(comp):
                            in_cons_income = False
                            break
                        if not in_cons_income:
                            continue
                        for caption, key in (
                            ("营业利润", "consolidated_operating_income"),
                            ("利润总额", "consolidated_profit_before_tax"),
                            ("净利润", "consolidated_net_profit"),
                        ):
                            if re.match(r"^(?:[一二三四五六七八九十\d]+[、.．])?" + caption, comp):
                                tokens = _AMOUNT_TOKEN_RE.findall(
                                    line.replace("－", "-").replace("−", "-")
                                )
                                if tokens:
                                    profits.setdefault(key, (tokens[0], pno))
        finally:
            pdfminer_logger.setLevel(prev_lvl)

        cleaned = rev_token.strip()
        is_neg = cleaned.startswith("(") and cleaned.endswith(")")
        if is_neg:
            cleaned = "-" + cleaned[1:-1]
        cleaned = cleaned.replace(",", "")
        dec_places = len(cleaned.split(".")[1]) if "." in cleaned else 0
        # decimals_hint in AnchorFact: quantum = 10^(-decimals_hint).
        # With `d` decimals at `unit_scale = 10^k`, 1 ULP = 10^(k - d) => decimals_hint = d - k.
        scale_exp = int(round(math.log10(float(unit_scale)))) if unit_scale > 0 else 0
        decimals_hint = dec_places - scale_exp

        with localcontext(ARITHMETIC_CONTEXT):
            norm_val = _trim_dec(Decimal(cleaned) * unit_scale)

        p_start = _infer_period_start(period_end)
        fact = AnchorFact(
            anchor_id=_safe_key(f"consolidated_revenue_{period_end.isoformat()}"),
            metric_id="consolidated_revenue",
            taxonomy_concept="cas:operating_revenue",
            period_kind="duration",
            period_start=p_start,
            period_end=period_end,
            dimensions={},
            normalized_value=norm_val,
            unit_scale=unit_scale,
            decimals_hint=decimals_hint,
            provenance_locator=f"pdf://page={rev_page}#consolidated_income_statement",
        )
        facts = [fact]
        for key, (token, page_no) in profits.items():
            raw = token.replace(",", "")
            if raw.startswith("(") and raw.endswith(")"):
                raw = "-" + raw[1:-1]
            with localcontext(ARITHMETIC_CONTEXT):
                value = _trim_dec(Decimal(raw) * unit_scale)
            decimals = len(raw.split(".")[1]) if "." in raw else 0
            facts.append(
                fact.model_copy(
                    update={
                        "anchor_id": _safe_key(f"{key}_{period_end.isoformat()}"),
                        "metric_id": key,
                        "taxonomy_concept": "cas:" + key.removeprefix("consolidated_"),
                        "normalized_value": value,
                        "decimals_hint": decimals - scale_exp,
                        "provenance_locator": f"pdf://page={page_no}#consolidated_income_statement/{key}",
                    }
                )
            )
        return StructuredAnchorSet(
            anchor_set_id=uuid5(
                NAMESPACE_URL,
                f"quant-doc2db:pdf-income-anchor:{document_version_id}:{period_end.isoformat()}",
            ),
            document_version_id=document_version_id,
            issuer_id=issuer_id,
            source_kind="verified_statement",
            currency=currency,
            facts=tuple(facts),
        )
