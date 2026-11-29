"""Deterministic 7-step Decimal normalization; never re-scales normalized values or guesses."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Literal

from quant_doc2db.contracts.candidate import RawCandidate, RawObservation
from quant_doc2db.contracts.common import EVIDENCE_ROLES_COUNT, FieldId, Issue, ValueStatus
from quant_doc2db.contracts.evidence import EVIDENCE_ROLES, EvidenceDraft, EvidenceSet
from quant_doc2db.contracts.reports import NormalizationResult, NormalizedObservation
from quant_doc2db.validation.compiler import (
    ARITHMETIC_CONTEXT,
    CompiledRuleSet,
    NormalizationSpec,
    RoundingMode,
)

NORMALIZATION_VERSION = "normalization.v1"
ALIAS_VERSION = "balance_sheet_aliases.v2"


class PeriodDerivationError(ValueError):
    """Raised when attempting to difference instant balance-sheet balances into a flow."""

    def __init__(self, reason_code: str = "instant_fact_cannot_be_differenced_as_duration") -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


def reject_instant_period_derivation(
    *,
    period_kind: Literal["instant", "duration"],
    operation: str,
) -> None:
    """Enforces BS014: two instant balance-sheet dates cannot produce a single-quarter fact."""
    if period_kind == "instant":
        raise PeriodDerivationError("instant_fact_cannot_be_differenced_as_duration")
    raise PeriodDerivationError(f"unsupported_period_operation:{operation}")


@dataclass(frozen=True)
class FieldNormalization:
    value_status: ValueStatus
    raw_value: str | None
    raw_unit: str | None
    normalized_value: Decimal | None
    unit_scale: Decimal | None
    display_decimals: int | None
    rounding_mode: RoundingMode | None
    rounding_basis: str | None
    quantum: Decimal | None
    rounding_error_bound: Decimal | None
    missing_reason: str | None
    issue_code: str | None
    issue_reason: str | None
    steps: tuple[str, ...]


def _trim_integral_zeros(value: Decimal) -> Decimal:
    if value == value.to_integral_value():
        return value.quantize(Decimal("1"))
    return Decimal(format(value, "f").rstrip("0"))


def _promote_evidence(draft: EvidenceDraft) -> EvidenceSet | None:
    if all(bool(getattr(draft, role)) for role in EVIDENCE_ROLES):
        return EvidenceSet(
            schema_version="evidence.v1",
            evidence_id=draft.evidence_id,
            document_version_id=draft.document_version_id,
            value_cells=draft.value_cells,
            row_label_cells=draft.row_label_cells,
            column_header_cells=draft.column_header_cells,
            unit_cells=draft.unit_cells,
            scope_cells=draft.scope_cells,
        )
    return None


def resolve_field_label(
    raw_label: str, ruleset: CompiledRuleSet
) -> tuple[FieldId | None, tuple[FieldId, ...]]:
    """Exact audited alias match only (ignoring PDF line-wrap whitespace); partial -> suggestion."""
    cleaned = re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw_label))
    if not cleaned:
        return None, ()
    for fid, aliases in ruleset.field_labels.items():
        norm_aliases = tuple(
            re.sub(r"\s+", "", unicodedata.normalize("NFKC", alias)) for alias in aliases
        )
        if cleaned in norm_aliases:
            return fid, (fid,)
    stripped_paren = re.sub(r"\([^)]*\)", "", cleaned)
    suggestions = tuple(
        fid
        for fid, aliases in ruleset.field_labels.items()
        if any(
            norm_alias in cleaned
            or cleaned in norm_alias
            or (bool(stripped_paren) and stripped_paren == norm_alias)
            for alias in aliases
            if (norm_alias := re.sub(r"\s+", "", unicodedata.normalize("NFKC", alias)))
        )
    )
    return None, suggestions


def normalize_token(
    raw_value: str | None,
    raw_unit: str | None,
    spec: NormalizationSpec,
    *,
    rounding_mode: RoundingMode = "unspecified",
    rounding_basis: str | None = None,
) -> FieldNormalization:
    """Deterministic 7-step token normalization from immutable raw text (DESIGN §6.1)."""
    if rounding_mode not in spec.rounding_modes:
        raise ValueError(f"unsupported rounding mode: {rounding_mode}")
    if rounding_mode in {"nearest", "exact"} and (
        rounding_basis is None or not rounding_basis.strip()
    ):
        raise ValueError("nearest/exact rounding requires an explicit basis")

    if raw_value is None:
        return FieldNormalization(
            value_status="not_reported",
            raw_value=None,
            raw_unit=None,
            normalized_value=None,
            unit_scale=None,
            display_decimals=None,
            rounding_mode=None,
            rounding_basis=None,
            quantum=None,
            rounding_error_bound=None,
            missing_reason="RAW_VALUE_MISSING",
            issue_code="RAW_VALUE_MISSING",
            issue_reason="raw token is null",
            steps=("null_raw_token",),
        )
    if not isinstance(raw_value, str):
        raise TypeError("raw_value must be immutable text, never numeric or pre-scaled")

    # Step 1: NFKC + strip + canonicalize permitted minus characters on a working copy.
    work = unicodedata.normalize("NFKC", raw_value).strip()
    for ch in spec.minus_characters_to_ascii:
        work = work.replace(ch, "-")
    steps: list[str] = ["nfkc_strip_minus"]

    # Step 2: Match null_markers before numeric parsing; never coerce to zero.
    if work in spec.null_markers:
        marker_label = work if work else "<empty>"
        reason = f"NULL_MARKER:{marker_label}"
        return FieldNormalization(
            value_status="not_reported",
            raw_value=raw_value if raw_value.strip() else None,
            raw_unit=None,
            normalized_value=None,
            unit_scale=None,
            display_decimals=None,
            rounding_mode=None,
            rounding_basis=None,
            quantum=None,
            rounding_error_bound=None,
            missing_reason=reason,
            issue_code="NULL_MARKER_NOT_REPORTED",
            issue_reason=f"matched null marker {marker_label}",
            steps=(*steps, "matched_null_marker"),
        )

    # Step 3: Outer parentheses negative vs contradictory sign/parentheses forms.
    paren_match = spec.negative_parentheses_pattern.fullmatch(work)
    negative_from_parens = False
    if paren_match is not None:
        inner = paren_match.group(1)
        if (
            not inner
            or inner != inner.strip()
            or inner.startswith(("+", "-"))
            or "(" in inner
            or ")" in inner
        ):
            return FieldNormalization(
                value_status="conflicting",
                raw_value=raw_value,
                raw_unit=None,
                normalized_value=None,
                unit_scale=None,
                display_decimals=None,
                rounding_mode=None,
                rounding_basis=None,
                quantum=None,
                rounding_error_bound=None,
                missing_reason="SIGN_PARENTHESES_CONFLICT",
                issue_code="SIGN_PARENTHESES_CONFLICT",
                issue_reason="contradictory sign and parentheses require human review",
                steps=(*steps, "sign_parentheses_conflict"),
            )
        negative_from_parens = True
        numeric_candidate = inner
        steps.append("parentheses_negative")
    elif ("(" in work or ")" in work) and work.startswith(("+", "-")) and work[1:].startswith("("):
        return FieldNormalization(
            value_status="conflicting",
            raw_value=raw_value,
            raw_unit=None,
            normalized_value=None,
            unit_scale=None,
            display_decimals=None,
            rounding_mode=None,
            rounding_basis=None,
            quantum=None,
            rounding_error_bound=None,
            missing_reason="SIGN_PARENTHESES_CONFLICT",
            issue_code="SIGN_PARENTHESES_CONFLICT",
            issue_reason="leading sign combined with parentheses requires human review",
            steps=(*steps, "sign_parentheses_conflict"),
        )
    else:
        numeric_candidate = work

    # Step 4: Validate grouping and decimal syntax; reject NaN/Inf/exponent/OCR substitutions.
    if spec.numeric_pattern.fullmatch(numeric_candidate) is None:
        return FieldNormalization(
            value_status="conflicting",
            raw_value=raw_value,
            raw_unit=None,
            normalized_value=None,
            unit_scale=None,
            display_decimals=None,
            rounding_mode=None,
            rounding_basis=None,
            quantum=None,
            rounding_error_bound=None,
            missing_reason="NUMERIC_FORMAT_INVALID",
            issue_code="NUMERIC_FORMAT_INVALID",
            issue_reason="raw token failed strict grouping/decimal lexical pattern",
            steps=(*steps, "numeric_format_invalid"),
        )
    steps.append("lexical_syntax_verified")

    # Step 5: Extract display_decimals preserving trailing zeros, enforce 38 sig digits / 12 scale.
    clean = numeric_candidate.replace(",", "")
    explicit_negative = clean.startswith("-")
    unsigned = clean.lstrip("+-")
    int_part, frac_part = unsigned.split(".", 1) if "." in unsigned else (unsigned, "")
    display_decimals = len(frac_part)
    if display_decimals > spec.maximum_display_decimals:
        return FieldNormalization(
            value_status="conflicting",
            raw_value=raw_value,
            raw_unit=None,
            normalized_value=None,
            unit_scale=None,
            display_decimals=None,
            rounding_mode=None,
            rounding_basis=None,
            quantum=None,
            rounding_error_bound=None,
            missing_reason="DISPLAY_DECIMALS_EXCEEDED",
            issue_code="NUMERIC_FORMAT_INVALID",
            issue_reason="display decimals exceed maximum_display_decimals",
            steps=(*steps, "display_decimals_exceeded"),
        )
    sig_digits = (int_part + frac_part).lstrip("0")
    if (len(sig_digits) if sig_digits else 1) > spec.maximum_precision:
        return FieldNormalization(
            value_status="conflicting",
            raw_value=raw_value,
            raw_unit=None,
            normalized_value=None,
            unit_scale=None,
            display_decimals=None,
            rounding_mode=None,
            rounding_basis=None,
            quantum=None,
            rounding_error_bound=None,
            missing_reason="SIGNIFICANT_PRECISION_EXCEEDED",
            issue_code="NUMERIC_FORMAT_INVALID",
            issue_reason="significant digits exceed maximum_precision",
            steps=(*steps, "significant_precision_exceeded"),
        )

    # Step 6: Unit lookup from same-document/column audited alias map (no cross-doc guessing).
    cleaned_unit = unicodedata.normalize("NFKC", raw_unit).strip() if raw_unit else None
    if not cleaned_unit or cleaned_unit not in spec.unit_scale:
        return FieldNormalization(
            value_status="unreadable",
            raw_value=raw_value,
            raw_unit=None,
            normalized_value=None,
            unit_scale=None,
            display_decimals=None,
            rounding_mode=None,
            rounding_basis=None,
            quantum=None,
            rounding_error_bound=None,
            missing_reason="UNIT_UNKNOWN",
            issue_code="UNIT_UNKNOWN",
            issue_reason="unit is missing or not in audited unit_scale aliases",
            steps=(*steps, "unit_unknown"),
        )
    unit_scale = spec.unit_scale[cleaned_unit]

    # Step 7: Compute normalized_value, quantum and rounding_error_bound in prec=68 context.
    is_negative = negative_from_parens or explicit_negative
    signed_text = f"-{unsigned}" if is_negative else unsigned
    with localcontext(ARITHMETIC_CONTEXT):
        base_amount = Decimal(signed_text)
        scaled_amount = base_amount * unit_scale
        if scaled_amount == 0 and scaled_amount.is_signed():
            # Preserve exact decimal places (e.g. 0.00) without a negative zero sign.
            scaled_amount = -scaled_amount
        quantum_raw = unit_scale / (Decimal(10) ** display_decimals)
        quantum = _trim_integral_zeros(quantum_raw)
        if rounding_mode == "nearest":
            bound = _trim_integral_zeros(quantum_raw / Decimal(2))
        elif rounding_mode == "exact":
            bound = Decimal(0)
        else:
            bound = quantum
    steps.extend(["unit_scaled_decimal", f"tolerance:{rounding_mode}"])

    return FieldNormalization(
        value_status="observed",
        raw_value=raw_value,
        raw_unit=raw_unit,
        normalized_value=scaled_amount,
        unit_scale=unit_scale,
        display_decimals=display_decimals,
        rounding_mode=rounding_mode,
        rounding_basis=rounding_basis,
        quantum=quantum,
        rounding_error_bound=bound,
        missing_reason=None,
        issue_code=None,
        issue_reason=None,
        steps=tuple(steps),
    )


class Normalizer:
    """Produces a contract-validated NormalizationResult from an immutable RawCandidate."""

    def __init__(
        self,
        ruleset: CompiledRuleSet,
        *,
        normalization_version: str = NORMALIZATION_VERSION,
        alias_version: str = ALIAS_VERSION,
    ) -> None:
        self.ruleset = ruleset
        self.normalization_version = normalization_version
        self.alias_version = alias_version

    def normalize(
        self,
        candidate: RawCandidate,
        *,
        candidate_bytes: bytes | None = None,
        rounding_mode: RoundingMode = "unspecified",
        rounding_basis: str | None = None,
    ) -> NormalizationResult:
        # Always re-validate from transport JSON so callers cannot pass mutated objects.
        serialized = candidate.model_dump_json()
        candidate = RawCandidate.model_validate_json(serialized)
        default_bytes = json.dumps(
            candidate.model_dump(mode="json"),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        candidate_sha256 = hashlib.sha256(
            candidate_bytes if candidate_bytes is not None else default_bytes
        ).hexdigest()

        raw_unit = candidate.context.raw_unit
        normalized_fields: dict[FieldId, NormalizedObservation] = {}
        issues: list[Issue] = []
        trace_steps: list[str] = [
            f"ruleset:{self.ruleset.ruleset_id}@{self.ruleset.rule_version}",
            f"rounding_mode:{rounding_mode}",
        ]

        for field_id, obs in candidate.fields.items():
            field_obs, field_issue, field_steps = self._normalize_field(
                field_id,
                obs,
                raw_unit=raw_unit,
                rounding_mode=rounding_mode,
                rounding_basis=rounding_basis,
            )
            normalized_fields[field_id] = field_obs
            trace_steps.extend(f"{field_id}:{step}" for step in field_steps)
            if field_issue is not None:
                issues.append(field_issue)

        return NormalizationResult(
            schema_version="normalization_result.v1",
            candidate_version_id=candidate.candidate_version_id,
            candidate_sha256=candidate_sha256,
            document_version_id=candidate.document_version_id,
            normalization_version=self.normalization_version,
            alias_version=self.alias_version,
            fields=normalized_fields,
            transformation_steps=tuple(trace_steps),
            issues=tuple(issues),
        )

    def _normalize_field(
        self,
        field_id: FieldId,
        obs: RawObservation,
        *,
        raw_unit: str | None,
        rounding_mode: RoundingMode,
        rounding_basis: str | None,
    ) -> tuple[NormalizedObservation, Issue | None, tuple[str, ...]]:
        complete_evidence = _promote_evidence(obs.evidence)
        ev_ids = (obs.evidence.evidence_id,)

        if obs.value_status != "observed":
            # Non-observed fields never become 0; preserve exact status and missing_reason.
            marker_note = obs.missing_reason or "NON_OBSERVED"
            if obs.raw_value is not None:
                # If raw_value holds a null marker (e.g. BS003 "—"), ensure marker is preserved.
                token_result = normalize_token(
                    obs.raw_value,
                    raw_unit,
                    self.ruleset.normalization,
                    rounding_mode=rounding_mode,
                    rounding_basis=rounding_basis,
                )
                if token_result.missing_reason and obs.raw_value not in marker_note:
                    marker_note = f"{marker_note} ({obs.raw_value})"
            info_code = (
                "INFO_NON_OBSERVED_FIELD"
                if obs.value_status in {"not_reported", "not_applicable"}
                else "UNRESOLVED_NON_OBSERVED_FIELD"
            )
            return (
                NormalizedObservation(
                    value_status=obs.value_status,
                    raw_value=obs.raw_value,
                    raw_unit=None,
                    normalized_value=None,
                    unit_scale=None,
                    display_decimals=None,
                    rounding_mode=None,
                    rounding_basis=None,
                    quantum=None,
                    rounding_error_bound=None,
                    evidence=complete_evidence,
                    missing_reason=marker_note,
                ),
                Issue(
                    code=info_code,
                    reason=marker_note,
                    field_id=field_id,
                    evidence_ids=ev_ids,
                ),
                (f"preserved_status:{obs.value_status}",),
            )

        token_result = normalize_token(
            obs.raw_value,
            raw_unit,
            self.ruleset.normalization,
            rounding_mode=rounding_mode,
            rounding_basis=rounding_basis,
        )
        if token_result.value_status != "observed":
            assert token_result.missing_reason is not None
            assert token_result.issue_code is not None
            assert token_result.issue_reason is not None
            return (
                NormalizedObservation(
                    value_status=token_result.value_status,
                    raw_value=token_result.raw_value,
                    raw_unit=None,
                    normalized_value=None,
                    unit_scale=None,
                    display_decimals=None,
                    rounding_mode=None,
                    rounding_basis=None,
                    quantum=None,
                    rounding_error_bound=None,
                    evidence=complete_evidence,
                    missing_reason=token_result.missing_reason,
                ),
                Issue(
                    code=token_result.issue_code,
                    reason=token_result.issue_reason,
                    field_id=field_id,
                    evidence_ids=ev_ids,
                ),
                token_result.steps,
            )

        if complete_evidence is None:
            return (
                NormalizedObservation(
                    value_status="unreadable",
                    raw_value=obs.raw_value,
                    raw_unit=None,
                    normalized_value=None,
                    unit_scale=None,
                    display_decimals=None,
                    rounding_mode=None,
                    rounding_basis=None,
                    quantum=None,
                    rounding_error_bound=None,
                    evidence=None,
                    missing_reason="INCOMPLETE_OBSERVED_EVIDENCE",
                ),
                Issue(
                    code="INCOMPLETE_OBSERVED_EVIDENCE",
                    reason=(
                        f"observed value requires all {EVIDENCE_ROLES_COUNT} non-empty "
                        "evidence roles"
                    ),
                    field_id=field_id,
                    evidence_ids=ev_ids,
                ),
                (*token_result.steps, "incomplete_evidence_demoted"),
            )

        return (
            NormalizedObservation(
                value_status="observed",
                raw_value=token_result.raw_value,
                raw_unit=token_result.raw_unit,
                normalized_value=token_result.normalized_value,
                unit_scale=token_result.unit_scale,
                display_decimals=token_result.display_decimals,
                rounding_mode=token_result.rounding_mode,
                rounding_basis=token_result.rounding_basis,
                quantum=token_result.quantum,
                rounding_error_bound=token_result.rounding_error_bound,
                evidence=complete_evidence,
                missing_reason=None,
            ),
            None,
            token_result.steps,
        )
