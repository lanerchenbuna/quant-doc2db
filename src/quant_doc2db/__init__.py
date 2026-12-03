"""Structured-Anchored Auditable Financial Extraction & Point-in-Time (PIT) Engine."""

from importlib.metadata import version

from quant_doc2db.adapters.postgres_generalized_ledger import PostgresGeneralizedLedger
from quant_doc2db.adapters.sqlite_ledger import SqliteLedger
from quant_doc2db.agent.model import OpenAITransport
from quant_doc2db.agent.pipeline import run_pipeline
from quant_doc2db.agent.runtime import run_agent
from quant_doc2db.anchoring.ixbrl import InlineXBRLAnchorAdapter, StatementAnchorBridge
from quant_doc2db.anchoring.pdf_income import PdfIncomeAnchorExtractor
from quant_doc2db.contracts.agent import AgentTask
from quant_doc2db.contracts.generalized import (
    AnchorFact,
    DimensionalFactBundle,
    DimensionalObservation,
    GeneralizedVerificationReport,
    GroundedTextEvidence,
    SemanticFinding,
    StructuredAnchorSet,
    TextSpanRef,
)
from quant_doc2db.evaluation.metrics import (
    EvaluationInput,
    EvaluationReport,
    compute_evaluation_metrics,
)
from quant_doc2db.extraction.extractor import GroundedExtractor, OpenAICompatibleJSONBackend
from quant_doc2db.extraction.grounding import MultiPassTextGrounder
from quant_doc2db.extraction.router import SectionRouter
from quant_doc2db.extraction.segment_table import PdfSegmentNoteExtractor
from quant_doc2db.extraction.visual_judge import (
    OpenAICompatibleVisionBackend,
    VisualCropVerifier,
)
from quant_doc2db.ports.generalized_ledger import GeneralizedLedgerPort
from quant_doc2db.repair.engine import (
    BoundedRepairEngine,
    GeneralizedRepairEngine,
    semantic_state_hash,
)
from quant_doc2db.sdk import (
    extract_filing,
    load_default_segment_ruleset,
    open_generalized_ledger,
    run_quickstart_demo,
    verify_segment_bundle,
)
from quant_doc2db.validation.generalized_verifier import (
    GeneralizedVerifier,
    SegmentRuleCompiler,
)

__version__ = version("quant-doc2db")

__all__ = [
    "AgentTask",
    "OpenAITransport",
    "run_agent",
    "run_pipeline",
    "__version__",
    "AnchorFact",
    "BoundedRepairEngine",
    "DimensionalFactBundle",
    "DimensionalObservation",
    "EvaluationInput",
    "EvaluationReport",
    "GeneralizedLedgerPort",
    "GeneralizedRepairEngine",
    "GeneralizedVerificationReport",
    "GeneralizedVerifier",
    "GroundedExtractor",
    "GroundedTextEvidence",
    "InlineXBRLAnchorAdapter",
    "MultiPassTextGrounder",
    "OpenAICompatibleJSONBackend",
    "OpenAICompatibleVisionBackend",
    "PdfIncomeAnchorExtractor",
    "PdfSegmentNoteExtractor",
    "PostgresGeneralizedLedger",
    "SectionRouter",
    "SegmentRuleCompiler",
    "SemanticFinding",
    "SqliteLedger",
    "StatementAnchorBridge",
    "StructuredAnchorSet",
    "TextSpanRef",
    "VisualCropVerifier",
    "compute_evaluation_metrics",
    "extract_filing",
    "load_default_segment_ruleset",
    "open_generalized_ledger",
    "run_quickstart_demo",
    "semantic_state_hash",
    "verify_segment_bundle",
]
