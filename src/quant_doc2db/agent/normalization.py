"""Conservative printed-unit and period equivalence, without inference or conversion FX."""

import re
from decimal import Decimal


def unit_scale(value: str) -> Decimal | None:
    token = re.sub(r"\s+", "", value).casefold()
    scales = {
        "": "1",
        "千": "1000",
        "万": "10000",
        "百万": "1000000",
        "亿": "100000000",
        "十亿": "1000000000",
    }
    match = re.fullmatch(r"(?:人民币)?(十亿|百万|千|万|亿)?(元|港元|美元|股)(/股)?", token)
    if match:
        # Per-share units are not total currency amounts.
        if match[3] and (match[1] or match[2] == "股"):
            return None
        return Decimal(scales[match[1] or ""])
    if token in {"hkd", "usd", "cny", "rmb", "hk$", "us$", "人民币", "港币"}:
        return Decimal(1)
    match = re.fullmatch(r"(thousand|million|billion)(hkd|usd|cny|hk\$|us\$)", token)
    if match:
        return Decimal(
            {"thousand": "1000", "million": "1000000", "billion": "1000000000"}[match[1]]
        )
    match = re.fullmatch(r"(hkd|usd|cny|hk\$|us\$)(thousand|million|billion)", token)
    if match:
        return Decimal(
            {"thousand": "1000", "million": "1000000", "billion": "1000000000"}[match[2]]
        )
    return None


def compact_literal(value: str) -> str:
    """Only layout whitespace; punctuation, signs and digits remain significant."""
    return re.sub(r"\s+", "", value)


def period_supported(value: str, quote: str) -> bool:
    """Year/forecast suffix and explicit Chinese annual/quarter forms only.

    A bare year never entails a quarter. Inferred dates and relative periods are rejected.
    """
    token = compact_literal(value)
    source = compact_literal(quote)
    if token in source:
        return True
    year = re.fullmatch(r"(20\d{2})(?:E|e|年|年度)?", token)
    if year:
        return bool(re.search(r"(?<!\d)" + year[1] + r"(?:[Ee]|年|年度|(?=\D|$))", source))
    quarter = re.fullmatch(r"(20\d{2})(?:年)?(?:Q([1-4])|第([一二三四1-4])季度)", token)
    if quarter:
        q = quarter[2] or str("一二三四".find(quarter[3]) + 1)
        if quarter[3] and quarter[3] in "1234":
            q = quarter[3]
        zh = "一二三四"[int(q) - 1]
        return bool(re.search(quarter[1] + r"(?:年)?(?:Q" + q + "|第[" + q + zh + "]季度)", source))
    return False
