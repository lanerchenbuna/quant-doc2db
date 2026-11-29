"""Inputs for durable processing identity and candidate storage, not publication."""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, model_validator

from quant_doc2db.contracts.common import ArtifactRef, Contract, Digest, PositiveInt, Text


class ProcessingManifest(Contract):
    schema_version: Literal["processing_manifest.v1"]
    canonicalization_version: Literal["processing_manifest_c14n.v1"]
    document_id: UUID
    bytes_sha256: Digest
    metadata_sha256: Digest
    processing_mode: Literal["manual_fixture", "pdf"]
    field_schema_version: Literal["raw_candidate.v1"]
    evidence_schema_version: Literal["evidence.v1"]
    parser_version: Text
    parser_config_sha256: Digest
    model_revision: Text | None
    prompt_sha256: Digest | None
    generation_parameters: dict[Text, Text]
    normalization_version: Text
    alias_version: Text
    ruleset_sha256: Digest
    code_revision: Text
    publication_policy_version: Text
    review_artifact_sha256: Digest | None
    parent_candidate_sha256: Digest | None

    @model_validator(mode="after")
    def mode_binding(self) -> Self:
        if self.processing_mode == "manual_fixture":
            if (
                self.model_revision is not None
                or self.prompt_sha256 is not None
                or self.generation_parameters
            ):
                raise ValueError("manual fixtures cannot claim model execution")
        elif self.model_revision is None or self.prompt_sha256 is None:
            raise ValueError("PDF mode requires model and prompt identity")
        if (self.review_artifact_sha256 is None) != (self.parent_candidate_sha256 is None):
            raise ValueError("review reprocessing must bind review artifact and parent candidate")
        return self


class CandidateWrite(Contract):
    schema_version: Literal["candidate_write.v1"]
    run_id: UUID
    candidate_revision: PositiveInt
    parent_bundle_id: UUID | None
    candidate: ArtifactRef
    normalization: ArtifactRef

    @model_validator(mode="after")
    def artifact_roles(self) -> Self:
        for ref, version in (
            (self.candidate, "raw_candidate.v1"),
            (self.normalization, "normalization_result.v1"),
        ):
            if ref.media_type != "application/json" or ref.content_schema_version != version:
                raise ValueError("candidate storage artifact role mismatch")
            if ref.uri != f"sha256:{ref.sha256}":
                raise ValueError("candidate artifacts must be content addressed")
        if (self.parent_bundle_id is None) != (self.candidate_revision == 1):
            raise ValueError("later candidate revisions require a parent bundle")
        return self


class SealedBundle(Contract):
    schema_version: Literal["sealed_bundle.v1"]
    bundle_id: UUID
    run_id: UUID
    document_id: UUID
    bundle_hash: Digest
    sealed_at: AwareDatetime
    publication_authorized: Literal[False]
