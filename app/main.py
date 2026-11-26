"""丝印工坊 FastAPI 出片服务。

业务规则：
- 每单画布固定尺寸，每边最多 512 格。
- 整稿按从底到顶提交红黑矩形；重叠格归上层，空白不印；跨色遮挡按全局图层处理。
- 改稿只给“可印格集合”发生变化的色版换新编号并清签样；改回旧图样同样发新号。
- 签样只认该色当前编号；两色都签齐当前编号后才能打包下载两张色版。
- 改稿在单事务内完成，失败回滚，原校样和签样照常可用。
"""
from __future__ import annotations

import io
import json
import zipfile
from contextlib import asynccontextmanager, closing

from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError

from . import config, imaging, registration
from .database import connect, init_db, transaction
from .schemas import (
    ManuscriptIn,
    ManuscriptOut,
    PlateOut,
    RegistrationDiagnosisIn,
    RegistrationDiagnosisOut,
    RevisionIn,
    RevisionOut,
    RevisionResultPlate,
    SignIn,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="丝印工坊出片服务",
    version="1.1.0",
    description=(
        "红黑两色丝网印刷出片：整稿提交、按可印格变化换号、签样校验、两色签齐打包；"
        "v1.1 新增套准诊断：上传与画布等大的白红黑试印图，搜索红黑版 ±4 格偏移并给校正建议。\n\n"
        "在本页（/docs）可直接演示全部接口，套准诊断支持直接上传 PNG。"
    ),
    lifespan=lifespan,
)

# 自测同步钩子：仅测试时赋值；比对枚举开始前调用一次，可阻塞以制造“比对中改稿”
_compare_start_hook = None


# ---------------------------------------------------------------- 工具函数

def _get_manuscript(conn, manuscript_id: int) -> dict:
    row = conn.execute(
        "SELECT id, name, width, height, created_at FROM manuscripts WHERE id = ?",
        (manuscript_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="稿件不存在")
    return dict(row)


def _get_plate(conn, manuscript_id: int, color: str) -> dict:
    row = conn.execute(
        "SELECT manuscript_id, color, version, bitmap FROM plates "
        "WHERE manuscript_id = ? AND color = ?",
        (manuscript_id, color),
    ).fetchone()
    if row is None or row["bitmap"] is None or row["version"] == 0:
        raise HTTPException(status_code=409, detail="该色版尚未出片，请先提交整稿")
    return dict(row)


def _validate_color(color: str) -> str:
    if color not in config.COLORS:
        raise HTTPException(status_code=422, detail="color 只能是 red 或 black")
    return color


def _plate_view(conn, manuscript_id: int, color: str) -> PlateOut:
    row = conn.execute(
        "SELECT p.color, p.version, p.bitmap, s.version AS signed_version, "
        "s.inspector, s.signed_at "
        "FROM plates p LEFT JOIN signatures s "
        "ON s.manuscript_id = p.manuscript_id AND s.color = p.color "
        "WHERE p.manuscript_id = ? AND p.color = ?",
        (manuscript_id, color),
    ).fetchone()
    if row is None:
        # 尚未出片时给出占位视图
        return PlateOut(
            color=color, version=0, printable_cells=0,
            signed=False, signed_version=None, inspector=None, signed_at=None,
        )
    d = dict(row)
    signed = d["signed_version"] is not None and d["signed_version"] == d["version"]
    return PlateOut(
        color=d["color"],
        version=d["version"],
        printable_cells=imaging.printable_count(d["bitmap"]) if d["bitmap"] else 0,
        signed=signed,
        signed_version=d["signed_version"] if signed else None,
        inspector=d["inspector"] if signed else None,
        signed_at=d["signed_at"] if signed else None,
    )


# ---------------------------------------------------------------- 基础端点

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------- 稿件

@app.post("/manuscripts", status_code=201, tags=["稿件"])
def create_manuscript(body: ManuscriptIn):
    with closing(connect()) as conn, transaction(conn):
        cur = conn.execute(
            "INSERT INTO manuscripts (name, width, height) VALUES (?, ?, ?)",
            (body.name, body.width, body.height),
        )
        mid = cur.lastrowid
        for color in config.COLORS:
            conn.execute(
                "INSERT INTO plates (manuscript_id, color, version, bitmap) "
                "VALUES (?, ?, 0, NULL)",
                (mid, color),
            )
    return {"id": mid, "name": body.name, "width": body.width, "height": body.height}


@app.get("/manuscripts", tags=["稿件"])
def list_manuscripts():
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT m.id, m.name, m.width, m.height, m.created_at, "
            "(SELECT COALESCE(MAX(seq), 0) FROM revisions r WHERE r.manuscript_id = m.id) AS current_revision_seq "
            "FROM manuscripts m ORDER BY m.id"
        ).fetchall()
        return [dict(r) for r in rows]


