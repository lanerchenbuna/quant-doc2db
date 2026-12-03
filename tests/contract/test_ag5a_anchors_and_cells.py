"""Contract tests for AG5a Page 1 header anchors, anti-hijack gates, and PDF cell geometry."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pypdf import PageObject, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from quant_doc2db.agent.evidence import EvidenceStore
from quant_doc2db.agent.model import Reply
from quant_doc2db.agent.pipeline import run_pipeline
from quant_doc2db.agent.source import Document
from quant_doc2db.agent.tool_protocol import resolve_record
from quant_doc2db.agent.verification import ground_record
from quant_doc2db.contracts.agent import AgentTask, DraftRecord


def _make_task(objective: str = "抽取盈利预测与质押信息", kind: str = "research") -> AgentTask:
    return AgentTask(
        objective=objective,
        kind=kind,  # type: ignore[arg-type]
        source_ref="synthetic:ag5a",
        received_at=datetime(2026, 12, 2, tzinfo=UTC),
        public_available_at=datetime(2026, 12, 1, tzinfo=UTC),
        max_steps=16,
        max_model_calls=12,
        max_total_tokens=120000,
    )


def _write_narrow_wrapped_table_pdf(path: Path) -> Path:
    """Create a synthetic vector-ruled PDF with narrow wrapped table cells interleaved by line."""
    writer = PdfWriter()
    page = PageObject.create_blank_page(width=595.0, height=842.0)
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font_dict)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    # Draw prose header at y=760, then a 4-column grid at y=600..700:
    # Col 1 (x=40..150): Pledgor (wrapped 2 lines: ZallSmart / HoldingsLtd)
    # Col 2 (x=150..260): Shares ("500,000")
    # Col 3 (x=260..360): Ratio ("0.25%")
    # Col 4 (x=360..520): Pledgee (wrapped 3 lines: AgriBank / WuhanBranch / Subbranch)
    ops = [
        "BT /F1 12 Tf 40 780 Td (SubjectCorp Ltd Pledge Announcement) Tj ET",
        "BT /F1 11 Tf 40 755 Td (Status: CompletedPledge Units: Shares) Tj ET",
        # Horizontal grid lines (PDF y from bottom: 700, 670, 610)
        "0.5 w",
        "40 700 m 520 700 l S",
        "40 670 m 520 670 l S",
        "40 610 m 520 610 l S",
        # Vertical grid lines (x = 40, 150, 260, 360, 520)
        "40 700 m 40 610 l S",
        "150 700 m 150 610 l S",
        "260 700 m 260 610 l S",
        "360 700 m 360 610 l S",
        "520 700 m 520 610 l S",
        # Header row (y = 682)
        "BT /F1 10 Tf 45 682 Td (Pledgor) Tj ET",
        "BT /F1 10 Tf 155 682 Td (Shares) Tj ET",
        "BT /F1 10 Tf 265 682 Td (Ratio) Tj ET",
        "BT /F1 10 Tf 365 682 Td (Pledgee) Tj ET",
        # Wrapped data row (y = 652, 636, 620 — horizontally aligned across columns!)
        "BT /F1 10 Tf 45 652 Td (ZallSmart) Tj ET",
        "BT /F1 10 Tf 45 636 Td (HoldingsLtd) Tj ET",
        "BT /F1 10 Tf 155 644 Td (500,000) Tj ET",
        "BT /F1 10 Tf 265 644 Td (0.25%) Tj ET",
        "BT /F1 10 Tf 365 652 Td (AgriBankCorp) Tj ET",
        "BT /F1 10 Tf 365 636 Td (WuhanJiangAn) Tj ET",
        "BT /F1 10 Tf 365 620 Td (Subbranch) Tj ET",
    ]
    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_page(page)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


class _PipelineAnchorTransport:
    """Fake transport testing Page 1 header anchor injection on Batch 2 (page 4)."""

    def __init__(self) -> None:
        self.seen_header_anchors_on_batch2 = False

    def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply:
        user_payload = request["input"]
        if "source_pages" in user_payload:
            pages = [p["page"] for p in user_payload["source_pages"]]
            if 1 in pages:
                # Batch 1 must NOT carry redundant document_header_anchors
                assert "document_header_anchors" not in user_payload
                return Reply(
                    content=json.dumps({"records": []}), input_tokens=100, output_tokens=20
                )
            if 4 in pages:
                anchors = user_payload.get("document_header_anchors", [])
                assert anchors, "Expected Page 1 header anchors on Batch 2"
                assert all(a["anchor_role"] == "page_1_document_header" for a in anchors)
                self.seen_header_anchors_on_batch2 = True
                hdr_id = anchors[0]["evidence_id"]
                body_id = user_payload["source_pages"][0]["evidence_blocks"][0]["evidence_id"]
                rec = {
                    "record_type": "earnings_forecast",
                    "fields": [
                        {"name": "subject", "value": "大位科技", "evidence_id": hdr_id},
                        {"name": "institution", "value": "开源证券", "evidence_id": hdr_id},
                        {"name": "metric", "value": "营业利润", "evidence_id": body_id},
                        {"name": "period", "value": "2025E", "evidence_id": body_id},
                        {"name": "value", "value": "69", "evidence_id": body_id},
                        {"name": "unit", "value": "百万元", "evidence_id": body_id},
                    ],
                    "replaces": None,
                }
                return Reply(
                    content=json.dumps({"records": [rec]}, ensure_ascii=False),
                    input_tokens=150,
                    output_tokens=60,
                )
            return Reply(content=json.dumps({"records": []}), input_tokens=80, output_tokens=10)

        # Verification step
        records = user_payload["records"]
        assessments = [
            {
                "record_id": item["record"]["record_id"],
                "fields": {
                    fname: {
                        "verdict": "supported",
                        "reason": "Verified via Page 1 anchor + schedule",
                    }
                    for fname in item["record"]["fields"]
                },
            }
            for item in records
        ]
        return Reply(
            content=json.dumps({"assessments": assessments}, ensure_ascii=False),
            input_tokens=120,
            output_tokens=50,
        )


def test_page_1_header_anchor_injected_and_supported_in_pipeline(tmp_path: Path) -> None:
    doc_path = tmp_path / "research_4p.txt"
    pages = [
        "大位科技（600589.SH）首次覆盖报告\n数据来源：开源证券研究所",
        "目录与投资逻辑概述",
        "行业算力需求分析",
        "附录利润表（百万元）\n2025E 营业利润 69",
    ]
    doc_path.write_text("\f".join(pages), encoding="utf-8")
    transport = _PipelineAnchorTransport()
    result = run_pipeline(
        doc_path,
        task=_make_task("抽取大位科技2025E营业利润预测", "research"),
        output_dir=tmp_path / "run",
        model="qwen-plus",
        transport=transport,
        target_subjects=("大位科技",),
    )
    assert transport.seen_header_anchors_on_batch2 is True
    assert result["status"] == "COMPLETED"
    assert len(result["records"]) == 1
    rec = result["records"][0]
    assert rec["issues"] == []
    assert rec["fields"]["subject"]["evidence"]["physical_page"] == 1
    assert rec["fields"]["value"]["evidence"]["physical_page"] == 4
    assert rec["fields"]["value"]["normalized_value"] == "69000000"


def test_cross_document_evidence_id_reuse_rejected(tmp_path: Path) -> None:
    doc_a_path = tmp_path / "doc_a.txt"
    doc_b_path = tmp_path / "doc_b.txt"
    doc_a_path.write_text(
        "甲科技股份有限公司（600001.SH）研报\f附录：2025E 营业利润 80 百万元", encoding="utf-8"
    )
    doc_b_path.write_text(
        "乙制造股份有限公司（600002.SH）研报\f附录：2025E 营业利润 50 百万元", encoding="utf-8"
    )

    store_a = EvidenceStore(Document(doc_a_path))
    store_b = EvidenceStore(Document(doc_b_path))
    hdr_a = store_a.expose_header_anchors()[0]["evidence_id"]
    _ = store_b.expose_header_anchors()
    body_b = store_b.expose(2)[0]["evidence_id"]

    with pytest.raises(ValueError, match="UNKNOWN_OR_UNSEEN_EVIDENCE_ID"):
        resolve_record(
            {
                "record_type": "earnings_forecast",
                "fields": [
                    {"name": "subject", "value": "甲科技股份有限公司", "evidence_id": hdr_a},
                    {"name": "institution", "value": "乙制造股份有限公司", "evidence_id": body_b},
                ],
            },
            store_b,
        )


def test_middle_page_stitching_and_peer_hijack_blocked(tmp_path: Path) -> None:
    doc_path = tmp_path / "peer_hijack.txt"
    pages = [
        "大位科技（600589.SH）首次覆盖报告\n开源证券研究所",
        "竞争格局：本页提及万国数据与世纪互联等同行公司。",
        "可比公司估值表（亿元）：宝信软件（600845.SH） 2025E 归母净利润 30.50 亿元",
        "子公司披露：参股公司杭州云算科技有限公司2025E营业利润 12 百万元",
    ]
    doc_path.write_text("\f".join(pages), encoding="utf-8")
    doc = Document(doc_path)

    # Counterexample 1: Citing middle page 2 (not Page 1) for subject while value cites Page 4
    draft_mid = DraftRecord.model_validate(
        {
            "record_type": "earnings_forecast",
            "fields": {
                "subject": {"value": "万国数据", "page": 2, "quote": pages[1]},
                "institution": {"value": "开源证券", "page": 1, "quote": pages[0]},
                "metric": {"value": "营业利润", "page": 4, "quote": pages[3]},
                "period": {"value": "2025E", "page": 4, "quote": pages[3]},
                "value": {"value": "12", "page": 4, "quote": pages[3]},
                "unit": {"value": "百万元", "page": 4, "quote": pages[3]},
            },
        }
    )
    rec_mid = ground_record(draft_mid, doc, "research")
    assert "CROSS_PAGE_ANCHOR_NOT_PAGE_1:subject" in rec_mid.issues

    # Counterexample 2: Hijacking Page 3 peer valuation row under Page 1 subject 大位科技
    draft_peer = DraftRecord.model_validate(
        {
            "record_type": "earnings_forecast",
            "fields": {
                "subject": {"value": "大位科技", "page": 1, "quote": pages[0]},
                "institution": {"value": "开源证券", "page": 1, "quote": pages[0]},
                "metric": {"value": "归母净利润", "page": 3, "quote": pages[2]},
                "period": {"value": "2025E", "page": 3, "quote": pages[2]},
                "value": {"value": "30.50", "page": 3, "quote": pages[2]},
                "unit": {"value": "亿元", "page": 3, "quote": pages[2]},
            },
        }
    )
    rec_peer = ground_record(draft_peer, doc, "research", target_subjects=("大位科技",))
    assert "CROSS_PAGE_SUBJECT_CONFLICT:subject" in rec_peer.issues

    # Counterexample 3: Hijacking Page 4 subsidiary row under Page 1 subject 大位科技
    draft_sub = DraftRecord.model_validate(
        {
            "record_type": "earnings_forecast",
            "fields": {
                "subject": {"value": "大位科技", "page": 1, "quote": pages[0]},
                "institution": {"value": "开源证券", "page": 1, "quote": pages[0]},
                "metric": {"value": "营业利润", "page": 4, "quote": pages[3]},
                "period": {"value": "2025E", "page": 4, "quote": pages[3]},
                "value": {"value": "12", "page": 4, "quote": pages[3]},
                "unit": {"value": "百万元", "page": 4, "quote": pages[3]},
            },
        }
    )
    rec_sub = ground_record(draft_sub, doc, "research", target_subjects=("大位科技",))
    assert "CROSS_PAGE_SUBJECT_CONFLICT:subject" in rec_sub.issues


def test_distinct_metric_substitution_flagged_and_superseded(tmp_path: Path) -> None:
    doc_path = tmp_path / "metric_guard.txt"
    p1 = (
        "盛德鑫泰（300881.SZ）深度报告 东海证券\n"
        "摘要表：2025E 归母净利润 239.94 百万元，2026E 归母净利润 275.85 百万元"
    )
    p2 = "附录利润表（百万元）：2025E 营业利润 278.00"
    doc_path.write_text(f"{p1}\f{p2}", encoding="utf-8")
    doc = Document(doc_path)

    bad_draft = DraftRecord.model_validate(
        {
            "record_type": "earnings_forecast",
            "fields": {
                "subject": {"value": "盛德鑫泰", "page": 1, "quote": p1},
                "institution": {"value": "东海证券", "page": 1, "quote": p1},
                "metric": {"value": "营业利润", "page": 1, "quote": p1},
                "period": {"value": "2025E", "page": 1, "quote": p1},
                "value": {"value": "275.85", "page": 1, "quote": p1},
                "unit": {"value": "百万元", "page": 1, "quote": p1},
            },
        }
    )
    bad_rec = ground_record(bad_draft, doc, "research")
    assert "METRIC_NOT_IN_SOURCE:metric" in bad_rec.issues


def test_pdf_narrow_wrapped_table_cell_geometry_and_strict_numeric_readback(tmp_path: Path) -> None:
    pdf_path = _write_narrow_wrapped_table_pdf(tmp_path / "narrow_pledge.pdf")
    doc = Document(pdf_path)
    raw_only = doc.page(1)[: doc.raw_page_lengths[0]]
    # Confirm horizontal line extraction interleaved the narrow wrapped columns
    assert "AgriBankCorpWuhanJiangAnSubbranch" not in raw_only.replace("\n", "").replace(" ", "")

    store = EvidenceStore(doc)
    exposed = store.expose(1)
    prose_block = next(b for b in exposed if "kind" not in b)
    cell_blocks = [b for b in exposed if b.get("kind") == "table_cell_geometry"]
    assert len(cell_blocks) >= 1
    cell_block = cell_blocks[0]
    assert len(cell_block["bbox"]) == 4
    assert 0.0 <= cell_block["bbox"][0] < cell_block["bbox"][2] <= 1.0
    assert 0.0 <= cell_block["bbox"][1] < cell_block["bbox"][3] <= 1.0

    draft = resolve_record(
        {
            "record_type": "pledge",
            "fields": [
                {
                    "name": "subject",
                    "value": "SubjectCorp Ltd",
                    "evidence_id": prose_block["evidence_id"],
                },
                {
                    "name": "pledgor",
                    "value": "ZallSmartHoldingsLtd",
                    "evidence_id": cell_block["evidence_id"],
                },
                {
                    "name": "pledgee",
                    "value": "AgriBankCorpWuhanJiangAnSubbranch",
                    "evidence_id": cell_block["evidence_id"],
                },
                {
                    "name": "event_status",
                    "value": "CompletedPledge",
                    "evidence_id": prose_block["evidence_id"],
                },
                {"name": "shares", "value": "500,000", "evidence_id": cell_block["evidence_id"]},
                {"name": "unit", "value": "股", "evidence_id": prose_block["evidence_id"]},
                {"name": "proportion", "value": "0.25%", "evidence_id": cell_block["evidence_id"]},
            ],
        },
        store,
    )
    # Drop shares/unit here to test ASCII wrapped cell quotes + proportion % normalization
    draft_cn = DraftRecord.model_validate(
        {
            **draft.model_dump(mode="json"),
            "fields": {
                k: v
                for k, v in draft.model_dump(mode="json")["fields"].items()
                if k not in {"shares", "unit"}
            },
        }
    )
    rec = ground_record(draft_cn, doc, "announcement")
    assert rec.issues == ()
    pledgee_ev = rec.fields["pledgee"].evidence
    assert pledgee_ev is not None
    assert pledgee_ev.bbox is not None
    assert pledgee_ev.section_id.startswith("agent_page_1_table_1")
    assert doc.page(1)[pledgee_ev.char_start : pledgee_ev.char_end] == pledgee_ev.verbatim_quote
    assert rec.fields["proportion"].normalized_value == Decimal("0.25")

    # Partial numeric substring ('500' inside '500,000') must STILL be rejected!
    partial_num_draft = resolve_record(
        {
            "record_type": "pledge",
            "fields": [
                {
                    "name": "subject",
                    "value": "SubjectCorp Ltd",
                    "evidence_id": prose_block["evidence_id"],
                },
                {
                    "name": "pledgor",
                    "value": "ZallSmartHoldingsLtd",
                    "evidence_id": cell_block["evidence_id"],
                },
                {
                    "name": "event_status",
                    "value": "CompletedPledge",
                    "evidence_id": prose_block["evidence_id"],
                },
                {"name": "shares", "value": "500", "evidence_id": cell_block["evidence_id"]},
            ],
        },
        store,
    )
    bad_num_rec = ground_record(partial_num_draft, doc, "announcement")
    assert "NUMERIC_TOKEN_NOT_IN_SOURCE:shares" in bad_num_rec.issues
