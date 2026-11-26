"""套准诊断引擎：偏移搜索、白红黑像素图解析、黑压红合成与错格计数。

性能设计（支持 512×512，禁止逐配对逐格重画整图）
--------------------------------------------------
把一整版的可印格打包进 *一个* Python 大整数：格 (x, y) 对应位
``y * stride + x``，stride = width + 8（行之间留 8 bit 保护带，
±4 横移绝不串行）。于是：

- 整版平移 (dx, dy) 等价于一次大整数移位：
  ``delta = dy * stride + dx``，正数左移、负数右移；
- 黑压红合成与逐格计错全部是 C 层大整数 AND/OR/NOT/bit_count，
  每个配对只做若干次 33KB 大整数运算，不为每个配对逐格重画；
- 红/黑各自 81 个偏移的平移结果与线性项只预算一次，
  配对内层只剩与另一版有关的交叉项。

计数公式（R/B 为偏移后的红/黑版，OR/OB/OW 为试印图三色掩码）：

    观察为黑却没印黑：|OB| - |OB&B|
    观察为红却不正确：|OR| - |OR&R| + |OR&R&B|
                      （R 没印，或 R、B 重叠而重叠处只显黑）
    观察为白却有印格：|OW&R| + |OW&B| - |OW&R&B|

    M = |OB| + |OR|
        + (-|OR&R| + |OW&R|)        # 只与红偏移有关，预算
        + (-|OB&B| + |OW&B|)        # 只与黑偏移有关，预算
        + |OR&R&B| - |OW&R&B|       # 配对交叉项
"""
from __future__ import annotations

import base64
import binascii
import io
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from PIL import Image

from .config import MAX_REGISTRATION_SHIFT

# 颜色规范码：0=白，1=红，2=黑
WHITE, RED, BLACK = 0, 1, 2

_TOKEN_MAP: dict[Any, int] = {
    "w": WHITE, "white": WHITE, "白": WHITE, "0": WHITE, 0: WHITE,
    "r": RED, "red": RED, "红": RED, "1": RED, 1: RED,
    "b": BLACK, "black": BLACK, "黑": BLACK, "2": BLACK, 2: BLACK,
}

_PALETTE_RGB = {
    WHITE: (255, 255, 255),
    RED: (255, 0, 0),
    BLACK: (0, 0, 0),
}


class RegistrationInputError(ValueError):
    """试印像素图无法解析或与画布不等大。"""


# ---------------------------------------------------------------- 位图打包

@dataclass(frozen=True)
class CanvasMasks:
    width: int
    height: int
    stride: int
    canvas_mask: int
    red: int = 0
    black: int = 0


def make_canvas_mask(width: int, height: int, stride: int) -> int:
    row_bits = (1 << width) - 1
    mask = 0
    for y in range(height):
        mask |= row_bits << (y * stride)
    return mask


def plate_bitmap_to_int(
    bitmap: bytes, width: int, height: int, stride: int
) -> tuple[int, Optional[tuple[int, int, int, int]]]:
    """把 MSB-first 行优先色部位图转成大整数，同时返回可印格外接框。

    返回 (mask, bbox)；空版 bbox 为 None；
    bbox = (min_x, min_y, max_x, max_y)，坐标均含端点。
    """
    value = 0
    min_x, min_y = width, height
    max_x = max_y = -1
    any_cell = False
    for y in range(height):
        row_base = y * width
        bit_base = y * stride
        for x in range(width):
            idx = row_base + x
            if bitmap[idx >> 3] & (0x80 >> (idx & 7)):
                value |= 1 << (bit_base + x)
                any_cell = True
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    bbox = None if not any_cell else (min_x, min_y, max_x, max_y)
    return value, bbox


# ---------------------------------------------------------------- 像素图解析

