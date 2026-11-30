"""Small model-facing wire format; the persisted v1 record contract remains unchanged."""

import json
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from quant_doc2db.agent.evidence import EvidenceStore
from quant_doc2db.contracts.agent import AgentAction, DraftRecord, RecordKind, ToolName
from quant_doc2db.contracts.common import Contract


class EvidenceField(Contract):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    value: Annotated[str, Field(min_length=1, max_length=2000)] | None
    evidence_id: Annotated[str, Field(min_length=1, max_length=120)]
    value_status: Literal["observed", "not_reported", "uncertain"] = "observed"


class EvidenceRecord(Contract):
    record_type: RecordKind
    fields: Annotated[tuple[EvidenceField, ...], Field(min_length=1, max_length=20)]
    replaces: str | None = None


class WorkTarget(Contract):
    id: Annotated[str, Field(min_length=1, max_length=80)]
    description: Annotated[str, Field(min_length=1, max_length=300)]
    record_type: RecordKind


class ToolAction(Contract):
    tool: ToolName
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    query: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    page: Annotated[int, Field(ge=1)] | None = None
    start: Annotated[int, Field(ge=0)] = 0
    length: Annotated[int, Field(ge=1, le=12000)] = 6000
    pages: Annotated[tuple[int, ...], Field(max_length=6)] = ()
    record_ids: Annotated[tuple[str, ...], Field(max_length=32)] = ()
    records: Annotated[tuple[EvidenceRecord, ...], Field(max_length=32)] = ()
    bbox: tuple[float, float, float, float] | None = None
    targets: Annotated[tuple[WorkTarget, ...], Field(max_length=24)] = ()
    target_ids: Annotated[tuple[str, ...], Field(max_length=24)] = ()


def schema_feedback(exc: ValidationError) -> dict[str, Any]:
    # Do not echo input bodies, exception URLs, paths or provider credentials.
    return {
        "error": "INVALID_ACTION_OR_RECORD_SCHEMA",
        "issues": [
            {"location": list(e["loc"]), "type": e["type"], "message": e["msg"]}
            for e in exc.errors()[:12]
        ],
        "expected_record": {
            "record_type": "rating",
            "fields": [
                {
                    "name": "subject",
                    "value": "COPY_SOURCE_NAME",
                    "evidence_id": "COPY_RETURNED_EVIDENCE_ID",
                }
            ],
            "replaces": None,
        },
        "hint": "fields is a LIST of name/value/evidence_id. Use extract_records with pages "
        "if direct submission is difficult. Omit undisclosed optional fields.",
    }


def resolve_record(raw: Any, store: EvidenceStore) -> DraftRecord:
    # Legacy callers still use exact quotes. They receive no fuzzy fallback.
    if isinstance(raw, dict) and isinstance(raw.get("fields"), dict):
        return DraftRecord.model_validate_json(json.dumps(raw))
    if isinstance(raw, dict) and isinstance(raw.get("fields"), list):
        # Accept previous wire examples with exactly one ID, without guessing a page.
        raw = {
            **raw,
            "fields": [
                {
                    **{k: v for k, v in f.items() if k != "evidence_ids"},
                    "evidence_id": f["evidence_ids"][0],
                }
                if isinstance(f, dict)
                and isinstance(f.get("evidence_ids"), list)
                and len(f["evidence_ids"]) == 1
                and "evidence_id" not in f
                else f
                for f in raw["fields"]
            ],
        }
    record = EvidenceRecord.model_validate_json(json.dumps(raw))
    fields: dict[str, Any] = {}
    for field in record.fields:
        if field.name in fields:
            raise ValueError("DUPLICATE_FIELD_NAME")
        fields[field.name] = {
            "value": categorical_label(field.name, field.value),
            "value_status": field.value_status,
            **store.resolve((field.evidence_id,)),
        }
    return DraftRecord.model_validate_json(
        json.dumps(
            {
                "record_type": record.record_type,
                "fields": fields,
                "replaces": record.replaces,
            }
        )
    )


def parse_action(raw: dict[str, Any], store: EvidenceStore) -> AgentAction:
    if raw.get("records") and raw.get("tool") != "submit_records":
        raise ValueError("RECORDS_REQUIRE_SUBMIT_RECORDS_TOOL")
    value = {k: v for k, v in raw.items() if k not in {"targets", "target_ids"}}
    if isinstance(value.get("records"), list):
        value["records"] = [
            resolve_record(r, store).model_dump(mode="json") for r in value["records"]
        ]
    return AgentAction.model_validate_json(json.dumps(value))


def categorical_label(name: str, value: str | None) -> str | None:
    # Category synonyms only, never amount/sign changes. The model reviewer still checks direction.
    if name == "direction":
        return {
            "增加": "positive",
            "增长": "positive",
            "上升": "positive",
            "increase": "positive",
            "减少": "negative",
            "下降": "negative",
            "下滑": "negative",
            "decrease": "negative",
            "持平": "neutral",
            "不变": "neutral",
        }.get(value or "", value)
    if name == "sentiment":
        return {
            "正面": "positive",
            "积极": "positive",
            "负面": "negative",
            "消极": "negative",
            "中性": "neutral",
            "混合": "mixed",
        }.get(value or "", value)
    return value


def action_schema(allowed_tools: set[str] | None = None) -> dict[str, Any]:
    """Tool-specific shapes prevent mixing extraction requests and submitted records."""
    base = ToolAction.model_json_schema()
    arguments = {
        "inspect_document": (),
        "search_document": ("query",),
        "read_page": ("page", "start", "length"),
        "read_tables": ("page",),
        "inspect_image": ("page", "query", "bbox"),
        "financial_extract": (),
        "extract_records": ("pages", "record_ids"),
        "submit_records": ("records",),
        "verify_records": ("record_ids",),
        "publish_records": ("record_ids",),
        "finish": (),
    }
    required = {
        "search_document": "query",
        "read_page": "page",
        "read_tables": "page",
        "inspect_image": "page",
        "extract_records": "pages",
        "submit_records": "records",
    }
    variants = []
    for tool, args in arguments.items():
        if allowed_tools is not None and tool not in allowed_tools:
            continue
        props = {
            k: v
            for k, v in base["properties"].items()
            if k in {"reason", "targets", "target_ids", *args}
        }
        props["tool"] = {"const": tool}
        variants.append(
            {
                "type": "object",
                "additionalProperties": False,
                "properties": props,
                "required": ["tool", "reason", *([required[tool]] if tool in required else [])],
            }
        )
    return {"oneOf": variants, "$defs": base["$defs"]}
