"""套准诊断端到端冒烟：对运行中的服务走真实 HTTP。

覆盖：
1. /docs 与 openapi 含新接口
2. 偏移诊断命中真值、校正方向正确（JSON 像素图）
3. /upload 上传 PNG 与 JSON 结果一致
4. 遮挡：重叠处只显黑
5. 偏移歧义：空白稿 + 白图 -> 6561 配对、两版都不给唯一建议
6. 真实并发：512x512 诊断在飞时改稿，诊断必须被 409 退回；
   提交相同整稿（不换号）时诊断仍 200

用法：python scripts/smoke_registration.py [base_url]
"""
from __future__ import annotations

import io
import sys
import threading
import time

import httpx
from PIL import Image

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
_passed = 0


def check(cond, msg):
    global _passed
    print(("  OK   " if cond else " FAIL  ") + msg)
    if not cond:
        raise SystemExit(1)
    _passed += 1


def create(c, w, h, name="套准冒烟"):
    r = c.post("/manuscripts", json={"name": name, "width": w, "height": h})
    check(r.status_code == 201, f"建稿 {w}x{h} -> 201（实际 {r.status_code}）")
    return r.json()["id"]


def rev(c, mid, rects):
    r = c.post(f"/manuscripts/{mid}/revisions", json={"rectangles": rects})
    check(r.status_code == 201, f"整稿提交 -> 201（实际 {r.status_code} {r.text[:200]}）")
    return r.json()


def sign(c, mid, color, v):
    r = c.post(f"/manuscripts/{mid}/plates/{color}/sign",
               json={"version": v, "inspector": "冒烟机长"})
    check(r.status_code == 201, f"签 {color} v{v} -> 201（实际 {r.status_code}）")


def proof_cells(c, mid, color, w, h):
    r = c.get(f"/manuscripts/{mid}/plates/{color}/proof")
    check(r.status_code == 200, f"下载 {color} 校样")
    img = Image.open(io.BytesIO(r.content)).convert("L")
    data = list(img.getdata())
    return {(x, y) for y in range(h) for x in range(w) if data[y * w + x] == 0}


def composite(red, black, w, h, ro=(0, 0), bo=(0, 0)):
    rs = {(x + ro[0], y + ro[1]) for x, y in red}
    bs = {(x + bo[0], y + bo[1]) for x, y in black}
    grid = [["white"] * w for _ in range(h)]
    for x, y in rs:
        if 0 <= x < w and 0 <= y < h:
            grid[y][x] = "red"
    for x, y in bs:
        if 0 <= x < w and 0 <= y < h:
            grid[y][x] = "black"
    return grid


def png_bytes(grid):
    h, w = len(grid), len(grid[0])
    rgb = {"white": (255, 255, 255), "red": (255, 0, 0), "black": (0, 0, 0)}
    img = Image.new("RGB", (w, h))
    img.putdata([rgb[v] for row in grid for v in row])
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def diag(c, mid, **kw):
    return c.post(f"/manuscripts/{mid}/registration-diagnoses", json=kw)