@app.get("/manuscripts/{manuscript_id}", response_model=ManuscriptOut, tags=["稿件"])
def get_manuscript(manuscript_id: int):
    with closing(connect()) as conn:
        m = _get_manuscript(conn, manuscript_id)
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS s FROM revisions WHERE manuscript_id = ?",
            (manuscript_id,),
        ).fetchone()["s"]
        plates = [_plate_view(conn, manuscript_id, c) for c in config.COLORS]
        return ManuscriptOut(
            id=m["id"], name=m["name"], width=m["width"], height=m["height"],
            created_at=m["created_at"], current_revision_seq=seq, plates=plates,
        )


# ---------------------------------------------------------------- 整稿 / 改稿

@app.post("/manuscripts/{manuscript_id}/revisions", response_model=RevisionOut,
          status_code=201, tags=["整稿/改稿"])
def submit_revision(manuscript_id: int, body: RevisionIn):
    with closing(connect()) as conn, transaction(conn):
        m = _get_manuscript(conn, manuscript_id)
        width, height = m["width"], m["height"]

        # 输入校验：任何矩形越界整个提交失败并回滚，旧校样与签样不受影响
        rects = []
        for i, r in enumerate(body.rectangles):
            if r.x + r.w > width or r.y + r.h > height:
                raise HTTPException(
                    status_code=422,
                    detail=(f"第 {i} 个矩形越界：画布 {width}x{height}，"
                            f"矩形 ({r.x},{r.y}) {r.w}x{r.h}"),
                )
            rects.append(r.model_dump())

        seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM revisions "
            "WHERE manuscript_id = ?",
            (manuscript_id,),
        ).fetchone()
        next_seq = seq_row["next_seq"]

        rev_cur = conn.execute(
            "INSERT INTO revisions (manuscript_id, seq, note) VALUES (?, ?, ?)",
            (manuscript_id, next_seq, body.note),
        )
        revision_id = rev_cur.lastrowid
        for layer, r in enumerate(rects):
            conn.execute(
                "INSERT INTO rectangles (revision_id, color, layer, x, y, w, h) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (revision_id, r["color"], layer, r["x"], r["y"], r["w"], r["h"]),
            )

        # 全局图层栅格化：红黑矩形按同一从底到顶序列处理遮挡
        bitmaps = imaging.rasterize(width, height, rects)

        results = []
        for color in config.COLORS:
            new_bitmap = bitmaps[color]
            old = conn.execute(
                "SELECT version, bitmap FROM plates WHERE manuscript_id = ? AND color = ?",
                (manuscript_id, color),
            ).fetchone()
            old_version, old_bitmap = old["version"], old["bitmap"]
            # 只按可印格集合比较；改回旧图样位图相同，但版本仍递增 -> 发新号
            changed = old_bitmap != new_bitmap
            new_version = old_version + 1 if changed else old_version
            conn.execute(
                "UPDATE plates SET version = ?, bitmap = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE manuscript_id = ? AND color = ?",
                (new_version, new_bitmap, manuscript_id, color),
            )
            signed_cleared = False
            if changed:
                cur = conn.execute(
                    "DELETE FROM signatures WHERE manuscript_id = ? AND color = ?",
                    (manuscript_id, color),
                )
                signed_cleared = cur.rowcount > 0
            results.append(RevisionResultPlate(
                color=color,
                old_version=old_version,
                new_version=new_version,
                changed=changed,
                signed_cleared=signed_cleared,
                printable_cells=imaging.printable_count(new_bitmap),
            ))

        return RevisionOut(
            manuscript_id=manuscript_id,
            revision_id=revision_id,
            seq=next_seq,
            plates=results,
        )


