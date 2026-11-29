"""Point-in-time operational/market query service and atomic frozen snapshot management."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import psycopg
from pydantic import AwareDatetime

from quant_doc2db.application.contracts import ContractError
from quant_doc2db.application.database import Connection, DatabaseError, transaction
from quant_doc2db.contracts.common import (
    FIELD_IDS,
    Contract,
    Digest,
    FieldId,
    Money,
    Text,
    ValueStatus,
)

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_aware_cutoff(raw: str | datetime) -> datetime:
    """Rejects bare dates and naive timestamps so cutoffs never silently invent market open."""
    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.utcoffset() is None:
            raise ContractError("AWARE_CUTOFF_TIMESTAMP_REQUIRED")
        return raw
    if not isinstance(raw, str):
        raise ContractError("AWARE_CUTOFF_TIMESTAMP_REQUIRED")
    cleaned = raw.strip()
    if not cleaned or _DATE_ONLY_RE.fullmatch(cleaned):
        raise ContractError("AWARE_CUTOFF_TIMESTAMP_REQUIRED")
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ContractError("AWARE_CUTOFF_TIMESTAMP_REQUIRED") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ContractError("AWARE_CUTOFF_TIMESTAMP_REQUIRED")
    return parsed


def _restore_money_scale(value: Decimal | None, display_decimals: int | None) -> Decimal | None:
    if value is None:
        return None
    text = format(value, "f")
    if "." not in text:
        return Decimal(text)
    int_part, frac_part = text.split(".", 1)
    trimmed_frac = frac_part.rstrip("0")
    min_decimals = display_decimals if display_decimals is not None and display_decimals > 0 else 0
    if len(trimmed_frac) < min_decimals:
        trimmed_frac = trimmed_frac.ljust(min_decimals, "0")
    return Decimal(f"{int_part}.{trimmed_frac}" if trimmed_frac else int_part)


class QueryFieldRecord(Contract):
    field_id: FieldId
    value_status: ValueStatus
    normalized_value: Money | None
    document_id: UUID
    bundle_id: UUID
    release_id: UUID
    public_available_at: AwareDatetime
    available_at: AwareDatetime
    evidence: dict[str, Any]


class QueryResult(Contract):
    schema_version: Literal["query_result.v1"] = "query_result.v1"
    mode: Literal["operational", "market"]
    issuer_id: Text
    as_of_date: date
    cutoff: AwareDatetime
    snapshot_id: UUID | None
    document_id: UUID | None
    bundle_id: UUID | None
    release_id: UUID | None
    public_available_at: AwareDatetime | None
    available_at: AwareDatetime | None
    source_revision: int | None
    ruleset_hash: Digest | None
    validator_version: Text | None
    processing_fingerprint: Digest | None
    records: tuple[QueryFieldRecord, ...]


class SnapshotMemberEntry(Contract):
    release_id: UUID
    bundle_id: UUID
    document_id: UUID
    issuer_id: Text
    as_of_date: date
    scope: Literal["consolidated"]
    currency: Literal["CNY"]
    bundle_hash: Digest


class SnapshotSummary(Contract):
    schema_version: Literal["snapshot_summary.v1"] = "snapshot_summary.v1"
    snapshot_id: UUID
    name: Text
    created_at: AwareDatetime
    frozen_at: AwareDatetime | None
    manifest_hash: Digest | None
    member_count: int


class FrozenSnapshotManifest(Contract):
    schema_version: Literal["frozen_snapshot_manifest.v1"] = "frozen_snapshot_manifest.v1"
    snapshot_id: UUID
    name: Text
    created_at: AwareDatetime
    frozen_at: AwareDatetime
    manifest_hash: Digest
    members: tuple[SnapshotMemberEntry, ...]


class QueryService:
    """Encapsulates separate operational_asof & market_asof PIT contracts and snapshot freeze."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def generalized_ledger(self) -> Any:
        """Returns the PostgreSQL 17 `GeneralizedLedgerPort` for `fact_bundle.v2` PIT queries."""
        from quant_doc2db.adapters.postgres_generalized_ledger import PostgresGeneralizedLedger

        return PostgresGeneralizedLedger(self._dsn)

    @staticmethod
    def _resolve_issuer_in_tx(
        conn: Connection,
        issuer: str | UUID,
        *,
        issuer_namespace: str | None,
        as_of_date: date,
    ) -> str:
        if isinstance(issuer, UUID):
            if issuer_namespace is not None:
                raise ContractError("UUID_ISSUER_CANNOT_COMBINE_NAMESPACE")
            return str(issuer)
        cleaned = issuer.strip()
        if not cleaned:
            raise ContractError("ISSUER_ID_REQUIRED")
        if issuer_namespace is None:
            return cleaned
        ns = issuer_namespace.strip()
        if not ns:
            raise ContractError("ISSUER_NAMESPACE_INVALID")
        rows = conn.execute(
            """
SELECT issuer_id FROM issuer_identifier_map
WHERE identifier_namespace=%s
  AND identifier_value=%s
  AND valid_from<=%s
  AND (valid_to IS NULL OR %s<=valid_to)
""",
            (ns, cleaned, as_of_date, as_of_date),
        ).fetchall()
        if len(rows) != 1:
            raise DatabaseError("ISSUER_MAPPING_NOT_FOUND")
        return str(rows[0]["issuer_id"])

    @staticmethod
    def _assemble_result(
        conn: Connection,
        *,
        mode: Literal["operational", "market"],
        issuer_id: str,
        as_of_date: date,
        cutoff: datetime,
        snapshot_id: UUID | None,
        rows: list[dict[str, Any]],
    ) -> QueryResult:
        if not rows:
            return QueryResult(
                mode=mode,
                issuer_id=issuer_id,
                as_of_date=as_of_date,
                cutoff=cutoff,
                snapshot_id=snapshot_id,
                document_id=None,
                bundle_id=None,
                release_id=None,
                public_available_at=None,
                available_at=None,
                source_revision=None,
                ruleset_hash=None,
                validator_version=None,
                processing_fingerprint=None,
                records=(),
            )
        bundle_ids = {row["bundle_id"] for row in rows}
        release_ids = {row["release_id"] for row in rows}
        field_ids = {row["field_id"] for row in rows}
        if len(bundle_ids) != 1 or len(release_ids) != 1 or field_ids != FIELD_IDS:
            raise DatabaseError("QUERY_BUNDLE_ATOMICITY_VIOLATION")
        head = rows[0]
        bundle_id = head["bundle_id"]
        release_id = head["release_id"]
        decimals_rows = conn.execute(
            "SELECT field_id,display_decimals FROM fact_observation WHERE bundle_id=%s",
            (bundle_id,),
        ).fetchall()
        decimals_by_field: dict[str, int | None] = {
            r["field_id"]: r["display_decimals"] for r in decimals_rows
        }
        prov = conn.execute(
            """
SELECT d.source_revision, v.ruleset_hash, v.validator_version, p.processing_fingerprint
FROM statement_release sr
JOIN statement_bundle sb ON sb.bundle_id = sr.bundle_id
JOIN source_document d ON d.document_id = sb.document_id
JOIN validation_receipt v ON v.receipt_id = sr.receipt_id AND v.bundle_id = sr.bundle_id
JOIN processing_run p ON p.run_id = sb.run_id
WHERE sr.release_id = %s
""",
            (release_id,),
        ).fetchone()
        if prov is None:
            raise DatabaseError("QUERY_PROVENANCE_MISSING")
        records = tuple(
            QueryFieldRecord(
                field_id=row["field_id"],
                value_status=row["value_status"],
                normalized_value=_restore_money_scale(
                    row["normalized_value"], decimals_by_field.get(row["field_id"])
                ),
                document_id=row["document_id"],
                bundle_id=row["bundle_id"],
                release_id=row["release_id"],
                public_available_at=row["public_available_at"],
                available_at=row["available_at"],
                evidence=row["evidence"],
            )
            for row in rows
        )
        return QueryResult(
            mode=mode,
            issuer_id=issuer_id,
            as_of_date=as_of_date,
            cutoff=cutoff,
            snapshot_id=snapshot_id,
            document_id=head["document_id"],
            bundle_id=bundle_id,
            release_id=release_id,
            public_available_at=head["public_available_at"],
            available_at=head["available_at"],
            source_revision=prov["source_revision"],
            ruleset_hash=prov["ruleset_hash"],
            validator_version=prov["validator_version"],
            processing_fingerprint=prov["processing_fingerprint"],
            records=records,
        )

    def query_operational(
        self,
        issuer: str | UUID,
        as_of_date: date,
        cutoff: str | datetime,
        *,
        issuer_namespace: str | None = None,
    ) -> QueryResult:
        aware_cutoff = parse_aware_cutoff(cutoff)
        with transaction(self._dsn, isolation="REPEATABLE READ") as conn:
            resolved_issuer = self._resolve_issuer_in_tx(
                conn, issuer, issuer_namespace=issuer_namespace, as_of_date=as_of_date
            )
            try:
                rows = conn.execute(
                    "SELECT * FROM operational_asof(%s,%s,%s)",
                    (resolved_issuer, as_of_date, aware_cutoff),
                ).fetchall()
            except psycopg.errors.RaiseException as exc:
                if "unresolved publication_order" in str(exc):
                    raise DatabaseError("SOURCE_PUBLICATION_ORDER_CONFLICT") from None
                raise DatabaseError("OPERATIONAL_QUERY_FAILED") from None
            return self._assemble_result(
                conn,
                mode="operational",
                issuer_id=resolved_issuer,
                as_of_date=as_of_date,
                cutoff=aware_cutoff,
                snapshot_id=None,
                rows=rows,
            )

    def query_market(
        self,
        snapshot_id: UUID,
        issuer: str | UUID,
        as_of_date: date,
        cutoff: str | datetime,
        *,
        issuer_namespace: str | None = None,
    ) -> QueryResult:
        aware_cutoff = parse_aware_cutoff(cutoff)
        with transaction(self._dsn, isolation="REPEATABLE READ") as conn:
            resolved_issuer = self._resolve_issuer_in_tx(
                conn, issuer, issuer_namespace=issuer_namespace, as_of_date=as_of_date
            )
            try:
                rows = conn.execute(
                    "SELECT * FROM market_asof(%s,%s,%s,%s)",
                    (snapshot_id, resolved_issuer, as_of_date, aware_cutoff),
                ).fetchall()
            except psycopg.errors.RaiseException as exc:
                msg = str(exc)
                if "existing frozen snapshot" in msg:
                    raise DatabaseError("SNAPSHOT_NOT_FROZEN_OR_MISSING") from None
                if "unresolved publication_order" in str(exc):
                    raise DatabaseError("SOURCE_PUBLICATION_ORDER_CONFLICT") from None
                raise DatabaseError("MARKET_QUERY_FAILED") from None
            return self._assemble_result(
                conn,
                mode="market",
                issuer_id=resolved_issuer,
                as_of_date=as_of_date,
                cutoff=aware_cutoff,
                snapshot_id=snapshot_id,
                rows=rows,
            )

    def create_snapshot(
        self,
        name: str,
        release_ids: Sequence[UUID],
        *,
        freeze: bool = False,
        snapshot_id: UUID | None = None,
    ) -> SnapshotSummary:
        clean_name = name.strip()
        if not clean_name:
            raise ContractError("SNAPSHOT_NAME_REQUIRED")
        ordered_unique = tuple(sorted(set(release_ids), key=str))
        if len(ordered_unique) != len(release_ids):
            raise ContractError("DUPLICATE_SNAPSHOT_RELEASE_ID")
        if freeze and not ordered_unique:
            raise ContractError("EMPTY_SNAPSHOT_CANNOT_FREEZE")

        with transaction(self._dsn) as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"quant_doc2db.snapshot:{clean_name}",),
            )
            existing = conn.execute(
                "SELECT * FROM dataset_snapshot WHERE name=%s",
                (clean_name,),
            ).fetchone()
            if existing is not None:
                snap_id = UUID(str(existing["snapshot_id"]))
                if snapshot_id is not None and snap_id != snapshot_id:
                    raise DatabaseError("SNAPSHOT_NAME_CONFLICT")
                current_members = tuple(
                    sorted(
                        (
                            UUID(str(r["release_id"]))
                            for r in conn.execute(
                                "SELECT release_id FROM snapshot_member WHERE snapshot_id=%s",
                                (snap_id,),
                            ).fetchall()
                        ),
                        key=str,
                    )
                )
                if current_members != ordered_unique:
                    raise DatabaseError("SNAPSHOT_MEMBER_CONFLICT")
                if freeze and existing["frozen_at"] is None:
                    self._freeze_in_tx(conn, snap_id)
                return self._summary_in_tx(conn, snap_id)

            snap_id = snapshot_id or uuid4()
            conn.execute(
                "INSERT INTO dataset_snapshot(snapshot_id,name) VALUES (%s,%s)",
                (snap_id, clean_name),
            )
            for rel_id in ordered_unique:
                rel = conn.execute(
                    """
SELECT b.document_id,b.issuer_id,b.as_of_date,b.scope,b.currency
FROM statement_release r JOIN statement_bundle b USING(bundle_id)
WHERE r.release_id=%s
""",
                    (rel_id,),
                ).fetchone()
                if rel is None:
                    raise DatabaseError("SNAPSHOT_RELEASE_NOT_FOUND")
                try:
                    conn.execute(
                        """
INSERT INTO snapshot_member(
    snapshot_id,document_id,issuer_id,as_of_date,scope,currency,release_id
) VALUES (%s,%s,%s,%s,%s,%s,%s)
""",
                        (
                            snap_id,
                            rel["document_id"],
                            rel["issuer_id"],
                            rel["as_of_date"],
                            rel["scope"],
                            rel["currency"],
                            rel_id,
                        ),
                    )
                except psycopg.errors.RaiseException as exc:
                    if "withdrawn release" in str(exc):
                        raise DatabaseError("SNAPSHOT_MEMBER_WITHDRAWN") from None
                    raise DatabaseError("SNAPSHOT_MEMBER_INVALID") from None
                except psycopg.IntegrityError:
                    raise DatabaseError("SNAPSHOT_MEMBER_KEY_CONFLICT") from None
            if freeze:
                self._freeze_in_tx(conn, snap_id)
            return self._summary_in_tx(conn, snap_id)

    def freeze_snapshot(self, snapshot_id: UUID) -> SnapshotSummary:
        with transaction(self._dsn) as conn:
            self._freeze_in_tx(conn, snapshot_id)
            return self._summary_in_tx(conn, snapshot_id)

    def read_frozen_snapshot(self, snapshot_id: UUID) -> FrozenSnapshotManifest:
        with transaction(self._dsn, isolation="REPEATABLE READ") as conn:
            snap = conn.execute(
                "SELECT * FROM dataset_snapshot WHERE snapshot_id=%s",
                (snapshot_id,),
            ).fetchone()
            if snap is None or snap["frozen_at"] is None or snap["manifest_hash"] is None:
                raise DatabaseError("SNAPSHOT_NOT_FROZEN_OR_MISSING")
            rows = conn.execute(
                """
SELECT m.release_id,r.bundle_id,m.document_id,m.issuer_id,
       m.as_of_date,m.scope,m.currency,b.bundle_hash
FROM snapshot_member m
JOIN statement_release r USING (release_id)
JOIN statement_bundle b USING (bundle_id)
WHERE m.snapshot_id=%s
ORDER BY m.release_id
""",
                (snapshot_id,),
            ).fetchall()
            if not rows:
                raise DatabaseError("SNAPSHOT_EMPTY_CORRUPTION")
            # Verify manifest_hash against exact PostgreSQL jsonb serialization semantics.
            verify_row = conn.execute(
                """
SELECT encode(
    digest(
        jsonb_agg(
            jsonb_build_object('release_id', m.release_id, 'bundle_hash', b.bundle_hash)
            ORDER BY m.release_id
        )::text,
        'sha256'
    ),
    'hex'
) AS computed_hash
FROM snapshot_member m
JOIN statement_release r USING (release_id)
JOIN statement_bundle b USING (bundle_id)
WHERE m.snapshot_id=%s
""",
                (snapshot_id,),
            ).fetchone()
            if verify_row is None or verify_row["computed_hash"] != snap["manifest_hash"]:
                raise DatabaseError("SNAPSHOT_MANIFEST_HASH_MISMATCH")
            members = tuple(
                SnapshotMemberEntry(
                    release_id=r["release_id"],
                    bundle_id=r["bundle_id"],
                    document_id=r["document_id"],
                    issuer_id=r["issuer_id"],
                    as_of_date=r["as_of_date"],
                    scope=r["scope"],
                    currency=r["currency"],
                    bundle_hash=r["bundle_hash"],
                )
                for r in rows
            )
            return FrozenSnapshotManifest(
                snapshot_id=snap["snapshot_id"],
                name=snap["name"],
                created_at=snap["created_at"],
                frozen_at=snap["frozen_at"],
                manifest_hash=snap["manifest_hash"],
                members=members,
            )

    @staticmethod
    def _freeze_in_tx(conn: Connection, snapshot_id: UUID) -> str:
        try:
            row = conn.execute(
                "SELECT freeze_snapshot(%s) AS manifest_hash",
                (snapshot_id,),
            ).fetchone()
        except psycopg.errors.NoDataFound:
            raise DatabaseError("SNAPSHOT_NOT_FOUND") from None
        except psycopg.errors.RaiseException as exc:
            msg = str(exc)
            if "empty snapshot" in msg:
                raise DatabaseError("SNAPSHOT_EMPTY_CANNOT_FREEZE") from None
            if "withdrawn releases" in msg:
                raise DatabaseError("SNAPSHOT_CONTAINS_WITHDRAWN_RELEASE") from None
            raise DatabaseError("SNAPSHOT_FREEZE_FAILED") from None
        if row is None or not row["manifest_hash"]:
            raise DatabaseError("SNAPSHOT_FREEZE_FAILED")
        return str(row["manifest_hash"])

    @staticmethod
    def _summary_in_tx(conn: Connection, snapshot_id: UUID) -> SnapshotSummary:
        snap = conn.execute(
            "SELECT * FROM dataset_snapshot WHERE snapshot_id=%s",
            (snapshot_id,),
        ).fetchone()
        if snap is None:
            raise DatabaseError("SNAPSHOT_NOT_FOUND")
        count_row = conn.execute(
            "SELECT count(*) AS n FROM snapshot_member WHERE snapshot_id=%s",
            (snapshot_id,),
        ).fetchone()
        member_count = int(count_row["n"]) if count_row is not None else 0
        # Also sanity check sha256 format when frozen.
        if snap["manifest_hash"] is not None and len(str(snap["manifest_hash"])) != len(
            hashlib.sha256(json.dumps({}).encode()).hexdigest()
        ):
            raise DatabaseError("SNAPSHOT_MANIFEST_HASH_MISMATCH")
        return SnapshotSummary(
            snapshot_id=snap["snapshot_id"],
            name=snap["name"],
            created_at=snap["created_at"],
            frozen_at=snap["frozen_at"],
            manifest_hash=snap["manifest_hash"],
            member_count=member_count,
        )
