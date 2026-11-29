"""Stable identifiers; later stages implement their own retry policies."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class ErrorCode(StrEnum):
    CONFIG_INVALID = "CONFIG_INVALID"
    CONTRACT_INVALID = "CONTRACT_INVALID"
    SOURCE_INPUT_INVALID = "SOURCE_INPUT_INVALID"
    OBJECT_INTEGRITY_FAILED = "OBJECT_INTEGRITY_FAILED"
    STORAGE_FAILED = "STORAGE_FAILED"
    SOURCE_IDENTITY_UNKNOWN = "SOURCE_IDENTITY_UNKNOWN"
    PUBLIC_TIME_UNKNOWN = "PUBLIC_TIME_UNKNOWN"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    PARSE_FAILED = "PARSE_FAILED"
    COLUMN_ALIGNMENT_UNKNOWN = "COLUMN_ALIGNMENT_UNKNOWN"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    MODEL_SCHEMA_INVALID = "MODEL_SCHEMA_INVALID"
    NUMERIC_FORMAT_INVALID = "NUMERIC_FORMAT_INVALID"
    UNIT_UNKNOWN = "UNIT_UNKNOWN"
    EVIDENCE_MISMATCH = "EVIDENCE_MISMATCH"
    HARD_RULE_FAILED = "HARD_RULE_FAILED"
    REPAIR_NO_PROGRESS = "REPAIR_NO_PROGRESS"
    REPAIR_CYCLE = "REPAIR_CYCLE"
    DB_TRANSIENT = "DB_TRANSIENT"
    PUBLISH_OUTCOME_UNKNOWN = "PUBLISH_OUTCOME_UNKNOWN"


class ErrorReport(BaseModel):
    """Safe public metadata; never attach raw config or exception repr."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: str = "error.v1"
    error_code: ErrorCode
    stage: str
    retryable: bool
    document_id: str | None = None
    run_id: str | None = None
    artifact_refs: tuple[str, ...] = ()
    reason_code: str


class ConfigError(Exception):
    def __init__(self, reason_code: str) -> None:
        self.report = ErrorReport(
            error_code=ErrorCode.CONFIG_INVALID,
            stage="config",
            retryable=False,
            reason_code=reason_code,
        )
        super().__init__(reason_code)
