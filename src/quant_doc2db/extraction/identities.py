"""Read visible member captions from the same iXBRL context and tagged table cells."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict

from quant_doc2db.contracts.generalized import DimensionalFactBundle, TextSpanRef
from quant_doc2db.extraction.html_context import _definitions, _visible_prose
from quant_doc2db.extraction.html_sections import _clean_cell_text

_GENERIC = re.compile(
    r"(?:total|total company|total revenues?|net sales|revenues?|net revenues?|sales|"
    r"operating (?:income|profit)(?: \(loss\))?|total nike, inc\. revenues)",
    re.I,
)
_TABLE = re.compile(r"<table\b[^>]*>.*?</table>", re.S | re.I)
_ROW = re.compile(r"<tr\b[^>]*>.*?</tr>", re.S | re.I)
_CELL = re.compile(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", re.S | re.I)
_FACT = re.compile(r"<ix:nonFraction\b([^>]*)>.*?</ix:nonFraction>", re.S | re.I)
_ATTR = re.compile(r'([\w:]+)=["\']([^"\']*)["\']')


def source_member_aliases(
    reference: DimensionalFactBundle, xhtml: str
) -> dict[str, dict[str, tuple[TextSpanRef, ...]]]:
    wanted: dict[tuple[str, str], list[str]] = defaultdict(list)
    result: dict[str, dict[str, tuple[TextSpanRef, ...]]] = {
        o.item_id: {} for o in reference.observations
    }
    for obs in reference.observations:
        for span in obs.span_evidence:
            attrs = dict(_ATTR.findall(span.verbatim_quote))
            if attrs.get("contextRef") and attrs.get("name"):
                wanted[(attrs["contextRef"], attrs["name"])].append(obs.item_id)

    def evidence(start: int, end: int) -> TextSpanRef:
        return TextSpanRef(
            document_version_id=reference.document_version_id,
            physical_page=1,
            section_id="sec_member_identity",
            char_start=start,
            char_end=end,
            verbatim_quote=xhtml[start:end],
        )

    for table in _TABLE.finditer(xhtml):
        prior: list[list[tuple[int, int, str, int, int]]] = []
        for row in _ROW.finditer(table[0]):
            cells = []
            col = 0
            for cell in _CELL.finditer(row[0]):
                attrs = dict(_ATTR.findall(cell[1]))
                width = int(attrs.get("colspan", "1"))
                start = table.start() + row.start() + cell.start(2)
                end = table.start() + row.start() + cell.end(2)
                cells.append((col, col + width, _clean_cell_text(cell[2]), start, end))
                col += width
            labels = [
                c
                for c in cells
                if re.search(r"[A-Za-z]", c[2]) and not _FACT.search(xhtml[c[3] : c[4]])
            ]
            for left, _right, _value, start, end in cells:
                for fact in _FACT.finditer(xhtml[start:end]):
                    attrs = dict(_ATTR.findall(fact[1]))
                    ids = wanted.get((attrs.get("contextRef", ""), attrs.get("name", "")), [])
                    if not ids:
                        continue
                    label = labels[0] if labels and labels[0][1] <= left else None
                    if label and _GENERIC.fullmatch(label[2].rstrip(":")):
                        label = None
                        # Workiva currency/separator cells have presentation colspans
                        # that differ by row. Bind ordinal numeric cells to an equally
                        # sized, fully textual header row, never by matching amounts.
                        values = [
                            c
                            for c in cells
                            if re.fullmatch(r"[($€£¥\s]*-?\d[\d,.]*[)\s]*|[-—–]", c[2])
                        ]
                        ordinal = next((i for i, c in enumerate(values) if c[3] == start), None)
                        for previous in reversed(prior):
                            nonempty = [c for c in previous if c[2]]
                            if (
                                ordinal is not None
                                and len(nonempty) == len(values)
                                and all(
                                    re.search(r"[A-Za-z]", c[2]) and not re.search(r"\d", c[2])
                                    for c in nonempty
                                )
                            ):
                                label = nonempty[ordinal]
                                break
                            if (
                                len(nonempty) == 1
                                and re.fullmatch(r"[A-Za-z &,'/-]+", nonempty[0][2])
                                and not _GENERIC.fullmatch(nonempty[0][2])
                            ):
                                label = nonempty[0]
                                break
                    if label and len(label[2]) < 100 and not _GENERIC.fullmatch(label[2]):
                        proof = (evidence(label[3], label[4]),)
                        for item_id in ids:
                            result[item_id][label[2]] = proof
            prior.append(cells)
    prose = _visible_prose(xhtml)
    for abbr, definitions in _definitions(prose).items():
        if len(definitions) != 1:
            continue
        name, (start, quote) = next(iter(definitions.items()))
        ref = TextSpanRef(
            document_version_id=reference.document_version_id,
            physical_page=1,
            section_id="sec_identity_definitions",
            char_start=start,
            char_end=start + len(quote),
            verbatim_quote=quote,
        )
        for aliases in result.values():
            if abbr in aliases:
                aliases[name] = (*aliases[abbr], ref)
    # A caption reused for different members of one metric is ambiguous.
    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    by_id = {o.item_id: o for o in reference.observations}
    for item_id, aliases in result.items():
        for alias in aliases:
            owners[(by_id[item_id].metric_id, alias.casefold())].add(item_id)
    return {
        i: {
            a: p for a, p in aliases.items() if len(owners[(by_id[i].metric_id, a.casefold())]) == 1
        }
        for i, aliases in result.items()
    }


def expand_member_reference(reference: DimensionalFactBundle, xhtml: str) -> DimensionalFactBundle:
    aliases = source_member_aliases(reference, xhtml)
    extra = []
    for obs in reference.observations:
        for label, proof in aliases[obs.item_id].items():
            key = hashlib.sha256((obs.item_id + "/" + label).encode()).hexdigest()[:20]
            extra.append(
                obs.model_copy(
                    update={
                        "item_id": "alias_" + key,
                        "member_label": label,
                        "span_evidence": proof,
                        "cell_evidence": (),
                    }
                )
            )
    return reference.model_copy(update={"observations": (*reference.observations, *extra)})
