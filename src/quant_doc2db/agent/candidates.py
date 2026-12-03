"""Deterministic P0 semantic role, explanation basis, and candidate version slot gates."""

from __future__ import annotations

import re
from typing import Literal

from quant_doc2db.agent.normalization import compact_literal
from quant_doc2db.contracts.agent import DraftField, ExtractionRecord, RecordCheck, TaskKind
from quant_doc2db.extraction.grounding import numeric_token_in_text

ACCOUNTING_LINE_ITEMS = frozenset(
    {
        "营业收入",
        "营业总收入",
        "营业成本",
        "营业总成本",
        "营业利润",
        "利润总额",
        "净利润",
        "归母净利润",
        "归属于上市公司股东的净利润",
        "归属于母公司所有者的净利润",
        "归属于母公司股东的净利润",
        "扣非净利润",
        "归属于上市公司股东的扣除非经常性损益的净利润",
        "资产总计",
        "总资产",
        "负债合计",
        "总负债",
        "所有者权益合计",
        "股东权益合计",
        "归属于上市公司股东的所有者权益",
        "货币资金",
        "应收账款",
        "应收票据",
        "预付款项",
        "其他应收款",
        "存货",
        "合同资产",
        "在建工程",
        "固定资产",
        "无形资产",
        "商誉",
        "使用权资产",
        "短期借款",
        "长期借款",
        "应付账款",
        "应付票据",
        "合同负债",
        "预收款项",
        "应付职工薪酬",
        "应交税费",
        "其他应付款",
        "一年内到期的非流动负债",
        "租赁负债",
        "研发费用",
        "销售费用",
        "管理费用",
        "财务费用",
        "投资收益",
        "公允价值变动收益",
        "信用减值损失",
        "资产减值损失",
        "经营活动产生的现金流量净额",
        "投资活动产生的现金流量净额",
        "筹资活动产生的现金流量净额",
        "现金及现金等价物净增加额",
        "基本每股收益",
        "稀释每股收益",
        "加权平均净资产收益率",
    }
)

DOCUMENT_PLACEHOLDERS = frozenset(
    {
        "本研报",
        "该研报",
        "研报",
        "本报告",
        "该报告",
        "报告",
        "本文",
        "本篇",
        "本公告",
        "该公告",
        "公告",
        "本新闻",
        "该新闻",
        "不适用",
        "无",
        "未知",
    }
)

CORPORATE_OR_ORG_MARKERS = (
    "公司",
    "集团",
    "有限",
    "股份",
    "企业",
    "银行",
    "证券",
    "基金",
    "控股",
    "研究所",
    "研究院",
    "资本",
    "投资",
    "信托",
    "保险",
    "合伙",
    "inc",
    "corp",
    "ltd",
    "llc",
    "plc",
    "group",
    "holdings",
    "bank",
    "securities",
    "capital",
)

LEGAL_SUFFIXES = (
    "集团股份有限公司",
    "控股股份有限公司",
    "科技股份有限公司",
    "股份有限公司",
    "有限责任公司",
    "集团有限公司",
    "控股有限公司",
    "有限公司",
    "集团",
    "公司",
    "控股",
    "股份",
)

ISSUER_SELF_REFS = frozenset({"公司", "本公司", "本集团"})

TICKER_PAREN_RE = re.compile(
    r"\s*[（(]\s*(?:\d{4,6}(?:\.[A-Za-z]{2,4}|\s+[A-Za-z]{2,4})?|[A-Za-z]{1,6}(?:\.[A-Za-z]{1,4})?)\s*[)）]\s*$"
)
PRODUCT_SKU_RE = re.compile(r"[\u4e00-\u9fffA-Za-z]{2,}\s*[A-Za-z]{1,6}[- ]?\d{2,5}[A-Za-z0-9+-]*$")
SENTENCE_PUNCT_RE = re.compile(r"[，。；！？、：\n]")
EXPLANATION_NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+")
CAUSAL_DISCLOSURE_RE = re.compile(
    r"原因|主要系|主要因|系因|所致|由于|因为|因|影响|受益|更正|重述|差错|追溯|说明|变动|"
    r"导致|致使|拉动|推动|拖累|归因|because|due\s+to|driven\s+by|attributable\s+to|"
    r"primarily|reason|restat|correct",
    re.IGNORECASE,
)

EXPLANATION_FIELDS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "mda_driver": ("driver",),
    "restatement": ("reason",),
    "policy_change": ("change", "impact"),
    "earnings_guidance": ("reason",),
}

CAUSAL_BASIS_REQUIRED_BY_TYPE: dict[str, tuple[str, ...]] = {
    "mda_driver": ("driver",),
    "restatement": ("reason",),
}

