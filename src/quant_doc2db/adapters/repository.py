"""PostgreSQL repository: durable references, fenced stages and atomic nine-field sealing."""

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from quant_doc2db.application.canonical import canonical_bytes
from quant_doc2db.application.contracts import parse_contract
from quant_doc2db.application.database import Connection, DatabaseError, transaction
from quant_doc2db.application.publication import interpret_publication
from quant_doc2db.contracts.candidate import RawCandidate
from quant_doc2db.contracts.common import ArtifactRef
from quant_doc2db.contracts.intake import (
    IntakeRecord,
    SourceBusinessMetadata,
    SourceDescription,
    SourceIntake,
)
from quant_doc2db.contracts.reports import GateReport, NormalizationResult
from quant_doc2db.contracts.storage import CandidateWrite, ProcessingManifest, SealedBundle
from quant_doc2db.ports.object_store import ObjectStore
from quant_doc2db.ports.repository import (
    ArtifactSaved,
    ExecutionMode,
    IntakeSaved,
    IssuerMappingRecord,
    Lease,
    Stage,
    ValidationReceiptSaved,
)


class PostgresRepository:
    def __init__(self, dsn: str, store: ObjectStore) -> None:
        self._dsn = dsn
        self.store = store

    def _read(self, ref: ArtifactRef) -> bytes:
        ref = ArtifactRef.model_validate_json(ref.model_dump_json())
        raw = self.store.get_bytes(ref.sha256)
        if ref.uri != f"sha256:{ref.sha256}" or len(raw) != ref.byte_length:
            raise DatabaseError("ARTIFACT_REFERENCE_MISMATCH")
        return raw

    @staticmethod
    def _register(conn: Connection, ref: ArtifactRef) -> None:
        conn.execute(
            """
INSERT INTO stored_object(sha256,uri,byte_length) VALUES (%s,%s,%s) ON
CONFLICT DO NOTHING
""",
            (ref.sha256, ref.uri, ref.byte_length),
        )
        row = conn.execute(
            "SELECT uri,byte_length FROM stored_object WHERE sha256=%s", (ref.sha256,)
        ).fetchone()
        if row != {"uri": ref.uri, "byte_length": ref.byte_length}:
            raise DatabaseError("STORED_OBJECT_BINDING_CONFLICT")

    def save_intake(self, record: IntakeRecord) -> IntakeSaved:
        record = IntakeRecord.model_validate_json(record.model_dump_json())
        original = self._read(record.original)
        request = parse_contract(self._read(record.request_artifact))
        business = parse_contract(self._read(record.business_metadata_artifact))
        metadata = parse_contract(self._read(record.source_metadata_artifact))
        if not isinstance(request, SourceIntake) or not isinstance(
            business, SourceBusinessMetadata
        ):
            raise DatabaseError("INTAKE_ARTIFACT_TYPE_MISMATCH")
        description = SourceDescription.model_validate(
            request.model_dump(exclude={"schema_version", "source_locator"})
        )
        key = hashlib.sha256(
            canonical_bytes(
                {"source_system": request.source_system, "source_ref": request.source_ref}
            )
        ).hexdigest()
        if (
            not original.startswith(b"%PDF-")
            or metadata != record.metadata
            or business.source != description
            or business.publication != interpret_publication(request.publication)
            or key != record.source_key
        ):
            raise DatabaseError("INTAKE_ARTIFACT_BINDING_MISMATCH")
        m = record.metadata
        if (
            any(
                getattr(m, k) != getattr(request, k)
                for k in (
                    "source_system",
                    "source_ref",
                    "publisher",
                    "issuer_id",
                    "report_type",
                    "report_period_end",
                    "announcement_id",
                    "supersedes_document_id",
                )
            )
            or m.public_available_at != business.publication.public_available_at
        ):
            raise DatabaseError("INTAKE_SOURCE_BINDING_MISMATCH")
        record_ref = self.store.put_bytes(
            canonical_bytes(record),
            media_type="application/json",
            content_schema_version="intake_record.v1",
        )
        refs = (
            record.original,
            record.request_artifact,
            record.business_metadata_artifact,
            record.source_metadata_artifact,
            record_ref,
        )
        with transaction(self._dsn) as conn:
            for ref in refs:
                self._register(conn, ref)
            existing = conn.execute(
                """
SELECT document_id,storage_reason,record_sha256 FROM intake_record WHERE
intake_id=%s
""",
                (record.intake_id,),
            ).fetchone()
            if existing:
                if existing["record_sha256"] != record_ref.sha256:
                    raise DatabaseError("INTAKE_ID_CONFLICT")
                return IntakeSaved(
                    record.intake_id, existing["document_id"], existing["storage_reason"]
                )
            # Serialize promotion; intake does not require a formal source row.
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (8172291202,))
            document_id = None
            reason = "INTAKE_STAGED"
            if record.route == "READY":
                try:
                    with conn.transaction():
                        conn.execute(
                            """
INSERT INTO
source_document(document_id,issuer_id,source_ref,source_revision,
supersedes_document_id,bytes_sha256,metadata_sha256,object_uri,published_raw,
published_precision,public_available_at,received_at,publication_order,publication_order_evidence)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON
CONFLICT(document_id) DO NOTHING
""",
                            (
                                m.document_version_id,
                                str(m.issuer_id),
                                record.source_key,
                                m.source_revision,
                                m.supersedes_document_id,
                                m.bytes_sha256,
                                record.metadata_sha256,
                                record.original.uri,
                                m.raw_publication_time,
                                "timestamp" if m.publication_precision == "datetime" else "date",
                                m.public_available_at,
                                m.received_at,
                                m.publication_order,
                                m.publication_order_basis,
                            ),
                        )
                        source = conn.execute(
                            "SELECT * FROM source_document WHERE document_id=%s",
                            (m.document_version_id,),
                        ).fetchone()
                        expected_source = {
                            "document_id": m.document_version_id,
                            "issuer_id": str(m.issuer_id),
                            "source_ref": record.source_key,
                            "source_revision": m.source_revision,
                            "supersedes_document_id": m.supersedes_document_id,
                            "bytes_sha256": m.bytes_sha256,
                            "metadata_sha256": record.metadata_sha256,
                            "object_uri": record.original.uri,
                            "published_raw": m.raw_publication_time,
                            "published_precision": "timestamp"
                            if m.publication_precision == "datetime"
                            else "date",
                            "public_available_at": m.public_available_at,
                            "received_at": m.received_at,
                            "publication_order": m.publication_order,
                            "publication_order_evidence": m.publication_order_basis,
                        }
                        if source != expected_source:
                            raise DatabaseError("SOURCE_VERSION_CONFLICT")
                        conn.execute(
                            """INSERT INTO source_artifact VALUES (%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT(document_id) DO NOTHING""",
                            (
                                m.document_version_id,
                                record.source_key,
                                m.source_system,
                                m.source_ref,
                                record.source_metadata_artifact.sha256,
                                record.metadata_sha256,
                                record.original.sha256,
                            ),
                        )
                        bound = conn.execute(
                            """
SELECT source_metadata_sha256 FROM source_artifact WHERE document_id=%s
""",
                            (m.document_version_id,),
                        ).fetchone()
                        if (
                            bound is None
                            or bound["source_metadata_sha256"]
                            != record.source_metadata_artifact.sha256
                        ):
                            raise DatabaseError("SOURCE_VERSION_CONFLICT")
                        document_id = m.document_version_id
                        reason = "SOURCE_REGISTERED"
                except psycopg.errors.RaiseException as exc:
                    msg = str(exc)
                    if "same-timestamp sources require distinct publication_order" in msg:
                        reason = "SOURCE_PUBLICATION_ORDER_CONFLICT"
                    elif "supersedes_document_id" in msg:
                        reason = "SUPERSEDES_REFERENCE_UNRESOLVED"
                    else:
                        reason = "SOURCE_BASELINE_CONSTRAINT_REVIEW"
                except psycopg.IntegrityError:
                    reason = "SOURCE_BASELINE_CONSTRAINT_REVIEW"
            conn.execute(
                """INSERT INTO intake_record VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(intake_id) DO NOTHING""",
                (
                    record.intake_id,
                    record.source_version_id,
                    document_id,
                    record_ref.sha256,
                    record.original.sha256,
                    record.metadata_sha256,
                    record.received_at,
                    record.route,
                    reason,
                    Jsonb(record.model_dump(mode="json")),
                ),
            )
            # Concurrent calls may have saved the same receipt while waiting for source promotion.
            saved = conn.execute(
                """
SELECT document_id,storage_reason,record_sha256 FROM intake_record WHERE
intake_id=%s
""",
                (record.intake_id,),
            ).fetchone()
            if saved is None or saved["record_sha256"] != record_ref.sha256:
                raise DatabaseError("INTAKE_ID_CONFLICT")
            return IntakeSaved(record.intake_id, saved["document_id"], saved["storage_reason"])

    def register_issuer_mapping(
        self,
        *,
        issuer_id: UUID,
        identifier_namespace: str,
        identifier_value: str,
        valid_from: date,
        basis: str,
        valid_to: date | None = None,
    ) -> IssuerMappingRecord:
        ns = identifier_namespace.strip()
        val = identifier_value.strip()
        basis_clean = basis.strip()
        if not ns or not val or not basis_clean:
            raise DatabaseError("ISSUER_MAPPING_INVALID_INPUT")
        if valid_to is not None and valid_to < valid_from:
            raise DatabaseError("ISSUER_MAPPING_INVALID_WINDOW")
        with transaction(self._dsn) as conn:
            existing = conn.execute(
                """
SELECT mapping_id,issuer_id,identifier_namespace,identifier_value,valid_from,valid_to,basis
FROM issuer_identifier_map
WHERE identifier_namespace=%s AND identifier_value=%s AND valid_from=%s
""",
                (ns, val, valid_from),
            ).fetchone()
            if existing is not None:
                if (
                    existing["issuer_id"] != issuer_id
                    or existing["valid_to"] != valid_to
                    or existing["basis"] != basis_clean
                ):
                    raise DatabaseError("ISSUER_MAPPING_CONFLICT")
                return IssuerMappingRecord(**existing)
            try:
                mapping_id = uuid4()
                conn.execute(
                    """
INSERT INTO issuer_identifier_map(
    mapping_id,issuer_id,identifier_namespace,identifier_value,valid_from,valid_to,basis
) VALUES (%s,%s,%s,%s,%s,%s,%s)
""",
                    (mapping_id, issuer_id, ns, val, valid_from, valid_to, basis_clean),
                )
            except psycopg.errors.RaiseException as exc:
                if "overlapping issuer identifier validity window" in str(exc):
                    raise DatabaseError("ISSUER_MAPPING_OVERLAP") from None
                raise DatabaseError("ISSUER_MAPPING_FAILED") from None
            return IssuerMappingRecord(
                mapping_id=mapping_id,
                issuer_id=issuer_id,
                identifier_namespace=ns,
                identifier_value=val,
                valid_from=valid_from,
                valid_to=valid_to,
                basis=basis_clean,
            )

    def resolve_issuer_id(
        self,
        identifier_value: str,
        *,
        identifier_namespace: str,
        as_of_date: date,
    ) -> UUID:
        ns = identifier_namespace.strip()
        val = identifier_value.strip()
        if not ns or not val:
            raise DatabaseError("ISSUER_MAPPING_INVALID_INPUT")
        with transaction(self._dsn) as conn:
            rows = conn.execute(
                """
SELECT issuer_id FROM issuer_identifier_map
WHERE identifier_namespace=%s
  AND identifier_value=%s
  AND valid_from<=%s
  AND (valid_to IS NULL OR %s<=valid_to)
""",
                (ns, val, as_of_date, as_of_date),
            ).fetchall()
            if len(rows) != 1:
                raise DatabaseError("ISSUER_MAPPING_NOT_FOUND")
            return UUID(str(rows[0]["issuer_id"]))

    def ensure_run(
        self, manifest: ProcessingManifest, *, execution_mode: ExecutionMode = "single_worker"
    ) -> UUID:
        manifest = ProcessingManifest.model_validate_json(manifest.model_dump_json())
        raw = canonical_bytes(manifest)
        fingerprint = hashlib.sha256(raw).hexdigest()
        with transaction(self._dsn) as conn:
            source = conn.execute(
                "SELECT bytes_sha256,metadata_sha256 FROM source_document WHERE document_id=%s",
                (manifest.document_id,),
            ).fetchone()
            if source != {
                "bytes_sha256": manifest.bytes_sha256,
                "metadata_sha256": manifest.metadata_sha256,
            }:
                raise DatabaseError("PROCESSING_SOURCE_BINDING_MISMATCH")
            source_ref = conn.execute(
                "SELECT source_metadata_sha256 FROM source_artifact WHERE document_id=%s",
                (manifest.document_id,),
            ).fetchone()
            if source_ref is None:
                raise DatabaseError("PROCESSING_SOURCE_CONTRACT_REQUIRED")
            source_metadata = json.loads(self.store.get_bytes(source_ref["source_metadata_sha256"]))
            if source_metadata["publication_policy_version"] != manifest.publication_policy_version:
                raise DatabaseError("PROCESSING_PUBLICATION_POLICY_MISMATCH")
            conn.execute(
                """
INSERT INTO
processing_run(run_id,document_id,processing_fingerprint,manifest,state,execution_mode)
VALUES (%s,%s,%s,%s,'RUNNING',%s) ON CONFLICT(processing_fingerprint) DO
NOTHING
""",
                (
                    uuid4(),
                    manifest.document_id,
                    fingerprint,
                    Jsonb(json.loads(raw)),
                    execution_mode,
                ),
            )
            row = conn.execute(
                "SELECT run_id,manifest,execution_mode FROM processing_run "
                "WHERE processing_fingerprint=%s",
                (fingerprint,),
            ).fetchone()
            if row is None or row["manifest"] != json.loads(raw):
                raise DatabaseError("PROCESSING_MANIFEST_CONFLICT")
            if row["execution_mode"] != execution_mode:
                raise DatabaseError("PROCESSING_EXECUTION_MODE_CONFLICT")
            return UUID(str(row["run_id"]))

    def claim_lease(self, run_id: UUID, owner: UUID, seconds: int = 60) -> Lease:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                "SELECT * FROM claim_lease(%s,%s,%s)", (run_id, owner, seconds)
            ).fetchone()
            if row is None:
                raise DatabaseError("LEASE_NOT_GRANTED")
            return Lease(**row)

    def renew_lease(self, lease: Lease, seconds: int = 60) -> Lease:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                "SELECT * FROM renew_lease(%s,%s,%s,%s)",
                (lease.run_id, lease.owner, lease.fencing_token, seconds),
            ).fetchone()
            if row is None:
                raise DatabaseError("LEASE_NOT_RENEWED")
            return Lease(**row)

    @staticmethod
    def _writer(conn: Connection, run_id: UUID, lease: Lease | None) -> None:
        conn.execute(
            "SELECT lock_writer(%s,%s,%s)",
            (run_id, lease.owner if lease else None, lease.fencing_token if lease else None),
        )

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
    ) -> ArtifactSaved:
        lease = run if isinstance(run, Lease) else None
        run_id = run.run_id if isinstance(run, Lease) else run
        self._read(ref)
        with transaction(self._dsn) as conn:
            self._writer(conn, run_id, lease)
            self._register(conn, ref)
            conn.execute(
                """INSERT INTO processing_artifact(artifact_id,run_id,stage,work_key,revision,
                object_sha256,artifact_ref,parent_artifact_id,lease_owner,fencing_token)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(run_id,stage,work_key,revision) DO NOTHING""",
                (
                    uuid4(),
                    run_id,
                    stage,
                    work_key,
                    revision,
                    ref.sha256,
                    Jsonb(ref.model_dump(mode="json")),
                    parent_artifact_id,
                    lease.owner if lease else None,
                    lease.fencing_token if lease else None,
                ),
            )
            row = conn.execute(
                """SELECT artifact_id,artifact_ref,parent_artifact_id FROM processing_artifact
                WHERE run_id=%s AND stage=%s AND work_key=%s AND revision=%s""",
                (run_id, stage, work_key, revision),
            ).fetchone()
            if (
                row is None
                or row["artifact_ref"] != ref.model_dump(mode="json")
                or row["parent_artifact_id"] != parent_artifact_id
            ):
                raise DatabaseError("ARTIFACT_REVISION_CONFLICT")
            if complete:
                conn.execute(
                    """
INSERT INTO
stage_checkpoint(run_id,stage,work_key,artifact_id,lease_owner,fencing_token)
VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
""",
                    (
                        run_id,
                        stage,
                        work_key,
                        row["artifact_id"],
                        lease.owner if lease else None,
                        lease.fencing_token if lease else None,
                    ),
                )
            accepted = conn.execute(
                """
SELECT artifact_id FROM stage_checkpoint WHERE run_id=%s AND stage=%s
AND work_key=%s
""",
                (run_id, stage, work_key),
            ).fetchone()
            return ArtifactSaved(row["artifact_id"], accepted["artifact_id"] if accepted else None)

    def read_checkpoint(self, run_id: UUID, stage: Stage, work_key: str) -> ArtifactRef | None:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                """
SELECT artifact_ref FROM stage_checkpoint c JOIN processing_artifact a
USING(artifact_id) WHERE c.run_id=%s AND c.stage=%s AND c.work_key=%s
""",
                (run_id, stage, work_key),
            ).fetchone()
        if row is None:
            return None
        ref = ArtifactRef.model_validate_json(json.dumps(row["artifact_ref"]))
        self._read(ref)
        return ref

    def save_candidate(self, request: CandidateWrite, lease: Lease | None = None) -> SealedBundle:
        request = CandidateWrite.model_validate_json(request.model_dump_json())
        raw = parse_contract(self._read(request.candidate))
        normalized = parse_contract(self._read(request.normalization))
        if not isinstance(raw, RawCandidate) or not isinstance(normalized, NormalizationResult):
            raise DatabaseError("CANDIDATE_ARTIFACT_TYPE_MISMATCH")
        if (
            (lease is not None and request.run_id != lease.run_id)
            or normalized.candidate_sha256 != request.candidate.sha256
            or normalized.candidate_version_id != raw.candidate_version_id
            or normalized.document_version_id != raw.document_version_id
        ):
            raise DatabaseError("NORMALIZATION_BINDING_MISMATCH")
        context = raw.context
        if (
            (
                context.industry_profile,
                context.statement_type,
                context.scope,
                context.period_kind,
                context.currency,
                context.presentation,
            )
            != ("non_financial", "balance_sheet", "consolidated", "instant", "CNY", "classified")
            or context.as_of_date is None
            or raw.issuer_id is None
            or raw.column.raw_column_header is None
        ):
            raise DatabaseError("CANDIDATE_CONTEXT_NOT_STORABLE")
        for field_id, field in normalized.fields.items():
            original = raw.fields[field_id]
            if field.value_status != original.value_status or field.raw_value != original.raw_value:
                raise DatabaseError("RAW_NORMALIZED_TOKEN_MISMATCH")
            if field.value_status == "observed":
                if field.raw_unit != context.raw_unit or field.unit_scale not in (
                    1,
                    1000,
                    10000,
                    1000000,
                    100000000,
                ):
                    raise DatabaseError("NORMALIZED_UNIT_NOT_STORABLE")
                for role in (
                    "value_cells",
                    "row_label_cells",
                    "column_header_cells",
                    "unit_cells",
                    "scope_cells",
                ):
                    if getattr(field.evidence, role, None) != getattr(original.evidence, role):
                        raise DatabaseError("RAW_NORMALIZED_EVIDENCE_MISMATCH")
        request_ref = self.store.put_bytes(
            canonical_bytes(request),
            media_type="application/json",
            content_schema_version="candidate_write.v1",
        )
        with transaction(self._dsn) as conn:
            self._writer(conn, request.run_id, lease)
            run = conn.execute(
                """
SELECT document_id,manifest FROM processing_run WHERE run_id=%s
""",
                (request.run_id,),
            ).fetchone()
            if run is None or run["document_id"] != raw.document_version_id:
                raise DatabaseError("CANDIDATE_RUN_SOURCE_MISMATCH")
            manifest = ProcessingManifest.model_validate_json(json.dumps(run["manifest"]))
            if (
                raw.processing_mode != manifest.processing_mode
                or normalized.normalization_version != manifest.normalization_version
                or normalized.alias_version != manifest.alias_version
            ):
                raise DatabaseError("CANDIDATE_PROCESSING_VERSION_MISMATCH")
            if request.parent_bundle_id is not None:
                parent = conn.execute(
                    """
SELECT
b.run_id,b.document_id,b.as_of_date,b.candidate_revision,i.candidate_sha256
FROM statement_bundle b JOIN bundle_input i USING(bundle_id) WHERE
b.bundle_id=%s
""",
                    (request.parent_bundle_id,),
                ).fetchone()
                if (
                    parent is None
                    or parent["run_id"] != request.run_id
                    or parent["document_id"] != raw.document_version_id
                    or parent["as_of_date"] != context.as_of_date
                    or parent["candidate_revision"] + 1 != request.candidate_revision
                    or parent["candidate_sha256"] != raw.parent_candidate_sha256
                ):
                    raise DatabaseError("CANDIDATE_PARENT_BINDING_MISMATCH")
                parent_object = self.store.get_bytes(parent["candidate_sha256"])
                parent_candidate = parse_contract(parent_object)
                if (
                    not isinstance(parent_candidate, RawCandidate)
                    or parent_candidate.candidate_version_id != raw.parent_candidate_id
                ):
                    raise DatabaseError("CANDIDATE_PARENT_BINDING_MISMATCH")
            elif raw.parent_candidate_id is not None:
                raise DatabaseError("CANDIDATE_PARENT_BINDING_MISMATCH")
            for ref in (request.candidate, request.normalization, request_ref):
                self._register(conn, ref)
            existing = conn.execute(
                """
SELECT b.*,i.input_sha256 FROM statement_bundle b JOIN bundle_input i
USING(bundle_id) WHERE b.run_id=%s AND b.as_of_date=%s AND
b.scope='consolidated' AND b.currency='CNY' AND b.candidate_revision=%s
""",
                (request.run_id, context.as_of_date, request.candidate_revision),
            ).fetchone()
            if existing:
                if existing["input_sha256"] != request_ref.sha256:
                    raise DatabaseError("CANDIDATE_REVISION_CONFLICT")
                return self._bundle_ref(existing)
            bundle_id = uuid4()
            conn.execute(
                """INSERT INTO statement_bundle(bundle_id,run_id,document_id,issuer_id,as_of_date,
                equity_breakdown,column_label,table_locator,candidate_revision,parent_bundle_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    bundle_id,
                    request.run_id,
                    raw.document_version_id,
                    str(raw.issuer_id),
                    context.as_of_date,
                    context.equity_breakdown,
                    raw.column.raw_column_header,
                    Jsonb(raw.column.model_dump(mode="json")),
                    request.candidate_revision,
                    request.parent_bundle_id,
                ),
            )
            for field_id, field in normalized.fields.items():
                conn.execute(
                    """
INSERT INTO
fact_observation(bundle_id,document_id,field_id,value_status,raw_numeric_text,
raw_unit,display_decimals,rounding_mode,unit_scale,normalized_value,reported_quantum,
rounding_error_bound,evidence,missing_reason) VALUES
(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
""",
                    (
                        bundle_id,
                        raw.document_version_id,
                        field_id,
                        field.value_status,
                        field.raw_value,
                        field.raw_unit,
                        field.display_decimals,
                        field.rounding_mode,
                        field.unit_scale,
                        field.normalized_value,
                        field.quantum,
                        field.rounding_error_bound,
                        Jsonb(field.evidence.model_dump(mode="json") if field.evidence else {}),
                        field.missing_reason,
                    ),
                )
            conn.execute(
                "INSERT INTO bundle_input VALUES (%s,%s,%s,%s)",
                (
                    bundle_id,
                    request_ref.sha256,
                    request.candidate.sha256,
                    request.normalization.sha256,
                ),
            )
            conn.execute("SELECT seal_bundle(%s)", (bundle_id,))
            saved = conn.execute(
                "SELECT * FROM statement_bundle WHERE bundle_id=%s", (bundle_id,)
            ).fetchone()
            if saved is None:
                raise DatabaseError("SEALED_BUNDLE_MISSING")
            return self._bundle_ref(saved)

    def read_bundle(self, bundle_id: UUID) -> SealedBundle:
        with transaction(self._dsn) as conn:
            row = conn.execute(
                "SELECT * FROM statement_bundle WHERE bundle_id=%s AND sealed_at IS NOT NULL",
                (bundle_id,),
            ).fetchone()
            if row is None:
                raise DatabaseError("SEALED_BUNDLE_NOT_FOUND")
            return self._bundle_ref(row)

    @staticmethod
    def _gate_counts(gate_report: GateReport) -> tuple[int, int, bool]:
        hard_fails = (
            sum(1 for r in gate_report.rule_results if r.state == "FAIL")
            + int(gate_report.scope_state == "FAIL")
            + int(gate_report.evidence_report.state == "FAIL")
        )
        if gate_report.overall_status == "QUARANTINED" and hard_fails == 0:
            hard_fails = 1
        unknowns = (
            sum(1 for r in gate_report.rule_results if r.state == "UNKNOWN")
            + int(gate_report.scope_state == "UNKNOWN")
            + int(gate_report.required_fields_state != "PASS")
            + int(gate_report.evidence_report.state == "UNKNOWN")
            + int(
                gate_report.overall_status == "NEEDS_REVIEW"
                and gate_report.reconciliation_state == "DIFFERENCE"
            )
        )
        if gate_report.overall_status == "NEEDS_REVIEW" and unknowns == 0:
            unknowns = 1
        evidence_verified = gate_report.evidence_report.state == "PASS"
        return hard_fails, unknowns, evidence_verified

    def save_validation_receipt(
        self,
        *,
        bundle_id: UUID,
        gate_report: GateReport,
        ruleset_sha256: str,
        validator_version: str,
        lease: Lease | None = None,
    ) -> ValidationReceiptSaved:
        gate_report = GateReport.model_validate_json(gate_report.model_dump_json())
        if len(ruleset_sha256) != 64 or not validator_version.strip():
            raise DatabaseError("RECEIPT_INVALID_METADATA")
        report_json = gate_report.model_dump_json()
        report_payload = json.loads(report_json)
        report_ref = self.store.put_bytes(
            report_json.encode("utf-8"),
            media_type="application/json",
            content_schema_version="gate_report.v1",
        )
        hard_fail_count, unknown_count, evidence_verified = self._gate_counts(gate_report)

        with transaction(self._dsn) as conn:
            bundle = conn.execute(
                "SELECT * FROM statement_bundle WHERE bundle_id=%s FOR UPDATE",
                (bundle_id,),
            ).fetchone()
            if bundle is None or bundle["sealed_at"] is None or bundle["bundle_hash"] is None:
                raise DatabaseError("RECEIPT_REQUIRES_SEALED_BUNDLE")
            run_id = UUID(str(bundle["run_id"]))
            if lease is not None and lease.run_id != run_id:
                raise DatabaseError("RECEIPT_LEASE_RUN_MISMATCH")

            run = conn.execute(
                "SELECT state,manifest FROM processing_run WHERE run_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if run is None:
                raise DatabaseError("RECEIPT_RUN_MISSING")
            if run["state"] == "RUNNING":
                self._writer(conn, run_id, lease)
            elif run["state"] != "SUCCEEDED":
                raise DatabaseError("RECEIPT_RUN_FAILED")

            manifest = ProcessingManifest.model_validate_json(json.dumps(run["manifest"]))
            if manifest.ruleset_sha256 != ruleset_sha256:
                raise DatabaseError("RECEIPT_RULESET_MANIFEST_MISMATCH")

            b_input = conn.execute(
                "SELECT * FROM bundle_input WHERE bundle_id=%s",
                (bundle_id,),
            ).fetchone()
            if b_input is None:
                raise DatabaseError("RECEIPT_BUNDLE_INPUT_MISSING")
            if b_input["candidate_sha256"] != gate_report.candidate_sha256:
                raise DatabaseError("RECEIPT_CANDIDATE_HASH_MISMATCH")
            if bundle["document_id"] != gate_report.document_version_id:
                raise DatabaseError("RECEIPT_DOCUMENT_MISMATCH")

            stored_raw = parse_contract(self.store.get_bytes(b_input["candidate_sha256"]))
            stored_norm = parse_contract(self.store.get_bytes(b_input["normalization_sha256"]))
            if not isinstance(stored_raw, RawCandidate) or not isinstance(
                stored_norm, NormalizationResult
            ):
                raise DatabaseError("RECEIPT_STORED_INPUT_CORRUPT")
            if (
                stored_raw.candidate_version_id != gate_report.candidate_version_id
                or stored_norm.candidate_sha256 != gate_report.candidate_sha256
            ):
                raise DatabaseError("RECEIPT_CANDIDATE_VERSION_MISMATCH")

            db_facts = conn.execute(
                "SELECT * FROM fact_observation WHERE bundle_id=%s",
                (bundle_id,),
            ).fetchall()
            if len(db_facts) != len(stored_norm.fields):
                raise DatabaseError("RECEIPT_SEALED_FACT_COUNT_MISMATCH")
            for row in db_facts:
                norm_field = stored_norm.fields.get(row["field_id"])
                if norm_field is None:
                    raise DatabaseError("RECEIPT_SEALED_FACT_MISMATCH")
                db_val = (
                    Decimal(str(row["normalized_value"]))
                    if row["normalized_value"] is not None
                    else None
                )
                if (
                    row["value_status"] != norm_field.value_status
                    or row["raw_numeric_text"] != norm_field.raw_value
                    or row["raw_unit"] != norm_field.raw_unit
                    or row["display_decimals"] != norm_field.display_decimals
                    or row["rounding_mode"] != norm_field.rounding_mode
                    or db_val != norm_field.normalized_value
                ):
                    raise DatabaseError("RECEIPT_SEALED_FACT_MISMATCH")

            seal_check = conn.execute("SELECT seal_bundle(%s) AS h", (bundle_id,)).fetchone()
            if seal_check is None or seal_check["h"] != bundle["bundle_hash"]:
                raise DatabaseError("RECEIPT_BUNDLE_HASH_MISMATCH")

            self._register(conn, report_ref)
            if run["state"] == "RUNNING":
                conn.execute(
                    """
INSERT INTO processing_artifact(
    artifact_id,run_id,stage,work_key,revision,object_sha256,artifact_ref,
    parent_artifact_id,lease_owner,fencing_token
) VALUES (%s,%s,'validate',%s,%s,%s,%s,NULL,%s,%s)
ON CONFLICT(run_id,stage,work_key,revision) DO NOTHING
""",
                    (
                        uuid4(),
                        run_id,
                        f"bundle:{bundle['as_of_date'].isoformat()}",
                        int(bundle["candidate_revision"]),
                        report_ref.sha256,
                        Jsonb(report_ref.model_dump(mode="json")),
                        lease.owner if lease else None,
                        lease.fencing_token if lease else None,
                    ),
                )

            conn.execute(
                """
INSERT INTO validation_receipt(
    receipt_id,bundle_id,bundle_hash,ruleset_hash,validator_version,
    overall_status,hard_fail_count,unknown_count,evidence_verified,report
) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT(bundle_id,bundle_hash,ruleset_hash,validator_version) DO NOTHING
""",
                (
                    uuid4(),
                    bundle_id,
                    bundle["bundle_hash"],
                    ruleset_sha256,
                    validator_version,
                    gate_report.overall_status,
                    hard_fail_count,
                    unknown_count,
                    evidence_verified,
                    Jsonb(report_payload),
                ),
            )
            saved = conn.execute(
                """
SELECT * FROM validation_receipt
WHERE bundle_id=%s AND bundle_hash=%s AND ruleset_hash=%s AND validator_version=%s
""",
                (bundle_id, bundle["bundle_hash"], ruleset_sha256, validator_version),
            ).fetchone()
            if saved is None:
                raise DatabaseError("RECEIPT_SAVE_MISSING")
            if (
                saved["overall_status"] != gate_report.overall_status
                or saved["hard_fail_count"] != hard_fail_count
                or saved["unknown_count"] != unknown_count
                or saved["evidence_verified"] != evidence_verified
                or saved["report"] != report_payload
            ):
                raise DatabaseError("RECEIPT_CONFLICT")
            return ValidationReceiptSaved(
                receipt_id=UUID(str(saved["receipt_id"])),
                bundle_id=bundle_id,
                bundle_hash=str(saved["bundle_hash"]),
                overall_status=saved["overall_status"],
                hard_fail_count=int(saved["hard_fail_count"]),
                unknown_count=int(saved["unknown_count"]),
                evidence_verified=bool(saved["evidence_verified"]),
                ruleset_hash=str(saved["ruleset_hash"]),
                validator_version=str(saved["validator_version"]),
                created_at=saved["created_at"],
                report_artifact=report_ref,
            )

    def complete_run(
        self,
        run_id: UUID,
        *,
        outcome: Literal["SUCCEEDED", "FAILED"],
        error_code: str | None = None,
        started_at: datetime | None = None,
        lease: Lease | None = None,
    ) -> int:
        with transaction(self._dsn) as conn:
            run = conn.execute(
                "SELECT * FROM processing_run WHERE run_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if run is None:
                raise DatabaseError("PROCESSING_RUN_NOT_FOUND")
            if run["state"] == "SUCCEEDED" and outcome == "SUCCEEDED":
                last = conn.execute(
                    "SELECT COALESCE(max(attempt_no), 1) AS n "
                    "FROM processing_attempt WHERE run_id=%s",
                    (run_id,),
                ).fetchone()
                return int(last["n"]) if last is not None else 1
            if run["state"] != "RUNNING":
                raise DatabaseError("PROCESSING_RUN_NOT_RUNNING")
            self._writer(conn, run_id, lease)
            next_row = conn.execute(
                "SELECT COALESCE(max(attempt_no), 0) + 1 AS n "
                "FROM processing_attempt WHERE run_id=%s",
                (run_id,),
            ).fetchone()
            attempt_no = int(next_row["n"]) if next_row is not None else 1
            now_row = conn.execute("SELECT clock_timestamp() AS now").fetchone()
            assert now_row is not None
            finished_at: datetime = now_row["now"]
            eff_started: datetime = (
                started_at
                if started_at is not None and started_at <= finished_at
                else run["started_at"]
                if run["started_at"] <= finished_at
                else finished_at
            )
            conn.execute(
                """
INSERT INTO processing_attempt(
    attempt_id,run_id,attempt_no,started_at,finished_at,outcome,error_code
) VALUES (%s,%s,%s,%s,%s,%s,%s)
""",
                (uuid4(), run_id, attempt_no, eff_started, finished_at, outcome, error_code),
            )
            conn.execute(
                "UPDATE processing_run SET state=%s,finished_at=%s WHERE run_id=%s",
                (outcome, finished_at, run_id),
            )
            return attempt_no

    def resume_failed_run(self, run_id: UUID) -> None:
        with transaction(self._dsn) as conn:
            run = conn.execute(
                "SELECT state FROM processing_run WHERE run_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if run is None:
                raise DatabaseError("PROCESSING_RUN_NOT_FOUND")
            if run["state"] == "RUNNING":
                return
            if run["state"] != "FAILED":
                raise DatabaseError("PROCESSING_RUN_CANNOT_RESUME")
            conn.execute(
                "UPDATE processing_run SET state='RUNNING',finished_at=NULL WHERE run_id=%s",
                (run_id,),
            )

    @staticmethod
    def _bundle_ref(row: dict[str, Any]) -> SealedBundle:
        return SealedBundle(
            schema_version="sealed_bundle.v1",
            bundle_id=row["bundle_id"],
            run_id=row["run_id"],
            document_id=row["document_id"],
            bundle_hash=row["bundle_hash"],
            sealed_at=row["sealed_at"],
            publication_authorized=False,
        )

    def generalized_ledger(self) -> Any:
        """Returns the PostgreSQL 17 `GeneralizedLedgerPort` sharing this DSN."""
        from quant_doc2db.adapters.postgres_generalized_ledger import PostgresGeneralizedLedger

        return PostgresGeneralizedLedger(self._dsn)
