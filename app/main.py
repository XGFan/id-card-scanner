"""FastAPI 服务：设备选择 + 扫描接口 + 复印件页 PDF + 前端静态页。

两种扫描模式：双面（front/back 合成上下半页）与单页（single 占满整页）。
模式显式切换、切换即清空，且不持久化——设备是一台机器全家共用所以要记，
模式是每次任务不同的意图，记住反而会让下一个人扫错版面。

会话状态是内存单会话（当前模式下各面的原件图），不落盘留档；
扫描用 asyncio.Lock 串行化——打印机同时只能执行一个扫描任务。
当前设备持久化在 ~/.config/card-scan/settings.json，启动时默认沿用上次设备。
"""

from __future__ import annotations

import asyncio
import io
import os
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from PIL import Image
from pydantic import BaseModel

from . import config, devices, escl, imaging, pdfgen, settings

app = FastAPI(title="证件扫描")

# 模式 → 该模式下的面。单页模式只有一个槽位，双面模式两个。
MODES: dict[str, tuple[str, ...]] = {"duplex": ("front", "back"), "single": ("single",)}
DEFAULT_MODE = "duplex"

_mode = DEFAULT_MODE

_scan_lock = asyncio.Lock()
# side -> {"jpeg": bytes, "detected": bool, "bg": (r, g, b), "ts": float}
_sides: dict[str, dict] = {}

_STATIC = Path(__file__).parent / "static"


def _initial_device() -> dict | None:
    saved = settings.load().get("device")
    if saved and saved.get("url"):
        return saved
    if "PRINTER_URL" in os.environ:
        return {"name": "PRINTER_URL 指定设备", "url": config.PRINTER_URL}
    return None


_device: dict | None = _initial_device()


class ModeIn(BaseModel):
    mode: str


class DeviceIn(BaseModel):
    url: str
    name: str = ""
    model: str = ""
    location: str = ""


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(_STATIC / "index.html")


@app.get("/healthz")
async def healthz() -> dict:
    # K8s 探针用：只反映进程存活，不探测打印机（设备离线不该重启 Pod）
    return {"ok": True}


@app.get("/api/device")
async def get_device() -> dict:
    if _device is None:
        return {"device": None, "available": False}
    return {"device": _device, "available": await devices.is_available(_device["url"])}


@app.get("/api/devices/discover")
async def discover_devices() -> dict:
    return {"devices": await devices.discover()}


@app.post("/api/device")
async def set_device(body: DeviceIn) -> dict:
    global _device
    if not body.url.startswith(("http://", "https://")):
        raise HTTPException(422, "设备地址必须是 http(s) URL")
    _device = body.model_dump()
    settings.save({**settings.load(), "device": _device})
    return {"device": _device, "available": await devices.is_available(_device["url"])}


@app.post("/api/mode")
async def set_mode(body: ModeIn) -> dict:
    global _mode
    if body.mode not in MODES:
        raise HTTPException(422, "mode 必须是 duplex 或 single")
    # 与扫描共用锁：飞行中的扫描落地后再切，避免切完又被写回上一模式的结果
    async with _scan_lock:
        _mode = body.mode
        _sides.clear()
    return _state()


@app.post("/api/scan/{side}")
async def scan(side: str) -> dict:
    if side not in MODES[_mode]:
        raise HTTPException(404, f"当前模式下没有「{side}」这一面")
    if _device is None:
        raise HTTPException(409, "尚未选择扫描仪，请先选择设备")
    if _scan_lock.locked():
        raise HTTPException(409, "正在扫描中，请等待当前扫描完成")
    async with _scan_lock:
        try:
            raw = await escl.scan_jpeg(_device["url"], config.SCAN_DPI)
        except escl.ScanError as exc:
            raise HTTPException(502, str(exc)) from exc
        entry = await asyncio.to_thread(_process, raw, _max_area_cm2())
        entry["ts"] = time.time()
        _sides[side] = entry
    return _state()


PREVIEW_W = 900  # 框选预览图宽度（原图 2550px 降采样，省传输）
_BOX_COLOR = (89, 199, 52)  # BGR，同前端主题绿 #34c759


def _max_area_cm2() -> float | None:
    """单页模式不设面积上限：原件可以铺满玻璃板（见 imaging.detect_card）。"""
    return None if _mode == "single" else imaging.A5_CM2 * 1.10


