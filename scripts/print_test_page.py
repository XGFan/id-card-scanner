"""打印测试页：满版铺墨测试（默认）与 1:1 标尺校准页。

边尺页（--pattern margin，默认）量的是画布四边各被裁掉多少：每条纸边正中一把
0–20mm 的尺，第一个能看到的数字就是那侧的裁切量。实测上下各 8mm、左右各约 4mm。
纸上的白边消不掉——这台机器不支持无边距（media-*-margin-supported 里没有 0）。

标尺页（--pattern ruler）验的是缩放：量 54mm 的卡时 5% 缩放只差 2.7mm，
卷尺和纸张形变就吃掉了；量 200mm 标尺，5% 就是 10mm，一眼可见。

用法（打印机与本机同网段）：
    uv run python -m scripts.print_test_page                 # 打边尺页
    uv run python -m scripts.print_test_page --save p.jpg    # 只存图不打
    uv run python -m scripts.print_test_page --pattern ruler
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys

from PIL import Image, ImageDraw, ImageFont

from app import config, ipp, settings

DPI = 300
A4_W, A4_H = 2480, 3508
BLACK = (0, 0, 0)


def mm(value: float) -> int:
    return round(value / 25.4 * DPI)


def _font(size: int) -> ImageFont.ImageFont:
    return ImageFont.load_default(size=size)


RULER_MM = 20  # 边尺长度：够读出白边，又只占极少的墨


def build_margin_page() -> Image.Image:
    """四把边尺：每条纸边正中一把，从画布边缘向内 0–20mm。

    读法：每把尺上第一个能看到的数字，就是那一侧的白边宽度。左右两把读数相等
    即左右对称。整页除这四把尺外全白，覆墨可以忽略。
    """
    page = Image.new("RGB", (A4_W, A4_H), (255, 255, 255))
    draw = ImageDraw.Draw(page)
    font = _font(40)
    for edge in ("top", "bottom", "left", "right"):
        _edge_ruler(draw, font, edge)
    draw.text(
        (A4_W // 2, A4_H // 2),
        "read the first visible number on each ruler",
        font=font,
        fill=BLACK,
        anchor="mm",
    )
    return page


def _edge_ruler(draw: ImageDraw.ImageDraw, font: ImageFont.ImageFont, edge: str) -> None:
    """一把垂直于纸边、从画布边缘向内的毫米尺，画在该边正中。"""
    origin, inward = {
        "top": ((A4_W // 2, 0), (0, 1)),
        "bottom": ((A4_W // 2, A4_H - 1), (0, -1)),
        "left": ((0, A4_H // 2), (1, 0)),
        "right": ((A4_W - 1, A4_H // 2), (-1, 0)),
    }[edge]
    ox, oy = origin
    ix, iy = inward
    px, py = iy, ix  # 刻度线方向：垂直于尺身，即平行于纸边

    draw.line(
        [ox, oy, ox + ix * mm(RULER_MM), oy + iy * mm(RULER_MM)],
        fill=BLACK,
        width=mm(0.25),
    )
    for k in range(1, RULER_MM + 1):
        x, y = ox + ix * mm(k), oy + iy * mm(k)
        size = mm(4 if k % 5 == 0 else 2)
        draw.line([x, y, x + px * size, y + py * size], fill=BLACK, width=mm(0.25))
        if k % 5 == 0:
            draw.text(
                (x + px * mm(8), y + py * mm(8)), f"{k}", font=font, fill=BLACK, anchor="mm"
            )


def build_ruler_page() -> Image.Image:
    """1:1 校准页：只剩两条标尺，用来复查缩放（已验过 200mm 无缩放）。"""
    page = Image.new("RGB", (A4_W, A4_H), (255, 255, 255))
    draw = ImageDraw.Draw(page)
    tick_font, title_font = _font(34), _font(52)
    draw.text((mm(15), mm(14)), "IPP PRINT CALIBRATION", font=title_font, fill=BLACK)
    draw.text(
        (mm(15), mm(22)), "rulers must measure 200mm / 250mm", font=tick_font, fill=BLACK
    )
    _ruler(draw, tick_font, x0=mm(5), y0=mm(120), length_mm=200, horizontal=True)
    _ruler(draw, tick_font, x0=mm(30), y0=mm(35), length_mm=250, horizontal=False)
    return page


PAGES = {"margin": build_margin_page, "ruler": build_ruler_page}


def _ruler(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    x0: int,
    y0: int,
    length_mm: int,
    horizontal: bool,
) -> None:
    """长标尺：每 10mm 一刻度，每 50mm 长刻度并标数字。量它判断有没有被缩放。"""
    end = (x0 + mm(length_mm), y0) if horizontal else (x0, y0 + mm(length_mm))
    draw.line([x0, y0, *end], fill=BLACK, width=mm(0.3))
    for offset in range(0, length_mm + 1, 10):
        major = offset % 50 == 0
        size = mm(6 if major else 3)
        if horizontal:
            x = x0 + mm(offset)
            draw.line([x, y0, x, y0 - size], fill=BLACK, width=mm(0.3))
            if major:
                # 居中锚定：末尾的 200 才不会被纸边切掉
                draw.text((x, y0 + mm(2)), f"{offset}", font=font, fill=BLACK, anchor="ma")
        else:
            y = y0 + mm(offset)
            draw.line([x0, y, x0 + size, y], fill=BLACK, width=mm(0.3))
            if major:
                draw.text((x0 + mm(8), y), f"{offset}", font=font, fill=BLACK, anchor="lm")
    label = f"{length_mm}mm"
    if horizontal:
        draw.text((x0 + mm(length_mm) - mm(20), y0 - mm(12)), label, font=font, fill=BLACK)
    else:
        draw.text((x0 + mm(20), y0 + mm(length_mm) - mm(2)), label, font=font, fill=BLACK,
                  anchor="lm")


def resolve_url(explicit: str | None) -> str:
    if explicit:
        return explicit
    if config.IPP_URL:
        return config.IPP_URL
    device = settings.load().get("device") or {}
    if device.get("url"):
        return ipp.derive_url(device["url"])
    if config.PRINTER_URL:
        return ipp.derive_url(config.PRINTER_URL)
    raise SystemExit("找不到打印机地址：用 --url 指定，或先在页面上选一次设备")


def main() -> None:
    parser = argparse.ArgumentParser(description="打印一张 1:1 校准页")
    parser.add_argument("--url", help="IPP 端点，如 http://192.168.1.100:631/ipp/print")
    parser.add_argument("--save", help="只把校准页存成 JPEG，不打印")
    parser.add_argument("--scaling", default="none", choices=["none", "fit"])
    parser.add_argument("--copies", type=int, default=1)
    parser.add_argument("--pattern", default="margin", choices=sorted(PAGES))
    args = parser.parse_args()

    buf = io.BytesIO()
    # dpi 写进 JFIF density —— print-scaling=none 下打印机据此定自然尺寸
    PAGES[args.pattern]().save(buf, "JPEG", quality=92, dpi=(DPI, DPI))
    jpeg = buf.getvalue()

    if args.save:
        with open(args.save, "wb") as fh:
            fh.write(jpeg)
        print(f"已保存 {args.save}（{len(jpeg) / 1024:.0f} KB）")
        return

    url = resolve_url(args.url)
    print(f"提交到 {url}（scaling={args.scaling}, {len(jpeg) / 1024:.0f} KB）…")
    try:
        job = asyncio.run(
            ipp.print_jpeg(
                url,
                jpeg,
                job_name="校准页",
                copies=args.copies,
                scaling=args.scaling,
            )
        )
    except ipp.PrintError as exc:
        sys.exit(f"打印失败：{exc}")
    print(f"已提交，job-id={job}")


if __name__ == "__main__":
    main()
