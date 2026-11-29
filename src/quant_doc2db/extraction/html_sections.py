"""Clean HTML Segment Footnote & untagged table extractor for SEC 10-K/10-Q HTML filings.

Prevents multi-MB raw XHTML prompt overflow when calling cloud/local LLMs (`qwen-plus` /
`gpt-4o-mini`), and supports XBRL-tag-stripped ("blind") untagged HTML table extraction for
strict ablation benchmarks (`W5.3`).
"""

from __future__ import annotations

import html
import re
from datetime import date
from uuid import NAMESPACE_URL, UUID, uuid5

from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DimensionalObservation,
    SemanticRole,
    SignConvention,
    TextSpanRef,
)
from quant_doc2db.extraction.grounding import MultiPassTextGrounder

_SAFE_ID_RE = re.compile(r"[^a-z0-9_]+")
_HIDDEN_DIV_RE = re.compile(
    r"<(?:ix:header|head|script|style)\b.*?</(?:ix:header|head|script|style)>|"
    r"<div\b[^>]*display\s*:\s*none[^>]*>.*?</div>|"
    r"<xbrli:(?:context|unit)\b.*?</xbrli:(?:context|unit)>",
    re.DOTALL | re.IGNORECASE,
)
_TABLE_RE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.DOTALL | re.IGNORECASE)
_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_TD_RE = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.DOTALL | re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_NUM_CELL_RE = re.compile(r"^(?:\(\s*)?-?\d{1,3}(?:,\d{3})*(?:\.\d+)?(?:\s*\))?$")
_DEDUCTION_LABEL_RE = re.compile(
    r"(?:less\s*:|intersegment\s+eliminations?|intercompany\s+eliminations?|"
    r"eliminations?\b|corporate\s+(?:and\s+)?unallocated|corporate\s+expenses|"
    r"unallocated\s+corporate|alphabet-level\s+activities|reconciling\s+items|"
    r"减\s*[:：]|分部间抵销|调整和抵销)",
    re.IGNORECASE,
)
_ELIMINATION_ONLY_RE = re.compile(
    r"(?:intersegment\s+eliminations?|intercompany\s+eliminations?|\beliminations?\b|"
    r"减\s*[:：]\s*分部间|分部间抵销|调整和抵销)",
    re.IGNORECASE,
)
_CORP_UNALLOC_RE = re.compile(
    r"(?:corporate|unallocated|alphabet-level|reconciling|hedging|总部|未分配)",
    re.IGNORECASE,
)
_TOTAL_ROW_RE = re.compile(
    r"^(?:total(?:\s+net\s+sales|\s+revenues?|\s+segment\s+revenues?|\s+consolidated(?:\s+revenues?)?)?|"
    r"consolidated(?:\s+revenues?|\s+net\s+sales|\s+total)?|"
    r"net\s+sales|total\s+operating\s+income|合计|总计)$",
    re.IGNORECASE,
)


def _safe_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw.lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"seg_{cleaned}" if cleaned else "seg_item"
    return cleaned[:63]


def _clean_cell_text(raw_html: str) -> str:
    txt = html.unescape(_TAG_RE.sub("", raw_html))
    txt = txt.replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", txt).strip()


def _merge_workiva_row_cells(raw_cells: list[str]) -> list[str]:
    """Merges Workiva-style split `$` and `(` / `)` narrow table cells into clean tokens."""
    non_empty = [c for c in raw_cells if c]
    merged: list[str] = []
    i = 0
    while i < len(non_empty):
        tok = non_empty[i]
        if tok in {"$", "€", "£", "¥"}:
            i += 1
            continue
        if tok == "(" and i + 1 < len(non_empty):
            nxt = non_empty[i + 1]
            if i + 2 < len(non_empty) and non_empty[i + 2] == ")":
                merged.append(f"({nxt})")
                i += 3
                continue
            if nxt.endswith(")"):
                merged.append(f"({nxt}")
                i += 2
                continue
        if (
            tok.startswith("(")
            and not tok.endswith(")")
            and i + 1 < len(non_empty)
            and non_empty[i + 1] == ")"
        ):
            merged.append(f"{tok})")
            i += 2
            continue
        if tok.startswith("$") and len(tok) > 1:
            tok = tok[1:].strip()
        merged.append(tok)
        i += 1
    return merged


