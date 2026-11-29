"""Original-page coordinate backprojection and text/crop readback verifier (DESIGN §5.2, W3.1)."""

from __future__ import annotations

import hashlib
import io
import logging
import re
from pathlib import Path
from typing import Literal

import pdfplumber

from quant_doc2db.contracts.common import BBox, Contract, NativeBBox
from quant_doc2db.contracts.ir import DocumentIR, IRCell
from quant_doc2db.parsing.adapter import ParseError
from quant_doc2db.parsing.geometry import backproject_cell


class BackprojectionReport(Contract):
    schema_version: Literal["backprojection_report.v1"] = "backprojection_report.v1"
    physical_page: int
    table_id: str
    cell_id: str
    ir_raw_text: str
    reextracted_text: str
    text_verified: bool
    normalized_bbox: BBox
    stored_native_bbox: NativeBBox
    recovered_native_bbox: NativeBBox
    max_coordinate_delta_pt: float
    crop_image_path: str | None


class Backprojector:
    """Projects normalized IRCell bboxes back to native PDF coordinates and re-reads PDF text."""

    @staticmethod
    def verify_cell(
        pdf_path: Path,
        ir: DocumentIR,
        *,
        physical_page: int,
        table_id: str,
        cell_id: str,
        crop_output: Path | None = None,
        margin_pt: float = 1.5,
        resolution_dpi: int = 150,
    ) -> BackprojectionReport:
        if not pdf_path.is_file():
            raise ParseError("PDF_FILE_NOT_FOUND")
        pdf_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        if pdf_sha != ir.source_bytes_sha256:
            raise ParseError("BACKPROJECT_SOURCE_HASH_MISMATCH")

        cell: IRCell | None = ir.cell_index().get((physical_page, table_id, cell_id))
        if cell is None:
            raise ParseError("BACKPROJECT_CELL_NOT_FOUND")

        recovered = backproject_cell(cell)
        max_delta = max(abs(a - b) for a, b in zip(recovered, cell.native_bbox, strict=True))
        if max_delta > 1e-4:
            raise ParseError("BACKPROJECT_GEOMETRY_DRIFT")

        pdfminer_logger = logging.getLogger("pdfminer")
        prev_lvl = pdfminer_logger.level
        pdfminer_logger.setLevel(logging.ERROR)
        try:
            with pdfplumber.open(pdf_path) as pdf:
                if physical_page < 1 or physical_page > len(pdf.pages):
                    raise ParseError("BACKPROJECT_PAGE_OUT_OF_RANGE")
                page = pdf.pages[physical_page - 1]
                px0, py0, px1, py1 = (float(v) for v in page.bbox)
                query_box = (
                    max(px0, recovered[0] - margin_pt),
                    max(py0, recovered[1] - margin_pt),
                    min(px1, recovered[2] + margin_pt),
                    min(py1, recovered[3] + margin_pt),
                )
                cropped = page.crop(query_box)
                reextracted = (cropped.extract_text() or "").strip()

                saved_crop_str: str | None = None
                if crop_output is not None:
                    crop_output.parent.mkdir(parents=True, exist_ok=True)
                    visual_pad = max(margin_pt, 6.0)
                    vis_box = (
                        max(px0, recovered[0] - visual_pad),
                        max(py0, recovered[1] - visual_pad),
                        min(px1, recovered[2] + visual_pad),
                        min(py1, recovered[3] + visual_pad),
                    )
                    img = page.crop(vis_box).to_image(resolution=resolution_dpi)
                    img.draw_rect(recovered, stroke="red", stroke_width=2)
                    img.save(crop_output)
                    saved_crop_str = str(crop_output)
                page.close()
        finally:
            pdfminer_logger.setLevel(prev_lvl)

        expected_compact = re.sub(r"\s+", "", cell.raw_text)
        actual_compact = re.sub(r"\s+", "", reextracted)
        verified = (
            actual_compact == expected_compact
            if not expected_compact
            else expected_compact in actual_compact
        )
        return BackprojectionReport(
            physical_page=physical_page,
            table_id=table_id,
            cell_id=cell_id,
            ir_raw_text=cell.raw_text,
            reextracted_text=reextracted,
            text_verified=verified,
            normalized_bbox=cell.bbox,
            stored_native_bbox=cell.native_bbox,
            recovered_native_bbox=recovered,
            max_coordinate_delta_pt=max_delta,
            crop_image_path=saved_crop_str,
        )

    @staticmethod
    def crop_cell_png_bytes(
        pdf_path: Path,
        ir: DocumentIR,
        *,
        physical_page: int,
        table_id: str,
        cell_id: str,
        include_row_band: bool = True,
        resolution_dpi: int = 150,
    ) -> bytes:
        """Renders a focused PNG crop around the cell (and row label band) for Vision APIs."""
        if not pdf_path.is_file():
            raise ParseError("PDF_FILE_NOT_FOUND")
        cell = ir.cell_index().get((physical_page, table_id, cell_id))
        if cell is None:
            raise ParseError("BACKPROJECT_CELL_NOT_FOUND")
        recovered = backproject_cell(cell)

        pdfminer_logger = logging.getLogger("pdfminer")
        prev_lvl = pdfminer_logger.level
        pdfminer_logger.setLevel(logging.ERROR)
        try:
            with pdfplumber.open(pdf_path) as pdf:
                if physical_page < 1 or physical_page > len(pdf.pages):
                    raise ParseError("BACKPROJECT_PAGE_OUT_OF_RANGE")
                page = pdf.pages[physical_page - 1]
                px0, py0, px1, py1 = (float(v) for v in page.bbox)
                if include_row_band:
                    vis_box = (
                        px0,
                        max(py0, recovered[1] - 18.0),
                        px1,
                        min(py1, recovered[3] + 10.0),
                    )
                else:
                    vis_box = (
                        max(px0, recovered[0] - 8.0),
                        max(py0, recovered[1] - 8.0),
                        min(px1, recovered[2] + 8.0),
                        min(py1, recovered[3] + 8.0),
                    )
                img = page.crop(vis_box).to_image(resolution=resolution_dpi)
                img.draw_rect(recovered, stroke="red", stroke_width=2)
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                page.close()
                return buf.getvalue()
        finally:
            pdfminer_logger.setLevel(prev_lvl)

    @staticmethod
    def crop_page_text_band_png_bytes(
        pdf_path: Path,
        *,
        physical_page: int,
        match_text: str,
        header_Context_pts: float = 110.0,
        row_pad_pts: float = 24.0,
        resolution_dpi: int = 150,
    ) -> bytes | None:
        """Renders a PNG crop of the table band (headers + target row) on `physical_page`."""
        pdfminer_logger = logging.getLogger("pdfminer")
        prev_lvl = pdfminer_logger.level
        pdfminer_logger.setLevel(logging.ERROR)
        try:
            with pdfplumber.open(pdf_path) as pdf:
                if physical_page < 1 or physical_page > len(pdf.pages):
                    return None
                page = pdf.pages[physical_page - 1]
                px0, py0, px1, py1 = page.bbox
                words = page.extract_words() or []
                needle = match_text.strip().strip("()")
                hit = next(
                    (
                        w
                        for w in words
                        if needle and (needle in w.get("text", "") or w.get("text", "") in needle)
                    ),
                    None,
                )
                if hit is not None:
                    wy0 = float(hit["top"]) + py0
                    wy1 = float(hit["bottom"]) + py0
                    wx0 = float(hit["x0"]) + px0
                    wx1 = float(hit["x1"]) + px0
                    vis_box = (
                        px0,
                        max(py0, wy0 - header_Context_pts),
                        px1,
                        min(py1, wy1 + row_pad_pts),
                    )
                    img = page.crop(vis_box).to_image(resolution=resolution_dpi)
                    img.draw_rect((wx0, wy0, wx1, wy1), stroke="red", stroke_width=2)
                else:
                    vis_box = (px0, py0, px1, min(py1, py0 + 360.0))
                    img = page.crop(vis_box).to_image(resolution=resolution_dpi)
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                page.close()
                return buf.getvalue()
        finally:
            pdfminer_logger.setLevel(prev_lvl)
