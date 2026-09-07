"""打印校准页：验证 IPP 直打是不是真 1:1，以及实际可打印区有多大。

为什么要单独一张校准页，而不是打一张复印件量证件宽度：**放大误差**。
量 54mm 的卡，5% 缩放只差 2.7mm，卷尺和纸张形变就吃掉了；量 200mm 标尺，
5% 就是 10mm，一眼可见、不会误判。

用法（打印机与本机同网段）：
    uv run python -m scripts.print_test_page              # 直接打
    uv run python -m scripts.print_test_page --save p.jpg # 只存图不打
    uv run python -m scripts.print_test_page --scaling fit

打出来以后量三件事：
1. 水平标尺两端相距是否正好 200mm（垂直标尺 250mm）→ 有没有被缩放
2. 底部阶梯上哪一格最先完整印出 → 实际下边距（设备自报 12.7mm）
3. 四角十字缺了几个 → 实际上/左/右边距（设备自报 2.96mm）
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


def build_page() -> Image.Image:
    page = Image.new("RGB", (A4_W, A4_H), (255, 255, 255))
    draw = ImageDraw.Draw(page)
    tick_font, title_font = _font(34), _font(52)

    # 纸边内 0.5mm 的细框：打出来缺哪条边，就知道那侧被裁了多少
    draw.rectangle(
        [mm(0.5), mm(0.5), A4_W - mm(0.5), A4_H - mm(0.5)], outline=BLACK, width=mm(0.2)
    )

    # 全部用 ASCII：默认字体没有中文字形，容器里也没有可依赖的 CJK 字体
    draw.text((mm(15), mm(12)), "IPP PRINT CALIBRATION", font=title_font, fill=BLACK)
    draw.text(
        (mm(15), mm(20)),
        "media=iso_a4 / 300dpi / rulers must measure 200mm and 250mm",
        font=tick_font,
        fill=BLACK,
    )

    _ruler(draw, tick_font, x0=mm(5), y0=mm(100), length_mm=200, horizontal=True)
    _ruler(draw, tick_font, x0=mm(25), y0=mm(30), length_mm=250, horizontal=False)

    # 四角十字，中心距两边各 5mm
    for cx, cy in (
        (mm(5), mm(5)),
        (A4_W - mm(5), mm(5)),
        (mm(5), A4_H - mm(5)),
        (A4_W - mm(5), A4_H - mm(5)),
    ):
        draw.line([cx - mm(3), cy, cx + mm(3), cy], fill=BLACK, width=mm(0.3))
        draw.line([cx, cy - mm(3), cx, cy + mm(3)], fill=BLACK, width=mm(0.3))

    _bottom_ladder(draw, tick_font)
    return page


def _ruler(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont,
    x0: int,
    y0: int,
    length_mm: int,
    horizontal: bool,
) -> None:
    """每 10mm 一刻度，每 50mm 长刻度并标数字。"""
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
                draw.text((x0 + mm(8), y - mm(2)), f"{offset}", font=font, fill=BLACK)
    label = f"{length_mm}mm"
    if horizontal:
        draw.text((x0 + mm(length_mm) - mm(20), y0 - mm(12)), label, font=font, fill=BLACK)
    else:
        draw.text((x0 + mm(20), y0 + mm(length_mm) - mm(2)), label, font=font, fill=BLACK, anchor="lm")


def _bottom_ladder(draw: ImageDraw.ImageDraw, font: ImageFont.ImageFont) -> None:
    """底部阶梯：距纸底 2–20mm 各画一条短线，看哪条最先完整印出。

    每 2mm 一条但只每 4mm 标一次数字——2mm 行距放不下 2.4mm 高的字，
    全标必然糊成一团（未标注的那几条按间隔数即可）。
    """
    x = mm(120)
    for offset in range(2, 21, 2):
        y = A4_H - mm(offset)
        labelled = offset % 4 == 2
        draw.line([x, y, x + mm(40 if labelled else 30), y], fill=BLACK, width=mm(0.3))
        if labelled:
            draw.text((x + mm(42), y), f"{offset}mm", font=font, fill=BLACK, anchor="lm")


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
    args = parser.parse_args()

    buf = io.BytesIO()
    # dpi 写进 JFIF density —— print-scaling=none 下打印机据此定自然尺寸
    build_page().save(buf, "JPEG", quality=92, dpi=(DPI, DPI))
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
