"""Evidence-bound proposals, without candidate mutation or publication authority."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from quant_doc2db.contracts.candidate import ContextKey, StatementContext
from quant_doc2db.contracts.common import Contract, Digest, FieldId, PositiveInt, Text, unique
from quant_doc2db.contracts.evidence import EvidenceSet, NonemptyRefs


class FieldPatch(Contract):
    field_id: FieldId
    old_raw_value: Text | None
    new_raw_value: Text
    evidence: EvidenceSet
    reason: Text

    @model_validator(mode="after")
    def source_token(self) -> Self:
        if self.old_raw_value == self.new_raw_value:
            raise ValueError("field patch makes no change")
        if not any(ref.raw_text == self.new_raw_value for ref in self.evidence.value_cells):
            raise ValueError("new token must be present verbatim in value evidence")
        return self


class ContextPatch(Contract):
    old_context: StatementContext
    new_context: StatementContext
    evidence: dict[ContextKey, NonemptyRefs]
    rebound_fields: Annotated[dict[FieldId, EvidenceSet], Field(min_length=9, max_length=9)]
    reason: Text

    def changed_keys(self) -> set[str]:
        old, new = self.old_context.model_dump(), self.new_context.model_dump()
        return {key for key in old if old[key] != new[key]}

    @model_validator(mode="after")
    def context_rebinding(self) -> Self:
        changed = self.changed_keys()
        if not changed or set(self.evidence) != changed:
            raise ValueError(
                "context change needs exact changed-key evidence and whole-column rebinding"
            )
        return self


class PatchProducer(Contract):
    mode: Literal["model", "human", "manual_fixture"]
    model_name: Text | None
    model_revision: Text | None
    prompt_sha256: Digest | None
    actor_id: Text | None

    @model_validator(mode="after")
    def provenance(self) -> Self:
        model_fields = (self.model_name, self.model_revision, self.prompt_sha256)
        if self.mode == "model":
            if any(v is None for v in model_fields) or self.actor_id is not None:
                raise ValueError("model patch requires model/prompt version, without human actor")
        elif any(v is not None for v in model_fields):
            raise ValueError("non-model patches cannot claim model execution")
        if self.mode == "human" and self.actor_id is None:
            raise ValueError("human patch requires actor metadata")
        if self.mode == "manual_fixture" and self.actor_id is not None:
            raise ValueError("synthetic fixture cannot claim a human actor")
        return self


class PatchProposal(Contract):
    schema_version: Literal["patch_proposal.v1"]
    document_version_id: UUID
    parent_candidate_id: UUID
    parent_candidate_sha256: Digest
    repair_attempt: PositiveInt
    authorized_fields: tuple[FieldId, ...]
    authorized_context_keys: tuple[ContextKey, ...]
    field_changes: tuple[FieldPatch, ...]
    context_change: ContextPatch | None
    reason: Text
    producer: PatchProducer

    @model_validator(mode="after")
    def authorization(self) -> Self:
        unique(self.authorized_fields, "authorized field")
        unique(self.authorized_context_keys, "authorized context key")
        unique(tuple(p.field_id for p in self.field_changes), "patched field")
        if not self.field_changes and self.context_change is None:
            raise ValueError("empty patch")
        if not {p.field_id for p in self.field_changes}.issubset(self.authorized_fields):
            raise ValueError("field patch exceeds declared authorization")
        evidence = [p.evidence for p in self.field_changes]
        if self.context_change:
            if not self.context_change.changed_keys().issubset(self.authorized_context_keys):
                raise ValueError("context patch exceeds declared authorization")
            evidence.extend(self.context_change.rebound_fields.values())
            if any(
                ref.document_version_id != self.document_version_id
                for refs in self.context_change.evidence.values()
                for ref in refs
            ):
                raise ValueError("context patch references another source")
        if any(e.document_version_id != self.document_version_id for e in evidence):
            raise ValueError("patch evidence references another source")
        return self
