"""Deterministic Decimal normalization, audited alias lookup, and instant-fact guards."""

from quant_doc2db.normalization.normalizer import (
    ALIAS_VERSION,
    NORMALIZATION_VERSION,
    FieldNormalization,
    Normalizer,
    PeriodDerivationError,
    normalize_token,
    reject_instant_period_derivation,
    resolve_field_label,
)

__all__ = [
    "ALIAS_VERSION",
    "NORMALIZATION_VERSION",
    "FieldNormalization",
    "Normalizer",
    "PeriodDerivationError",
    "normalize_token",
    "reject_instant_period_derivation",
    "resolve_field_label",
]