def _cell_kind(cell: Any) -> int:
    """把单个像素（颜色名/单字符/编号/RGB 三元组）判成 WHITE/RED/BLACK。"""
    if isinstance(cell, bool):
        raise RegistrationInputError("布尔值不是合法颜色")
    if isinstance(cell, int):
        if cell in _TOKEN_MAP:
            return _TOKEN_MAP[cell]
        raise RegistrationInputError(f"颜色编号只能是 0(白)/1(红)/2(黑)，收到 {cell}")
    if isinstance(cell, str):
        s = cell.strip()
        if s in _TOKEN_MAP:
            return _TOKEN_MAP[s]
        low = s.lower()
        if low in _TOKEN_MAP:
            return _TOKEN_MAP[low]
        if low.startswith("#"):
            rgb = _hex_to_rgb(low)
            return _classify_rgb(rgb)
        raise RegistrationInputError(
            f"无法识别的颜色 {cell!r}，请用 white/red/black（或 w/r/b、白/红/黑、0/1/2）"
        )
    if isinstance(cell, (list, tuple)) and 3 <= len(cell) <= 4:
        try:
            rgb = (int(cell[0]), int(cell[1]), int(cell[2]))
        except (TypeError, ValueError):
            raise RegistrationInputError(f"非法 RGB 像素 {cell!r}")
        return _classify_rgb(rgb)
    raise RegistrationInputError(f"无法识别的像素值 {cell!r}")


def _hex_to_rgb(s: str) -> tuple[int, int, int]:
    h = s[1:]
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        raise RegistrationInputError(f"非法十六进制颜色 {s!r}")
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        raise RegistrationInputError(f"非法十六进制颜色 {s!r}")


def _classify_rgb(rgb: tuple[int, int, int]) -> int:
    """按与调色色板的欧氏距离归类到纯白/纯红/纯黑。"""
    r, g, b = rgb
    best, best_dist = WHITE, None
    for kind, (pr, pg, pb) in _PALETTE_RGB.items():
        d = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
        if best_dist is None or d < best_dist:
            best, best_dist = kind, d
    return best


def _row_to_kinds(row: Any, width: int, row_index: int) -> list[int]:
    if isinstance(row, str):
        # 紧凑字符串行：每个字符一格，如 "WRB012白红黑"
        kinds: list[int] = []
        for ch in row:
            if ch.isspace():
                continue
            kinds.append(_cell_kind(ch))
    elif isinstance(row, (list, tuple)):
        kinds = [_cell_kind(c) for c in row]
    else:
        raise RegistrationInputError(f"第 {row_index} 行必须是数组或字符串")
    if len(kinds) != width:
        raise RegistrationInputError(
            f"第 {row_index} 行有 {len(kinds)} 格，画布每行应为 {width} 格"
        )
    return kinds


def parse_pixel_grid(grid: Any, width: int, height: int, stride: int) -> tuple[int, int]:
    """把多种 JSON 像素图形态解析为 (obs_red_int, obs_black_int)。

    支持：
    - H 行 × W 格的二维数组（颜色名/字符/编号/RGB）；
    - H 个长度 W 的紧凑字符串（"WRB..."、"白红黑..."、"012..."）；
    - 长度 W*H 的一维数组。
    """
    total = width * height
    if isinstance(grid, dict):
        for key in ("pixels", "grid", "cells", "rows", "data"):
            if key in grid:
                return parse_pixel_grid(grid[key], width, height, stride)
        raise RegistrationInputError("图像对象中找不到 pixels/rows 等像素数组")

    flat: Optional[list[Any]] = None
    if isinstance(grid, list) and grid and not isinstance(grid[0], (list, tuple, str)):
        flat = grid
    elif isinstance(grid, list) and len(grid) == height and (
        not grid or isinstance(grid[0], (list, tuple, str))
    ):
        red_v = black_v = 0
        for y, row in enumerate(grid):
            kinds = _row_to_kinds(row, width, y)
            base = y * stride
            for x, kind in enumerate(kinds):
                if kind == RED:
                    red_v |= 1 << (base + x)
                elif kind == BLACK:
                    black_v |= 1 << (base + x)
        return red_v, black_v
    elif isinstance(grid, list):
        # 空列表等异常形态落到下面的长度检查
        flat = grid  # type: ignore[assignment]

    if flat is not None:
        if len(flat) != total:
            raise RegistrationInputError(
                f"一维像素数组长度 {len(flat)}，画布 {width}×{height} 应为 {total}"
            )
        red_v = black_v = 0
        for i, cell in enumerate(flat):
            kind = _cell_kind(cell)
            y, x = divmod(i, width)
            if kind == RED:
                red_v |= 1 << (y * stride + x)
            elif kind == BLACK:
                black_v |= 1 << (y * stride + x)
        return red_v, black_v

    raise RegistrationInputError("pixels 必须是二维像素数组或长度为宽×高的一维数组")


