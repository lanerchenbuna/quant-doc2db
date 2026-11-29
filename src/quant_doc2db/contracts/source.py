"""Versioned source metadata; unknown disclosure time never becomes a fake timestamp."""

from datetime import date, datetime, time, timedelta
from typing import Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, model_validator

from quant_doc2db.contracts.common import Contract, Digest, Index, PositiveInt, Text


class SourceMetadata(Contract):
    schema_version: Literal["source_metadata.v1"]
    document_version_id: UUID
    source_system: Text
    source_ref: Text
    source_revision: PositiveInt
    source_locator: Text
    announcement_id: Text | None
    publisher: Text
    issuer_id: UUID | None
    report_type: Literal["annual", "interim", "q1", "q3", "correction", "other"] | None
    report_period_end: date | None
    raw_publication_time: Text | None
    publication_precision: Literal["datetime", "date", "unknown", "conflicting"]
    publication_date: date | None
    publication_timezone: Text | None
    publication_policy_version: Text
    publication_basis: Text | None
    public_available_at: AwareDatetime | None
    received_at: AwareDatetime
    byte_length: PositiveInt
    bytes_sha256: Digest
    supersedes_document_id: UUID | None
    publication_order: Index | None
    publication_order_basis: Text | None

    @model_validator(mode="after")
    def publication_consistency(self) -> Self:
        if self.publication_timezone:
            try:
                ZoneInfo(self.publication_timezone)
            except ZoneInfoNotFoundError as exc:
                raise ValueError("unknown IANA publication timezone") from exc
        if self.publication_precision in {"unknown", "conflicting"}:
            if self.public_available_at is not None:
                raise ValueError(
                    "unresolved publication time must not have an availability timestamp"
                )
        else:
            if not all(
                (
                    self.raw_publication_time,
                    self.publication_timezone,
                    self.publication_basis,
                    self.public_available_at,
                )
            ):
                raise ValueError(
                    "known publication time requires raw text, timezone, basis and time"
                )
            if self.publication_precision == "date":
                if self.publication_date is None or self.publication_timezone != "Asia/Shanghai":
                    raise ValueError("date-only policy requires a date and Asia/Shanghai")
                try:
                    boundary = datetime.combine(
                        self.publication_date + timedelta(days=1),
                        time(),
                        tzinfo=ZoneInfo("Asia/Shanghai"),
                    )
                except OverflowError as exc:
                    raise ValueError("publication boundary exceeds supported dates") from exc
                if self.public_available_at != boundary:
                    raise ValueError("date-only availability must be next-day midnight in Shanghai")
        if (self.publication_order is None) != (self.publication_order_basis is None):
            raise ValueError("publication order requires explicit source basis")
        if self.publication_order is not None and self.public_available_at is None:
            raise ValueError("publication order cannot resolve missing disclosure time")
        if self.supersedes_document_id == self.document_version_id:
            raise ValueError("source cannot supersede itself")
        return self