CORE_BODY_FIELDS = frozenset(
    {
        "value",
        "amount",
        "shares",
        "proportion",
        "price",
        "lower",
        "upper",
        "driver",
        "reason",
        "change",
        "impact",
        "rating",
        "relationship",
        "new_controller",
        "contract_subject",
    }
)
PEER_TICKER_ENTITY_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z*]{2,24})\s*[（(]\s*"
    r"(?:\d{6}(?:\.[A-Za-z]{2})?|\d{4,5}\.HK|[A-Z]{2,5}\.[A-Z]{1,3})\s*[)）]"
)
FULL_CORP_ENTITY_RE = re.compile(
    r"(?:参股公司|控股子公司|全资子公司|子公司|孙公司)?"
    r"([\u4e00-\u9fff]{2,18}?(?:股份有限公司|有限责任公司|集团有限公司|有限公司))"
)
DISTINCT_METRIC_ANCHORS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("营业利润", ("营业利润",)),
    ("利润总额", ("利润总额", "税前利润", "除税前溢利")),
    ("毛利率", ("毛利率",)),
    ("净利率", ("净利率",)),
    ("扣非", ("扣非", "非经常性损益")),
    ("现金流", ("现金",)),
)


def strip_parenthetical_ticker(value: str) -> str:
    return TICKER_PAREN_RE.sub("", value.strip()).strip()


def canonical_entity_key(value: str) -> str:
    """Normalize legal suffixes and parenthetical stock codes for identity comparison only."""
    cleaned = compact_literal(strip_parenthetical_ticker(value)).casefold()
    for prefix in ("*st", "st"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix) + 1:
            cleaned = cleaned[len(prefix) :]
            break
    changed = True
    while changed:
        changed = False
        for suffix in LEGAL_SUFFIXES:
            if cleaned.endswith(suffix) and len(cleaned) > len(suffix) + 1:
                cleaned = cleaned[: -len(suffix)]
                changed = True
                break
    return cleaned


def is_product_model_sku(value: str) -> bool:
    core = strip_parenthetical_ticker(value)
    lowered = core.casefold()
    if any(marker in lowered for marker in CORPORATE_OR_ORG_MARKERS):
        return False
    return bool(PRODUCT_SKU_RE.search(core))


def validate_entity_roles(
    record_type: str,
    fields: dict[str, DraftField],
    kind: TaskKind,
    target_subjects: tuple[str, ...] = (),
) -> list[str]:
    """Deterministic entity-role and target-subject checks (P0 Gate 1)."""
    issues: list[str] = []
    effective_kind = kind
    if effective_kind == "auto":
        if record_type in {"financial_metric", "mda_driver", "policy_change", "restatement"}:
            effective_kind = "financial"
        elif record_type in {"pledge", "material_contract", "earnings_guidance", "control_change"}:
            effective_kind = "announcement"
        elif record_type in {"target_price", "rating", "earnings_forecast"}:
            effective_kind = "research"
        else:
            effective_kind = "news"

    subject_field = fields.get("subject")
    if subject_field and subject_field.value is not None:
        raw_subject = subject_field.value.strip()
        compact_subject = compact_literal(raw_subject)
        if compact_subject in DOCUMENT_PLACEHOLDERS:
            issues.append("ENTITY_ROLE_CONFUSION:subject")
        elif effective_kind in {"research", "news"} and compact_subject in ISSUER_SELF_REFS:
            issues.append("ENTITY_ROLE_CONFUSION:subject")
        elif compact_subject in ACCOUNTING_LINE_ITEMS:
            issues.append("ENTITY_ROLE_CONFUSION:subject")
        elif SENTENCE_PUNCT_RE.search(raw_subject) or len(raw_subject) > 80:
            issues.append("ENTITY_ROLE_CONFUSION:subject")
        elif is_product_model_sku(raw_subject):
            issues.append("ENTITY_ROLE_CONFUSION:subject")
        else:
            for sibling in ("metric", "policy", "concept"):
                other = fields.get(sibling)
                if (
                    other
                    and other.value is not None
                    and compact_literal(other.value) == compact_subject
                ):
                    issues.append("ENTITY_ROLE_CONFUSION:subject")
                    break

        if target_subjects and "ENTITY_ROLE_CONFUSION:subject" not in issues:
            if not subject_matches_targets(raw_subject, target_subjects, effective_kind):
                issues.append("TARGET_SUBJECT_MISMATCH:subject")

    institution_field = fields.get("institution")
    if institution_field and institution_field.value is not None:
        compact_inst = compact_literal(institution_field.value)
        if (
            compact_inst in DOCUMENT_PLACEHOLDERS
            or compact_inst in ISSUER_SELF_REFS
            or compact_inst in ACCOUNTING_LINE_ITEMS
        ):
            issues.append("ENTITY_ROLE_CONFUSION:institution")

    return issues


