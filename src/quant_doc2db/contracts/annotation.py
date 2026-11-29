"""W0.2 human labeling records, separate from production extraction contracts."""

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

FIELDS = frozenset(
    {
        "total_assets",
        "total_liabilities",
        "total_equity",
        "current_assets",
        "non_current_assets",
        "current_liabilities",
        "non_current_liabilities",
        "equity_attr_parent",
        "minority_interest",
    }
)
ROLES = frozenset({"value", "row_label", "column_date", "unit", "scope"})
Text = Annotated[str, Field(min_length=1)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Coordinate = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Evidence(Record):
    physical_page: Annotated[int, Field(ge=1)]
    bbox: tuple[Coordinate, Coordinate, Coordinate, Coordinate]
    raw_text: Text

    @model_validator(mode="after")
    def ordered_bbox(self) -> Self:
        x0, y0, x1, y1 = self.bbox
        if x0 >= x1 or y0 >= y1:
            raise ValueError("bbox must have positive width and height")
        return self


class FieldLabel(Record):
    value_status: Literal["observed", "not_reported", "not_applicable", "unreadable", "conflicting"]
    raw_token: str | None
    missing_reason: str | None
    evidence: dict[str, list[Evidence]]

    @model_validator(mode="after")
    def evidence_required(self) -> Self:
        if self.value_status == "observed":
            if not self.raw_token or self.missing_reason is not None:
                raise ValueError("observed requires raw token and no missing reason")
            if set(self.evidence) != ROLES or any(not refs for refs in self.evidence.values()):
                raise ValueError("observed requires five nonempty evidence roles")
        elif (
            self.raw_token is not None
            or not self.missing_reason
            or not self.evidence
            or not set(self.evidence).issubset(ROLES)
            or any(not refs for refs in self.evidence.values())
        ):
            raise ValueError("non-observed requires missing reason and nonempty source evidence")
        return self


class ColumnLabel(Record):
    table_id: Text
    column_role: Literal["current", "comparative"]
    column_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    column_header_raw: Text
    basis: Literal["as_reported", "adjusted"]
    basis_reason: Text
    scope: Literal["consolidated"]
    currency: Literal["CNY"]
    raw_unit: Text
    fields: dict[str, FieldLabel]

    @model_validator(mode="after")
    def field_set(self) -> Self:
        from datetime import date

        date.fromisoformat(self.column_date)
        if set(self.fields) != FIELDS:
            raise ValueError("exactly nine field states required")
        return self


class DocumentLabel(Record):
    issuer_id: Text
    route: Literal["in_scope", "out_of_scope"]
    exclusion_reason: str | None
    scope_evidence: Annotated[list[Evidence], Field(min_length=1)]
    columns: list[ColumnLabel]

    @model_validator(mode="after")
    def route_consistency(self) -> Self:
        if self.route == "out_of_scope":
            if not self.exclusion_reason or self.columns:
                raise ValueError("excluded document requires reason and no in-scope columns")
        else:
            if self.exclusion_reason is not None or len(self.columns) < 2:
                raise ValueError("in-scope document requires current and comparative columns")
            if {c.column_role for c in self.columns} != {"current", "comparative"}:
                raise ValueError("both column roles required")
            keys = [(c.table_id, c.column_date, c.basis) for c in self.columns]
            if len(keys) != len(set(keys)):
                raise ValueError("duplicate table/date/basis")
            for table_id in {c.table_id for c in self.columns}:
                columns = [c for c in self.columns if c.table_id == table_id]
                current = {c.column_date for c in columns if c.column_role == "current"}
                comparative = {c.column_date for c in columns if c.column_role == "comparative"}
                if len(current) != 1 or not comparative or max(comparative) >= min(current):
                    raise ValueError("each table needs one current date and earlier comparatives")
        return self


class HumanReview(Record):
    schema_version: Literal["human_review.v1"]
    document_id: Text
    document_sha256: Digest
    actor_id: Text
    actor_kind: Literal["human"]
    independent: bool
    submitted_at: AwareDatetime
    label: DocumentLabel

    @model_validator(mode="after")
    def independent_required(self) -> Self:
        if not self.independent:
            raise ValueError("independent source review required")
        return self


class Resolution(Record):
    reason: Text
    evidence: Annotated[list[Evidence], Field(min_length=1)]


class Adjudication(Record):
    schema_version: Literal["adjudication.v1"]
    document_id: Text
    document_sha256: Digest
    actor_id: Text
    actor_kind: Literal["human"]
    submitted_at: AwareDatetime
    review_a_sha256: Digest
    review_b_sha256: Digest
    resolved_label: DocumentLabel
    resolutions: dict[str, Resolution]