# ---------------------------------------------------------------- 校样

@app.get("/manuscripts/{manuscript_id}/plates/{color}/proof", tags=["校样"])
def get_proof(manuscript_id: int, color: str,
              scale: int = Query(1, ge=1, le=16, description="每格放大倍数")):
    _validate_color(color)
    with closing(connect()) as conn:
        _get_manuscript(conn, manuscript_id)
        plate = _get_plate(conn, manuscript_id, color)
        m = conn.execute(
            "SELECT width, height FROM manuscripts WHERE id = ?",
            (manuscript_id,),
        ).fetchone()
        png = imaging.render_png(plate["bitmap"], m["width"], m["height"], scale)
        return Response(
            content=png,
            media_type="image/png",
            headers={
                "Content-Disposition": (
                    f'inline; filename="m{manuscript_id}_{color}_v{plate["version"]}.png"'
                ),
                "X-Plate-Color": color,
                "X-Plate-Version": str(plate["version"]),
            },
        )


# ---------------------------------------------------------------- 签样

@app.post("/manuscripts/{manuscript_id}/plates/{color}/sign",
          status_code=201, tags=["签样"])
def sign_plate(manuscript_id: int, color: str, body: SignIn):
    _validate_color(color)
    with closing(connect()) as conn, transaction(conn):
        _get_manuscript(conn, manuscript_id)
        plate = _get_plate(conn, manuscript_id, color)
        current_version = plate["version"]
        if body.version != current_version:
            raise HTTPException(
                status_code=409,
                detail=(f"编号不匹配：当前 {color} 版编号为 {current_version}，"
                        f"提交的是 {body.version}；迟到签样拒收，请核对最新校样"),
            )
        # 同色重复签当前编号视为更新签样人
        conn.execute(
            "INSERT INTO signatures (manuscript_id, color, version, inspector) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(manuscript_id, color) DO UPDATE SET "
            "version = excluded.version, inspector = excluded.inspector, "
            "signed_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')",
            (manuscript_id, color, current_version, body.inspector),
        )
        return {
            "manuscript_id": manuscript_id,
            "color": color,
            "version": current_version,
            "inspector": body.inspector,
            "status": "signed",
        }


# ---------------------------------------------------------------- 打包

@app.get("/manuscripts/{manuscript_id}/package", tags=["打包下载"])
def download_package(manuscript_id: int):
    with closing(connect()) as conn:
        m = _get_manuscript(conn, manuscript_id)
        missing = []
        plate_data = []
        for color in config.COLORS:
            plate = _get_plate(conn, manuscript_id, color)
            sig = conn.execute(
                "SELECT version FROM signatures WHERE manuscript_id = ? AND color = ?",
                (manuscript_id, color),
            ).fetchone()
            if sig is None or sig["version"] != plate["version"]:
                missing.append(color)
                continue
            plate_data.append((color, plate))
        if missing:
            raise HTTPException(
                status_code=409,
                detail=f"以下色版未签齐当前编号，禁止打包：{', '.join(missing)}",
            )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for color, plate in plate_data:
                png = imaging.render_png(
                    plate["bitmap"], m["width"], m["height"], scale=1
                )
                zf.writestr(
                    f"manuscript_{manuscript_id}/{color}_v{plate['version']}.png", png
                )
            manifest = (
                f"manuscript_id={manuscript_id}\nname={m['name']}\n"
                f"canvas={m['width']}x{m['height']}\n"
                + "\n".join(
                    f"{c}_version={p['version']}" for c, p in plate_data
                )
                + "\n"
            )
            zf.writestr(f"manuscript_{manuscript_id}/manifest.txt", manifest)
        payload = buf.getvalue()
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="manuscript_{manuscript_id}_package.zip"'
                )
            },
        )


