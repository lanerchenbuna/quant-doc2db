"""Fast page-level prefiltering for 200+ page annual reports (keeps IR << 8 MiB limit)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

from quant_doc2db.contracts.common import Issue
from quant_doc2db.parsing.geometry import ValidRotation, normalize_rotation

PREFILTER_VERSION = "page_prefilter.v1"

_BS_SECTION_ANCHOR_RE = re.compile(r"(?:合并资产负债表|合并及公司资产负债表)")
_STOP_STATEMENT_HEADING_RE = re.compile(
    r"(?:^|\n)\s*(?:[一二三四五六七八九十\d]+[、.．]\s*)?"
    r"(?:母公司资产负债表|公司资产负债表|合并利润表|合并及公司利润表|利润表|"
    r"合并现金流量表|合并所有者权益变动表|合并股东权益变动表)"
)
_BS_LINE_ITEMS: tuple[str, ...] = (
    "流动资产",
    "非流动资产",
    "资产总计",
    "资产合计",
    "流动负债",
    "非流动负债",
    "负债合计",
    "负债总计",
    "所有者权益",
    "股东权益",
)
_BS_TOTAL_END_MARKERS: tuple[str, ...] = (
    "负债和所有者权益总计",
    "负债和股东权益总计",
    "负债及股东权益总计",
    "负债和所有者权益（或股东权益）总计",
    "负债和所有者权益(或股东权益)总计",
    "负债及所有者权益总计",
)
_BANK_TEMPLATE_MARKERS: tuple[str, ...] = (
    "吸收存款",
    "发放贷款及垫款",
    "发放贷款和垫款",
    "向中央银行借款",
    "存放中央银行款项",
    "同业及其他金融机构存放款项",
    "存放同业",
    "拆入资金",
    "贵金属",
)
_PRINTED_PAGE_RE = re.compile(r"^(?:-\s*)?(\d{1,4})(?:\s*/\s*\d{1,4})?(?:\s*-)?$")


@dataclass(frozen=True)
class PageInventoryEntry:
    physical_page: int
    printed_page: str | None
    width: float
    height: float
    rotation: ValidRotation


@dataclass(frozen=True)
class PrefilterResult:
    total_pages: int
    selected_pages: tuple[int, ...]
    inventory: tuple[PageInventoryEntry, ...]
    issues: tuple[Issue, ...]


def _extract_printed_page(raw_text: str) -> str | None:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        return None
    candidate = lines[-1]
    m = _PRINTED_PAGE_RE.fullmatch(candidate)
    return m.group(1) if m else None


class PagePrefilter:
    """Selects consolidated balance-sheet pages while retaining full physical page inventory."""

    def __init__(self, *, max_selected_pages: int = 8, min_document_chars: int = 50) -> None:
        if max_selected_pages < 1 or min_document_chars < 1:
            raise ValueError("invalid prefilter thresholds")
        self.max_selected_pages = max_selected_pages
        self.min_document_chars = min_document_chars

    def select(self, pdf_path: Path) -> PrefilterResult:
        pypdf_logger = logging.getLogger("pypdf")
        prev_level = pypdf_logger.level
        pypdf_logger.setLevel(logging.ERROR)
        try:
            reader = PdfReader(pdf_path)
            raw_texts: list[str] = []
            inventory: list[PageInventoryEntry] = []
            for idx, pg in enumerate(reader.pages, start=1):
                txt = pg.extract_text() or ""
                raw_texts.append(txt)
                box = pg.cropbox if pg.cropbox is not None else pg.mediabox
                rot = normalize_rotation(pg.rotation)
                raw_w = float(box.width)
                raw_h = float(box.height)
                vis_w, vis_h = (raw_h, raw_w) if rot in (90, 270) else (raw_w, raw_h)
                inventory.append(
                    PageInventoryEntry(
                        physical_page=idx,
                        printed_page=_extract_printed_page(txt),
                        width=vis_w,
                        height=vis_h,
                        rotation=rot,
                    )
                )
        finally:
            pypdf_logger.setLevel(prev_level)

        compact_texts = [re.sub(r"\s+", "", t) for t in raw_texts]
        total_chars = sum(len(ct) for ct in compact_texts)
        total_pages = len(inventory)

        if total_chars < self.min_document_chars:
            return PrefilterResult(
                total_pages=total_pages,
                selected_pages=(),
                inventory=tuple(inventory),
                issues=(
                    Issue(
                        code="SCANNED_OR_IMAGE_ONLY_PDF",
                        reason="native text layer below minimum threshold; OCR out of MVP scope",
                        field_id=None,
                        evidence_ids=(),
                    ),
                ),
            )

        opening_compact = "".join(compact_texts[: min(5, total_pages)])
        if any(
            kw in opening_compact for kw in ("年度报告摘要", "半年度报告摘要", "季度报告摘要")
        ) and not any("合并资产负债表" in ct for ct in compact_texts):
            return PrefilterResult(
                total_pages=total_pages,
                selected_pages=(),
                inventory=tuple(inventory),
                issues=(
                    Issue(
                        code="SUMMARY_REPORT_OUT_OF_SCOPE",
                        reason="report summary without full consolidated balance sheet",
                        field_id=None,
                        evidence_ids=(),
                    ),
                ),
            )

        has_classified_totals = any(
            "流动资产合计" in ct or "非流动资产合计" in ct for ct in compact_texts
        )
        bank_marker_hits = sum(
            any(marker in ct for ct in compact_texts) for marker in _BANK_TEMPLATE_MARKERS
        )
        if not has_classified_totals and bank_marker_hits >= 3:
            return PrefilterResult(
                total_pages=total_pages,
                selected_pages=(),
                inventory=tuple(inventory),
                issues=(
                    Issue(
                        code="FINANCIAL_INSTITUTION_OUT_OF_SCOPE",
                        reason=(
                            "financial institution balance sheet lacks "
                            "non-financial classified totals"
                        ),
                        field_id=None,
                        evidence_ids=(),
                    ),
                ),
            )

        start_idx: int | None = None
        for idx, ct in enumerate(compact_texts):
            if not _BS_SECTION_ANCHOR_RE.search(ct):
                continue
            # Skip Table-of-Contents pages containing leader dots.
            if "……" in raw_texts[idx] or "....." in raw_texts[idx]:
                continue
            window_text = "".join(compact_texts[idx : min(total_pages, idx + 2)])
            if any(
                kw in window_text for kw in ("流动资产", "货币资金", "资产总计", "单位：", "单位:")
            ):
                start_idx = idx
                break

        if start_idx is None:
            return PrefilterResult(
                total_pages=total_pages,
                selected_pages=(),
                inventory=tuple(inventory),
                issues=(
                    Issue(
                        code="TARGET_STATEMENT_NOT_FOUND",
                        reason="no consolidated balance sheet section detected in native text",
                        field_id=None,
                        evidence_ids=(),
                    ),
                ),
            )

        selected: list[int] = []
        upper = min(total_pages, start_idx + self.max_selected_pages)
        for j in range(start_idx, upper):
            ct = compact_texts[j]
            top_lines = "\n".join(raw_texts[j].splitlines()[:6])
            if (
                j > start_idx
                and _STOP_STATEMENT_HEADING_RE.search(top_lines)
                and not _BS_SECTION_ANCHOR_RE.search(top_lines)
            ):
                break
            item_hits = sum(item in ct for item in _BS_LINE_ITEMS)
            if j == start_idx or item_hits >= 1 or "资产负债表" in ct:
                selected.append(j + 1)
            if any(end_kw in ct for end_kw in _BS_TOTAL_END_MARKERS):
                break

        issues: list[Issue] = []
        if len(selected) < total_pages:
            issues.append(
                Issue(
                    code="PREFILTER_SELECTED_SUBSET",
                    reason=(
                        f"parsed {len(selected)} of {total_pages} physical pages; "
                        "remaining pages retained in inventory with empty tables"
                    ),
                    field_id=None,
                    evidence_ids=(),
                )
            )
        return PrefilterResult(
            total_pages=total_pages,
            selected_pages=tuple(selected),
            inventory=tuple(inventory),
            issues=tuple(issues),
        )
