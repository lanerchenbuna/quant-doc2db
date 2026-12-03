"""Exact evidence and numeric checks, followed by separately labelled semantic review."""

import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal, cast

from quant_doc2db.agent.candidates import (
    validate_cross_page_header_anchor,
    validate_entity_roles,
    validate_explanation_grounding,
    validate_metric_grounding,
)
from quant_doc2db.agent.model import ModelSession, object_hash
from quant_doc2db.agent.normalization import compact_literal, period_supported, unit_scale
from quant_doc2db.agent.profiles import INTERPRETED_FIELDS, NUMERIC_FIELDS, PROFILES
from quant_doc2db.agent.prompts import REVIEW_SYSTEM
from quant_doc2db.agent.source import Document
from quant_doc2db.contracts.agent import (
    DraftRecord,
    ExtractionRecord,
    RecordCheck,
    RecordField,
    TaskKind,
)
from quant_doc2db.contracts.common import Money
from quant_doc2db.contracts.generalized import TextSpanRef
from quant_doc2db.extraction.grounding import numeric_token_in_text


def ground_record(
    draft: DraftRecord,
    document: Document,
    kind: TaskKind,
    *,
    target_subjects: tuple[str, ...] = (),
) -> ExtractionRecord:
    profile = PROFILES[draft.record_type]
    issues: list[str] = []
    if kind != "auto" and profile.task != kind:
        issues.append("TASK_PROFILE_MISMATCH")
    allowed = set(profile.required + profile.optional)
    issues.extend("UNKNOWN_FIELD:" + f for f in sorted(draft.fields.keys() - allowed))
    issues.extend("MISSING_REQUIRED_FIELD:" + f for f in profile.required if f not in draft.fields)
    fields: dict[str, RecordField] = {}
    for name, field in draft.fields.items():
        evidence = None
        try:
            text = document.page(field.page)
            start = field.start
            # Models select verbatim evidence; the program owns character arithmetic.
            if start is None or text[start : start + len(field.quote)] != field.quote:
                start = text.find(field.quote)
                if start >= 0 and text.find(field.quote, start + 1) >= 0:
                    issues.append("AMBIGUOUS_QUOTE_OFFSET:" + name)
                    start = -1
            if start >= 0 and text[start : start + len(field.quote)] == field.quote:
                end = start + len(field.quote)
                sec_id, bbox = document.locate_span_geometry(field.page, start, end)
                evidence = TextSpanRef(
                    document_version_id=document.document_id,
                    physical_page=field.page,
                    section_id=sec_id,
                    char_start=start,
                    char_end=end,
                    verbatim_quote=field.quote,
                    bbox=bbox,
                )
            else:
                issues.append("SOURCE_QUOTE_MISMATCH:" + name)
        except ValueError:
            issues.append("SOURCE_PAGE_MISMATCH:" + name)
        normalized: Money | None = None
        if field.value_status != "observed":
            issues.append("UNRESOLVED_VALUE:" + name)
        elif field.value is not None:
            if name in NUMERIC_FIELDS:
                if not numeric_token_in_text(field.value, field.quote):
                    issues.append("NUMERIC_TOKEN_NOT_IN_SOURCE:" + name)
                else:
                    token = field.value.replace(",", "").replace("，", "").strip()
                    if token.startswith("(") and token.endswith(")"):
                        token = "-" + token[1:-1]
                    if name == "proportion" and token.endswith("%") and "%" in field.quote:
                        token = token[:-1].strip()
                    if not re.fullmatch(r"-?\d+(?:\.\d+)?", token):
                        issues.append("AMBIGUOUS_NUMERIC_VALUE:" + name)
                    else:
                        try:
                            with localcontext() as context:
                                context.prec = 68
                                normalized = Decimal(token)
                                unit = draft.fields.get("unit")
                                if name not in {"proportion", "price"}:
                                    scale = unit_scale(unit.value) if unit and unit.value else None
                                    if (
                                        not unit
                                        or not unit.value
                                        or compact_literal(unit.value)
                                        not in compact_literal(unit.quote)
                                        or scale is None
                                    ):
                                        issues.append("UNIT_SCALE_UNVERIFIED:" + name)
                                        normalized = None
                                    else:
                                        normalized *= scale
                                if normalized is not None and len(format(normalized, "f")) > 68:
                                    raise InvalidOperation
                        except InvalidOperation:
                            normalized = None
                            issues.append("NUMERIC_RANGE_ERROR:" + name)
            elif name == "period":
                if not period_supported(field.value, field.quote):
                    issues.append("PERIOD_NOT_IN_SOURCE:" + name)
            elif name not in INTERPRETED_FIELDS and compact_literal(
                field.value
            ) not in compact_literal(field.quote):
                issues.append("LITERAL_VALUE_NOT_IN_SOURCE:" + name)
            if name == "sentiment" and field.value not in {
                "positive",
                "negative",
                "neutral",
                "mixed",
            }:
                issues.append("INVALID_SENTIMENT_LABEL:expected_positive_negative_neutral_mixed")
            if name == "direction" and field.value not in {
                "positive",
                "negative",
                "neutral",
                "mixed",
            }:
                issues.append("INVALID_DIRECTION_LABEL:expected_positive_negative_neutral_mixed")
        fields[name] = RecordField(
            value=field.value,
            value_status=field.value_status,
            evidence=evidence,
            normalized_value=normalized,
        )

    issues.extend(validate_entity_roles(draft.record_type, draft.fields, kind, target_subjects))
    issues.extend(validate_explanation_grounding(draft.record_type, draft.fields))
    issues.extend(validate_metric_grounding(draft.record_type, draft.fields))
    issues.extend(validate_cross_page_header_anchor(draft.record_type, draft.fields))

    identity = {"source": document.sha256, "draft": draft.model_dump(mode="json")}
    return ExtractionRecord(
        record_id=object_hash(identity),
        source_sha256=document.sha256,
        record_type=draft.record_type,
        assertion_kind=cast(Any, profile.assertion),
        fields=fields,
        replaces=draft.replaces,
        issues=tuple(dict.fromkeys(issues)),
    )