# ---------------------------------------------------------------- 套准诊断

def _registration_snapshot(
    conn, manuscript_id: int, red_version: int, black_version: int
) -> dict:
    """开诊前校验两色版号与当前签样一致，并快照版号位图。

    任何不一致都按本服务惯例回 409；通过后调用方应尽快关闭连接，
    比对期间不持有事务/连接，改稿与签样可照常进行。
    """
    m = _get_manuscript(conn, manuscript_id)
    submitted = {"red": red_version, "black": black_version}
    colors: dict[str, dict] = {}
    problems: list[dict] = []

    for color in config.COLORS:
        version_wanted = submitted[color]
        row = conn.execute(
            "SELECT version, bitmap FROM plates WHERE manuscript_id = ? AND color = ?",
            (manuscript_id, color),
        ).fetchone()
        sig = conn.execute(
            "SELECT version AS signed_version, inspector FROM signatures "
            "WHERE manuscript_id = ? AND color = ?",
            (manuscript_id, color),
        ).fetchone()

        if row is None or row["version"] == 0 or not row["bitmap"]:
            problems.append({
                "color": color,
                "code": "plate_not_ready",
                "message": f"{config.COLOR_LABELS[color]}尚未出片，请先提交整稿",
                "submitted_version": version_wanted,
                "current_version": row["version"] if row else None,
                "signed_version": sig["signed_version"] if sig else None,
            })
            continue

        current_version = row["version"]
        signed_version = sig["signed_version"] if sig else None
        # 试印版号必须同时等于当前版号与当前有效签样编号
        if signed_version is None or signed_version != version_wanted \
                or current_version != version_wanted:
            problems.append({
                "color": color,
                "code": "signed_version_mismatch",
                "message": (
                    f"试印{config.COLOR_LABELS[color]}号 v{version_wanted} "
                    f"与当前签样不一致（当前版号 v{current_version}，"
                    f"签样编号 "
                    f"{('v' + str(signed_version)) if signed_version is not None else '无签样'}），"
                    "请按最新签样版号重新提交"
                ),
                "submitted_version": version_wanted,
                "current_version": current_version,
                "signed_version": signed_version,
            })
            continue

        colors[color] = {
            "version": current_version,
            "bitmap": bytes(row["bitmap"]),
            "signed_version": signed_version,
        }

    if problems:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "registration_versions_mismatch",
                "message": "试印所用红黑版号须与当前签样一致，本次诊断未受理",
                "problems": problems,
            },
        )

    return {
        "manuscript_id": manuscript_id,
        "width": m["width"],
        "height": m["height"],
        "submitted": submitted,
        "colors": colors,
    }


def _recheck_registration_snapshot(conn, snapshot: dict) -> None:
    """出结果前复核：任一版换号或失签，整次诊断退回（409）。"""
    manuscript_id = snapshot["manuscript_id"]
    reasons: list[dict] = []
    current_versions: dict[str, int | None] = {}
    signed_versions: dict[str, int | None] = {}

    for color in config.COLORS:
        wanted = snapshot["submitted"][color]
        row = conn.execute(
            "SELECT version FROM plates WHERE manuscript_id = ? AND color = ?",
            (manuscript_id, color),
        ).fetchone()
        sig = conn.execute(
            "SELECT version FROM signatures WHERE manuscript_id = ? AND color = ?",
            (manuscript_id, color),
        ).fetchone()
        current_version = row["version"] if row else None
        signed_version = sig["version"] if sig else None
        current_versions[color] = current_version
        signed_versions[color] = signed_version

        color_reasons: list[str] = []
        if current_version != snapshot["colors"][color]["version"]:
            color_reasons.append("version_changed")
        if signed_version != wanted:
            color_reasons.append("signature_lost")
        if color_reasons:
            reasons.append({
                "color": color,
                "reasons": color_reasons,
                "submitted_version": wanted,
                "current_version": current_version,
                "signed_version": signed_version,
            })

    if reasons:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "diagnosis_rejected",
                "message": (
                    "比对期间色版发生换号或失签，试印版号已失效，"
                    "本次诊断结果作废退回；请按当前签样版号重新提交诊断"
                ),
                "reasons": reasons,
                "current_versions": current_versions,
                "signed_versions": signed_versions,
            },
        )


