"""Deterministic structured anchor extraction (Inline XBRL, PDF Income Statement & Bridges)."""

from quant_doc2db.anchoring.ixbrl import (
    AnchorParseError,
    InlineXBRLAnchorAdapter,
    StatementAnchorBridge,
)
from quant_doc2db.anchoring.pdf_income import PdfIncomeAnchorExtractor

__all__ = [
    "AnchorParseError",
    "InlineXBRLAnchorAdapter",
    "PdfIncomeAnchorExtractor",
    "StatementAnchorBridge",
]
