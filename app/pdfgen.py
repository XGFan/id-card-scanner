"""复印件页合成：A4 纵向 300dpi 画布。

双面模式正面 1:1 居中上半页、反面下半页；单页模式原件 1:1 居中占整页。

1:1 的含义：原件图 w×h 像素 @scan_dpi，在纸上渲染为 w/scan_dpi × h/scan_dpi 英寸。
画布 2480×3508 @300dpi，save(resolution=300) 得到 595.3×841.9pt 的标准 A4 页。

页面底色使用原始扫描图的背景采样色（而非纯白），原件图带着自然背景余量贴上来，
边界不显突兀，整页观感像一张真实复印件（迭代 2 用户反馈）。
"""

from __future__ import annotations

import io
from collections.abc import Sequence

import numpy as np
from PIL import Image

from .imaging import MARGIN_MM

DEFAULT_MARGIN_PX = round(MARGIN_MM / 25.4 * 300)

CANVAS_DPI = 300
A4_W = 2480  # 210mm @300dpi
A4_H = 3508  # 297mm @300dpi
MARGIN = 59  # 双面模式的安全边距，约 5mm
SINGLE_MARGIN = 0  # 单页模式不留安全边距：整幅 A4 原件按 1:1 正好占满画布，
                   # 留 5mm 就会触发等比缩放而破掉 1:1。放不下的部分交给打印机
                   # 的 print-scaling 处理（none 裁边 / fit 缩放），见 ADR 0002
FEATHER = 60  # 贴图边缘羽化宽度（约 5mm）：在 12mm 余量的外侧平坦区完成过渡
WHITE = (255, 255, 255)

PRINT_SAFE_MM = 8.0  # 打印时画布四边吃不到的宽度（真机实测，见 ADR 0002）：
                     # 打印机把画布 1:1 居中摆进比 A4 小的可打区，上下各裁 8mm、
                     # 左右各约 4mm。取最坏的 8mm，只用于提示，不进版面参数——
                     # 画布是设备无关的产物，不该为某一台打印机改版面
PRINT_SAFE_PX = round(PRINT_SAFE_MM / 25.4 * CANVAS_DPI)


