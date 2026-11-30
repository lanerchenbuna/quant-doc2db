"""Identity-aware benchmark scoring, independent of the release gate.

Missing gold fields stay in recall; duplicate and unexpected predictions stay in
precision and release denominators. A balanced sum is not evidence of correct members.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, Inexact, Rounded, localcontext
from typing import Any

from quant_doc2db.contracts.generalized import DimensionalFactBundle, GeneralizedVerificationReport
from quant_doc2db.extraction.grounding import numeric_token_in_text
from quant_doc2db.validation.compiler import ARITHMETIC_CONTEXT


def identity(label: str) -> str:
    label = label.casefold().replace("&", "and")
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", label)


@dataclass(frozen=True)
class ScoredOutput:
    correct: frozenset[str]
    wrong: frozenset[str]
    missing: frozenset[str]
    predicted: int
    bad: int
    grounded: int
    auditable_correct: int


def score_output(
    entry: dict[str, Any],
    bundle: DimensionalFactBundle,
    report: GeneralizedVerificationReport,
) -> ScoredOutput:
    gold = {g["field_id"]: g for g in entry["gold"]}
    correct: set[str] = set()
    wrong: set[str] = set()
    used: set[str] = set()
    bad = predicted = grounded = auditable = 0
    observations = {o.item_id: o for o in bundle.observations}
    grounds = {g.target_id: g.state == "PASS" for g in report.grounding_checks}
    context_ok = (
        bundle.issuer_id == entry["issuer_id"]
        and bundle.period_end.isoformat() == entry["period_end"]
        and str(bundle.period_start) == entry["period_start"]
        and bundle.currency == entry["currency"]
        and bundle.scope == "consolidated"
    )
    for item in report.normalized_items:
        obs = observations[item.item_id]
        if item.metric_id not in {
            g.get("metric_id", "revenue") for g in gold.values()
        } or obs.value_status not in {"observed", "not_applicable", "not_reported"}:
            continue
        if obs.value_status == "not_reported" and not (obs.span_evidence or obs.cell_evidence):
            continue
        predicted += 1
        is_grounded = grounds.get(item.item_id, False)
        grounded += int(is_grounded)
        aliases = {identity(obs.member_label)}
        matches = [
            key
            for key, g in gold.items()
            if key not in used
            and g.get("metric_id", "revenue") == item.metric_id
            and g["semantic_role"] == item.semantic_role
            and (
                not g.get("evidence_row_marker")
                or any(
                    g["evidence_row_marker"] in line
                    and obs.raw_value is not None
                    and numeric_token_in_text(obs.raw_value, line)
                    for span in obs.span_evidence
                    for line in span.verbatim_quote.splitlines()
                )
            )
            and (
                (g["value_status"] == "not_applicable" and item.value_status == "not_applicable")
                or aliases.intersection(identity(a) for a in g["aliases"])
                # Multi-metric corpora store the original column caption separately
                # from the legacy caption-with-row-suffix aliases. Metric identity
                # is already required above; never equate different profit concepts.
                or (
                    item.metric_id != "revenue"
                    and g.get("member") is not None
                    and identity(str(g["member"])) in aliases
                )
            )
        ]
        if len(matches) != 1 or not context_ok:
            bad += 1
            continue
        key = matches[0]
        used.add(key)
        expected = gold[key]
        value_ok = item.value_status == expected["value_status"] and (
            item.value_status in {"not_applicable", "not_reported"}
            or item.normalized_value == Decimal(expected["value"])
        )
        if value_ok:
            correct.add(key)
            auditable += int(is_grounded)
        else:
            wrong.add(key)
            bad += 1
    return ScoredOutput(
        frozenset(correct),
        frozenset(wrong),
        frozenset(gold.keys() - used),
        predicted,
        bad,
        grounded,
        auditable,
    )


def ratio(numerator: int | Decimal, denominator: int | Decimal) -> str | None:
    if not denominator:
        return None
    with localcontext(ARITHMETIC_CONTEXT) as context:
        context.traps[Inexact] = False
        context.traps[Rounded] = False
        return format(
            (Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.000001")), "f"
        )


@dataclass
class ArmCounts:
    documents: int = 0
    routed_documents: int = 0
    gold: int = 0
    correct: int = 0
    predicted: int = 0
    bad: int = 0
    missing: int = 0
    grounded: int = 0
    auditable_correct: int = 0
    released: int = 0
    released_documents: int = 0
    released_bad: int = 0
    released_auditable_correct: int = 0
    review: int = 0
    cost: Decimal = Decimal("0")
    cost_known: bool = True

    def add(
        self,
        score: ScoredOutput,
        *,
        required: int,
        routed: bool,
        release: bool,
        cost: Decimal | None,
    ) -> None:
        self.documents += 1
        self.routed_documents += int(routed)
        self.gold += required
        self.correct += len(score.correct)
        self.predicted += score.predicted
        self.bad += score.bad
        self.missing += len(score.missing)
        self.grounded += score.grounded
        self.auditable_correct += score.auditable_correct
        self.cost_known &= cost is not None
        with localcontext(ARITHMETIC_CONTEXT):
            self.cost += cost or Decimal("0")
        if release:
            self.released_documents += 1
            self.released += score.predicted
            self.released_bad += score.bad
            self.released_auditable_correct += score.auditable_correct
            self.review += len(score.missing)
        else:
            self.review += required

    def report(self) -> dict[str, Any]:
        return {
            "documents": self.documents,
            "gold_fields": self.gold,
            "correct_fields": self.correct,
            "predictions": self.predicted,
            "incorrect_predictions": self.bad,
            "abstained_or_missing_fields": self.missing,
            "auto_released_facts": self.released,
            "auto_released_documents": self.released_documents,
            "auto_released_bad_facts": self.released_bad,
            "verified_auditable_released_facts": self.released_auditable_correct,
            "routed_document_fraction": ratio(self.routed_documents, self.documents),
            "field_recall": ratio(self.correct, self.gold),
            "output_precision": ratio(self.correct, self.predicted),
            "source_readback_rate": ratio(self.grounded, self.predicted),
            "evidence_accuracy": ratio(self.auditable_correct, self.predicted),
            "silent_bad_release_rate": ratio(self.released_bad, self.released),
            "human_review_rate": ratio(self.review, self.gold),
            "total_api_cost_usd": format(self.cost, "f") if self.cost_known else None,
            "cost_per_filing_usd": ratio(self.cost, self.documents) if self.cost_known else None,
            "cost_per_verified_fact_usd": (
                ratio(self.cost, self.released_auditable_correct) if self.cost_known else None
            ),
            "verified_auditable_facts_per_dollar": (
                ratio(self.released_auditable_correct, self.cost)
                if self.cost_known and not self.released_bad
                else None
            ),
        }
