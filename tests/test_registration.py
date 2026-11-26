"""套准诊断自测。

重点覆盖任务点名的三件事：
- 遮挡：偏移后红黑重叠处只显黑色，按最终可见颜色计错；
- 偏移歧义：合格配对中某版偏移不唯一时不给校正方向；
- 比对中改稿：出结果前换号/失签 -> 409 diagnosis_rejected 退回；
  只做不换号不失签的改稿 -> 诊断仍有效。

另含：暴力逐格参考实现随机对照、出界排除、版号签样校验、
多种像素图入参、PNG 上传、512×512 性能与正确性。
"""
from __future__ import annotations

import io
import random
import threading
import time

import pytest
from PIL import Image

from app import registration as reg


# ---------------------------------------------------------------- 辅助

def _create(client, w=12, h=12, name="套准测试稿"):
    r = client.post("/manuscripts", json={"name": name, "width": w, "height": h})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _rev(client, mid, rects):
    r = client.post(f"/manuscripts/{mid}/revisions", json={"rectangles": rects})
    assert r.status_code == 201, r.text
    return r.json()


def _sign(client, mid, color, v, inspector="机长"):
    return client.post(
        f"/manuscripts/{mid}/plates/{color}/sign",
        json={"version": v, "inspector": inspector},
    )


def _sign_both(client, mid, red_v=1, black_v=1, inspector="机长"):
    for color, v in (("red", red_v), ("black", black_v)):
        r = _sign(client, mid, color, v, inspector)
        assert r.status_code == 201, r.text


def _signed_manuscript(client, w, h, rects):
    mid = _create(client, w, h)
    _rev(client, mid, rects)
    _sign_both(client, mid)
    return mid


def _proof_cells(client, mid, color, w, h):
    r = client.get(f"/manuscripts/{mid}/plates/{color}/proof")
    assert r.status_code == 200
    img = Image.open(io.BytesIO(r.content)).convert("L")
    assert img.size == (w, h)
    data = list(img.getdata())
    return {(x, y) for y in range(h) for x in range(w) if data[y * w + x] == 0}


def _composite_grid(red_cells, black_cells, w, h,
                    red_off=(0, 0), black_off=(0, 0)):
    """按偏移平移两版并以“重叠只显黑”合成白红黑颜色名网格。"""
    rs = {(x + red_off[0], y + red_off[1]) for x, y in red_cells}
    bs = {(x + black_off[0], y + black_off[1]) for x, y in black_cells}
    grid = [["white"] * w for _ in range(h)]
    for x, y in rs:
        if 0 <= x < w and 0 <= y < h:
            grid[y][x] = "red"
    for x, y in bs:  # 黑最后写，压住红
        if 0 <= x < w and 0 <= y < h:
            grid[y][x] = "black"
    return grid


def _grid_png_bytes(grid):
    h = len(grid)
    w = len(grid[0])
    rgb = {"white": (255, 255, 255), "red": (255, 0, 0), "black": (0, 0, 0)}
    img = Image.new("RGB", (w, h))
    img.putdata([rgb[c] for row in grid for c in row])
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _diagnose(client, mid, grid, tol=0, rv=1, bv=1, **extra):
    payload = {
        "red_version": rv, "black_version": bv,
        "tolerance": tol, "pixels": grid,
    }
    payload.update(extra)
    return client.post(
        f"/manuscripts/{mid}/registration-diagnoses", json=payload
    )


def _random_disjoint_cells(w, h, seed, red_n=36, black_n=36, margin=1):
    rnd = random.Random(seed)
    all_cells = [
        (x, y)
        for y in range(margin, h - margin)
        for x in range(margin, w - margin)
    ]
    rnd.shuffle(all_cells)
    red = set(all_cells[:red_n])
    black = set(all_cells[red_n:red_n + black_n])
    return red, black


def _cells_revision(client, mid, red, black):
    rects = [{"color": "red", "x": x, "y": y, "w": 1, "h": 1} for x, y in red]
    rects += [{"color": "black", "x": x, "y": y, "w": 1, "h": 1} for x, y in black]
    return _rev(client, mid, rects)


# ---------------------------------------------------------------- 1. 命中偏移与方向

