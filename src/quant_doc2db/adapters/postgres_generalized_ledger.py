"""PostgreSQL 17 implementation of `GeneralizedLedgerPort` (0005 + 0006 tables).

Provides strict API, invariant, and error-code parity with `SqliteLedger` so SDK and CLI
callers can switch between zero-Docker SQLite and production multi-connection PostgreSQL 17
simply by supplying a DSN.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import psycopg
from psycopg.types.json import Jsonb

from quant_doc2db.adapters.sqlite_ledger import (
    GeneralizedPITResult,
    LedgerError,
    LedgerReleaseRef,
)
from quant_doc2db.application.contracts import contract_canonical_bytes
from quant_doc2db.application.database import Connection, transaction
from quant_doc2db.application.query import parse_aware_cutoff
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    DomainType,
    GeneralizedVerificationReport,
    NormalizedItemRecord,
    StructuredAnchorSet,
)


def _to_utc_micros(dt: datetime) -> int:
    aware = parse_aware_cutoff(dt)
    return int(aware.astimezone(UTC).timestamp() * 1_000_000)


class PostgresGeneralizedLedger:
    """PostgreSQL 17 generalized ledger backed by 0005 & 0006 append-only tables."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def close(self) -> None:
        return None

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
        if (publication_order is None) != (publication_order_evidence is None):
            raise LedgerError("PUBLICATION_ORDER_EVIDENCE_PAIR_REQUIRED")

        meta_sha = hashlib.sha256(
            json.dumps(
                {
                    "document_id": str(document_id),
                    "issuer_id": issuer_id,
                    "source_ref": source_ref,
                    "source_revision": source_revision,
                    "public_available_at": pub_dt.astimezone(UTC).isoformat(),
                    "supersedes": str(supersedes_document_id) if supersedes_document_id else None,
                    "publication_order": publication_order,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with transaction(self._dsn) as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO source_document (
                        document_id, issuer_id, source_ref, source_revision,
                        supersedes_document_id, bytes_sha256, metadata_sha256, object_uri,
                        published_raw, published_precision, public_available_at, received_at,
                        publication_order, publication_order_evidence
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, 'timestamp', %s, clock_timestamp(), %s, %s
                    )
                    ON CONFLICT (document_id) DO NOTHING
                    """,
                    (
                        document_id,
                        issuer_id,
                        source_ref,
                        source_revision,
                        supersedes_document_id,
                        bytes_sha256,
                        meta_sha,
                        f"sha256:{bytes_sha256}",
                        pub_dt.astimezone(UTC).isoformat(),
                        pub_dt,
                        publication_order,
                        publication_order_evidence,
                    ),
                )
            except psycopg.errors.RaiseException as exc:
                msg = str(exc)
                if "same-timestamp sources require distinct publication_order" in msg:
                    raise LedgerError("SOURCE_PUBLICATION_ORDER_CONFLICT") from None
                if "supersedes_document_id" in msg:
                    raise LedgerError("SUPERSEDES_REFERENCE_INVALID") from None
                raise LedgerError("SOURCE_REGISTRATION_FAILED") from None
            except psycopg.IntegrityError as exc:
                raise LedgerError("SOURCE_REGISTRATION_CONFLICT") from exc

            row = conn.execute(
                "SELECT issuer_id, bytes_sha256 FROM source_document WHERE document_id = %s",
                (document_id,),
            ).fetchone()
            if row != {"issuer_id": issuer_id, "bytes_sha256": bytes_sha256}:
                raise LedgerError("SOURCE_VERSION_CONFLICT")
        return document_id

    def save_anchor_set(self, anchors: StructuredAnchorSet) -> str:
        digest = hashlib.sha256(contract_canonical_bytes(anchors)).hexdigest()
        with transaction(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO structured_anchor_set (
                    anchor_set_id, document_id, issuer_id, source_kind,
                    currency, anchor_set_sha256, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (document_id, anchor_set_sha256) DO NOTHING
                """,
                (
                    anchors.anchor_set_id,
                    anchors.document_version_id,
                    anchors.issuer_id,
                    anchors.source_kind,
                    anchors.currency,
                    digest,
                    Jsonb(anchors.model_dump(mode="json")),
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

        norm_map: dict[str, NormalizedItemRecord] = {
            it.item_id: it for it in report.normalized_items
        }
        receipt_id = uuid4()

        with transaction(self._dsn) as conn:
            src = conn.execute(
                "SELECT issuer_id FROM source_document WHERE document_id = %s",
                (bundle.document_version_id,),
            ).fetchone()
            if src is None or src["issuer_id"] != bundle.issuer_id:
                raise LedgerError("SOURCE_DOCUMENT_MISMATCH")

            existing_b = conn.execute(
                "SELECT raw_bundle_sha256, bundle_hash "
                "FROM generalized_bundle WHERE bundle_id = %s",
                (bundle.bundle_version_id,),
            ).fetchone()
            if existing_b is not None:
                if existing_b["raw_bundle_sha256"] != bundle_sha:
                    raise LedgerError("SEALED_BUNDLE_IMMUTABLE")
                db_bundle_hash = str(existing_b["bundle_hash"])
            else:
                # Ensure a deterministic single-worker processing_run exists for this bundle
                fp = hashlib.sha256(
                    f"generalized_run:{bundle.document_version_id}:{bundle_sha}:{report.ruleset_sha256}".encode()
                ).hexdigest()
                run_id = uuid5(NAMESPACE_URL, f"quant-doc2db:gen-run:{fp}")
                conn.execute(
                    """
                    INSERT INTO processing_run (
                        run_id, document_id, processing_fingerprint, manifest, state, execution_mode
                    ) VALUES (%s, %s, %s, %s, 'RUNNING', 'single_worker')
                    ON CONFLICT (processing_fingerprint) DO NOTHING
                    """,
                    (
                        run_id,
                        bundle.document_version_id,
                        fp,
                        Jsonb(
                            {
                                "mode": "structured_anchored",
                                "ruleset_sha256": report.ruleset_sha256,
                                "bundle_sha256": bundle_sha,
                            }
                        ),
                    ),
                )
                run_row = conn.execute(
                    "SELECT run_id FROM processing_run WHERE processing_fingerprint = %s",
                    (fp,),
                ).fetchone()
                assert run_row is not None
                actual_run_id = UUID(str(run_row["run_id"]))

                conn.execute(
                    """
                    INSERT INTO generalized_bundle (
                        bundle_id, run_id, document_id, issuer_id, domain_type, scope,
                        period_kind, period_start, period_end, currency, raw_unit,
                        candidate_revision, parent_bundle_id, raw_bundle_sha256, bundle_payload
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s)
                    """,
                    (
                        bundle.bundle_version_id,
                        actual_run_id,
                        bundle.document_version_id,
                        bundle.issuer_id,
                        bundle.domain_type,
                        bundle.scope,
                        bundle.period_kind,
                        bundle.period_start,
                        bundle.period_end,
                        bundle.currency,
                        bundle.raw_unit,
                        None,
                        bundle_sha,
                        Jsonb(bundle.model_dump(mode="json")),
                    ),
                )

                for obs in bundle.observations:
                    n_rec = norm_map.get(obs.item_id)
                    ev_payload = {
                        "cells": [c.model_dump(mode="json") for c in obs.cell_evidence],
                        "spans": [s.model_dump(mode="json") for s in obs.span_evidence],
                        "sign_spans": [s.model_dump(mode="json") for s in obs.sign_evidence],
                    }
                    is_obs = (
                        n_rec is not None
                        and n_rec.value_status == "observed"
                        and n_rec.normalized_value is not None
                    )
                    conn.execute(
                        """
                        INSERT INTO dimensional_observation (
                            bundle_id, document_id, item_id, metric_id, semantic_role,
                            member_key, member_label, value_status, raw_numeric_text,
                            sign_convention, sign_multiplier, normalized_value, unit_scale,
                            display_decimals, reported_quantum, rounding_error_bound,
                            evidence, missing_reason
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s
                        )
                        """,
                        (
                            bundle.bundle_version_id,
                            bundle.document_version_id,
                            obs.item_id,
                            obs.metric_id,
                            obs.semantic_role,
                            obs.member_key,
                            obs.member_label,
                            n_rec.value_status if n_rec else obs.value_status,
                            obs.raw_value if is_obs else None,
                            obs.sign_convention,
                            n_rec.sign_multiplier if is_obs and n_rec else None,
                            n_rec.normalized_value if is_obs and n_rec else None,
                            n_rec.unit_scale if is_obs and n_rec else None,
                            n_rec.display_decimals if is_obs and n_rec else None,
                            n_rec.quantum if is_obs and n_rec else None,
                            n_rec.rounding_error_bound if is_obs and n_rec else None,
                            Jsonb(ev_payload),
                            None
                            if is_obs
                            else (
                                (n_rec.missing_reason if n_rec else None)
                                or obs.missing_reason
                                or "NON_OBSERVED"
                            ),
                        ),
                    )

                for sf in bundle.semantic_findings:
                    conn.execute(
                        """
                        INSERT INTO semantic_finding (
                            bundle_id, document_id, finding_id, category, subject,
                            direction, claim_text, referenced_metrics, grounded_spans
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            bundle.bundle_version_id,
                            bundle.document_version_id,
                            sf.finding_id,
                            sf.category,
                            sf.subject,
                            sf.direction,
                            sf.claim_text,
                            list(sf.referenced_metrics),
                            Jsonb([sp.model_dump(mode="json") for sp in sf.grounded_spans]),
                        ),
                    )

                sealed = conn.execute(
                    "SELECT seal_generalized_bundle(%s) AS h",
                    (bundle.bundle_version_id,),
                ).fetchone()
                assert sealed is not None
                db_bundle_hash = str(sealed["h"])

            conn.execute(
                """
                INSERT INTO generalized_receipt (
                    receipt_id, bundle_id, bundle_hash, ruleset_hash,
                    overall_status, grounding_verified, report
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    receipt_id,
                    bundle.bundle_version_id,
                    db_bundle_hash,
                    report.ruleset_sha256,
                    report.overall_status,
                    report.grounding_state == "PASS",
                    Jsonb(report.model_dump(mode="json")),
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
        with transaction(self._dsn) as conn:
            existing = conn.execute(
                """
                SELECT r.release_id, r.receipt_id, r.available_at,
                       b.document_id, b.raw_bundle_sha256
                FROM generalized_release r
                JOIN generalized_bundle b ON b.bundle_id = r.bundle_id
                WHERE r.bundle_id = %s
                """,
                (bundle_id,),
            ).fetchone()
            if existing is not None:
                if UUID(str(existing["receipt_id"])) != receipt_id:
                    raise LedgerError("RELEASE_RECEIPT_CONFLICT")
                return LedgerReleaseRef(
                    release_id=UUID(str(existing["release_id"])),
                    bundle_id=bundle_id,
                    receipt_id=receipt_id,
                    document_id=UUID(str(existing["document_id"])),
                    bundle_hash=str(existing["raw_bundle_sha256"]),
                    available_at=existing["available_at"],
                )

            rec = conn.execute(
                """
                SELECT v.overall_status, v.grounding_verified, v.bundle_hash, v.report,
                       b.document_id, b.bundle_hash AS sealed_hash,
                       b.raw_bundle_sha256, b.bundle_payload
                FROM generalized_receipt v
                JOIN generalized_bundle b ON b.bundle_id = v.bundle_id
                WHERE v.receipt_id = %s AND v.bundle_id = %s
                """,
                (receipt_id, bundle_id),
            ).fetchone()
            if rec is None:
                raise LedgerError("PUBLISH_RECEIPT_NOT_FOUND")
            if (
                rec["overall_status"] != "PASS"
                or not rec["grounding_verified"]
                or rec["bundle_hash"] != rec["sealed_hash"]
            ):
                raise LedgerError("PUBLISH_RECEIPT_NOT_PASS")

            parsed_bundle = DimensionalFactBundle.model_validate_json(
                json.dumps(rec["bundle_payload"])
            )
            parsed_report = GeneralizedVerificationReport.model_validate_json(
                json.dumps(rec["report"])
            )
            recomputed_sha = hashlib.sha256(contract_canonical_bytes(parsed_bundle)).hexdigest()
            if (
                recomputed_sha != rec["raw_bundle_sha256"]
                or parsed_report.overall_status != "PASS"
                or parsed_report.bundle_sha256 != recomputed_sha
            ):
                raise LedgerError("PUBLISH_INTEGRITY_RECHECK_FAILED")

            release_id = uuid4()
            inserted = conn.execute(
                """
                INSERT INTO generalized_release (release_id, bundle_id, receipt_id, available_at)
                VALUES (%s, %s, %s, %s)
                RETURNING available_at
                """,
                (release_id, bundle_id, receipt_id, avail_dt),
            ).fetchone()
            assert inserted is not None
            return LedgerReleaseRef(
                release_id=release_id,
                bundle_id=bundle_id,
                receipt_id=receipt_id,
                document_id=UUID(str(rec["document_id"])),
                bundle_hash=recomputed_sha,
                available_at=inserted["available_at"],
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
        with transaction(self._dsn) as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO generalized_release_withdrawal (
                        release_id, withdrawn_at, reason, actor_id
                    ) VALUES (%s, %s, %s, %s)
                    """,
                    (release_id, w_dt, reason, actor_id),
                )
            except (psycopg.errors.RaiseException, psycopg.IntegrityError) as exc:
                raise LedgerError("RELEASE_WITHDRAWAL_FAILED") from exc

    def create_frozen_snapshot(self, name: str, release_ids: Sequence[UUID]) -> tuple[UUID, str]:
        if not release_ids:
            raise LedgerError("EMPTY_SNAPSHOT_FORBIDDEN")
        snap_id = uuid4()
        with transaction(self._dsn) as conn:
            try:
                conn.execute(
                    "INSERT INTO generalized_snapshot (snapshot_id, name) VALUES (%s, %s)",
                    (snap_id, name),
                )
                for rel_id in sorted(set(release_ids), key=str):
                    row = conn.execute(
                        """
                        SELECT b.document_id, b.issuer_id, b.domain_type, b.period_end,
                               b.scope, b.currency
                        FROM generalized_release r
                        JOIN generalized_bundle b ON b.bundle_id = r.bundle_id
                        WHERE r.release_id = %s
                        """,
                        (rel_id,),
                    ).fetchone()
                    if row is None:
                        raise LedgerError("SNAPSHOT_RELEASE_NOT_FOUND")
                    conn.execute(
                        """
                        INSERT INTO generalized_snapshot_member (
                            snapshot_id, release_id, document_id, issuer_id,
                            domain_type, period_end, scope, currency
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            snap_id,
                            rel_id,
                            row["document_id"],
                            row["issuer_id"],
                            row["domain_type"],
                            row["period_end"],
                            row["scope"],
                            row["currency"],
                        ),
                    )
                frozen_row = conn.execute(
                    "SELECT freeze_generalized_snapshot(%s) AS manifest_hash",
                    (snap_id,),
                ).fetchone()
                assert frozen_row is not None
                return snap_id, str(frozen_row["manifest_hash"])
            except psycopg.errors.RaiseException as exc:
                if "withdrawn release" in str(exc):
                    raise LedgerError("WITHDRAWN_RELEASE_IN_SNAPSHOT") from None
                raise LedgerError("SNAPSHOT_FREEZE_FAILED") from None
            except psycopg.IntegrityError as exc:
                raise LedgerError("SNAPSHOT_FREEZE_CONFLICT") from exc

    @staticmethod
    def _select_winner(
        conn: Connection,
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        if not candidates:
            return None
        superseded_docs: set[UUID] = set()
        for r in candidates:
            curr = r["supersedes_document_id"]
            depth = 0
            while curr is not None and depth < 64:
                superseded_docs.add(UUID(str(curr)))
                src = conn.execute(
                    "SELECT supersedes_document_id FROM source_document WHERE document_id = %s",
                    (curr,),
                ).fetchone()
                curr = src["supersedes_document_id"] if src else None
                depth += 1

        max_rev_by_ref: dict[str, int] = {}
        for r in candidates:
            ref = str(r["source_ref"])
            max_rev_by_ref[ref] = max(max_rev_by_ref.get(ref, 0), int(r["source_revision"]))

        unsuperseded = [
            r
            for r in candidates
            if UUID(str(r["document_id"])) not in superseded_docs
            and int(r["source_revision"]) == max_rev_by_ref[str(r["source_ref"])]
        ]
        if not unsuperseded:
            return None

        top_pub_us = max(_to_utc_micros(r["public_available_at"]) for r in unsuperseded)
        top_group = [
            r for r in unsuperseded if _to_utc_micros(r["public_available_at"]) == top_pub_us
        ]
        distinct_refs = {str(r["source_ref"]) for r in top_group}
        if len(distinct_refs) > 1:
            orders = [r["publication_order"] for r in top_group]
            if any(o is None for o in orders) or len(set(orders)) != len(orders):
                raise LedgerError("UNRESOLVED_PUBLICATION_ORDER_CONFLICT")

        unsuperseded.sort(
            key=lambda r: (
                _to_utc_micros(r["public_available_at"]),
                int(r["publication_order"] or 0),
                int(r["source_revision"]),
                _to_utc_micros(r["available_at"]),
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
        with transaction(self._dsn, isolation="REPEATABLE READ") as conn:
            rows = conn.execute(
                """
                SELECT r.release_seq, r.release_id, r.available_at,
                       b.bundle_id, b.document_id, b.bundle_payload,
                       v.report,
                       d.source_ref, d.source_revision, d.supersedes_document_id,
                       d.public_available_at, d.publication_order
                FROM generalized_release r
                JOIN generalized_bundle b ON b.bundle_id = r.bundle_id
                JOIN generalized_receipt v
                  ON v.receipt_id = r.receipt_id AND v.bundle_id = r.bundle_id
                JOIN source_document d ON d.document_id = b.document_id
                WHERE b.issuer_id = %s
                  AND b.domain_type = %s
                  AND b.period_end = %s
                  AND b.scope = %s
                  AND d.public_available_at <= %s
                  AND r.available_at <= %s
                  AND NOT EXISTS (
                      SELECT 1 FROM generalized_release_withdrawal w
                      WHERE w.release_id = r.release_id AND w.withdrawn_at <= %s
                  )
                """,
                (issuer_id, domain_type, period_end, scope, cutoff_dt, cutoff_dt, cutoff_dt),
            ).fetchall()
            winner = self._select_winner(conn, rows)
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
                document_id=UUID(str(winner["document_id"])),
                bundle_id=UUID(str(winner["bundle_id"])),
                release_id=UUID(str(winner["release_id"])),
                public_available_at=winner["public_available_at"],
                available_at=winner["available_at"],
                bundle=DimensionalFactBundle.model_validate_json(
                    json.dumps(winner["bundle_payload"])
                ),
                verification_report=GeneralizedVerificationReport.model_validate_json(
                    json.dumps(winner["report"])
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
        with transaction(self._dsn, isolation="REPEATABLE READ") as conn:
            snap = conn.execute(
                "SELECT frozen_at FROM generalized_snapshot WHERE snapshot_id = %s",
                (snapshot_id,),
            ).fetchone()
            if snap is None or snap["frozen_at"] is None:
                raise LedgerError("FROZEN_SNAPSHOT_REQUIRED")

            rows = conn.execute(
                """
                SELECT r.release_seq, r.release_id, r.available_at,
                       b.bundle_id, b.document_id, b.bundle_payload,
                       v.report,
                       d.source_ref, d.source_revision, d.supersedes_document_id,
                       d.public_available_at, d.publication_order
                FROM generalized_snapshot_member m
                JOIN generalized_release r ON r.release_id = m.release_id
                JOIN generalized_bundle b ON b.bundle_id = r.bundle_id
                JOIN generalized_receipt v
                  ON v.receipt_id = r.receipt_id AND v.bundle_id = r.bundle_id
                JOIN source_document d ON d.document_id = b.document_id
                WHERE m.snapshot_id = %s
                  AND b.issuer_id = %s
                  AND b.domain_type = %s
                  AND b.period_end = %s
                  AND b.scope = %s
                  AND d.public_available_at <= %s
                """,
                (snapshot_id, issuer_id, domain_type, period_end, scope, cutoff_dt),
            ).fetchall()
            winner = self._select_winner(conn, rows)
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
                document_id=UUID(str(winner["document_id"])),
                bundle_id=UUID(str(winner["bundle_id"])),
                release_id=UUID(str(winner["release_id"])),
                public_available_at=winner["public_available_at"],
                available_at=winner["available_at"],
                bundle=DimensionalFactBundle.model_validate_json(
                    json.dumps(winner["bundle_payload"])
                ),
                verification_report=GeneralizedVerificationReport.model_validate_json(
                    json.dumps(winner["report"])
                ),
            )
