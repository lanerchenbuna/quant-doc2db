"""M1 manual_fixture pipeline (normalize -> validate -> seal -> receipt) and inspection."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from quant_doc2db.adapters.repository import PostgresRepository
from quant_doc2db.application.contracts import (
    ContractError,
    check_candidate_ir,
    parse_contract,
)
from quant_doc2db.application.database import DatabaseError, transaction
from quant_doc2db.application.query import _restore_money_scale
from quant_doc2db.contracts.candidate import RawCandidate
from quant_doc2db.contracts.common import Contract, Digest, FieldId, Text
from quant_doc2db.contracts.ir import DocumentIR
from quant_doc2db.contracts.reports import NormalizationResult
from quant_doc2db.contracts.storage import CandidateWrite, ProcessingManifest
from quant_doc2db.normalization.normalizer import (
    ALIAS_VERSION,
    NORMALIZATION_VERSION,
    Normalizer,
)
from quant_doc2db.ports.object_store import ObjectStore
from quant_doc2db.validation.compiler import CompiledRuleSet, RoundingMode
from quant_doc2db.validation.evaluator import RuleEvaluator
from quant_doc2db.validation.evidence import VALIDATOR_VERSION, EvidenceValidator
from quant_doc2db.validation.gate import QualityGate
from quant_doc2db.validation.reconciliation import (
    CrossPublicationReconciler,
    PriorFieldState,
    PriorPublicationBundle,
)


def _is_candidate_storable(raw: RawCandidate, normalized: NormalizationResult) -> bool:
    ctx = raw.context
    if (
        (
            ctx.industry_profile,
            ctx.statement_type,
            ctx.scope,
            ctx.period_kind,
            ctx.currency,
            ctx.presentation,
        )
        != ("non_financial", "balance_sheet", "consolidated", "instant", "CNY", "classified")
        or ctx.as_of_date is None
        or raw.issuer_id is None
        or raw.column.raw_column_header is None
    ):
        return False
    for field_id, obs in normalized.fields.items():
        orig = raw.fields[field_id]
        if obs.value_status != orig.value_status or obs.raw_value != orig.raw_value:
            return False
        if obs.value_status == "observed":
            if obs.raw_unit != ctx.raw_unit or obs.unit_scale not in (
                Decimal("1"),
                Decimal("1000"),
                Decimal("10000"),
                Decimal("1000000"),
                Decimal("100000000"),
            ):
                return False
    return True


class ColumnProcessSummary(Contract):
    work_key: Text
    as_of_date: date | None
    candidate_version_id: UUID
    candidate_sha256: Digest
    overall_status: Literal["PASS", "NEEDS_REVIEW", "QUARANTINED"]
    storable: bool
    bundle_id: UUID | None
    bundle_hash: Digest | None
    receipt_id: UUID | None
    reason_codes: tuple[Text, ...]


class ProcessRunReport(Contract):
    schema_version: Literal["process_run_report.v1"] = "process_run_report.v1"
    run_id: UUID
    document_id: UUID
    processing_mode: Literal["manual_fixture"] = "manual_fixture"
    run_state: Literal["SUCCEEDED"] = "SUCCEEDED"
    attempt_no: int
    ruleset_sha256: Digest
    columns: tuple[ColumnProcessSummary, ...]


class ManualFixtureService:
    """Executes deterministic M1 processing without auto-publishing (`process` != `publish`)."""

    def __init__(
        self,
        dsn: str,
        store: ObjectStore,
        ruleset: CompiledRuleSet,
    ) -> None:
        self._dsn = dsn
        self._store = store
        self._ruleset = ruleset
        self._repo = PostgresRepository(dsn, store)

    def _load_prior_published_bundles(
        self,
        *,
        issuer_id: UUID | None,
        as_of_date: date | None,
        exclude_document_id: UUID,
    ) -> list[PriorPublicationBundle]:
        if issuer_id is None or as_of_date is None:
            return []
        with transaction(self._dsn) as conn:
            bundles = conn.execute(
                """
SELECT b.bundle_id,b.document_id,b.as_of_date,b.table_locator
FROM statement_release r
JOIN statement_bundle b ON b.bundle_id = r.bundle_id
WHERE b.issuer_id = %s
  AND b.as_of_date = %s
  AND b.document_id <> %s
  AND NOT EXISTS (
      SELECT 1 FROM release_withdrawal w WHERE w.release_id = r.release_id
  )
