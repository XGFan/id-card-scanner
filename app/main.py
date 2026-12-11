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
import math
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from . import config, devices, escl, imaging, ipp, pdfgen, settings

app = FastAPI(title="证件扫描")

# 模式 → 该模式下的面。单页模式只有一个槽位，双面模式两个。
MODES: dict[str, tuple[str, ...]] = {"duplex": ("front", "back"), "single": ("single",)}
DEFAULT_MODE = "duplex"

_mode = DEFAULT_MODE

_scan_lock = asyncio.Lock()
# 打印不占扫描锁：扫描和打印是设备上两个独立子系统，共用锁只会造成
# 「扫描中不能打印」这种没必要的限制。这把锁只防连点重复出纸——
# 打印是不可撤销的物理动作，和扫描、下载 PDF 完全不是一个性质。
_print_lock = asyncio.Lock()
# 合成锁：make_page_background 单次峰值约 140MB（迭代 13 的 OOM 就在这个函数），
# 而 composite / pdf / print 三个出口都会调它。不串行的话「预览还在加载时点打印」
# 这种正常时序就能让两份同时在飞，直接把峰值翻倍逼近 768Mi 的 limit。
_render_lock = asyncio.Lock()
# side -> {"jpeg": bytes, "detected": bool, "bg": (r, g, b), "ts": float}
_sides: dict[str, dict] = {}

_STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=_STATIC), name="static")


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


class RectIn(BaseModel):
    """手动框选：原始扫描图坐标下的可旋转矩形，语义是原件边界（不含裁剪余量）。"""

    cx: float
    cy: float
    w: float
    h: float
    angle: float = 0.0


class PrintIn(BaseModel):
    """约束写在这里而不是 ipp.build_print_job：后者在 print_jpeg 里是**先跟打印机
    往返一次再** build 的，把校验留在下游等于让一个客户端输入错误白跑一次设备
    请求、再以 502「打印失败」的形式报出去。放在模型上由 FastAPI 直接 422。"""

    copies: int = Field(1, ge=1, le=99)
    monochrome: bool = False
    scaling: Literal["none", "fit"] = "none"  # none = 真 1:1；fit = 打印机缩进可打区
    white_ground: bool = False


class DeviceIn(BaseModel):
    # 长度封顶：printer-uri 会进 IPP 的 16 位长度字段，超 64KB 直接 struct.error
    url: str = Field(max_length=2048)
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


def _ipp_url() -> str | None:
    """打印端点：显式 IPP_URL 优先，否则由扫描仪地址推导（同一台一体机）。"""
    if config.IPP_URL:
        return config.IPP_URL
    return ipp.derive_url(_device["url"]) if _device else None


@app.get("/api/device")
async def get_device() -> dict:
    if _device is None:
        return {"device": None, "available": False, "can_print": False}
    # 并发探测：扫描仪走 eSCL/8080，打印机走 IPP/631，同一台机器两个子系统
    available, can_print = await asyncio.gather(
        devices.is_available(_device["url"]), ipp.is_available(_ipp_url())
    )
    return {"device": _device, "available": available, "can_print": can_print}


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
    available, can_print = await asyncio.gather(
        devices.is_available(_device["url"]), ipp.is_available(_ipp_url())
    )
    return {"device": _device, "available": available, "can_print": can_print}


@app.post("/api/mode")
async def set_mode(body: ModeIn) -> dict:
    global _mode
    if body.mode not in MODES:
        raise HTTPException(422, "mode 必须是 duplex 或 single")
    if body.mode == _mode:
        return _state()  # 切到当前模式是空操作，不该把已扫结果清掉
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


PREVIEW_W = 900  # 预览图宽度（原图 2550px 降采样，省传输）


def _max_area_cm2() -> float | None:
    """单页模式不设面积上限：原件可以铺满玻璃板（见 imaging.detect_card）。"""
    return None if _mode == "single" else imaging.A5_CM2 * 1.10


