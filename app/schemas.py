"""请求/响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class GridCellIn(BaseModel):
    x: int = Field(..., description="格网 X 坐标")
    y: int = Field(..., description="格网 Y 坐标")
    elevation_mm: int = Field(..., description="毫米高程（整数）")


class RoundIn(BaseModel):
    round_no: str = Field(..., min_length=1, description="测次号，全局唯一")
    cells: list[GridCellIn] = Field(..., min_length=1, description="本测次格点读数")

    @model_validator(mode="after")
    def unique_cells(self) -> "RoundIn":
        seen: set[tuple[int, int]] = set()
        for c in self.cells:
            if (c.x, c.y) in seen:
                raise ValueError("同一测次内格坐标必须唯一")
            seen.add((c.x, c.y))
        return self


class WithdrawIn(BaseModel):
    round_no: str = Field(..., min_length=1)


class RectangleIn(BaseModel):
    x_min: int
    x_max: int
    y_min: int
    y_max: int

    @model_validator(mode="after")
    def valid_rectangle(self) -> "RectangleIn":
        if not (self.x_min <= self.x_max and self.y_min <= self.y_max):
            raise ValueError("矩形要求 x_min <= x_max 且 y_min <= y_max")
        return self


class RoundOut(BaseModel):
    round_no: str
    seq: int
    cell_count: int
    received_at: str


class WithdrawOut(BaseModel):
    round_no: str
    withdrawn: bool
    already_withdrawn: bool
    withdrawn_at: str | None = None


class CellOut(BaseModel):
    x: int
    y: int
    elevation_mm: int | None
    is_missing: bool


class ClaimOut(BaseModel):
    claim_id: int
    x_min: int
    x_max: int
    y_min: int
    y_max: int
    cutoff_seq: int
    claimed_at: str
    cell_count: int
    cells: list[CellOut]


class ChangeOut(BaseModel):
    x: int
    y: int
    old_elevation_mm: int | None
    old_is_missing: bool
    new_elevation_mm: int | None
    new_is_missing: bool


class CorrectionOut(BaseModel):
    claim_id: int
    x_min: int
    x_max: int
    y_min: int
    y_max: int
    cutoff_seq: int
    change_count: int
    changes: list[ChangeOut]