ORDER BY r.release_seq ASC
""",
                (str(issuer_id), as_of_date, exclude_document_id),
            ).fetchall()
            prior_list: list[PriorPublicationBundle] = []
            for b in bundles:
                obs_rows = conn.execute(
                    "SELECT field_id,value_status,normalized_value,display_decimals,evidence "
                    "FROM fact_observation WHERE bundle_id=%s",
                    (b["bundle_id"],),
                ).fetchall()
                fields_map: dict[FieldId, PriorFieldState] = {}
                for obs in obs_rows:
                    fid: FieldId = obs["field_id"]
                    ev_id_str = (
                        obs["evidence"].get("evidence_id")
                        if isinstance(obs["evidence"], dict)
                        else None
                    )
                    ev_uuid = (
                        UUID(ev_id_str)
                        if isinstance(ev_id_str, str)
                        else uuid5(NAMESPACE_URL, f"quant-doc2db:prior-obs:{b['bundle_id']}:{fid}")
                    )
                    fields_map[fid] = PriorFieldState(
                        value_status=obs["value_status"],
                        normalized_value=_restore_money_scale(
                            obs["normalized_value"], obs["display_decimals"]
                        ),
                        evidence_id=ev_uuid,
                    )
                locator = b["table_locator"] if isinstance(b["table_locator"], dict) else {}
                raw_basis = locator.get("basis")
                basis: Literal["as_reported", "adjusted"] = (
                    "adjusted" if raw_basis == "adjusted" else "as_reported"
                )
                prior_list.append(
                    PriorPublicationBundle(
                        document_version_id=b["document_id"],
                        issuer_id=issuer_id,
                        as_of_date=b["as_of_date"],
                        statement_type="balance_sheet",
                        scope="consolidated",
                        currency="CNY",
                        basis=basis,
                        fields=fields_map,
                    )
                )
            return prior_list

    def _source_identity(self, document_id: UUID) -> tuple[str, str, str]:
        with transaction(self._dsn) as conn:
            src = conn.execute(
                "SELECT bytes_sha256,metadata_sha256 FROM source_document WHERE document_id=%s",
                (document_id,),
            ).fetchone()
            art = conn.execute(
                "SELECT source_metadata_sha256 FROM source_artifact WHERE document_id=%s",
                (document_id,),
            ).fetchone()
        if src is None or art is None:
            raise DatabaseError("PROCESS_SOURCE_DOCUMENT_NOT_REGISTERED")
        sm_raw = json.loads(self._store.get_bytes(art["source_metadata_sha256"]))
        return (
            str(src["bytes_sha256"]),
            str(src["metadata_sha256"]),
            str(sm_raw["publication_policy_version"]),
        )

    def process_document(
        self,
        *,
        document_id: UUID,
        ir_bytes: bytes,
        candidate_payloads: Sequence[bytes],
        rounding_mode: RoundingMode = "nearest",
        rounding_basis: str | None = "manual_fixture_reported_precision",
        difference_explanation: str | None = None,
        restatement_evidence_ids: tuple[UUID, ...] = (),
        code_revision: str = "m1-manual-fixture.v1",
    ) -> ProcessRunReport:
        if not candidate_payloads:
            raise ContractError("PROCESS_CANDIDATE_REQUIRED")
        ir_doc = parse_contract(ir_bytes)
        if not isinstance(ir_doc, DocumentIR):
            raise ContractError("PROCESS_IR_CONTRACT_REQUIRED")
        if ir_doc.document_version_id != document_id:
            raise ContractError("PROCESS_IR_DOCUMENT_MISMATCH")

        ir_ref = self._store.put_bytes(
            ir_bytes,
            media_type="application/json",
            content_schema_version="document_ir.v1",
        )

        parsed_candidates: list[tuple[RawCandidate, bytes]] = []
        seen_asof: set[date] = set()
        for raw_bytes in candidate_payloads:
            cand = parse_contract(raw_bytes)
            if not isinstance(cand, RawCandidate):
                raise ContractError("PROCESS_RAW_CANDIDATE_REQUIRED")
            if cand.document_version_id != document_id:
                raise ContractError("PROCESS_CANDIDATE_DOCUMENT_MISMATCH")
            if cand.processing_mode != "manual_fixture":
                raise ContractError("PROCESS_REQUIRES_MANUAL_FIXTURE_CANDIDATE")
            check_candidate_ir(cand, ir_bytes)
            if cand.context.as_of_date is not None:
                if cand.context.as_of_date in seen_asof:
                    raise ContractError("PROCESS_DUPLICATE_COLUMN_AS_OF_DATE")
                seen_asof.add(cand.context.as_of_date)
            parsed_candidates.append((cand, raw_bytes))

        bytes_sha, meta_sha, pub_policy = self._source_identity(document_id)
        manifest = ProcessingManifest(
            schema_version="processing_manifest.v1",
            canonicalization_version="processing_manifest_c14n.v1",
            document_id=document_id,
            bytes_sha256=bytes_sha,
            metadata_sha256=meta_sha,
            processing_mode="manual_fixture",
            field_schema_version="raw_candidate.v1",
            evidence_schema_version="evidence.v1",
            parser_version=f"{ir_doc.parser_name}:{ir_doc.parser_revision}",
            parser_config_sha256=ir_ref.sha256,
            model_revision=None,
            prompt_sha256=None,
            generation_parameters={},
            normalization_version=NORMALIZATION_VERSION,
            alias_version=ALIAS_VERSION,
            ruleset_sha256=self._ruleset.ruleset_sha256,
            code_revision=code_revision,
            publication_policy_version=pub_policy,
            review_artifact_sha256=None,
            parent_candidate_sha256=None,
        )
        run_id = self._repo.ensure_run(manifest, execution_mode="single_worker")

        with transaction(self._dsn) as conn:
            run_row = conn.execute(
                "SELECT state FROM processing_run WHERE run_id=%s",
                (run_id,),
            ).fetchone()
        assert run_row is not None
        if run_row["state"] == "FAILED":
            self._repo.resume_failed_run(run_id)
            run_is_running = True
        else:
            run_is_running = run_row["state"] == "RUNNING"

        if run_is_running:
            self._repo.save_artifact(run_id, "parse", "document_ir", 1, ir_ref, complete=True)

        normalizer = Normalizer(self._ruleset)
        ev_validator = EvidenceValidator(self._ruleset)
        summaries: list[ColumnProcessSummary] = []

        for idx, (candidate, raw_bytes) in enumerate(parsed_candidates, start=1):
            work_key = (
                f"bundle:{candidate.context.as_of_date.isoformat()}"
                if candidate.context.as_of_date is not None
                else f"column:{idx}"
            )
            cand_ref = self._store.put_bytes(
                raw_bytes,
                media_type="application/json",
                content_schema_version="raw_candidate.v1",
            )
            normalized = normalizer.normalize(
                candidate,
                candidate_bytes=raw_bytes,
                rounding_mode=rounding_mode,
                rounding_basis=rounding_basis,
            )
            norm_ref = self._store.put_bytes(
                normalized.model_dump_json().encode("utf-8"),
                media_type="application/json",
                content_schema_version="normalization_result.v1",
            )
            ev_report = ev_validator.verify(
                ir_doc,
                candidate,
                normalized,
                raw_ir_bytes=ir_bytes,
            )
            rule_results = RuleEvaluator.evaluate(
                candidate,
                normalized,
                self._ruleset,
            )
            prior_bundles = self._load_prior_published_bundles(
                issuer_id=candidate.issuer_id,
                as_of_date=candidate.context.as_of_date,
                exclude_document_id=document_id,
            )
            recon = CrossPublicationReconciler.reconcile(
                candidate,
                normalized,
                prior_bundles,
                difference_explanation=difference_explanation,
                restatement_evidence_ids=restatement_evidence_ids,
            )
            gate_report = QualityGate.decide(
                candidate=candidate,
                normalization=normalized,
                evidence_report=ev_report,
                rule_results=rule_results,
                ruleset=self._ruleset,
                reconciliation=recon,
            )
            gate_ref = self._store.put_bytes(
                gate_report.model_dump_json().encode("utf-8"),
                media_type="application/json",
                content_schema_version="gate_report.v1",
            )

            if run_is_running:
                self._repo.save_artifact(run_id, "extract", work_key, 1, cand_ref, complete=True)
                self._repo.save_artifact(run_id, "normalize", work_key, 1, norm_ref, complete=True)

            storable = _is_candidate_storable(candidate, normalized)
            bundle_id: UUID | None = None
            bundle_hash: str | None = None
            receipt_id: UUID | None = None

            if storable:
                if run_is_running:
                    sealed = self._repo.save_candidate(
                        CandidateWrite(
                            schema_version="candidate_write.v1",
                            run_id=run_id,
                            candidate_revision=1,
                            parent_bundle_id=None,
                            candidate=cand_ref,
                            normalization=norm_ref,
                        )
                    )
                    bundle_id = sealed.bundle_id
                    bundle_hash = sealed.bundle_hash
                else:
                    with transaction(self._dsn) as conn:
                        existing_b = conn.execute(
                            "SELECT bundle_id,bundle_hash FROM statement_bundle "
                            "WHERE run_id=%s AND as_of_date=%s AND candidate_revision=1",
                            (run_id, candidate.context.as_of_date),
                        ).fetchone()
                    if existing_b is None:
                        raise DatabaseError("PROCESS_SUCCEEDED_RUN_BUNDLE_MISSING")
                    bundle_id = UUID(str(existing_b["bundle_id"]))
                    bundle_hash = str(existing_b["bundle_hash"])

                receipt_saved = self._repo.save_validation_receipt(
                    bundle_id=bundle_id,
                    gate_report=gate_report,
                    ruleset_sha256=self._ruleset.ruleset_sha256,
                    validator_version=VALIDATOR_VERSION,
                )
                receipt_id = receipt_saved.receipt_id
                if run_is_running:
                    self._repo.save_artifact(
                        run_id, "validate", work_key, 1, gate_ref, complete=True
                    )
            elif run_is_running:
                self._repo.save_artifact(run_id, "validate", work_key, 1, gate_ref, complete=True)

            summaries.append(
                ColumnProcessSummary(
                    work_key=work_key,
                    as_of_date=candidate.context.as_of_date,
                    candidate_version_id=candidate.candidate_version_id,
                    candidate_sha256=cand_ref.sha256,
                    overall_status=gate_report.overall_status,
                    storable=storable,
                    bundle_id=bundle_id,
                    bundle_hash=bundle_hash,
                    receipt_id=receipt_id,
                    reason_codes=gate_report.reason_codes,
                )
            )

        attempt_no = self._repo.complete_run(run_id, outcome="SUCCEEDED")
        return ProcessRunReport(
            run_id=run_id,
            document_id=document_id,
            attempt_no=attempt_no,
            ruleset_sha256=self._ruleset.ruleset_sha256,
            columns=tuple(summaries),
        )


class InspectionService:
    """Read-only inspection of processing runs, sealed bundles, receipts, and releases."""

    def __init__(self, dsn: str, store: ObjectStore) -> None:
        self._dsn = dsn
        self._store = store

    def inspect_bundle(self, bundle_id: UUID) -> dict[str, Any]:
        with transaction(self._dsn, isolation="REPEATABLE READ") as conn:
            bundle = conn.execute(
                "SELECT * FROM statement_bundle WHERE bundle_id=%s",
                (bundle_id,),
            ).fetchone()
            if bundle is None:
                raise DatabaseError("INSPECT_BUNDLE_NOT_FOUND")
            b_input = conn.execute(
                "SELECT * FROM bundle_input WHERE bundle_id=%s",
                (bundle_id,),
            ).fetchone()
            facts = conn.execute(
                "SELECT * FROM fact_observation WHERE bundle_id=%s ORDER BY field_id",
                (bundle_id,),
            ).fetchall()
            receipts = conn.execute(
                "SELECT * FROM validation_receipt WHERE bundle_id=%s ORDER BY created_at",
                (bundle_id,),
            ).fetchall()
            release = conn.execute(
                "SELECT * FROM statement_release WHERE bundle_id=%s",
                (bundle_id,),
            ).fetchone()
            withdrawal = (
                conn.execute(
                    "SELECT * FROM release_withdrawal WHERE release_id=%s",
                    (release["release_id"],),
                ).fetchone()
                if release is not None
                else None
            )

        formatted_facts = [
            {
                "field_id": f["field_id"],
                "value_status": f["value_status"],
                "raw_numeric_text": f["raw_numeric_text"],
                "raw_unit": f["raw_unit"],
                "display_decimals": f["display_decimals"],
                "rounding_mode": f["rounding_mode"],
                "normalized_value": (
                    format(_restore_money_scale(f["normalized_value"], f["display_decimals"]), "f")
                    if f["normalized_value"] is not None
                    else None
                ),
                "evidence": f["evidence"],
                "missing_reason": f["missing_reason"],
            }
            for f in facts
        ]
        return {
            "schema_version": "bundle_inspection.v1",
            "bundle_id": str(bundle["bundle_id"]),
            "run_id": str(bundle["run_id"]),
            "document_id": str(bundle["document_id"]),
            "issuer_id": bundle["issuer_id"],
            "as_of_date": bundle["as_of_date"].isoformat(),
            "column_label": bundle["column_label"],
            "candidate_revision": bundle["candidate_revision"],
            "template_version": bundle["template_version"],
            "bundle_hash": bundle["bundle_hash"],
            "sealed_at": bundle["sealed_at"].isoformat() if bundle["sealed_at"] else None,
            "bundle_input": (
                {
                    "input_sha256": b_input["input_sha256"],
                    "candidate_sha256": b_input["candidate_sha256"],
                    "normalization_sha256": b_input["normalization_sha256"],
                }
                if b_input is not None
                else None
            ),
            "facts": formatted_facts,
            "receipts": [
                {
                    "receipt_id": str(r["receipt_id"]),
                    "overall_status": r["overall_status"],
                    "ruleset_hash": r["ruleset_hash"],
                    "validator_version": r["validator_version"],
                    "hard_fail_count": r["hard_fail_count"],
                    "unknown_count": r["unknown_count"],
                    "evidence_verified": r["evidence_verified"],
                    "created_at": r["created_at"].isoformat(),
                    "report": r["report"],
                }
                for r in receipts
            ],
            "release": (
                {
                    "release_id": str(release["release_id"]),
                    "receipt_id": str(release["receipt_id"]),
                    "available_at": release["available_at"].isoformat(),
                    "release_seq": int(release["release_seq"]),
                    "withdrawn": withdrawal is not None,
                    "withdrawn_at": (
                        withdrawal["withdrawn_at"].isoformat() if withdrawal else None
                    ),
                }
                if release is not None
                else None
            ),
        }

    def inspect_run(self, run_id: UUID) -> dict[str, Any]:
        with transaction(self._dsn, isolation="REPEATABLE READ") as conn:
            run = conn.execute(
                "SELECT * FROM processing_run WHERE run_id=%s",
                (run_id,),
            ).fetchone()
            if run is None:
                raise DatabaseError("INSPECT_RUN_NOT_FOUND")
            attempts = conn.execute(
                "SELECT * FROM processing_attempt WHERE run_id=%s ORDER BY attempt_no",
                (run_id,),
            ).fetchall()
            artifacts = conn.execute(
                "SELECT * FROM processing_artifact WHERE run_id=%s ORDER BY created_at",
                (run_id,),
            ).fetchall()
            checkpoints = conn.execute(
                "SELECT * FROM stage_checkpoint WHERE run_id=%s ORDER BY stage,work_key",
                (run_id,),
            ).fetchall()
            bundles = conn.execute(
                "SELECT bundle_id FROM statement_bundle WHERE run_id=%s "
                "ORDER BY as_of_date,candidate_revision",
                (run_id,),
            ).fetchall()

        bundle_details = [self.inspect_bundle(b["bundle_id"]) for b in bundles]
        return {
            "schema_version": "run_inspection.v1",
            "run_id": str(run["run_id"]),
            "document_id": str(run["document_id"]),
            "processing_fingerprint": run["processing_fingerprint"],
            "execution_mode": run["execution_mode"],
            "state": run["state"],
            "started_at": run["started_at"].isoformat(),
            "finished_at": run["finished_at"].isoformat() if run["finished_at"] else None,
            "manifest": run["manifest"],
            "attempts": [
                {
                    "attempt_id": str(a["attempt_id"]),
                    "attempt_no": int(a["attempt_no"]),
                    "outcome": a["outcome"],
                    "error_code": a["error_code"],
                    "started_at": a["started_at"].isoformat(),
                    "finished_at": a["finished_at"].isoformat(),
                }
                for a in attempts
            ],
            "checkpoints": [
                {
                    "stage": c["stage"],
                    "work_key": c["work_key"],
                    "artifact_id": str(c["artifact_id"]),
                    "completed_at": c["completed_at"].isoformat(),
                }
                for c in checkpoints
            ],
            "artifacts": [
                {
                    "artifact_id": str(ar["artifact_id"]),
                    "stage": ar["stage"],
                    "work_key": ar["work_key"],
                    "revision": int(ar["revision"]),
                    "object_sha256": ar["object_sha256"],
                    "artifact_ref": ar["artifact_ref"],
                }
                for ar in artifacts
            ],
            "bundles": bundle_details,
        }
