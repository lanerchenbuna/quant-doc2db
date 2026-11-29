"""Parser-neutral cell grid and reversible geometry, without interpreting financial meaning."""

import math
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from quant_doc2db.contracts.common import (
    Affine,
    BBox,
    Contract,
    Digest,
    Index,
    Issue,
    NativeBBox,
    PositiveInt,
    Text,
    positive_box,
    unique,
)
from quant_doc2db.contracts.evidence import CellRef, EvidenceDraft, EvidenceSet


class IRCell(Contract):
    cell_id: Text
    row_index: Index
    column_index: Index
    row_span: PositiveInt
    column_span: PositiveInt
    raw_text: str
    bbox: BBox
    native_bbox: NativeBBox
    transform: Affine

    @model_validator(mode="after")
    def reversible_geometry(self) -> Self:
        positive_box(self.bbox)
        positive_box(self.native_bbox)
        a, b, c, d, e, f = self.transform
        determinant = a * d - b * c
        if not math.isfinite(determinant) or determinant == 0:
            raise ValueError("singular native-to-normalized affine transform")
        x0, y0, x1, y1 = self.native_bbox
        points = [(a * x + c * y + e, b * x + d * y + f) for x in (x0, x1) for y in (y0, y1)]
        if not all(math.isfinite(value) for point in points for value in point):
            raise ValueError("affine projection overflow")
        projected = (
            min(p[0] for p in points),
            min(p[1] for p in points),
            max(p[0] for p in points),
            max(p[1] for p in points),
        )
        if any(
            abs(actual - expected) > 1e-8
            for actual, expected in zip(projected, self.bbox, strict=True)
        ):
            raise ValueError("native bbox/transform does not project to normalized bbox")
        return self


class HeaderNode(Contract):
    axis: Literal["row", "column"]
    start_index: Index
    span: PositiveInt
    cell_ids: Annotated[tuple[Text, ...], Field(min_length=1)]
    children: tuple["HeaderNode", ...]


class IRTable(Contract):
    table_id: Text
    kind: Literal["statement", "context"]
    title: str | None
    continuation_of: Text | None
    row_count: PositiveInt
    column_count: PositiveInt
    header_tree: tuple[HeaderNode, ...]
    unit_evidence_ids: tuple[UUID, ...]
    scope_evidence_ids: tuple[UUID, ...]
    cells: Annotated[tuple[IRCell, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def cell_grid(self) -> Self:
        unique(tuple(c.cell_id for c in self.cells), "cell id")
        cell_ids = {c.cell_id for c in self.cells}
        active: list[IRCell] = []
        for cell in sorted(self.cells, key=lambda c: c.row_index):
            if (
                cell.row_index + cell.row_span > self.row_count
                or cell.column_index + cell.column_span > self.column_count
            ):
                raise ValueError("cell span exceeds table grid")
            active = [
                other for other in active if other.row_index + other.row_span > cell.row_index
            ]
            if any(
                cell.column_index < other.column_index + other.column_span
                and other.column_index < cell.column_index + cell.column_span
                for other in active
            ):
                raise ValueError("overlapping cell spans")
            active.append(cell)

        def check_header(node: HeaderNode, parent: HeaderNode | None = None) -> None:
            limit = self.row_count if node.axis == "row" else self.column_count
            if node.start_index + node.span > limit or not set(node.cell_ids).issubset(cell_ids):
                raise ValueError("invalid header grid/cell reference")
            if parent and (
                node.axis != parent.axis
                or node.start_index < parent.start_index
                or node.start_index + node.span > parent.start_index + parent.span
            ):
                raise ValueError("child header lies outside parent range")
            for child in node.children:
                check_header(child, node)

        for node in self.header_tree:
            check_header(node)
        return self


class IRPage(Contract):
    physical_page: PositiveInt
    printed_page: str | None
    width: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    height: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    rotation: Literal[0, 90, 180, 270]
    tables: tuple[IRTable, ...]


class DocumentIR(Contract):
    schema_version: Literal["document_ir.v1"]
    document_version_id: UUID
    source_bytes_sha256: Digest
    parser_name: Text
    parser_revision: Text
    parse_config_hash: Digest
    pages: Annotated[tuple[IRPage, ...], Field(min_length=1)]
    evidence_sets: tuple[
        Annotated[EvidenceDraft | EvidenceSet, Field(discriminator="schema_version")], ...
    ]
    issues: tuple[Issue, ...]

    def cell_index(self) -> dict[tuple[int, str, str], IRCell]:
        return {
            (page.physical_page, table.table_id, cell.cell_id): cell
            for page in self.pages
            for table in page.tables
            for cell in table.cells
        }

    def resolve_indexed(self, ref: CellRef, index: dict[tuple[int, str, str], IRCell]) -> IRCell:
        if ref.document_version_id != self.document_version_id:
            raise ValueError("cell reference belongs to another source version")
        cell = index.get((ref.physical_page, ref.table_id, ref.cell_id))
        if cell is None:
            raise ValueError("cell reference does not exist in IR")
        if cell.bbox != ref.bbox or cell.raw_text != ref.raw_text:
            raise ValueError("cell reference text/coordinates differ from IR")
        return cell

    def resolve(self, ref: CellRef) -> IRCell:
        if ref.document_version_id != self.document_version_id:
            raise ValueError("cell reference belongs to another source version")
        if 1 <= ref.physical_page <= len(self.pages):
            candidate_page = self.pages[ref.physical_page - 1]
            pages = (
                (candidate_page,)
                if candidate_page.physical_page == ref.physical_page
                else self.pages
            )
        else:
            pages = self.pages
        for page in pages:
            if page.physical_page == ref.physical_page:
                for table in page.tables:
                    if table.table_id == ref.table_id:
                        for cell in table.cells:
                            if cell.cell_id == ref.cell_id:
                                if cell.bbox != ref.bbox or cell.raw_text != ref.raw_text:
                                    raise ValueError(
                                        "cell reference text/coordinates differ from IR"
                                    )
                                return cell
        raise ValueError("cell reference does not exist in IR")

    @model_validator(mode="after")
    def graph(self) -> Self:
        if tuple(p.physical_page for p in self.pages) != tuple(range(1, len(self.pages) + 1)):
            raise ValueError("IR must retain all physical pages in order")
        tables = [(page.physical_page, table) for page in self.pages for table in page.tables]
        unique(tuple(table.table_id for _, table in tables), "table id")
        unique(tuple(e.evidence_id for e in self.evidence_sets), "evidence id")
        evidence_by_id = {e.evidence_id: e for e in self.evidence_sets}
        earlier: dict[str, tuple[int, int]] = {}
        for page_no, table in tables:
            if table.continuation_of is not None:
                prior = earlier.get(table.continuation_of)
                if prior is None or prior[0] >= page_no or prior[1] != table.column_count:
                    raise ValueError(
                        "continuation must reference an earlier page with matching columns"
                    )
            earlier[table.table_id] = (page_no, table.column_count)
            for ids, role in (
                (table.unit_evidence_ids, "unit_cells"),
                (table.scope_evidence_ids, "scope_cells"),
            ):
                unique(ids, role)
                if any(
                    i not in evidence_by_id or not getattr(evidence_by_id[i], role) for i in ids
                ):
                    raise ValueError("unresolved table context evidence")
        if self.evidence_sets:
            index = self.cell_index()
            for evidence in self.evidence_sets:
                if evidence.document_version_id != self.document_version_id:
                    raise ValueError("IR evidence has wrong source version")
                for ref in evidence.references():
                    self.resolve_indexed(ref, index)
        return self
