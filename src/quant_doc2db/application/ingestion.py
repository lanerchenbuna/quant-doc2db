"""Import local originals and record source versions, without creating financial facts."""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from quant_doc2db.application.canonical import canonical_bytes
from quant_doc2db.application.publication import interpret_publication
from quant_doc2db.application.source_errors import SourceError
from quant_doc2db.contracts.common import ArtifactRef, Contract
from quant_doc2db.contracts.errors import ErrorCode
from quant_doc2db.contracts.intake import (
    IntakeRecord,
    PublicationTime,
    SourceBusinessMetadata,
    SourceDescription,
    SourceIntake,
)
from quant_doc2db.contracts.source import SourceMetadata
from quant_doc2db.ports.intake_catalog import IntakeCatalog
from quant_doc2db.ports.object_store import ObjectStore


def utc_now() -> datetime:
    return datetime.now(UTC)


class SourceService:
    def __init__(
        self, store: ObjectStore, catalog: IntakeCatalog, *, clock: Callable[[], datetime] = utc_now
    ) -> None:
        self.store = store
        self.catalog = catalog
        self.clock = clock

    def _save(self, model: Contract, version: str) -> ArtifactRef:
        return self.store.put_bytes(
            canonical_bytes(model), media_type="application/json", content_schema_version=version
        )

    def _verify_references(self, record: IntakeRecord) -> None:
        for ref in (
            record.request_artifact,
            record.business_metadata_artifact,
            record.source_metadata_artifact,
        ):
            raw = self.store.get_bytes(ref.sha256)
            if len(raw) != ref.byte_length:
                raise SourceError(ErrorCode.OBJECT_INTEGRITY_FAILED, "ARTIFACT_LENGTH_MISMATCH")
        if self.store.get_bytes(record.source_metadata_artifact.sha256) != canonical_bytes(
            record.metadata
        ):
            raise SourceError(ErrorCode.OBJECT_INTEGRITY_FAILED, "METADATA_BINDING_MISMATCH")

    def ingest(self, path: Path, request: SourceIntake) -> IntakeRecord:
        # Revalidate Python callers too: frozen models do not prevent model_copy(update=...).
        request = SourceIntake.model_validate_json(request.model_dump_json())
        original = self.store.put_file(path, media_type="application/pdf")
        if not self.store.get_bytes(original.sha256).startswith(b"%PDF-"):
            raise SourceError(ErrorCode.SOURCE_INPUT_INVALID, "PDF_SIGNATURE_REQUIRED")
        publication = interpret_publication(request.publication)
        description = SourceDescription.model_validate(
            request.model_dump(exclude={"schema_version", "source_locator"})
        )
        business = SourceBusinessMetadata(
            schema_version="source_business_metadata.v1",
            canonicalization_version="source_metadata_c14n.v1",
            source=description,
            publication=publication,
        )
        business_artifact = self._save(business, "source_business_metadata.v1")
        request_artifact = self._save(request, "source_intake.v1")
        source_key = hashlib.sha256(
            canonical_bytes(
                {"source_system": request.source_system, "source_ref": request.source_ref}
            )
        ).hexdigest()
        with self.catalog.transaction():
            records = self.catalog.list_records()
            for record in records:
                self._verify_references(record)
            versions = [r for r in records if r.duplicate_of is None]
            history = [r for r in versions if r.source_key == source_key]
            matches = [
                r
                for r in history
                if (r.original.sha256, r.metadata_sha256)
                == (original.sha256, business_artifact.sha256)
            ]
            previous = max(history, key=lambda r: r.metadata.source_revision) if history else None
            received = self.clock()
            if received.tzinfo is None or received.utcoffset() is None:
                raise SourceError(ErrorCode.SOURCE_INPUT_INVALID, "AWARE_RECEIPT_TIME_REQUIRED")
            duplicate = matches[0] if matches else None
            if duplicate:
                metadata = duplicate.metadata
                metadata_ref = duplicate.source_metadata_artifact
                previous_id = duplicate.previous_version_id
            else:
                metadata = SourceMetadata(
                    schema_version="source_metadata.v1",
                    document_version_id=uuid4(),
                    source_system=request.source_system,
                    source_ref=request.source_ref,
                    source_revision=previous.metadata.source_revision + 1 if previous else 1,
                    source_locator=request.source_locator,
                    announcement_id=request.announcement_id,
                    publisher=request.publisher,
                    issuer_id=request.issuer_id,
                    report_type=request.report_type,
                    report_period_end=request.report_period_end,
                    raw_publication_time=request.publication.raw,
                    publication_precision=publication.precision,
                    publication_date=publication.publication_date,
                    publication_timezone=publication.timezone,
                    publication_policy_version=publication.policy_version,
                    publication_basis=request.publication.basis,
                    public_available_at=publication.public_available_at,
                    received_at=received,
                    byte_length=original.byte_length,
                    bytes_sha256=original.sha256,
                    supersedes_document_id=request.supersedes_document_id,
                    publication_order=request.publication_order
                    if publication.public_available_at
                    else None,
                    publication_order_basis=request.publication_order_basis
                    if publication.public_available_at
                    else None,
                )
                metadata_ref = self._save(metadata, "source_metadata.v1")
                previous_id = previous.source_version_id if previous else None
            reasons = self._routing_reasons(
                request, publication, original.sha256, versions, metadata.document_version_id
            )
            out = request.declared_scope == "out_of_scope" and request.scope_basis is not None
            out |= request.content_kind == "scanned_pdf"
            route: Literal["OUT_OF_SCOPE", "NEEDS_REVIEW", "READY"] = (
                "OUT_OF_SCOPE" if out else "NEEDS_REVIEW" if reasons else "READY"
            )
            result = IntakeRecord(
                schema_version="intake_record.v1",
                intake_id=uuid4(),
                source_key=source_key,
                source_version_id=metadata.document_version_id,
                document_id=metadata.document_version_id if route == "READY" else None,
                received_at=received,
                route=route,
                reason_codes=tuple(reasons) or ("SOURCE_READY",),
                metadata_sha256=business_artifact.sha256,
                original=original,
                request_artifact=request_artifact,
                business_metadata_artifact=business_artifact,
                source_metadata_artifact=metadata_ref,
                metadata=metadata,
                duplicate_of=duplicate.intake_id if duplicate else None,
                previous_version_id=previous_id,
            )
            self.catalog.append(result)
            return result

    @staticmethod
    def _routing_reasons(
        request: SourceIntake,
        publication: PublicationTime,
        raw_hash: str,
        versions: list[IntakeRecord],
        version_id: UUID,
    ) -> list[str]:
        reasons = list(publication.reason_codes)
        if request.issuer_id is None or request.issuer_basis is None:
            reasons.append("SOURCE_IDENTITY_UNKNOWN")
        if request.declared_scope == "unknown" or request.scope_basis is None:
            reasons.append("SOURCE_SCOPE_UNKNOWN")
        elif request.declared_scope == "out_of_scope":
            reasons.append("OUT_OF_SCOPE")
        if request.content_kind != "native_pdf":
            reasons.append(
                "SCANNED_PDF_OUT_OF_SCOPE"
                if request.content_kind == "scanned_pdf"
                else "CONTENT_KIND_UNKNOWN"
            )
        if request.report_type is None or request.report_period_end is None:
            reasons.append("REPORT_IDENTITY_UNKNOWN")
        if request.supersedes_document_id is not None:
            targets = [r for r in versions if r.document_id == request.supersedes_document_id]
            if not targets or any(r.metadata.issuer_id != request.issuer_id for r in targets):
                reasons.append("SUPERSEDES_REFERENCE_UNRESOLVED")
        for record in versions:
            if record.source_version_id == version_id or record.original.sha256 == raw_hash:
                continue
            if (
                request.issuer_id is not None
                and request.issuer_id == record.metadata.issuer_id
                and publication.public_available_at is not None
                and publication.public_available_at == record.metadata.public_available_at
            ):
                prior_order = record.metadata.publication_order
                if (
                    request.publication_order is None
                    or prior_order is None
                    or request.publication_order == prior_order
                ):
                    reasons.append("PUBLICATION_ORDER_UNRESOLVED")
                    break
        return reasons