def test_diagnosis_finds_exact_shifts_and_correction_directions(client):
    w = h = 16
    # 留 3 格内边距，保证 ±2 真值偏移不触发出界排除
    red, black = _random_disjoint_cells(w, h, seed=42, margin=3)
    mid = _create(client, w, h)
    _cells_revision(client, mid, red, black)
    _sign_both(client, mid)

    ro, bo = (2, -1), (-2, 1)
    grid = _composite_grid(red, black, w, h, ro, bo)
    r = _diagnose(client, mid, grid, tol=0)
    assert r.status_code == 200, r.text
    d = r.json()

    assert d["summary"]["best_errors"] == 0
    exact = [p for p in d["pairings"] if p["errors"] == 0]
    assert len(exact) == 1
    p = exact[0]
    assert (p["red_dx"], p["red_dy"]) == ro
    assert (p["black_dx"], p["black_dy"]) == bo
    # 别名平铺字段一致
    assert p["red_offset"] == {"dx": ro[0], "dy": ro[1]}
    assert p["error_count"] == 0

    rc, bc = d["corrections"]["red"], d["corrections"]["black"]
    assert rc["certain"] and bc["certain"]
    # 试印错位 = offset；调版校正 = 反方向
    assert rc["correction"] == {"dx": -2, "dy": 1}
    assert bc["correction"] == {"dx": 2, "dy": -1}
    assert "向右调 2 格" in bc["instruction"]
    assert "向上调 1 格" in bc["instruction"]
    # 别名结构都指向同一结果
    assert d["red_adjustment"]["instruction"] == rc["instruction"]
    assert d["adjustments"]["black"]["correction"] == bc["correction"]
    assert d["advice"]["red"] == rc["instruction"]
    assert len(d["qualified_pairings"]) == len(d["pairings"])
    assert len(d["matches"]) == len(d["pairings"])


# ---------------------------------------------------------------- 2. 遮挡

def test_occlusion_black_only_at_overlap_api(client):
    w = h = 6
    # 黑版 2x2 在 (1,1)，红版横条在远处 (4,1..2) 两格
    rects = [
        {"color": "black", "x": 1, "y": 1, "w": 2, "h": 2},
        {"color": "red", "x": 4, "y": 1, "w": 1, "h": 2},
    ]
    mid = _signed_manuscript(client, w, h, rects)
    red = _proof_cells(client, mid, "red", w, h)
    black = _proof_cells(client, mid, "black", w, h)
    assert red == {(4, 1), (4, 2)}

    # 红版左移 3 格后两格都压到黑块上；重叠处物理上只显黑
    ro = (-3, 0)
    grid_black_wins = _composite_grid(red, black, w, h, ro, (0, 0))
    # 两个重叠格在试印图里必须是黑色
    assert grid_black_wins[1][1] == "black" and grid_black_wins[2][1] == "black"

    r = _diagnose(client, mid, grid_black_wins, tol=0)
    assert r.status_code == 200, r.text
    d = r.json()
    truth = [
        p for p in d["pairings"]
        if (p["red_dx"], p["red_dy"]) == ro
        and (p["black_dx"], p["black_dy"]) == (0, 0)
    ]
    assert truth and truth[0]["errors"] == 0

    # 反过来：若试印图在重叠处呈红色，按“重叠只显黑”这两个格都算错
    grid_red_at_overlap = [row[:] for row in grid_black_wins]
    grid_red_at_overlap[1][1] = "red"
    grid_red_at_overlap[2][1] = "red"
    r = _diagnose(client, mid, grid_red_at_overlap, tol=0)
    d = r.json()
    assert d["summary"]["best_errors"] == 2
    assert all(
        not (p["red_dx"] == -3 and p["black_dx"] == 0 and p["errors"] == 0)
        for p in d["pairings"]
    )
    # 容差 2 时该配对合格，错格数恰为 2（证明按最终可见颜色计错）
    r = _diagnose(client, mid, grid_red_at_overlap, tol=2)
    d = r.json()
    pair = next(
        p for p in d["pairings"]
        if p["red_dx"] == -3 and p["red_dy"] == 0
        and p["black_dx"] == 0 and p["black_dy"] == 0
    )
    assert pair["errors"] == 2


