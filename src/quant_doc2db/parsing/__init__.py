"""W3.1 native PDF parsing, page prefiltering, reversible geometry, and backprojection."""

from __future__ import annotations

from quant_doc2db.parsing.adapter import (
    ParseDiagnostics,
    ParseError,
    ParserAdapter,
    ParserConfig,
    PdfPlumberParserAdapter,
)
from quant_doc2db.parsing.backproject import BackprojectionReport, Backprojector
from quant_doc2db.parsing.geometry import (
    PageGeometry,
    ValidRotation,
    backproject_bbox,
    backproject_cell,
    normalize_rotation,
)
from quant_doc2db.parsing.localizer import (
    LOCALIZER_VERSION,
    LocalizationReport,
    LocalizedColumn,
    LocalizedFieldBinding,
    StatementChainLocalization,
    StatementLocalizer,
    build_hierarchical_header_tree,
)
from quant_doc2db.parsing.prefilter import (
    PREFILTER_VERSION,
    PageInventoryEntry,
    PagePrefilter,
    PrefilterResult,
)

__all__ = [
    "LOCALIZER_VERSION",
    "PREFILTER_VERSION",
    "BackprojectionReport",
    "Backprojector",
    "LocalizationReport",
    "LocalizedColumn",
    "LocalizedFieldBinding",
    "PageGeometry",
    "PageInventoryEntry",
    "PagePrefilter",
    "ParseDiagnostics",
    "ParseError",
    "ParserAdapter",
    "ParserConfig",
    "PdfPlumberParserAdapter",
    "PrefilterResult",
    "StatementChainLocalization",
    "StatementLocalizer",
    "ValidRotation",
    "backproject_bbox",
    "backproject_cell",
    "build_hierarchical_header_tree",
    "normalize_rotation",
]
