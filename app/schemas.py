"""请求/响应模型。"""
from __future__ import annotations

from typing import Any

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


# ------------------------------------------------------------ 接边复核

# 差限字段的常见同义命名，提交时统一归一到 limit_mm
_LIMIT_ALIASES = (
    "tolerance_mm", "tol_mm", "limit", "max_diff_mm",
    "diff_limit_mm", "difference_limit_mm", "threshold_mm",
)


class SeamReviewIn(RectangleIn):
    """接边复核请求：闭矩形 + 非负毫米差限。

    差限语义：较早测次在较新一端格点上的高程，与较新测次同格高程的
    绝对差**超过**（严格大于）limit_mm 才判为疑似错台；等于限值不报警。
    """

    limit_mm: int = Field(
        ..., ge=0,
        description="非负毫米差限；同格两测次高程绝对差严格超过该值时返回疑似错台",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_limit_alias(cls, data: Any) -> Any:
        if isinstance(data, dict) and "limit_mm" not in data:
            for alias in _LIMIT_ALIASES:
                if alias in data:
                    data = dict(data)
                    data["limit_mm"] = data[alias]
                    break
        return data


class SeamPointOut(BaseModel):
    x: int
    y: int


class SeamEndpointOut(SeamPointOut):
    """边的一个端点：坐标 + 该格当前来源测次与高程（领图取数口径）。"""

    round_no: str
    elevation_mm: int | None = None


class SeamEdgeOut(BaseModel):
    """一条受检邻边的复核结果（疑似错台与无对照共用此结构）。"""

    edge_id: str
    orientation: str  # horizontal | vertical
    x1: int
    y1: int
    x2: int
    y2: int
    endpoints: list[SeamEndpointOut]

    # 规范端点顺序（横边左->右、竖边下->上）上的两端来源测次
    round_no_1: str
    round_no_2: str
    # 按收件 seq 分出的较早/较新测次
    earlier_round_no: str
    newer_round_no: str

    # 同格对照发生的格点 = 较新来源端点
    compare_point: SeamPointOut
    compare_x: int
    compare_y: int

    # 同格两笔高程；无对照时 earlier_elevation_mm/diff_mm 为 None
    earlier_elevation_mm: int | None = None
    newer_elevation_mm: int | None = None
    diff_mm: int | None = None

    # 本次差限下的状态：suspect | within_limit | uncompared
    status: str
    is_suspect: bool

    # 兼容同义字段（与主字段同值）
    difference_mm: int | None = None
    abs_diff_mm: int | None = None
    reference_elevation_mm: int | None = None
    comparison_elevation_mm: int | None = None
    round_nos: list[str] = []
    elevations_mm: list[int | None] = []


class SeamReviewOut(BaseModel):
    x_min: int
    x_max: int
    y_min: int
    y_max: int
    limit_mm: int

    # 本次结果是否直接复用了矩形比对缓存（改差限/未触及格域时为 true）
    cache_hit: bool
    # 本次复核对应的数据触及水位（grid_touches 最大 touch_id）
    snapshot_touch_id: int

    candidate_edge_count: int   # 两端有读数且来自不同测次的边总数
    compared_edge_count: int    # 其中存在同格对照的边数
    within_limit_count: int     # 有对照但差值未超限的边数
    suspect_count: int          # 差值严格超过限的疑似错台边数
    uncompared_count: int       # 没有同格对照的边数

    suspect_edges: list[SeamEdgeOut]
    uncompared_edges: list[SeamEdgeOut]
    # 全部候选边（含未超限与无对照），每条带 status，便于完整核对
    edges: list[SeamEdgeOut]
