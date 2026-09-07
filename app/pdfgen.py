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
    white_basis: tuple[int, int, int] | None = None,
) -> Image.Image:
    """复印件页画布：PDF、页面预览与打印共用同一渲染。

    images 一张即单页模式（居中占整页），两张即双面模式（正面上半页、反面下半页）。
    background 是抹掉原件后的真实扫描背景（见 imaging.make_page_background）；
    缺失时回退平色 bg_color。bg_color 同时用于旋转/缩放的填充色。
    margins_px 是各面裁剪的实际余量（画布 DPI 像素），决定羽化宽度与
    「超出格位先裁余量保 1:1」的可裁量；原件贴边扫描时余量会小于默认值。
    white_ground 为省墨白底，white_basis 是它的白点参考，见 _whiten。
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
        ops, size, x, y, feather, _ = _plan(
            img.width, img.height, scan_dpi, box_h, margin_px, safe
        )
        placed = _apply(img, ops, bg_color)
        if feather > 0:
            canvas.paste(placed, (x, top + y), _feather_mask(*size, feather))
        else:
            canvas.paste(placed, (x, top + y))
    return _whiten(canvas, white_basis) if white_ground else canvas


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
    safe_px: int,
    margins_px: Sequence[int] | None = None,
) -> bool:
    """内容是否会伸进画布四边各 safe_px 的那一圈。

    safe_px 由调用方给（值属于打印机，见 ipp.PRINT_SAFE_MM）——这个模块必须保持
    设备无关：画布是要下载、要发给别人、要用别的打印机打的产物，不该把某一台
    HP 的可打区烙进版面模块。只用来提示，不改变任何渲染。

    只吃尺寸不吃图像——/api/state 每次渲染都要用，不能在那里解码整幅 JPEG。
    """
    if not 1 <= len(sizes) <= 2:
        raise ValueError("复印件页只支持 1 张（单页）或 2 张（双面）")
    margins = list(margins_px or [DEFAULT_MARGIN_PX] * len(sizes))
    slots, safe = _layout(len(sizes))
    for (width, height), (top, box_h), margin_px in zip(sizes, slots, margins):
        _, (w, h), x, y, _, _ = _plan(width, height, scan_dpi, box_h, margin_px, safe)
        if x < safe_px or x + w > A4_W - safe_px:
            return True
        if top + y < safe_px or top + y + h > A4_H - safe_px:
            return True
    return False


def render_scale(
    sizes: Sequence[tuple[int, int]],
    scan_dpi: int,
    margins_px: Sequence[int] | None = None,
) -> float:
    """内容实际被整体缩放的比例，1.0 表示 1:1 完好。

    小于 1 就意味着纸上的尺寸不再真实，必须告诉用户——1:1 是这个项目的根基，
    静默破掉比破掉本身更糟。最常见的触发是单页模式铺满玻璃板：玻璃板 215.9mm
    宽、A4 画布 210mm，差的这 6mm 必然走兜底缩放。
    """
    if not 1 <= len(sizes) <= 2:
        raise ValueError("复印件页只支持 1 张（单页）或 2 张（双面）")
    margins = list(margins_px or [DEFAULT_MARGIN_PX] * len(sizes))
    slots, safe = _layout(len(sizes))
    scale = 1.0
    for (width, height), (_, box_h), margin_px in zip(sizes, slots, margins):
        *_, fallback = _plan(width, height, scan_dpi, box_h, margin_px, safe)
        scale = min(scale, fallback)
    return scale


WHITEN_PERCENTILE = 90   # 「纸白」的取样分位：整页背景占多数时即背景色，
                         # 文档铺满时即纸张本身的色调，两种页面都取得对
WHITEN_MAX_GAIN = 1.6    # 增益上限：深色原件的分位值会很低，不设限会整页过曝


def _whiten(
    canvas: Image.Image, basis: tuple[int, int, int] | None = None
) -> Image.Image:
    """省墨白底：把「纸白」全局拉伸到纯白。

    basis 是白点参考，由调用方按情形给（见 main._white_basis）：

    - **有真实扫描背景时必须显式传**（即那一面的背景采样色）。不能从整页猜——
      双面版面里两张卡含余量占整页约 27.5%，只要原件比背景亮，90 分位就落进
      卡面而不是背景：白卡放白盖板（本项目的招牌场景）背景只能从 224 抬到 227，
      省墨在它最该起作用的地方失效。
    - **原件铺满玻璃板时传 None**，回退到从画布取 90 分位。那时采样环带落在
      玻璃板边缘暗带上、画布填充色又已被换成纯白（拿它当基准增益就是 1.0，
      LUT 退化成恒等映射），两个现成的值都不能用。

    **必须作用在合成完的整页上**，而不是把画布底色直接设成白——贴上去的原件图
    带着真实扫描背景的余量（浅灰、有光晕梯度），纯白画布配灰余量就是迭代 8-10
    折腾很久的那个可见矩形接缝，只是颜色反过来。全局变换才能让背景和余量被
    同样地推白，接缝依然不可见。

    256 项 LUT，内存零增量——Pod 现在 768Mi、实测峰值 333MB，不能再引入
    全幅 float32 那类中间量（迭代 13 的 OOM 就是这么来的）。

    副作用：逐通道线性增益（224→255 约 1.14 倍）会让白色原件本体轻微过曝，
    边界靠卡缘阴影维持。真复印机的「去底」也是这个代价。
    """
    sample = np.asarray(canvas)[::8, ::8] if basis is None else None  # 降采样取分位
    lut: list[int] = []
    for channel in range(3):
        white = (
            float(basis[channel])
            if basis is not None
            else float(np.percentile(sample[..., channel], WHITEN_PERCENTILE))
        )
        gain = min(WHITEN_MAX_GAIN, 255.0 / max(1.0, white))
        lut.extend(min(255, round(level * gain)) for level in range(256))
    return canvas.point(lut)


def _plan(
    width: int, height: int, scan_dpi: int, box_h: int, margin_px: int, safe: int
) -> tuple[list[tuple[str, tuple | None]], tuple[int, int], int, int, int, float]:
    """纯数值的落位计算：返回（变换步骤, 最终尺寸, x, 格位内 y, 羽化宽度, 兜底缩放比）。

    兜底缩放比 1.0 表示保住了 1:1；小于 1 表示放不下、已整体缩小，此时物理尺寸
    不再真实。玻璃板是 215.9mm 宽而 A4 画布只有 210mm，所以单页模式下铺满玻璃板
    的内容必然走到这一步——这个比例要能报给用户，不能静默发生。

    与 _apply 拆开是为了让 exceeds_print_area 能只算几何、不解码图像
    （/api/state 每次渲染都要用），同时两边共用同一份分支逻辑不会漂移。
    """
    ops: list[tuple[str, tuple | None]] = []
    fallback_scale = 1.0
    if scan_dpi != CANVAS_DPI:
        # 统一到画布 DPI，物理尺寸不变
        ratio = CANVAS_DPI / scan_dpi
        width, height = max(1, round(width * ratio)), max(1, round(height * ratio))
        margin_px = round(margin_px * ratio)
        ops.append(("resize", (width, height)))
    fit_w, fit_h = A4_W - 2 * safe, box_h - 2 * safe
    trim = 2 * margin_px

    def crop_to(w: int, h: int, target_w: int, target_h: int) -> tuple[int, int]:
        """按需裁掉裁剪余量：只裁到刚好放下，且只允许裁实际余量，不碰原件本体。"""
        return min(w, max(target_w, w - trim)), min(h, max(target_h, h - trim))

    def fits(w: int, h: int) -> bool:
        return w <= fit_w and h <= fit_h

    # 先决定要不要旋转，再裁余量——顺序反过来的话，竖放放不下、裁完还是放不下、
    # 最后仍要旋转的原件（双面模式下 13.8–20cm 高，户口本内页/护照资料页都在这个
    # 区间）会被白白裁掉整圈 12mm 余量，margin_px 归零 → 羽化归零 → 贴图边界露出
    # 硬接缝，正是迭代 8-10 解决掉的那个问题。
    # 旋转条件也不能只看高度溢出：宽度溢出但转 90° 能 1:1 放下的横向原件，
    # 只看高度会直接掉进兜底缩放、白白丢掉 1:1。
    swap = (
        not fits(width, height)
        and not fits(*crop_to(width, height, fit_w, fit_h))
        and fits(*crop_to(height, width, fit_w, fit_h))
    )
    # 打算旋转时，裁剪要在旋转前的朝向下按交换过的目标框来算
    target_w, target_h = (fit_h, fit_w) if swap else (fit_w, fit_h)
    crop_w, crop_h = crop_to(width, height, target_w, target_h)
    if (crop_w, crop_h) != (width, height):
        dx, dy = (width - crop_w) // 2, (height - crop_h) // 2
        ops.append(("crop", (dx, dy, dx + crop_w, dy + crop_h)))
        margin_px = max(0, margin_px - max(dx, dy))
        width, height = crop_w, crop_h
    if swap:
        # 竖放放不下但横放能 1:1 放下 → 旋转，保住真实尺寸
        ops.append(("rotate", None))
        width, height = height, width
    if width > fit_w or height > fit_h:
        # 兜底：缩放放入，此时放弃 1:1（找边失败回退整幅原图，或原件宽于画布）
        fallback_scale = min(fit_w / width, fit_h / height)
        width = max(1, round(width * fallback_scale))
        height = max(1, round(height * fallback_scale))
        ops.append(("resize", (width, height)))
    x = (A4_W - width) // 2
    y = (box_h - height) // 2
    feather = min(FEATHER, margin_px)  # 羽化只能吃余量，不能把原件边缘变半透明
    return ops, (width, height), x, y, feather, fallback_scale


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
