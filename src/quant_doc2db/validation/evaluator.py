"""Deterministic rule applicability and Decimal AST evaluation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from decimal import Decimal, localcontext
from uuid import NAMESPACE_URL, UUID, uuid5

from quant_doc2db.contracts.candidate import ContextKey, RawCandidate
from quant_doc2db.contracts.reports import NormalizationResult, RuleResult
from quant_doc2db.validation.compiler import (
    ARITHMETIC_CONTEXT,
    CompiledRule,
    CompiledRuleSet,
    ContextCondition,
    DecimalExpr,
    Expr,
    FieldExpr,
    SubExpr,
    SumExpr,
)


def _trim_integral_zeros(value: Decimal) -> Decimal:
    if value == value.to_integral_value():
        return value.quantize(Decimal("1"))
    text = format(value, "f").rstrip("0")
    return Decimal(text)


def _eval_expr(expr: Expr, normalization: NormalizationResult) -> tuple[Decimal, Decimal]:
    if isinstance(expr, FieldExpr):
        obs = normalization.fields[expr.field_id]
        assert obs.normalized_value is not None and obs.rounding_error_bound is not None
        return obs.normalized_value, obs.rounding_error_bound
    if isinstance(expr, DecimalExpr):
        return expr.value, Decimal("0")
    if isinstance(expr, SumExpr):
        total_val = Decimal("0")
        total_err = Decimal("0")
        for child in expr.items:
            c_val, c_err = _eval_expr(child, normalization)
            total_val += c_val
            total_err += c_err
        return total_val, total_err
    if isinstance(expr, SubExpr):
        l_val, l_err = _eval_expr(expr.left, normalization)
        r_val, r_err = _eval_expr(expr.right, normalization)
        return l_val - r_val, l_err + r_err
    raise TypeError(f"Unsupported AST expression: {type(expr)!r}")


def _context_evidence_uuids(
    candidate: RawCandidate,
    key: ContextKey,
    explicit: Mapping[ContextKey, tuple[UUID, ...]] | None,
) -> tuple[UUID, ...]:
    if explicit and explicit.get(key):
        return tuple(dict.fromkeys(explicit[key]))
    refs = candidate.context_evidence.get(key)
    if not refs:
        return ()
    digest_seed = json.dumps(
        {
            "document_version_id": str(candidate.document_version_id),
            "context_key": key,
            "cells": [ref.model_dump(mode="json") for ref in refs],
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return (uuid5(NAMESPACE_URL, f"quant-doc2db:context-evidence:{digest_seed}"),)


class RuleEvaluator:
    """Evaluates compiled balance-sheet rules without coercing missing values to zero."""

    @classmethod
    def evaluate(
        cls,
        candidate: RawCandidate,
        normalization: NormalizationResult,
        ruleset: CompiledRuleSet,
        *,
        context_evidence_ids: Mapping[ContextKey, tuple[UUID, ...]] | None = None,
    ) -> tuple[RuleResult, ...]:
        if (
            normalization.candidate_version_id != candidate.candidate_version_id
            or normalization.document_version_id != candidate.document_version_id
        ):
            raise ValueError("candidate and normalization bindings differ")

        scope_conditions = tuple(
            ContextCondition(context_key=k, equals=v) for k, v in ruleset.support_scope.items()
        )
        results: list[RuleResult] = []
        for rule in ruleset.rules:
            results.append(
                cls._evaluate_rule(
                    rule,
                    scope_conditions=scope_conditions,
                    candidate=candidate,
                    normalization=normalization,
                    ruleset=ruleset,
                    context_evidence_ids=context_evidence_ids,
                )
            )
        return tuple(results)

    @classmethod
    def _check_conditions(
        cls,
        conditions: tuple[ContextCondition, ...],
        *,
        candidate: RawCandidate,
        context_evidence_ids: Mapping[ContextKey, tuple[UUID, ...]] | None,
        false_reason: str,
        unknown_reason: str,
    ) -> tuple[str, str, tuple[UUID, ...]]:
        ctx_dump = candidate.context.model_dump(mode="json")
        has_unknown = False
        for cond in conditions:
            key = cond.context_key
            actual = ctx_dump.get(key)
            ctx_key = key  # validated by compiler against context_schema
            ev_ids = _context_evidence_uuids(
                candidate,
                ctx_key,  # type: ignore[arg-type]
                context_evidence_ids,
            )
            if actual is None or not ev_ids:
                has_unknown = True
                continue
            if str(actual) != cond.equals:
                return "NOT_APPLICABLE", false_reason, ev_ids
        if has_unknown:
            return "UNKNOWN", unknown_reason, ()
        return "APPLICABLE", "APPLICABLE", ()

    @classmethod
    def _evaluate_rule(
        cls,
        rule: CompiledRule,
        *,
        scope_conditions: tuple[ContextCondition, ...],
        candidate: RawCandidate,
        normalization: NormalizationResult,
        ruleset: CompiledRuleSet,
        context_evidence_ids: Mapping[ContextKey, tuple[UUID, ...]] | None,
    ) -> RuleResult:
        # 1. Support scope first (DESIGN §7.2 / rules/balance_sheet.yaml:103).
        scope_state, scope_reason, scope_ev = cls._check_conditions(
            scope_conditions,
            candidate=candidate,
            context_evidence_ids=context_evidence_ids,
            false_reason="OUT_OF_SUPPORT_SCOPE",
            unknown_reason="SUPPORT_SCOPE_UNKNOWN",
        )
        if scope_state in {"NOT_APPLICABLE", "UNKNOWN"}:
            return RuleResult(
                schema_version="rule_result.v1",
                candidate_version_id=candidate.candidate_version_id,
                candidate_sha256=normalization.candidate_sha256,
                document_version_id=candidate.document_version_id,
                rule_version=ruleset.rule_version,
                rid=rule.rid,
                state=scope_state,  # type: ignore[arg-type]
                dependency_field_ids=rule.dependency_field_ids,
                evidence_ids=scope_ev,
                reason_code=scope_reason,
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspects=(),
            )

        # 2. Rule-specific applicability conditions.
        app_state, app_reason, app_ev = cls._check_conditions(
            rule.applies_when,
            candidate=candidate,
            context_evidence_ids=context_evidence_ids,
            false_reason="APPLICABILITY_PROVEN_FALSE",
            unknown_reason="APPLICABILITY_UNKNOWN",
        )
        if app_state in {"NOT_APPLICABLE", "UNKNOWN"}:
            return RuleResult(
                schema_version="rule_result.v1",
                candidate_version_id=candidate.candidate_version_id,
                candidate_sha256=normalization.candidate_sha256,
                document_version_id=candidate.document_version_id,
                rule_version=ruleset.rule_version,
                rid=rule.rid,
                state=app_state,  # type: ignore[arg-type]
                dependency_field_ids=rule.dependency_field_ids,
                evidence_ids=app_ev,
                reason_code=app_reason,
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspects=(),
            )

        # 3. Check that all dependency fields are observed with full precision & evidence.
        unresolved_deps = tuple(
            fid
            for fid in rule.dependency_field_ids
            if normalization.fields[fid].value_status != "observed"
            or normalization.fields[fid].normalized_value is None
            or normalization.fields[fid].rounding_error_bound is None
            or normalization.fields[fid].evidence is None
        )
        if unresolved_deps:
            known_ev = tuple(
                dict.fromkeys(
                    ev.evidence_id
                    for fid in rule.dependency_field_ids
                    if (ev := normalization.fields[fid].evidence) is not None
                )
            )
            return RuleResult(
                schema_version="rule_result.v1",
                candidate_version_id=candidate.candidate_version_id,
                candidate_sha256=normalization.candidate_sha256,
                document_version_id=candidate.document_version_id,
                rule_version=ruleset.rule_version,
                rid=rule.rid,
                state="UNKNOWN",
                dependency_field_ids=rule.dependency_field_ids,
                evidence_ids=known_ev,
                reason_code="DEPENDENCY_NOT_OBSERVED",
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspects=unresolved_deps,
            )

        # 4. Exact Decimal AST evaluation and tolerance comparison.
        with localcontext(ARITHMETIC_CONTEXT):
            lhs_val, lhs_err = _eval_expr(rule.lhs, normalization)
            rhs_val, rhs_err = _eval_expr(rule.rhs, normalization)
            if rule.op == "eq":
                residual = abs(lhs_val - rhs_val)
                allowed_raw = (
                    lhs_err + rhs_err
                    if rule.tolerance_mode == "sum_rounding_error_bounds"
                    else Decimal("0")
                )
                allowed_error = _trim_integral_zeros(allowed_raw)
                passed = residual <= allowed_error
            else:
                residual = lhs_val - rhs_val
                allowed_error = Decimal("0")
                passed = lhs_val >= rhs_val

        dep_ev_ids = tuple(
            dict.fromkeys(
                normalization.fields[fid].evidence.evidence_id  # type: ignore[union-attr]
                for fid in rule.dependency_field_ids
            )
        )
        return RuleResult(
            schema_version="rule_result.v1",
            candidate_version_id=candidate.candidate_version_id,
            candidate_sha256=normalization.candidate_sha256,
            document_version_id=candidate.document_version_id,
            rule_version=ruleset.rule_version,
            rid=rule.rid,
            state="PASS" if passed else "FAIL",
            dependency_field_ids=rule.dependency_field_ids,
            evidence_ids=dep_ev_ids,
            reason_code="RULE_PASSED" if passed else "HARD_RULE_FAILED",
            lhs_value=lhs_val,
            rhs_value=rhs_val,
            residual=residual,
            allowed_error=allowed_error,
            suspects=() if passed else rule.suspects,
        )
