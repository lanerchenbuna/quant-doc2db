"""Reversible page geometry, CropBox offset handling, and 0/90/180/270 rotation transforms."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, cast

from quant_doc2db.contracts.common import Affine, BBox, NativeBBox
from quant_doc2db.contracts.ir import IRCell

ValidRotation = Literal[0, 90, 180, 270]
_MIN_SPAN_PT = 1e-2


def normalize_rotation(raw_rotation: int | float | None) -> ValidRotation:
    angle = int(raw_rotation or 0) % 360
    if angle in (0, 90, 180, 270):
        return cast(ValidRotation, angle)
    raise ValueError(f"unsupported PDF page rotation: {raw_rotation}")


@dataclass(frozen=True)
class PageGeometry:
    """Visual top-left page box (accounting for CropBox offset and rotation) in PDF points."""

    origin_x: float
    origin_y: float
    width: float
    height: float
    rotation: ValidRotation

    def __post_init__(self) -> None:
        if not (
            math.isfinite(self.origin_x)
            and math.isfinite(self.origin_y)
            and math.isfinite(self.width)
            and math.isfinite(self.height)
            and self.width > 0
            and self.height > 0
        ):
            raise ValueError("invalid page geometry dimensions")

    @property
    def transform(self) -> Affine:
        return (
            1.0 / self.width,
            0.0,
            0.0,
            1.0 / self.height,
            -self.origin_x / self.width,
            -self.origin_y / self.height,
        )

    def clamp_and_project(
        self, raw_box: tuple[float, float, float, float]
    ) -> tuple[NativeBBox, BBox]:
        """Clamps native points into the visual CropBox/MediaBox and projects to [0, 1] BBox."""
        min_x = self.origin_x
        max_x = self.origin_x + self.width
        min_y = self.origin_y
        max_y = self.origin_y + self.height

        x0 = min(max(float(raw_box[0]), min_x), max_x - _MIN_SPAN_PT)
        y0 = min(max(float(raw_box[1]), min_y), max_y - _MIN_SPAN_PT)
        x1 = max(min(float(raw_box[2]), max_x), x0 + _MIN_SPAN_PT)
        y1 = max(min(float(raw_box[3]), max_y), y0 + _MIN_SPAN_PT)

        native: NativeBBox = (x0, y0, x1, y1)
        a, b, c, d, e, f = self.transform
        pts = [(a * x + c * y + e, b * x + d * y + f) for x in (x0, x1) for y in (y0, y1)]
        norm: BBox = (
            max(0.0, min(p[0] for p in pts)),
            max(0.0, min(p[1] for p in pts)),
            min(1.0, max(p[0] for p in pts)),
            min(1.0, max(p[1] for p in pts)),
        )
        return native, norm


def backproject_bbox(bbox: BBox, transform: Affine) -> NativeBBox:
    """Inverts any non-singular 2D affine transform (including rotated axes & CropBox shifts)."""
    a, b, c, d, e, f = transform
    det = a * d - b * c
    if not math.isfinite(det) or abs(det) < 1e-15:
        raise ValueError("singular affine transform cannot be inverted")

    inv_a = d / det
    inv_b = -b / det
    inv_c = -c / det
    inv_d = a / det

    ux0, uy0, ux1, uy1 = bbox
    native_pts = [
        (
            inv_a * (ux - e) + inv_c * (uy - f),
            inv_b * (ux - e) + inv_d * (uy - f),
        )
        for ux in (ux0, ux1)
        for uy in (uy0, uy1)
    ]
    return (
        min(p[0] for p in native_pts),
        min(p[1] for p in native_pts),
        max(p[0] for p in native_pts),
        max(p[1] for p in native_pts),
    )


def backproject_cell(cell: IRCell) -> NativeBBox:
    return backproject_bbox(cell.bbox, cell.transform)
