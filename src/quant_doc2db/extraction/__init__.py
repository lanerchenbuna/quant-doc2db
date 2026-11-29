"""Cloud-API-first & local-compatible routing, grounding, extraction, and Vision judge."""

from quant_doc2db.extraction.extractor import (
    DEFAULT_SEGMENT_EXTRACTION_PROMPT,
    ExtractionAuditRecord,
    ExtractionEgressError,
    GroundedExtractor,
    ModelBackend,
    ModelResponsePayload,
    OpenAICompatibleJSONBackend,
    enforce_egress_policy,
    normalize_chat_completions_url,
    strip_json_fence,
)
from quant_doc2db.extraction.grounding import (
    CandidateClaimDraft,
    GroundingOutcome,
    MultiPassTextGrounder,
)
from quant_doc2db.extraction.html_sections import HtmlSegmentSectionExtractor
from quant_doc2db.extraction.router import (
    RoutedSection,
    SectionRouter,
    SectionRoutingReport,
    ZeroShotSectionEncoder,
)
from quant_doc2db.extraction.segment_table import PdfSegmentNoteExtractor
from quant_doc2db.extraction.visual_judge import (
    OpenAICompatibleVisionBackend,
    SignResolutionVerdict,
    VisionAuditRecord,
    VisualCropInput,
    VisualCropVerifier,
    VisualJudgeBackend,
)

__all__ = [
    "CandidateClaimDraft",
    "DEFAULT_SEGMENT_EXTRACTION_PROMPT",
    "ExtractionAuditRecord",
    "ExtractionEgressError",
    "GroundedExtractor",
    "GroundingOutcome",
    "HtmlSegmentSectionExtractor",
    "ModelBackend",
    "ModelResponsePayload",
    "MultiPassTextGrounder",
    "OpenAICompatibleJSONBackend",
    "OpenAICompatibleVisionBackend",
    "PdfSegmentNoteExtractor",
    "RoutedSection",
    "SectionRouter",
    "SectionRoutingReport",
    "SignResolutionVerdict",
    "VisionAuditRecord",
    "VisualCropInput",
    "VisualCropVerifier",
    "VisualJudgeBackend",
    "ZeroShotSectionEncoder",
    "enforce_egress_policy",
    "normalize_chat_completions_url",
    "strip_json_fence",
]
