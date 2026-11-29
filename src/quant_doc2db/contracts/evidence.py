"""Draft localization can be incomplete; a complete evidence set has five nonempty roles."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from quant_doc2db.contracts.common import BBox, Contract, PositiveInt, Text, positive_box

EvidenceRole = Literal[
    "value_cells", "row_label_cells", "column_header_cells", "unit_cells", "scope_cells"
]
EVIDENCE_ROLES: tuple[EvidenceRole, ...] = (
    "value_cells",
    "row_label_cells",
    "column_header_cells",
    "unit_cells",
    "scope_cells",
)


class CellRef(Contract):
    document_version_id: UUID
    physical_page: PositiveInt
    table_id: Text
    cell_id: Text
    bbox: BBox
    raw_text: str

    @model_validator(mode="after")
    def geometry(self) -> Self:
        positive_box(self.bbox)
        return self


class EvidenceRoles(Contract):
    evidence_id: UUID
    document_version_id: UUID
    value_cells: tuple[CellRef, ...]
    row_label_cells: tuple[CellRef, ...]
    column_header_cells: tuple[CellRef, ...]
    unit_cells: tuple[CellRef, ...]
    scope_cells: tuple[CellRef, ...]

    def references(self) -> tuple[CellRef, ...]:
        return tuple(ref for role in EVIDENCE_ROLES for ref in getattr(self, role))

    @model_validator(mode="after")
    def source_binding(self) -> Self:
        for ref in self.references():
            if ref.document_version_id != self.document_version_id:
                raise ValueError("evidence crosses document versions")
        for role in EVIDENCE_ROLES:
            refs = getattr(self, role)
            keys = [(r.physical_page, r.table_id, r.cell_id) for r in refs]
            if len(set(keys)) != len(keys):
                raise ValueError("duplicate evidence reference in role")
        return self


class EvidenceDraft(EvidenceRoles):
    schema_version: Literal["evidence_draft.v1"]


NonemptyRefs = Annotated[tuple[CellRef, ...], Field(min_length=1)]


class EvidenceSet(EvidenceRoles):
    schema_version: Literal["evidence.v1"]
    value_cells: NonemptyRefs
    row_label_cells: NonemptyRefs
    column_header_cells: NonemptyRefs
    unit_cells: NonemptyRefs
    scope_cells: NonemptyRefs