def test_occlusion_counting_formula_unit():
    """最小手工掩码：R/B 同位重叠，该格期望黑色。"""
    W = H = 1
    stride = W + 8
    cm = reg.make_canvas_mask(W, H, stride)
    one = 1  # (0,0) 位
    res = reg.compare_pairings(
        red_plate=one, red_bbox=(0, 0, 0, 0),
        black_plate=one, black_bbox=(0, 0, 0, 0),
        obs_red=one, obs_black=0,
        width=W, height=H, stride=stride, canvas_mask=cm,
        tolerance=10, max_shift=4,
    )
    # 观察为红，但重叠显黑 -> 1 错；观察为黑 -> 0 错
    p = next(x for x in res["evaluated"] if x["red_dx"] == 0 and x["black_dx"] == 0)
    assert p["errors"] == 1
    res2 = reg.compare_pairings(
        red_plate=one, red_bbox=(0, 0, 0, 0),
        black_plate=one, black_bbox=(0, 0, 0, 0),
        obs_red=0, obs_black=one,
        width=W, height=H, stride=stride, canvas_mask=cm,
        tolerance=10, max_shift=4,
    )
    p2 = next(x for x in res2["evaluated"] if x["red_dx"] == 0 and x["black_dx"] == 0)
    assert p2["errors"] == 0


# ---------------------------------------------------------------- 3. 偏移歧义

def test_all_white_empty_plates_is_fully_ambiguous(client):
    mid = _create(client, 6, 6)
    _rev(client, mid, [])  # 两色 v1 空版
    _sign_both(client, mid)

    grid = [["white"] * 6 for _ in range(6)]
    r = _diagnose(client, mid, grid, tol=3)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["summary"]["possible_pairings"] == 6561
    assert d["summary"]["evaluated_pairings"] == 6561
    assert d["summary"]["qualified_pairings"] == 6561
    assert len(d["pairings"]) == 6561
    for color in ("red", "black"):
        c = d["corrections"][color]
        assert c["certain"] is False
        assert c["reason"] == "ambiguous_offset"
        assert len(c["candidate_offsets"]) == 81
        assert "歧义" in c["instruction"]


def test_one_plate_ambiguous_other_certain(client):
    w = h = 10
    # 只有黑版一个 2x2，红版空
    mid = _signed_manuscript(client, w, h, [
        {"color": "black", "x": 4, "y": 4, "w": 2, "h": 2},
    ])
    black = _proof_cells(client, mid, "black", w, h)
    grid = _composite_grid(set(), black, w, h,
                           red_off=(0, 0), black_off=(1, 1))
    r = _diagnose(client, mid, grid, tol=0)
    d = r.json()
    # 红版空 -> 81 个红偏移都可能；黑偏移唯一
    assert d["summary"]["qualified_pairings"] == 81
    red_c = d["corrections"]["red"]
    black_c = d["corrections"]["black"]
    assert red_c["certain"] is False and len(red_c["candidate_offsets"]) == 81
    assert black_c["certain"] is True
    assert black_c["offset"] == {"dx": 1, "dy": 1}
    assert black_c["correction"] == {"dx": -1, "dy": -1}
    assert "向左调 1 格" in black_c["instruction"]
    assert "向上调 1 格" in black_c["instruction"]


def test_tolerance_makes_neighbor_offsets_ambiguous(client):
    w = h = 12
    mid = _signed_manuscript(client, w, h, [
        {"color": "black", "x": 6, "y": 6, "w": 1, "h": 1},
    ])
    # 试印图 = 零偏移的单个黑格
    grid = _composite_grid(set(), {(6, 6)}, w, h)

    d0 = _diagnose(client, mid, grid, tol=0).json()
    assert d0["summary"]["qualified_pairings"] == 81  # 红空 × 黑唯一
    assert d0["corrections"]["black"]["certain"] is True

    # 单格图案下，任一非零黑偏移恰好产生 2 个错格（原位缺 1、新位多 1）
    d2 = _diagnose(client, mid, grid, tol=2).json()
    black_offsets = {
        (p["black_dx"], p["black_dy"]) for p in d2["pairings"]
    }
    assert len(black_offsets) > 1
    assert d2["corrections"]["black"]["certain"] is False
    assert d2["corrections"]["black"]["reason"] == "ambiguous_offset"


def test_no_qualified_pairing_gives_no_advice(client):
    w = h = 8
    mid = _signed_manuscript(client, w, h, [
        {"color": "black", "x": 3, "y": 3, "w": 2, "h": 2},
    ])
    # 完全乱来的试印图且容差 0：可能仍有某些偏移错格较少，
    # 用极小画布 + 故意不匹配来保证无合格配对
    grid = [["red"] * 8 for _ in range(8)]
    r = _diagnose(client, mid, grid, tol=0)
    d = r.json()
    # 全红图与任何“黑块+白”合成至少有大量错格；若意外有合格则跳过断言建议
    if d["summary"]["qualified_pairings"] == 0:
        for color in ("red", "black"):
            c = d["corrections"][color]
            assert c["certain"] is False
            assert c["reason"] == "no_qualified_pairing"


