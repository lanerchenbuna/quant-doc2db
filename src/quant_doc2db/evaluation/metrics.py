"""Deterministic evaluation metrics enforcing BS024 end-to-end denominators and North Star VAF/$."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from quant_doc2db.contracts.common import Contract, Money


def _ratio_or_none(num: int, den: int) -> Decimal | None:
    if den <= 0:
        return None
    val = (Decimal(num) / Decimal(den)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if val == val.to_integral_value():
        return val.quantize(Decimal("0.1"))
    return Decimal(format(val, "f").rstrip("0"))


class EvaluationInput(Contract):
    schema_version: Literal["evaluation_input.v1"] = "evaluation_input.v1"
    gold_relevant_documents: int
    routed_relevant_documents: int
    gold_required_fields: int
    extracted_correct_fields: int
    incorrect_fields: int
    abstained_or_null_fields: int = 0
    checked_grounded_items: int = 0
    verified_grounded_items: int = 0
    sign_checked_items: int = 0
    sign_correct_items: int = 0
    scale_checked_items: int = 0
    scale_correct_items: int = 0
    auto_released_facts: int = 0
    auto_released_bad_facts: int = 0
    human_review_items: int = 0
    total_evaluated_items: int = 0
    total_cost_usd: Money = Decimal("0")


class EvaluationReport(Contract):
    schema_version: Literal["evaluation_report.v1"] = "evaluation_report.v1"
    document_recall: Money | None
    field_recall: Money | None
    output_precision: Money | None
    evidence_grounding_accuracy: Money | None
    sign_accuracy: Money | None
    scale_accuracy: Money | None
    silent_bad_release_rate: Money | None
    human_review_rate: Money | None
    cost_per_verified_fact_usd: Money | None
    verified_auditable_facts_per_dollar: Money | None
    routed_missed_documents: int
    abstained_or_missing_in_recall_denominator: int


def compute_evaluation_metrics(inp: EvaluationInput) -> EvaluationReport:
    """Computes end-to-end recall/precision preserving routing misses and abstentions (BS024)."""
    if (
        inp.gold_relevant_documents < 0
        or inp.routed_relevant_documents < 0
        or inp.routed_relevant_documents > inp.gold_relevant_documents
    ):
        raise ValueError("invalid document routing counts")
    if (
        inp.gold_required_fields < 0
        or inp.extracted_correct_fields < 0
        or inp.incorrect_fields < 0
        or inp.extracted_correct_fields + inp.incorrect_fields > inp.gold_required_fields
    ):
        raise ValueError("invalid field extraction counts")

    output_total = inp.extracted_correct_fields + inp.incorrect_fields
    missed_docs = inp.gold_relevant_documents - inp.routed_relevant_documents
    unextracted = inp.gold_required_fields - output_total

    cost_per_fact: Decimal | None = None
    vaf_per_dollar: Decimal | None = None
    if inp.extracted_correct_fields > 0 and inp.total_cost_usd > 0:
        cost_per_fact = (inp.total_cost_usd / Decimal(inp.extracted_correct_fields)).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_UP
        )
        if inp.auto_released_bad_facts == 0:
            vaf_per_dollar = (Decimal(inp.extracted_correct_fields) / inp.total_cost_usd).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )

    review_den = (
        inp.total_evaluated_items if inp.total_evaluated_items > 0 else inp.gold_required_fields
    )
    report = EvaluationReport(
        document_recall=_ratio_or_none(inp.routed_relevant_documents, inp.gold_relevant_documents),
        field_recall=_ratio_or_none(inp.extracted_correct_fields, inp.gold_required_fields),
        output_precision=_ratio_or_none(inp.extracted_correct_fields, output_total),
        evidence_grounding_accuracy=_ratio_or_none(
            inp.verified_grounded_items, inp.checked_grounded_items
        ),
        sign_accuracy=_ratio_or_none(inp.sign_correct_items, inp.sign_checked_items),
        scale_accuracy=_ratio_or_none(inp.scale_correct_items, inp.scale_checked_items),
        silent_bad_release_rate=_ratio_or_none(
            inp.auto_released_bad_facts, inp.auto_released_facts
        ),
        human_review_rate=_ratio_or_none(inp.human_review_items, review_den),
        cost_per_verified_fact_usd=cost_per_fact,
        verified_auditable_facts_per_dollar=vaf_per_dollar,
        routed_missed_documents=missed_docs,
        abstained_or_missing_in_recall_denominator=max(inp.abstained_or_null_fields, unextracted),
    )
    return EvaluationReport.model_validate_json(report.model_dump_json())


class RepairComparisonInput(Contract):
    baseline_errors: int
    repaired_errors_fixed: int
    new_errors_introduced: int
    extra_cost_usd: Money = Decimal("0")
    human_review_before: int = 0
    human_review_after: int = 0


class RepairComparisonReport(Contract):
    net_error_reduction: int
    final_errors: int
    repair_beneficial: bool
    human_review_delta: int
    extra_cost_usd: Money


def compare_repair_net_gain(inp: RepairComparisonInput) -> RepairComparisonReport:
    net = inp.repaired_errors_fixed - inp.new_errors_introduced
    final_err = inp.baseline_errors - net
    return RepairComparisonReport(
        net_error_reduction=net,
        final_errors=final_err,
        repair_beneficial=(net > 0 and inp.new_errors_introduced == 0),
        human_review_delta=inp.human_review_after - inp.human_review_before,
        extra_cost_usd=inp.extra_cost_usd,
    )
