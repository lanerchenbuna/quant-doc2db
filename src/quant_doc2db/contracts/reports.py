"""Versioned report shapes and internal consistency, not a rule engine or publishing authority."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from quant_doc2db.contracts.common import (
    RULE_IDS,
    CheckState,
    Contract,
    Digest,
    FieldId,
    Issue,
    Money,
    RuleId,
    RuleState,
    Text,
    ValueStatus,
    unique,
)
from quant_doc2db.contracts.evidence import EvidenceRole, EvidenceSet


class NormalizedObservation(Contract):
    value_status: ValueStatus
    raw_value: Text | None
    raw_unit: Text | None
    normalized_value: Money | None
    unit_scale: Money | None
    display_decimals: Annotated[int, Field(ge=0, le=12)] | None
    rounding_mode: Literal["nearest", "truncated", "unspecified", "exact"] | None
    rounding_basis: Text | None
    quantum: Money | None
    rounding_error_bound: Money | None
    evidence: EvidenceSet | None
    missing_reason: Text | None

    @model_validator(mode="after")
    def numeric_state(self) -> Self:
        computed = (
            self.normalized_value,
            self.unit_scale,
            self.display_decimals,
            self.rounding_mode,
            self.quantum,
            self.rounding_error_bound,
        )
        if self.value_status == "observed":
            if (
                any(v is None for v in (*computed, self.raw_value, self.raw_unit, self.evidence))
                or self.missing_reason is not None
            ):
                raise ValueError(
                    "normalized observed value requires full precision, unit and evidence"
                )
            if self.rounding_mode in {"nearest", "exact"} and self.rounding_basis is None:
                raise ValueError("nearest/exact rounding needs a documented basis")
        elif self.missing_reason is None or any(v is not None for v in computed):
            raise ValueError("non-observed value requires reason and null computed amounts")
        if self.unit_scale is not None and self.unit_scale <= 0:
            raise ValueError("unit scale must be positive")
        if self.quantum is not None and self.quantum <= 0:
            raise ValueError("quantum must be positive")
        if self.rounding_error_bound is not None and self.rounding_error_bound < 0:
            raise ValueError("rounding error bound cannot be negative")
        return self


class CandidateBinding(Contract):
    candidate_version_id: UUID
    candidate_sha256: Digest
    document_version_id: UUID


class NormalizationResult(CandidateBinding):
    schema_version: Literal["normalization_result.v1"]
    normalization_version: Text
    alias_version: Text
    fields: Annotated[dict[FieldId, NormalizedObservation], Field(min_length=9, max_length=9)]
    transformation_steps: tuple[Text, ...]
    issues: tuple[Issue, ...]

    @model_validator(mode="after")
    def binding(self) -> Self:
        for field in self.fields.values():
            if field.evidence and field.evidence.document_version_id != self.document_version_id:
                raise ValueError("normalization evidence source mismatch")
        if any(f.value_status != "observed" for f in self.fields.values()) and not self.issues:
            raise ValueError("missing normalized fields require explicit issues")
        return self


class EvidenceCheck(Contract):
    field_id: FieldId | None
    role: EvidenceRole | Literal["context", "reference"]
    evidence_id: UUID | None
    state: CheckState
    reason_code: Text

    @model_validator(mode="after")
    def passed_check(self) -> Self:
        if self.state == "PASS" and self.evidence_id is None:
            raise ValueError("passed evidence check requires a reference")
        return self


class EvidenceReport(CandidateBinding):
    schema_version: Literal["evidence_report.v1"]
    validator_version: Text
    state: CheckState
    checks: Annotated[tuple[EvidenceCheck, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def aggregate(self) -> Self:
        states = {c.state for c in self.checks}
        expected = "FAIL" if "FAIL" in states else "UNKNOWN" if "UNKNOWN" in states else "PASS"
        if self.state != expected:
            raise ValueError("evidence aggregate contradicts its checks")
        return self


class RuleResult(CandidateBinding):
    schema_version: Literal["rule_result.v1"]
    rule_version: Text
    rid: RuleId
    state: RuleState
    dependency_field_ids: Annotated[tuple[FieldId, ...], Field(min_length=1)]
    evidence_ids: tuple[UUID, ...]
    reason_code: Text
    lhs_value: Money | None
    rhs_value: Money | None
    residual: Money | None
    allowed_error: Money | None
    suspects: tuple[FieldId, ...]

    @model_validator(mode="after")
    def evaluated_state(self) -> Self:
        unique(self.dependency_field_ids, "rule dependency")
        unique(self.evidence_ids, "rule evidence")
        unique(self.suspects, "suspect")
        if not set(self.suspects).issubset(self.dependency_field_ids):
            raise ValueError("suspects must be rule dependencies")
        numeric = (self.lhs_value, self.rhs_value, self.residual, self.allowed_error)
        if self.state in {"PASS", "FAIL"}:
            if any(value is None for value in numeric):
                raise ValueError("evaluated rule requires all numeric results")
        elif any(value is not None for value in numeric):
            raise ValueError("unknown/inapplicable rule must not claim evaluated amounts")
        if self.state != "UNKNOWN" and not self.evidence_ids:
            raise ValueError("resolved rule requires evidence, including inapplicability")
        if self.allowed_error is not None and self.allowed_error < 0:
            raise ValueError("allowed error cannot be negative")
        return self


class GateReport(CandidateBinding):
    schema_version: Literal["gate_report.v1"]
    rule_version: Text
    overall_status: Literal["PASS", "NEEDS_REVIEW", "QUARANTINED"]
    scope_state: CheckState
    scope_evidence_ids: tuple[UUID, ...]
    required_fields_state: CheckState
    evidence_report: EvidenceReport
    rule_results: Annotated[tuple[RuleResult, ...], Field(min_length=5, max_length=5)]
    reconciliation_state: Literal["NO_DIFFERENCE", "DIFFERENCE", "PRIOR_UNAVAILABLE"]
    difference_explanation: Text | None
    reconciliation_evidence_ids: tuple[UUID, ...]
    reason_codes: Annotated[tuple[Text, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def coherent_report(self) -> Self:
        if {r.rid for r in self.rule_results} != RULE_IDS:
            raise ValueError("gate requires exactly the five registered rules")
        binding = (self.candidate_version_id, self.candidate_sha256, self.document_version_id)
        for report in (self.evidence_report, *self.rule_results):
            if (
                report.candidate_version_id,
                report.candidate_sha256,
                report.document_version_id,
            ) != binding:
                raise ValueError("report and candidate bindings differ")
        if any(r.rule_version != self.rule_version for r in self.rule_results):
            raise ValueError("mixed rule versions")
        failure = (
            self.scope_state == "FAIL"
            or self.evidence_report.state == "FAIL"
            or any(r.state == "FAIL" for r in self.rule_results)
        )
        if failure and self.overall_status != "QUARANTINED":
            raise ValueError("terminal hard failures require quarantine")
        if self.overall_status == "PASS":
            if (
                self.scope_state != "PASS"
                or not self.scope_evidence_ids
                or self.required_fields_state != "PASS"
                or self.evidence_report.state != "PASS"
                or any(r.state not in {"PASS", "NOT_APPLICABLE"} for r in self.rule_results)
            ):
                raise ValueError("PASS cannot hide missing, unknown or failed prerequisites")
            if self.reconciliation_state == "DIFFERENCE" and not (
                self.difference_explanation and self.reconciliation_evidence_ids
            ):
                raise ValueError("unexplained cross-publication difference cannot pass")
        return self
