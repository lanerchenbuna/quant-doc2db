"""LangExtract-inspired multi-pass union & deterministic verbatim character-offset grounding."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from quant_doc2db.contracts.generalized import (
    FindingCategory,
    FindingDirection,
    GeneralIssue,
    SemanticFinding,
    TextSpanRef,
)

_SAFE_ID_RE = re.compile(r"[^a-z0-9_]+")


def numeric_token_in_text(token: str, text: str) -> bool:
    """Require an entire numeric token, not e.g. '0' inside '10,000'."""
    if not token.strip():
        return False
    return bool(re.search(rf"(?<![\d.,]){re.escape(token)}(?![\d.,])", text))


def linked_deduction_note(label: str, line: str) -> bool:
    """Explicit direction on the same numbered footnote as the printed caption."""
    marker = re.search(r"\(([a-z]|\d{1,2})\)\s*$", label, re.I)
    if (
        not marker
        or not line.startswith(marker[0].strip())
        or re.search(r"\b(?:not|never|no)\b", line, re.I)
    ):
        return False
    caption = label[: marker.start()].strip()
    return bool(
        re.search(
            rf"\b(?:{re.escape(caption)}(?: amounts?)?|(?:these|this|the) (?:figures?|amounts?))"
            r"\s+(?:is|are|must be)\s+(?:deducted|subtracted)\b",
            line,
            re.I,
        )
    )


def _clean_id(text: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", text.lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"claim_{cleaned}" if cleaned else "claim_item"
    return cleaned[:63]


@dataclass(frozen=True)
class CandidateClaimDraft:
    """Unverified raw semantic claim returned by an extraction pass before source grounding."""

    category: FindingCategory
    subject: str
    direction: FindingDirection
    claim_text: str
    quote_hint: str
    physical_page: int
    section_id: str
    referenced_metrics: tuple[str, ...] = ()


@dataclass(frozen=True)
class GroundingOutcome:
    grounded_findings: tuple[SemanticFinding, ...]
    abstained_issues: tuple[GeneralIssue, ...]
    abstained_count: int


class MultiPassTextGrounder:
    """Merges `extraction_passes` union and snaps quotes to exact verbatim `(char_start, char_end)`.

    Any claim whose `quote_hint` cannot be deterministically aligned to an exact substring of
    `source_text` is abstained (`UNGROUNDED_CLAIM_ABSTAINED`) rather than hallucinated.
    """

    @staticmethod
    def align_verbatim_span(
        source_text: str,
        quote_hint: str,
        *,
        document_version_id: UUID,
        physical_page: int,
        section_id: str,
    ) -> TextSpanRef | None:
        cleaned_hint = quote_hint.strip()
        if not cleaned_hint:
            return None

        # 1. Fast exact match
        exact_idx = source_text.find(cleaned_hint)
        if exact_idx >= 0:
            end_idx = exact_idx + len(cleaned_hint)
            return TextSpanRef(
                document_version_id=document_version_id,
                physical_page=physical_page,
                section_id=section_id,
                char_start=exact_idx,
                char_end=end_idx,
                verbatim_quote=source_text[exact_idx:end_idx],
            )

        # 2. Line-wrap / whitespace-normalized regex match that still slices exact verbatim chars
        tokens = [re.escape(tok) for tok in re.split(r"\s+", cleaned_hint) if tok]
        if not tokens:
            return None
        ws_pattern = re.compile(r"\s+".join(tokens))
        m = ws_pattern.search(source_text)
        if m is None and re.search(r"[\u4e00-\u9fff]", cleaned_hint):
            # Chinese PDF line wraps have no lexical spaces in the model quote.
            # Permit whitespace only between CJK characters, preserving original offsets.
            pattern = re.sub(
                r"(?<=[\u4e00-\u9fff，。；])(?=[\u4e00-\u9fff，。；])",
                lambda _: r"\s*",
                re.escape(cleaned_hint),
            )
            matches = list(re.finditer(pattern, source_text))
            m = matches[0] if len(matches) == 1 else None
        if m is None:
            return None
        start, end = m.span()
        return TextSpanRef(
            document_version_id=document_version_id,
            physical_page=physical_page,
            section_id=section_id,
            char_start=start,
            char_end=end,
            verbatim_quote=source_text[start:end],
        )

    @classmethod
    def merge_and_ground_passes(
        cls,
        passes: Sequence[Sequence[CandidateClaimDraft]],
        *,
        section_texts: Mapping[tuple[int, str], str],
        document_version_id: UUID,
    ) -> GroundingOutcome:
        dedup_keys: set[tuple[str, str, str]] = set()
        findings: list[SemanticFinding] = []
        issues: list[GeneralIssue] = []
        used_ids: set[str] = set()
        abstained = 0

        for pass_drafts in passes:
            for draft in pass_drafts:
                norm_subj = re.sub(r"\s+", "", unicodedata.normalize("NFKC", draft.subject)).lower()
                key = (draft.category, norm_subj, draft.direction)
                if key in dedup_keys:
                    continue

                sec_text = section_texts.get((draft.physical_page, draft.section_id))
                if sec_text is None:
                    abstained += 1
                    issues.append(
                        GeneralIssue(
                            code="UNGROUNDED_SECTION_MISSING",
                            reason=f"section ({draft.physical_page}, {draft.section_id}) not found",
                            item_id=None,
                        )
                    )
                    continue

                span = cls.align_verbatim_span(
                    sec_text,
                    draft.quote_hint,
                    document_version_id=document_version_id,
                    physical_page=draft.physical_page,
                    section_id=draft.section_id,
                )
                if span is None:
                    abstained += 1
                    issues.append(
                        GeneralIssue(
                            code="UNGROUNDED_CLAIM_ABSTAINED",
                            reason=f"quote hint could not be aligned verbatim for {draft.subject}",
                            item_id=None,
                        )
                    )
                    continue

                dedup_keys.add(key)
                base_id = _clean_id(f"{draft.category}_{draft.subject}")
                fid = base_id
                idx = 2
                while fid in used_ids:
                    fid = _clean_id(f"{base_id[:58]}_{idx}")
                    idx += 1
                used_ids.add(fid)

                findings.append(
                    SemanticFinding(
                        finding_id=fid,
                        category=draft.category,
                        subject=draft.subject.strip(),
                        direction=draft.direction,
                        claim_text=draft.claim_text.strip(),
                        referenced_metrics=tuple(_clean_id(m) for m in draft.referenced_metrics),
                        grounded_spans=(span,),
                    )
                )

        return GroundingOutcome(
            grounded_findings=tuple(findings),
            abstained_issues=tuple(issues),
            abstained_count=abstained,
        )
