"""Conservative English unit-phrase parsing; ambiguity never guesses a scale."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal


def resolve_unit_phrase(raw: str | None, scales: Mapping[str, Decimal]) -> str | None:
    if not raw:
        return raw
    compact = re.sub(r"\s+", " ", raw).strip().casefold()
    matches = [k for k in scales if k.casefold() == compact]
    if matches:
        return matches[0]
    chinese = re.fullmatch(
        r"(?:单位[：:]?\s*)?(元|千元|万元|百万元|亿元)\s*币种[：:]\s*人民币", compact
    )
    if chinese and chinese.group(1) in scales:
        return chinese.group(1)
    # The magnitude must follow 'in'; reject multiple magnitudes/currencies.
    magnitudes = set(re.findall(r"\b(thousands|millions|billions)\b", compact))
    if len(magnitudes) != 1 or re.search(r"\b(euro|eur|hkd|cny|rmb|yen)\b", compact):
        return raw
    magnitude = next(iter(magnitudes))
    if not re.search(rf"\bin\s+{magnitude}\b", compact):
        return raw
    if not re.fullmatch(
        rf"(?:(?:amounts|dollars|usd|\$)(?: in tables)? )?in {magnitude}"
        r"(?: of (?:dollars|usd))?(?:,? except (?:(?:per share|per-share) "
        r"(?:amounts|data)|percentages))?(?: or as otherwise specified)?[.]?",
        compact,
    ):
        return raw
    return next((k for k in (f"USD {magnitude}", f"in {magnitude}") if k in scales), raw)
