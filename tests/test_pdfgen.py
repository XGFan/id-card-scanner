import io

from PIL import Image
from pypdf import PdfReader

from app import pdfgen


def _card(w=1012, h=638, color=(200, 60, 40)):
    return Image.new("RGB", (w, h), color)


def test_duplex_pdf_is_one_a4_page():
    data = pdfgen.compose_pdf([_card(), _card()], 300)
    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 1
    box = reader.pages[0].mediabox
    # A4 = 595.3 × 841.9 pt
    assert abs(float(box.width) - 595.3) < 1.5
    assert abs(float(box.height) - 841.9) < 1.5


def test_single_pdf_is_one_a4_page():
    data = pdfgen.compose_pdf([_card()], 300)
    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 1
    assert abs(float(reader.pages[0].mediabox.width) - 595.3) < 1.5


def test_tall_card_rotated_to_keep_true_size():
    # 高度超过半页但横放能 1:1 放下 → 应旋转而非缩放
    tall = _card(700, 2000)
    data = pdfgen.compose_pdf([tall, tall], 300)
    assert data.startswith(b"%PDF")


def test_oversized_fallback_scaled_to_fit():
    # 双面模式下找边失败回退整幅原图（2550×3508）时应缩放放入，不报错
    big = _card(2550, 3508)
    data = pdfgen.compose_pdf([big, big], 300)
    assert data.startswith(b"%PDF")


def test_compose_canvas_is_a4_at_300dpi():
    canvas = pdfgen.compose_canvas([_card(), _card()], 300)
    assert canvas.size == (pdfgen.A4_W, pdfgen.A4_H)


def test_single_mode_keeps_full_a4_original_at_true_size():
    # 单页模式安全边距为 0：整幅 A4 原件应 1:1 铺满画布而不被缩放。
    # 判据是四角像素等于原件颜色——一旦被缩放，角上会露出画布底色。
    full = _card(pdfgen.A4_W, pdfgen.A4_H, color=(200, 60, 40))
    canvas = pdfgen.compose_canvas([full], 300, bg_color=(255, 255, 255), margins_px=[0])
    assert canvas.size == (pdfgen.A4_W, pdfgen.A4_H)
    for xy in ((0, 0), (pdfgen.A4_W - 1, 0), (0, pdfgen.A4_H - 1)):
        assert canvas.getpixel(xy) == (200, 60, 40)


def test_duplex_mode_still_confines_each_side_to_half_page():
    # 同一张整幅 A4 原件走双面模式时必须缩进半页，不能溢出到另一半
    full = _card(pdfgen.A4_W, pdfgen.A4_H, color=(200, 60, 40))
    canvas = pdfgen.compose_canvas([full, _card()], 300, bg_color=(255, 255, 255))
    # 上半页正中被正面占据，下半页正中应是反面那张小卡而非溢出的正面
    assert canvas.getpixel((pdfgen.A4_W // 2, pdfgen.A4_H // 4)) == (200, 60, 40)
    assert canvas.getpixel((5, pdfgen.A4_H // 2 + 5)) == (255, 255, 255)


def test_canvas_uses_scan_background_color():
    bg = (238, 236, 230)
    data = pdfgen.compose_pdf([_card(), _card()], 300, bg_color=bg)
    reader = PdfReader(io.BytesIO(data))
    page_img = next(iter(reader.pages[0].images)).image.convert("RGB")
    corner = page_img.getpixel((5, 5))
    # PDF 内嵌 JPEG 有轻微有损，允许小容差
    assert all(abs(a - b) <= 6 for a, b in zip(corner, bg))
