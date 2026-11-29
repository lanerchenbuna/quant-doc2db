"""Local source intake and immutable receipt contracts, separate from published facts."""

from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, model_validator

from quant_doc2db.contracts.common import ArtifactRef, Contract, Digest, PositiveInt, Text
from quant_doc2db.contracts.source import SourceMetadata


class PublicationInput(Contract):
    raw: Text | None
    precision: Literal["datetime", "date", "unknown", "conflicting"]
    timezone: Text | None
    basis: Text | None


class SourceDescription(Contract):
    source_system: Text
    source_ref: Text
    announcement_id: Text | None
    publisher: Text
    issuer_id: UUID | None
    issuer_basis: Text | None
    report_type: Literal["annual", "interim", "q1", "q3", "correction", "other"] | None
    report_period_end: date | None
    declared_scope: Literal["in_scope", "out_of_scope", "unknown"]
    scope_basis: Text | None
    content_kind: Literal["native_pdf", "scanned_pdf", "unknown"]
    publication: PublicationInput
    publication_order: PositiveInt | None
    publication_order_basis: Text | None
    supersedes_document_id: UUID | None

    @model_validator(mode="after")
    def ordering_basis(self) -> Self:
        if (self.publication_order is None) != (self.publication_order_basis is None):
            raise ValueError("publication order requires explicit evidence")
        return self


class SourceIntake(SourceDescription):
    schema_version: Literal["source_intake.v1"]
    source_locator: Text


class PublicationTime(Contract):
    schema_version: Literal["publication_time.v1"]
    policy_version: Literal["publication_policy.v1"]
    precision: Literal["datetime", "date", "unknown", "conflicting"]
    timezone: Text | None
    publication_date: date | None
    public_available_at: AwareDatetime | None
    reason_codes: tuple[Text, ...]

    @model_validator(mode="after")
    def resolved_time(self) -> Self:
        resolved = self.precision in {"date", "datetime"}
        if resolved != (self.public_available_at is not None):
            raise ValueError("publication precision and resolved time disagree")
        if resolved and (
            self.reason_codes or self.timezone is None or self.publication_date is None
        ):
            raise ValueError("resolved time needs timezone and no unresolved reasons")
        if not resolved and not self.reason_codes:
            raise ValueError("unresolved publication requires reason")
        if not resolved and (self.timezone is not None or self.publication_date is not None):
            raise ValueError("unresolved interpretation must not invent date or zone")
        if self.public_available_at is not None and self.timezone is not None:
            try:
                zone = ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("invalid publication zone") from exc
            if self.precision == "datetime":
                if self.public_available_at.astimezone(zone).date() != self.publication_date:
                    raise ValueError("publication date differs from exact local time")
            elif self.publication_date is not None:
                try:
                    boundary = datetime.combine(
                        self.publication_date + timedelta(days=1), time(), zone
                    )
                except OverflowError as exc:
                    raise ValueError("publication boundary exceeds supported dates") from exc
                if self.timezone != "Asia/Shanghai" or self.public_available_at != boundary:
                    raise ValueError("date policy requires next Shanghai midnight")
        return self


class SourceBusinessMetadata(Contract):
    schema_version: Literal["source_business_metadata.v1"]
    canonicalization_version: Literal["source_metadata_c14n.v1"]
    source: SourceDescription
    publication: PublicationTime


class IntakeRecord(Contract):
    schema_version: Literal["intake_record.v1"]
    intake_id: UUID
    source_key: Digest
    source_version_id: UUID
    document_id: UUID | None
    received_at: AwareDatetime
    route: Literal["READY", "NEEDS_REVIEW", "OUT_OF_SCOPE"]
    reason_codes: Annotated[tuple[Text, ...], Field(min_length=1)]
    metadata_sha256: Digest
    original: ArtifactRef
    request_artifact: ArtifactRef
    business_metadata_artifact: ArtifactRef
    source_metadata_artifact: ArtifactRef
    metadata: SourceMetadata
    duplicate_of: UUID | None
    previous_version_id: UUID | None

    @model_validator(mode="after")
    def bindings(self) -> Self:
        if self.source_version_id != self.metadata.document_version_id:
            raise ValueError("source version identity mismatch")
        if self.document_id is not None and self.document_id != self.source_version_id:
            raise ValueError("document must bind the same source version")
        if (self.document_id is not None) != (self.route == "READY"):
            raise ValueError("only a ready intake can assign a processing document id")
        if self.route == "READY" and (
            self.metadata.issuer_id is None or self.metadata.public_available_at is None
        ):
            raise ValueError("ready intake needs issuer and known public time")
        if (self.original.sha256, self.original.byte_length) != (
            self.metadata.bytes_sha256,
            self.metadata.byte_length,
        ) or self.original.media_type != "application/pdf":
            raise ValueError("raw object differs from source metadata")
        if self.business_metadata_artifact.sha256 != self.metadata_sha256:
            raise ValueError("business metadata hash mismatch")
        refs = (
            (self.request_artifact, "source_intake.v1"),
            (self.business_metadata_artifact, "source_business_metadata.v1"),
            (self.source_metadata_artifact, "source_metadata.v1"),
        )
        for ref, version in refs:
            if ref.media_type != "application/json" or ref.content_schema_version != version:
                raise ValueError("intake artifact role mismatch")
        for ref in (self.original, *(item[0] for item in refs)):
            if ref.uri != f"sha256:{ref.sha256}":
                raise ValueError("intake artifact must be content addressed")
        if (self.route == "READY") != (self.reason_codes == ("SOURCE_READY",)):
            raise ValueError("ready route and reasons disagree")
        if (
            self.previous_version_id == self.source_version_id
            or self.duplicate_of == self.intake_id
        ):
            raise ValueError("self-referencing intake lineage")
        return self
