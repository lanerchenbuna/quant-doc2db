"""Immutable document views. Quotes refer to frozen parser text, never model OCR."""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pdfplumber


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def _normalize_box(
    box: tuple[float, float, float, float],
    page_bbox: tuple[float, float, float, float],
) -> tuple[float, float, float, float] | None:
    bx, by, ex, ey = page_bbox
    pw, ph = ex - bx, ey - by
    if pw <= 0 or ph <= 0:
        return None
    x0 = round(min(1.0, max(0.0, (box[0] - bx) / pw)), 6)
    y0 = round(min(1.0, max(0.0, (box[1] - by) / ph)), 6)
    x1 = round(min(1.0, max(0.0, (box[2] - bx) / pw)), 6)
    y1 = round(min(1.0, max(0.0, (box[3] - by) / ph)), 6)
    if x0 >= x1 or y0 >= y1:
        return None
    return (x0, y0, x1, y1)


def _union_boxes(
    boxes: list[tuple[float, float, float, float]],
) -> tuple[float, float, float, float]:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


@dataclass(frozen=True)
class CellGeometrySpan:
    """Deterministic PDF table row/cell text slice bound to normalized page coordinates."""

    page: int
    section_id: str
    start: int
    end: int
    text: str
    bbox: tuple[float, float, float, float]


def _extract_pdf_page_with_cells(
    page_obj: Any,
    page_num: int,
) -> tuple[str, int, tuple[CellGeometrySpan, ...]]:
    raw_text = page_obj.extract_text() or ""
    raw_len = len(raw_text)
    if not (page_obj.lines or page_obj.rects):
        return raw_text, raw_len, ()

    raw_compact = _compact(raw_text)
    chunks: list[tuple[str, str, tuple[float, float, float, float]]] = []

    for t_idx, table in enumerate(page_obj.find_tables()[:8], 1):
        rows = table.extract()
        if not rows:
            continue
        has_wrapped_interleaved = any(
            cell and "\n" in cell and _compact(cell) not in raw_compact
            for row in rows
            for cell in row
        )
        if not has_wrapped_interleaved:
            continue

        hdr_cells = [re.sub(r"\s+", "", c) if c else "" for c in rows[0]]
        use_header = (
            len(rows) >= 2
            and any(hdr_cells)
            and not any(re.search(r"\d{3,}", h) for h in hdr_cells)
        )

        row_entries: list[tuple[str, tuple[float, float, float, float]]] = []
        table_norm_box = _normalize_box(table.bbox, page_obj.bbox) or (0.0, 0.0, 1.0, 1.0)

        for r_idx, row in enumerate(rows[:60]):
            if not any(c and c.strip() for c in row):
                continue
            if r_idx == 0 and use_header:
                parts = [c.strip() for c in row if c and c.strip()]
                line = f"[表{t_idx}表头] " + " | ".join(parts)
            else:
                parts = []
                for c_idx, cell in enumerate(row):
                    if not cell or not cell.strip():
                        continue
                    val = cell.strip()
                    hdr = hdr_cells[c_idx] if (use_header and c_idx < len(hdr_cells)) else ""
                    parts.append(f"{hdr}: {val}" if hdr else val)
                line = f"[表{t_idx}行{r_idx + 1}] " + " | ".join(parts)

            raw_boxes: list[tuple[float, float, float, float]] = []
            if r_idx < len(table.rows):
                raw_boxes = [b for b in table.rows[r_idx].cells if b is not None]
            row_norm = (
                _normalize_box(_union_boxes(raw_boxes), page_obj.bbox)
                if raw_boxes
                else table_norm_box
            ) or table_norm_box
            row_entries.append((line, row_norm))

        buf_lines: list[str] = []
        buf_boxes: list[tuple[float, float, float, float]] = []
        buf_len = 0
        chunk_idx = 1
        for line, rbox in row_entries:
            if buf_lines and buf_len + len(line) + 1 > 750:
                sec_id = f"agent_page_{page_num}_table_{t_idx}_part_{chunk_idx}"
                chunks.append((sec_id, "\n".join(buf_lines), _union_boxes(buf_boxes)))
                buf_lines, buf_boxes, buf_len = [], [], 0
                chunk_idx += 1
            buf_lines.append(line)
            buf_boxes.append(rbox)
            buf_len += len(line) + 1
        if buf_lines:
            sec_id = f"agent_page_{page_num}_table_{t_idx}_part_{chunk_idx}"
            chunks.append((sec_id, "\n".join(buf_lines), _union_boxes(buf_boxes)))

    if not chunks:
        return raw_text, raw_len, ()

    parts_out = [raw_text]
    cursor = raw_len
    spans: list[CellGeometrySpan] = []
    for sec_id, chunk_text, bbox in chunks:
        sep = "\n\n" if cursor > 0 else ""
        parts_out.append(sep)
        cursor += len(sep)
        start = cursor
        parts_out.append(chunk_text)
        cursor += len(chunk_text)
        spans.append(
            CellGeometrySpan(
                page=page_num,
                section_id=sec_id,
                start=start,
                end=cursor,
                text=chunk_text,
                bbox=bbox,
            )
        )
    return "".join(parts_out), raw_len, tuple(spans)


class VisibleHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head"}:
            self.hidden += 1
        if not self.hidden and tag in {"p", "div", "br", "tr", "section", "h1", "h2"}:
            self.parts.append("\n")
        if not self.hidden and tag in {"td", "th"}:
            self.parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


class Document:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.raw = self.path.read_bytes()
        if len(self.raw) > 100_000_000:
            raise ValueError("DOCUMENT_TOO_LARGE")
        self.sha256 = digest(self.raw)
        self.document_id = uuid5(NAMESPACE_URL, "quant-doc2db:agent:" + self.sha256)
        self.suffix = path.suffix.lower()
        self.cell_spans: dict[int, tuple[CellGeometrySpan, ...]] = {}
        if self.suffix == ".pdf":
            with pdfplumber.open(io.BytesIO(self.raw)) as pdf:
                if len(pdf.pages) > 1500:
                    raise ValueError("TOO_MANY_PAGES")
                pages_list: list[str] = []
                raw_lengths: list[int] = []
                for p_num, p_obj in enumerate(pdf.pages, 1):
                    full_text, raw_len, spans = _extract_pdf_page_with_cells(p_obj, p_num)
                    pages_list.append(full_text)
                    raw_lengths.append(raw_len)
                    if spans:
                        self.cell_spans[p_num] = spans
                self.pages = tuple(pages_list)
                self.raw_page_lengths = tuple(raw_lengths)
        elif self.suffix in {".htm", ".html", ".xhtml", ".xml"}:
            parser = VisibleHTML()
            declaration = re.search(rb"charset\s*=\s*[\"']?([a-zA-Z0-9_-]+)", self.raw[:8192])
            encoding = declaration[1].decode("ascii").lower() if declaration else "utf-8-sig"
            # Declared encodings only; original bytes are never rewritten or guessed.
            allowed = {
                "utf-8": "utf-8-sig",
                "utf8": "utf-8-sig",
                "utf-8-sig": "utf-8-sig",
                "gb2312": "gb18030",
                "gbk": "gb18030",
                "gb18030": "gb18030",
                "big5": "big5",
            }
            if encoding not in allowed:
                raise ValueError("UNSUPPORTED_DECLARED_HTML_ENCODING")
            parser.feed(self.raw.decode(allowed[encoding]))
            self.pages = ("".join(parser.parts),)
            self.raw_page_lengths = tuple(len(t) for t in self.pages)
        elif self.suffix in {".txt", ".md"}:
            self.pages = tuple(self.raw.decode("utf-8-sig").split("\f"))
            self.raw_page_lengths = tuple(len(t) for t in self.pages)
        else:
            raise ValueError("UNSUPPORTED_DOCUMENT_FORMAT")

    def page(self, page: int) -> str:
        if not 1 <= page <= len(self.pages):
            raise ValueError("PAGE_OUT_OF_RANGE")
        return self.pages[page - 1]

    def locate_span_geometry(
        self, page: int, start: int, end: int
    ) -> tuple[str, tuple[float, float, float, float] | None]:
        overlapping = [s for s in self.cell_spans.get(page, ()) if s.start < end and s.end > start]
        if not overlapping:
            return f"agent_page_{page}", None
        if len(overlapping) == 1 and overlapping[0].start <= start and end <= overlapping[0].end:
            return overlapping[0].section_id, overlapping[0].bbox
        return overlapping[0].section_id, _union_boxes([s.bbox for s in overlapping])

    def unchanged(self) -> None:
        if digest(self.path.read_bytes()) != self.sha256:
            raise ValueError("SOURCE_BYTES_CHANGED")

    def overview(self) -> dict[str, object]:
        return {
            "source_sha256": self.sha256,
            "format": self.suffix,
            "page_count": len(self.pages),
            "pages": [
                {"page": n, "characters": len(t), "preview": t[:160]}
                for n, t in enumerate(self.pages, 1)
            ],
            "image_only_pages": [n for n, t in enumerate(self.pages, 1) if not t.strip()],
            "ocr_available": False,
        }

    def tables(self, page: int) -> dict[str, object]:
        self.page(page)
        if self.suffix != ".pdf":
            return {
                "text": self.page(page)[:18000],
                "note": "HTML/text layout; use exact page quotes",
            }
        with pdfplumber.open(io.BytesIO(self.raw)) as pdf:
            tables = pdf.pages[page - 1].find_tables()
            return {
                "tables": [{"bbox": list(t.bbox), "rows": t.extract()[:100]} for t in tables[:8]],
                "table_count": len(tables),
                "truncated": len(tables) > 8,
            }

    def crop(self, page: int, bbox: tuple[float, float, float, float] | None) -> bytes:
        self.page(page)
        if self.suffix != ".pdf":
            raise ValueError("IMAGE_TOOL_REQUIRES_PDF")
        with pdfplumber.open(io.BytesIO(self.raw)) as pdf:
            p = pdf.pages[page - 1]
            if bbox:
                x0, y0, x1, y1 = bbox
                bx, by, ex, ey = p.bbox
                p = p.crop(
                    (
                        bx + x0 * (ex - bx),
                        by + y0 * (ey - by),
                        bx + x1 * (ex - bx),
                        by + y1 * (ey - by),
                    )
                )
            out = io.BytesIO()
            p.to_image(resolution=120).save(out, format="PNG")
            return out.getvalue()