def subject_matches_targets(subject: str, target_subjects: tuple[str, ...], kind: TaskKind) -> bool:
    compact_subject = compact_literal(subject)
    if kind in {"financial", "announcement"} and compact_subject in ISSUER_SELF_REFS:
        return True
    subj_key = canonical_entity_key(subject)
    if not subj_key:
        return False
    for target in target_subjects:
        target_key = canonical_entity_key(target)
        if not target_key:
            continue
        if subj_key == target_key:
            return True
        # Corporate full name containing short issuer name (e.g. 浙江省围海建设 vs 围海),
        # never a product SKU (already filtered) or unrelated phrase.
        has_corp = any(
            m in s.casefold() for s in (subject, target) for m in CORPORATE_OR_ORG_MARKERS
        )
        short, long = (
            (subj_key, target_key) if len(subj_key) <= len(target_key) else (target_key, subj_key)
        )
        if has_corp and len(short) >= 2 and short in long:
            return True
    return False


def validate_explanation_grounding(record_type: str, fields: dict[str, DraftField]) -> list[str]:
    """Separate disclosed causal explanations from raw table arithmetic inference (P0 Gate 2)."""
    issues: list[str] = []
    for field_name in EXPLANATION_FIELDS_BY_TYPE.get(record_type, ()):
        field = fields.get(field_name)
        if not field or field.value_status != "observed" or field.value is None:
            continue
        for match in EXPLANATION_NUMBER_RE.finditer(field.value):
            if not numeric_token_in_text(match.group(0), field.quote):
                issues.append(f"UNPRINTED_NUMERIC_CLAIM:{field_name}")
                break
        if field_name in CAUSAL_BASIS_REQUIRED_BY_TYPE.get(record_type, ()):
            if not CAUSAL_DISCLOSURE_RE.search(field.quote):
                issues.append(f"CAUSAL_BASIS_NOT_IN_QUOTE:{field_name}")
    return issues


def validate_metric_grounding(record_type: str, fields: dict[str, DraftField]) -> list[str]:
    """Reject substituting another statement row (e.g. 归母净利润) for a distinct metric."""
    if record_type not in {"financial_metric", "earnings_forecast", "earnings_guidance"}:
        return []
    metric_field = fields.get("metric")
    if not metric_field or metric_field.value_status != "observed" or metric_field.value is None:
        return []
    compact_metric = compact_literal(metric_field.value)
    compact_quote = compact_literal(metric_field.quote)
    for trigger, required_any in DISTINCT_METRIC_ANCHORS:
        if trigger in compact_metric and not any(req in compact_quote for req in required_any):
            return ["METRIC_NOT_IN_SOURCE:metric"]
    return []


def validate_cross_page_header_anchor(record_type: str, fields: dict[str, DraftField]) -> list[str]:
    """Allow Page 1 header anchoring while blocking middle-page stitching and peer hijacking."""
    body_fields = [
        f for k, f in fields.items() if k in CORE_BODY_FIELDS and f.value_status == "observed"
    ]
    if not body_fields:
        return []
    body_pages = {f.page for f in body_fields}
    issues: list[str] = []

    for anchor_name in ("subject", "institution"):
        af = fields.get(anchor_name)
        if af is None or af.value_status != "observed" or af.value is None or af.page in body_pages:
            continue
        if af.page != 1:
            issues.append(f"CROSS_PAGE_ANCHOR_NOT_PAGE_1:{anchor_name}")
            continue

        if anchor_name == "subject":
            subj_raw = af.value.strip()
            subj_key = canonical_entity_key(subj_raw)
            inst_f = fields.get("institution")
            inst_key = (
                canonical_entity_key(inst_f.value) if inst_f and inst_f.value is not None else ""
            )
            allowed_other = {
                canonical_entity_key(fields[k].value)  # type: ignore[arg-type]
                for k in (
                    "pledgor",
                    "pledgee",
                    "counterparty",
                    "previous_controller",
                    "new_controller",
                )
                if fields.get(k) and fields[k].value is not None
            }
            conflict = False
            for bf in body_fields:
                if bf.page == 1:
                    continue
                for m in PEER_TICKER_ENTITY_RE.finditer(bf.quote):
                    peer_raw = m.group(1).strip()
                    peer_key = canonical_entity_key(peer_raw)
                    if (
                        peer_key
                        and peer_key not in ({subj_key, inst_key} | allowed_other)
                        and not subject_matches_targets(peer_raw, (subj_raw,), "research")
                    ):
                        conflict = True
                        break
                if conflict:
                    break
                if record_type in {
                    "financial_metric",
                    "mda_driver",
                    "policy_change",
                    "restatement",
                    "earnings_forecast",
                    "rating",
                    "target_price",
                }:
                    for cm in FULL_CORP_ENTITY_RE.finditer(bf.quote):
                        corp_raw = cm.group(1).strip()
                        corp_key = canonical_entity_key(corp_raw)
                        if (
                            corp_key
                            and corp_key not in {subj_key, inst_key}
                            and not subject_matches_targets(corp_raw, (subj_raw,), "research")
                        ):
                            conflict = True
                            break
                if conflict:
                    break
            if conflict:
                issues.append("CROSS_PAGE_SUBJECT_CONFLICT:subject")
    return issues


