"""Cross-publication restatement reconciliation (DESIGN §7.3, rules/balance_sheet.yaml, BS013)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from quant_doc2db.contracts.candidate import RawCandidate
from quant_doc2db.contracts.common import FieldId, ValueStatus
from quant_doc2db.contracts.reports import NormalizationResult

ReconciliationState = Literal["NO_DIFFERENCE", "DIFFERENCE", "PRIOR_UNAVAILABLE"]


@dataclass(frozen=True)
class PriorFieldState:
    value_status: ValueStatus
    normalized_value: Decimal | None
    evidence_id: UUID


@dataclass(frozen=True)
class PriorPublicationBundle:
    """Published historical column from an earlier source document version."""

    document_version_id: UUID
    issuer_id: UUID
    as_of_date: date
    statement_type: Literal["balance_sheet"]
    scope: Literal["consolidated"]
    currency: Literal["CNY"]
    basis: Literal["as_reported", "adjusted"]
    fields: Mapping[FieldId, PriorFieldState]


@dataclass(frozen=True)
class FieldDifference:
    field_id: FieldId
    as_of_date: date
    older_document_version_id: UUID
    later_document_version_id: UUID
    older_value_status: ValueStatus
    later_value_status: ValueStatus
    older_value: Decimal | None
    later_value: Decimal | None
    older_evidence_id: UUID
    later_evidence_id: UUID | None


@dataclass(frozen=True)
class ReconciliationResult:
    state: ReconciliationState
    differences: tuple[FieldDifference, ...]
    difference_explanation: str | None
    evidence_ids: tuple[UUID, ...]
    automatic_numeric_patch: Literal[False] = False


class CrossPublicationReconciler:
    """Compares same-(issuer, as_of_date, statement_type, scope, currency) across publications.

    Never compares adjacent quarters as opening balances and never patches new values to match old.
    """

    @staticmethod
    def reconcile(
        candidate: RawCandidate,
        normalization: NormalizationResult,
        prior_bundles: Sequence[PriorPublicationBundle] = (),
        *,
        difference_explanation: str | None = None,
        restatement_evidence_ids: Sequence[UUID] = (),
    ) -> ReconciliationResult:
        if (
            normalization.candidate_version_id != candidate.candidate_version_id
            or normalization.document_version_id != candidate.document_version_id
        ):
            raise ValueError("candidate and normalization bindings differ")

        ctx = candidate.context
        if (
            candidate.issuer_id is None
            or ctx.as_of_date is None
            or ctx.statement_type != "balance_sheet"
            or ctx.scope != "consolidated"
            or ctx.currency != "CNY"
        ):
            return ReconciliationResult(
                state="PRIOR_UNAVAILABLE",
                differences=(),
                difference_explanation=None,
                evidence_ids=(),
            )

        # Match exact identity only; never use a prior quarter's balance as a reference.
        matching_priors = [
            prior
            for prior in prior_bundles
            if prior.document_version_id != candidate.document_version_id
            and prior.issuer_id == candidate.issuer_id
            and prior.as_of_date == ctx.as_of_date
            and prior.statement_type == ctx.statement_type
            and prior.scope == ctx.scope
            and prior.currency == ctx.currency
        ]
        if not matching_priors:
            return ReconciliationResult(
                state="PRIOR_UNAVAILABLE",
                differences=(),
                difference_explanation=None,
                evidence_ids=(),
            )

        differences: list[FieldDifference] = []
        collected_ev: list[UUID] = []
        for prior in matching_priors:
            for fid in sorted(prior.fields):
                old_field = prior.fields[fid]
                new_field = normalization.fields[fid]
                new_ev_id = (
                    new_field.evidence.evidence_id
                    if new_field.evidence is not None
                    else candidate.fields[fid].evidence.evidence_id
                )
                same_status = old_field.value_status == new_field.value_status
                same_value = old_field.normalized_value == new_field.normalized_value
                if not (same_status and same_value):
                    differences.append(
                        FieldDifference(
                            field_id=fid,
                            as_of_date=ctx.as_of_date,
                            older_document_version_id=prior.document_version_id,
                            later_document_version_id=candidate.document_version_id,
                            older_value_status=old_field.value_status,
                            later_value_status=new_field.value_status,
                            older_value=old_field.normalized_value,
                            later_value=new_field.normalized_value,
                            older_evidence_id=old_field.evidence_id,
                            later_evidence_id=new_ev_id,
                        )
                    )
                    collected_ev.append(old_field.evidence_id)
                    if new_ev_id is not None:
                        collected_ev.append(new_ev_id)

        if not differences:
            return ReconciliationResult(
                state="NO_DIFFERENCE",
                differences=(),
                difference_explanation=None,
                evidence_ids=(),
            )

        cleaned_explanation = (
            difference_explanation.strip()
            if difference_explanation and difference_explanation.strip()
            else None
        )
        explained_ev = (
            tuple(dict.fromkeys((*restatement_evidence_ids, *collected_ev)))
            if cleaned_explanation and restatement_evidence_ids
            else tuple(dict.fromkeys(collected_ev))
        )
        return ReconciliationResult(
            state="DIFFERENCE",
            differences=tuple(differences),
            difference_explanation=cleaned_explanation if restatement_evidence_ids else None,
            evidence_ids=explained_ev,
        )
