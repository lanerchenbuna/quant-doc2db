"""Strict domain primitives. Monetary JSON is text; geometry may use floats."""

import re
from decimal import Decimal
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    WithJsonSchema,
)

Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
Digest = Annotated[str, StringConstraints(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
PositiveInt = Annotated[int, Field(gt=0)]
Index = Annotated[int, Field(ge=0)]
Finite = Annotated[float, Field(allow_inf_nan=False)]
Coordinate = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
BBox = tuple[Coordinate, Coordinate, Coordinate, Coordinate]
NativeBBox = tuple[Finite, Finite, Finite, Finite]
Affine = tuple[Finite, Finite, Finite, Finite, Finite, Finite]
FieldId = Literal[
    "total_assets",
    "total_liabilities",
    "total_equity",
    "current_assets",
    "non_current_assets",
    "current_liabilities",
    "non_current_liabilities",
    "equity_attr_parent",
    "minority_interest",
]
FIELD_IDS: frozenset[str] = frozenset(get_args(FieldId))
ValueStatus = Literal["observed", "not_reported", "not_applicable", "unreadable", "conflicting"]
CheckState = Literal["PASS", "FAIL", "UNKNOWN"]
RuleState = Literal["PASS", "FAIL", "UNKNOWN", "NOT_APPLICABLE"]
RuleId = Literal["bs_balance", "liab_split", "asset_split", "equity_split", "assets_nonnegative"]
RULE_IDS: frozenset[str] = frozenset(get_args(RuleId))
EVIDENCE_ROLES_COUNT = 5
MONEY_PATTERN = r"^-?(?:0|[1-9][0-9]{0,47})(?:\.[0-9]{1,20})?(?![\s\S])"


def decimal_input(value: object) -> Decimal:
    if not isinstance(value, str | Decimal):
        raise ValueError("money requires a decimal string or Python Decimal, never int/float/bool")
    token = format(value, "f") if isinstance(value, Decimal) else value
    if re.fullmatch(MONEY_PATTERN, token) is None:
        raise ValueError("money must be finite fixed-point text within NUMERIC(68,20)")
    return Decimal(token)


Money = Annotated[
    Decimal,
    BeforeValidator(decimal_input),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": MONEY_PATTERN}),
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ArtifactRef(Contract):
    schema_version: Literal["artifact_ref.v1"]
    uri: Text
    sha256: Digest
    byte_length: PositiveInt
    media_type: Text
    content_schema_version: Text | None


class Issue(Contract):
    code: Text
    reason: Text
    field_id: FieldId | None
    evidence_ids: tuple[UUID, ...]


def positive_box(box: tuple[float, float, float, float]) -> None:
    if box[0] >= box[2] or box[1] >= box[3]:
        raise ValueError("bbox must have positive width and height")


def unique(values: tuple[object, ...], what: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"duplicate {what}")