def _pairing_view(p: dict) -> dict:
    return {
        "red_offset": {"dx": p["red_dx"], "dy": p["red_dy"]},
        "black_offset": {"dx": p["black_dx"], "dy": p["black_dy"]},
        "errors": p["errors"],
        "red_dx": p["red_dx"],
        "red_dy": p["red_dy"],
        "black_dx": p["black_dx"],
        "black_dy": p["black_dy"],
        "error_count": p["errors"],
        "within_tolerance": True,
    }


def _build_registration_view(snapshot: dict, tolerance: int, analysis: dict) -> dict:
    cmp_ = analysis["comparison"]
    corrections = analysis["corrections"]
    pairings = [_pairing_view(p) for p in cmp_["qualified"]]

    versions_view = {}
    for color in config.COLORS:
        v = snapshot["submitted"][color]
        versions_view[color] = {
            "submitted": v,
            "current": snapshot["colors"][color]["version"],
            "signed": snapshot["colors"][color]["signed_version"],
        }

    summary = {
        "possible_pairings": cmp_["pairings_total"],
        "evaluated_pairings": cmp_["evaluated_pairings"],
        "excluded_out_of_bounds": cmp_["excluded_out_of_bounds"],
        "qualified_pairings": len(pairings),
        "best_errors": cmp_["best_errors"],
        "red_valid_offsets": cmp_["red_valid_offsets"],
        "black_valid_offsets": cmp_["black_valid_offsets"],
    }
    search = {
        "max_shift": config.MAX_REGISTRATION_SHIFT,
        "offset_range": [
            -config.MAX_REGISTRATION_SHIFT,
            config.MAX_REGISTRATION_SHIFT,
        ],
        "convention": (
            "offset(dx,dy) 表示把当前版稿平移到与试印图重合所需的整数格数，"
            "dx>0 向右、dy>0 向下，即试印图文相对画布的错位量；"
            "correction=-offset 为机长调版方向"
        ),
    }
    advice = {c: corrections[c]["instruction"] for c in config.COLORS}

    return {
        "manuscript_id": snapshot["manuscript_id"],
        "status": "ok",
        "canvas": {
            "width": snapshot["width"],
            "height": snapshot["height"],
            "cells": snapshot["width"] * snapshot["height"],
        },
        "tolerance": tolerance,
        "search": search,
        "versions": versions_view,
        "summary": summary,
        "pairings": pairings,
        "offset_pairings": pairings,
        "qualified_pairings": pairings,
        "matches": pairings,
        "results": pairings,
        "corrections": corrections,
        "adjustments": corrections,
        "suggestions": corrections,
        "red_correction": corrections["red"],
        "black_correction": corrections["black"],
        "red_adjustment": corrections["red"],
        "black_adjustment": corrections["black"],
        "advice": advice,
    }