def main():
    c = httpx.Client(base_url=BASE, timeout=60)

    print("== 0. /docs 与 openapi ==")
    r = c.get("/docs")
    check(r.status_code == 200 and "Swagger UI" in r.text, "GET /docs 可打开 Swagger UI")
    paths = c.get("/openapi.json").json()["paths"]
    check("/manuscripts/{manuscript_id}/registration-diagnoses" in paths,
          "openapi 含 JSON 诊断路径")
    check("/manuscripts/{manuscript_id}/registration-diagnoses/upload" in paths,
          "openapi 含 PNG 上传路径（机长可在 /docs 选文件）")

    print("== 1. 16x16 已知偏移命中 + 校正方向 ==")
    w = h = 16
    mid = create(c, w, h)
    rects = [
        {"color": "black", "x": 3, "y": 3, "w": 6, "h": 6},
        {"color": "red", "x": 5, "y": 5, "w": 2, "h": 2},
        {"color": "red", "x": 11, "y": 11, "w": 2, "h": 2},
    ]
    rev(c, mid, rects)
    sign(c, mid, "red", 1)
    sign(c, mid, "black", 1)
    red = proof_cells(c, mid, "red", w, h)
    black = proof_cells(c, mid, "black", w, h)
    ro, bo = (2, 0), (-2, 1)
    grid = composite(red, black, w, h, ro, bo)
    t0 = time.perf_counter()
    r = diag(c, mid, red_version=1, black_version=1, tolerance=0, pixels=grid)
    dt = time.perf_counter() - t0
    check(r.status_code == 200, f"JSON 诊断 200（实际 {r.status_code} {r.text[:300]}）")
    d = r.json()
    check(d["summary"]["best_errors"] == 0, "最佳配对错格数=0")
    exact = [p for p in d["pairings"] if p["errors"] == 0]
    check(len(exact) == 1, f"恰有 1 个零错配对（实际 {len(exact)}）")
    p = exact[0]
    check((p["red_dx"], p["red_dy"]) == ro, f"红偏移命中 {ro}（实际 {(p['red_dx'], p['red_dy'])}）")
    check((p["black_dx"], p["black_dy"]) == bo, "黑偏移命中真值")
    check(d["corrections"]["red"]["correction"] == {"dx": -2, "dy": 0},
          "红版校正量为偏移反方向 (-2,0)")
    print(f"       红版建议：{d['corrections']['red']['instruction']}")
    print(f"       黑版建议：{d['corrections']['black']['instruction']}")
    print(f"       诊断耗时 {dt*1000:.0f} ms")

    print("== 2. PNG 上传与 JSON 结果一致 ==")
    r = c.post(
        f"/manuscripts/{mid}/registration-diagnoses/upload",
        files={"file": ("testprint.png", png_bytes(grid), "image/png")},
        data={"red_version": "1", "black_version": "1", "tolerance": "0"},
    )
    check(r.status_code == 200, f"上传 PNG 诊断 200（实际 {r.status_code} {r.text[:200]}）")
    du = r.json()
    check(du["summary"] == d["summary"], "PNG 与 JSON 的 summary 完全一致")
    check(du["pairings"][0] == d["pairings"][0], "PNG 与 JSON 首选配对一致")

    print("== 3. 遮挡：红移压黑，重叠处只显黑 ==")
    w6 = h6 = 6
    mid6 = create(c, w6, h6, "遮挡稿")
    rev(c, mid6, [
        {"color": "black", "x": 1, "y": 1, "w": 2, "h": 2},
        {"color": "red", "x": 4, "y": 1, "w": 1, "h": 2},
    ])
    sign(c, mid6, "red", 1)
    sign(c, mid6, "black", 1)
    red6 = proof_cells(c, mid6, "red", w6, h6)
    black6 = proof_cells(c, mid6, "black", w6, h6)
    g_black = composite(red6, black6, w6, h6, (-3, 0), (0, 0))
    r = diag(c, mid6, red_version=1, black_version=1, tolerance=0, pixels=g_black)
    d6 = r.json()
    pair = next(p for p in d6["pairings"] if p["red_dx"] == -3 and p["black_dx"] == 0)
    check(pair["errors"] == 0, "黑压红合成图在红 -3 配对下 0 错")
    g_red = [row[:] for row in g_black]
    g_red[1][1] = "red"
    g_red[2][1] = "red"
    d6b = diag(c, mid6, red_version=1, black_version=1, tolerance=2, pixels=g_red).json()
    pairb = next(p for p in d6b["pairings"] if p["red_dx"] == -3 and p["black_dx"] == 0)
    check(pairb["errors"] == 2, f"重叠处呈红按最终可见黑计 2 错（实际 {pairb['errors']}）")

    print("== 4. 偏移歧义：空版白图 -> 6561 配对且无唯一建议 ==")
    mida = create(c, 6, 6, "歧义稿")
    rev(c, mida, [])
    sign(c, mida, "red", 1)
    sign(c, mida, "black", 1)
    white = [["white"] * 6 for _ in range(6)]
    da = diag(c, mida, red_version=1, black_version=1, tolerance=3, pixels=white).json()
    check(da["summary"]["qualified_pairings"] == 6561,
          f"合格配对 6561（实际 {da['summary']['qualified_pairings']}）")
    check(all(not da["corrections"][x]["certain"] for x in ("red", "black")),
          "两版偏移均不唯一 -> 都不给校正方向")

    print("== 5. 版号不符 -> 409 ==")
    r = diag(c, mid, red_version=9, black_version=1, pixels=grid)
    check(r.status_code == 409 and
          r.json()["detail"]["code"] == "registration_versions_mismatch",
          "谎报红版号被 409 registration_versions_mismatch 拒收")

    print("== 6. 512x512 比对中真实改稿 -> 退回诊断 ==")
    w512 = 512
    midb = create(c, w512, w512, "并发稿")
    rev(c, midb, [
        {"color": "black", "x": 16, "y": 16, "w": 480, "h": 480},
        {"color": "red", "x": 120, "y": 120, "w": 120, "h": 120},
    ])
    sign(c, midb, "red", 1)
    sign(c, midb, "black", 1)
    big_white = ["w" * w512 for _ in range(w512)]

    outcomes = []

    def big_diagnose():
        t = time.perf_counter()
        rr = diag(c, midb, red_version=1, black_version=1,
                  tolerance=1000, pixels=big_white)
        outcomes.append((rr.status_code, rr.json() if rr.headers.get("content-type", "").startswith("application/json") else {},
                          time.perf_counter() - t))

    th = threading.Thread(target=big_diagnose)
    th.start()
    time.sleep(0.5)  # 确保已过快照阶段、进入位板比对
    t_rev = time.perf_counter()
    r = c.post(f"/manuscripts/{midb}/revisions", json={"rectangles": [
        {"color": "black", "x": 16, "y": 16, "w": 480, "h": 480},
        {"color": "red", "x": 130, "y": 130, "w": 120, "h": 120},
    ]})
    rev_ms = (time.perf_counter() - t_rev) * 1000
    check(r.status_code == 201, "比对期间改稿请求成功（未被比对阻塞/锁死）")
    th.join(timeout=60)
    check(not th.is_alive(), "诊断请求已返回")
    status, body, secs = outcomes[0]
    code = (body.get("detail") or {}).get("code") if isinstance(body.get("detail"), dict) else None
    check(status == 409 and code in {"diagnosis_rejected", "registration_versions_mismatch"},
          f"在飞诊断被 409 退回（status={status}, code={code}）")
    print(f"       诊断 {secs:.2f}s 返回 {status}/{code}；改稿请求耗时 {rev_ms:.0f}ms")
    if code == "diagnosis_rejected":
        print("       已捕获精确的比对中换号 -> diagnosis_rejected")

    print("== 7. 比对期间提交相同整稿（不换号）-> 诊断仍 200 ==")
    midc = create(c, 12, 12, "相同改稿并发")
    same_rects = [{"color": "black", "x": 2, "y": 2, "w": 4, "h": 4}]
    rev(c, midc, same_rects)
    sign(c, midc, "red", 1)
    sign(c, midc, "black", 1)
    res2 = []
    th2 = threading.Thread(target=lambda: res2.append(
        diag(c, midc, red_version=1, black_version=1, tolerance=100,
             pixels=[["white"] * 12 for _ in range(12)]).status_code))
    th2.start()
    time.sleep(0.2)
    rev(c, midc, same_rects)
    th2.join(timeout=30)
    check(res2 and res2[0] == 200, f"相同整稿不换号，诊断仍 200（实际 {res2}）")

    print(f"\n套准诊断冒烟全部通过 ✅（{_passed} 项检查）")


if __name__ == "__main__":
    main()
