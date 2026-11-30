"""Bind PDF segment columns using native word coordinates and an auditable IR grid."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pdfplumber

from quant_doc2db.contracts.evidence import CellRef
from quant_doc2db.contracts.generalized import DimensionalFactBundle, GeneralIssue
from quant_doc2db.contracts.ir import DocumentIR, IRCell, IRPage, IRTable
from quant_doc2db.extraction.grounding import MultiPassTextGrounder


def bind_pdf_columns(
    bundle: DimensionalFactBundle, path: Path, sections: dict[tuple[int, str], str]
) -> tuple[DimensionalFactBundle, DocumentIR]:
    if any(s.startswith("pdf_segment_note_") for _, s in sections):
        from quant_doc2db.extraction.pdf_schedule import bind_schedule, read_schedule

        schedule = read_schedule(
            path,
            hashlib.sha256(path.read_bytes()).hexdigest(),
            bundle.document_version_id,
            bundle.issuer_id,
            bundle.period_end,
        )
        if schedule is None:
            raise ValueError("PDF_SCHEDULE_RECONSTRUCTION_FAILED")
        return bind_schedule(bundle, schedule), schedule.ir
    observations = list(bundle.observations)
    pages = []
    inventory = []
    unresolved = False
    with pdfplumber.open(path) as pdf:
        inventory = [
            IRPage(
                physical_page=i,
                printed_page=None,
                width=p.width,
                height=p.height,
                rotation=p.rotation,
                tables=(),
            )
            for i, p in enumerate(pdf.pages, 1)
        ]
        for pg in sorted(
            {
                s.physical_page
                for o in observations
                for s in o.span_evidence
                if o.value_status == "observed"
            }
        ):
            page = pdf.pages[pg - 1]
            lines = page.extract_text_lines()
            first = next(
                (
                    i
                    for i, line_item in enumerate(lines)
                    if line_item["text"].startswith(("对外交易收入", "分部收入"))
                ),
                None,
            )
            if first is None:
                unresolved = True
                continue
            row = lines[first]
            words = page.extract_words()
            values = [
                w
                for w in words
                if abs(w["top"] - row["top"]) < 3
                and re.fullmatch(r"-?\d[\d,.]*|\([\d,.]+\)|-", w["text"])
            ]
            centers = [(w["x0"] + w["x1"]) / 2 for w in values]
            if len(centers) < 2:
                unresolved = True
                continue
            # Header band is bounded by the preceding caption/date/prose and first value row.
            header_lines: list[dict[str, Any]] = []
            for line in reversed(lines[:first]):
                if (
                    row["top"] - line["top"] > 48
                    or "列示如下" in line["text"]
                    or "本期" in line["text"]
                    or "报告分部的信息" in line["text"]
                    or "协议价格" in line["text"]
                    or line["text"].startswith("海尔智家")
                ):
                    break
                header_lines.insert(0, line)
            headers: list[list[dict[str, Any]]] = [[] for _ in centers]
            shared: list[str] = ["" for _ in centers]
            for line in header_lines:
                for w in words:
                    if abs(w["top"] - line["top"]) >= 4 or w["x1"] < values[0]["x0"] - 30:
                        continue
                    if re.search(r"20\d{2}|本期|截至|未经审计|止\d|分部信息|项|^目$", w["text"]):
                        continue
                    covered = [i for i, c in enumerate(centers) if w["x0"] <= c <= w["x1"]]
                    if len(covered) > 1:
                        for i in covered:
                            headers[i].append(w)
                            shared[i] = w["text"]
                    else:
                        i = min(
                            range(len(centers)),
                            key=lambda j: abs(centers[j] - (w["x0"] + w["x1"]) / 2),
                        )
                        headers[i].append(w)
            labels = []
            cells = []
            for i, group in enumerate(headers):
                label = "".join(w["text"] for w in group)
                if shared[i] and label != shared[i]:
                    label = shared[i] + "（" + label.replace(shared[i], "", 1) + "）"
                labels.append(label)
                if group:
                    box = (
                        min(w["x0"] for w in group),
                        min(w["top"] for w in group),
                        max(w["x1"] for w in group),
                        max(w["bottom"] for w in group),
                    )
                    cells.append(_cell(f"h{i}", 0, i, label, box, page.width, page.height))
            table_id = f"segment_columns_p{pg}"
            # One table per page; retain every numeric candidate as a separate row in IR.
            for oi, obs in enumerate(observations):
                if (
                    obs.value_status != "observed"
                    or not obs.span_evidence
                    or obs.span_evidence[0].physical_page != pg
                ):
                    continue
                span = obs.span_evidence[-1]
                targets = [
                    line_item
                    for line_item in lines
                    if any(line_item["text"] in part.verbatim_quote for part in obs.span_evidence)
                    and re.sub(r"[\s()]", "", obs.raw_value or "")
                    in re.sub(r"[\s()]", "", line_item["text"])
                ]
                target = targets[0] if len(targets) == 1 else None
                if target is None:
                    unresolved = True
                    continue
                raw = re.sub(r"[\s()]", "", obs.raw_value or "")
                found = [
                    w
                    for w in words
                    if abs(w["top"] - target["top"]) < 3 and re.sub(r"[\s()]", "", w["text"]) == raw
                ]
                if len(found) != 1:
                    unresolved = True
                    continue
                w = found[0]
                x = (w["x0"] + w["x1"]) / 2
                col = min(range(len(centers)), key=lambda j: abs(centers[j] - x))
                label = labels[col]
                if not label or label == "合计" or not headers[col]:
                    unresolved = True
                    continue
                basis = next(
                    (b for b in ("对外交易收入", "分部间交易收入") if b in obs.member_label), ""
                )
                if basis:
                    label += f"（{basis}）"
                # The header is read back from original text, independently of the IR cell label.
                txt = sections[(pg, span.section_id)]
                hints = [line_item["text"] for line_item in header_lines]
                hspans = []
                for hint in hints:
                    h = MultiPassTextGrounder.align_verbatim_span(
                        txt,
                        hint,
                        document_version_id=bundle.document_version_id,
                        physical_page=pg,
                        section_id=span.section_id,
                    )
                    if h:
                        hspans.append(h)
                if not hspans:
                    unresolved = True
                    continue
                box = (w["x0"], w["top"], w["x1"], w["bottom"])
                cells.append(_cell(f"v{oi}", oi + 1, col, w["text"], box, page.width, page.height))
                observations[oi] = obs.model_copy(
                    update={
                        "member_label": label,
                        "cell_evidence": tuple(
                            CellRef(
                                document_version_id=bundle.document_version_id,
                                physical_page=pg,
                                table_id=table_id,
                                cell_id=c.cell_id,
                                bbox=c.bbox,
                                raw_text=c.raw_text,
                            )
                            for c in cells
                            if c.cell_id in {f"h{col}", f"v{oi}"}
                        ),
                        "span_evidence": (*hspans, *obs.span_evidence),
                    }
                )
            # Preserve the native cells of the current schedule independently of what the
            # extractor returned. A repair can only recover a value present in this grid.
            detail_rows = _detail_grid(
                lines[first : first + 3],
                words,
                centers,
                headers,
                labels,
                cells,
                len(observations),
                page.width,
                page.height,
            )
            if cells:
                table = IRTable(
                    table_id=table_id,
                    kind="context",
                    title="Segment column bindings",
                    continuation_of=None,
                    row_count=len(observations) + 1 + detail_rows,
                    column_count=len(centers),
                    header_tree=(),
                    unit_evidence_ids=(),
                    scope_evidence_ids=(),
                    cells=tuple(cells),
                )
                pages.append(
                    IRPage(
                        physical_page=pg,
                        printed_page=None,
                        width=page.width,
                        height=page.height,
                        rotation=0,
                        tables=(table,),
                    )
                )
    by_page = {p.physical_page: p for p in pages}
    pages = [by_page.get(p.physical_page, p) for p in inventory]
    ir = DocumentIR(
        schema_version="document_ir.v1",
        document_version_id=bundle.document_version_id,
        source_bytes_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        parser_name="segment_geometry",
        parser_revision="2",
        parse_config_hash=hashlib.sha256(b"column-header-v2").hexdigest(),
        pages=tuple(pages),
        evidence_sets=(),
        issues=(),
    )
    issues = tuple(i for i in bundle.issues if i.code != "SEGMENT_COLUMN_IDENTITY_UNVERIFIED")
    if unresolved:
        issues += (
            GeneralIssue(
                code="SEGMENT_COLUMN_IDENTITY_UNVERIFIED", reason="Ambiguous geometry", item_id=None
            ),
        )
    return bundle.model_copy(update={"observations": tuple(observations), "issues": issues}), ir


def _detail_grid(
    lines: Sequence[dict[str, Any]],
    words: Sequence[dict[str, Any]],
    centers: list[float],
    headers: list[list[dict[str, Any]]],
    labels: list[str],
    cells: list[IRCell],
    observed_count: int,
    width: float,
    height: float,
) -> int:
    row_count = 0
    for line in lines:
        match = re.fullmatch(r"(对外交易收入|分部间交易收入|分部收入|合计)\s+(.+)", line["text"])
        if not match:
            break
        if match[1] == "合计" and (
            row_count != 2
            or not lines[0]["text"].startswith("对外交易收入")
            or not lines[1]["text"].startswith("分部间交易收入")
        ):
            break
        # A closing parenthesis may be represented by a distinct PDF word.
        tokens = re.findall(r"\(\s*[\d,.]+\s*\)|-?[\d,.]+|-", match[2])
        if len(tokens) != len(centers) or re.sub(r"\s+", "", "".join(tokens)) != re.sub(
            r"\s+", "", match[2]
        ):
            break
        row_count += 1
        for col, token in enumerate(tokens):
            if (
                not headers[col]
                or not labels[col]
                or labels[col] in {"合计", "总计"}
                or token == "-"
            ):
                continue
            raw = token.strip("() ").lstrip("-")
            hits = [
                w
                for w in words
                if abs(w["top"] - line["top"]) < 3 and w["text"].strip("() ").lstrip("-") == raw
            ]
            if len(hits) != 1:
                continue
            w = hits[0]
            x = (w["x0"] + w["x1"]) / 2
            if min(range(len(centers)), key=lambda j: abs(centers[j] - x)) != col:
                continue
            if token != w["text"]:
                continue
            box = (w["x0"], w["top"], w["x1"], w["bottom"])
            cells.append(
                _cell(
                    f"detail_{match[1]}_{col}",
                    observed_count + row_count,
                    col,
                    token,
                    box,
                    width,
                    height,
                )
            )
    return row_count


def _cell(
    cid: str, row: int, col: int, text: str, box: tuple[float, ...], width: float, height: float
) -> IRCell:
    x0, y0, x1, y1 = box
    return IRCell(
        cell_id=cid,
        row_index=row,
        column_index=col,
        row_span=1,
        column_span=1,
        raw_text=text,
        native_bbox=(x0, y0, x1, y1),
        bbox=(x0 / width, y0 / height, x1 / width, y1 / height),
        transform=(1 / width, 0, 0, 1 / height, 0, 0),
    )