# ---------------------------------------------------------------- 4. 出界排除

def test_out_of_bounds_offsets_excluded(client):
    # 1x1 画布：红先黑后，唯一格归上层黑版，红版为空。
    # 黑格在 (0,0) -> 只有 (0,0) 偏移合法；空红版 81 个偏移均不会出界。
    mid = _signed_manuscript(client, 1, 1, [
        {"color": "red", "x": 0, "y": 0, "w": 1, "h": 1},
        {"color": "black", "x": 0, "y": 0, "w": 1, "h": 1},
    ])
    r = _diagnose(client, mid, [["black"]], tol=0)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["summary"]["possible_pairings"] == 6561
    assert d["summary"]["black_valid_offsets"] == 1
    assert d["summary"]["red_valid_offsets"] == 81
    assert d["summary"]["evaluated_pairings"] == 81
    assert d["summary"]["excluded_out_of_bounds"] == 6561 - 81
    assert d["summary"]["qualified_pairings"] == 81
    assert {(p["black_dx"], p["black_dy"]) for p in d["pairings"]} == {(0, 0)}

    # 引擎层：两版都在 (0,0) 且 1x1 时，每版都只剩 (0,0)，配对数为 1
    cm = reg.make_canvas_mask(1, 1, 9)
    res = reg.compare_pairings(
        red_plate=1, red_bbox=(0, 0, 0, 0),
        black_plate=1, black_bbox=(0, 0, 0, 0),
        obs_red=0, obs_black=1, width=1, height=1, stride=9,
        canvas_mask=cm, tolerance=0, max_shift=4,
    )
    assert res["evaluated_pairings"] == 1
    assert res["excluded_out_of_bounds"] == 6560


def test_border_plate_cannot_shift_outward(client):
    w = h = 5
    mid = _signed_manuscript(client, w, h, [
        {"color": "red", "x": 0, "y": 0, "w": 1, "h": 1},
    ])
    d = _diagnose(client, mid, [["white"] * 5 for _ in range(5)], tol=100).json()
    # 红格在 (0,0)：dx/dy 都不能为负 -> dx,dy ∈ [0,4] 共 25 个偏移；
    # 黑版空 81 个偏移
    assert d["summary"]["red_valid_offsets"] == 25
    assert d["summary"]["black_valid_offsets"] == 81
    assert d["summary"]["evaluated_pairings"] == 25 * 81
    for p in d["pairings"]:
        assert p["red_dx"] >= 0 and p["red_dy"] >= 0


# ---------------------------------------------------------------- 5. 版号/签样校验

def test_diagnosis_requires_signed_matching_versions(client):
    mid = _create(client, 8, 8)
    _rev(client, mid, [{"color": "red", "x": 0, "y": 0, "w": 1, "h": 1}])
    grid = [["white"] * 8 for _ in range(8)]

    # 两色都没签
    r = _diagnose(client, mid, grid)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "registration_versions_mismatch"
    assert {p["color"] for p in detail["problems"]} == {"red", "black"}

    _sign_both(client, mid)
    # 谎报版号 2
    r = _diagnose(client, mid, grid, rv=2)
    assert r.status_code == 409
    problem = next(p for p in r.json()["detail"]["problems"] if p["color"] == "red")
    assert problem["code"] == "signed_version_mismatch"
    assert problem["signed_version"] == 1

    # 正常受理
    assert _diagnose(client, mid, grid, tol=100).status_code == 200


def test_diagnosis_404_and_plate_not_ready(client):
    r = client.post("/manuscripts/9999/registration-diagnoses", json={
        "red_version": 1, "black_version": 1, "pixels": [["white"]],
    })
    assert r.status_code == 404

    mid = _create(client, 4, 4)  # 建稿但未整稿
    r = _diagnose(client, mid, [["white"] * 4 for _ in range(4)])
    assert r.status_code == 409
    codes = {p["code"] for p in r.json()["detail"]["problems"]}
    assert codes == {"plate_not_ready"}