def _layout(count: int) -> tuple[list[tuple[int, int]], int]:
    """格位（top, 高度）与安全边距。一张即单页占整页，两张即上下半页。"""
    if count == 1:
        return [(0, A4_H)], SINGLE_MARGIN
    return [(0, A4_H // 2), (A4_H // 2, A4_H // 2)], MARGIN


def compose_canvas(
    images: Sequence[Image.Image],
    scan_dpi: int,
    bg_color: tuple[int, int, int] = WHITE,
    background: Image.Image | None = None,
    margins_px: Sequence[int] | None = None,
    white_ground: bool = False,
) -> Image.Image:
    """复印件页画布：PDF、页面预览与打印共用同一渲染。

    images 一张即单页模式（居中占整页），两张即双面模式（正面上半页、反面下半页）。
    background 是抹掉原件后的真实扫描背景（见 imaging.make_page_background）；
    缺失时回退平色 bg_color。bg_color 同时用于旋转/缩放的填充色。
    margins_px 是各面裁剪的实际余量（画布 DPI 像素），决定羽化宽度与
    「超出格位先裁余量保 1:1」的可裁量；原件贴边扫描时余量会小于默认值。
    white_ground 为省墨白底，见 _whiten。
    """
    if not 1 <= len(images) <= 2:
        raise ValueError("复印件页只支持 1 张（单页）或 2 张（双面）")
    if background is not None:
        canvas = background.convert("RGB")
        if canvas.size != (A4_W, A4_H):
            canvas = canvas.resize((A4_W, A4_H), Image.LANCZOS)
    else:
        canvas = Image.new("RGB", (A4_W, A4_H), bg_color)
    margins = list(margins_px or [DEFAULT_MARGIN_PX] * len(images))
    slots, safe = _layout(len(images))
    for img, (top, box_h), margin_px in zip(images, slots, margins):
        ops, size, x, y, feather = _plan(
            img.width, img.height, scan_dpi, box_h, margin_px, safe
        )
        placed = _apply(img, ops, bg_color)
        if feather > 0:
            canvas.paste(placed, (x, top + y), _feather_mask(*size, feather))
        else:
            canvas.paste(placed, (x, top + y))
    return _whiten(canvas, bg_color) if white_ground else canvas


def compose_pdf(
    images: Sequence[Image.Image],
    scan_dpi: int,
    bg_color: tuple[int, int, int] = WHITE,
    background: Image.Image | None = None,
    margins_px: Sequence[int] | None = None,
    white_ground: bool = False,
) -> bytes:
    buf = io.BytesIO()
    canvas = compose_canvas(
        images, scan_dpi, bg_color, background, margins_px, white_ground
    )
    canvas.save(buf, "PDF", resolution=float(CANVAS_DPI))
    return buf.getvalue()


def exceeds_print_area(
    sizes: Sequence[tuple[int, int]],
    scan_dpi: int,
    margins_px: Sequence[int] | None = None,
) -> bool:
    """内容是否会伸进打印机吃不到的那一圈（画布四边各 PRINT_SAFE_MM）。

    只用来在页面上提示「打印会裁掉边缘，下载的 PDF 完整」，不改变任何渲染。
    只吃尺寸不吃图像——/api/state 每次渲染都要用，不能在那里解码整幅 JPEG。
    """
    margins = list(margins_px or [DEFAULT_MARGIN_PX] * len(sizes))
    slots, safe = _layout(len(sizes))
    for (width, height), (top, box_h), margin_px in zip(sizes, slots, margins):
        _, (w, h), x, y, _ = _plan(width, height, scan_dpi, box_h, margin_px, safe)
        if x < PRINT_SAFE_PX or x + w > A4_W - PRINT_SAFE_PX:
            return True
        if top + y < PRINT_SAFE_PX or top + y + h > A4_H - PRINT_SAFE_PX:
            return True
    return False


def _whiten(canvas: Image.Image, bg_color: tuple[int, int, int]) -> Image.Image:
    """省墨白底：把背景采样色全局拉伸到纯白。

    **必须作用在合成完的整页上**，而不是把画布底色直接设成白——贴上去的原件图
    带着真实扫描背景的余量（浅灰、有光晕梯度），纯白画布配灰余量就是迭代 8-10
    折腾很久的那个可见矩形接缝，只是颜色反过来。全局变换才能让背景和余量被
    同样地推白，接缝依然不可见。

    256 项 LUT，内存零增量——Pod 现在 768Mi、实测峰值 333MB，不能再引入
    全幅 float32 那类中间量（迭代 13 的 OOM 就是这么来的）。

    副作用：逐通道线性增益（224→255 约 1.14 倍）会让白色原件本体轻微过曝，
    边界靠卡缘阴影维持。真复印机的「去底」也是这个代价。
    """
    lut: list[int] = []
    for value in bg_color:
        gain = 255.0 / max(1, value)
        lut.extend(min(255, round(level * gain)) for level in range(256))
    return canvas.point(lut)


def _plan(
    width: int, height: int, scan_dpi: int, box_h: int, margin_px: int, safe: int
) -> tuple[list[tuple[str, tuple | None]], tuple[int, int], int, int, int]:
    """纯数值的落位计算：返回（变换步骤, 最终尺寸, x, 格位内 y, 羽化宽度）。

    与 _apply 拆开是为了让 exceeds_print_area 能只算几何、不解码图像
    （/api/state 每次渲染都要用），同时两边共用同一份分支逻辑不会漂移。
    """
    ops: list[tuple[str, tuple | None]] = []
    if scan_dpi != CANVAS_DPI:
        # 统一到画布 DPI，物理尺寸不变
        ratio = CANVAS_DPI / scan_dpi
        width, height = max(1, round(width * ratio)), max(1, round(height * ratio))
        margin_px = round(margin_px * ratio)
        ops.append(("resize", (width, height)))
    fit_w, fit_h = A4_W - 2 * safe, box_h - 2 * safe
    if width > fit_w or height > fit_h:
        # 超出格位时先裁掉裁剪余量保 1:1（余量是环境装饰，原件尺寸才是硬指标；
        # 只允许裁掉实际余量，防止裁进原件本体）
        trim = 2 * margin_px
        crop_w = min(width, max(fit_w, width - trim))
        crop_h = min(height, max(fit_h, height - trim))
        if (crop_w, crop_h) != (width, height):
            dx, dy = (width - crop_w) // 2, (height - crop_h) // 2
            ops.append(("crop", (dx, dy, dx + crop_w, dy + crop_h)))
            margin_px = max(0, margin_px - max(dx, dy))
            width, height = crop_w, crop_h
    if height > fit_h and height <= fit_w and width <= fit_h:
        # 竖放放不下但横放能 1:1 放下 → 旋转，保住真实尺寸
        ops.append(("rotate", None))
        width, height = height, width
    if width > fit_w or height > fit_h:
        # 兜底（找边失败回退整幅原图时）：缩放放入，此时放弃 1:1
        scale = min(fit_w / width, fit_h / height)
        width, height = max(1, round(width * scale)), max(1, round(height * scale))
        ops.append(("resize", (width, height)))
    x = (A4_W - width) // 2
    y = (box_h - height) // 2
    feather = min(FEATHER, margin_px)  # 羽化只能吃余量，不能把原件边缘变半透明
    return ops, (width, height), x, y, feather


def _apply(
    img: Image.Image, ops: list[tuple[str, tuple | None]], bg_color: tuple[int, int, int]
) -> Image.Image:
    for kind, arg in ops:
        if kind == "resize":
            img = img.resize(arg, Image.LANCZOS)
        elif kind == "crop":
            img = img.crop(arg)
        else:
            img = img.rotate(90, expand=True, fillcolor=bg_color)
    return img


def _feather_mask(w: int, h: int, feather: int) -> Image.Image:
    """边缘线性淡出的 alpha 遮罩：贴图外缘 feather 像素渐变融入画布底色。"""
    yy = np.minimum(np.arange(h), np.arange(h)[::-1])
    xx = np.minimum(np.arange(w), np.arange(w)[::-1])
    dist = np.minimum.outer(yy, xx)  # 每个像素到最近边缘的距离
    alpha = np.clip((dist + 1) / feather, 0.0, 1.0) * 255
    return Image.fromarray(alpha.astype(np.uint8), mode="L")
