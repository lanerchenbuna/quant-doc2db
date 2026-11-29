"""Unified GeneralizedLedgerPort interface shared by SqliteLedger and PostgreSQL 17."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from quant_doc2db.adapters.sqlite_ledger import GeneralizedPITResult, LedgerReleaseRef
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DomainType,
    GeneralizedVerificationReport,
    StructuredAnchorSet,
)


@runtime_checkable
class GeneralizedLedgerPort(Protocol):
    """Backend-agnostic ledger port enforcing dual-hash receipts and dual-contract PIT."""

    def close(self) -> None: ...

    def register_source(
        self,
        *,
        document_id: UUID,
        issuer_id: str,
        source_ref: str,
        source_revision: int,
        bytes_sha256: str,
        public_available_at: str | datetime,
        supersedes_document_id: UUID | None = None,
        publication_order: int | None = None,
        publication_order_evidence: str | None = None,
    ) -> UUID: ...

    def save_anchor_set(self, anchors: StructuredAnchorSet) -> str: ...

    def seal_and_record_receipt(
        self,
        bundle: DimensionalFactBundle,
        report: GeneralizedVerificationReport,
    ) -> tuple[UUID, UUID, str]: ...

    def publish(
        self,
        bundle_id: UUID,
        receipt_id: UUID,
        *,
        available_at: str | datetime | None = None,
    ) -> LedgerReleaseRef: ...

    def withdraw(
        self,
        release_id: UUID,
        *,
        reason: str,
        actor_id: str,
        withdrawn_at: str | datetime | None = None,
    ) -> None: ...

    def create_frozen_snapshot(
        self,
        name: str,
        release_ids: Sequence[UUID],
    ) -> tuple[UUID, str]: ...

    def query_operational(
        self,
        *,
        issuer_id: str,
        domain_type: DomainType,
        period_end: date,
        cutoff: str | datetime,
        scope: Literal["consolidated", "parent"] = "consolidated",
    ) -> GeneralizedPITResult: ...

    def query_market(
        self,
        *,
        snapshot_id: UUID,
        issuer_id: str,
        domain_type: DomainType,
        period_end: date,
        cutoff: str | datetime,
        scope: Literal["consolidated", "parent"] = "consolidated",
    ) -> GeneralizedPITResult: ...
