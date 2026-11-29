"""Deterministic Inline XBRL (iXBRL) & Verified Statement Anchor Adapter (zero LLM calls).

Extracts entity-wide truth anchors (e.g. `consolidated_revenue`, `consolidated_operating_income`,
`total_assets`) AND dimensional segment facts along axes such as `StatementBusinessSegmentsAxis`
and `ConsolidationItemsAxis` that SEC EDGAR `companyfacts` JSON flattens away.

Hardened against real-world multi-megabyte SEC EDGAR 10-K filings (AAPL, MSFT, GOOGL):
- Ignores `<xbrli:divide>` per-share/ratio units (`usdPerShare`) and non-currency units (`shares`)
- Automatically selects the primary reporting currency when multi-currency footnotes (`EUR`) exist
- Resolves `ix:continuation` (`continuedAt`) split text chains and `ixt:fixed-zero` (`—` -> `0`)
- Deduplicates repeated identical iXBRL tags across primary statements, MD&A, and footnotes
- Filters out sub-product axes (`ProductOrServiceAxis`) when building top-level segment bundles
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from quant_doc2db.contracts.generalized import (
    AnchorFact,
    DimensionalFactBundle,
    DimensionalObservation,
    SemanticRole,
    SignConvention,
    StructuredAnchorSet,
    TextSpanRef,
)
from quant_doc2db.contracts.reports import NormalizationResult
from quant_doc2db.validation.compiler import ARITHMETIC_CONTEXT

CONCEPT_METRIC_MAP: dict[str, tuple[str, str]] = {
    # concept local name -> (entity_wide_metric_id, dimensional_metric_id)
    "RevenueFromContractWithCustomerExcludingAssessedTax": (
        "consolidated_revenue",
        "segment_revenue",
    ),
    "Revenues": ("consolidated_revenue", "segment_revenue"),
    "RevenueFromContractWithCustomerIncludingAssessedTax": (
        "consolidated_revenue",
        "segment_revenue",
    ),
    "SalesRevenueNet": ("consolidated_revenue", "segment_revenue"),
    "OperatingRevenue": ("consolidated_revenue", "segment_revenue"),
    "RevenueNotFromContractWithCustomer": (
        "non_customer_reconciling_revenue",
        "segment_reconciling_revenue",
    ),
    "OperatingIncomeLoss": (
        "consolidated_operating_income",
        "segment_operating_profit",
    ),
    "ProfitLossFromOperatingActivities": (
        "consolidated_operating_income",
        "segment_operating_profit",
    ),
    "Assets": ("total_assets", "segment_assets"),
}

_PRIMARY_ANCHOR_METRICS: frozenset[str] = frozenset(
    {"consolidated_revenue", "consolidated_operating_income", "total_assets"}
)
_SEGMENT_AXIS_SUFFIX = "StatementBusinessSegmentsAxis"
_CONSOLIDATION_AXIS_SUFFIX = "ConsolidationItemsAxis"
_SUBBREAKDOWN_AXIS_SUFFIXES: tuple[str, ...] = (
    "ProductOrServiceAxis",
    "SubsegmentsAxis",
    "StatementGeographicalAxis",
    "MajorCustomersAxis",
)

_SAFE_KEY_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
_FORBIDDEN_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_FIXED_ZERO_FMT_RE = re.compile(r"fixed[-_]?zero", re.IGNORECASE)


class AnchorParseError(ValueError):
    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":", 1)[-1]


def _safe_key(raw: str) -> str:
    cleaned = _SAFE_KEY_CLEAN_RE.sub("_", raw.lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"f_{cleaned}" if cleaned else "f_item"
    return cleaned[:63]


def _trim_dec(val: Decimal) -> Decimal:
    if val == val.to_integral_value():
        return val.quantize(Decimal("1"))
    return Decimal(format(val, "f").rstrip("0"))


def _extract_pure_iso_currency_unit(unit_elem: ET.Element) -> str | None:
    """Returns ISO-4217 currency iff `<unit>` has no `<divide>` and one ISO currency measure."""
    measures: list[str] = []
    for child in unit_elem.iter():
        if child is unit_elem:
            continue
        lname = _local_name(child.tag)
        if lname == "divide":
            return None
        if lname == "measure" and child.text:
            measures.append(child.text.strip())
    if len(measures) != 1:
        return None
    measure = measures[0]
    prefix, _, code = measure.partition(":")
    candidate = (code if code else prefix).upper()
    if code and prefix.lower() not in {"iso4217", "currency"}:
        return None
    if re.fullmatch(r"^[A-Z]{3}$", candidate) and candidate not in {"SHR", "PUR"}:
        return candidate
    return None


def _collect_continued_text(
    elem: ET.Element,
    continuations: dict[str, ET.Element],
) -> str:
    parts = ["".join(elem.itertext())]
    next_id = elem.attrib.get("continuedAt", "").strip()
    seen: set[str] = set()
    while next_id and next_id not in seen and len(seen) < 32:
        seen.add(next_id)
        cont_el = continuations.get(next_id)
        if cont_el is None:
            break
        parts.append("".join(cont_el.itertext()))
        next_id = cont_el.attrib.get("continuedAt", "").strip()
    return "".join(parts)


def _consistent_duplicate(facts: list[AnchorFact]) -> AnchorFact:
    """Choose a printed fact only when all reported precision intervals intersect."""
    if len(facts) == 1:
        return facts[0]
    seen: dict[int | None, Decimal] = {}
    lower, upper = Decimal("-Infinity"), Decimal("Infinity")
    with localcontext(ARITHMETIC_CONTEXT):
        for fact in facts:
            decimals = fact.decimals_hint
            value = fact.normalized_value
            if seen.setdefault(decimals, value) != value:
                raise AnchorParseError("IXBRL_CONFLICTING_DUPLICATE_ANCHOR")
            radius = Decimal("0.5").scaleb(-decimals) if decimals is not None else Decimal(0)
            lower, upper = max(lower, value - radius), min(upper, value + radius)
    if lower > upper:
        raise AnchorParseError("IXBRL_CONFLICTING_DUPLICATE_ANCHOR")
    return max(facts, key=lambda f: (f.decimals_hint is None, f.decimals_hint or 0))


def _annual_statement_anchor(
    root: ET.Element,
    contexts: dict[str, tuple[str, date | None, date, dict[str, str]]],
    candidates: list[tuple[str, tuple[object, ...], AnchorFact]],
    currency: str,
) -> AnchorFact | None:
    """Corroborate a printed annual total when its inline context is subannual.

    Require the fiscal-year column, independent annual product/service facts in
    the same statement column and a printed total with the same concept and unit.
    """
    years = {
        (el.get("contextRef", ""), (el.text or "").strip())
        for el in root.iter()
        if el.get("name") == "dei:DocumentFiscalYearFocus"
    }
    if len(years) != 1:
        return None
    ctx, year = years.pop()
    annual = contexts.get(ctx)
    if not annual or annual[1] is None or annual[3] or not year.isdigit():
        return None
    start, end = annual[1], annual[2]
    if not 350 <= (end - start).days <= 380:
        return None
    facts = {f.provenance_locator: f for c, _, f in candidates if c == currency}
    revenues = [
        f for f in facts.values() if f.metric_id == "consolidated_revenue" and f.period_end == end
    ]
    if not revenues or any(f.period_start == start for f in revenues):
        return None
    matches = []
    for number, table in enumerate(root.iterfind(".//{*}table"), 1):
        years_row: list[str] = []
        fiscal_header = False
        components: list[AnchorFact] = []
        for row in table.iterfind(".//{*}tr"):
            cells = [
                (" ".join("".join(c.itertext()).split()), c)
                for c in row
                if _local_name(c.tag) in {"td", "th"}
            ]
            cells = [(v, c) for v, c in cells if v and v != "$"]
            if not cells:
                continue
            label = cells[0][0].casefold()
            if label in {"fiscal year", "fiscal years", "years ended"}:
                fiscal_header = True
            header = [v for v, _ in cells if re.fullmatch(r"20[0-9]{2}", v)]
            if fiscal_header and len(header) >= 2 and len(set(header)) == len(header):
                years_row = header
                components.clear()
                continue
            if year not in years_row or len(cells) != len(years_row) + 1:
                components.clear()
                continue
            cell = cells[1 + years_row.index(year)][1]
            tagged = list(cell.iterfind(".//{*}nonFraction"))
            if len(tagged) != 1:
                components.clear()
                continue
            tag = tagged[0]
            fact = facts.get(f"ixbrl://{tag.get('contextRef')}#{tag.get('id')}")
            if fact is None:
                components.clear()
                continue
            if (
                fact.metric_id == "segment_revenue"
                and fact.period_start == start
                and fact.period_end == end
                and len(fact.dimensions) == 1
                and next(iter(fact.dimensions)).endswith(":ProductOrServiceAxis")
                and tag.get("id")
                and not tag.get("continuedAt")
            ):
                components.append(fact)
                continue
            if (
                label in {"total revenue", "total revenues", "total net sales"}
                and fact in revenues
                and fact.period_start is not None
                and fact.period_start > start
                and len(components) >= 2
                and len({tuple(f.dimensions.items()) for f in components}) == len(components)
                and all(
                    f.unit_scale == fact.unit_scale and f.taxonomy_concept == fact.taxonomy_concept
                    for f in components
                )
            ):
                with localcontext(ARITHMETIC_CONTEXT):
                    subtotal = sum((f.normalized_value for f in components), Decimal(0))
                if fact.normalized_value == subtotal:
                    locators = ",".join(f.provenance_locator for f in [*components, fact])
                    matches.append(
                        fact.model_copy(
                            update={
                                "period_start": start,
                                "provenance_locator": f"statement://table/{number}/fiscal-year/{year}?cells={locators}",
                            }
                        )
                    )
            components.clear()
    return matches[0] if len(matches) == 1 else None


class InlineXBRLAnchorAdapter:
    """Extracts authoritative `StructuredAnchorSet` from SEC 10-K/10-Q iXBRL filings."""

    @classmethod
    def parse_file(
        cls,
        path: Path,
        *,
        document_version_id: UUID,
        issuer_id: str,
        currency: str | None = None,
    ) -> StructuredAnchorSet:
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise AnchorParseError("IXBRL_FILE_UNREADABLE") from exc
        return cls.parse_text(
            raw_text,
            document_version_id=document_version_id,
            issuer_id=issuer_id,
            currency=currency,
        )

    @classmethod
    def parse_text(
        cls,
        xhtml_text: str,
        *,
        document_version_id: UUID,
        issuer_id: str,
        currency: str | None = None,
        resource_document: str | None = None,
    ) -> StructuredAnchorSet:
        if _FORBIDDEN_XML_DECL_RE.search(xhtml_text) or _FORBIDDEN_XML_DECL_RE.search(
            resource_document or ""
        ):
            raise AnchorParseError("IXBRL_UNSAFE_XML_DECLARATION_REJECTED")
        try:
            root = ET.fromstring(xhtml_text)
            if resource_document:
                if any(_local_name(e.tag) in {"context", "unit"} for e in root.iter()):
                    raise AnchorParseError("AMBIGUOUS_XBRL_DOCUMENT_RESOURCES")
                shared = ET.fromstring(resource_document)
                for el in shared.iter():
                    if _local_name(el.tag) == "resources":
                        root.append(el)
        except ET.ParseError as exc:
            raise AnchorParseError("IXBRL_XML_PARSE_FAILED") from exc

        # 1. Parse pure ISO-4217 currency units (excluding per-share `<divide>` units)
        units: dict[str, str] = {}
        continuations: dict[str, ET.Element] = {}
        for elem in root.iter():
            lname = _local_name(elem.tag)
            if lname == "unit":
                uid = elem.attrib.get("id")
                if uid:
                    iso_curr = _extract_pure_iso_currency_unit(elem)
                    if iso_curr is not None:
                        units[uid] = iso_curr
            elif lname == "continuation":
                cid_attr = elem.attrib.get("id", "").strip()
                if cid_attr:
                    continuations[cid_attr] = elem

        # 2. Parse xbrli:context -> (period_kind, period_start, period_end, dimensions)
        contexts: dict[str, tuple[str, date | None, date, dict[str, str]]] = {}
        for elem in root.iter():
            if _local_name(elem.tag) != "context":
                continue
            cid = elem.attrib.get("id")
            if not cid:
                continue
            p_start: date | None = None
            p_end: date | None = None
            p_instant: date | None = None
            dims: dict[str, str] = {}
            for sub in elem.iter():
                lname = _local_name(sub.tag)
                txt = (sub.text or "").strip()
                if lname == "startDate" and txt:
                    p_start = date.fromisoformat(txt)
                elif lname == "endDate" and txt:
                    p_end = date.fromisoformat(txt)
                elif lname == "instant" and txt:
                    p_instant = date.fromisoformat(txt)
                elif lname == "explicitMember" and txt:
                    axis = sub.attrib.get("dimension", "").strip()
                    if axis:
                        dims[axis] = txt
            if p_instant is not None:
                contexts[cid] = ("instant", None, p_instant, dims)
            elif p_start is not None and p_end is not None:
                contexts[cid] = ("duration", p_start, p_end, dims)

        # 3. Collect candidate ix:nonFraction facts with their currency
        raw_candidates: list[tuple[str, tuple[object, ...], AnchorFact]] = []
        primary_currency_counts: Counter[str] = Counter()
        all_currency_counts: Counter[str] = Counter()

        for elem in root.iter():
            if _local_name(elem.tag) != "nonFraction":
                continue
            if (
                elem.attrib.get("{http://www.w3.org/2001/XMLSchema-instance}nil", "").lower()
                == "true"
            ):
                continue
            qname = elem.attrib.get("name", "").strip()
            ctx_ref = elem.attrib.get("contextRef", "").strip()
            unit_ref = elem.attrib.get("unitRef", "").strip()
            if not qname or ctx_ref not in contexts or unit_ref not in units:
                continue

            concept_local = qname.split(":", 1)[-1]
            if concept_local not in CONCEPT_METRIC_MAP:
                continue

            fmt_attr = elem.attrib.get("format", "").strip()
            raw_text_full = _collect_continued_text(elem, continuations).strip()
            cleaned_num = (
                raw_text_full.replace(",", "")
                .replace(" ", "")
                .replace("\u00a0", "")
                .replace("\u2009", "")
            )
            if _FIXED_ZERO_FMT_RE.search(fmt_attr):
                cleaned_num = "0"
            elif not cleaned_num or cleaned_num in {"-", "—", "–", "--"}:
                continue

            scale_power = int(elem.attrib.get("scale", "0"))
            sign_attr = elem.attrib.get("sign", "").strip()
            decimals_raw = elem.attrib.get("decimals", "").strip()
            decimals_hint: int | None = None
            if decimals_raw and decimals_raw.upper() not in {"INF", "INFINITE"}:
                try:
                    decimals_hint = int(decimals_raw)
                except ValueError:
                    decimals_hint = None

            try:
                with localcontext(ARITHMETIC_CONTEXT):
                    unit_scale = _trim_dec(Decimal(10) ** Decimal(scale_power))
                    if unit_scale <= 0:
                        unit_scale = Decimal("1")
                    val = Decimal(cleaned_num) * (Decimal(10) ** Decimal(scale_power))
                    if sign_attr == "-":
                        val = -abs(val)
                    val = _trim_dec(val)
            except InvalidOperation:
                continue

            p_kind, p_start, p_end, dims = contexts[ctx_ref]
            entity_metric, dim_metric = CONCEPT_METRIC_MAP[concept_local]
            metric_id = dim_metric if dims else entity_metric
            fact_curr = units[unit_ref]

            all_currency_counts[fact_curr] += 1
            if not dims and metric_id in _PRIMARY_ANCHOR_METRICS:
                primary_currency_counts[fact_curr] += 1

            fact_id_attr = elem.attrib.get("id", "")
            sorted_dims = tuple(sorted(dims.items()))
            dim_suffix = (
                "_" + "_".join(v.split(":", 1)[-1] for _, v in sorted_dims) if sorted_dims else ""
            )
            base_anchor_id = _safe_key(f"{metric_id}_{p_end.isoformat()}{dim_suffix}")
            locator = f"ixbrl://{ctx_ref}#{fact_id_attr or qname}"

            dedup_key: tuple[object, ...] = (
                metric_id,
                qname,
                p_kind,
                p_start,
                p_end,
                sorted_dims,
            )
            raw_candidates.append(
                (
                    fact_curr,
                    dedup_key,
                    AnchorFact(
                        anchor_id=base_anchor_id,
                        metric_id=metric_id,
                        taxonomy_concept=qname,
                        period_kind="instant" if p_kind == "instant" else "duration",
                        period_start=p_start,
                        period_end=p_end,
                        dimensions=dict(sorted_dims),
                        normalized_value=val,
                        unit_scale=unit_scale,
                        decimals_hint=decimals_hint,
                        provenance_locator=locator,
                    ),
                )
            )

        if not raw_candidates:
            raise AnchorParseError("IXBRL_NO_SUPPORTED_ANCHOR_FACTS")

        # Determine target reporting currency (explicit > entity-wide primary statements > dominant)
        if currency is not None:
            target_currency = currency.strip().upper()
        elif len(primary_currency_counts) == 1:
            target_currency = next(iter(primary_currency_counts))
        elif len(primary_currency_counts) > 1:
            # If entity-wide primary anchor concepts themselves report multiple currencies without
            # an explicit `currency` filter, reject ambiguity unless one clearly dominates (>80%).
            top_curr, top_n = primary_currency_counts.most_common(1)[0]
            total_primary = sum(primary_currency_counts.values())
            if top_n * 5 >= total_primary * 4:
                target_currency = top_curr
            else:
                raise AnchorParseError("IXBRL_MIXED_CURRENCIES_UNSUPPORTED")
        elif len(all_currency_counts) == 1:
            target_currency = next(iter(all_currency_counts))
        else:
            raise AnchorParseError("IXBRL_MIXED_CURRENCIES_UNSUPPORTED")

        # Filter to target_currency and deduplicate identical repeated tags across HTML sections
        dedup_by_concept: dict[tuple[object, ...], AnchorFact] = {}
        entity_metric_check: dict[tuple[str, str, date | None, date], Decimal] = {}
        # An inclusive-tax revenue tag can anchor a filing which reports on
        # that basis. Keep scope, currency and period distinct across tax bases.
        inclusive = "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax"
        other_basis = {
            (f.period_start, f.period_end)
            for cur, _, f in raw_candidates
            if cur == target_currency
            and f.metric_id == "consolidated_revenue"
            and f.taxonomy_concept != inclusive
        }
        raw_candidates = [
            (cur, key, f)
            for cur, key, f in raw_candidates
            if f.taxonomy_concept != inclusive or (f.period_start, f.period_end) not in other_basis
        ]
        groups: dict[tuple[object, ...], list[AnchorFact]] = defaultdict(list)
        for fact_curr, dedup_key, fact in raw_candidates:
            if fact_curr == target_currency:
                groups[dedup_key].append(fact)
        for dedup_key, facts in groups.items():
            fact = _consistent_duplicate(facts)
            # If two distinct US-GAAP revenue aliases (e.g. Revenues vs RevenueFromContract...)
            # both appear entity-wide for the exact same period with identical values, collapse to
            # a single authoritative entity-wide metric anchor so verifier lookup is unique.
            if not fact.dimensions:
                em_key = (fact.metric_id, fact.period_kind, fact.period_start, fact.period_end)
                if em_key in entity_metric_check:
                    if entity_metric_check[em_key] == fact.normalized_value:
                        continue
                    # Keep Revenues as consolidated_revenue if another narrower concept differs
                    if fact.taxonomy_concept.endswith(":Revenues"):
                        # Replace narrower concept with authoritative total Revenues
                        dedup_by_concept = {
                            k: v
                            for k, v in dedup_by_concept.items()
                            if (
                                v.dimensions
                                or (v.metric_id, v.period_kind, v.period_start, v.period_end)
                                != em_key
                            )
                        }
                        entity_metric_check[em_key] = fact.normalized_value
                    else:
                        continue
                else:
                    entity_metric_check[em_key] = fact.normalized_value
            dedup_by_concept[dedup_key] = fact

        annual = _annual_statement_anchor(root, contexts, raw_candidates, target_currency)
        if annual is not None:
            dedup_by_concept[("verified_statement", annual.provenance_locator)] = annual

        if not dedup_by_concept:
            raise AnchorParseError("IXBRL_NO_FACTS_FOR_TARGET_CURRENCY")

        final_facts: list[AnchorFact] = []
        used_ids: set[str] = set()
        for fact in dedup_by_concept.values():
            aid = fact.anchor_id
            suffix_no = 2
            while aid in used_ids:
                aid = _safe_key(f"{fact.anchor_id[:58]}_{suffix_no}")
                suffix_no += 1
            used_ids.add(aid)
            if aid != fact.anchor_id:
                fact = fact.model_copy(update={"anchor_id": aid})
            final_facts.append(fact)

        det_set_id = uuid5(
            NAMESPACE_URL, f"quant-doc2db:ixbrl-anchor:{document_version_id}:{target_currency}"
        )
        return StructuredAnchorSet(
            anchor_set_id=det_set_id,
            document_version_id=document_version_id,
            issuer_id=issuer_id,
            source_kind="sec_ixbrl",
            currency=target_currency,
            facts=tuple(final_facts),
        )

    @classmethod
    def build_segment_bundle_from_anchors(
        cls,
        anchors: StructuredAnchorSet,
        *,
        xhtml_text: str,
        period_end: date | None = None,
    ) -> tuple[DimensionalFactBundle, dict[tuple[int, str], str]]:
        """Builds a verbatim-grounded `DimensionalFactBundle` from iXBRL segment & reconciling tags.

        Automatically selects the latest annual/duration `consolidated_revenue` period if
        `period_end` is omitted, filters out sub-product breakdown axes (`ProductOrServiceAxis`)
        to prevent double counting, and binds every observation to an exact substring span in
        `xhtml_text`.
        """
        rev_anchors = [
            f
            for f in anchors.facts
            if f.metric_id == "consolidated_revenue"
            and not f.dimensions
            and f.period_kind == "duration"
        ]
        if not rev_anchors:
            raise AnchorParseError("IXBRL_CONSOLIDATED_REVENUE_ANCHOR_NOT_FOUND")

        if period_end is not None:
            candidates = [f for f in rev_anchors if f.period_end == period_end]
            if not candidates:
                raise AnchorParseError("IXBRL_TARGET_PERIOD_NOT_FOUND")
            # Prefer longest duration (full fiscal year over single quarter)
            target_rev = max(
                candidates,
                key=lambda f: (f.period_end - (f.period_start or f.period_end)).days,
            )
        else:
            max_end = max(f.period_end for f in rev_anchors)
            same_end = [f for f in rev_anchors if f.period_end == max_end]
            target_rev = max(
                same_end,
                key=lambda f: (f.period_end - (f.period_start or f.period_end)).days,
            )

        p_start = target_rev.period_start
        p_end = target_rev.period_end
        scale = target_rev.unit_scale
        raw_unit = cls._scale_to_unit_name(anchors.currency, scale)

        # Select top-level segment & consolidation-item observations for (p_start, p_end)
        observations: list[DimensionalObservation] = []
        used_item_ids: set[str] = set()
        sec_key = (1, "ixbrl_filing")
        section_texts = {sec_key: xhtml_text}

        def _locate_ixbrl_tag_span(
            locator: str,
            expected_abs_digits: str,
            plain_abs_digits: str,
            require_neg_attr: bool,
        ) -> tuple[TextSpanRef, str] | None:
            ctx_part, _, frag = locator.partition("#")
            ctx_id = ctx_part.replace("ixbrl://", "").strip()
            # Search exact <ix:nonFraction ... contextRef="ctx_id" ...> tag in xhtml_text
            tag_pat = re.compile(
                rf"<(?:[A-Za-z0-9_-]+:)?nonFraction\b[^>]*\bcontextRef=[\"']{re.escape(ctx_id)}[\"'][^>]*>"
                rf"(.*?)</(?:[A-Za-z0-9_-]+:)?nonFraction>",
                re.DOTALL,
            )
            for m in tag_pat.finditer(xhtml_text):
                full_tag = m.group(0)
                inner_txt = re.sub(r"<[^>]+>", "", m.group(1)).strip()
                if frag and frag not in full_tag:
                    continue
                if require_neg_attr and 'sign="-"' not in full_tag and "sign='-'" not in full_tag:
                    continue
                for tok in (expected_abs_digits, plain_abs_digits):
                    if tok and tok in inner_txt:
                        start, end = m.span()
                        return (
                            TextSpanRef(
                                document_version_id=anchors.document_version_id,
                                physical_page=1,
                                section_id="ixbrl_filing",
                                char_start=start,
                                char_end=end,
                                verbatim_quote=xhtml_text[start:end],
                            ),
                            tok,
                        )
            return None

        # Check if segments use the exact same revenue concept as `target_rev`
        same_concept_seg_count = sum(
            1
            for f in anchors.facts
            if f.metric_id == "segment_revenue"
            and f.period_kind == "duration"
            and f.period_start == p_start
            and f.period_end == p_end
            and f.taxonomy_concept == target_rev.taxonomy_concept
            and any(k.endswith(_SEGMENT_AXIS_SUFFIX) for k in f.dimensions)
        )

        seen_member_vals: set[tuple[str, str, Decimal]] = set()
        seen_elim_vals: set[tuple[str, Decimal]] = set()

        for fact in anchors.facts:
            if (
                fact.period_kind != "duration"
                or fact.period_start != p_start
                or fact.period_end != p_end
            ):
                continue
            dims = fact.dimensions
            # Only allow StatementBusinessSegmentsAxis and ConsolidationItemsAxis (reject any
            # secondary geographical / product / scenario cross-axis to prevent double counting)
            if any(
                not ax.endswith((_SEGMENT_AXIS_SUFFIX, _CONSOLIDATION_AXIS_SUFFIX)) for ax in dims
            ):
                continue

            seg_member = next(
                (v for k, v in dims.items() if k.endswith(_SEGMENT_AXIS_SUFFIX)), None
            )
            cons_member = next(
                (v for k, v in dims.items() if k.endswith(_CONSOLIDATION_AXIS_SUFFIX)), None
            )
            # When both axes occur on one context, accept only OperatingSegmentsMember
            # (reject per-segment IntersegmentEliminationMember / ExternalCustomerMember sub-rows)
            if (
                seg_member is not None
                and cons_member is not None
                and not cons_member.endswith("OperatingSegmentsMember")
            ):
                continue

            metric_out: str | None = None
            role: SemanticRole | None = None
            member_raw: str | None = None

            if fact.metric_id in {"segment_revenue", "segment_operating_profit"}:
                if (
                    fact.metric_id == "segment_revenue"
                    and seg_member is not None
                    and same_concept_seg_count >= 2
                    and fact.taxonomy_concept != target_rev.taxonomy_concept
                ):
                    continue
                metric_out = (
                    "revenue" if fact.metric_id == "segment_revenue" else "operating_profit"
                )
                if seg_member is not None:
                    member_raw = seg_member.split(":", 1)[-1]
                    if "Elimination" in member_raw:
                        role = "inter_segment_elimination"
                    elif "Corporate" in member_raw or "Unallocated" in member_raw:
                        role = "corporate_unallocated"
                    else:
                        role = "operating_segment"
                elif cons_member is not None:
                    member_raw = cons_member.split(":", 1)[-1]
                    if "Elimination" in member_raw:
                        role = "inter_segment_elimination"
                    elif (
                        "Corporate" in member_raw
                        or "Reconciling" in member_raw
                        or "Unallocated" in member_raw
                    ):
                        role = "corporate_unallocated"
            elif (
                fact.metric_id == "non_customer_reconciling_revenue"
                and not dims
                and target_rev.taxonomy_concept.endswith(":Revenues")
            ):
                # Alphabet's entity-wide hedging gains/losses reconciling segment sum to Revenues
                metric_out = "revenue"
                role = "corporate_unallocated"
                member_raw = "HedgingAndOtherReconcilingRevenue"

            if metric_out is None or role is None or member_raw is None:
                continue

            if (metric_out, member_raw, fact.normalized_value) in seen_member_vals:
                continue
            if (
                role == "inter_segment_elimination"
                and (metric_out, fact.normalized_value) in seen_elim_vals
            ):
                continue
            seen_member_vals.add((metric_out, member_raw, fact.normalized_value))
            if role == "inter_segment_elimination":
                seen_elim_vals.add((metric_out, fact.normalized_value))

            with localcontext(ARITHMETIC_CONTEXT):
                scaled_num = _trim_dec(fact.normalized_value / scale)
            raw_val_str = format(scaled_num, "f")
            sign_conv: SignConvention = "as_printed"

            base_id = _safe_key(f"{metric_out}_{member_raw}")
            item_id = base_id
            seq = 2
            while item_id in used_item_ids:
                item_id = _safe_key(f"{base_id[:58]}_{seq}")
                seq += 1
            used_item_ids.add(item_id)

            if scaled_num == 0:
                # `ixt:fixed-zero` dash `—`: zero contribution, omit non-valued zero placeholder
                continue

            abs_formatted = (
                format(abs(scaled_num), ",f")
                if abs(scaled_num) >= 1000
                else format(abs(scaled_num), "f")
            )
            abs_plain = format(abs(scaled_num), "f")
            located = _locate_ixbrl_tag_span(
                fact.provenance_locator,
                abs_formatted,
                abs_plain,
                require_neg_attr=(scaled_num < 0),
            )
            if located is None:
                continue
            span, matched_tok = located
            raw_val_str = matched_tok
            sign_spans: tuple[TextSpanRef, ...] = ()
            if scaled_num < 0:
                sign_conv = "elimination_deduction_positive_printed"
                sign_spans = (span,)

            observations.append(
                DimensionalObservation(
                    item_id=item_id,
                    metric_id=metric_out,
                    semantic_role=role,
                    member_key=_safe_key(member_raw),
                    member_label=member_raw,
                    value_status="observed",
                    raw_value=raw_val_str,
                    sign_convention=sign_conv,
                    span_evidence=(span,),
                    sign_evidence=sign_spans,
                )
            )

        # Under ASC 280, many filers tag corporate reconciling expenses under separate US-GAAP
        # concepts rather than `OperatingIncomeLoss` with `CorporateNonSegmentMember`. Only include
        # `operating_profit` observations when the full profit reconciliation schedule is tagged on
        # `OperatingIncomeLoss`; partial segment profit subtotals are not complete.
        cons_op = next(
            (
                f
                for f in anchors.facts
                if f.metric_id == "consolidated_operating_income"
                and not f.dimensions
                and f.period_kind == "duration"
                and f.period_start == p_start
                and f.period_end == p_end
            ),
            None,
        )
        prof_obs = [o for o in observations if o.metric_id == "operating_profit"]
        if cons_op is not None and prof_obs:
            prof_sum = Decimal("0")
            for o in prof_obs:
                assert o.raw_value is not None
                clean_num = Decimal(o.raw_value.replace(",", "").strip("()"))
                if (
                    o.raw_value.startswith("(")
                    or o.sign_convention == "elimination_deduction_positive_printed"
                ):
                    clean_num = -abs(clean_num)
                prof_sum += clean_num * scale
            if abs(prof_sum - cons_op.normalized_value) > scale * Decimal(len(prof_obs) + 2):
                observations = [o for o in observations if o.metric_id != "operating_profit"]

        if not observations:
            # Only a current, undimensioned segment-count fact paired with the
            # issuer's affirmative disclosure can authorize an exemption.
            ctx = target_rev.provenance_locator.removeprefix("ixbrl://").partition("#")[0]
            pattern = (
                r"The Company operates as (?P<tag><ix:nonFraction\b[^>]*>)"
                r"one</ix:nonFraction> operating segment\."
            )
            for match in re.finditer(pattern, xhtml_text, re.I):
                attrs = dict(re.findall(r'(\w+)=["\']([^"\']+)["\']', match["tag"]))
                if (
                    attrs.get("contextRef") != ctx
                    or attrs.get("name") != "us-gaap:NumberOfOperatingSegments"
                ):
                    continue
                from quant_doc2db.extraction.html_context import _visible_prose

                quote = re.sub("<[^>]+>", "", match[0])
                if quote not in _visible_prose(xhtml_text):
                    continue
                section_texts[(1, "sec_single_segment")] = quote
                proof = TextSpanRef(
                    document_version_id=anchors.document_version_id,
                    section_id="sec_single_segment",
                    physical_page=1,
                    char_start=0,
                    char_end=len(quote),
                    verbatim_quote=quote,
                )
                original = TextSpanRef(
                    document_version_id=anchors.document_version_id,
                    section_id="ixbrl_filing",
                    physical_page=1,
                    char_start=match.start(),
                    char_end=match.end(),
                    verbatim_quote=match[0],
                )
                observations.append(
                    DimensionalObservation(
                        item_id="single_segment",
                        metric_id="revenue",
                        semantic_role="operating_segment",
                        member_label="single operating segment",
                        member_key="single_segment",
                        value_status="not_applicable",
                        raw_value=None,
                        sign_convention="as_printed",
                        missing_reason="SINGLE_OPERATING_SEGMENT_DISCLOSED",
                        span_evidence=(proof, original),
                    )
                )
                break
            if not observations:
                observations.append(
                    DimensionalObservation(
                        item_id="unavailable_segment_axis",
                        metric_id="revenue",
                        semantic_role="operating_segment",
                        member_key="unavailable_segment_axis",
                        member_label="Segment axis unavailable",
                        value_status="not_reported",
                        raw_value=None,
                        sign_convention="as_printed",
                        missing_reason="IXBRL_NO_SEGMENT_OBSERVATIONS_FOUND",
                    )
                )

        bundle_id = uuid5(
            NAMESPACE_URL,
            f"quant-doc2db:ixbrl-seg-bundle:{anchors.document_version_id}:{p_end.isoformat()}",
        )
        bundle = DimensionalFactBundle(
            bundle_version_id=bundle_id,
            document_version_id=anchors.document_version_id,
            issuer_id=anchors.issuer_id,
            domain_type="segment_disclosure",
            scope="consolidated",
            period_kind="duration",
            period_start=p_start,
            period_end=p_end,
            currency=anchors.currency,
            raw_unit=raw_unit,
            observations=tuple(observations),
        )
        return bundle, section_texts

    @staticmethod
    def _scale_to_unit_name(currency: str, unit_scale: Decimal) -> str:
        if currency == "USD":
            if unit_scale == Decimal("1000000"):
                return "$ in millions"
            if unit_scale == Decimal("1000"):
                return "$ in thousands"
            return "USD"
        if currency == "CNY":
            if unit_scale == Decimal("100000000"):
                return "人民币亿元"
            if unit_scale == Decimal("1000000"):
                return "人民币百万元"
            if unit_scale == Decimal("10000"):
                return "人民币万元"
            if unit_scale == Decimal("1000"):
                return "人民币千元"
            return "人民币元"
        if currency == "HKD":
            if unit_scale == Decimal("1000000"):
                return "HK$ millions"
            if unit_scale == Decimal("1000"):
                return "HK$ thousands"
        return currency


class StatementAnchorBridge:
    """Converts verified v1 statement NormalizationResult facts into a StructuredAnchorSet."""

    @staticmethod
    def from_verified_balance_sheet(
        normalization: NormalizationResult,
        *,
        issuer_id: str,
        as_of_date: date,
        currency: str = "CNY",
    ) -> StructuredAnchorSet:
        facts: list[AnchorFact] = []
        for field_id, obs in sorted(normalization.fields.items()):
            if obs.value_status != "observed" or obs.normalized_value is None:
                continue
            assert obs.unit_scale is not None
            facts.append(
                AnchorFact(
                    anchor_id=_safe_key(f"{field_id}_{as_of_date.isoformat()}"),
                    metric_id=field_id,
                    taxonomy_concept=f"cas:{field_id}",
                    period_kind="instant",
                    period_start=None,
                    period_end=as_of_date,
                    dimensions={},
                    normalized_value=obs.normalized_value,
                    unit_scale=obs.unit_scale,
                    decimals_hint=obs.display_decimals,
                    provenance_locator=f"normalization://{normalization.candidate_version_id}#{field_id}",
                )
            )
        if not facts:
            raise AnchorParseError("NO_OBSERVED_STATEMENT_ANCHORS")
        return StructuredAnchorSet(
            anchor_set_id=uuid5(
                NAMESPACE_URL, f"quant-doc2db:stmt-anchor:{normalization.candidate_version_id}"
            ),
            document_version_id=normalization.document_version_id,
            issuer_id=issuer_id,
            source_kind="verified_statement",
            currency=currency,
            facts=tuple(facts),
        )
