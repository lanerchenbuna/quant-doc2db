"""Whitelist YAML rule DSL compiler; never uses eval/exec or config loader shortcuts."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, Overflow, localcontext
from pathlib import Path
from typing import Any, Literal, cast

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode
from yaml.tokens import AliasToken, AnchorToken, TagToken

from quant_doc2db.contracts.common import FIELD_IDS, RULE_IDS, FieldId, RuleId, ValueStatus
from quant_doc2db.contracts.errors import ConfigError

MAX_YAML_BYTES = 131072
MAX_AST_DEPTH = 8
MAX_AST_NODES = 128
SAFE_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
DECIMAL_CONSTANT_PATTERN = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
RoundingMode = Literal["nearest", "truncated", "unspecified", "exact"]
Comparator = Literal["eq", "ge"]
ToleranceMode = Literal["sum_rounding_error_bounds", "exact"]

ARITHMETIC_CONTEXT = Context(
    prec=68,
    traps=[Inexact, InvalidOperation, Overflow],
)


class RuleCompileError(ConfigError):
    """Startup configuration error with safe structural rule/node path metadata."""

    def __init__(
        self,
        reason_code: str,
        *,
        rule_id: str | None = None,
        node_path: str = "$",
    ) -> None:
        super().__init__(reason_code)
        object.__setattr__(self.report, "stage", "rules")
        self.rule_id = rule_id if rule_id and SAFE_IDENTIFIER.fullmatch(rule_id) else None
        self.node_path = node_path

    def public_dict(self) -> dict[str, Any]:
        payload = self.report.model_dump(mode="json")
        payload["rule_id"] = self.rule_id
        payload["node_path"] = self.node_path
        return payload


@dataclass(frozen=True)
class FieldExpr:
    field_id: FieldId


@dataclass(frozen=True)
class DecimalExpr:
    value: Decimal


@dataclass(frozen=True)
class SumExpr:
    items: tuple[Expr, ...]


@dataclass(frozen=True)
class SubExpr:
    left: Expr
    right: Expr


Expr = FieldExpr | DecimalExpr | SumExpr | SubExpr


@dataclass(frozen=True)
class ContextCondition:
    context_key: str
    equals: str


@dataclass(frozen=True)
class CompiledRule:
    rid: RuleId
    level: Literal["hard"]
    description: str
    applies_when: tuple[ContextCondition, ...]
    lhs: Expr
    op: Comparator
    rhs: Expr
    tolerance_mode: ToleranceMode
    dependency_field_ids: tuple[FieldId, ...]
    suspects: tuple[FieldId, ...]
    ast_node_count: int
    max_depth: int


@dataclass(frozen=True)
class NormalizationSpec:
    unit_scale: dict[str, Decimal]
    negative_parentheses_pattern: re.Pattern[str]
    numeric_pattern: re.Pattern[str]
    null_markers: frozenset[str]
    minus_characters_to_ascii: tuple[str, ...]
    maximum_display_decimals: int
    maximum_precision: int
    arithmetic_context_precision: int
    rounding_modes: tuple[RoundingMode, ...]


@dataclass(frozen=True)
class CompiledRuleSet:
    dsl_version: int
    ruleset_id: str
    rule_version: str
    ruleset_sha256: str
    support_scope: dict[str, str]
    context_enums: dict[str, frozenset[str] | None]
    field_labels: dict[FieldId, tuple[str, ...]]
    required_fields: frozenset[FieldId]
    normalization: NormalizationSpec
    rules: tuple[CompiledRule, ...]


def _parse_strict_yaml_node(raw: bytes) -> dict[str, Any]:
    if not raw:
        raise RuleCompileError("YAML_EMPTY")
    if len(raw) > MAX_YAML_BYTES:
        raise RuleCompileError("MAX_YAML_BYTES_EXCEEDED")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuleCompileError("YAML_INVALID_UTF8") from exc
    try:
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            if isinstance(token, (AliasToken, AnchorToken, TagToken)):
                raise RuleCompileError("YAML_ALIAS_ANCHOR_OR_TAG_FORBIDDEN")
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except RuleCompileError:
        raise
    except (yaml.YAMLError, RecursionError) as exc:
        raise RuleCompileError("YAML_SYNTAX_INVALID") from exc
    if root is None or not isinstance(root, MappingNode):
        raise RuleCompileError("YAML_ROOT_MAPPING_REQUIRED")
    loader = yaml.SafeLoader(text)
    result = _construct_node(loader, root, "$")
    if not isinstance(result, dict):
        raise RuleCompileError("YAML_ROOT_MAPPING_REQUIRED")
    return result


def _construct_node(loader: yaml.SafeLoader, node: Node, path: str) -> Any:
    if isinstance(node, ScalarNode):
        return (
            loader.construct_scalar(node)
            if node.tag == "tag:yaml.org,2002:str"
            else (loader.construct_object(node, deep=False))
        )
    if isinstance(node, SequenceNode):
        return [
            _construct_node(loader, child, f"{path}[{idx}]") for idx, child in enumerate(node.value)
        ]
    if isinstance(node, MappingNode):
        mapping: dict[str, Any] = {}
        for key_node, val_node in node.value:
            key = _construct_node(loader, key_node, f"{path}.<key>")
            if not isinstance(key, str) or not key.strip():
                raise RuleCompileError("MAPPING_KEY_MUST_BE_STRING", node_path=path)
            child_path = f"{path}.{key}" if SAFE_IDENTIFIER.fullmatch(key) else f"{path}[key]"
            if key in mapping:
                raise RuleCompileError("DUPLICATE_YAML_KEY", node_path=child_path)
            mapping[key] = _construct_node(loader, val_node, child_path)
        return mapping
    raise RuleCompileError("YAML_UNSUPPORTED_NODE", node_path=path)


def _require_dict(value: Any, path: str, *, rule_id: str | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuleCompileError("MAPPING_REQUIRED", rule_id=rule_id, node_path=path)
    return value


def _require_nonempty_str(value: Any, path: str, *, rule_id: str | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuleCompileError("NONEMPTY_STRING_REQUIRED", rule_id=rule_id, node_path=path)
    return value


def _require_exact_int(value: Any, path: str, *, rule_id: str | None = None) -> int:
    if type(value) is not int:
        raise RuleCompileError("INTEGER_REQUIRED", rule_id=rule_id, node_path=path)
    return value


def _parse_decimal_constant(
    value: Any,
    *,
    max_precision: int,
    max_decimals: int,
    rule_id: str,
    path: str,
) -> Decimal:
    if not isinstance(value, str) or DECIMAL_CONSTANT_PATTERN.fullmatch(value) is None:
        raise RuleCompileError("INVALID_DECIMAL_CONSTANT", rule_id=rule_id, node_path=path)
    unsigned = value.lstrip("+-")
    int_part, frac_part = unsigned.split(".", 1) if "." in unsigned else (unsigned, "")
    if len(frac_part) > max_decimals:
        raise RuleCompileError("DECIMAL_CONSTANT_SCALE_EXCEEDED", rule_id=rule_id, node_path=path)
    sig = (int_part + frac_part).lstrip("0")
    if (len(sig) if sig else 1) > max_precision:
        raise RuleCompileError(
            "DECIMAL_CONSTANT_PRECISION_EXCEEDED", rule_id=rule_id, node_path=path
        )
    with localcontext(ARITHMETIC_CONTEXT):
        parsed = Decimal(value)
        if not parsed.is_finite():
            raise RuleCompileError("INVALID_DECIMAL_CONSTANT", rule_id=rule_id, node_path=path)
        return Decimal("0") if parsed == 0 else parsed


class RuleCompiler:
    """Compiles rules/balance_sheet.yaml into a validated, immutable AST ruleset."""

    @classmethod
    def compile_file(cls, path: Path) -> CompiledRuleSet:
        try:
            with path.open("rb") as handle:
                raw = handle.read(MAX_YAML_BYTES + 1)
        except OSError as exc:
            raise RuleCompileError("RULES_FILE_UNREADABLE") from exc
        return cls.compile(raw)

    @classmethod
    def compile(cls, raw: bytes) -> CompiledRuleSet:
        doc = _parse_strict_yaml_node(raw)
        dsl_version = _require_exact_int(doc.get("version"), "$.version")
        if dsl_version != 2:
            raise RuleCompileError("UNSUPPORTED_DSL_VERSION", node_path="$.version")
        ruleset_id = _require_nonempty_str(doc.get("ruleset_id"), "$.ruleset_id")
        rule_version = _require_nonempty_str(doc.get("rule_version"), "$.rule_version")
        ruleset_sha256 = hashlib.sha256(raw).hexdigest()

        meta = _require_dict(doc.get("meta"), "$.meta")
        support_scope = {
            "industry_profile": _require_nonempty_str(
                meta.get("supported_profile"), "$.meta.supported_profile"
            ),
            "statement_type": _require_nonempty_str(
                meta.get("statement_type"), "$.meta.statement_type"
            ),
            "scope": _require_nonempty_str(meta.get("scope"), "$.meta.scope"),
            "period_kind": _require_nonempty_str(meta.get("period_kind"), "$.meta.period_kind"),
            "currency": _require_nonempty_str(meta.get("currency"), "$.meta.currency"),
        }
        if support_scope != {
            "industry_profile": "non_financial",
            "statement_type": "balance_sheet",
            "scope": "consolidated",
            "period_kind": "instant",
            "currency": "CNY",
        }:
            raise RuleCompileError("UNSUPPORTED_META_SCOPE", node_path="$.meta")

        if doc.get("context_evidence_required") is not True:
            raise RuleCompileError(
                "CONTEXT_EVIDENCE_REQUIRED", node_path="$.context_evidence_required"
            )
        context_schema_raw = _require_dict(doc.get("context_schema"), "$.context_schema")
        if not context_schema_raw:
            raise RuleCompileError("EMPTY_CONTEXT_SCHEMA", node_path="$.context_schema")
        context_enums: dict[str, frozenset[str] | None] = {}
        for ctx_key, spec_raw in context_schema_raw.items():
            ctx_path = f"$.context_schema.{ctx_key}"
            spec = _require_dict(spec_raw, ctx_path)
            ctx_type = _require_nonempty_str(spec.get("type"), f"{ctx_path}.type")
            if spec.get("unknown", "MISSING") is not None:
                raise RuleCompileError("INVALID_CONTEXT_UNKNOWN_MARKER", node_path=ctx_path)
            if ctx_type == "enum":
                vals = spec.get("values")
                if (
                    not isinstance(vals, list)
                    or not vals
                    or any(not isinstance(v, str) or not v.strip() for v in vals)
                    or len(set(vals)) != len(vals)
                ):
                    raise RuleCompileError("INVALID_CONTEXT_ENUM_SCHEMA", node_path=ctx_path)
                context_enums[ctx_key] = frozenset(vals)
            elif ctx_type == "date":
                context_enums[ctx_key] = None
            else:
                raise RuleCompileError("UNSUPPORTED_CONTEXT_TYPE", node_path=f"{ctx_path}.type")

        field_record = _require_dict(doc.get("field_record"), "$.field_record")
        max_decimals = _require_exact_int(
            field_record.get("maximum_display_decimals"),
            "$.field_record.maximum_display_decimals",
        )
        max_precision = _require_exact_int(
            field_record.get("maximum_precision"),
            "$.field_record.maximum_precision",
        )
        arith_prec = _require_exact_int(
            field_record.get("arithmetic_context_precision"),
            "$.field_record.arithmetic_context_precision",
        )
        if max_decimals != 12 or max_precision != 38 or arith_prec != 68:
            raise RuleCompileError("UNSUPPORTED_PRECISION_CONTRACT", node_path="$.field_record")
        rounding_modes_raw = field_record.get("rounding_modes")
        if rounding_modes_raw != ["nearest", "truncated", "unspecified", "exact"]:
            raise RuleCompileError(
                "UNSUPPORTED_ROUNDING_MODES", node_path="$.field_record.rounding_modes"
            )
        expected_statuses: set[ValueStatus] = {
            "observed",
            "not_reported",
            "not_applicable",
            "unreadable",
            "conflicting",
        }
        statuses_raw = field_record.get("value_status")
        if not isinstance(statuses_raw, list) or set(statuses_raw) != expected_statuses:
            raise RuleCompileError(
                "UNSUPPORTED_VALUE_STATUS_SET", node_path="$.field_record.value_status"
            )

        fields_raw = _require_dict(doc.get("fields"), "$.fields")
        if set(fields_raw) != FIELD_IDS:
            raise RuleCompileError("FIELD_SET_MISMATCH", node_path="$.fields")
        field_labels: dict[FieldId, tuple[str, ...]] = {}
        required_fields: set[FieldId] = set()
        seen_aliases: dict[str, FieldId] = {}
        for fid_str, fspec_raw in fields_raw.items():
            fid = cast(FieldId, fid_str)
            fpath = f"$.fields.{fid}"
            fspec = _require_dict(fspec_raw, fpath)
            if fspec.get("type") != "amount":
                raise RuleCompileError("INCONSISTENT_FIELD_DIMENSION", node_path=f"{fpath}.type")
            req = fspec.get("required")
            if type(req) is not bool:
                raise RuleCompileError(
                    "FIELD_REQUIRED_BOOLEAN_EXPECTED", node_path=f"{fpath}.required"
                )
            if req:
                required_fields.add(fid)
            labels = fspec.get("label_candidates")
            if (
                not isinstance(labels, list)
                or not labels
                or any(not isinstance(item, str) or not item.strip() for item in labels)
                or len(set(labels)) != len(labels)
            ):
                raise RuleCompileError(
                    "INVALID_FIELD_LABEL_CANDIDATES", node_path=f"{fpath}.label_candidates"
                )
            for alias in labels:
                if alias in seen_aliases:
                    raise RuleCompileError(
                        "AMBIGUOUS_FIELD_ALIAS", node_path=f"{fpath}.label_candidates"
                    )
                seen_aliases[alias] = fid
            field_labels[fid] = tuple(labels)

        dsl_spec = _require_dict(doc.get("dsl"), "$.dsl")
        limits = _require_dict(dsl_spec.get("limits"), "$.dsl.limits")
        limit_bytes = _require_exact_int(
            limits.get("max_yaml_bytes"), "$.dsl.limits.max_yaml_bytes"
        )
        limit_depth = _require_exact_int(limits.get("max_ast_depth"), "$.dsl.limits.max_ast_depth")
        limit_nodes = _require_exact_int(limits.get("max_ast_nodes"), "$.dsl.limits.max_ast_nodes")
        if (
            limit_bytes <= 0
            or limit_bytes > MAX_YAML_BYTES
            or limit_depth <= 0
            or limit_depth > MAX_AST_DEPTH
            or limit_nodes <= 0
            or limit_nodes > MAX_AST_NODES
        ):
            raise RuleCompileError("DSL_LIMITS_OUT_OF_BOUNDS", node_path="$.dsl.limits")
        if len(raw) > limit_bytes:
            raise RuleCompileError(
                "MAX_YAML_BYTES_EXCEEDED", node_path="$.dsl.limits.max_yaml_bytes"
            )
        if dsl_spec.get("comparators") != ["eq", "ge"] or dsl_spec.get("allowed_rule_levels") != [
            "hard"
        ]:
            raise RuleCompileError("UNSUPPORTED_DSL_OPERATORS", node_path="$.dsl")

        normalization = cls._compile_normalization(
            _require_dict(doc.get("normalization"), "$.normalization"),
            max_decimals=max_decimals,
            max_precision=max_precision,
            arith_prec=arith_prec,
        )

        rules_raw = doc.get("rules")
        if not isinstance(rules_raw, list) or not rules_raw:
            raise RuleCompileError("EMPTY_RULES_LIST", node_path="$.rules")
        declared_rule_ids: set[str] = set()
        for entry in rules_raw:
            if isinstance(entry, dict) and isinstance(entry.get("rid"), str):
                declared_rule_ids.add(entry["rid"])

        compiled_rules: list[CompiledRule] = []
        seen_rids: set[str] = set()
        total_ast_nodes = 0
        for idx, rule_raw in enumerate(rules_raw):
            rpath = f"$.rules[{idx}]"
            rule_dict = _require_dict(rule_raw, rpath)
            rid_raw = _require_nonempty_str(rule_dict.get("rid"), f"{rpath}.rid")
            if rid_raw in seen_rids:
                raise RuleCompileError(
                    "DUPLICATE_RULE_ID", rule_id=rid_raw, node_path=f"{rpath}.rid"
                )
            seen_rids.add(rid_raw)
            if rid_raw not in RULE_IDS:
                raise RuleCompileError("UNKNOWN_RULE_ID", rule_id=rid_raw, node_path=f"{rpath}.rid")
            rid = cast(RuleId, rid_raw)
            if rule_dict.get("level") != "hard":
                raise RuleCompileError(
                    "UNSUPPORTED_RULE_LEVEL", rule_id=rid, node_path=f"{rpath}.level"
                )
            desc = _require_nonempty_str(rule_dict.get("desc"), f"{rpath}.desc", rule_id=rid)
            conditions = cls._compile_applicability(
                rule_dict.get("applies_when"),
                context_enums=context_enums,
                rule_id=rid,
                path=f"{rpath}.applies_when",
            )
            lhs, lhs_deps, lhs_nodes, lhs_depth = cls._compile_expr(
                rule_dict.get("lhs"),
                declared_fields=FIELD_IDS,
                declared_rule_ids=declared_rule_ids,
                max_precision=max_precision,
                max_decimals=max_decimals,
                max_depth=limit_depth,
                depth=1,
                rule_id=rid,
                path=f"{rpath}.lhs",
            )
            rhs, rhs_deps, rhs_nodes, rhs_depth = cls._compile_expr(
                rule_dict.get("rhs"),
                declared_fields=FIELD_IDS,
                declared_rule_ids=declared_rule_ids,
                max_precision=max_precision,
                max_decimals=max_decimals,
                max_depth=limit_depth,
                depth=1,
                rule_id=rid,
                path=f"{rpath}.rhs",
            )
            rule_nodes = lhs_nodes + rhs_nodes
            total_ast_nodes += rule_nodes
            if rule_nodes > limit_nodes or total_ast_nodes > limit_nodes:
                raise RuleCompileError("AST_NODE_LIMIT_EXCEEDED", rule_id=rid, node_path=rpath)
            op_raw = rule_dict.get("op")
            if op_raw not in ("eq", "ge"):
                raise RuleCompileError("INVALID_COMPARATOR", rule_id=rid, node_path=f"{rpath}.op")
            op = cast(Comparator, op_raw)
            tol_dict = _require_dict(rule_dict.get("tolerance"), f"{rpath}.tolerance", rule_id=rid)
            if set(tol_dict) != {"mode"}:
                raise RuleCompileError(
                    "INVALID_TOLERANCE_SPEC", rule_id=rid, node_path=f"{rpath}.tolerance"
                )
            tol_mode_raw = tol_dict.get("mode")
            if tol_mode_raw not in ("sum_rounding_error_bounds", "exact"):
                raise RuleCompileError(
                    "UNSUPPORTED_TOLERANCE_MODE",
                    rule_id=rid,
                    node_path=f"{rpath}.tolerance.mode",
                )
            if op == "ge" and tol_mode_raw != "exact":
                raise RuleCompileError(
                    "INVALID_COMPARATOR_TOLERANCE",
                    rule_id=rid,
                    node_path=f"{rpath}.tolerance.mode",
                )
            tol_mode = cast(ToleranceMode, tol_mode_raw)
            deps = tuple(dict.fromkeys((*lhs_deps, *rhs_deps)))
            if not deps:
                raise RuleCompileError(
                    "RULE_REQUIRES_FIELD_DEPENDENCY", rule_id=rid, node_path=rpath
                )
            suspects_raw = rule_dict.get("suspects")
            if (
                not isinstance(suspects_raw, list)
                or any(not isinstance(s, str) or s not in FIELD_IDS for s in suspects_raw)
                or len(set(suspects_raw)) != len(suspects_raw)
            ):
                raise RuleCompileError(
                    "INVALID_SUSPECTS", rule_id=rid, node_path=f"{rpath}.suspects"
                )
            suspects = tuple(cast(FieldId, s) for s in suspects_raw)
            if not set(suspects).issubset(deps):
                raise RuleCompileError(
                    "SUSPECT_NOT_IN_DEPENDENCIES", rule_id=rid, node_path=f"{rpath}.suspects"
                )
            compiled_rules.append(
                CompiledRule(
                    rid=rid,
                    level="hard",
                    description=desc,
                    applies_when=conditions,
                    lhs=lhs,
                    op=op,
                    rhs=rhs,
                    tolerance_mode=tol_mode,
                    dependency_field_ids=deps,
                    suspects=suspects,
                    ast_node_count=rule_nodes,
                    max_depth=max(lhs_depth, rhs_depth),
                )
            )

        if seen_rids != RULE_IDS:
            raise RuleCompileError("INCOMPLETE_REGISTERED_RULE_SET", node_path="$.rules")

        return CompiledRuleSet(
            dsl_version=dsl_version,
            ruleset_id=ruleset_id,
            rule_version=rule_version,
            ruleset_sha256=ruleset_sha256,
            support_scope=support_scope,
            context_enums=context_enums,
            field_labels=field_labels,
            required_fields=frozenset(required_fields),
            normalization=normalization,
            rules=tuple(compiled_rules),
        )

    @classmethod
    def _compile_applicability(
        cls,
        raw: Any,
        *,
        context_enums: dict[str, frozenset[str] | None],
        rule_id: str,
        path: str,
    ) -> tuple[ContextCondition, ...]:
        spec = _require_dict(raw, path, rule_id=rule_id)
        if set(spec) != {"all"}:
            raise RuleCompileError("INVALID_APPLIES_WHEN", rule_id=rule_id, node_path=path)
        items = spec.get("all")
        if not isinstance(items, list) or not items:
            raise RuleCompileError("EMPTY_APPLIES_WHEN", rule_id=rule_id, node_path=f"{path}.all")
        conditions: list[ContextCondition] = []
        seen_keys: dict[str, str] = {}
        for idx, item in enumerate(items):
            ipath = f"{path}.all[{idx}]"
            cond = _require_dict(item, ipath, rule_id=rule_id)
            if set(cond) != {"context", "equals"}:
                raise RuleCompileError(
                    "INVALID_APPLIES_WHEN_CLAUSE", rule_id=rule_id, node_path=ipath
                )
            key = _require_nonempty_str(cond.get("context"), f"{ipath}.context", rule_id=rule_id)
            if key not in context_enums:
                raise RuleCompileError(
                    "UNKNOWN_CONTEXT_KEY", rule_id=rule_id, node_path=f"{ipath}.context"
                )
            val = _require_nonempty_str(cond.get("equals"), f"{ipath}.equals", rule_id=rule_id)
            allowed = context_enums[key]
            if allowed is not None and val not in allowed:
                raise RuleCompileError(
                    "INVALID_CONTEXT_ENUM", rule_id=rule_id, node_path=f"{ipath}.equals"
                )
            if key in seen_keys and seen_keys[key] != val:
                raise RuleCompileError(
                    "CONTRADICTORY_APPLIES_WHEN", rule_id=rule_id, node_path=ipath
                )
            seen_keys[key] = val
            conditions.append(ContextCondition(context_key=key, equals=val))
        return tuple(conditions)

    @classmethod
    def _compile_expr(
        cls,
        raw: Any,
        *,
        declared_fields: frozenset[str],
        declared_rule_ids: set[str],
        max_precision: int,
        max_decimals: int,
        max_depth: int,
        depth: int,
        rule_id: str,
        path: str,
    ) -> tuple[Expr, list[FieldId], int, int]:
        if depth > max_depth:
            raise RuleCompileError("AST_DEPTH_EXCEEDED", rule_id=rule_id, node_path=path)
        node = _require_dict(raw, path, rule_id=rule_id)
        if len(node) != 1:
            raise RuleCompileError("INVALID_AST_NODE_SHAPE", rule_id=rule_id, node_path=path)
        op_key, operand = next(iter(node.items()))
        key_path = f"{path}.{op_key}" if SAFE_IDENTIFIER.fullmatch(op_key) else f"{path}.<unknown>"
        if op_key == "field":
            if not isinstance(operand, str) or not operand.strip():
                raise RuleCompileError("INVALID_FIELD_NODE", rule_id=rule_id, node_path=key_path)
            if operand in declared_rule_ids:
                raise RuleCompileError(
                    "RECURSIVE_RULE_REFERENCE", rule_id=rule_id, node_path=key_path
                )
            if operand not in declared_fields:
                raise RuleCompileError("UNKNOWN_FIELD", rule_id=rule_id, node_path=key_path)
            fid = cast(FieldId, operand)
            return FieldExpr(fid), [fid], 1, depth
        if op_key == "decimal":
            dec = _parse_decimal_constant(
                operand,
                max_precision=max_precision,
                max_decimals=max_decimals,
                rule_id=rule_id,
                path=key_path,
            )
            return DecimalExpr(dec), [], 1, depth
        if op_key == "sum":
            if not isinstance(operand, list) or len(operand) < 2:
                raise RuleCompileError("INVALID_SUM_ARITY", rule_id=rule_id, node_path=key_path)
            children: list[Expr] = []
            deps: list[FieldId] = []
            count = 1
            deepest = depth
            for idx, child_raw in enumerate(operand):
                child, c_deps, c_nodes, c_depth = cls._compile_expr(
                    child_raw,
                    declared_fields=declared_fields,
                    declared_rule_ids=declared_rule_ids,
                    max_precision=max_precision,
                    max_decimals=max_decimals,
                    max_depth=max_depth,
                    depth=depth + 1,
                    rule_id=rule_id,
                    path=f"{key_path}[{idx}]",
                )
                children.append(child)
                deps.extend(c_deps)
                count += c_nodes
                deepest = max(deepest, c_depth)
            return SumExpr(tuple(children)), deps, count, deepest
        if op_key == "sub":
            if not isinstance(operand, list) or len(operand) != 2:
                raise RuleCompileError("INVALID_SUB_ARITY", rule_id=rule_id, node_path=key_path)
            left, l_deps, l_nodes, l_depth = cls._compile_expr(
                operand[0],
                declared_fields=declared_fields,
                declared_rule_ids=declared_rule_ids,
                max_precision=max_precision,
                max_decimals=max_decimals,
                max_depth=max_depth,
                depth=depth + 1,
                rule_id=rule_id,
                path=f"{key_path}[0]",
            )
            right, r_deps, r_nodes, r_depth = cls._compile_expr(
                operand[1],
                declared_fields=declared_fields,
                declared_rule_ids=declared_rule_ids,
                max_precision=max_precision,
                max_decimals=max_decimals,
                max_depth=max_depth,
                depth=depth + 1,
                rule_id=rule_id,
                path=f"{key_path}[1]",
            )
            return (
                SubExpr(left, right),
                [*l_deps, *r_deps],
                1 + l_nodes + r_nodes,
                max(l_depth, r_depth),
            )
        raise RuleCompileError("UNSUPPORTED_AST_NODE", rule_id=rule_id, node_path=key_path)

    @classmethod
    def _compile_normalization(
        cls,
        norm: dict[str, Any],
        *,
        max_decimals: int,
        max_precision: int,
        arith_prec: int,
    ) -> NormalizationSpec:
        if norm.get("automatic_ocr_character_replacement") is not False:
            raise RuleCompileError(
                "OCR_REPLACEMENT_MUST_BE_DISABLED",
                node_path="$.normalization.automatic_ocr_character_replacement",
            )
        unit_scale_raw = _require_dict(norm.get("unit_scale"), "$.normalization.unit_scale")
        if not unit_scale_raw:
            raise RuleCompileError("EMPTY_UNIT_SCALE", node_path="$.normalization.unit_scale")
        unit_scale: dict[str, Decimal] = {}
        for unit_name, scale_raw in unit_scale_raw.items():
            upath = f"$.normalization.unit_scale.{unit_name}"
            if not isinstance(scale_raw, str) or re.fullmatch(r"[1-9][0-9]*", scale_raw) is None:
                raise RuleCompileError("INVALID_UNIT_SCALE", node_path=upath)
            unit_scale[unit_name] = Decimal(scale_raw)
        neg_pattern_raw = _require_nonempty_str(
            norm.get("negative_parentheses_pattern"),
            "$.normalization.negative_parentheses_pattern",
        )
        num_pattern_raw = _require_nonempty_str(
            norm.get("numeric_pattern"), "$.normalization.numeric_pattern"
        )
        try:
            neg_pattern = re.compile(neg_pattern_raw)
            num_pattern = re.compile(num_pattern_raw)
        except re.error as exc:
            raise RuleCompileError(
                "INVALID_NORMALIZATION_REGEX", node_path="$.normalization"
            ) from exc
        null_markers_raw = norm.get("null_markers")
        if not isinstance(null_markers_raw, list) or any(
            not isinstance(m, str) for m in null_markers_raw
        ):
            raise RuleCompileError("INVALID_NULL_MARKERS", node_path="$.normalization.null_markers")
        minus_raw = norm.get("minus_characters_to_ascii")
        if not isinstance(minus_raw, list) or any(
            not isinstance(ch, str) or len(ch) != 1 for ch in minus_raw
        ):
            raise RuleCompileError(
                "INVALID_MINUS_CHARACTERS",
                node_path="$.normalization.minus_characters_to_ascii",
            )
        return NormalizationSpec(
            unit_scale=unit_scale,
            negative_parentheses_pattern=neg_pattern,
            numeric_pattern=num_pattern,
            null_markers=frozenset(null_markers_raw),
            minus_characters_to_ascii=tuple(minus_raw),
            maximum_display_decimals=max_decimals,
            maximum_precision=max_precision,
            arithmetic_context_precision=arith_prec,
            rounding_modes=("nearest", "truncated", "unspecified", "exact"),
        )