def verify_records(
    records: list[ExtractionRecord],
    document: Document,
    model: ModelSession,
    *,
    objective: str | None = None,
    target_subjects: tuple[str, ...] = (),
) -> dict[str, RecordCheck]:
    document.unchanged()
    candidates = []
    for record in records:
        if record.issues:
            continue
        excerpts = {}
        for name, field in record.fields.items():
            span = field.evidence
            if span:
                text = document.page(span.physical_page)
                excerpts[name] = {
                    "page": span.physical_page,
                    "text": text[max(0, span.char_start - 250) : span.char_end + 250],
                }
        candidates.append({"record": record.model_dump(mode="json"), "source_context": excerpts})
    assessments: dict[str, Any] = {}
    if candidates:
        payload: dict[str, Any] = {"records": candidates}
        if objective is not None:
            payload["task_objective"] = objective
        if target_subjects:
            payload["target_subjects"] = list(target_subjects)
        response = model.ask("verify", REVIEW_SYSTEM, payload)
        raw = response.get("assessments", [])
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict) and isinstance(entry.get("record_id"), str):
                    if entry["record_id"] in assessments:
                        raise ValueError("DUPLICATE_SEMANTIC_ASSESSMENT")
                    assessments[entry["record_id"]] = entry.get("fields", {})
    checks = {}
    for record in records:
        verdicts: dict[str, Literal["supported", "contradicted", "insufficient"]] = {}
        reasons = {}
        fields = assessments.get(record.record_id, {})
        if not isinstance(fields, dict):
            fields = {}
        for name in record.fields:
            item = fields.get(name, {})
            if not isinstance(item, dict):
                item = {}
            verdict = item.get("verdict", "insufficient")
            reason = item.get("reason")
            if (
                verdict not in {"supported", "contradicted", "insufficient"}
                or not isinstance(reason, str)
                or not reason.strip()
            ):
                verdict, reason = "insufficient", "No complete source-support assessment"
            verdicts[name] = verdict
            reasons[name] = reason[:2000]
        status: Literal["SUPPORTED", "NEEDS_REVIEW", "REJECTED"] = "SUPPORTED"
        if "contradicted" in verdicts.values():
            status = "REJECTED"
        elif record.issues or not verdicts or "insufficient" in verdicts.values():
            status = "NEEDS_REVIEW"
        checks[record.record_id] = RecordCheck(
            record_id=record.record_id,
            record_sha256=object_hash(record.model_dump(mode="json")),
            source_sha256=document.sha256,
            status=status,
            deterministic_issues=record.issues,
            semantic_verdicts=verdicts,
            semantic_reasons=reasons,
            reviewer_model=model.model,
        )
    return checks
