"""Immutable document views. Quotes refer to frozen parser text, never model OCR."""

import hashlib
import io
import re
from html.parser import HTMLParser
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pdfplumber


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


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
        if self.suffix == ".pdf":
            with pdfplumber.open(io.BytesIO(self.raw)) as pdf:
                if len(pdf.pages) > 1500:
                    raise ValueError("TOO_MANY_PAGES")
                self.pages = tuple(p.extract_text() or "" for p in pdf.pages)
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
        elif self.suffix in {".txt", ".md"}:
            self.pages = tuple(self.raw.decode("utf-8-sig").split("\f"))
        else:
            raise ValueError("UNSUPPORTED_DOCUMENT_FORMAT")

    def page(self, page: int) -> str:
        if not 1 <= page <= len(self.pages):
            raise ValueError("PAGE_OUT_OF_RANGE")
        return self.pages[page - 1]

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
