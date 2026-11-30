"""Regression of real failure modes; source integrity and gates stay mandatory."""

import json
from pathlib import Path
from typing import Any

import pytest

from quant_doc2db.agent.evidence import EvidenceStore
from quant_doc2db.agent.model import ModelSession, Reply
from quant_doc2db.agent.normalization import period_supported, unit_scale
from quant_doc2db.agent.runtime import ResearchAgent, run_agent
from quant_doc2db.agent.source import Document
from quant_doc2db.agent.tool_protocol import action_schema, categorical_label, resolve_record
from quant_doc2db.agent.verification import ground_record
from quant_doc2db.contracts.agent import AgentAction
from tests.contract.test_research_agent import ScriptedModel, task


def test_block_binding_carries_original_layout_and_disambiguates(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("甲公司\n利润1,200百万港元。" + "填充。" * 300 + "甲公司利润1,200百万港元。")
    doc = Document(source)
    store = EvidenceStore(doc)
    block = store.expose(1)[-1]
    raw = {
        "record_type": "financial_metric",
        "fields": [
            {"name": "subject", "value": "甲公司", "evidence_ids": [block["evidence_id"]]},
            {"name": "value", "value": "1,200", "evidence_ids": [block["evidence_id"]]},
            {"name": "unit", "value": "百万港元", "evidence_ids": [block["evidence_id"]]},
        ],
    }
    record = ground_record(resolve_record(raw, store), doc, "financial")
    evidence = record.fields["subject"].evidence
    assert evidence and evidence.char_start > 0
    assert doc.page(1)[evidence.char_start : evidence.char_end] == evidence.verbatim_quote
    assert str(record.fields["value"].normalized_value) == "1200000000"
    assert "AMBIGUOUS_QUOTE_OFFSET:subject" not in record.issues
    assert "MISSING_REQUIRED_FIELD:period" in record.issues  # IDs do not bypass semantics/schema
    source.write_text("tampered")
    with pytest.raises(ValueError, match="SOURCE_BYTES_CHANGED"):
        resolve_record(raw, store)


def test_unseen_or_cross_page_evidence_and_duplicate_fields_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("甲公司\f乙公司")
    store = EvidenceStore(Document(source))
    ids = list(store.blocks)
    with pytest.raises(ValueError, match="UNSEEN"):
        store.resolve((ids[0],))
    store.expose(1)
    store.expose(2)
    with pytest.raises(ValueError, match="ONE_SOURCE_PAGE"):
        store.resolve(tuple(ids))
    field = {"name": "subject", "value": "甲公司", "evidence_ids": [ids[0]]}
    with pytest.raises(ValueError, match="DUPLICATE_FIELD"):
        resolve_record({"record_type": "rating", "fields": [field, field]}, store)


@pytest.mark.parametrize(
    "unit,expected",
    [
        ("亿港元", "100000000"),
        ("百万港元", "1000000"),
        ("人民币万元", "10000"),
        ("HKD million", "1000000"),
        ("美元/股", "1"),
        ("万元/股", None),
        ("亿或万港元", None),
        ("元（百万）", None),
    ],
)
def test_currency_unit_does_not_guess(unit: str, expected: str | None) -> None:
    value = unit_scale(unit)
    assert (str(value) if value is not None else None) == expected


@pytest.mark.parametrize(
    "value,quote,good",
    [
        ("2025年", "2025E 2026E", True),
        ("2025Q1", "2025年第一季度", True),
        ("2025Q1", "2025年度", False),
        ("2025年", "2024年", False),
        ("2025年度", "2025E", True),
        ("未来一年", "2025年", False),
    ],
)
def test_period_equivalence_keeps_granularity(value: str, quote: str, good: bool) -> None:
    assert period_supported(value, quote) == good


def test_extraction_retains_valid_records_and_reports_bad_item(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("丁证券给予甲公司买入评级。")
    directory = tmp_path / "run"
    directory.mkdir()

    class Model:
        def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply:
            block = request["input"]["source_pages"][0]["evidence_blocks"][0]["evidence_id"]
            valid = {
                "record_type": "rating",
                "fields": [
                    {"name": k, "value": v, "evidence_ids": [block]}
                    for k, v in {
                        "subject": "甲公司",
                        "institution": "丁证券",
                        "rating": "买入",
                    }.items()
                ],
            }
            return Reply(json.dumps({"records": [valid, {"record_type": "rating", "fields": []}]}))

    agent = ResearchAgent(
        Document(source), task(), ModelSession(Model(), directory, task(), model="fixture")
    )
    result = agent.execute(AgentAction(tool="extract_records", reason="extract", pages=(1,)))
    assert len(result["created"]) == 1 and len(result["record_errors"]) == 1
    assert result["record_errors"][0]["record_index"] == 1
    assert not agent.active()[0].issues
    assert agent.state()["extraction_attempts"][0]["created"]


def test_persistent_targets_and_evidence_survive_recent_window(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("丁证券给予甲公司买入评级。")

    class Model(ScriptedModel):
        def __init__(self) -> None:
            super().__init__({})
            self.actions = ["read_page", "search_document", "read_tables", "read_page", "finish"]

        def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply:
            state = request["input"]["state"]
            tool = self.actions[self.index]
            self.index += 1
            if self.index == 5:
                assert state["work_targets"][0]["status"] == "UNSUBMITTED"
                assert state["evidence_inventory"] and state["remaining_tokens"] > 0
                assert state["checkpoint_due"]
            raw: dict[str, Any] = {"tool": tool, "reason": "fixture"}
            if tool in {"read_page", "read_tables"}:
                raw["page"] = 1
            if tool == "search_document":
                raw["query"] = "甲公司"
            if self.index == 1:
                raw["targets"] = [{"id": "rating", "description": "评级", "record_type": "rating"}]
            return Reply(json.dumps(raw), 50, 10, True)

    run = run_agent(
        source, task=task(), output_dir=tmp_path / "run", model="fixture", transport=Model()
    )
    assert run["status"] == "NEEDS_REVIEW"
    journal = (tmp_path / "run/journal.jsonl").read_text()
    assert "CANDIDATE_CHECKPOINT_REQUIRED" in journal
    state = json.loads((tmp_path / "run/state.json").read_bytes())
    assert state["work_targets"][0]["status"] == "UNSUBMITTED"


def test_tool_availability_and_feedback_do_not_suggest_disabled_actions(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("甲公司收入增长，原因是销量提升。")
    dest = tmp_path / "run"
    dest.mkdir()
    agent = ResearchAgent(
        Document(source), task(), ModelSession(None, dest, task(), model="fixture")
    )
    hit = agent.execute(AgentAction(tool="search_document", reason="find", query="甲公司|销量"))
    assert len(hit["hits"]) == 2
    agent.observation_streak = 3
    allowed = agent.available_tools()
    assert {"extract_records", "submit_records", "finish"} <= allowed
    assert not {"read_page", "search_document", "publish_records", "verify_records"} & allowed
    schema = action_schema(allowed)
    assert {v["properties"]["tool"]["const"] for v in schema["oneOf"]} == allowed
    extract = next(
        v for v in schema["oneOf"] if v["properties"]["tool"]["const"] == "extract_records"
    )
    assert "records" not in extract["properties"]
    assert categorical_label("direction", "增加") == "positive"
    assert categorical_label("amount", "增加") == "增加"
    assert categorical_label("direction", "可能增加但不能确定") == "可能增加但不能确定"


def test_declared_html_encoding_keeps_original_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source.html"
    raw = '<meta charset="gb2312"><p>甲公司收入增长。</p>'.encode("gb18030")
    source.write_bytes(raw)
    doc = Document(source)
    assert "甲公司收入增长。" in doc.page(1) and source.read_bytes() == raw
    source.write_bytes(raw + b"\xd7")
    with pytest.raises(UnicodeDecodeError):
        Document(source)