def canonical_period_slot(value: str | None) -> str:
    if not value:
        return ""
    token = compact_literal(value)
    year = re.fullmatch(r"(20\d{2})(?:[Ee]|年|年度)?", token)
    if year:
        return year[1]
    quarter = re.fullmatch(r"(20\d{2})(?:年)?(?:Q([1-4])|第([一二三四1-4])季度)", token)
    if quarter:
        q = quarter[2] or (
            quarter[3] if quarter[3] in "1234" else str("一二三四".find(quarter[3]) + 1)
        )
        return f"{quarter[1]}Q{q}"
    return token.casefold()


def canonical_metric_slot(value: str | None) -> str:
    if not value:
        return ""
    token = compact_literal(value).casefold()
    if token in {
        "归母净利润",
        "归属于母公司净利润",
        "归属于母公司所有者的净利润",
        "归属于母公司股东的净利润",
        "归属于上市公司股东的净利润",
    }:
        return "归母净利润"
    return token


def record_slot_key(record: ExtractionRecord, kind: TaskKind) -> tuple[str, ...] | None:
    """Logical slot key for detecting duplicate/revised candidates across steps or batches."""

    def val(name: str) -> str:
        field = record.fields.get(name)
        return field.value if field and field.value is not None else ""

    raw_subj = val("subject")
    if not raw_subj:
        return None
    if compact_literal(raw_subj) in ISSUER_SELF_REFS and kind in {
        "financial",
        "announcement",
        "auto",
    }:
        subj = "__issuer__"
    else:
        subj = canonical_entity_key(raw_subj)
    rtype = record.record_type
    if rtype == "financial_metric":
        return (
            rtype,
            subj,
            canonical_metric_slot(val("metric")),
            canonical_period_slot(val("period")),
            compact_literal(val("scope")).casefold(),
        )
    if rtype == "mda_driver":
        return (rtype, subj, canonical_metric_slot(val("metric")))
    if rtype == "policy_change":
        return (rtype, subj, compact_literal(val("policy")).casefold())
    if rtype == "restatement":
        return (
            rtype,
            subj,
            canonical_period_slot(val("period")),
            canonical_metric_slot(val("metric")),
        )
    if rtype == "pledge":
        polarity = "release" if "解" in val("event_status") else "pledge"
        return (
            rtype,
            subj,
            canonical_entity_key(val("pledgor")),
            polarity,
            canonical_entity_key(val("pledgee")),
            compact_literal(val("event_date")).casefold(),
        )
    if rtype == "material_contract":
        partner = (
            canonical_entity_key(val("counterparty"))
            or compact_literal(val("contract_subject")).casefold()[:24]
        )
        return (rtype, subj, partner)
    if rtype == "earnings_guidance":
        return (
            rtype,
            subj,
            canonical_period_slot(val("period")),
            canonical_metric_slot(val("metric")),
        )
    if rtype in {"control_change", "target_price", "rating", "news_sentiment"}:
        return (rtype, subj)
    if rtype == "earnings_forecast":
        return (
            rtype,
            subj,
            canonical_metric_slot(val("metric")),
            canonical_period_slot(val("period")),
        )
    if rtype == "concept":
        return (rtype, subj, compact_literal(val("concept")).casefold())
    return (rtype, subj)