def run_registration_diagnosis(
    manuscript_id: int,
    *,
    red_version: int,
    black_version: int,
    tolerance: int = 0,
    pixels=None,
    image_base64: str | None = None,
    image_bytes: bytes | None = None,
    declared_width: int | None = None,
    declared_height: int | None = None,
    on_started=None,
) -> dict:
    """套准诊断编排：签样校验 -> 解析试印图 -> 无锁比对 -> 复核签样。

    on_started 仅用于自测同步；缺省使用模块级 _compare_start_hook。
    """
    if tolerance < 0:
        raise HTTPException(status_code=422, detail="容许错格数 tolerance 不能为负")

    # 1) 短事务/短连接取快照并校验版号签样；返回后立即释放，不挡改稿
    with closing(connect()) as conn:
        snapshot = _registration_snapshot(
            conn, manuscript_id, red_version, black_version
        )

    width, height = snapshot["width"], snapshot["height"]
    if declared_width is not None and declared_width != width:
        raise HTTPException(
            status_code=422,
            detail=f"像素图宽度 {declared_width} 与画布宽度 {width} 不一致",
        )
    if declared_height is not None and declared_height != height:
        raise HTTPException(
            status_code=422,
            detail=f"像素图高度 {declared_height} 与画布高度 {height} 不一致",
        )

    stride = width + 2 * config.MAX_REGISTRATION_SHIFT

    # 2) 解析试印像素图（白红黑）
    try:
        if image_bytes is not None:
            obs_red, obs_black = registration.decode_png_bytes(
                image_bytes, width, height, stride
            )
        elif image_base64 is not None:
            obs_red, obs_black = registration.decode_base64_image(
                image_base64, width, height, stride
            )
        elif pixels is not None:
            obs_red, obs_black = registration.parse_pixel_grid(
                pixels, width, height, stride
            )
        else:
            raise registration.RegistrationInputError(
                "必须提供与画布等大的白红黑像素图：JSON 用 pixels（或 image base64），"
                "/docs 上传请用 registration-diagnoses/upload"
            )
    except registration.RegistrationInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    hook = on_started if on_started is not None else _compare_start_hook

    # 3) CPU 比对期间不持有任何数据库连接/事务，改稿、签样可并发进行
    analysis = registration.run_analysis(
        width=width,
        height=height,
        red_bitmap=snapshot["colors"]["red"]["bitmap"],
        black_bitmap=snapshot["colors"]["black"]["bitmap"],
        obs_red=obs_red,
        obs_black=obs_black,
        tolerance=tolerance,
        max_shift=config.MAX_REGISTRATION_SHIFT,
        on_started=hook,
    )

    # 4) 出结果前复核：比对期间任一版换号或失签 -> 退回诊断
    with closing(connect()) as conn:
        _recheck_registration_snapshot(conn, snapshot)

    return _build_registration_view(snapshot, tolerance, analysis)


_DOCS_PIXEL_EXAMPLE = {
    "red_version": 1,
    "black_version": 1,
    "tolerance": 0,
    "pixels": [
        ["white", "white", "black", "black"],
        ["white", "red", "black", "black"],
        ["white", "red", "red", "white"],
        ["white", "white", "white", "white"],
    ],
}


_DIAGNOSIS_JSON_EXAMPLES = {
    "字符像素图": {
        "summary": "4×4 白红黑像素图（w/r/b 简写）",
        "value": {
            "red_version": 1,
            "black_version": 1,
            "tolerance": 0,
            "pixels": [
                ["w", "w", "b", "b"],
                ["w", "r", "b", "b"],
                ["w", "r", "r", "w"],
                ["w", "w", "w", "w"],
            ],
        },
    },
    "完整颜色名": {
        "summary": "二维颜色名数组",
        "value": _DOCS_PIXEL_EXAMPLE,
    },
    "base64 PNG": {
        "summary": "用 image 传 data-URI/base64 PNG",
        "value": {
            "red_version": 1,
            "black_version": 1,
            "tolerance": 2,
            "image": "data:image/png;base64,<这里放图片base64>",
        },
    },
}


def _diagnosis_openapi_body() -> dict:
    """让 /docs 同一接口同时展示 JSON 与 multipart 两种提交形态。"""
    return {
        "required": True,
        "content": {
            "application/json": {
                "schema": RegistrationDiagnosisIn.model_json_schema(),
                "examples": _DIAGNOSIS_JSON_EXAMPLES,
            },
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["red_version", "black_version", "file"],
                    "properties": {
                        "red_version": {"type": "integer", "minimum": 1},
                        "black_version": {"type": "integer", "minimum": 1},
                        "tolerance": {"type": "integer", "minimum": 0, "default": 0},
                        "file": {"type": "string", "format": "binary"},
                    },
                }
            },
        },
    }


