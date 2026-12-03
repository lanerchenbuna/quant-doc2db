"""Adversarial and historical-audit tests for Scorer v3 before AG4b inference."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from scripts.agent import benchmark_v3 as v3

from quant_doc2db.agent.source import Document


def _literal(aliases: list[str], **extra: Any) -> dict[str, Any]:
    return {"aliases": aliases, "normalized_numbers": [], "all_groups": [], **extra}


def test_v3_ticker_and_corporate_suffix_aliases_match_while_sku_and_line_item_fail() -> None:
    spec_pousheng = _literal(["宝胜国际"])
    assert v3.field_matches_v3("subject", {"value": "宝胜国际（03813.HK）"}, spec_pousheng)
    assert v3.field_matches_v3("subject", {"value": "宝胜国际 (3813 HK)"}, spec_pousheng)

    spec_tobacco = _literal(["中烟香港"])
    assert v3.field_matches_v3("subject", {"value": "中烟香港 (6055 HK)"}, spec_tobacco)

    spec_gz = _literal(["广州酒家"])
    assert v3.field_matches_v3("subject", {"value": "广州酒家集团股份有限公司"}, spec_gz)

    # Product SKU and accounting line item must NEVER match company aliases!
    spec_huawei = _literal(["华为", "华为公司"])
    assert not v3.field_matches_v3("subject", {"value": "华为擎云 HM940"}, spec_huawei)
    assert not v3.field_matches_v3("subject", {"value": "长期借款"}, _literal(["长期借款"]))
    assert not v3.field_matches_v3("institution", {"value": "本研报"}, _literal(["华泰研究"]))


def test_v3_cross_field_context_groups_accept_non_redundant_sibling_phrasing() -> None:
    # Real AG3 audit case: concept='汽车召回', relationship='实施主体'
    rel_spec = {
        "aliases": [],
        "normalized_numbers": [],
        "all_groups": [],
        "forbidden": ["未召回", "否认召回"],
        "context_groups": [
            {
                "fields": ["concept", "relationship"],
                "all_groups": [["召回"], ["实施", "主体", "备案", "宣布"]],
            }
        ],
    }
    good_rec = {
        "fields": {
            "subject": {"value": "丰田汽车(中国)投资有限公司"},
            "concept": {"value": "汽车召回"},
            "relationship": {"value": "实施主体"},
        }
    }
    assert v3.record_field_matches_v3(good_rec, "relationship", rel_spec)

    contradicted = {
        "fields": {
            "subject": {"value": "丰田汽车(中国)投资有限公司"},
            "concept": {"value": "汽车召回"},
            "relationship": {"value": "否认召回实施主体"},
        }
    }
    assert not v3.record_field_matches_v3(contradicted, "relationship", rel_spec)

    missing_rel = {
        "fields": {
            "subject": {"value": "丰田汽车(中国)投资有限公司"},
            "concept": {"value": "汽车召回"},
        }
    }
    assert not v3.record_field_matches_v3(missing_rel, "relationship", rel_spec)


def test_v3_supported_grounded_record_wins_tie_over_earlier_unverified_duplicate(
    tmp_path: Path,
) -> None:
    # Real AG3 audit case: earlier broken duplicate vs later SUPPORTED record for same target
    text = "华泰研究预计中烟香港2025E归母净利润为916.9百万港元。"
    src = tmp_path / "doc.txt"
    src.write_text(text)
    doc = Document(src)

    gold = [
        {
            "id": "tobacco:forecast",
            "record_type": "earnings_forecast",
            "identity_fields": ["subject", "period"],
            "fields": {
                "subject": _literal(["中烟香港"]),
                "institution": _literal(["华泰研究"]),
                "metric": _literal(["归母净利润"]),
                "period": _literal(["2025E"]),
                "value": {"aliases": [], "normalized_numbers": ["916900000"], "all_groups": []},
                "unit": _literal(["百万港元"]),
            },
        }
    ]

    ev = {
        "physical_page": 1,
        "char_start": 0,
        "char_end": len(text),
        "verbatim_quote": text,
        "document_version_id": str(doc.document_id),
    }
    unverified_early = {
        "record_id": "early_broken",
        "record_type": "earnings_forecast",
        "issues": ["LITERAL_VALUE_NOT_IN_SOURCE:institution"],
        "fields": {
            "subject": {"value": "中烟香港", "evidence": ev},
            "institution": {"value": "华泰研究", "evidence": ev},
            "metric": {"value": "归母净利润", "evidence": ev},
            "period": {"value": "2025年", "evidence": ev},
            "value": {"value": "916.9", "evidence": ev},
            "unit": {"value": "百万港元", "evidence": ev},
        },
    }
    supported_later = {
        "record_id": "later_supported",
        "record_type": "earnings_forecast",
        "issues": [],
        "fields": {
            "subject": {"value": "中烟香港 (6055 HK)", "evidence": ev},
            "institution": {"value": "华泰研究", "evidence": ev},
            "metric": {"value": "归母净利润", "evidence": ev},
            "period": {"value": "2025E", "evidence": ev},
            "value": {"value": "916.9", "evidence": ev},
            "unit": {"value": "百万港元", "evidence": ev},
        },
    }
    checks = {
        "early_broken": {"record_id": "early_broken", "status": "NEEDS_REVIEW"},
        "later_supported": {"record_id": "later_supported", "status": "SUPPORTED"},
    }
    assigned = v3.match_records_v3(gold, [unverified_early, supported_later], checks, doc)
    assert assigned == {0: 1}  # Selects index 1 (SUPPORTED), NOT index 0!


def test_v3_freeze_gate_blocks_unreviewed_online_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(v3, "ROOT", tmp_path)
    suite = tmp_path / "benchmarks/ag4b"
    suite.mkdir(parents=True)
    proto = suite / "protocol.json"
    proto.write_text('{"experiment_budget":{"calls":10,"tokens":10000}}')
    freeze_data = {
        "files": {
            "benchmarks/ag4b/protocol.json": hashlib.sha256(proto.read_bytes()).hexdigest(),
        }
    }
    (suite / "freeze.json").write_text(json.dumps(freeze_data))

    # Missing human_review.json blocks online run!
    with pytest.raises(ValueError, match="MISSING_HUMAN_REVIEW_JSON"):
        v3.validate_freeze_v3(suite, require_human_review=True)

    # Zero confirmed fields blocks online run!
    (suite / "human_review.json").write_text('{"reviewer_type":"human","confirmed_fields_count":0}')
    with pytest.raises(ValueError, match="HUMAN_REVIEW_NOT_CONFIRMED"):
        v3.validate_freeze_v3(suite, require_human_review=True)

    # Non-zero human confirmation passes!
    (suite / "human_review.json").write_text('{"reviewer_type":"human","confirmed_fields_count":8}')
    assert v3.validate_freeze_v3(suite, require_human_review=True)["files"]
