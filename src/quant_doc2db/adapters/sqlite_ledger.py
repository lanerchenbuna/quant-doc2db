"""Zero-Docker SQLite / in-memory auditable ledger enforcing dual-contract PIT invariants.

Designed for the 5-minute open-source Quickstart, single-node research notebooks, and fast
offline benchmarks while preserving strict parity with PostgreSQL 17 PIT semantics:
- Immutable source registration, same-timestamp conflict detection, and revision lineage
- Content-addressed sealing & dual-hash verification receipts (no unverified PASS releases)
- Strict separation between `operational_asof` and frozen-snapshot `market_asof`
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from quant_doc2db.application.contracts import contract_canonical_bytes
from quant_doc2db.application.query import parse_aware_cutoff
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DomainType,
    GeneralizedVerificationReport,
    StructuredAnchorSet,
)


class LedgerError(Exception):
    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


def _to_utc_micros(dt: datetime) -> int:
    aware = parse_aware_cutoff(dt)
    utc_dt = aware.astimezone(UTC)
    return int(utc_dt.timestamp() * 1_000_000)


def _utc_iso(dt: datetime) -> str:
    return parse_aware_cutoff(dt).astimezone(UTC).isoformat()


@dataclass(frozen=True)
class LedgerReleaseRef:
    release_id: UUID
    bundle_id: UUID
    receipt_id: UUID
    document_id: UUID
    bundle_hash: str
    available_at: datetime


@dataclass(frozen=True)
class GeneralizedPITResult:
    mode: Literal["operational", "market"]
    issuer_id: str
    domain_type: DomainType
    period_end: date
    cutoff: datetime
    snapshot_id: UUID | None
    document_id: UUID | None
    bundle_id: UUID | None
    release_id: UUID | None
    public_available_at: datetime | None
    available_at: datetime | None
    bundle: DimensionalFactBundle | None
    verification_report: GeneralizedVerificationReport | None


class SqliteLedger:
    """Self-contained SQLite ledger with append-only sealing, receipts, and dual PIT queries."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        self._db_path = str(db_path)
        self._conn = sqlite3.connect(self._db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS source_document (
                document_id TEXT PRIMARY KEY,
                issuer_id TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                source_revision INTEGER NOT NULL CHECK (source_revision > 0),
                supersedes_document_id TEXT REFERENCES source_document(document_id),
                bytes_sha256 TEXT NOT NULL,
                public_available_at_iso TEXT NOT NULL,
                public_available_us INTEGER NOT NULL,
                publication_order INTEGER,
                publication_order_evidence TEXT,
                CHECK ((publication_order IS NULL) = (publication_order_evidence IS NULL)),
                CHECK (supersedes_document_id IS NULL OR supersedes_document_id <> document_id),
                UNIQUE (issuer_id, source_ref, source_revision)
            );

            CREATE TABLE IF NOT EXISTS structured_anchor_set (
                anchor_set_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES source_document(document_id),
                issuer_id TEXT NOT NULL,
                anchor_set_sha256 TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                UNIQUE (document_id, anchor_set_sha256)
            );

            CREATE TABLE IF NOT EXISTS sealed_bundle (
                bundle_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES source_document(document_id),
                issuer_id TEXT NOT NULL,
                domain_type TEXT NOT NULL,
                scope TEXT NOT NULL,
                period_kind TEXT NOT NULL,
                period_start TEXT,
                period_end TEXT NOT NULL,
                currency TEXT NOT NULL,
                bundle_sha256 TEXT NOT NULL,
                bundle_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS verification_receipt (
                receipt_id TEXT PRIMARY KEY,
                bundle_id TEXT NOT NULL REFERENCES sealed_bundle(bundle_id),
                bundle_sha256 TEXT NOT NULL,
                ruleset_sha256 TEXT NOT NULL,
                overall_status TEXT NOT NULL CHECK (
                    overall_status IN ('PASS', 'NEEDS_REVIEW', 'QUARANTINED')
                ),
                report_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS bundle_release (
                release_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                release_id TEXT NOT NULL UNIQUE,
                bundle_id TEXT NOT NULL UNIQUE REFERENCES sealed_bundle(bundle_id),
                receipt_id TEXT NOT NULL REFERENCES verification_receipt(receipt_id),
                available_at_iso TEXT NOT NULL,
                available_us INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS release_withdrawal (
                release_id TEXT PRIMARY KEY REFERENCES bundle_release(release_id),
                withdrawn_at_iso TEXT NOT NULL,
                withdrawn_us INTEGER NOT NULL,
                reason TEXT NOT NULL,
                actor_id TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS dataset_snapshot (
                snapshot_id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                frozen_at_iso TEXT,
                manifest_hash TEXT
            );

            CREATE TABLE IF NOT EXISTS snapshot_member (
                snapshot_id TEXT NOT NULL REFERENCES dataset_snapshot(snapshot_id),
                release_id TEXT NOT NULL REFERENCES bundle_release(release_id),
                document_id TEXT NOT NULL,
                issuer_id TEXT NOT NULL,
                domain_type TEXT NOT NULL,
                period_end TEXT NOT NULL,
                scope TEXT NOT NULL,
                currency TEXT NOT NULL,
                PRIMARY KEY (
                    snapshot_id, document_id, issuer_id, domain_type, period_end, scope, currency
                ),
                UNIQUE (snapshot_id, release_id)
            );
            """
        )
        self._conn.commit()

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
    ) -> UUID:
        pub_dt = parse_aware_cutoff(public_available_at)
        pub_us = _to_utc_micros(pub_dt)
        if (publication_order is None) != (publication_order_evidence is None):
            raise LedgerError("PUBLICATION_ORDER_EVIDENCE_PAIR_REQUIRED")
        if supersedes_document_id is not None:
            sup_row = self._conn.execute(
                "SELECT issuer_id FROM source_document WHERE document_id = ?",
                (str(supersedes_document_id),),
            ).fetchone()
            if sup_row is None or sup_row["issuer_id"] != issuer_id:
                raise LedgerError("SUPERSEDES_REFERENCE_INVALID")

        # Enforce same-timestamp distinct source_ref publication_order requirement (INV-09 / BS019)
        conflict = self._conn.execute(
            """
            SELECT 1 FROM source_document
            WHERE issuer_id = ?
              AND public_available_us = ?
              AND source_ref <> ?
              AND (publication_order IS NULL OR ? IS NULL OR publication_order = ?)
            """,
            (issuer_id, pub_us, source_ref, publication_order, publication_order),
        ).fetchone()
        if conflict is not None:
            raise LedgerError("SOURCE_PUBLICATION_ORDER_CONFLICT")

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO source_document (
                    document_id, issuer_id, source_ref, source_revision, supersedes_document_id,
                    bytes_sha256, public_available_at_iso, public_available_us,
                    publication_order, publication_order_evidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(document_id),
                    issuer_id,
                    source_ref,
                    source_revision,
                    str(supersedes_document_id) if supersedes_document_id else None,
                    bytes_sha256,
                    _utc_iso(pub_dt),
                    pub_us,
                    publication_order,
                    publication_order_evidence,
                ),
            )
        return document_id

    def save_anchor_set(self, anchors: StructuredAnchorSet) -> str:
        digest = hashlib.sha256(contract_canonical_bytes(anchors)).hexdigest()
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO structured_anchor_set (
                    anchor_set_id, document_id, issuer_id, anchor_set_sha256, payload_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(anchors.anchor_set_id),
                    str(anchors.document_version_id),
                    anchors.issuer_id,
                    digest,
                    anchors.model_dump_json(),
                ),
            )
        return digest

    def seal_and_record_receipt(
        self,
        bundle: DimensionalFactBundle,
        report: GeneralizedVerificationReport,
    ) -> tuple[UUID, UUID, str]:
        bundle_sha = hashlib.sha256(contract_canonical_bytes(bundle)).hexdigest()
        if (
            report.bundle_version_id != bundle.bundle_version_id
            or report.document_version_id != bundle.document_version_id
            or report.bundle_sha256 != bundle_sha
        ):
            raise LedgerError("RECEIPT_BUNDLE_HASH_MISMATCH")

        src = self._conn.execute(
            "SELECT issuer_id FROM source_document WHERE document_id = ?",
            (str(bundle.document_version_id),),
        ).fetchone()
        if src is None or src["issuer_id"] != bundle.issuer_id:
            raise LedgerError("SOURCE_DOCUMENT_MISMATCH")

        receipt_id = uuid4()
        with self._conn:
            existing = self._conn.execute(
                "SELECT bundle_sha256 FROM sealed_bundle WHERE bundle_id = ?",
                (str(bundle.bundle_version_id),),
            ).fetchone()
            if existing is not None:
                if existing["bundle_sha256"] != bundle_sha:
                    raise LedgerError("SEALED_BUNDLE_IMMUTABLE")
            else:
                self._conn.execute(
                    """
                    INSERT INTO sealed_bundle (
                        bundle_id, document_id, issuer_id, domain_type, scope,
                        period_kind, period_start, period_end, currency,
                        bundle_sha256, bundle_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(bundle.bundle_version_id),
                        str(bundle.document_version_id),
                        bundle.issuer_id,
                        bundle.domain_type,
                        bundle.scope,
                        bundle.period_kind,
                        bundle.period_start.isoformat() if bundle.period_start else None,
                        bundle.period_end.isoformat(),
                        bundle.currency,
                        bundle_sha,
                        bundle.model_dump_json(),
                    ),
                )
            self._conn.execute(
                """
                INSERT INTO verification_receipt (
                    receipt_id, bundle_id, bundle_sha256,
                    ruleset_sha256, overall_status, report_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(receipt_id),
                    str(bundle.bundle_version_id),
                    bundle_sha,
                    report.ruleset_sha256,
                    report.overall_status,
                    report.model_dump_json(),
                ),
            )
        return bundle.bundle_version_id, receipt_id, bundle_sha

    def publish(
        self,
        bundle_id: UUID,
        receipt_id: UUID,
        *,
        available_at: str | datetime | None = None,
    ) -> LedgerReleaseRef:
        avail_dt = (
            parse_aware_cutoff(available_at) if available_at is not None else datetime.now(tz=UTC)
        )
        avail_us = _to_utc_micros(avail_dt)

        existing = self._conn.execute(
            """
            SELECT r.release_id, r.receipt_id, r.available_at_iso, b.document_id, b.bundle_sha256
            FROM bundle_release r
            JOIN sealed_bundle b ON b.bundle_id = r.bundle_id
            WHERE r.bundle_id = ?
            """,
            (str(bundle_id),),
        ).fetchone()
        if existing is not None:
            if existing["receipt_id"] != str(receipt_id):
                raise LedgerError("RELEASE_RECEIPT_CONFLICT")
            return LedgerReleaseRef(
                release_id=UUID(existing["release_id"]),
                bundle_id=bundle_id,
                receipt_id=receipt_id,
                document_id=UUID(existing["document_id"]),
                bundle_hash=existing["bundle_sha256"],
                available_at=datetime.fromisoformat(existing["available_at_iso"]),
            )

        rec = self._conn.execute(
            """
            SELECT v.overall_status, v.bundle_sha256, v.report_json,
                   b.document_id, b.bundle_sha256 AS sealed_sha, b.bundle_json
            FROM verification_receipt v
            JOIN sealed_bundle b ON b.bundle_id = v.bundle_id
            WHERE v.receipt_id = ? AND v.bundle_id = ?
            """,
            (str(receipt_id), str(bundle_id)),
        ).fetchone()
        if rec is None:
            raise LedgerError("PUBLISH_RECEIPT_NOT_FOUND")
        if rec["overall_status"] != "PASS" or rec["bundle_sha256"] != rec["sealed_sha"]:
            raise LedgerError("PUBLISH_RECEIPT_NOT_PASS")

        parsed_bundle = DimensionalFactBundle.model_validate_json(rec["bundle_json"])
        parsed_report = GeneralizedVerificationReport.model_validate_json(rec["report_json"])
        recomputed_sha = hashlib.sha256(contract_canonical_bytes(parsed_bundle)).hexdigest()
        if (
            recomputed_sha != rec["sealed_sha"]
            or parsed_report.overall_status != "PASS"
            or parsed_report.bundle_sha256 != recomputed_sha
        ):
            raise LedgerError("PUBLISH_INTEGRITY_RECHECK_FAILED")

        release_id = uuid4()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO bundle_release (
                    release_id, bundle_id, receipt_id, available_at_iso, available_us
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (str(release_id), str(bundle_id), str(receipt_id), _utc_iso(avail_dt), avail_us),
            )
        return LedgerReleaseRef(
            release_id=release_id,
            bundle_id=bundle_id,
            receipt_id=receipt_id,
            document_id=UUID(rec["document_id"]),
            bundle_hash=recomputed_sha,
            available_at=parse_aware_cutoff(_utc_iso(avail_dt)),
        )

    def withdraw(
        self,
        release_id: UUID,
        *,
        reason: str,
        actor_id: str,
        withdrawn_at: str | datetime | None = None,
    ) -> None:
        w_dt = (
            parse_aware_cutoff(withdrawn_at) if withdrawn_at is not None else datetime.now(tz=UTC)
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO release_withdrawal (
                    release_id, withdrawn_at_iso, withdrawn_us, reason, actor_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (str(release_id), _utc_iso(w_dt), _to_utc_micros(w_dt), reason, actor_id),
            )

    def create_frozen_snapshot(self, name: str, release_ids: Sequence[UUID]) -> tuple[UUID, str]:
        if not release_ids:
            raise LedgerError("EMPTY_SNAPSHOT_FORBIDDEN")
        snap_id = uuid4()
        payload_items: list[dict[str, str]] = []
        with self._conn:
            self._conn.execute(
                "INSERT INTO dataset_snapshot (snapshot_id, name) VALUES (?, ?)",
                (str(snap_id), name),
            )
            for rel_id in sorted(set(release_ids), key=str):
                withdrawn = self._conn.execute(
                    "SELECT 1 FROM release_withdrawal WHERE release_id = ?", (str(rel_id),)
                ).fetchone()
                if withdrawn is not None:
                    raise LedgerError("WITHDRAWN_RELEASE_IN_SNAPSHOT")
                row = self._conn.execute(
                    """
                    SELECT b.document_id, b.issuer_id, b.domain_type, b.period_end,
                           b.scope, b.currency, b.bundle_sha256
                    FROM bundle_release r
                    JOIN sealed_bundle b ON b.bundle_id = r.bundle_id
                    WHERE r.release_id = ?
                    """,
                    (str(rel_id),),
                ).fetchone()
                if row is None:
                    raise LedgerError("SNAPSHOT_RELEASE_NOT_FOUND")
                self._conn.execute(
                    """
                    INSERT INTO snapshot_member (
                        snapshot_id, release_id, document_id, issuer_id, domain_type,
                        period_end, scope, currency
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(snap_id),
                        str(rel_id),
                        row["document_id"],
                        row["issuer_id"],
                        row["domain_type"],
                        row["period_end"],
                        row["scope"],
                        row["currency"],
                    ),
                )
                payload_items.append(
                    {"release_id": str(rel_id), "bundle_hash": row["bundle_sha256"]}
                )
            manifest_hash = hashlib.sha256(
                json.dumps(payload_items, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            self._conn.execute(
                "UPDATE dataset_snapshot SET frozen_at_iso = ?, manifest_hash = ? "
                "WHERE snapshot_id = ?",
                (_utc_iso(datetime.now(tz=UTC)), manifest_hash, str(snap_id)),
            )
        return snap_id, manifest_hash

    def _select_winner(
        self,
        candidates: list[sqlite3.Row],
    ) -> sqlite3.Row | None:
        if not candidates:
            return None
        # Transitive supersedes_document_id lineage within cutoff-eligible set
        superseded_docs: set[str] = set()
        for r in candidates:
            curr = r["supersedes_document_id"]
            depth = 0
            while curr is not None and depth < 64:
                superseded_docs.add(curr)
                src = self._conn.execute(
                    "SELECT supersedes_document_id FROM source_document WHERE document_id = ?",
                    (curr,),
                ).fetchone()
                curr = src["supersedes_document_id"] if src else None
                depth += 1

        max_rev_by_ref: dict[str, int] = {}
        for r in candidates:
            ref = r["source_ref"]
            max_rev_by_ref[ref] = max(max_rev_by_ref.get(ref, 0), int(r["source_revision"]))

        unsuperseded = [
            r
            for r in candidates
            if r["document_id"] not in superseded_docs
            and int(r["source_revision"]) == max_rev_by_ref[r["source_ref"]]
        ]
        if not unsuperseded:
            return None

        top_pub_us = max(int(r["public_available_us"]) for r in unsuperseded)
        top_group = [r for r in unsuperseded if int(r["public_available_us"]) == top_pub_us]
        distinct_refs = {r["source_ref"] for r in top_group}
        if len(distinct_refs) > 1:
            orders = [r["publication_order"] for r in top_group]
            if any(o is None for o in orders) or len(set(orders)) != len(orders):
                raise LedgerError("UNRESOLVED_PUBLICATION_ORDER_CONFLICT")

        unsuperseded.sort(
            key=lambda r: (
                int(r["public_available_us"]),
                int(r["publication_order"] or 0),
                int(r["source_revision"]),
                int(r["available_us"]),
                int(r["release_seq"]),
            ),
            reverse=True,
        )
        return unsuperseded[0]

    def query_operational(
        self,
        *,
        issuer_id: str,
        domain_type: DomainType,
        period_end: date,
        cutoff: str | datetime,
        scope: Literal["consolidated", "parent"] = "consolidated",
    ) -> GeneralizedPITResult:
        cutoff_dt = parse_aware_cutoff(cutoff)
        cutoff_us = _to_utc_micros(cutoff_dt)
        rows = self._conn.execute(
            """
            SELECT r.release_seq, r.release_id, r.available_at_iso, r.available_us,
                   b.bundle_id, b.document_id, b.bundle_json,
                   v.report_json,
                   d.source_ref, d.source_revision, d.supersedes_document_id,
                   d.public_available_at_iso, d.public_available_us, d.publication_order
            FROM bundle_release r
            JOIN sealed_bundle b ON b.bundle_id = r.bundle_id
            JOIN verification_receipt v ON v.receipt_id = r.receipt_id
            JOIN source_document d ON d.document_id = b.document_id
            WHERE b.issuer_id = ?
              AND b.domain_type = ?
              AND b.period_end = ?
              AND b.scope = ?
              AND d.public_available_us <= ?
              AND r.available_us <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM release_withdrawal w
                  WHERE w.release_id = r.release_id AND w.withdrawn_us <= ?
              )
            """,
            (
                issuer_id,
                domain_type,
                period_end.isoformat(),
                scope,
                cutoff_us,
                cutoff_us,
                cutoff_us,
            ),
        ).fetchall()
        winner = self._select_winner(rows)
        if winner is None:
            return GeneralizedPITResult(
                mode="operational",
                issuer_id=issuer_id,
                domain_type=domain_type,
                period_end=period_end,
                cutoff=cutoff_dt,
                snapshot_id=None,
                document_id=None,
                bundle_id=None,
                release_id=None,
                public_available_at=None,
                available_at=None,
                bundle=None,
                verification_report=None,
            )
        return GeneralizedPITResult(
            mode="operational",
            issuer_id=issuer_id,
            domain_type=domain_type,
            period_end=period_end,
            cutoff=cutoff_dt,
            snapshot_id=None,
            document_id=UUID(winner["document_id"]),
            bundle_id=UUID(winner["bundle_id"]),
            release_id=UUID(winner["release_id"]),
            public_available_at=datetime.fromisoformat(winner["public_available_at_iso"]),
            available_at=datetime.fromisoformat(winner["available_at_iso"]),
            bundle=DimensionalFactBundle.model_validate_json(winner["bundle_json"]),
            verification_report=GeneralizedVerificationReport.model_validate_json(
                winner["report_json"]
            ),
        )

    def query_market(
        self,
        *,
        snapshot_id: UUID,
        issuer_id: str,
        domain_type: DomainType,
        period_end: date,
        cutoff: str | datetime,
        scope: Literal["consolidated", "parent"] = "consolidated",
    ) -> GeneralizedPITResult:
        cutoff_dt = parse_aware_cutoff(cutoff)
        cutoff_us = _to_utc_micros(cutoff_dt)
        snap = self._conn.execute(
            "SELECT frozen_at_iso FROM dataset_snapshot WHERE snapshot_id = ?",
            (str(snapshot_id),),
        ).fetchone()
        if snap is None or snap["frozen_at_iso"] is None:
            raise LedgerError("FROZEN_SNAPSHOT_REQUIRED")

        rows = self._conn.execute(
            """
            SELECT r.release_seq, r.release_id, r.available_at_iso, r.available_us,
                   b.bundle_id, b.document_id, b.bundle_json,
                   v.report_json,
                   d.source_ref, d.source_revision, d.supersedes_document_id,
                   d.public_available_at_iso, d.public_available_us, d.publication_order
            FROM snapshot_member m
            JOIN bundle_release r ON r.release_id = m.release_id
            JOIN sealed_bundle b ON b.bundle_id = r.bundle_id
            JOIN verification_receipt v ON v.receipt_id = r.receipt_id
            JOIN source_document d ON d.document_id = b.document_id
            WHERE m.snapshot_id = ?
              AND b.issuer_id = ?
              AND b.domain_type = ?
              AND b.period_end = ?
              AND b.scope = ?
              AND d.public_available_us <= ?
            """,
            (str(snapshot_id), issuer_id, domain_type, period_end.isoformat(), scope, cutoff_us),
        ).fetchall()
        winner = self._select_winner(rows)
        if winner is None:
            return GeneralizedPITResult(
                mode="market",
                issuer_id=issuer_id,
                domain_type=domain_type,
                period_end=period_end,
                cutoff=cutoff_dt,
                snapshot_id=snapshot_id,
                document_id=None,
                bundle_id=None,
                release_id=None,
                public_available_at=None,
                available_at=None,
                bundle=None,
                verification_report=None,
            )
        return GeneralizedPITResult(
            mode="market",
            issuer_id=issuer_id,
            domain_type=domain_type,
            period_end=period_end,
            cutoff=cutoff_dt,
            snapshot_id=snapshot_id,
            document_id=UUID(winner["document_id"]),
            bundle_id=UUID(winner["bundle_id"]),
            release_id=UUID(winner["release_id"]),
            public_available_at=datetime.fromisoformat(winner["public_available_at_iso"]),
            available_at=datetime.fromisoformat(winner["available_at_iso"]),
            bundle=DimensionalFactBundle.model_validate_json(winner["bundle_json"]),
            verification_report=GeneralizedVerificationReport.model_validate_json(
                winner["report_json"]
            ),
        )
