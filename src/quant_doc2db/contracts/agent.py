"""Versioned, source-bound records and actions for the research extraction agent."""

from datetime import date
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from quant_doc2db.contracts.common import Contract, Digest, Money, Text
from quant_doc2db.contracts.generalized import TextSpanRef

TaskKind = Literal["auto", "financial", "announcement", "research", "news"]
RecordKind = Literal[
    "financial_metric",
    "mda_driver",
    "policy_change",
    "restatement",
    "pledge",
    "material_contract",
    "earnings_guidance",
    "control_change",
    "target_price",
    "rating",
    "earnings_forecast",
    "news_sentiment",
    "concept",
]
ToolName = Literal[
    "inspect_document",
    "search_document",
    "read_page",
    "read_tables",
    "inspect_image",
    "financial_extract",
    "extract_records",
    "submit_records",
    "verify_records",
    "publish_records",
    "finish",
]


class AgentTask(Contract):
    schema_version: Literal["agent_task.v1"] = "agent_task.v1"
    objective: Annotated[str, Field(min_length=1, max_length=4000)]
    kind: TaskKind = "auto"
    source_ref: Text
    public_available_at: AwareDatetime | None = None
    received_at: AwareDatetime
    issuer_id: str | None = None
    period_end: date | None = None
    allow_publish: bool = False
    max_steps: Annotated[int, Field(ge=1, le=100)] = 24
    max_model_calls: Annotated[int, Field(ge=1, le=200)] = 40
    max_total_tokens: Annotated[int, Field(ge=100, le=2000000)] = 120000


class DraftField(Contract):
    value: Annotated[str, Field(min_length=1, max_length=2000)] | None
    page: Annotated[int, Field(ge=1)]
    quote: Annotated[str, Field(min_length=1, max_length=5000)]
    start: Annotated[int, Field(ge=0)] | None = None
    value_status: Literal["observed", "not_reported", "uncertain"] = "observed"

    @model_validator(mode="after")
    def value_presence(self) -> Self:
        if (self.value_status == "observed") != (self.value is not None):
            raise ValueError("Only observed fields have a value; absence is never numeric zero")
        return self


class DraftRecord(Contract):
    record_type: RecordKind
    fields: Annotated[dict[str, DraftField], Field(min_length=1, max_length=20)]
    replaces: str | None = None


class AgentAction(Contract):
    schema_version: Literal["agent_action.v1"] = "agent_action.v1"
    tool: ToolName
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    query: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    page: Annotated[int, Field(ge=1)] | None = None
    start: Annotated[int, Field(ge=0)] = 0
    length: Annotated[int, Field(ge=1, le=12000)] = 6000
    pages: Annotated[tuple[int, ...], Field(max_length=6)] = ()
    record_ids: Annotated[tuple[str, ...], Field(max_length=32)] = ()
    records: Annotated[tuple[DraftRecord, ...], Field(max_length=32)] = ()
    bbox: tuple[float, float, float, float] | None = None

    @model_validator(mode="after")
    def tool_arguments(self) -> Self:
        if self.tool == "search_document" and self.query is None:
            raise ValueError("search_document requires query")
        if self.tool in {"read_page", "read_tables", "inspect_image"} and self.page is None:
            raise ValueError("This tool requires page")
        if self.tool == "extract_records" and (not self.pages or min(self.pages) < 1):
            raise ValueError("extract_records requires positive page numbers")
        if self.tool == "submit_records" and not self.records:
            raise ValueError("submit_records requires records")
        if self.records and self.tool != "submit_records":
            raise ValueError("Records are only accepted by submit_records")
        if self.bbox is not None:
            x0, y0, x1, y1 = self.bbox
            if not 0 <= x0 < x1 <= 1 or not 0 <= y0 < y1 <= 1:
                raise ValueError("bbox must be a finite normalized positive rectangle")
        return self


class RecordField(Contract):
    value: str | None
    value_status: Literal["observed", "not_reported", "uncertain"]
    evidence: TextSpanRef | None
    normalized_value: Money | None = None


class ExtractionRecord(Contract):
    schema_version: Literal["extraction_record.v1"] = "extraction_record.v1"
    record_id: Digest
    source_sha256: Digest
    record_type: RecordKind
    assertion_kind: Literal["reported_fact", "forecast", "opinion", "explanation"]
    fields: dict[str, RecordField]
    replaces: str | None = None
    issues: tuple[str, ...] = ()


class RecordCheck(Contract):
    schema_version: Literal["record_check.v1"] = "record_check.v1"
    record_id: Digest
    record_sha256: Digest
    source_sha256: Digest
    status: Literal["SUPPORTED", "NEEDS_REVIEW", "REJECTED"]
    deterministic_issues: tuple[str, ...]
    semantic_verdicts: dict[str, Literal["supported", "contradicted", "insufficient"]]
    semantic_reasons: dict[str, str]
    reviewer_model: str
    independent_human_review: Literal[False] = False


class AgentRun(Contract):
    schema_version: Literal["agent_run.v1"] = "agent_run.v1"
    status: Literal["COMPLETED", "NEEDS_REVIEW"]
    stop_reason: Text
    source_sha256: Digest
    task: AgentTask
    records: tuple[ExtractionRecord, ...]
    all_versions: tuple[ExtractionRecord, ...]
    checks: tuple[RecordCheck, ...]
    unresolved_record_ids: tuple[str, ...]
    published: dict[str, str]
    steps: int
    journal_sha256: Digest
    model_calls: tuple[dict[str, Any], ...]
    live_calls: int
    budget_tokens: int
    pages_read: tuple[int, ...]
    completeness: Literal["not_independently_verified"]
    independent_human_review: Literal[False] = False