def decode_png_bytes(data: bytes, width: int, height: int, stride: int) -> tuple[int, int]:
    """解码上传的白红黑 PNG/JPG 等图片并逐像素归类。"""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:  # Pillow 抛多种异常，统一成 422 语义
        raise RegistrationInputError(f"图片无法解码：{exc}") from exc

    if img.width != width or img.height != height:
        raise RegistrationInputError(
            f"试印图像素尺寸 {img.width}×{img.height} 与画布 {width}×{height} 不等大"
        )

    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, rgba).convert("RGB")
    else:
        img = img.convert("RGB")

    red_v = black_v = 0
    px = img.load()
    for y in range(height):
        base = y * stride
        for x in range(width):
            kind = _classify_rgb(px[x, y][:3])
            if kind == RED:
                red_v |= 1 << (base + x)
            elif kind == BLACK:
                black_v |= 1 << (base + x)
    return red_v, black_v


def decode_base64_image(text: str, width: int, height: int, stride: int) -> tuple[int, int]:
    """接受裸 base64 或 data:image/...;base64, 形式。"""
    s = text.strip()
    if s.startswith("data:"):
        comma = s.find(",")
        if comma < 0:
            raise RegistrationInputError("data URI 缺少逗号分隔段")
        s = s[comma + 1:]
    try:
        data = base64.b64decode(s, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise RegistrationInputError(f"图片 base64 无法解码：{exc}") from exc
    return decode_png_bytes(data, width, height, stride)


# ---------------------------------------------------------------- 偏移与比对

def valid_axis_offsets(
    min_coord: int, max_coord: int, length: int, max_shift: int
) -> list[int]:
    """外接框 [min_coord, max_coord] 平移 d 后不出 [0, length) 的合法 d。"""
    lo = max(-max_shift, -min_coord)
    hi = min(max_shift, length - 1 - max_coord)
    return list(range(lo, hi + 1))


def all_axis_offsets(max_shift: int) -> list[int]:
    return list(range(-max_shift, max_shift + 1))


def _shift_int(value: int, dx: int, dy: int, stride: int, canvas_mask: int) -> int:
    delta = dy * stride + dx
    shifted = (value << delta) if delta >= 0 else (value >> -delta)
    # 合法偏移下不会有印格落入保护带/界外；mask 仅作防御
    return shifted & canvas_mask


def compare_pairings(
    *,
    red_plate: int,
    red_bbox: Optional[tuple[int, int, int, int]],
    black_plate: int,
    black_bbox: Optional[tuple[int, int, int, int]],
    obs_red: int,
    obs_black: int,
    width: int,
    height: int,
    stride: int,
    canvas_mask: int,
    tolerance: int,
    max_shift: int = MAX_REGISTRATION_SHIFT,
    on_started: Optional[Any] = None,
) -> dict[str, Any]:
    """枚举全部合法偏移配对并计数，返回合格配对与统计。

    本函数不碰数据库、不做 IO；on_started 在预算完成、配对枚举开始前
    调用一次（供并发自测设置同步栅栏）。
    """
    axis = all_axis_offsets(max_shift)
    offsets_per_plate_total = len(axis) ** 2
    pairings_total = offsets_per_plate_total**2

    def offsets_for(bbox):
        if bbox is None:
            return [(dx, dy) for dx in axis for dy in axis]
        min_x, min_y, max_x, max_y = bbox
        dxs = valid_axis_offsets(min_x, max_x, width, max_shift)
        dys = valid_axis_offsets(min_y, max_y, height, max_shift)
        return [(dx, dy) for dx in dxs for dy in dys]

    red_offsets = offsets_for(red_bbox)
    black_offsets = offsets_for(black_bbox)

    obs_white = canvas_mask ^ (obs_red | obs_black)
    constant = (obs_red | obs_black).bit_count()

    # 每版：预算平移大整数和只依赖该版的线性错格项
    red_pre: dict[tuple[int, int], tuple[int, int]] = {}
    for dx, dy in red_offsets:
        shifted = _shift_int(red_plate, dx, dy, stride, canvas_mask)
        linear = -(obs_red & shifted).bit_count() + (obs_white & shifted).bit_count()
        red_pre[(dx, dy)] = (shifted, linear)

    black_pre: dict[tuple[int, int], tuple[int, int]] = {}
    for dx, dy in black_offsets:
        shifted = _shift_int(black_plate, dx, dy, stride, canvas_mask)
        linear = -(obs_black & shifted).bit_count() + (obs_white & shifted).bit_count()
        black_pre[(dx, dy)] = (shifted, linear)

    if on_started is not None:
        on_started()

    evaluated: list[dict[str, int]] = []
    qualified: list[dict[str, int]] = []
    best_errors: Optional[int] = None

    # 固定枚举顺序；最后再按错格数/偏移排序
    for rdx, rdy in red_offsets:
        r_shifted, r_linear = red_pre[(rdx, rdy)]
        for bdx, bdy in black_offsets:
            b_shifted, b_linear = black_pre[(bdx, bdy)]
            overlap = r_shifted & b_shifted
            errors = (
                constant
                + r_linear
                + b_linear
                + (obs_red & overlap).bit_count()
                - (obs_white & overlap).bit_count()
            )
            record = {
                "red_dx": rdx,
                "red_dy": rdy,
                "black_dx": bdx,
                "black_dy": bdy,
                "errors": errors,
            }
            evaluated.append(record)
            if best_errors is None or errors < best_errors:
                best_errors = errors
            if errors <= tolerance:
                qualified.append(record)

    qualified.sort(
        key=lambda p: (
            p["errors"], p["red_dx"], p["red_dy"], p["black_dx"], p["black_dy"]
        )
    )

    evaluated_pairings = len(red_offsets) * len(black_offsets)
    return {
        "axis_offsets": axis,
        "offsets_per_plate_total": offsets_per_plate_total,
        "pairings_total": pairings_total,
        "red_valid_offsets": len(red_offsets),
        "black_valid_offsets": len(black_offsets),
        "evaluated_pairings": evaluated_pairings,
        "excluded_out_of_bounds": pairings_total - evaluated_pairings,
        "best_errors": best_errors if best_errors is not None else width * height,
        "qualified": qualified,
        "evaluated": evaluated,
    }


# ---------------------------------------------------------------- 高层封装

def run_analysis(
    *,
    width: int,
    height: int,
    red_bitmap: bytes,
    black_bitmap: bytes,
    obs_red: int,
    obs_black: int,
    tolerance: int,
    max_shift: int = MAX_REGISTRATION_SHIFT,
    on_started: Optional[Any] = None,
) -> dict[str, Any]:
    """从两色 MSB 位图与试印图掩码出发，完成整套偏移搜索与建议。"""
    # 行末保护带宽度取 2×最大偏移，横移 ±max_shift 绝不串行
    stride = width + 2 * max_shift
    canvas_mask = make_canvas_mask(width, height, stride)

    red_plate, red_bbox = plate_bitmap_to_int(
        red_bitmap, width, height, stride
    )
    black_plate, black_bbox = plate_bitmap_to_int(
        black_bitmap, width, height, stride
    )

    comparison = compare_pairings(
        red_plate=red_plate,
        red_bbox=red_bbox,
        black_plate=black_plate,
        black_bbox=black_bbox,
        obs_red=obs_red,
        obs_black=obs_black,
        width=width,
        height=height,
        stride=stride,
        canvas_mask=canvas_mask,
        tolerance=tolerance,
        max_shift=max_shift,
        on_started=on_started,
    )
    corrections = build_corrections(comparison["qualified"])
    return {
        "stride": stride,
        "canvas_mask": canvas_mask,
        "comparison": comparison,
        "corrections": corrections,
    }


# ---------------------------------------------------------------- 校正建议

def describe_move(correction_dx: int, correction_dy: int) -> dict[str, Any]:
    """把带符号校正量（右/下为正）转成方向码与中文说明。"""
    if correction_dx > 0:
        x_dir, x_cells = "right", correction_dx
    elif correction_dx < 0:
        x_dir, x_cells = "left", -correction_dx
    else:
        x_dir, x_cells = "none", 0

    if correction_dy > 0:
        y_dir, y_cells = "down", correction_dy
    elif correction_dy < 0:
        y_dir, y_cells = "up", -correction_dy
    else:
        y_dir, y_cells = "none", 0

    parts: list[str] = []
    if x_cells:
        word = "向右" if x_dir == "right" else "向左"
        parts.append(f"横向{word}调 {x_cells} 格")
    if y_cells:
        word = "向下" if y_dir == "down" else "向上"
        parts.append(f"纵向{word}调 {y_cells} 格")
    instruction = "、".join(parts) if parts else "套准正确，无需调整，保持原位"

    return {
        "x_direction": x_dir,
        "x_cells": x_cells,
        "y_direction": y_dir,
        "y_cells": y_cells,
        "instruction": instruction,
    }


def build_corrections(qualified: Iterable[dict[str, int]]) -> dict[str, dict[str, Any]]:
    """仅当某版在全部合格配对中偏移唯一时，才给该版校正方向与格数。"""
    qualified = list(qualified)
    out: dict[str, dict[str, Any]] = {}
    color_fields = {
        "red": ("red_dx", "red_dy"),
        "black": ("black_dx", "black_dy"),
    }
    for color, (kx, ky) in color_fields.items():
        if not qualified:
            out[color] = {
                "color": color,
                "certain": False,
                "offset": None,
                "correction": None,
                "move": None,
                "instruction": "没有错格数合格的偏移配对，无法给出校正建议",
                "reason": "no_qualified_pairing",
                "candidate_offsets": [],
            }
            continue

        distinct = sorted({(p[kx], p[ky]) for p in qualified})
        if len(distinct) > 1:
            out[color] = {
                "color": color,
                "certain": False,
                "offset": None,
                "correction": None,
                "move": None,
                "instruction": (
                    f"合格配对中{color} 版存在 {len(distinct)} 种不同偏移，"
                    "证据有歧义，暂不给出唯一校正方向"
                ),
                "reason": "ambiguous_offset",
                "candidate_offsets": [{"dx": dx, "dy": dy} for dx, dy in distinct],
            }
            continue

        dx, dy = distinct[0]
        # 搜索偏移 = 把版稿平移到与试印图重合，即试印图文相对画布的错位；
        # 机长调版方向与之相反。
        correction_dx, correction_dy = -dx, -dy
        move = describe_move(correction_dx, correction_dy)
        out[color] = {
            "color": color,
            "certain": True,
            "offset": {"dx": dx, "dy": dy},
            "correction": {"dx": correction_dx, "dy": correction_dy},
            "move": move,
            "instruction": move["instruction"],
            "reason": None,
            "candidate_offsets": [{"dx": dx, "dy": dy}],
        }
    return out