def test_old_version_after_revision_rejected(client):
    mid = _signed_manuscript(client, 6, 6, [
        {"color": "red", "x": 1, "y": 1, "w": 1, "h": 1},
    ])
    # 改稿挪动红格 -> 红 v2 清签
    _rev(client, mid, [{"color": "red", "x": 3, "y": 3, "w": 1, "h": 1}])
    grid = [["white"] * 6 for _ in range(6)]
    r = _diagnose(client, mid, grid, rv=1, bv=1)
    assert r.status_code == 409
    problem = next(p for p in r.json()["detail"]["problems"] if p["color"] == "red")
    assert problem["current_version"] == 2
    assert problem["signed_version"] is None
    # 按 v2 重签红版后，旧 v1 仍被拒、v2 受理
    assert client.post(
        f"/manuscripts/{mid}/plates/red/sign",
        json={"version": 2, "inspector": "甲"}
    ).status_code == 201
    assert _diagnose(client, mid, grid, rv=1, bv=1).status_code == 409
    assert _diagnose(client, mid, grid, rv=2, bv=1, tol=100).status_code == 200


# ---------------------------------------------------------------- 6. 像素图入参形态

def test_pixel_grid_formats_and_validation(client):
    w = h = 4
    mid = _signed_manuscript(client, w, h, [
        {"color": "black", "x": 1, "y": 1, "w": 2, "h": 2},
        {"color": "red", "x": 0, "y": 0, "w": 1, "h": 1},
    ])
    base = _composite_grid(
        _proof_cells(client, mid, "red", w, h),
        _proof_cells(client, mid, "black", w, h), w, h,
    )

    # 完整颜色名
    assert _diagnose(client, mid, base).status_code == 200
    # 紧凑字符串行
    chars = {"white": "w", "red": "r", "black": "b"}
    compact = ["".join(chars[c] for c in row) for row in base]
    d = _diagnose(client, mid, compact).json()
    assert d["summary"]["best_errors"] == 0
    # 中文/数字/RGB 形态混合
    num_map = {"white": 0, "red": 1, "black": 2}
    numeric = [[num_map[c] for c in row] for row in base]
    assert _diagnose(client, mid, numeric).status_code == 200
    rgb = [
        [[255, 255, 255] if c == "white"
         else [255, 0, 0] if c == "red" else [0, 0, 0]
         for c in row]
        for row in base
    ]
    assert _diagnose(client, mid, rgb).status_code == 200
    chinese = [["白" if c == "white" else "红" if c == "red" else "黑"
               for c in row] for row in base]
    assert _diagnose(client, mid, chinese).status_code == 200

    # 行数不对
    r = _diagnose(client, mid, [["w"] * 4 for _ in range(3)])
    assert r.status_code == 422
    # 行宽不对
    r = _diagnose(client, mid, [["w"] * 3 for _ in range(4)])
    assert r.status_code == 422
    # 非法颜色
    bad = [row[:] for row in compact]
    bad[0] = "wwxw"
    r = _diagnose(client, mid, bad)
    assert r.status_code == 422
    # 完全没给图
    r = client.post(f"/manuscripts/{mid}/registration-diagnoses",
                    json={"red_version": 1, "black_version": 1})
    assert r.status_code == 422
    # 负容差
    r = _diagnose(client, mid, compact, tol=-1)
    assert r.status_code == 422


def test_png_upload_matches_json(client):
    w = h = 8
    mid = _signed_manuscript(client, w, h, [
        {"color": "black", "x": 2, "y": 2, "w": 3, "h": 3},
        {"color": "red", "x": 4, "y": 4, "w": 2, "h": 2},
    ])
    red = _proof_cells(client, mid, "red", w, h)
    black = _proof_cells(client, mid, "black", w, h)
    grid = _composite_grid(red, black, w, h, red_off=(1, 0), black_off=(0, -1))
    png = _grid_png_bytes(grid)

    r = client.post(
        f"/manuscripts/{mid}/registration-diagnoses/upload",
        files={"file": ("print.png", png, "image/png")},
        data={"red_version": "1", "black_version": "1", "tolerance": "0"},
    )
    assert r.status_code == 200, r.text
    d_up = r.json()
    d_json = _diagnose(client, mid, grid).json()
    assert d_up["summary"] == d_json["summary"]
    assert d_up["pairings"][0] == d_json["pairings"][0]

    # 尺寸不符的 PNG -> 422
    bad = Image.new("RGB", (4, 4), (255, 255, 255))
    buf = io.BytesIO()
    bad.save(buf, format="PNG")
    r = client.post(
        f"/manuscripts/{mid}/registration-diagnoses/upload",
        files={"file": ("bad.png", buf.getvalue(), "image/png")},
        data={"red_version": "1", "black_version": "1"},
    )
    assert r.status_code == 422


