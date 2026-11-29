"""Generalized v2 contracts for structured anchors, segment schedules, and unstructured grounding.

Preserves frozen v1 balance-sheet contracts intact while unlocking:
- Verbatim character-offset text grounding (`text_span_evidence.v1`) for MD&A, footnotes, and events
- Authoritative XBRL / Inline XBRL / primary-statement truth anchors (`anchor_fact_set.v1`)
- Variable-length dimensional schedules & sign-convention semantics (`fact_bundle.v2`)
- Cross-source anchor reconciliation & sign/grounding verification (`verification_report.v2`)
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from quant_doc2db.contracts.common import (
    BBox,
    CheckState,
    Contract,
    Digest,
    Index,
    Money,
    PositiveInt,
    RuleState,
    Text,
    ValueStatus,
    positive_box,
    unique,
)
from quant_doc2db.contracts.evidence import CellRef

SafeKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
DomainType = Literal[
    "segment_disclosure",
    "footnote_schedule",
    "mda_attribution",
    "accounting_policy_change",
    "financial_statement",
]
PeriodKind = Literal["instant", "duration"]
SemanticRole = Literal[
    "operating_segment",
    "inter_segment_elimination",
    "corporate_unallocated",
    "consolidated_total",
    "line_item",
]
SignConvention = Literal[
    "as_printed",
    "elimination_deduction_positive_printed",
    "parentheses_negative",
    "ambiguous",
]
FindingCategory = Literal[
    "restatement_reason",
    "policy_change",
    "mda_driver",
    "segment_basis_note",
    "contingency",
    "related_party",
]
FindingDirection = Literal[
    "positive",
    "negative",
    "neutral",
    "restatement_up",
    "restatement_down",
    "scope_change",
]


class TextSpanRef(Contract):
    """Exact character-offset grounding into a document page/section for prose & footnotes."""

    document_version_id: UUID
    physical_page: PositiveInt
    section_id: SafeKey
    char_start: Index
    char_end: PositiveInt
    verbatim_quote: Text
    bbox: BBox | None = None

    @model_validator(mode="after")
    def validate_span(self) -> Self:
        if self.char_end <= self.char_start:
            raise ValueError("char_end must be strictly greater than char_start")
        if len(self.verbatim_quote) != (self.char_end - self.char_start):
            raise ValueError("verbatim_quote length must equal char_end - char_start")
        if self.bbox is not None:
            positive_box(self.bbox)
        return self


class GroundedTextEvidence(Contract):
    """Portable evidence container for unstructured text spans (`text_span_evidence.v1`)."""

    schema_version: Literal["text_span_evidence.v1"] = "text_span_evidence.v1"
    evidence_id: UUID
    document_version_id: UUID
    spans: Annotated[tuple[TextSpanRef, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_bindings(self) -> Self:
        if any(s.document_version_id != self.document_version_id for s in self.spans):
            raise ValueError("text span evidence crosses document versions")
        keys = [(s.physical_page, s.section_id, s.char_start, s.char_end) for s in self.spans]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate text span in evidence")
        return self


class AnchorFact(Contract):
    """Single authoritative structured fact (e.g. XBRL Consolidated Revenue or Segment fact)."""

    anchor_id: SafeKey
    metric_id: SafeKey
    taxonomy_concept: Text
    period_kind: PeriodKind
    period_start: date | None
    period_end: date
    dimensions: dict[Text, Text]
    normalized_value: Money
    unit_scale: Money
    decimals_hint: Annotated[int, Field(ge=-12, le=12)] | None = None
    provenance_locator: Text

    @model_validator(mode="after")
    def validate_period_and_scale(self) -> Self:
        if self.period_kind == "instant":
            if self.period_start is not None:
                raise ValueError("instant anchor cannot have period_start")
        else:
            if self.period_start is None or self.period_start > self.period_end:
                raise ValueError("duration anchor requires period_start <= period_end")
        if self.unit_scale <= 0:
            raise ValueError("anchor unit_scale must be positive")
        return self


class StructuredAnchorSet(Contract):
    """Authoritative structured truth anchors for cross-verifying unstructured extractions."""

    schema_version: Literal["anchor_fact_set.v1"] = "anchor_fact_set.v1"
    anchor_set_id: UUID
    document_version_id: UUID
    issuer_id: Text
    source_kind: Literal["sec_ixbrl", "cn_xbrl", "verified_statement"]
    currency: CurrencyCode
    facts: Annotated[tuple[AnchorFact, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_anchor_ids(self) -> Self:
        unique(tuple(f.anchor_id for f in self.facts), "anchor_id")
        return self


class GeneralIssue(Contract):
    code: Text
    reason: Text
    item_id: SafeKey | None = None


class DimensionalObservation(Contract):
    """Raw extracted row/member observation; never carries model-invented normalized_value."""

    item_id: SafeKey
    metric_id: SafeKey
    semantic_role: SemanticRole
    member_key: SafeKey
    member_label: Text
    value_status: ValueStatus
    raw_value: Text | None
    sign_convention: SignConvention
    cell_evidence: tuple[CellRef, ...] = ()
    span_evidence: tuple[TextSpanRef, ...] = ()
    sign_evidence: tuple[TextSpanRef, ...] = ()
    missing_reason: Text | None = None

    @model_validator(mode="after")
    def validate_observation(self) -> Self:
        if self.value_status == "observed":
            if self.raw_value is None or self.missing_reason is not None:
                raise ValueError("observed item requires raw_value and null missing_reason")
            if not self.cell_evidence and not self.span_evidence:
                raise ValueError("observed item requires cell_evidence or span_evidence")
            if (
                self.sign_convention == "elimination_deduction_positive_printed"
                and not self.sign_evidence
                and not self.cell_evidence
            ):
                raise ValueError(
                    "elimination_deduction_positive_printed requires explicit sign or cell evidence"
                )
        elif self.raw_value is not None or self.missing_reason is None:
            raise ValueError("non-observed item requires null raw_value and missing_reason")
        return self


class SemanticFinding(Contract):
    """Grounded non-numeric unstructured claim (MD&A driver, restatement reason, policy change)."""

    finding_id: SafeKey
    category: FindingCategory
    subject: Text
    direction: FindingDirection
    claim_text: Text
    referenced_metrics: tuple[SafeKey, ...] = ()
    grounded_spans: Annotated[tuple[TextSpanRef, ...], Field(min_length=1)]


class DimensionalFactBundle(Contract):
    """Generalized raw candidate bundle supporting segment tables, footnotes, and MD&A findings."""

    schema_version: Literal["fact_bundle.v2"] = "fact_bundle.v2"
    bundle_version_id: UUID
    document_version_id: UUID
    issuer_id: Text
    domain_type: DomainType
    scope: Literal["consolidated", "parent"]
    period_kind: PeriodKind
    period_start: date | None
    period_end: date
    currency: CurrencyCode
    raw_unit: Text | None
    parent_bundle_version_id: UUID | None = None
    observations: tuple[DimensionalObservation, ...] = ()
    semantic_findings: tuple[SemanticFinding, ...] = ()
    issues: tuple[GeneralIssue, ...] = ()

    @model_validator(mode="after")
    def validate_bundle(self) -> Self:
        if not self.observations and not self.semantic_findings:
            raise ValueError("fact_bundle.v2 requires at least one observation or semantic_finding")
        if self.period_kind == "instant":
            if self.period_start is not None:
                raise ValueError("instant bundle cannot specify period_start")
        elif self.period_start is None or self.period_start > self.period_end:
            raise ValueError("duration bundle requires period_start <= period_end")
        if (
            any(obs.value_status == "observed" for obs in self.observations)
            and self.raw_unit is None
        ):
            if not self.issues:
                raise ValueError("bundle with unknown raw_unit must retain explicit issues")
        unique(tuple(o.item_id for o in self.observations), "observation item_id")
        unique(tuple(f.finding_id for f in self.semantic_findings), "semantic finding_id")
        for obs in self.observations:
            if any(c.document_version_id != self.document_version_id for c in obs.cell_evidence):
                raise ValueError("observation cell_evidence crosses document versions")
            if any(
                s.document_version_id != self.document_version_id
                for s in (*obs.span_evidence, *obs.sign_evidence)
            ):
                raise ValueError("observation span_evidence crosses document versions")
        for finding in self.semantic_findings:
            if any(
                s.document_version_id != self.document_version_id for s in finding.grounded_spans
            ):
                raise ValueError("semantic_finding grounded_spans crosses document versions")
        return self


class NormalizedItemRecord(Contract):
    item_id: SafeKey
    metric_id: SafeKey
    semantic_role: SemanticRole
    member_key: SafeKey
    value_status: ValueStatus
    raw_value: Text | None
    sign_convention: SignConvention
    sign_multiplier: Literal[-1, 1] | None
    normalized_value: Money | None
    unit_scale: Money | None
    display_decimals: Annotated[int, Field(ge=0, le=12)] | None
    quantum: Money | None
    rounding_error_bound: Money | None
    steps: tuple[Text, ...]
    missing_reason: Text | None = None


class GroundingCheck(Contract):
    target_id: SafeKey
    target_kind: Literal["observation", "semantic_finding"]
    state: CheckState
    reason_code: Text


class GeneralizedRuleCheck(Contract):
    rid: SafeKey
    state: RuleState
    metric_id: SafeKey
    lhs_value: Money | None
    rhs_value: Money | None
    residual: Money | None
    allowed_error: Money | None
    suspect_item_ids: tuple[SafeKey, ...]
    reason_code: Text


class GeneralizedVerificationReport(Contract):
    """Deterministic verification report covering grounding, sign semantics, and anchor checks."""

    schema_version: Literal["verification_report.v2"] = "verification_report.v2"
    bundle_version_id: UUID
    bundle_sha256: Digest
    document_version_id: UUID
    anchor_set_id: UUID | None
    anchor_set_sha256: Digest | None
    ruleset_id: Text
    rule_version: Text
    ruleset_sha256: Digest
    overall_status: Literal["PASS", "NEEDS_REVIEW", "QUARANTINED"]
    grounding_state: CheckState
    normalized_items: tuple[NormalizedItemRecord, ...]
    grounding_checks: Annotated[tuple[GroundingCheck, ...], Field(min_length=1)]
    rule_checks: tuple[GeneralizedRuleCheck, ...]
    reason_codes: Annotated[tuple[Text, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_coherence(self) -> Self:
        has_fail = self.grounding_state == "FAIL" or any(
            r.state == "FAIL" for r in self.rule_checks
        )
        if has_fail and self.overall_status != "QUARANTINED":
            raise ValueError("hard grounding or rule failure must be QUARANTINED")
        if self.overall_status == "PASS":
            if self.grounding_state != "PASS" or any(
                r.state not in {"PASS", "NOT_APPLICABLE"} for r in self.rule_checks
            ):
                raise ValueError("PASS report cannot conceal failed or unknown checks")
        return self
