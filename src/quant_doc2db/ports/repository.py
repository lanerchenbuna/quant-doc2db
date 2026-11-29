"""Storage ports; a saved or sealed candidate never implies a PASS or release."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Protocol
from uuid import UUID

from quant_doc2db.contracts.common import ArtifactRef
from quant_doc2db.contracts.intake import IntakeRecord
from quant_doc2db.contracts.reports import GateReport
from quant_doc2db.contracts.storage import CandidateWrite, ProcessingManifest, SealedBundle

ExecutionMode = Literal["single_worker", "leased"]

Stage = Literal["parse", "extract", "normalize", "validate", "repair"]


@dataclass(frozen=True)
class Lease:
    run_id: UUID
    owner: UUID
    fencing_token: int
    lease_until: datetime


@dataclass(frozen=True)
class IntakeSaved:
    intake_id: UUID
    document_id: UUID | None
    storage_reason: str


@dataclass(frozen=True)
class ArtifactSaved:
    artifact_id: UUID
    accepted_artifact_id: UUID | None


@dataclass(frozen=True)
class IssuerMappingRecord:
    mapping_id: UUID
    issuer_id: UUID
    identifier_namespace: str
    identifier_value: str
    valid_from: date
    valid_to: date | None
    basis: str


@dataclass(frozen=True)
class ValidationReceiptSaved:
    receipt_id: UUID
    bundle_id: UUID
    bundle_hash: str
    overall_status: Literal["PASS", "NEEDS_REVIEW", "QUARANTINED"]
    hard_fail_count: int
    unknown_count: int
    evidence_verified: bool
    ruleset_hash: str
    validator_version: str
    created_at: datetime
    report_artifact: ArtifactRef


class Repository(Protocol):
    def save_intake(self, record: IntakeRecord) -> IntakeSaved: ...
    def register_issuer_mapping(
        self,
        *,
        issuer_id: UUID,
        identifier_namespace: str,
        identifier_value: str,
        valid_from: date,
        basis: str,
        valid_to: date | None = None,
    ) -> IssuerMappingRecord: ...
    def resolve_issuer_id(
        self,
        identifier_value: str,
        *,
        identifier_namespace: str,
        as_of_date: date,
    ) -> UUID: ...
    def ensure_run(
        self, manifest: ProcessingManifest, *, execution_mode: ExecutionMode = "single_worker"
    ) -> UUID: ...
    def claim_lease(self, run_id: UUID, owner: UUID, seconds: int = 60) -> Lease: ...
    def renew_lease(self, lease: Lease, seconds: int = 60) -> Lease: ...
    def save_artifact(
        self,
        run: UUID | Lease,
        stage: Stage,
        work_key: str,
        revision: int,
        ref: ArtifactRef,
        *,
        parent_artifact_id: UUID | None = None,
        complete: bool = False,
    ) -> ArtifactSaved: ...
    def read_checkpoint(self, run_id: UUID, stage: Stage, work_key: str) -> ArtifactRef | None: ...
    def save_candidate(
        self, request: CandidateWrite, lease: Lease | None = None
    ) -> SealedBundle: ...
    def save_validation_receipt(
        self,
        *,
        bundle_id: UUID,
        gate_report: GateReport,
        ruleset_sha256: str,
        validator_version: str,
        lease: Lease | None = None,
    ) -> ValidationReceiptSaved: ...
    def complete_run(
        self,
        run_id: UUID,
        *,
        outcome: Literal["SUCCEEDED", "FAILED"],
        error_code: str | None = None,
        started_at: datetime | None = None,
        lease: Lease | None = None,
    ) -> int: ...
    def resume_failed_run(self, run_id: UUID) -> None: ...