def same_record_slot(left: ExtractionRecord, right: ExtractionRecord, kind: TaskKind) -> bool:
    """Compare two records for logical slot equivalence within the same source document."""
    lk = record_slot_key(left, kind)
    rk = record_slot_key(right, kind)
    if lk is None or rk is None or len(lk) != len(rk) or lk[0] != rk[0] or lk[2:] != rk[2:]:
        return False
    if lk[1] == rk[1]:
        return True
    if "__issuer__" in (lk[1], rk[1]) and kind in {"financial", "announcement", "auto"}:
        return True
    ls = (left.fields.get("subject") and left.fields["subject"].value) or ""
    rs = (right.fields.get("subject") and right.fields["subject"].value) or ""
    if is_product_model_sku(ls) or is_product_model_sku(rs):
        return False
    return subject_matches_targets(ls, (rs,), kind)


def _comparable_core_values(record: ExtractionRecord) -> dict[str, str]:
    """Extract normalized quantitative and categorical values to detect genuine value conflicts."""
    core: dict[str, str] = {}
    for name, field in record.fields.items():
        if name in {"subject", "institution", "unit", "period", "metric", "concept", "policy"}:
            continue
        if field.value_status != "observed" or field.value is None:
            core[name] = f"__status__:{field.value_status}"
            continue
        if field.normalized_value is not None:
            core[name] = f"num:{field.normalized_value.normalize()}"
        elif name in {"direction", "sentiment", "rating", "event_status", "currency"}:
            core[name] = compact_literal(field.value).casefold()
        elif name in {"price", "proportion"}:
            cleaned = field.value.replace(",", "").replace("，", "").strip()
            core[name] = cleaned
    return core


def records_semantically_equivalent(left: ExtractionRecord, right: ExtractionRecord) -> bool:
    left_core = _comparable_core_values(left)
    right_core = _comparable_core_values(right)
    shared = left_core.keys() & right_core.keys()
    if any(left_core[k] != right_core[k] for k in shared):
        return False
    # For prose-only explanations, check identical direction/sentiment or exact text.
    if left.record_type in {"mda_driver", "news_sentiment"}:
        key_field = "direction" if left.record_type == "mda_driver" else "sentiment"
        return left_core.get(key_field) == right_core.get(key_field) and bool(
            left_core.get(key_field)
        )
    if left.record_type in {"restatement", "policy_change", "concept"}:
        field_name = (
            "reason"
            if left.record_type == "restatement"
            else ("change" if left.record_type == "policy_change" else "relationship")
        )
        lv = left.fields.get(field_name)
        rv = right.fields.get(field_name)
        return bool(
            lv
            and rv
            and lv.value
            and rv.value
            and compact_literal(lv.value) == compact_literal(rv.value)
        )
    return True


SlotResolution = Literal["no_collision", "keep_existing", "supersede_existing", "flag_conflict"]


def resolve_slot_collision(
    prior: ExtractionRecord,
    candidate: ExtractionRecord,
    prior_check: RecordCheck | None,
) -> SlotResolution:
    """Decide whether an unlinked same-slot candidate is redundant, an upgrade, or a conflict."""
    prior_clean = len(prior.issues) == 0
    cand_clean = len(candidate.issues) == 0
    prior_supported = prior_check is not None and prior_check.status == "SUPPORTED"
    prior_rejected = prior_check is not None and prior_check.status != "SUPPORTED"

    if prior.record_id == candidate.record_id:
        return "keep_existing"

    # Case 1: New candidate has deterministic issues while prior is clean.
    if prior_clean and not cand_clean:
        if not prior_rejected:
            return "keep_existing"
        # A deterministically broken draft is not an upgrade over a clean record.
        return "keep_existing"

    # Case 2: Prior had deterministic/semantic issues and new candidate improves on it.
    if not prior_clean and (cand_clean or len(candidate.issues) < len(prior.issues)):
        return "supersede_existing"
    if prior_clean and prior_rejected and cand_clean:
        return "supersede_existing"

    # Case 3: Both have deterministic issues of equal/worse count.
    if not prior_clean and not cand_clean:
        if records_semantically_equivalent(prior, candidate):
            return "keep_existing"
        return "keep_existing"

    # Case 4: Both are deterministically clean (issues == ()).
    if records_semantically_equivalent(prior, candidate):
        if prior_supported:
            return "keep_existing"
        # Prefer fuller corporate subject name (not bare '公司') or more populated optional fields.
        prior_pronoun = compact_literal(prior.fields["subject"].value or "") in ISSUER_SELF_REFS
        cand_pronoun = compact_literal(candidate.fields["subject"].value or "") in ISSUER_SELF_REFS
        if prior_pronoun and not cand_pronoun:
            return "supersede_existing"
        if len(candidate.fields) > len(prior.fields):
            return "supersede_existing"
        return "keep_existing"

    # Both are deterministically clean in the same slot without `replaces`, with DIFFERENT values.
    return "flag_conflict"