class HtmlSegmentSectionExtractor:
    """Extracts XBRL-stripped readable segment schedules & prose from SEC 10-K HTML."""

    @classmethod
    def extract_clean_sections(
        cls,
        xhtml_text: str,
        *,
        max_chars: int = 16000,
        target_year: int | None = None,
    ) -> dict[tuple[int, str], str]:
        # 1. Check explicit `<section id="...">` blocks with readable pipe/prose text
        sec_matches = list(
            re.finditer(
                r'<section\b[^>]*\bid=["\']([^"\']+)["\'][^>]*>(.*?)</section>',
                xhtml_text,
                re.DOTALL | re.IGNORECASE,
            )
        )
        if sec_matches:
            explicit_out: dict[tuple[int, str], str] = {}
            for idx, m in enumerate(sec_matches, 1):
                sec_id = m.group(1).strip()
                pg_m = re.search(r'\bdata-page=["\'](\d+)["\']', m.group(0))
                pg = int(pg_m.group(1)) if pg_m else idx
                inner = m.group(2)
                # If `<section>` contains `<table>`, render tables cleanly; else strip tags
                if "<table" in inner.lower():
                    rendered = cls._render_html_fragment(inner)
                else:
                    rendered = html.unescape(_TAG_RE.sub("", inner)).strip()
                if rendered and ("|" in rendered or len(rendered.splitlines()) >= 2):
                    # Verify it's not just bare unlabelled numbers
                    has_alpha = bool(re.search(r"[A-Za-z\u4e00-\u9fff]{3,}", rendered))
                    if has_alpha:
                        explicit_out[(pg, sec_id)] = rendered[:max_chars]
            if explicit_out:
                return explicit_out

        # 2. General SEC EDGAR HTML 10-K table & context extraction (XBRL-tag-stripped)
        visible_html = _HIDDEN_DIV_RE.sub(" ", xhtml_text)
        scored_blocks: list[tuple[int, int, str]] = []
        for idx, m in enumerate(_TABLE_RE.finditer(visible_html), 1):
            pre_start = max(0, m.start() - 700)
            # Do not start inside a tag: partial attributes could leak XBRL taxonomy
            # or context identifiers into the supposedly untagged model input.
            if visible_html.rfind("<", 0, pre_start) > visible_html.rfind(">", 0, pre_start):
                pre_start = visible_html.find(">", pre_start) + 1
            pre_txt = _clean_cell_text(visible_html[pre_start : m.start()])
            tbl_txt = cls._render_single_table(m.group(1))
            if not tbl_txt:
                continue
            business = re.search(r"(?im)^.*revenues? by business.*$", tbl_txt)
            geography = re.search(r"(?im)^.*revenues? by geography.*$", tbl_txt)
            if business and geography and geography.start() < business.start():
                tbl_txt = tbl_txt[: geography.start()] + tbl_txt[business.start() :]
            combined = f"{pre_txt[-450:]}\n{tbl_txt}".strip() if pre_txt else tbl_txt
            low = combined.lower()
            score = 0
            if "segment" in low or "分部" in low:
                score += 5
            if "operating income" in low or "operating profit" in low:
                score += 3
            if "eliminat" in low or "unallocated" in low or "corporate" in low:
                score += 4
            if "revenue" in low or "sales" in low:
                score += 3
            if "in millions" in low or "in thousands" in low:
                score += 2
            # A complete business reconciliation outranks expense schedules and
            # customer/product disaggregation, even when they repeat the same totals.
            if re.search(r"summary of business segment data|revenues? by business", low):
                score += 10
            if re.search(r"(?im)^income before tax by segment$", tbl_txt):
                score += 10
            if not re.search(r"revenue|sales", low):
                score -= 20
            # Exclude percentage-only mixes and prior-period standalone schedules.
            if "%" in tbl_txt and not re.search(
                r"\d,\d{3}|\b\d{4,}\b", re.sub(r"20\d{2}", "", tbl_txt)
            ):
                score -= 30
            if target_year and re.fullmatch(r"20\d{2}", tbl_txt.splitlines()[0]):
                if tbl_txt.splitlines()[0] != str(target_year):
                    score -= 30
            # A stand-alone annual table headed by one year is independent
            # of adjacent comparative-year schedules.
            first_line = tbl_txt.splitlines()[0]
            if target_year and re.match(r"^Year Ended\b", first_line, re.I):
                years = set(re.findall(r"\b20\d{2}\b", first_line))
                if len(years) == 1 and str(target_year) not in years:
                    continue
            if re.search(
                r"^Year-over-Year Changes|^ExhibitNo\.|^Forward-Looking Statements \|",
                tbl_txt,
                re.I | re.M,
            ):
                continue
            # Preserve both the member schedules and the printed corporate
            # reconciliation when the filing lays them out in adjacent tables.
            if (
                re.search(
                    r"(?im)^(?:reconciliation of (?:segment )?revenue:|"
                    r"revenues?:\nreportable segments \|)",
                    tbl_txt,
                )
                or re.search(r"(?im)^.{1,80}(?:segment|[A-Z]{2,6}):\nRevenues? \|", tbl_txt)
                or re.search(
                    r"(?im)^REVENUE \| Total revenue \| Intersegment revenue \| External revenue",
                    tbl_txt,
                )
            ):
                score = max(score, 35)
            if score >= 5:
                scored_blocks.append((score, idx, combined))

        scored_blocks.sort(key=lambda x: (-x[0], x[1]))
        out: dict[tuple[int, str], str] = {}
        budget = max_chars
        seen: set[str] = set()
        selected_numbers: list[set[str]] = []
        minimum_score = scored_blocks[0][0] - 3 if scored_blocks else 0
        for _score, idx, text_block in scored_blocks:
            if _score < minimum_score:
                continue
            if len(out) >= 3:
                break
            numbers = set(re.findall(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", text_block))
            if numbers and any(
                len(numbers & old) / min(len(numbers), len(old)) > 0.8
                for old in selected_numbers
                if old
            ):
                continue
            selected_numbers.append(numbers)
            fingerprint = re.sub(r"\s+", "", text_block).casefold()
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            if budget <= 0:
                break
            trimmed = text_block[:budget]
            out[(idx, f"sec_segment_table_{idx}")] = trimmed
            budget -= len(trimmed)

        if not out:
            fallback = _clean_cell_text(visible_html)[:max_chars]
            out[(1, "sec_filing_excerpt")] = fallback
        return out

    @classmethod
    def _render_html_fragment(cls, fragment: str) -> str:
        visible = _HIDDEN_DIV_RE.sub(" ", fragment)
        parts: list[str] = []
        last_end = 0
        for m in _TABLE_RE.finditer(visible):
            between = _clean_cell_text(visible[last_end : m.start()])
            if between:
                parts.append(between)
            tbl = cls._render_single_table(m.group(1))
            if tbl:
                parts.append(tbl)
            last_end = m.end()
        tail = _clean_cell_text(visible[last_end:])
        if tail:
            parts.append(tail)
        return "\n".join(parts).strip()

    @classmethod
    def _render_single_table(cls, table_inner_html: str) -> str:
        rows_out: list[str] = []
        for tr_m in _TR_RE.finditer(table_inner_html):
            cells = [_clean_cell_text(td_m.group(1)) for td_m in _TD_RE.finditer(tr_m.group(1))]
            merged = _merge_workiva_row_cells(cells)
            if merged:
                rows_out.append(" | ".join(merged))
        return "\n".join(rows_out)

    @classmethod
    def extract_untagged_table_bundle(
        cls,
        xhtml_text: str,
        *,
        document_version_id: UUID,
        issuer_id: str,
        period_start: date,
        period_end: date,
        currency: str = "USD",
        naive_sign_mode: bool = False,
    ) -> tuple[DimensionalFactBundle, dict[tuple[int, str], str]]:
        """Extracts segment revenue observations strictly from XBRL-stripped HTML tables.

        Used in `W5.3` ablation arms to test extraction on untagged tables:
        - `naive_sign_mode=True` (Arm 2): reads positive printed digits literally as `as_printed`
          even when the row label says `Less: Intersegment eliminations` or `Corporate deductions`!
        - `naive_sign_mode=False` (Arm 3 pre-verifier or deterministic table parser): preserves
          literal tokens so `GeneralizedVerifier` + `VisualCropVerifier` can catch & repair!
        """
        sections = cls.extract_clean_sections(xhtml_text, max_chars=48000)
        detected_unit = "$ in millions"
        for (_pg, _sec), txt in sections.items():
            low = txt.lower()
            if "in thousands" in low:
                detected_unit = "$ in thousands" if currency == "USD" else "人民币千元"
                break
            if "in millions" in low:
                detected_unit = "$ in millions" if currency == "USD" else "人民币百万元"
                break

        observations: list[DimensionalObservation] = []
        used_ids: set[str] = set()
        target_year = str(period_end.year)

        for (pg, sec_id), txt in sorted(sections.items()):
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            # Determine which numeric column corresponds to `target_year` (default 0 = leftmost)
            val_col_idx = 0
            current_metric = "revenue"
            in_subbreakdown = False

            for ln in lines:
                parts = [p.strip() for p in ln.split("|") if p.strip()]
                if not parts:
                    continue
                first_low = parts[0].lower()

                # Detect header row containing fiscal years like `2026 | 2025 | 2024`
                year_cols = [
                    idx for idx, cell in enumerate(parts[1:]) if re.search(r"\b20\d{2}\b", cell)
                ]
                if len(year_cols) >= 1 and not _NUM_CELL_RE.match(parts[0]):
                    for y_i, cell in enumerate(parts[1:]):
                        if target_year in cell:
                            val_col_idx = y_i
                            break
                    continue

                if len(parts) == 1:
                    if any(
                        k in first_low
                        for k in ("operating income", "operating profit", "segment profit")
                    ):
                        current_metric = "operating_profit"
                    elif any(k in first_low for k in ("revenue", "net sales")):
                        current_metric = "revenue"
                    if any(
                        k in first_low
                        for k in (
                            "by product",
                            "products and services",
                            "geographic",
                            "disaggregated",
                        )
                    ):
                        in_subbreakdown = True
                    elif "reportable segment" in first_low or "segment revenue" in first_low:
                        in_subbreakdown = False
                    continue

                if in_subbreakdown or current_metric != "revenue":
                    continue

                label = parts[0]
                num_cells = [c for c in parts[1:] if _NUM_CELL_RE.match(c) or c in {"—", "-", "--"}]
                if not num_cells:
                    continue
                if _TOTAL_ROW_RE.match(label.strip()):
                    continue

                chosen_tok = (
                    num_cells[val_col_idx] if val_col_idx < len(num_cells) else num_cells[0]
                ).strip()
                if chosen_tok in {"—", "-", "--", "0"}:
                    continue

                span = MultiPassTextGrounder.align_verbatim_span(
                    txt,
                    ln,
                    document_version_id=document_version_id,
                    physical_page=pg,
                    section_id=sec_id,
                )
                if span is None:
                    continue

                if _ELIMINATION_ONLY_RE.search(label):
                    role: SemanticRole = "inter_segment_elimination"
                elif _CORP_UNALLOC_RE.search(label):
                    role = "corporate_unallocated"
                else:
                    role = "operating_segment"

                sign_conv: SignConvention = "as_printed"
                sign_spans: tuple[TextSpanRef, ...] = ()
                raw_val = chosen_tok
                if chosen_tok.startswith("(") and chosen_tok.endswith(")"):
                    sign_conv = "parentheses_negative"
                elif (
                    not naive_sign_mode
                    and not chosen_tok.startswith("-")
                    and role in {"inter_segment_elimination", "corporate_unallocated"}
                    and _DEDUCTION_LABEL_RE.search(label)
                ):
                    sign_conv = "elimination_deduction_positive_printed"
                    sign_spans = (span,)

                base_id = _safe_id(f"revenue_{label}")
                item_id = base_id
                seq = 2
                while item_id in used_ids:
                    item_id = _safe_id(f"{base_id[:58]}_{seq}")
                    seq += 1
                used_ids.add(item_id)

                observations.append(
                    DimensionalObservation(
                        item_id=item_id,
                        metric_id="revenue",
                        semantic_role=role,
                        member_key=_safe_id(label),
                        member_label=label,
                        value_status="observed",
                        raw_value=raw_val,
                        sign_convention=sign_conv,
                        span_evidence=(span,),
                        sign_evidence=sign_spans,
                    )
                )

        bundle_id = uuid5(
            NAMESPACE_URL,
            f"quant-doc2db:html-untagged:{document_version_id}:{period_end.isoformat()}:{naive_sign_mode}",
        )
        bundle = DimensionalFactBundle(
            bundle_version_id=bundle_id,
            document_version_id=document_version_id,
            issuer_id=issuer_id,
            domain_type="segment_disclosure",
            scope="consolidated",
            period_kind="duration",
            period_start=period_start,
            period_end=period_end,
            currency=currency,
            raw_unit=detected_unit,
            observations=tuple(observations),
        )
        return bundle, sections


def attach_repair_footnotes(
    xhtml: str, sections: dict[tuple[int, str], str], bundle: DimensionalFactBundle
) -> dict[tuple[int, str], str]:
    """Append only immediately following, numbered notes of the routed native table.

    Extraction offsets and the extraction prompt stay stable. A repeated marker in a
    different table/prose section cannot supply a deduction convention.
    """
    needed = {
        (s.physical_page, s.section_id)
        for o in bundle.observations
        if re.search(r"\([a-z0-9]{1,2}\)\s*$", o.member_label, re.I)
        and o.semantic_role in {"corporate_unallocated", "inter_segment_elimination"}
        for s in o.span_evidence
        if s.section_id == f"sec_segment_table_{s.physical_page}"
    }
    if not needed:
        return sections
    visible = _HIDDEN_DIV_RE.sub(" ", xhtml)
    tables = list(_TABLE_RE.finditer(visible))
    result = dict(sections)
    for page, section in needed:
        if page > len(tables) or (page, section) not in sections:
            continue
        table = tables[page - 1]
        adjacent = visible[
            table.end() : tables[page].start() if page < len(tables) else len(visible)
        ]
        prose = re.sub(r"</(?:p|div|li)>|<br\s*/?>", "\n", adjacent[:4500], flags=re.I)
        lines = [_clean_cell_text(s) for s in prose.splitlines()]
        notes = []
        for line in (s for s in lines if s):
            if not re.match(r"^\(([a-z]|\d{1,2})\)\s*\S", line, re.I):
                break
            notes.append(line)
        if notes:
            result[(page, section)] += "\n" + "\n".join(notes)
    return result
