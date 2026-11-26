"""请求/响应模型。"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

Color = Literal["red", "black"]


class RectangleIn(BaseModel):
    color: Color
    # 左上角格坐标（0 起算），w/h 为格数，必须为正且不越界
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    w: int = Field(ge=1)
    h: int = Field(ge=1)


class RevisionIn(BaseModel):
    # 按从底到顶排列的红黑矩形；重叠格归数组中靠后的矩形
    rectangles: list[RectangleIn] = Field(default_factory=list)
    note: Optional[str] = None


class ManuscriptIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    width: int = Field(ge=1, le=512)
    height: int = Field(ge=1, le=512)


class SignIn(BaseModel):
    # 客户端必须声明它认可的色版编号；与当前编号不一致即拒绝
    version: int = Field(ge=1)
    inspector: str = Field(min_length=1, max_length=100)


class PlateOut(BaseModel):
    color: Color
    version: int
    printable_cells: int
    signed: bool
    signed_version: Optional[int] = None
    inspector: Optional[str] = None
    signed_at: Optional[str] = None


class RevisionResultPlate(BaseModel):
    color: Color
    old_version: int
    new_version: int
    changed: bool
    signed_cleared: bool
    printable_cells: int


class RevisionOut(BaseModel):
    manuscript_id: int
    revision_id: int
    seq: int
    plates: list[RevisionResultPlate]


class ManuscriptOut(BaseModel):
    id: int
    name: str
    width: int
    height: int
    created_at: str
    current_revision_seq: int
    plates: list[PlateOut]


# ---------------------------------------------------------------- 套准诊断

class RegistrationDiagnosisIn(BaseModel):
    """套准诊断 JSON 入参。

    最常见写法：
    ``{"red_version": 1, "black_version": 1, "tolerance": 2,
       "pixels": [["w","r",...], ...]}``
    也支持用 ``image`` 传 base64/ data-URI PNG，以及一维像素数组。
    多个别名字段只是兼容不同调用习惯，/docs 示例用标准名即可。
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    red_version: int = Field(
        ge=1,
        validation_alias=AliasChoices(
            "red_version", "redVersion", "red_plate_version", "redPlateVersion",
            "red_number", "redNumber", "red_no", "redNo", "red",
        ),
    )
    black_version: int = Field(
        ge=1,
        validation_alias=AliasChoices(
            "black_version", "blackVersion", "black_plate_version",
            "blackPlateVersion", "black_number", "blackNumber",
            "black_no", "blackNo", "black",
        ),
    )
    tolerance: int = Field(
        default=0,
        ge=0,
        validation_alias=AliasChoices(
            "tolerance", "max_errors", "allowed_errors",
            "error_tolerance", "allow_errors",
            "max_error_cells", "allowed_error_cells",
            "tolerable_errors", "error_limit",
            "max_wrong_cells", "allowed_wrong_cells", "wrong_cell_tolerance",
        ),
        description="容许错格数：最终可见颜色逐格比对，错格数 ≤ 该值的配对才算合格",
    )
    pixels: Optional[Any] = Field(
        default=None,
        validation_alias=AliasChoices(
            "pixels", "grid", "cells", "pixel_grid", "matrix", "pixel_matrix",
        ),
        description=(
            "与画布等大的白/红/黑像素图：H 行 × W 列；"
            "颜色可用 white/red/black、w/r/b、白/红/黑 或 0/1/2（0 白 1 红 2 黑），"
            "行也可写成 'WRB' 紧凑字符串"
        ),
    )
    image: Optional[Any] = Field(
        default=None,
        validation_alias=AliasChoices(
            "image", "image_base64", "imageBase64", "picture", "test_print", "img",
            "test_image", "testImage", "print_image", "printImage",
        ),
        description="base64 或 data-URI 编码的白红黑 PNG（与 pixels 二选一）",
    )
    width: Optional[int] = Field(
        default=None, ge=1, le=512,
        description="可选；若给出必须与画布宽度一致",
    )
    height: Optional[int] = Field(
        default=None, ge=1, le=512,
        description="可选；若给出必须与画布高度一致",
    )


class OffsetOut(BaseModel):
    dx: int
    dy: int


class PairingOut(BaseModel):
    red_offset: OffsetOut
    black_offset: OffsetOut
    errors: int
    # 平铺别名，方便直接取值
    red_dx: int
    red_dy: int
    black_dx: int
    black_dy: int
    error_count: int
    within_tolerance: bool = True


class MoveOut(BaseModel):
    x_direction: str
    x_cells: int
    y_direction: str
    y_cells: int
    instruction: str


class CorrectionOut(BaseModel):
    color: str
    certain: bool
    offset: Optional[OffsetOut] = None
    correction: Optional[OffsetOut] = None
    move: Optional[MoveOut] = None
    instruction: str
    reason: Optional[str] = None
    candidate_offsets: list[OffsetOut] = Field(default_factory=list)


class DiagnosisSummaryOut(BaseModel):
    possible_pairings: int
    evaluated_pairings: int
    excluded_out_of_bounds: int
    qualified_pairings: int
    best_errors: int
    red_valid_offsets: int
    black_valid_offsets: int


class RegistrationDiagnosisOut(BaseModel):
    manuscript_id: int
    status: str
    canvas: dict
    tolerance: int
    search: dict
    versions: dict
    summary: DiagnosisSummaryOut
    pairings: list[PairingOut]
    # 兼容性别名
    offset_pairings: list[PairingOut]
    qualified_pairings: list[PairingOut]
    matches: list[PairingOut]
    results: list[PairingOut]
    corrections: dict[str, CorrectionOut]
    adjustments: dict[str, CorrectionOut]
    suggestions: dict[str, CorrectionOut]
    red_correction: CorrectionOut
    black_correction: CorrectionOut
    red_adjustment: CorrectionOut
    black_adjustment: CorrectionOut
    advice: dict[str, str]
