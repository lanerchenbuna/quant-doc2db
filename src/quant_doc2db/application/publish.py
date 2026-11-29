"""Trusted idempotent Publisher: verifies sealed bundle + real PASS GateReport before release."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import psycopg
from pydantic import AwareDatetime, ValidationError

from quant_doc2db.application.contracts import parse_contract
from quant_doc2db.application.database import Connection, DatabaseError, transaction
from quant_doc2db.contracts.candidate import RawCandidate
from quant_doc2db.contracts.common import Contract, Digest
from quant_doc2db.contracts.errors import ErrorCode, ErrorReport
from quant_doc2db.contracts.reports import GateReport, NormalizationResult
from quant_doc2db.ports.object_store import ObjectStore
from quant_doc2db.validation.compiler import CompiledRuleSet
from quant_doc2db.validation.evaluator import RuleEvaluator
from quant_doc2db.validation.evidence import VALIDATOR_VERSION


class PublishError(Exception):
    def __init__(
        self,
        error_code: ErrorCode,
        reason_code: str,
        *,
        retryable: bool = False,
        document_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self.report = ErrorReport(
            error_code=error_code,
            stage="publish",
            retryable=retryable,
            document_id=document_id,
            run_id=run_id,
            reason_code=reason_code,
        )
        super().__init__(reason_code)


class ReleaseRef(Contract):
    schema_version: Literal["release_ref.v1"] = "release_ref.v1"
    release_id: UUID
    bundle_id: UUID
    receipt_id: UUID
    document_id: UUID
    bundle_hash: Digest
    ruleset_hash: Digest
    available_at: AwareDatetime
    release_seq: int


class Publisher:
    """Trusted publication boundary accepting only (bundle_id, receipt_id) (DESIGN §9.3)."""

    def __init__(
        self,
        dsn: str,
        store: ObjectStore,
        ruleset: CompiledRuleSet,
        *,
        post_insert_hook: Callable[[Connection, UUID], None] | None = None,
        post_commit_hook: Callable[[UUID], None] | None = None,
    ) -> None:
        self._dsn = dsn
        self._store = store
        self._ruleset = ruleset
        self._post_insert_hook = post_insert_hook
        self._post_commit_hook = post_commit_hook

    def _verify_sealed_receipt_in_tx(
        self,
        conn: Connection,
        bundle: dict[str, Any],
        receipt_id: UUID,
    ) -> tuple[dict[str, Any], GateReport]:
        bundle_id: UUID = bundle["bundle_id"]
        if bundle["sealed_at"] is None or bundle["bundle_hash"] is None:
            raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_BUNDLE_NOT_SEALED")

        receipt = conn.execute(
            "SELECT * FROM validation_receipt WHERE receipt_id=%s AND bundle_id=%s",
            (receipt_id, bundle_id),
        ).fetchone()
        if receipt is None:
            raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_RECEIPT_NOT_FOUND")
        if (
            receipt["overall_status"] != "PASS"
            or receipt["hard_fail_count"] != 0
            or receipt["unknown_count"] != 0
            or not receipt["evidence_verified"]
            or receipt["bundle_hash"] != bundle["bundle_hash"]
        ):
            raise PublishError(ErrorCode.HARD_RULE_FAILED, "PUBLISH_RECEIPT_NOT_PASS")
        if receipt["ruleset_hash"] != self._ruleset.ruleset_sha256:
            raise PublishError(ErrorCode.CONFIG_INVALID, "PUBLISH_RULESET_HASH_MISMATCH")
        if receipt["validator_version"] != VALIDATOR_VERSION:
            raise PublishError(ErrorCode.CONTRACT_INVALID, "PUBLISH_UNTRUSTED_VALIDATOR_VERSION")

        run = conn.execute(
            "SELECT state,manifest FROM processing_run WHERE run_id=%s",
            (bundle["run_id"],),
        ).fetchone()
        if run is None or run["state"] != "SUCCEEDED":
            raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_RUN_NOT_SUCCEEDED")

        b_input = conn.execute(
            "SELECT * FROM bundle_input WHERE bundle_id=%s",
            (bundle_id,),
        ).fetchone()
        if b_input is None:
            raise PublishError(ErrorCode.CONTRACT_INVALID, "PUBLISH_BUNDLE_INPUT_MISSING")

        try:
            gate_report = GateReport.model_validate_json(json.dumps(receipt["report"]))
        except ValidationError as exc:
            raise PublishError(ErrorCode.CONTRACT_INVALID, "PUBLISH_INVALID_GATE_REPORT") from exc

        if (
            gate_report.overall_status != "PASS"
            or gate_report.rule_version != self._ruleset.rule_version
            or gate_report.candidate_sha256 != b_input["candidate_sha256"]
            or gate_report.document_version_id != bundle["document_id"]
        ):
            raise PublishError(ErrorCode.CONTRACT_INVALID, "PUBLISH_GATE_REPORT_BINDING_MISMATCH")

        raw_candidate = parse_contract(self._store.get_bytes(b_input["candidate_sha256"]))
        norm_result = parse_contract(self._store.get_bytes(b_input["normalization_sha256"]))
        if not isinstance(raw_candidate, RawCandidate) or not isinstance(
            norm_result, NormalizationResult
        ):
            raise PublishError(ErrorCode.OBJECT_INTEGRITY_FAILED, "PUBLISH_STORED_INPUT_INVALID")

        # Re-verify sealed PostgreSQL facts against stored NormalizationResult AND recompute rules.
        db_facts = conn.execute(
            "SELECT * FROM fact_observation WHERE bundle_id=%s",
            (bundle_id,),
        ).fetchall()
        if len(db_facts) != len(norm_result.fields):
            raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_FACT_COUNT_MISMATCH")
        required_totals_observed = 0
        for row in db_facts:
            fid = row["field_id"]
            expected_obs = norm_result.fields.get(fid)
            if expected_obs is None:
                raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_FACT_FIELD_MISMATCH")
            db_val = (
                Decimal(str(row["normalized_value"]))
                if row["normalized_value"] is not None
                else None
            )
            if (
                row["value_status"] != expected_obs.value_status
                or row["raw_numeric_text"] != expected_obs.raw_value
                or row["raw_unit"] != expected_obs.raw_unit
                or db_val != expected_obs.normalized_value
            ):
                raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_FACT_VALUE_MISMATCH")
            if (
                fid in {"total_assets", "total_liabilities", "total_equity"}
                and row["value_status"] == "observed"
            ):
                required_totals_observed += 1
        if required_totals_observed != 3:
            raise PublishError(ErrorCode.HARD_RULE_FAILED, "PUBLISH_REQUIRED_TOTALS_MISSING")

        seal_row = conn.execute("SELECT seal_bundle(%s) AS h", (bundle_id,)).fetchone()
        if seal_row is None or seal_row["h"] != bundle["bundle_hash"]:
            raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_SEAL_HASH_MISMATCH")

        recomputed_rules = RuleEvaluator.evaluate(
            raw_candidate,
            norm_result,
            self._ruleset,
        )
        if any(r.state not in {"PASS", "NOT_APPLICABLE"} for r in recomputed_rules):
            raise PublishError(ErrorCode.HARD_RULE_FAILED, "PUBLISH_RULE_RECHECK_FAILED")

        return receipt, gate_report

    @staticmethod
    def _to_release_ref(
        release_row: dict[str, Any],
        bundle_row: dict[str, Any],
        receipt_row: dict[str, Any],
    ) -> ReleaseRef:
        return ReleaseRef(
            release_id=release_row["release_id"],
            bundle_id=bundle_row["bundle_id"],
            receipt_id=release_row["receipt_id"],
            document_id=bundle_row["document_id"],
            bundle_hash=bundle_row["bundle_hash"],
            ruleset_hash=receipt_row["ruleset_hash"],
            available_at=release_row["available_at"],
            release_seq=int(release_row["release_seq"]),
        )

    def _readback_after_uncertain_commit(
        self, bundle_id: UUID, receipt_id: UUID
    ) -> ReleaseRef | None:
        try:
            with transaction(self._dsn) as conn:
                rel = conn.execute(
                    "SELECT * FROM statement_release WHERE bundle_id=%s",
                    (bundle_id,),
                ).fetchone()
                if rel is None:
                    return None
                if rel["receipt_id"] != receipt_id:
                    raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_RECEIPT_CONFLICT")
                bundle = conn.execute(
                    "SELECT * FROM statement_bundle WHERE bundle_id=%s",
                    (bundle_id,),
                ).fetchone()
                receipt = conn.execute(
                    "SELECT * FROM validation_receipt WHERE receipt_id=%s AND bundle_id=%s",
                    (receipt_id, bundle_id),
                ).fetchone()
                if bundle is None or receipt is None:
                    raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_READBACK_INCOMPLETE")
                return self._to_release_ref(rel, bundle, receipt)
        except DatabaseError as exc:
            raise PublishError(
                ErrorCode.PUBLISH_OUTCOME_UNKNOWN,
                "PUBLISH_COMMIT_OUTCOME_UNKNOWN",
                retryable=True,
            ) from exc

    def publish(self, bundle_id: UUID, receipt_id: UUID) -> ReleaseRef:
        try:
            created_ref: ReleaseRef | None = None
            with transaction(self._dsn) as conn:
                bundle = conn.execute(
                    "SELECT * FROM statement_bundle WHERE bundle_id=%s FOR UPDATE",
                    (bundle_id,),
                ).fetchone()
                if bundle is None:
                    raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_BUNDLE_NOT_FOUND")

                existing = conn.execute(
                    "SELECT * FROM statement_release WHERE bundle_id=%s",
                    (bundle_id,),
                ).fetchone()
                if existing is not None:
                    if existing["receipt_id"] != receipt_id:
                        raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_RECEIPT_CONFLICT")
                    receipt, _ = self._verify_sealed_receipt_in_tx(conn, bundle, receipt_id)
                    return self._to_release_ref(existing, bundle, receipt)

                receipt, _ = self._verify_sealed_receipt_in_tx(conn, bundle, receipt_id)
                new_release_id = uuid4()
                try:
                    conn.execute(
                        "INSERT INTO statement_release(release_id,bundle_id,receipt_id) "
                        "VALUES (%s,%s,%s)",
                        (new_release_id, bundle_id, receipt_id),
                    )
                except psycopg.errors.RaiseException as exc:
                    raise PublishError(
                        ErrorCode.STORAGE_FAILED,
                        "PUBLISH_GUARD_REJECTED",
                    ) from exc
                if self._post_insert_hook is not None:
                    self._post_insert_hook(conn, new_release_id)
                inserted = conn.execute(
                    "SELECT * FROM statement_release WHERE release_id=%s",
                    (new_release_id,),
                ).fetchone()
                if inserted is None:
                    raise PublishError(ErrorCode.STORAGE_FAILED, "PUBLISH_INSERT_MISSING")
                created_ref = self._to_release_ref(inserted, bundle, receipt)

            if self._post_commit_hook is not None:
                self._post_commit_hook(bundle_id)
            assert created_ref is not None
            return created_ref
        except (DatabaseError, psycopg.OperationalError) as exc:
            recovered = self._readback_after_uncertain_commit(bundle_id, receipt_id)
            if recovered is not None:
                return recovered
            if isinstance(exc, DatabaseError):
                raise
            raise PublishError(
                ErrorCode.DB_TRANSIENT,
                "PUBLISH_TRANSIENT_FAILURE",
                retryable=True,
            ) from exc