def _process(
    raw_jpeg: bytes,
    max_area_cm2: float | None,
    rect: cv2.typing.RotatedRect | None = None,
) -> dict:
    """裁剪一面。rect 为 None 走自动找边，否则按用户手动框裁（同一套下游）。"""
    array = np.frombuffer(raw_jpeg, dtype=np.uint8)
    bgr = cv2.imdecode(array, cv2.IMREAD_COLOR)
    if bgr is None:
        raise HTTPException(502, "扫描图像解码失败")
    result = (
        imaging.crop_with_rect(bgr, rect, config.SCAN_DPI)
        if rect is not None
        else imaging.detect_card(bgr, config.SCAN_DPI, max_area_cm2)
    )
    ok, encoded = cv2.imencode(".jpg", result.image, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise HTTPException(500, "图像编码失败")
    b, g, r = result.bg_color  # OpenCV 是 BGR，Pillow 用 RGB
    return {
        "jpeg": encoded.tobytes(),
        "preview": _make_preview(bgr),
        "detected": result.detected,
        "manual": rect is not None,
        "size": (result.image.shape[1], result.image.shape[0]),  # 供打印裁切提示用
        "raw_size": (bgr.shape[1], bgr.shape[0]),  # 前端换算框选坐标用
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
    """画布底色：只有「识别成功且原件铺满玻璃板」时才弃用扫描背景采样色。

    那种情形下采样环带落在检测框外的玻璃板边缘暗带上（实测中位数 116），拿它做
    底色会在页面顶底留下深灰边条——难看，打出来还是满版铺墨；此时「扫描背景」
    本就不存在，剩下的缝隙按纸张理解用白色。

    识别失败必须走另一条路：那时 coverage 也是 1.0，但 bg 来自 _estimate_bg 的
    **全图中位数**，是个好值。用纯白会让缩小后的整幅原图周围露出一圈白边，
    把回退路径本来有的复印观感弄丢。
    """
    if entry["detected"] and entry["coverage"] > imaging.FULL_PAGE_COVERAGE:
        return pdfgen.WHITE
    return entry["bg"]


def _white_basis(entry: dict) -> tuple[int, int, int] | None:
    """省墨白底的白点参考。与 _bg_color 同一条判据，理由也相同。

    有真实扫描背景时用采样色，让白底在最常见的场景（白卡放白盖板）真正生效；
    原件铺满玻璃板时采样环带落在玻璃板边缘暗带上，值不可用，返回 None 让
    _whiten 回退到从画布取分位数。
    """
    if entry["detected"] and entry["coverage"] > imaging.FULL_PAGE_COVERAGE:
        return None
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


def _make_preview(bgr: np.ndarray) -> bytes:
    """原始扫描图的降采样预览，**不烧任何框**。

    框由前端按 /api/state 里的 quad 画成可拖拽的交互层——服务端再烧一个静态框
    就会和交互框在屏幕上打架。另外预览绝不压暗框外区域：用户会拿它当真实扫描
    背景的参照，压暗过的预览让 224 的正确底色被误报为「纯白」（迭代 7 教训）。
    """
    scale = PREVIEW_W / bgr.shape[1]
    small = cv2.resize(
        bgr, (PREVIEW_W, round(bgr.shape[0] * scale)), interpolation=cv2.INTER_AREA
    )
    ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise HTTPException(500, "预览编码失败")
    return buf.tobytes()


def _rect_from(body: RectIn, entry: dict) -> cv2.typing.RotatedRect:
    """把请求里的矩形校验成 RotatedRect。

    宽高**必须**卡上限：它直接决定 imaging._warp 里输出图像的分配尺寸，不限制的话
    一个 w=30000 的请求就能让服务分配几个 GB，把 768Mi 的 Pod 送去 OOM。
    上限取原图尺寸的 2 倍——贴边原件的框略微超出边界是正常的，再大就没有意义了。
    """
    width, height = entry["raw_size"]
    if not all(
        math.isfinite(value)
        for value in (body.cx, body.cy, body.w, body.h, body.angle)
    ):
        raise HTTPException(422, "框选参数必须是有限数值")
    if body.w <= 0 or body.h <= 0:
        raise HTTPException(422, "框选的宽高必须为正数")
    if body.w > 2 * width or body.h > 2 * height:
        raise HTTPException(422, "框选大小超出了扫描图的合理范围")
    # 角度是周期量，卡紧不损失任何表达力；1e308 虽是有限值，却会让 cos/sin
    # 丢光精度、产出 NaN 角点，最后在 int(round(nan)) 上抛 ValueError
    if not -360.0 <= body.angle <= 360.0:
        raise HTTPException(422, "框选角度超出范围")
    # 框心必须落在图内；框可以略微超出边界（贴边原件很正常），由 _clamp_margin 兜住
    if not (0 <= body.cx <= width and 0 <= body.cy <= height):
        raise HTTPException(422, "框选中心超出了扫描图范围")
    return ((body.cx, body.cy), (body.w, body.h), body.angle)


@app.post("/api/crop/{side}")
async def crop(side: str, body: RectIn) -> dict:
    """按手动框重裁某一面。用内存里的原始扫描图，不重新扫描。"""
    return await _recrop(side, lambda entry: _rect_from(body, entry))


@app.post("/api/crop/{side}/auto")
async def crop_auto(side: str) -> dict:
    """放弃手动框，重跑自动找边。手工框歪了要有退路。"""
    return await _recrop(side, lambda entry: None)


async def _recrop(side: str, make_rect) -> dict:
    if side not in MODES[_mode]:
        raise HTTPException(404, f"当前模式下没有「{side}」这一面")
    if _scan_lock.locked():
        raise HTTPException(409, "正在扫描中，请等待当前扫描完成")
    # 与扫描共用锁：重裁不碰打印机，但要写 _sides，共用能免掉与 scan/reset 的竞态
    async with _scan_lock:
        entry = _sides.get(side)
        if entry is None:
            raise HTTPException(404, "这一面还没有扫描")
        rect = make_rect(entry)
        fresh = await asyncio.to_thread(_process, entry["raw"], _max_area_cm2(), rect)
        fresh["ts"] = time.time()
        _sides[side] = fresh
    return _state()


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
    """原始扫描图（无框），页面上的主预览；框由前端按 state 里的 quad 画。"""
    entry = _sides.get(side)
    if entry is None:
        raise HTTPException(404, "这一面还没有扫描")
    return Response(
        entry["preview"],
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/composite")
async def composite(white: bool = False) -> Response:
    """复印件页的图片预览（与 PDF 同源画布），供前端 tab 内统一缩放查看。"""
    entries = _entries()
    if entries is None:
        raise HTTPException(409, _incomplete_message())

    def build() -> bytes:
        canvas = _canvas(entries, white)
        canvas.thumbnail((1400, 1980), Image.LANCZOS)  # 降采样省传输
        buf = io.BytesIO()
        canvas.save(buf, "JPEG", quality=85)
        return buf.getvalue()

    async with _render_lock:
        data = await asyncio.to_thread(build)
    return Response(
        data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/pdf")
async def pdf(white: bool = False) -> Response:
    entries = _entries()
    if entries is None:
        raise HTTPException(409, _incomplete_message())

    def build() -> bytes:
        buf = io.BytesIO()
        _canvas(entries, white).save(buf, "PDF", resolution=float(pdfgen.CANVAS_DPI))
        return buf.getvalue()

    async with _render_lock:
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


def _canvas(entries: list[dict], white_ground: bool) -> Image.Image:
    """复印件页画布。预览、PDF、打印三个出口共用，保证所见即所得。"""
    return pdfgen.compose_canvas(
        [Image.open(io.BytesIO(e["jpeg"])).convert("RGB") for e in entries],
        config.SCAN_DPI,
        bg_color=_bg_color(entries[0]),
        background=_page_background(entries[0]),
        margins_px=_margins_px(entries),
        white_ground=white_ground,
        white_basis=_white_basis(entries[0]),
    )


@app.post("/api/print")
async def print_page(body: PrintIn) -> dict:
    """把复印件页发给同一台一体机打印（IPP 直打 image/jpeg，见 ADR 0002）。"""
    entries = _entries()
    if entries is None:
        raise HTTPException(409, _incomplete_message())
    url = _ipp_url()
    if url is None:
        raise HTTPException(409, "尚未选择设备，无法打印")
    if _print_lock.locked():
        raise HTTPException(409, "正在提交打印任务，请稍候")

    def build() -> bytes:
        buf = io.BytesIO()
        # dpi 写进 JFIF density：print-scaling=none 下打印机据此定自然尺寸，
        # 1:1 就靠这一条（真机已验证，见 ADR 0002）
        _canvas(entries, body.white_ground).save(
            buf, "JPEG", quality=92, dpi=(pdfgen.CANVAS_DPI, pdfgen.CANVAS_DPI)
        )
        return buf.getvalue()

    async with _print_lock:
        async with _render_lock:
            jpeg = await asyncio.to_thread(build)
        try:
            job = await ipp.print_jpeg(
                url,
                jpeg,
                job_name=f"证件-{datetime.now():%Y%m%d-%H%M}",
                copies=body.copies,
                monochrome=body.monochrome,
                scaling=body.scaling,
            )
        except ipp.PrintError as exc:
            raise HTTPException(502, str(exc)) from exc
    return {"job": job, "copies": body.copies}


def _incomplete_message() -> str:
    return (
        "扫描完成后才能生成复印件"
        if _mode == "single"
        else "正反面都扫描完成后才能生成复印件"
    )


def _state() -> dict:
    state: dict = {"mode": _mode, "preview_w": PREVIEW_W}
    entries = []
    for side in MODES[_mode]:
        entry = _sides.get(side)
        state[side] = (
            {
                "detected": entry["detected"],
                "manual": entry["manual"],
                "ts": entry["ts"],
                "raw_size": entry["raw_size"],
                # 原始扫描图坐标下的框；前端按 raw_size / preview_w 换算后画交互层
                "quad": entry["quad"].tolist() if entry["quad"] is not None else None,
            }
            if entry
            else None
        )
        entries.append(entry)
    if entries and all(entries):
        sizes = [e["size"] for e in entries]
        margins = _margins_px(entries)
        safe_px = round(ipp.PRINT_SAFE_MM / 25.4 * pdfgen.CANVAS_DPI)
        state["clipped"] = pdfgen.exceeds_print_area(
            sizes, config.SCAN_DPI, safe_px, margins
        )
        # 1:1 是项目根基，破掉了必须报出来。玻璃板 215.9mm 宽而 A4 画布 210mm，
        # 单页模式铺满玻璃板时一定会走兜底缩放
        state["scale"] = round(pdfgen.render_scale(sizes, config.SCAN_DPI, margins), 4)
    else:
        state["clipped"] = False
        state["scale"] = 1.0
    return state
