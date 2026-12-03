"""Host-owned, exact source blocks. IDs select text; models never calculate offsets."""

from dataclasses import dataclass
from typing import Any

from quant_doc2db.agent.source import Document, digest


@dataclass(frozen=True)
class EvidenceBlock:
    id: str
    page: int
    start: int
    text: str
    bbox: tuple[float, float, float, float] | None = None
    section_id: str | None = None

    def view(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"evidence_id": self.id, "page": self.page, "text": self.text}
        if self.bbox is not None:
            payload["bbox"] = list(self.bbox)
            payload["kind"] = "table_cell_geometry"
        return payload


class EvidenceStore:
    def __init__(self, document: Document) -> None:
        self.document = document
        self.blocks: dict[str, EvidenceBlock] = {}
        for page, text in enumerate(document.pages, 1):
            prose_end = document.raw_page_lengths[page - 1]
            start = 0
            while start < prose_end:
                end = min(start + 800, prose_end)
                if end < prose_end:
                    boundary = max(
                        text.rfind("\n", start + 350, end), text.rfind("。", start + 350, end)
                    )
                    if boundary >= 0:
                        end = boundary + 1
                value = text[start:end]
                token = f"p{page}:{start}:{end}:{digest(value.encode())[:12]}"
                self.blocks[token] = EvidenceBlock(token, page, start, value)
                start = end
            for span in document.cell_spans.get(page, ()):
                token = f"p{page}:cell:{span.start}:{span.end}:{digest(span.text.encode())[:12]}"
                self.blocks[token] = EvidenceBlock(
                    token,
                    page,
                    span.start,
                    span.text,
                    bbox=span.bbox,
                    section_id=span.section_id,
                )
        self.exposed: set[str] = set()

    def expose(self, page: int, start: int = 0, end: int | None = None) -> list[dict[str, Any]]:
        text = self.document.page(page)
        stop = len(text) if end is None else end
        selected = [
            b
            for b in self.blocks.values()
            if b.page == page and b.start < stop and b.start + len(b.text) > start
        ]
        self.exposed.update(b.id for b in selected)
        return [b.view() for b in selected]

    def expose_header_anchors(self, max_chars: int = 3200) -> list[dict[str, Any]]:
        """Expose Page 1 document-level header blocks for cross-page entity anchoring."""
        if not self.document.pages:
            return []
        stop = min(self.document.raw_page_lengths[0], max_chars)
        if stop <= 0:
            return []
        selected = [
            b for b in self.blocks.values() if b.page == 1 and b.bbox is None and b.start < stop
        ]
        self.exposed.update(b.id for b in selected)
        return [{**b.view(), "anchor_role": "page_1_document_header"} for b in selected]

    def resolve(self, ids: tuple[str, ...]) -> dict[str, Any]:
        if not ids or any(i not in self.exposed for i in ids):
            raise ValueError("UNKNOWN_OR_UNSEEN_EVIDENCE_ID")
        blocks = sorted((self.blocks[i] for i in set(ids)), key=lambda b: b.start)
        if len({b.page for b in blocks}) != 1:
            raise ValueError("ONE_FIELD_REQUIRES_ONE_SOURCE_PAGE")
        start, end = blocks[0].start, blocks[-1].start + len(blocks[-1].text)
        if end - start > 5000:
            raise ValueError("EVIDENCE_SPAN_TOO_WIDE")
        self.document.unchanged()
        text = self.document.page(blocks[0].page)
        for block in blocks:
            if text[block.start : block.start + len(block.text)] != block.text:
                raise ValueError("EVIDENCE_TEXT_CHANGED")
        return {"page": blocks[0].page, "start": start, "quote": text[start:end]}

    def inventory(self) -> list[dict[str, Any]]:
        return [
            {"evidence_id": b.id, "page": b.page, "preview": b.text[:100]}
            for b in self.blocks.values()
            if b.id in self.exposed
        ]
