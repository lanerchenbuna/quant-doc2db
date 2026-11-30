"""Whitelist v3 rule compiler and deterministic verifier for anchored & unstructured bundles."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Literal, cast

from quant_doc2db.application.contracts import contract_canonical_bytes
from quant_doc2db.contracts.common import CheckState
from quant_doc2db.contracts.evidence import CellRef
from quant_doc2db.contracts.generalized import (
    AnchorFact,
    DimensionalFactBundle,
    DimensionalObservation,
    GeneralizedRuleCheck,
    GeneralizedVerificationReport,
    GroundingCheck,
    NormalizedItemRecord,
    SemanticRole,
    StructuredAnchorSet,
    TextSpanRef,
)
from quant_doc2db.contracts.ir import DocumentIR
from quant_doc2db.extraction.grounding import linked_deduction_note, numeric_token_in_text
from quant_doc2db.validation.compiler import (
    ARITHMETIC_CONTEXT,
    DECIMAL_CONSTANT_PATTERN,
    SAFE_IDENTIFIER,
    NormalizationSpec,
    RoundingMode,
    RuleCompileError,
    _parse_strict_yaml_node,
)
from quant_doc2db.validation.evidence import _is_whole_page_bbox

SegmentRuleKind = Literal[
    "role_nonpositive",
    "gross_ge_anchor",
    "sum_roles_eq_anchor",
    "sum_roles_eq_anchor_optional",
]
VALID_ROLES: frozenset[str] = frozenset(
    {
        "operating_segment",
        "inter_segment_elimination",
        "corporate_unallocated",
        "consolidated_total",
        "line_item",
    }
)


@dataclass(frozen=True)
class CompiledSegmentRule:
    rid: str
    kind: SegmentRuleKind
    metric_id: str
    description: str
    role: SemanticRole | None = None
    roles: tuple[SemanticRole, ...] = ()
    gross_roles: tuple[SemanticRole, ...] = ()
    elimination_role: SemanticRole | None = None
    anchor_metric_id: str | None = None
    fail_reason_code: str = "RULE_CHECK_FAILED"
    exceeds_reason_code: str = "SUM_EXCEEDS_ANCHOR"
    below_reason_code: str = "SUM_BELOW_ANCHOR"


@dataclass(frozen=True)
class CompiledSegmentRuleSet:
    dsl_version: Literal[3]
    ruleset_id: str
    rule_version: str
    ruleset_sha256: str
    supported_domains: frozenset[str]
    supported_currencies: frozenset[str]
    normalization: NormalizationSpec
    documented_deduction_markers: tuple[str, ...]
    rules: tuple[CompiledSegmentRule, ...]


def _compact_lower(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).lower()


def _trim_decimal(val: Decimal) -> Decimal:
    if val == val.to_integral_value():
        return val.quantize(Decimal("1"))
    return Decimal(format(val, "f").rstrip("0"))


class SegmentRuleCompiler:
    """Compiles whitelist v3 YAML rulesets without eval/exec."""

    @classmethod
    def compile_file(cls, path: Path) -> CompiledSegmentRuleSet:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise RuleCompileError("RULES_FILE_UNREADABLE") from exc
        return cls.compile_bytes(raw)

    @classmethod
    def compile_bytes(cls, raw: bytes) -> CompiledSegmentRuleSet:
        doc = _parse_strict_yaml_node(raw)
        if doc.get("version") != 3:
            raise RuleCompileError("UNSUPPORTED_DSL_VERSION", node_path="$.version")
        ruleset_id = doc.get("ruleset_id")
        rule_version = doc.get("rule_version")
        if not isinstance(ruleset_id, str) or not ruleset_id.strip():
            raise RuleCompileError("INVALID_RULESET_ID", node_path="$.ruleset_id")
        if not isinstance(rule_version, str) or not rule_version.strip():
            raise RuleCompileError("INVALID_RULE_VERSION", node_path="$.rule_version")

        meta = doc.get("meta")
        if not isinstance(meta, dict):
            raise RuleCompileError("META_REQUIRED", node_path="$.meta")
        domains = meta.get("supported_domains")
        currencies = meta.get("supported_currencies")
        if (
            not isinstance(domains, list)
            or not domains
            or not all(isinstance(d, str) for d in domains)
        ):
            raise RuleCompileError(
                "INVALID_SUPPORTED_DOMAINS", node_path="$.meta.supported_domains"
            )
        if (
            not isinstance(currencies, list)
            or not currencies
            or not all(isinstance(c, str) and re.fullmatch(r"^[A-Z]{3}$", c) for c in currencies)
        ):
            raise RuleCompileError(
                "INVALID_SUPPORTED_CURRENCIES", node_path="$.meta.supported_currencies"
            )

        norm_node = doc.get("normalization")
        if not isinstance(norm_node, dict):
            raise RuleCompileError("NORMALIZATION_REQUIRED", node_path="$.normalization")
        raw_scales = norm_node.get("unit_scale")
        if not isinstance(raw_scales, dict) or not raw_scales:
            raise RuleCompileError("UNIT_SCALE_REQUIRED", node_path="$.normalization.unit_scale")
        unit_scale: dict[str, Decimal] = {}
        for unit_name, scale_str in raw_scales.items():
            if not isinstance(scale_str, str) or not DECIMAL_CONSTANT_PATTERN.fullmatch(scale_str):
                raise RuleCompileError(
                    "INVALID_UNIT_SCALE", node_path=f"$.normalization.unit_scale.{unit_name}"
                )
            dec = Decimal(scale_str)
            if dec <= 0:
                raise RuleCompileError(
                    "NON_POSITIVE_UNIT_SCALE", node_path=f"$.normalization.unit_scale.{unit_name}"
                )
            unit_scale[unit_name] = dec

        neg_pat_str = norm_node.get("negative_parentheses_pattern")
        num_pat_str = norm_node.get("numeric_pattern")
        if not isinstance(neg_pat_str, str) or not isinstance(num_pat_str, str):
            raise RuleCompileError("INVALID_NUMERIC_REGEX", node_path="$.normalization")
        try:
            neg_pat = re.compile(neg_pat_str)
            num_pat = re.compile(num_pat_str)
        except re.error as exc:
            raise RuleCompileError("INVALID_NUMERIC_REGEX", node_path="$.normalization") from exc

        null_markers = norm_node.get("null_markers")
        minus_chars = norm_node.get("minus_characters_to_ascii")
        deduction_markers = norm_node.get("documented_deduction_markers")
        if (
            not isinstance(null_markers, list)
            or not all(isinstance(m, str) for m in null_markers)
            or not isinstance(minus_chars, list)
            or not all(isinstance(m, str) for m in minus_chars)
            or not isinstance(deduction_markers, list)
            or not deduction_markers
            or not all(isinstance(m, str) and m.strip() for m in deduction_markers)
        ):
            raise RuleCompileError("INVALID_NORMALIZATION_MARKERS", node_path="$.normalization")

        spec = NormalizationSpec(
            unit_scale=unit_scale,
            negative_parentheses_pattern=neg_pat,
            numeric_pattern=num_pat,
            null_markers=frozenset(null_markers),
            minus_characters_to_ascii=tuple(minus_chars),
            maximum_display_decimals=int(norm_node.get("maximum_display_decimals", "12")),
            maximum_precision=int(norm_node.get("maximum_precision", "38")),
            arithmetic_context_precision=int(norm_node.get("arithmetic_context_precision", "68")),
            rounding_modes=("nearest", "truncated", "unspecified", "exact"),
        )

        rules_raw = doc.get("rules")
        if not isinstance(rules_raw, list) or not rules_raw:
            raise RuleCompileError("RULES_LIST_REQUIRED", node_path="$.rules")

        seen_rids: set[str] = set()
        compiled_rules: list[CompiledSegmentRule] = []
        for idx, r_node in enumerate(rules_raw):
            r_path = f"$.rules[{idx}]"
            if not isinstance(r_node, dict):
                raise RuleCompileError("RULE_MAPPING_REQUIRED", node_path=r_path)
            rid = r_node.get("rid")
            if not isinstance(rid, str) or not SAFE_IDENTIFIER.fullmatch(rid):
                raise RuleCompileError("INVALID_RULE_ID", node_path=f"{r_path}.rid")
            if rid in seen_rids:
                raise RuleCompileError("DUPLICATE_RULE_ID", rule_id=rid, node_path=f"{r_path}.rid")
            seen_rids.add(rid)

            kind = r_node.get("kind")
            metric_id = r_node.get("metric_id")
            desc = r_node.get("desc", "")
            if not isinstance(metric_id, str) or not SAFE_IDENTIFIER.fullmatch(metric_id):
                raise RuleCompileError(
                    "INVALID_METRIC_ID", rule_id=rid, node_path=f"{r_path}.metric_id"
                )
            if not isinstance(desc, str):
                raise RuleCompileError("INVALID_RULE_DESC", rule_id=rid, node_path=f"{r_path}.desc")

            if kind == "role_nonpositive":
                role = r_node.get("role")
                if not isinstance(role, str) or role not in VALID_ROLES:
                    raise RuleCompileError("INVALID_ROLE", rule_id=rid, node_path=f"{r_path}.role")
                compiled_rules.append(
                    CompiledSegmentRule(
                        rid=rid,
                        kind="role_nonpositive",
                        metric_id=metric_id,
                        description=desc,
                        role=cast(SemanticRole, role),
                        fail_reason_code=str(
                            r_node.get("fail_reason_code", "ROLE_NONPOSITIVE_FAILED")
                        ),
                    )
                )
            elif kind == "gross_ge_anchor":
                gross_roles = r_node.get("gross_roles")
                elim_role = r_node.get("elimination_role")
                anchor_metric = r_node.get("anchor_metric_id")
                if (
                    not isinstance(gross_roles, list)
                    or not gross_roles
                    or not all(isinstance(gr, str) and gr in VALID_ROLES for gr in gross_roles)
                    or not isinstance(elim_role, str)
                    or elim_role not in VALID_ROLES
                    or not isinstance(anchor_metric, str)
                    or not SAFE_IDENTIFIER.fullmatch(anchor_metric)
                ):
                    raise RuleCompileError("INVALID_GROSS_RULE", rule_id=rid, node_path=r_path)
                compiled_rules.append(
                    CompiledSegmentRule(
                        rid=rid,
                        kind="gross_ge_anchor",
                        metric_id=metric_id,
                        description=desc,
                        gross_roles=tuple(cast(SemanticRole, g) for g in gross_roles),
                        elimination_role=cast(SemanticRole, elim_role),
                        anchor_metric_id=anchor_metric,
                        fail_reason_code=str(r_node.get("fail_reason_code", "GROSS_BELOW_ANCHOR")),
                    )
                )
            elif kind in {"sum_roles_eq_anchor", "sum_roles_eq_anchor_optional"}:
                roles = r_node.get("roles")
                anchor_metric = r_node.get("anchor_metric_id")
                if (
                    not isinstance(roles, list)
                    or not roles
                    or not all(isinstance(rl, str) and rl in VALID_ROLES for rl in roles)
                    or not isinstance(anchor_metric, str)
                    or not SAFE_IDENTIFIER.fullmatch(anchor_metric)
                ):
                    raise RuleCompileError("INVALID_SUM_ANCHOR_RULE", rule_id=rid, node_path=r_path)
                compiled_rules.append(
                    CompiledSegmentRule(
                        rid=rid,
                        kind=cast(SegmentRuleKind, kind),
                        metric_id=metric_id,
                        description=desc,
                        roles=tuple(cast(SemanticRole, rl) for rl in roles),
                        anchor_metric_id=anchor_metric,
                        exceeds_reason_code=str(
                            r_node.get("exceeds_reason_code", "SUM_EXCEEDS_ANCHOR")
                        ),
                        below_reason_code=str(r_node.get("below_reason_code", "SUM_BELOW_ANCHOR")),
                    )
                )
            else:
                raise RuleCompileError("UNSUPPORTED_RULE_KIND", rule_id=rid, node_path=r_path)

        return CompiledSegmentRuleSet(
            dsl_version=3,
            ruleset_id=ruleset_id,
            rule_version=rule_version,
            ruleset_sha256=hashlib.sha256(raw).hexdigest(),
            supported_domains=frozenset(domains),
            supported_currencies=frozenset(currencies),
            normalization=spec,
            documented_deduction_markers=tuple(deduction_markers),
            rules=tuple(compiled_rules),
        )


class GeneralizedVerifier:
    """Verifies grounding, sign conventions, and structured-anchor reconciliations."""

    def __init__(self, ruleset: CompiledSegmentRuleSet) -> None:
        self.ruleset = ruleset
        self._deduction_markers = tuple(
            _compact_lower(m) for m in ruleset.documented_deduction_markers
        )

    def _has_deduction_marker(self, obs: DimensionalObservation) -> bool:
        if len(obs.sign_evidence) == 2:
            row, note = obs.sign_evidence
            if (
                row in obs.span_evidence
                and (row.physical_page, row.section_id) == (note.physical_page, note.section_id)
                and row.char_end <= note.char_start
                and row.verbatim_quote.split("|")[0].strip() == obs.member_label
                and linked_deduction_note(obs.member_label, note.verbatim_quote)
            ):
                return True
        texts = [obs.member_label]
        texts.extend(s.verbatim_quote for s in obs.sign_evidence)
        texts.extend(s.verbatim_quote for s in obs.span_evidence)
        texts.extend(c.raw_text for c in obs.cell_evidence)
        combined = " ".join(_compact_lower(t) for t in texts)
        return any(marker in combined for marker in self._deduction_markers)

    @staticmethod
    def _has_single_segment_exemption(
        bundle: DimensionalFactBundle,
        scoped: list[NormalizedItemRecord],
    ) -> bool:
        exemption_markers = (
            "仅有一个经营分部",
            "无需按经营分部",
            "无需披露分部",
            "不设经营分部",
            "未划分经营分部",
            "singleoperatingsegment",
            "singlereportablesegment",
            "onereportablesegment",
            "oneoperatingsegment",
        )
        obs_by_id = {o.item_id: o for o in bundle.observations}
        for rec in scoped:
            obs = obs_by_id.get(rec.item_id)
            if obs is None or (not obs.span_evidence and not obs.cell_evidence):
                return False
            texts = [s.verbatim_quote for s in obs.span_evidence] + [
                c.raw_text for c in obs.cell_evidence
            ]
            compact = _compact_lower(" ".join(texts))
            from quant_doc2db.extraction.pdf_schedule import single_segment

            if single_segment(" ".join(texts)):
                continue
            from quant_doc2db.extraction.single_segment import DECLARATION

            if (
                obs.item_id == "issuer_single_segment"
                and any(
                    s.section_id == "sec_single_segment" and DECLARATION.fullmatch(s.verbatim_quote)
                    for s in obs.span_evidence
                )
                and any(s.section_id == "ixbrl_filing" for s in obs.span_evidence)
            ):
                continue
            if not any(mk in compact for mk in exemption_markers):
                return False
        return True

    @staticmethod
    def _verify_span_list(
        spans: tuple[TextSpanRef, ...],
        section_texts: Mapping[tuple[int, str], str] | None,
    ) -> tuple[CheckState, str]:
        if section_texts is None:
            return "UNKNOWN", "TEXT_SPAN_SOURCE_REQUIRED"
        for span in spans:
            if span.bbox is not None and _is_whole_page_bbox(span.bbox):
                return "FAIL", "WHOLE_PAGE_BBOX_FORBIDDEN"
            key = (span.physical_page, span.section_id)
            if key not in section_texts:
                return "FAIL", "TEXT_SECTION_NOT_FOUND"
            page_text = section_texts[key]
            if span.char_end > len(page_text):
                return "FAIL", "TEXT_SPAN_OUT_OF_BOUNDS"
            if page_text[span.char_start : span.char_end] != span.verbatim_quote:
                return "FAIL", "TEXT_SPAN_QUOTE_MISMATCH"
        return "PASS", "TEXT_SPAN_VERBATIM_VERIFIED"

    @staticmethod
    def _verify_cell_list(
        cells: tuple[CellRef, ...],
        ir: DocumentIR | None,
    ) -> tuple[CheckState, str]:
        for cell in cells:
            if _is_whole_page_bbox(cell.bbox):
                return "FAIL", "WHOLE_PAGE_BBOX_FORBIDDEN"
        if ir is None:
            return "UNKNOWN", "CELL_IR_REQUIRED"
        idx = ir.cell_index()
        for cell in cells:
            resolved = idx.get((cell.physical_page, cell.table_id, cell.cell_id))
            if resolved is None:
                return "FAIL", "CELL_REF_NOT_IN_IR"
            if resolved.raw_text != cell.raw_text or resolved.bbox != cell.bbox:
                return "FAIL", "CELL_REF_CONTENT_MISMATCH"
        return "PASS", "CELL_IR_VERIFIED"

    @staticmethod
    def _find_consolidated_anchor(
        anchors: StructuredAnchorSet | None,
        *,
        bundle: DimensionalFactBundle,
        anchor_metric_id: str,
    ) -> AnchorFact | None:
        if anchors is None or anchors.currency != bundle.currency:
            return None
        matches = [
            f
            for f in anchors.facts
            if f.metric_id == anchor_metric_id
            and not f.dimensions
            and f.period_kind == bundle.period_kind
            and f.period_start == bundle.period_start
            and f.period_end == bundle.period_end
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _anchor_error_bound(anchor: AnchorFact) -> Decimal:
        if anchor.decimals_hint is None:
            return Decimal("0")
        with localcontext(ARITHMETIC_CONTEXT):
            return _trim_decimal(Decimal(10) ** Decimal(-anchor.decimals_hint))

    def verify(
        self,
        bundle: DimensionalFactBundle,
        *,
        anchors: StructuredAnchorSet | None = None,
        section_texts: Mapping[tuple[int, str], str] | None = None,
        ir: DocumentIR | None = None,
        rounding_mode: RoundingMode = "unspecified",
        rounding_basis: str | None = None,
    ) -> GeneralizedVerificationReport:
        from quant_doc2db.normalization.normalizer import normalize_token

        bundle_sha = hashlib.sha256(contract_canonical_bytes(bundle)).hexdigest()
        anchor_sha = (
            hashlib.sha256(contract_canonical_bytes(anchors)).hexdigest()
            if anchors is not None
            else None
        )

        reasons: list[str] = []
        if bundle.domain_type not in self.ruleset.supported_domains:
            reasons.append("UNSUPPORTED_DOMAIN_TYPE")
        if bundle.currency not in self.ruleset.supported_currencies:
            reasons.append("UNSUPPORTED_CURRENCY")
        if anchors is not None and anchors.document_version_id != bundle.document_version_id:
            reasons.append("ANCHOR_DOCUMENT_VERSION_MISMATCH")

        grounding_checks: list[GroundingCheck] = []
        normalized_items: list[NormalizedItemRecord] = []
        norm_by_id: dict[str, NormalizedItemRecord] = {}

        for obs in bundle.observations:
            g_state: CheckState = "PASS"
            g_reason = "GROUNDING_VERIFIED"
            if obs.cell_evidence:
                c_state, c_reason = self._verify_cell_list(obs.cell_evidence, ir)
                if c_state != "PASS":
                    g_state, g_reason = c_state, c_reason
                    reasons.append(c_reason)
            all_spans = (*obs.span_evidence, *obs.sign_evidence)
            if g_state == "PASS" and all_spans:
                s_state, s_reason = self._verify_span_list(all_spans, section_texts)
                if s_state != "PASS":
                    g_state, g_reason = s_state, s_reason
                    reasons.append(s_reason)
            if g_state == "PASS" and obs.value_status == "observed" and obs.raw_value is not None:
                raw_found_in_cell = any(
                    numeric_token_in_text(obs.raw_value, c.raw_text) for c in obs.cell_evidence
                )
                raw_found_in_span = any(
                    numeric_token_in_text(obs.raw_value, s.verbatim_quote)
                    for s in obs.span_evidence
                )
                if not raw_found_in_cell and not raw_found_in_span:
                    g_state, g_reason = "FAIL", "RAW_VALUE_NOT_IN_BOUND_EVIDENCE"
                    reasons.append("RAW_VALUE_NOT_IN_BOUND_EVIDENCE")

            # Normalize raw token deterministically
            if obs.value_status != "observed":
                grounding_checks.append(
                    GroundingCheck(
                        target_id=obs.item_id,
                        target_kind="observation",
                        state=g_state,
                        reason_code=g_reason,
                    )
                )
                rec = NormalizedItemRecord(
                    item_id=obs.item_id,
                    metric_id=obs.metric_id,
                    semantic_role=obs.semantic_role,
                    member_key=obs.member_key,
                    value_status=obs.value_status,
                    raw_value=None,
                    sign_convention=obs.sign_convention,
                    sign_multiplier=None,
                    normalized_value=None,
                    unit_scale=None,
                    display_decimals=None,
                    quantum=None,
                    rounding_error_bound=None,
                    steps=("non_observed",),
                    missing_reason=obs.missing_reason,
                )
                normalized_items.append(rec)
                norm_by_id[obs.item_id] = rec
                if obs.value_status in {"unreadable", "conflicting"}:
                    reasons.append(f"ITEM_{obs.value_status.upper()}")
                continue

            from quant_doc2db.extraction.units import resolve_unit_phrase

            unit = bundle.raw_unit
            if self.ruleset.rule_version == "3.0.2":
                unit = resolve_unit_phrase(unit, self.ruleset.normalization.unit_scale)
                if unit != bundle.raw_unit and not any(
                    _compact_lower(bundle.raw_unit or "") in _compact_lower(text)
                    for text in (section_texts or {}).values()
                ):
                    g_state, g_reason = "UNKNOWN", "UNIT_PHRASE_NOT_IN_SOURCE"
                    reasons.append(g_reason)
            numeric_token = obs.raw_value
            if self.ruleset.rule_version == "3.0.2" and numeric_token is not None:
                numeric_token = re.sub(r"^\(\s*([\d,]+(?:\.\d+)?)\s*\)$", r"(\1)", numeric_token)
            fn = normalize_token(
                numeric_token,
                unit,
                self.ruleset.normalization,
                rounding_mode=rounding_mode,
                rounding_basis=rounding_basis,
            )
            steps = list(fn.steps)
            sign_mult: Literal[-1, 1] | None = 1
            final_val = fn.normalized_value

            if fn.issue_code is not None or final_val is None:
                issue_code = fn.issue_code or "NORMALIZATION_UNRESOLVED"
                reasons.append(issue_code)
                if issue_code == "NUMERIC_FORMAT_INVALID":
                    g_state, g_reason = "FAIL", issue_code
                elif g_state == "PASS":
                    g_state, g_reason = "UNKNOWN", issue_code
                sign_mult = None
                final_val = None
            elif obs.sign_convention == "ambiguous":
                g_state = "UNKNOWN" if g_state == "PASS" else g_state
                g_reason = "SIGN_CONVENTION_AMBIGUOUS"
                reasons.append("SIGN_CONVENTION_AMBIGUOUS")
                sign_mult = None
                final_val = None
            elif obs.sign_convention == "parentheses_negative":
                if final_val > 0:
                    g_state, g_reason = "FAIL", "PARENTHESES_NEGATIVE_MISMATCH"
                    reasons.append("PARENTHESES_NEGATIVE_MISMATCH")
                    sign_mult = None
                    final_val = None
            elif obs.sign_convention == "elimination_deduction_positive_printed":
                has_ixbrl_neg_attr = any(
                    'sign="-"' in s.verbatim_quote or "sign='-'" in s.verbatim_quote
                    for s in obs.sign_evidence
                )
                role_allowed = obs.semantic_role in {
                    "inter_segment_elimination",
                    "corporate_unallocated",
                } or (obs.metric_id != "revenue" and has_ixbrl_neg_attr)
                if not role_allowed:
                    g_state, g_reason = "FAIL", "DEDUCTION_SIGN_ROLE_MISMATCH"
                    reasons.append("DEDUCTION_SIGN_ROLE_MISMATCH")
                    sign_mult = None
                    final_val = None
                elif final_val < 0:
                    g_state, g_reason = "FAIL", "DOUBLE_NEGATIVE_SIGN_CONVENTION"
                    reasons.append("DOUBLE_NEGATIVE_SIGN_CONVENTION")
                    sign_mult = None
                    final_val = None
                elif not self._has_deduction_marker(obs):
                    g_state, g_reason = "FAIL", "DEDUCTION_MARKER_NOT_IN_EVIDENCE"
                    reasons.append("DEDUCTION_MARKER_NOT_IN_EVIDENCE")
                    sign_mult = None
                    final_val = None
                else:
                    sign_mult = -1
                    with localcontext(ARITHMETIC_CONTEXT):
                        final_val = _trim_decimal(-final_val)
                    steps.append("apply_documented_elimination_sign")

            grounding_checks.append(
                GroundingCheck(
                    target_id=obs.item_id,
                    target_kind="observation",
                    state=g_state,
                    reason_code=g_reason,
                )
            )
            if g_state != "PASS":
                reasons.append(g_reason)

            rec = NormalizedItemRecord(
                item_id=obs.item_id,
                metric_id=obs.metric_id,
                semantic_role=obs.semantic_role,
                member_key=obs.member_key,
                value_status=fn.value_status if final_val is not None else "conflicting",
                raw_value=obs.raw_value if final_val is not None else None,
                sign_convention=obs.sign_convention,
                sign_multiplier=sign_mult,
                normalized_value=final_val,
                unit_scale=fn.unit_scale if final_val is not None else None,
                display_decimals=fn.display_decimals if final_val is not None else None,
                quantum=fn.quantum if final_val is not None else None,
                rounding_error_bound=fn.rounding_error_bound if final_val is not None else None,
                steps=tuple(steps),
                missing_reason=None if final_val is not None else g_reason,
            )
            normalized_items.append(rec)
            norm_by_id[obs.item_id] = rec

        for finding in bundle.semantic_findings:
            f_state, f_reason = self._verify_span_list(finding.grounded_spans, section_texts)
            grounding_checks.append(
                GroundingCheck(
                    target_id=finding.finding_id,
                    target_kind="semantic_finding",
                    state=f_state,
                    reason_code=f_reason,
                )
            )
            if f_state != "PASS":
                reasons.append(f_reason)

        g_states = {c.state for c in grounding_checks}
        if "ANCHOR_DOCUMENT_VERSION_MISMATCH" in reasons or (
            "UNSUPPORTED_DOMAIN_TYPE" in reasons or "UNSUPPORTED_CURRENCY" in reasons
        ):
            grounding_state: CheckState = "FAIL"
        elif "FAIL" in g_states:
            grounding_state = "FAIL"
        elif "UNKNOWN" in g_states:
            grounding_state = "UNKNOWN"
        else:
            grounding_state = "PASS"

        # Evaluate generalized segment & anchor rules
        rule_checks: list[GeneralizedRuleCheck] = []
        for rule in self.ruleset.rules:
            r_check = self._evaluate_rule(rule, bundle, normalized_items, anchors)
            rule_checks.append(r_check)
            if r_check.state in {"FAIL", "UNKNOWN"}:
                reasons.append(r_check.reason_code)

        if ir is not None and ir.parser_name == "segment_ruled_grid":
            from quant_doc2db.extraction.pdf_schedule import coverage_checks

            for check in coverage_checks(bundle, ir):
                rule_checks.append(check)
                if check.state != "PASS":
                    reasons.append(check.reason_code)
            # These native source grids explicitly distinguish all profit concepts.
            # A readable profit cell alone must not bypass the consolidated statement.
            for metric, anchor_metric in (
                ("operating_profit", "consolidated_operating_income"),
                ("net_profit", "consolidated_net_profit"),
                ("profit_before_tax", "consolidated_profit_before_tax"),
            ):
                if not any(c.rid == f"pdf_source_coverage_{metric}" for c in rule_checks):
                    continue
                check = self._evaluate_rule(
                    CompiledSegmentRule(
                        rid=f"pdf_{metric}_reconciles_anchor",
                        kind="sum_roles_eq_anchor",
                        metric_id=metric,
                        description="Typed native PDF profit to consolidated statement",
                        roles=(
                            "operating_segment",
                            "inter_segment_elimination",
                            "corporate_unallocated",
                        ),
                        anchor_metric_id=anchor_metric,
                        exceeds_reason_code="PDF_PROFIT_SUM_EXCEEDS_ANCHOR",
                        below_reason_code="PDF_PROFIT_SUM_BELOW_ANCHOR",
                    ),
                    bundle,
                    normalized_items,
                    anchors,
                )
                rule_checks.append(check)
                if check.state in {"FAIL", "UNKNOWN"}:
                    reasons.append(check.reason_code)

        for iss in bundle.issues:
            if not iss.code.startswith("INFO_"):
                reasons.append(iss.code)

        has_hard_fail = grounding_state == "FAIL" or any(r.state == "FAIL" for r in rule_checks)
        has_unknown = (
            grounding_state == "UNKNOWN"
            or any(r.state == "UNKNOWN" for r in rule_checks)
            or any(not iss.code.startswith("INFO_") for iss in bundle.issues)
        )

        overall_status: Literal["PASS", "NEEDS_REVIEW", "QUARANTINED"]
        if has_hard_fail:
            overall_status = "QUARANTINED"
        elif has_unknown:
            overall_status = "NEEDS_REVIEW"
        else:
            overall_status = "PASS"
            reasons.append("VERIFICATION_PASSED")

        dedup_reasons = tuple(dict.fromkeys(reasons)) or ("VERIFICATION_EVALUATED",)
        report = GeneralizedVerificationReport(
            bundle_version_id=bundle.bundle_version_id,
            bundle_sha256=bundle_sha,
            document_version_id=bundle.document_version_id,
            anchor_set_id=anchors.anchor_set_id if anchors is not None else None,
            anchor_set_sha256=anchor_sha,
            ruleset_id=self.ruleset.ruleset_id,
            rule_version=self.ruleset.rule_version,
            ruleset_sha256=self.ruleset.ruleset_sha256,
            overall_status=overall_status,
            grounding_state=grounding_state,
            normalized_items=tuple(normalized_items),
            grounding_checks=tuple(grounding_checks),
            rule_checks=tuple(rule_checks),
            reason_codes=dedup_reasons,
        )
        return GeneralizedVerificationReport.model_validate_json(report.model_dump_json())

    def _evaluate_rule(
        self,
        rule: CompiledSegmentRule,
        bundle: DimensionalFactBundle,
        items: list[NormalizedItemRecord],
        anchors: StructuredAnchorSet | None,
    ) -> GeneralizedRuleCheck:
        metric_items = [it for it in items if it.metric_id == rule.metric_id]
        if bundle.domain_type != "segment_disclosure" and not metric_items:
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="NOT_APPLICABLE",
                metric_id=rule.metric_id,
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspect_item_ids=(),
                reason_code="NOT_APPLICABLE_DOMAIN",
            )

        if rule.kind == "role_nonpositive":
            assert rule.role is not None
            role_items = [it for it in metric_items if it.semantic_role == rule.role]
            if not role_items:
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="NOT_APPLICABLE",
                    metric_id=rule.metric_id,
                    lhs_value=None,
                    rhs_value=None,
                    residual=None,
                    allowed_error=None,
                    suspect_item_ids=(),
                    reason_code="ROLE_NOT_PRESENT",
                )
            if any(it.normalized_value is None for it in role_items):
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="UNKNOWN",
                    metric_id=rule.metric_id,
                    lhs_value=None,
                    rhs_value=None,
                    residual=None,
                    allowed_error=None,
                    suspect_item_ids=tuple(
                        it.item_id for it in role_items if it.normalized_value is None
                    ),
                    reason_code="ELIMINATION_VALUE_UNRESOLVED",
                )
            offenders = [
                it
                for it in role_items
                if it.normalized_value is not None and it.normalized_value > 0
            ]
            if offenders:
                worst = max(offenders, key=lambda x: x.normalized_value or Decimal("0"))
                assert worst.normalized_value is not None
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="FAIL",
                    metric_id=rule.metric_id,
                    lhs_value=worst.normalized_value,
                    rhs_value=Decimal("0"),
                    residual=worst.normalized_value,
                    allowed_error=Decimal("0"),
                    suspect_item_ids=tuple(it.item_id for it in offenders),
                    reason_code=rule.fail_reason_code,
                )
            total_elim = sum(
                (it.normalized_value for it in role_items if it.normalized_value is not None),
                Decimal("0"),
            )
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="PASS",
                metric_id=rule.metric_id,
                lhs_value=_trim_decimal(total_elim),
                rhs_value=Decimal("0"),
                residual=_trim_decimal(total_elim),
                allowed_error=Decimal("0"),
                suspect_item_ids=(),
                reason_code="ELIMINATION_SIGN_NONPOSITIVE_OK",
            )

        if rule.kind == "gross_ge_anchor":
            assert rule.elimination_role is not None and rule.anchor_metric_id is not None
            elim_items = [it for it in metric_items if it.semantic_role == rule.elimination_role]
            gross_items = [it for it in metric_items if it.semantic_role in rule.gross_roles]
            anchor = self._find_consolidated_anchor(
                anchors, bundle=bundle, anchor_metric_id=rule.anchor_metric_id
            )
            if not elim_items or not gross_items or anchor is None:
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="NOT_APPLICABLE",
                    metric_id=rule.metric_id,
                    lhs_value=None,
                    rhs_value=None,
                    residual=None,
                    allowed_error=None,
                    suspect_item_ids=(),
                    reason_code="GROSS_CHECK_NOT_APPLICABLE",
                )
            if any(it.normalized_value is None for it in (*elim_items, *gross_items)):
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="UNKNOWN",
                    metric_id=rule.metric_id,
                    lhs_value=None,
                    rhs_value=None,
                    residual=None,
                    allowed_error=None,
                    suspect_item_ids=tuple(
                        it.item_id
                        for it in (*elim_items, *gross_items)
                        if it.normalized_value is None
                    ),
                    reason_code="GROSS_INPUT_UNRESOLVED",
                )
            with localcontext(ARITHMETIC_CONTEXT):
                gross_val = _trim_decimal(
                    sum(
                        (
                            it.normalized_value
                            for it in gross_items
                            if it.normalized_value is not None
                        ),
                        Decimal("0"),
                    )
                )
                allowed_err = _trim_decimal(
                    sum(
                        (
                            it.rounding_error_bound
                            for it in gross_items
                            if it.rounding_error_bound is not None
                        ),
                        Decimal("0"),
                    )
                    + self._anchor_error_bound(anchor)
                )
                rhs_val = _trim_decimal(anchor.normalized_value)
                residual = _trim_decimal(gross_val - rhs_val)
            if gross_val + allowed_err < rhs_val:
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="FAIL",
                    metric_id=rule.metric_id,
                    lhs_value=gross_val,
                    rhs_value=rhs_val,
                    residual=residual,
                    allowed_error=allowed_err,
                    suspect_item_ids=tuple(it.item_id for it in gross_items),
                    reason_code=rule.fail_reason_code,
                )
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="PASS",
                metric_id=rule.metric_id,
                lhs_value=gross_val,
                rhs_value=rhs_val,
                residual=residual,
                allowed_error=allowed_err,
                suspect_item_ids=(),
                reason_code="GROSS_GE_CONSOLIDATED_OK",
            )

        # sum_roles_eq_anchor / sum_roles_eq_anchor_optional
        assert rule.anchor_metric_id is not None
        scoped = [it for it in metric_items if it.semantic_role in rule.roles]
        anchor = self._find_consolidated_anchor(
            anchors, bundle=bundle, anchor_metric_id=rule.anchor_metric_id
        )
        if not scoped:
            if rule.kind == "sum_roles_eq_anchor" and bundle.domain_type == "segment_disclosure":
                # BS010: Empty required segment revenue without grounded single-segment exemption
                # MUST return UNKNOWN (-> NEEDS_REVIEW), NEVER silently auto-pass!
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="UNKNOWN",
                    metric_id=rule.metric_id,
                    lhs_value=None,
                    rhs_value=None,
                    residual=None,
                    allowed_error=None,
                    suspect_item_ids=(),
                    reason_code="REQUIRED_SEGMENT_METRIC_MISSING",
                )
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="NOT_APPLICABLE",
                metric_id=rule.metric_id,
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspect_item_ids=(),
                reason_code="METRIC_NOT_PRESENT",
            )
        if all(it.value_status == "not_applicable" for it in scoped):
            if self._has_single_segment_exemption(bundle, scoped):
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="NOT_APPLICABLE",
                    metric_id=rule.metric_id,
                    lhs_value=None,
                    rhs_value=None,
                    residual=None,
                    allowed_error=None,
                    suspect_item_ids=(),
                    reason_code="SINGLE_OPERATING_SEGMENT_EXEMPT",
                )
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="UNKNOWN",
                metric_id=rule.metric_id,
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspect_item_ids=tuple(it.item_id for it in scoped),
                reason_code="UNVERIFIED_NON_APPLICABILITY_CLAIM",
            )
        if anchor is None:
            if rule.kind == "sum_roles_eq_anchor_optional":
                return GeneralizedRuleCheck(
                    rid=rule.rid,
                    state="NOT_APPLICABLE",
                    metric_id=rule.metric_id,
                    lhs_value=None,
                    rhs_value=None,
                    residual=None,
                    allowed_error=None,
                    suspect_item_ids=(),
                    reason_code="OPTIONAL_ANCHOR_ABSENT",
                )
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="UNKNOWN",
                metric_id=rule.metric_id,
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspect_item_ids=(),
                reason_code="ANCHOR_FACT_MISSING",
            )
        if any(it.normalized_value is None or it.rounding_error_bound is None for it in scoped):
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="UNKNOWN",
                metric_id=rule.metric_id,
                lhs_value=None,
                rhs_value=None,
                residual=None,
                allowed_error=None,
                suspect_item_ids=tuple(it.item_id for it in scoped if it.normalized_value is None),
                reason_code="DEPENDENT_ITEM_UNRESOLVED",
            )

        with localcontext(ARITHMETIC_CONTEXT):
            lhs_val = _trim_decimal(
                sum(
                    (it.normalized_value for it in scoped if it.normalized_value is not None),
                    Decimal("0"),
                )
            )
            rhs_val = _trim_decimal(anchor.normalized_value)
            residual = _trim_decimal(lhs_val - rhs_val)
            allowed_err = _trim_decimal(
                sum(
                    (
                        it.rounding_error_bound
                        for it in scoped
                        if it.rounding_error_bound is not None
                    ),
                    Decimal("0"),
                )
                + self._anchor_error_bound(anchor)
            )

        if abs(residual) <= allowed_err:
            return GeneralizedRuleCheck(
                rid=rule.rid,
                state="PASS",
                metric_id=rule.metric_id,
                lhs_value=lhs_val,
                rhs_value=rhs_val,
                residual=residual,
                allowed_error=allowed_err,
                suspect_item_ids=(),
                reason_code="ANCHOR_RECONCILIATION_PASSED",
            )

        # Prioritize elimination items in suspects when net sum exceeds consolidated revenue!
        elim_ids = [it.item_id for it in scoped if it.semantic_role == "inter_segment_elimination"]
        other_ids = [it.item_id for it in scoped if it.semantic_role != "inter_segment_elimination"]
        ordered_suspects = (
            tuple(elim_ids + other_ids) if residual > 0 else tuple(other_ids + elim_ids)
        )
        return GeneralizedRuleCheck(
            rid=rule.rid,
            state="FAIL",
            metric_id=rule.metric_id,
            lhs_value=lhs_val,
            rhs_value=rhs_val,
            residual=residual,
            allowed_error=allowed_err,
            suspect_item_ids=ordered_suspects,
            reason_code=rule.exceeds_reason_code if residual > 0 else rule.below_reason_code,
        )
