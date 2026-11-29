"""Deterministic publication QualityGate producing strict GateReport.v1 without bypasses."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from quant_doc2db.contracts.candidate import ContextKey, RawCandidate
from quant_doc2db.contracts.common import RULE_IDS, CheckState
from quant_doc2db.contracts.reports import (
    EvidenceReport,
    GateReport,
    NormalizationResult,
    RuleResult,
)
from quant_doc2db.validation.compiler import CompiledRuleSet
from quant_doc2db.validation.reconciliation import ReconciliationResult

MVP_SUPPORT_CONTEXT: tuple[tuple[ContextKey, str], ...] = (
    ("industry_profile", "non_financial"),
    ("statement_type", "balance_sheet"),
    ("scope", "consolidated"),
    ("period_kind", "instant"),
    ("currency", "CNY"),
    ("presentation", "classified"),
)
INFORMATIONAL_ISSUE_CODES: frozenset[str] = frozenset({"INFO_NON_OBSERVED_FIELD"})


class QualityGate:
    """Aggregates scope, required fields, evidence, hard rules, and restatement reconciliation.

    No confidence-threshold shortcut or silent UNKNOWN -> WARN downgrade exists.
    """

    @classmethod
    def decide(
        cls,
        *,
        candidate: RawCandidate,
        normalization: NormalizationResult,
        evidence_report: EvidenceReport,
        rule_results: Sequence[RuleResult],
        ruleset: CompiledRuleSet,
        reconciliation: ReconciliationResult | None = None,
        scope_evidence_ids: Sequence[UUID] = (),
    ) -> GateReport:
        binding = (
            normalization.candidate_version_id,
            normalization.candidate_sha256,
            normalization.document_version_id,
        )
        if (candidate.candidate_version_id, candidate.document_version_id) != (
            binding[0],
            binding[2],
        ):
            raise ValueError("candidate and normalization bindings differ")
        if (
            evidence_report.candidate_version_id,
            evidence_report.candidate_sha256,
            evidence_report.document_version_id,
        ) != binding:
            raise ValueError("evidence report binding differs from normalization")
        rules_tuple = tuple(rule_results)
        if {r.rid for r in rules_tuple} != RULE_IDS:
            raise ValueError("quality gate requires all five registered rule results")
        if any(r.rule_version != ruleset.rule_version for r in rules_tuple):
            raise ValueError("rule result version differs from compiled ruleset")

        recon = reconciliation or ReconciliationResult(
            state="PRIOR_UNAVAILABLE",
            differences=(),
            difference_explanation=None,
            evidence_ids=(),
        )

        scope_state, resolved_scope_ev, scope_reasons = cls._evaluate_scope(
            candidate=candidate,
            normalization=normalization,
            evidence_report=evidence_report,
            explicit_scope_ev=scope_evidence_ids,
        )
        req_state, req_reasons = cls._evaluate_required_fields(normalization, ruleset)

        reasons: list[str] = []
        reasons.extend(scope_reasons)
        reasons.extend(req_reasons)

        for check in evidence_report.checks:
            if check.state in {"FAIL", "UNKNOWN"}:
                reasons.append(check.reason_code)

        for issue in normalization.issues:
            if issue.code not in INFORMATIONAL_ISSUE_CODES:
                reasons.append(issue.code)

        for rule_res in rules_tuple:
            if rule_res.state in {"FAIL", "UNKNOWN"}:
                reasons.append(rule_res.reason_code)

        unexplained_diff = recon.state == "DIFFERENCE" and not (
            recon.difference_explanation and recon.evidence_ids
        )
        if unexplained_diff:
            reasons.append("CROSS_PUBLICATION_DIFFERENCE_NEEDS_REVIEW")

        has_hard_failure = (
            scope_state == "FAIL"
            or req_state == "FAIL"
            or evidence_report.state == "FAIL"
            or any(r.state == "FAIL" for r in rules_tuple)
            or any(issue.code == "NUMERIC_FORMAT_INVALID" for issue in normalization.issues)
        )

        overall_status: Literal["PASS", "NEEDS_REVIEW", "QUARANTINED"]
        if has_hard_failure:
            overall_status = "QUARANTINED"
        elif (
            scope_state == "PASS"
            and bool(resolved_scope_ev)
            and req_state == "PASS"
            and evidence_report.state == "PASS"
            and all(r.state in {"PASS", "NOT_APPLICABLE"} for r in rules_tuple)
            and all(issue.code in INFORMATIONAL_ISSUE_CODES for issue in normalization.issues)
            and not unexplained_diff
        ):
            overall_status = "PASS"
            if recon.state == "DIFFERENCE":
                reasons.append("RECONCILIATION_DIFFERENCE_EXPLAINED")
            reasons.append("GATE_PASSED")
        else:
            overall_status = "NEEDS_REVIEW"
            if not reasons:
                reasons.append("GATE_NEEDS_REVIEW")

        dedup_reasons = tuple(dict.fromkeys(reasons)) or ("GATE_EVALUATED",)
        report = GateReport(
            schema_version="gate_report.v1",
            candidate_version_id=normalization.candidate_version_id,
            candidate_sha256=normalization.candidate_sha256,
            document_version_id=normalization.document_version_id,
            rule_version=ruleset.rule_version,
            overall_status=overall_status,
            scope_state=scope_state,
            scope_evidence_ids=resolved_scope_ev if scope_state == "PASS" else (),
            required_fields_state=req_state,
            evidence_report=evidence_report,
            rule_results=rules_tuple,
            reconciliation_state=recon.state,
            difference_explanation=recon.difference_explanation,
            reconciliation_evidence_ids=recon.evidence_ids,
            reason_codes=dedup_reasons,
        )
        return GateReport.model_validate_json(report.model_dump_json())

    @staticmethod
    def _evaluate_scope(
        *,
        candidate: RawCandidate,
        normalization: NormalizationResult,
        evidence_report: EvidenceReport,
        explicit_scope_ev: Sequence[UUID],
    ) -> tuple[CheckState, tuple[UUID, ...], list[str]]:
        reasons: list[str] = []
        scope_fail_checks = [
            c.reason_code
            for c in evidence_report.checks
            if c.role == "scope_cells" and c.state == "FAIL"
        ]
        currency_fail_checks = [
            c.reason_code
            for c in evidence_report.checks
            if c.reason_code == "CURRENCY_MISMATCH" and c.state == "FAIL"
        ]
        if scope_fail_checks or currency_fail_checks:
            reasons.extend(scope_fail_checks)
            reasons.extend(currency_fail_checks)
            return "FAIL", (), reasons

        ctx_dump = candidate.context.model_dump(mode="json")
        has_unknown = False
        for key, expected in MVP_SUPPORT_CONTEXT:
            actual = ctx_dump.get(key)
            has_ev = bool(candidate.context_evidence.get(key))
            if actual is None or not has_ev:
                has_unknown = True
                continue
            if str(actual) != expected:
                reasons.append("scope_mismatch" if key == "scope" else "OUT_OF_SCOPE")
                return "FAIL", (), reasons

        if has_unknown or any(
            c.role == "scope_cells" and c.state == "UNKNOWN" for c in evidence_report.checks
        ):
            reasons.append("SUPPORT_SCOPE_UNKNOWN")
            return "UNKNOWN", (), reasons

        ev_ids: list[UUID] = list(explicit_scope_ev)
        for check in evidence_report.checks:
            if check.role == "scope_cells" and check.state == "PASS" and check.evidence_id:
                ev_ids.append(check.evidence_id)
        for obs in normalization.fields.values():
            if obs.evidence is not None:
                ev_ids.append(obs.evidence.evidence_id)
        dedup = tuple(dict.fromkeys(ev_ids))
        if not dedup:
            reasons.append("SUPPORT_SCOPE_UNKNOWN")
            return "UNKNOWN", (), reasons
        return "PASS", dedup, reasons

    @staticmethod
    def _evaluate_required_fields(
        normalization: NormalizationResult,
        ruleset: CompiledRuleSet,
    ) -> tuple[CheckState, list[str]]:
        reasons: list[str] = []
        has_fail = False
        has_unknown = False
        for fid in sorted(ruleset.required_fields):
            obs = normalization.fields[fid]
            if obs.value_status == "observed" and obs.normalized_value is not None:
                continue
            if obs.missing_reason in {
                "NUMERIC_FORMAT_INVALID",
                "DISPLAY_DECIMALS_EXCEEDED",
                "SIGNIFICANT_PRECISION_EXCEEDED",
            }:
                has_fail = True
                reasons.append("NUMERIC_FORMAT_INVALID")
            else:
                has_unknown = True
                reasons.append("REQUIRED_FIELD_NOT_OBSERVED")
        if has_fail:
            return "FAIL", reasons
        if has_unknown:
            return "UNKNOWN", reasons
        return "PASS", reasons
