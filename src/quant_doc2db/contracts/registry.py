"""One authoritative registry for dispatch and portable JSON Schema exports."""

from typing import Any

from quant_doc2db.contracts.agent import (
    AgentAction,
    AgentRun,
    AgentTask,
    ExtractionRecord,
    RecordCheck,
)
from quant_doc2db.contracts.candidate import RawCandidate
from quant_doc2db.contracts.common import ArtifactRef, Contract
from quant_doc2db.contracts.evidence import EvidenceDraft, EvidenceSet
from quant_doc2db.contracts.generalized import (
    DimensionalFactBundle,
    GeneralizedVerificationReport,
    GroundedTextEvidence,
    StructuredAnchorSet,
)
from quant_doc2db.contracts.intake import (
    IntakeRecord,
    PublicationTime,
    SourceBusinessMetadata,
    SourceIntake,
)
from quant_doc2db.contracts.ir import DocumentIR
from quant_doc2db.contracts.patch import PatchProposal
from quant_doc2db.contracts.reports import (
    EvidenceReport,
    GateReport,
    NormalizationResult,
    RuleResult,
)
from quant_doc2db.contracts.source import SourceMetadata
from quant_doc2db.contracts.storage import CandidateWrite, ProcessingManifest, SealedBundle

CONTRACTS: dict[str, type[Contract]] = {
    "agent_task.v1": AgentTask,
    "agent_action.v1": AgentAction,
    "agent_run.v1": AgentRun,
    "extraction_record.v1": ExtractionRecord,
    "record_check.v1": RecordCheck,
    "processing_manifest.v1": ProcessingManifest,
    "candidate_write.v1": CandidateWrite,
    "sealed_bundle.v1": SealedBundle,
    "source_intake.v1": SourceIntake,
    "publication_time.v1": PublicationTime,
    "source_business_metadata.v1": SourceBusinessMetadata,
    "intake_record.v1": IntakeRecord,
    "artifact_ref.v1": ArtifactRef,
    "source_metadata.v1": SourceMetadata,
    "document_ir.v1": DocumentIR,
    "evidence_draft.v1": EvidenceDraft,
    "evidence.v1": EvidenceSet,
    "raw_candidate.v1": RawCandidate,
    "normalization_result.v1": NormalizationResult,
    "evidence_report.v1": EvidenceReport,
    "rule_result.v1": RuleResult,
    "gate_report.v1": GateReport,
    "patch_proposal.v1": PatchProposal,
    "text_span_evidence.v1": GroundedTextEvidence,
    "anchor_fact_set.v1": StructuredAnchorSet,
    "fact_bundle.v2": DimensionalFactBundle,
    "verification_report.v2": GeneralizedVerificationReport,
}


def contract_schema(version: str) -> dict[str, Any]:
    schema = CONTRACTS[version].model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = f"urn:quant-doc2db:{version}"
    return schema
