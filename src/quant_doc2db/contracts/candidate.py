"""Raw candidates preserve uncertainty and tokens; they cannot carry normalized amounts."""

from datetime import date
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from quant_doc2db.contracts.common import Contract, Digest, FieldId, Index, Issue, Text, ValueStatus
from quant_doc2db.contracts.evidence import CellRef, EvidenceDraft, NonemptyRefs

ContextKey = Literal[
    "industry_profile",
    "statement_type",
    "scope",
    "period_kind",
    "currency",
    "presentation",
    "equity_breakdown",
    "as_of_date",
    "raw_unit",
]


class StatementContext(Contract):
    industry_profile: Literal["non_financial", "financial"] | None
    statement_type: Literal["balance_sheet"] | None
    scope: Literal["consolidated", "parent"] | None
    period_kind: Literal["instant", "duration"] | None
    currency: Literal["CNY"] | None
    presentation: Literal["classified", "liquidity_order"] | None
    equity_breakdown: Literal["present", "absent"] | None
    as_of_date: date | None
    raw_unit: Text | None


class ColumnSelection(Contract):
    table_id: Text
    column_index: Index
    raw_column_header: Text | None
    role: Literal["current", "comparative"] | None
    basis: Literal["as_reported", "adjusted"] | None
    selection_reason: Text
    evidence: NonemptyRefs


class RawObservation(Contract):
    value_status: ValueStatus
    raw_value: Text | None
    missing_reason: Text | None
    evidence: EvidenceDraft

    @model_validator(mode="after")
    def state(self) -> Self:
        if self.value_status == "observed":
            if self.raw_value is None or self.missing_reason is not None:
                raise ValueError("observed raw field requires token and no missing reason")
        elif self.missing_reason is None:
            raise ValueError("non-observed field requires a missing reason")
        return self


class RawCandidate(Contract):
    schema_version: Literal["raw_candidate.v1"]
    candidate_version_id: UUID
    document_version_id: UUID
    ir_sha256: Digest
    issuer_id: UUID | None
    parent_candidate_id: UUID | None
    parent_candidate_sha256: Digest | None
    processing_mode: Literal["manual_fixture", "pdf"]
    context: StatementContext
    context_evidence: dict[ContextKey, NonemptyRefs]
    column: ColumnSelection
    fields: Annotated[dict[FieldId, RawObservation], Field(min_length=9, max_length=9)]
    issues: tuple[Issue, ...]

    def references(self) -> tuple[CellRef, ...]:
        return (
            self.column.evidence
            + tuple(ref for refs in self.context_evidence.values() for ref in refs)
            + tuple(ref for value in self.fields.values() for ref in value.evidence.references())
        )

    @model_validator(mode="after")
    def bindings(self) -> Self:
        if (self.parent_candidate_id is None) != (self.parent_candidate_sha256 is None):
            raise ValueError("parent candidate identity/hash must be supplied together")
        if self.parent_candidate_id == self.candidate_version_id:
            raise ValueError("candidate cannot parent itself")
        unresolved = self.issuer_id is None or any(
            value is None for value in self.context.model_dump().values()
        )
        unresolved |= (
            self.column.role is None
            or self.column.basis is None
            or self.column.raw_column_header is None
        )
        for key, value in self.context.model_dump().items():
            if value is not None and key not in self.context_evidence:
                raise ValueError("known context requires evidence; no implicit defaults")
        for field in self.fields.values():
            if field.evidence.document_version_id != self.document_version_id:
                raise ValueError("field evidence source mismatch")
            unresolved |= field.value_status != "observed" or any(
                not getattr(field.evidence, role)
                for role in (
                    "value_cells",
                    "row_label_cells",
                    "column_header_cells",
                    "unit_cells",
                    "scope_cells",
                )
            )
        if unresolved and not self.issues:
            raise ValueError("unresolved candidate must retain explicit issues")
        if any(ref.document_version_id != self.document_version_id for ref in self.references()):
            raise ValueError("candidate references another source version")
        return self
