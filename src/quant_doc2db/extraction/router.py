"""High-recall section & page router for unstructured financial disclosures (GLiNER2-ready)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from quant_doc2db.contracts.generalized import DomainType

_TOC_DOTS_RE = re.compile(r"(?:……|\.{5,})")

_SECTION_PATTERNS: tuple[tuple[DomainType, str, re.Pattern[str]], ...] = (
    (
        "segment_disclosure",
        "note_segments",
        re.compile(
            r"(?:segment\s+(?:reporting|information|revenue)|"
            r"operating\s+segments|分部报告|分部信息|经营分部|主营业务分(?:行业|产品|地区))",
            re.IGNORECASE,
        ),
    ),
    (
        "accounting_policy_change",
        "note_policy_restatement",
        re.compile(
            r"(?:accounting\s+polic(?:y|ies)|restatement|retrospective\s+adjustment|"
            r"重要会计政策及会计估计变更|重大会计差错更正|追溯调整|重述说明)",
            re.IGNORECASE,
        ),
    ),
    (
        "mda_attribution",
        "mda_discussion",
        re.compile(
            r"(?:management['’]?s\s+discussion\s+and\s+analysis|results\s+of\s+operations|"
            r"管理层讨论与分析|经营情况讨论与分析|核心竞争力分析)",
            re.IGNORECASE,
        ),
    ),
    (
        "footnote_schedule",
        "footnote_contingencies_related",
        re.compile(
            r"(?:commitments\s+and\s+contingencies|related\s+party\s+transactions|"
            r"或有事项|承诺事项|关联方及关联交易|重大担保|重大诉讼)",
            re.IGNORECASE,
        ),
    ),
)


class ZeroShotSectionEncoder(Protocol):
    """Pluggable local CPU encoder interface (e.g. GLiNER2 text/span classifier)."""

    def classify(self, text: str) -> Sequence[tuple[DomainType, float]]: ...


@dataclass(frozen=True)
class RoutedSection:
    physical_page: int
    section_id: str
    domain_type: DomainType
    matched_by: str


@dataclass(frozen=True)
class SectionRoutingReport:
    total_pages: int
    routed_sections: tuple[RoutedSection, ...]
    skipped_toc_pages: tuple[int, ...]


class SectionRouter:
    """High-recall union router combining structural rules with optional GLiNER2 encoder."""

    def __init__(
        self,
        *,
        encoder: ZeroShotSectionEncoder | None = None,
        encoder_threshold: float = 0.65,
    ) -> None:
        self._encoder = encoder
        self._threshold = encoder_threshold

    def route_pages(self, page_texts: Mapping[int, str]) -> SectionRoutingReport:
        routed: list[RoutedSection] = []
        skipped_toc: list[int] = []
        seen: set[tuple[int, DomainType]] = set()

        for page_no in sorted(page_texts):
            txt = page_texts[page_no]
            if _TOC_DOTS_RE.search(txt):
                skipped_toc.append(page_no)
                continue

            for domain, sec_prefix, pattern in _SECTION_PATTERNS:
                if pattern.search(txt) and (page_no, domain) not in seen:
                    seen.add((page_no, domain))
                    routed.append(
                        RoutedSection(
                            physical_page=page_no,
                            section_id=f"{sec_prefix}_p{page_no}",
                            domain_type=domain,
                            matched_by="structural_anchor",
                        )
                    )

            if self._encoder is not None:
                for domain, score in self._encoder.classify(txt):
                    if score >= self._threshold and (page_no, domain) not in seen:
                        seen.add((page_no, domain))
                        routed.append(
                            RoutedSection(
                                physical_page=page_no,
                                section_id=f"encoder_{domain}_p{page_no}",
                                domain_type=domain,
                                matched_by="local_encoder",
                            )
                        )

        return SectionRoutingReport(
            total_pages=len(page_texts),
            routed_sections=tuple(routed),
            skipped_toc_pages=tuple(skipped_toc),
        )
