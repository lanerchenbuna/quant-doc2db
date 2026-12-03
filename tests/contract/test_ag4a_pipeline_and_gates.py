"""AG4a contract tests: fixed pipeline, targeted repair, and P0 semantic/version gates."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from quant_doc2db import AgentTask, run_agent, run_pipeline
from quant_doc2db.agent.ledger import ResearchLedger
from quant_doc2db.agent.model import ModelSession, Reply
from quant_doc2db.agent.pipeline import page_batches
from quant_doc2db.agent.runtime import ResearchAgent
from quant_doc2db.agent.source import Document
from quant_doc2db.agent.verification import ground_record, verify_records
from quant_doc2db.cli import main
from quant_doc2db.contracts.agent import AgentRun, DraftRecord


def make_task(**kwargs: Any) -> AgentTask:
    return AgentTask(
        objective="抽取目标公司的财报解释、公告事件、研报预测或新闻概念",
        source_ref="synthetic:ag4a",
        received_at=datetime(2026, 1, 2, tzinfo=UTC),
        public_available_at=datetime(2026, 1, 1, tzinfo=UTC),
        **kwargs,
    )


def make_draft(
    record_type: str,
    fields: dict[str, str],
    quote: str,
    *,
    page: int = 1,
    replaces: str | None = None,
) -> DraftRecord:
    payload: dict[str, Any] = {
        "record_type": record_type,
        "fields": {k: {"value": v, "page": page, "quote": quote} for k, v in fields.items()},
        "replaces": replaces,
    }
    return DraftRecord.model_validate_json(json.dumps(payload))


# --- P0 Gate 1: Entity Role & Target Subject Validation ---


@pytest.mark.parametrize(
    "record_type,kind,text,fields,expected_issue",
    [
        (
            "mda_driver",
            "financial",
            "长期借款较期初增长85.25%，主要系取得股份回购专项贷款所致。",
            {
                "subject": "长期借款",
                "metric": "长期借款",
                "direction": "positive",
                "driver": "取得股份回购专项贷款所致",
            },
            "ENTITY_ROLE_CONFUSION:subject",
        ),
        (
            "mda_driver",
            "financial",
            "经营活动产生的现金流量净额变动主要系销售回款增加所致。",
            {
                "subject": "经营活动产生的现金流量净额",
                "metric": "销售回款",
                "direction": "positive",
                "driver": "销售回款增加所致",
            },
            "ENTITY_ROLE_CONFUSION:subject",
        ),
        (
            "concept",
            "news",
            "华为擎云 HM940 搭载系统级AI助手小艺，支持问答摘要能力。",
            {
                "subject": "华为擎云 HM940",
                "concept": "人工智能",
                "relationship": "搭载系统级AI助手小艺",
            },
            "ENTITY_ROLE_CONFUSION:subject",
        ),
        (
            "news_sentiment",
            "news",
            "华为发布首款鸿蒙商用笔记本电脑华为擎云 HM940，擎云星河计划也正式启动。",
            {
                "subject": "华为发布首款鸿蒙商用笔记本电脑华为擎云 HM940，擎云星河计划也正式启动",
                "sentiment": "positive",
                "reason": "正式启动商用计划",
            },
            "ENTITY_ROLE_CONFUSION:subject",
        ),
        (
            "rating",
            "research",
            "本研报给予中烟香港买入评级。",
            {"subject": "中烟香港", "institution": "本研报", "rating": "买入"},
            "ENTITY_ROLE_CONFUSION:institution",
        ),
        (
            "news_sentiment",
            "news",
            "公司产品销量增长。",
            {"subject": "公司", "sentiment": "positive", "reason": "产品销量增长"},
            "ENTITY_ROLE_CONFUSION:subject",
        ),
    ],
)
def test_p0_entity_role_confusion_rejected(
    tmp_path: Path,
    record_type: str,
    kind: Any,
    text: str,
    fields: dict[str, str],
    expected_issue: str,
) -> None:
    source = tmp_path / "doc.txt"
    source.write_text(text)
    record = ground_record(make_draft(record_type, fields, text), Document(source), kind)
    assert expected_issue in record.issues


@pytest.mark.parametrize(
    "subject,targets,kind,ok",
    [
        ("广州酒家集团股份有限公司", ("广州酒家",), "financial", True),
        ("公司", ("广州酒家",), "financial", True),
        ("宝胜国际（03813.HK）", ("宝胜国际",), "research", True),
        ("中烟香港 (6055 HK)", ("中烟香港",), "research", True),
        ("*ST围海", ("围海股份", "浙江省围海建设集团股份有限公司"), "announcement", True),
        ("华为公司", ("华为",), "news", True),
        ("丰田汽车(中国)投资有限公司", ("华为",), "news", False),
    ],
)
def test_p0_target_subjects_enforced_with_legal_aliases(
    tmp_path: Path, subject: str, targets: tuple[str, ...], kind: Any, ok: bool
) -> None:
    text = (
        f"{subject}因海外需求旺盛导致营业收入增长；"
        f"华泰证券给予{subject}买入评级；{subject}推出人工智能平台。"
    )
    source = tmp_path / "doc.txt"
    source.write_text(text)
    if kind == "financial":
        draft = make_draft(
            "mda_driver",
            {
                "subject": subject,
                "metric": "营业收入",
                "direction": "positive",
                "driver": "海外需求旺盛",
            },
            text,
        )
    elif kind == "research":
        draft = make_draft(
            "rating", {"subject": subject, "institution": "华泰证券", "rating": "买入"}, text
        )
    elif kind == "announcement":
        draft = make_draft(
            "control_change",
            {
                "subject": subject,
                "previous_controller": "华泰证券",
                "new_controller": "华泰证券",
                "event_status": "拟",
            },
            text + "拟",
        )
        source.write_text(text + "拟")
    else:
        draft = make_draft(
            "concept",
            {"subject": subject, "concept": "人工智能", "relationship": "推出人工智能平台"},
            text,
        )
    record = ground_record(draft, Document(source), kind, target_subjects=targets)
    assert ("TARGET_SUBJECT_MISMATCH:subject" not in record.issues) is ok
    if ok:
        assert not record.issues


def test_semantic_reviewer_receives_task_objective_and_target_subjects(tmp_path: Path) -> None:
    text = "华泰研究给予中烟香港买入评级。"
    source = tmp_path / "doc.txt"
    source.write_text(text)
    doc = Document(source)
    rec = ground_record(
        make_draft(
            "rating", {"subject": "中烟香港", "institution": "华泰研究", "rating": "买入"}, text
        ),
        doc,
        "research",
        target_subjects=("中烟香港",),
    )
    captured: dict[str, Any] = {}

    class SpyTransport:
        def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply:
            captured.update(request["input"])
            return Reply(
                json.dumps(
                    {
                        "assessments": [
                            {
                                "record_id": rec.record_id,
                                "fields": {
                                    k: {"verdict": "supported", "reason": "Matches target"}
                                    for k in rec.fields
                                },
                            }
                        ]
                    }
                ),
                40,
                20,
                True,
            )

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    session = ModelSession(SpyTransport(), run_dir, make_task(), model="fixture")
    checks = verify_records(
        [rec], doc, session, objective="只抽取中烟香港评级", target_subjects=("中烟香港",)
    )
    assert checks[rec.record_id].status == "SUPPORTED"
    assert captured["task_objective"] == "只抽取中烟香港评级"
    assert captured["target_subjects"] == ["中烟香港"]


# --- P0 Gate 2: Disclosed Explanation vs Raw Table Arithmetic Inference ---


def test_p0_table_difference_inference_rejected_while_disclosed_reason_passes(
    tmp_path: Path,
) -> None:
    cashflow_table = (
        "广州酒家集团股份有限公司2025年第一季度报告\n"
        "支付给职工及为职工支付的现金 236,391,798.20 239,236,901.21\n"
        "支付其他与经营活动有关的现金 147,127,326.78 110,425,744.04\n"
        "经营活动产生的现金流量净额 -45,176,297.26 122,488,541.81\n"
    )
    mda_disclosure = (
        "广州酒家集团股份有限公司2025年第一季度报告\n"
        "项目名称 变动比例（%） 主要原因\n"
        "经营活动产生的现金流量净额 -136.88 主要系支付供应商货款及承兑汇票增加3,018.50万元所致。\n"
    )
    source = tmp_path / "report.txt"
    source.write_text(cashflow_table + "\f" + mda_disclosure)
    doc = Document(source)

    inferred = ground_record(
        make_draft(
            "mda_driver",
            {
                "subject": "广州酒家集团股份有限公司",
                "metric": "经营活动产生的现金流量净额",
                "direction": "negative",
                "driver": (
                    "支付其他与经营活动有关的现金增加36,701,582.74元，"
                    "支付职工现金减少2,845,103.01元。"
                ),
            },
            cashflow_table,
            page=1,
        ),
        doc,
        "financial",
    )
    assert "UNPRINTED_NUMERIC_CLAIM:driver" in inferred.issues
    assert "CAUSAL_BASIS_NOT_IN_QUOTE:driver" in inferred.issues

    raw_bs_no_cue = ground_record(
        make_draft(
            "mda_driver",
            {
                "subject": "广州酒家集团股份有限公司",
                "metric": "经营活动产生的现金流量净额",
                "direction": "negative",
                "driver": "本期支付职工现金规模较高",
            },
            cashflow_table,
            page=1,
        ),
        doc,
        "financial",
    )
    assert "CAUSAL_BASIS_NOT_IN_QUOTE:driver" in raw_bs_no_cue.issues

    disclosed = ground_record(
        make_draft(
            "mda_driver",
            {
                "subject": "广州酒家集团股份有限公司",
                "metric": "经营活动产生的现金流量净额",
                "direction": "negative",
                "driver": "主要系支付供应商货款及承兑汇票增加3,018.50万元所致",
            },
            mda_disclosure,
            page=2,
        ),
        doc,
        "financial",
    )
    assert not disclosed.issues


# --- P0 Gate 3: Candidate Slot Versioning, Deduplication & Conflict Preservation ---


def test_p0_slot_deduplication_auto_supersede_and_conflict_flagging(tmp_path: Path) -> None:
    p1 = "围海股份签署供水改造合同，金额155,930,014元。"
    p2 = (
        "浙江省围海建设集团股份有限公司签署供水改造合同，"
        "金额155,930,014元；另披露金额200,000,000元。"
    )
    source = tmp_path / "contract.txt"
    source.write_text(p1 + "\f" + p2)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    agent = ResearchAgent(
        Document(source),
        make_task(kind="announcement"),
        ModelSession(None, run_dir, make_task(), model="fixture"),
    )

    # 1. Broken draft (stripped commas -> NUMERIC_TOKEN_NOT_IN_SOURCE)
    broken = make_draft(
        "material_contract",
        {
            "subject": "围海股份",
            "contract_subject": "供水改造合同",
            "event_status": "签署",
            "amount": "155930014",
            "unit": "元",
        },
        p1,
        page=1,
    )
    first_add = agent.add((broken,))
    broken_id = first_add["created"][0]["record_id"]
    assert "NUMERIC_TOKEN_NOT_IN_SOURCE:amount" in agent.active()[0].issues

    # 2. Clean candidate in same slot WITHOUT explicit `replaces` -> auto-supersedes broken draft!
    clean = make_draft(
        "material_contract",
        {
            "subject": "浙江省围海建设集团股份有限公司",
            "contract_subject": "供水改造合同",
            "event_status": "签署",
            "amount": "155,930,014",
            "unit": "元",
        },
        p2,
        page=2,
    )
    second_add = agent.add((clean,))
    clean_id = second_add["created"][0]["record_id"]
    assert len(agent.active()) == 1
    assert agent.active()[0].record_id == clean_id
    assert agent.active()[0].replaces == broken_id
    assert len(agent.records) == 2

    # 3. Noisy/redundant duplicate arriving later -> deduplicated, clean record stays active!
    dup_add = agent.add((broken,))
    assert dup_add["created"] == []
    assert dup_add["deduplicated_against"] == [clean_id]
    assert [r.record_id for r in agent.active()] == [clean_id]

    # 4. Genuine clean value conflict (200M vs 155.93M) without `replaces` -> BOTH kept & flagged!
    conflicting = make_draft(
        "material_contract",
        {
            "subject": "浙江省围海建设集团股份有限公司",
            "contract_subject": "供水改造合同",
            "event_status": "签署",
            "amount": "200,000,000",
            "unit": "元",
        },
        p2,
        page=2,
    )
    conflict_add = agent.add((conflicting,))
    assert "conflicting_record_ids" in conflict_add
    assert len(agent.active()) == 2
    for active_rec in agent.active():
        assert any(i.startswith("CONFLICTING_DUPLICATE_CANDIDATE:") for i in active_rec.issues)


def test_p0_pledge_and_release_by_same_shareholder_coexist_without_conflict(
    tmp_path: Path,
) -> None:
    text = "透景生命股东姚见儿本次新增质押7,100,000股，同时解除质押5,210,000股。"
    source = tmp_path / "pledge.txt"
    source.write_text(text)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    agent = ResearchAgent(
        Document(source),
        make_task(kind="announcement"),
        ModelSession(None, run_dir, make_task(), model="fixture"),
    )
    new_pledge = make_draft(
        "pledge",
        {
            "subject": "透景生命",
            "pledgor": "姚见儿",
            "event_status": "新增质押",
            "shares": "7,100,000",
            "unit": "股",
        },
        text,
    )
    release_pledge = make_draft(
        "pledge",
        {
            "subject": "透景生命",
            "pledgor": "姚见儿",
            "event_status": "解除质押",
            "shares": "5,210,000",
            "unit": "股",
        },
        text,
    )
    agent.add((new_pledge, release_pledge))
    assert len(agent.active()) == 2
    assert all(not r.issues for r in agent.active())


# --- Productized Fixed Pipeline + Targeted Repair + Replay ---


class ScriptedPipelineTransport:
    """Simulates multi-batch extraction with one clean record and one repairable record."""

    def __init__(self) -> None:
        self.extract_calls = 0
        self.saw_repair_feedback = False

    def complete(self, request: dict[str, Any], image: bytes | None = None) -> Reply:
        purpose = request["purpose"]
        inp = request["input"]
        if purpose == "extract":
            self.extract_calls += 1
            blocks = inp["source_pages"][0]["evidence_blocks"]
            bid = blocks[0]["evidence_id"]
            if inp["repair_candidates"]:
                self.saw_repair_feedback = bool(inp["repair_feedback"])
                bad_id = inp["repair_candidates"][0]["record_id"]
                return Reply(
                    json.dumps(
                        {
                            "records": [
                                {
                                    "record_type": "earnings_forecast",
                                    "replaces": bad_id,
                                    "fields": [
                                        {
                                            "name": "subject",
                                            "value": "宝胜国际",
                                            "evidence_id": bid,
                                        },
                                        {
                                            "name": "institution",
                                            "value": "国信证券",
                                            "evidence_id": bid,
                                        },
                                        {"name": "metric", "value": "净利润", "evidence_id": bid},
                                        {"name": "period", "value": "2025E", "evidence_id": bid},
                                        {"name": "value", "value": "492", "evidence_id": bid},
                                        {"name": "unit", "value": "百万元", "evidence_id": bid},
                                    ],
                                }
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    80,
                    40,
                    True,
                )
            page_num = inp["source_pages"][0]["page"]
            if page_num == 1:
                return Reply(
                    json.dumps(
                        {
                            "records": [
                                {
                                    "record_type": "rating",
                                    "fields": [
                                        {
                                            "name": "subject",
                                            "value": "宝胜国际",
                                            "evidence_id": bid,
                                        },
                                        {
                                            "name": "institution",
                                            "value": "国信证券",
                                            "evidence_id": bid,
                                        },
                                        {"name": "rating", "value": "优于大市", "evidence_id": bid},
                                    ],
                                }
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    60,
                    30,
                    True,
                )
            # Batch 2 initially outputs ambiguous unit '百万' -> UNIT_SCALE_UNVERIFIED:value
            return Reply(
                json.dumps(
                    {
                        "records": [
                            {
                                "record_type": "earnings_forecast",
                                "fields": [
                                    {"name": "subject", "value": "宝胜国际", "evidence_id": bid},
                                    {
                                        "name": "institution",
                                        "value": "国信证券",
                                        "evidence_id": bid,
                                    },
                                    {"name": "metric", "value": "净利润", "evidence_id": bid},
                                    {"name": "period", "value": "2025E", "evidence_id": bid},
                                    {"name": "value", "value": "492", "evidence_id": bid},
                                    {"name": "unit", "value": "百万", "evidence_id": bid},
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                60,
                30,
                True,
            )
        assert purpose == "verify"
        return Reply(
            json.dumps(
                {
                    "assessments": [
                        {
                            "record_id": item["record"]["record_id"],
                            "fields": {
                                k: {"verdict": "supported", "reason": "Verified from source"}
                                for k in item["record"]["fields"]
                            },
                        }
                        for item in inp["records"]
                    ]
                }
            ),
            50,
            25,
            True,
        )


def test_productized_pipeline_targeted_repair_publish_and_cli_replay(tmp_path: Path) -> None:
    pages = [
        "国信证券给予宝胜国际优于大市评级。" + "填充文本。" * 100,
        "封面目录补充说明。" * 80,
        "摘要说明。" * 80,
        "国信证券预计宝胜国际2025E净利润为492百万元（单位：百万、百万元）。",
    ]
    source = tmp_path / "research.txt"
    source.write_text("\f".join(pages))
    doc = Document(source)
    assert page_batches(doc) == [(1, 2, 3), (4,)]

    transport = ScriptedPipelineTransport()
    sqlite_path = tmp_path / "ledger.sqlite"
    ledger = ResearchLedger(sqlite_path)
    job = make_task(kind="research", allow_publish=True)
    result = run_pipeline(
        source,
        task=job,
        output_dir=tmp_path / "pipeline-run",
        model="fixture",
        transport=transport,
        ledger=ledger,
        target_subjects=("宝胜国际",),
    )
    ledger.close()

    assert transport.saw_repair_feedback is True
    assert result["status"] == "COMPLETED"
    assert result["stop_reason"] == "PIPELINE_COMPLETED"
    assert len(result["records"]) == 2
    assert len(result["all_versions"]) == 3  # rating + broken forecast + repaired forecast
    assert len(result["published"]) == 2
    AgentRun.model_validate_json(json.dumps(result))

    # CLI offline replay detects mode="pipeline" + target_subjects and matches with 0 live calls.
    code = main(
        [
            "agent",
            "replay",
            str(tmp_path / "pipeline-run"),
            "--output-dir",
            str(tmp_path / "pipeline-replay"),
        ]
    )
    assert code == 0
    replayed = json.loads((tmp_path / "pipeline-replay/result.json").read_bytes())
    assert replayed["live_calls"] == 0
    assert replayed["journal_sha256"] == result["journal_sha256"]

    # Mode mismatch on replay must fail fast.
    with pytest.raises(ValueError, match="REPLAY_MODE_MISMATCH"):
        run_agent(
            source,
            task=job,
            output_dir=tmp_path / "wrong-mode",
            model="fixture",
            replay_from=tmp_path / "pipeline-run",
            mode="agent",
            target_subjects=("宝胜国际",),
        )
    with pytest.raises(ValueError, match="INVALID_MAX_REPAIR_ROUNDS"):
        run_pipeline(
            source,
            task=job,
            output_dir=tmp_path / "bad-rounds",
            model="fixture",
            max_repair_rounds=5,
        )