def _process(raw_jpeg: bytes, max_area_cm2: float | None) -> dict:
    array = np.frombuffer(raw_jpeg, dtype=np.uint8)
    bgr = cv2.imdecode(array, cv2.IMREAD_COLOR)
    if bgr is None:
        raise HTTPException(502, "扫描图像解码失败")
    result = imaging.detect_card(bgr, config.SCAN_DPI, max_area_cm2)
    ok, encoded = cv2.imencode(".jpg", result.image, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise HTTPException(500, "图像编码失败")
    b, g, r = result.bg_color  # OpenCV 是 BGR，Pillow 用 RGB
    return {
        "jpeg": encoded.tobytes(),
        "preview": _make_preview(bgr, result.quad),
        "detected": result.detected,
        "bg": (r, g, b),
        "quad": result.quad,
        "coverage": result.coverage,  # 占原图比例：判定「整幅」，决定要不要合成背景
        "margin_mm": result.margin_mm,  # 实际余量：决定羽化宽度与保 1:1 可裁量
        "raw": raw_jpeg,  # 合成复印件页背景时要用（见 _page_background）
    }


def _entries() -> list[dict] | None:
    """当前模式下各面的处理结果；有任一面缺失则返回 None。

    先取快照，避免生成期间并发 reset 清空 _sides 导致 KeyError。
    """
    entries = [_sides.get(side) for side in MODES[_mode]]
    return entries if all(entries) else None


def _bg_color(entry: dict) -> tuple[int, int, int]:
    """画布底色：整幅原件时不用扫描背景采样色。

    原件铺满玻璃板时，采样环带落在检测框外的玻璃板边缘暗带上（实测中位数 116），
    拿它做底色会在页面顶底留下深灰边条——难看，打出来还是满版铺墨。那种情形下
    「扫描背景」本就不存在，剩下的缝隙按纸张理解用白色。
    """
    if entry["coverage"] > imaging.FULL_PAGE_COVERAGE:
        return pdfgen.WHITE
    return entry["bg"]


def _margins_px(entries: list[dict]) -> list[int]:
    return [round(e["margin_mm"] / 25.4 * pdfgen.CANVAS_DPI) for e in entries]


def _page_background(entry: dict) -> Image.Image | None:
    """用第一面的原始扫描图生成复印件页的真实背景，失败时返回 None 走平色回退。

    原件几乎铺满玻璃板时（coverage 超过阈值）也返回 None：那时要 inpaint 掉的
    几乎是整幅图，产出是垃圾，而贴图会把它盖住、只从边缘漏出一圈脏边；顺带
    省掉全流程最重的一个函数（make_page_background 是迭代 13 那次 OOM 的根因）。
    """
    if entry.get("quad") is None or entry["coverage"] > imaging.FULL_PAGE_COVERAGE:
        return None
    raw = cv2.imdecode(np.frombuffer(entry["raw"], np.uint8), cv2.IMREAD_COLOR)
    if raw is None:
        return None
    bg_bgr = imaging.make_page_background(
        raw, entry["quad"], config.SCAN_DPI, (pdfgen.A4_W, pdfgen.A4_H)
    )
    return Image.fromarray(cv2.cvtColor(bg_bgr, cv2.COLOR_BGR2RGB))


def _make_preview(bgr: np.ndarray, quad: np.ndarray | None) -> bytes:
    """原始扫描图的框选预览：降采样 + 绿色边界框。

    不压暗框外区域：预览必须呈现真实的扫描背景色，否则用户会拿被压暗的
    预览当参照，误以为复印件页的底色「变白了」（2026-07-05 实际发生过）。
    """
    scale = PREVIEW_W / bgr.shape[1]
    small = cv2.resize(
        bgr, (PREVIEW_W, round(bgr.shape[0] * scale)), interpolation=cv2.INTER_AREA
    )
    if quad is not None:
        pts = (quad * scale).astype(np.int32)
        cv2.polylines(small, [pts], True, _BOX_COLOR, 4, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise HTTPException(500, "预览编码失败")
    return buf.tobytes()


@app.get("/api/image/{side}")
async def image(side: str) -> Response:
    entry = _sides.get(side)
    if entry is None:
        raise HTTPException(404, "这一面还没有扫描")
    return Response(
        entry["jpeg"],
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/preview/{side}")
async def preview(side: str) -> Response:
    """原始扫描图 + 自动框选效果，页面上的主预览。"""
    entry = _sides.get(side)
    if entry is None:
        raise HTTPException(404, "这一面还没有扫描")
    return Response(
        entry["preview"],
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/composite")
async def composite() -> Response:
    """复印件页的图片预览（与 PDF 同源画布），供前端 tab 内统一缩放查看。"""
    entries = _entries()
    if entries is None:
        raise HTTPException(409, _incomplete_message())

    def build() -> bytes:
        canvas = pdfgen.compose_canvas(
            _images(entries),
            config.SCAN_DPI,
            bg_color=_bg_color(entries[0]),
            background=_page_background(entries[0]),
            margins_px=_margins_px(entries),
        )
        canvas.thumbnail((1400, 1980), Image.LANCZOS)  # 降采样省传输
        buf = io.BytesIO()
        canvas.save(buf, "JPEG", quality=85)
        return buf.getvalue()

    data = await asyncio.to_thread(build)
    return Response(
        data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/pdf")
async def pdf() -> Response:
    entries = _entries()
    if entries is None:
        raise HTTPException(409, _incomplete_message())

    def build() -> bytes:
        return pdfgen.compose_pdf(
            _images(entries),
            config.SCAN_DPI,
            bg_color=_bg_color(entries[0]),
            background=_page_background(entries[0]),
            margins_px=_margins_px(entries),
        )

    data = await asyncio.to_thread(build)
    filename = f"证件-{datetime.now():%Y%m%d-%H%M}.pdf"
    return Response(
        data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/reset")
async def reset() -> dict:
    # 与扫描共用一把锁：扫描在飞行中时 reset 等它落地再清，避免清完又被写回半截状态
    async with _scan_lock:
        _sides.clear()
    return _state()


@app.get("/api/state")
async def state() -> dict:
    return _state()


def _images(entries: list[dict]) -> list[Image.Image]:
    return [Image.open(io.BytesIO(e["jpeg"])).convert("RGB") for e in entries]


def _incomplete_message() -> str:
    return (
        "扫描完成后才能生成复印件"
        if _mode == "single"
        else "正反面都扫描完成后才能生成复印件"
    )


def _state() -> dict:
    state: dict = {"mode": _mode}
    for side in MODES[_mode]:
        entry = _sides.get(side)
        state[side] = {"detected": entry["detected"], "ts": entry["ts"]} if entry else None
    return state