def _as_int_param(value, name: str, default: int | None = None) -> int:
    if value is None or value == "":
        if default is not None:
            return default
        raise HTTPException(status_code=422, detail=f"缺少整数参数 {name}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail=f"参数 {name} 必须是整数")


def _first_form(form, names: tuple[str, ...]):
    for name in names:
        if name in form:
            return form.get(name)
    return None


def _run_from_diagnosis_model(manuscript_id: int, body: RegistrationDiagnosisIn) -> dict:
    pixels = body.pixels
    image_base64: str | None = None
    if isinstance(body.image, str):
        image_base64 = body.image
    elif body.image is not None and pixels is None:
        # 兼容直接把像素网格放在 image 字段里的调用
        pixels = body.image
    return run_registration_diagnosis(
        manuscript_id,
        red_version=body.red_version,
        black_version=body.black_version,
        tolerance=body.tolerance,
        pixels=pixels,
        image_base64=image_base64,
        declared_width=body.width,
        declared_height=body.height,
    )


@app.post(
    "/manuscripts/{manuscript_id}/registration-diagnoses",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    summary="套准诊断：提交白红黑试印像素图（JSON / PNG 上传均可）",
    openapi_extra={"requestBody": _diagnosis_openapi_body()},
)
@app.post(
    "/manuscripts/{manuscript_id}/registration-diagnosis",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
@app.post(
    "/manuscripts/{manuscript_id}/registration-diagnose",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
@app.post(
    "/manuscripts/{manuscript_id}/diagnose-registration",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
@app.post(
    "/manuscripts/{manuscript_id}/diagnosis",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
@app.post(
    "/manuscripts/{manuscript_id}/registration",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
@app.post(
    "/manuscripts/{manuscript_id}/registration-check",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
@app.post(
    "/manuscripts/{manuscript_id}/alignment",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
async def diagnose_registration(manuscript_id: int, request: Request):
    """同一规范路径按 Content-Type 分流：

    - application/json：RegistrationDiagnosisIn（pixels 网格或 image base64）
    - multipart/form-data：red_version/black_version/tolerance + file(PNG)
    - image/png 等图片直传：版号走 query 参数
    """
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()

    if content_type == "application/json":
        try:
            raw = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"JSON 请求体无法解析：{exc}")

        q = request.query_params
        # 兼容“裸像素数组作为 body、版号走 query”的提交方式
        if isinstance(raw, list):
            red_version = _as_int_param(q.get("red_version"), "red_version")
            black_version = _as_int_param(q.get("black_version"), "black_version")
            tolerance = _as_int_param(q.get("tolerance"), "tolerance", default=0)
            body = RegistrationDiagnosisIn(
                red_version=red_version,
                black_version=black_version,
                tolerance=tolerance,
                pixels=raw,
            )
            return await run_in_threadpool(
                _run_from_diagnosis_model, manuscript_id, body
            )

        if not isinstance(raw, dict):
            raise HTTPException(status_code=422, detail="JSON 请求体必须是对象或像素数组")

        # 对象里缺版号时，允许用 query 参数兜底（不写入 None，避免抢占别名）
        if "red_version" not in raw and q.get("red_version") is not None:
            raw["red_version"] = q["red_version"]
        if "black_version" not in raw and q.get("black_version") is not None:
            raw["black_version"] = q["black_version"]
        if "tolerance" not in raw and q.get("tolerance") is not None:
            raw["tolerance"] = q["tolerance"]
        try:
            body = RegistrationDiagnosisIn.model_validate(raw)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422, detail=jsonable_encoder(exc.errors())
            ) from exc
        return await run_in_threadpool(_run_from_diagnosis_model, manuscript_id, body)

    if content_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
        form = await request.form()
        red_version = _as_int_param(
            _first_form(form, ("red_version", "redVersion", "red_plate_version", "red")),
            "red_version",
        )
        black_version = _as_int_param(
            _first_form(form, ("black_version", "blackVersion",
                               "black_plate_version", "black")),
            "black_version",
        )
        tolerance = _as_int_param(form.get("tolerance"), "tolerance", default=0)

        upload = _first_form(form, ("file", "image", "test_print", "picture", "img"))
        if upload is not None and hasattr(upload, "read"):
            data = await upload.read()
            return await run_in_threadpool(
                run_registration_diagnosis,
                manuscript_id,
                red_version=red_version,
                black_version=black_version,
                tolerance=tolerance,
                image_bytes=data,
            )

        pixels_field = form.get("pixels") or form.get("grid")
        if pixels_field:
            try:
                pixels = json.loads(pixels_field)
            except json.JSONDecodeError as exc:
                raise HTTPException(status_code=422,
                                    detail=f"pixels 表单字段不是合法 JSON：{exc}")
            return await run_in_threadpool(
                run_registration_diagnosis,
                manuscript_id,
                red_version=red_version,
                black_version=black_version,
                tolerance=tolerance,
                pixels=pixels,
            )

        image_text = _first_form(form, ("image", "image_base64"))
        if isinstance(image_text, str) and image_text:
            return await run_in_threadpool(
                run_registration_diagnosis,
                manuscript_id,
                red_version=red_version,
                black_version=black_version,
                tolerance=tolerance,
                image_base64=image_text,
            )
        raise HTTPException(
            status_code=422,
            detail="multipart 请求中找不到 file（PNG）或 pixels/image 字段",
        )

    if content_type.startswith("image/") or content_type == "application/octet-stream":
        q = request.query_params
        red_version = _as_int_param(q.get("red_version"), "red_version")
        black_version = _as_int_param(q.get("black_version"), "black_version")
        tolerance = _as_int_param(q.get("tolerance"), "tolerance", default=0)
        data = await request.body()
        return await run_in_threadpool(
            run_registration_diagnosis,
            manuscript_id,
            red_version=red_version,
            black_version=black_version,
            tolerance=tolerance,
            image_bytes=data,
        )

    raise HTTPException(
        status_code=415,
        detail=(
            "不支持的 Content-Type；请用 application/json 提交 pixels 网格，"
            "用 multipart/form-data 上传 PNG，或 POST image/png 原始字节"
        ),
    )


@app.post(
    "/manuscripts/{manuscript_id}/registration-diagnoses/upload",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    summary="套准诊断（/docs 可直接上传与画布等大的白红黑 PNG）",
)
@app.post(
    "/manuscripts/{manuscript_id}/registration-diagnosis/upload",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
async def upload_registration_diagnosis(
    manuscript_id: int,
    red_version: int = Form(..., description="试印所用红版号（须等于当前签样）"),
    black_version: int = Form(..., description="试印所用黑版号（须等于当前签样）"),
    tolerance: int = Form(0, description="容许错格数"),
    file: UploadFile = File(..., description="与画布等大的白/红/黑 PNG 试印图"),
):
    data = await file.read()
    # CPU 比对放到线程池，避免阻塞事件循环而影响比对期间的改稿/签样请求
    return await run_in_threadpool(
        run_registration_diagnosis,
        manuscript_id,
        red_version=red_version,
        black_version=black_version,
        tolerance=tolerance,
        image_bytes=data,
    )


@app.post(
    "/manuscripts/{manuscript_id}/registration-diagnoses/raw",
    response_model=RegistrationDiagnosisOut,
    tags=["套准诊断"],
    include_in_schema=False,
)
async def raw_registration_diagnosis(
    manuscript_id: int,
    request: Request,
    red_version: int = Query(...),
    black_version: int = Query(...),
    tolerance: int = Query(0, ge=0),
):
    """直接把 image/png 作为请求体 POST，版号与容差走 query 参数。"""
    data = await request.body()
    return await run_in_threadpool(
        run_registration_diagnosis,
        manuscript_id,
        red_version=red_version,
        black_version=black_version,
        tolerance=tolerance,
        image_bytes=data,
    )