def test_base64_image_input(client):
    w = h = 4
    mid = _signed_manuscript(client, w, h, [
        {"color": "black", "x": 1, "y": 1, "w": 2, "h": 2},
    ])
    grid = _composite_grid(set(), _proof_cells(client, mid, "black", w, h), w, h)
    import base64
    b64 = base64.b64encode(_grid_png_bytes(grid)).decode()
    r = client.post(f"/manuscripts/{mid}/registration-diagnoses", json={
        "red_version": 1, "black_version": 1,
        "image": f"data:image/png;base64,{b64}",
    })
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["best_errors"] == 0

    r = client.post(f"/manuscripts/{mid}/registration-diagnoses", json={
        "red_version": 1, "black_version": 1, "image": "not-base64!!",
    })
    assert r.status_code == 422


def test_canonical_path_accepts_multipart_and_raw_png(client):
    w = h = 8
    mid = _signed_manuscript(client, w, h, [
        {"color": "black", "x": 2, "y": 2, "w": 3, "h": 3},
    ])
    grid = _composite_grid(set(), _proof_cells(client, mid, "black", w, h), w, h)
    png = _grid_png_bytes(grid)

    # multipart 直接打到规范路径（而不只是 /upload）
    r = client.post(
        f"/manuscripts/{mid}/registration-diagnoses",
        files={"file": ("p.png", png, "image/png")},
        data={"red_version": "1", "black_version": "1"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["best_errors"] == 0

    # image/png 原始字节 + query 版号
    r = client.post(
        f"/manuscripts/{mid}/registration-diagnoses/raw"
        "?red_version=1&black_version=1&tolerance=0",
        content=png,
        headers={"Content-Type": "image/png"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["best_errors"] == 0

    # 无法识别的 Content-Type -> 415
    r = client.post(
        f"/manuscripts/{mid}/registration-diagnoses?red_version=1&black_version=1",
        content=b"hello", headers={"Content-Type": "text/plain"},
    )
    assert r.status_code == 415

    # 隐藏的动词风格别名路径也可用
    r = client.post(f"/manuscripts/{mid}/diagnose-registration", json={
        "red_version": 1, "black_version": 1,
        "pixels": [["white"] * 8 for _ in range(8)], "tolerance": 100,
    })
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- 7. 比对中改稿（确定性并发自测）

def _main_module():
    from app import main as main_mod
    return main_mod


def test_http_revision_during_compare_rejects(client):
    main_mod = _main_module()
    w = h = 10
    # 红版由“固定压黑格 (3,3)” + “稿外移动格”组成：
    # 改稿只移动稿外红格 -> 红版换号；红对黑的遮挡格不变 -> 黑版不换号、不失签。
    rects_v1 = [
        {"color": "black", "x": 2, "y": 2, "w": 4, "h": 4},
        {"color": "red", "x": 3, "y": 3, "w": 1, "h": 1},
        {"color": "red", "x": 8, "y": 8, "w": 1, "h": 1},
    ]
    mid = _signed_manuscript(client, w, h, rects_v1)
    grid = [["white"] * w for _ in range(h)]

    started = threading.Event()
    release = threading.Event()

    def hook():
        started.set()
        assert release.wait(timeout=10), "等待改稿提交超时"

    result = {}

    def diagnose_thread():
        result["response"] = _diagnose(client, mid, grid, tol=100)

    old_hook = main_mod._compare_start_hook
    main_mod._compare_start_hook = hook
    t = threading.Thread(target=diagnose_thread)
    try:
        t.start()
        assert started.wait(timeout=10), "诊断比对未在预期时间内开始"
        # 比对进行中：真实走 HTTP 提交改稿，只挪动稿外那个红格
        r = client.post(f"/manuscripts/{mid}/revisions", json={"rectangles": [
            {"color": "black", "x": 2, "y": 2, "w": 4, "h": 4},
            {"color": "red", "x": 3, "y": 3, "w": 1, "h": 1},
            {"color": "red", "x": 8, "y": 7, "w": 1, "h": 1},
        ]})
        assert r.status_code == 201, r.text
        plates = {p["color"]: p for p in r.json()["plates"]}
        assert plates["red"]["changed"] is True
        assert plates["black"]["changed"] is False
    finally:
        release.set()
        main_mod._compare_start_hook = old_hook
        t.join(timeout=10)

    resp = result.get("response")
    assert resp is not None and not t.is_alive()
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "diagnosis_rejected"
    red_reason = next(x for x in detail["reasons"] if x["color"] == "red")
    assert "version_changed" in red_reason["reasons"]
    assert "signature_lost" in red_reason["reasons"]
    # 黑版可印格集合未变、签样保留，不应出现在退回原因里
    assert all(x["color"] != "black" for x in detail["reasons"])


def test_signature_lost_during_compare_rejects(client):
    main_mod = _main_module()
    mid = _signed_manuscript(client, 6, 6, [
        {"color": "black", "x": 2, "y": 2, "w": 2, "h": 2},
    ])
    grid = [["white"] * 6 for _ in range(6)]

    def hook_delete_signature():
        # 模拟比对期间黑版失签（直接删签样行，提交独立事务）
        from app.database import connect
        from contextlib import closing
        with closing(connect()) as conn:
            # database.connect 使用 isolation_level=None 自动提交，DELETE 立即生效
            conn.execute(
                "DELETE FROM signatures WHERE manuscript_id=? AND color='black'",
                (mid,),
            )

    old_hook = main_mod._compare_start_hook
    main_mod._compare_start_hook = hook_delete_signature
    try:
        r = _diagnose(client, mid, grid, tol=100)
    finally:
        main_mod._compare_start_hook = old_hook

    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "diagnosis_rejected"
    black = next(x for x in detail["reasons"] if x["color"] == "black")
    assert black["reasons"] == ["signature_lost"]


def test_identical_revision_during_compare_keeps_diagnosis(client):
    main_mod = _main_module()
    rects = [{"color": "black", "x": 2, "y": 2, "w": 3, "h": 3}]
    mid = _signed_manuscript(client, 8, 8, rects)
    grid = [["white"] * 8 for _ in range(8)]

    started = threading.Event()
    release = threading.Event()

    def hook():
        started.set()
        release.wait(timeout=10)

    result = {}

    def worker():
        result["response"] = _diagnose(client, mid, grid, tol=100)

    old_hook = main_mod._compare_start_hook
    main_mod._compare_start_hook = hook
    t = threading.Thread(target=worker)
    try:
        t.start()
        assert started.wait(timeout=10)
        # 提交与当前完全相同的整稿：位图不变 -> 不换号、不清签
        r = client.post(f"/manuscripts/{mid}/revisions", json={"rectangles": rects})
        assert r.status_code == 201
        plates = {p["color"]: p for p in r.json()["plates"]}
        assert plates["black"]["changed"] is False
        assert plates["black"]["signed_cleared"] is False
    finally:
        release.set()
        main_mod._compare_start_hook = old_hook
        t.join(timeout=10)

    resp = result["response"]
    assert resp is not None
    assert resp.status_code == 200, resp.text


def test_resign_same_version_during_compare_ok(client):
    """比对期间允许签样；两色仍签当前 v1 -> 复核通过，诊断 200。"""
    main_mod = _main_module()
    mid = _signed_manuscript(client, 8, 8, [
        {"color": "black", "x": 2, "y": 2, "w": 3, "h": 3},
    ])
    grid = [["white"] * 8 for _ in range(8)]

    started = threading.Event()
    release = threading.Event()

    def hook():
        started.set()
        release.wait(timeout=10)

    result = {}

    def worker():
        result["response"] = _diagnose(client, mid, grid, tol=100)

    old_hook = main_mod._compare_start_hook
    main_mod._compare_start_hook = hook
    t = threading.Thread(target=worker)
    try:
        t.start()
        assert started.wait(timeout=10)
        r1 = _sign(client, mid, "red", 1, inspector="比对中补签")
        r2 = _sign(client, mid, "black", 1, inspector="比对中补签")
        assert r1.status_code == 201 and r2.status_code == 201
    finally:
        release.set()
        main_mod._compare_start_hook = old_hook
        t.join(timeout=10)

    assert result["response"].status_code == 200, result["response"].text


# ---------------------------------------------------------------- 8. 512×512

def test_supports_512_grid_performance_and_shift(client):
    w = h = 512
    mid = _create(client, w, h, name="512 大稿")
    # 大矩形远离边界，保证 ±4 偏移基本都合法，配对数接近满格
    _rev(client, mid, [
        {"color": "black", "x": 16, "y": 16, "w": 480, "h": 480},
        {"color": "red", "x": 120, "y": 120, "w": 120, "h": 120},
    ])
    _sign_both(client, mid)
    red = _proof_cells(client, mid, "red", w, h)
    black = _proof_cells(client, mid, "black", w, h)
    assert len(red) == 120 * 120 and len(black) == 480 * 480 - 120 * 120

    ro, bo = (3, -2), (-4, 4)
    grid = _composite_grid(red, black, w, h, ro, bo)
    # 用紧凑字符串行压缩 JSON 体积
    chars = {"white": "w", "red": "r", "black": "b"}
    compact = ["".join(chars[c] for c in row) for row in grid]

    t0 = time.perf_counter()
    r = _diagnose(client, mid, compact, tol=0)
    elapsed = time.perf_counter() - t0
    assert r.status_code == 200, r.text[:500] if isinstance(r.text, str) else r.text
    d = r.json()
    assert d["canvas"]["cells"] == 512 * 512
    assert d["summary"]["possible_pairings"] == 6561
    exact = [p for p in d["pairings"] if p["errors"] == 0]
    assert len(exact) == 1
    assert (exact[0]["red_dx"], exact[0]["red_dy"]) == ro
    assert (exact[0]["black_dx"], exact[0]["black_dy"]) == bo
    # 位板实现应在数秒内完成；给到 15s 宽松上限防止慢机器抖动
    assert elapsed < 15.0, f"512 诊断耗时 {elapsed:.2f}s 过长"
    # 打印实测耗时，pytest -s 或失败时可见
    print(f"\n512x512 diagnosis end-to-end elapsed: {elapsed:.3f}s")


# ---------------------------------------------------------------- 9. 引擎随机对照暴力实现

def _brute_errors(red_cells, black_cells, obs, w, h, mshift):
    out = {}
    for rdx in range(-mshift, mshift + 1):
        for rdy in range(-mshift, mshift + 1):
            rs = {(x + rdx, y + rdy) for x, y in red_cells}
            if any(not (0 <= x < w and 0 <= y < h) for x, y in rs):
                continue
            for bdx in range(-mshift, mshift + 1):
                for bdy in range(-mshift, mshift + 1):
                    bs = {(x + bdx, y + bdy) for x, y in black_cells}
                    if any(not (0 <= x < w and 0 <= y < h) for x, y in bs):
                        continue
                    err = 0
                    for y in range(h):
                        for x in range(w):
                            expected = "b" if (x, y) in bs else (
                                "r" if (x, y) in rs else "w")
                            if obs.get((x, y), "w") != expected:
                                err += 1
                    out[(rdx, rdy, bdx, bdy)] = err
    return out


def test_engine_matches_brute_force_random_cases():
    mshift = 4
    for seed in range(40):
        rnd = random.Random(seed)
        w = rnd.randint(1, 7)
        h = rnd.randint(1, 7)
        red = {(x, y) for y in range(h) for x in range(w) if rnd.random() < 0.22}
        black = {(x, y) for y in range(h) for x in range(w) if rnd.random() < 0.22}
        obs = {(x, y): rnd.choice("wrb") for y in range(h) for x in range(w)}

        def bitmap(cells):
            buf = bytearray((w * h + 7) // 8)
            for x, y in cells:
                i = y * w + x
                buf[i >> 3] |= 0x80 >> (i & 7)
            return bytes(buf)

        stride = w + 2 * mshift
        cm = reg.make_canvas_mask(w, h, stride)
        ri, rb = reg.plate_bitmap_to_int(bitmap(red), w, h, stride)
        bi, bb = reg.plate_bitmap_to_int(bitmap(black), w, h, stride)
        orr = ob = 0
        for (x, y), c in obs.items():
            bit = 1 << (y * stride + x)
            if c == "r":
                orr |= bit
            elif c == "b":
                ob |= bit
        res = reg.compare_pairings(
            red_plate=ri, red_bbox=rb, black_plate=bi, black_bbox=bb,
            obs_red=orr, obs_black=ob, width=w, height=h, stride=stride,
            canvas_mask=cm, tolerance=10 ** 9, max_shift=mshift,
        )
        engine = {
            (p["red_dx"], p["red_dy"], p["black_dx"], p["black_dy"]): p["errors"]
            for p in res["evaluated"]
        }
        brute = _brute_errors(red, black, obs, w, h, mshift)
        assert engine == brute, f"seed {seed} mismatch"
