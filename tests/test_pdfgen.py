import io

import pytest
from PIL import Image
from pypdf import PdfReader

from app import pdfgen


def _card(w=1012, h=638, color=(200, 60, 40)):
    return Image.new("RGB", (w, h), color)


def _pdf(images, **kwargs) -> bytes:
    """按生产路径出 PDF：main.pdf() 也是 compose_canvas 之后直接 save。

    曾经有个 compose_pdf 包装，但生产早已不走它，参数又没跟着 compose_canvas
    一起长（白点没转发下去），只剩测试在用——留着一个行为与生产静默分叉的
    函数比没有更危险，已删除。
    """
    buf = io.BytesIO()
    pdfgen.compose_canvas(images, 300, **kwargs).save(
        buf, "PDF", resolution=float(pdfgen.CANVAS_DPI)
    )
    return buf.getvalue()


def test_duplex_pdf_is_one_a4_page():
    data = _pdf([_card(), _card()])
    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 1
    box = reader.pages[0].mediabox
    # A4 = 595.3 × 841.9 pt
    assert abs(float(box.width) - 595.3) < 1.5
    assert abs(float(box.height) - 841.9) < 1.5


def test_single_pdf_is_one_a4_page():
    data = _pdf([_card()])
    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 1
    assert abs(float(reader.pages[0].mediabox.width) - 595.3) < 1.5


def _plan_duplex(w, h, margin_px=pdfgen.DEFAULT_MARGIN_PX):
    return pdfgen._plan(w, h, 300, pdfgen.A4_H // 2, margin_px, pdfgen.MARGIN)


def test_tall_card_rotated_to_keep_true_size():
    # 高度超过半页但横放能 1:1 放下 → 必须旋转，而不是缩放
    ops, size, _, _, _, scale = _plan_duplex(700, 2000)
    assert [kind for kind, _ in ops] == ["rotate"]
    assert size == (2000, 700)
    assert scale == 1.0  # 1:1 完好


def test_rotation_preserves_margin_and_feather():
    """旋转前不该白白裁掉余量——裁完还是放不下、最后仍要旋转的原件尤其如此。

    先裁后转会把 12mm 余量整圈吃掉，margin 归零 → 羽化归零 → 贴图边界露出硬接缝，
    正是迭代 8-10 解决掉的那个问题。判据：同一张原件横放/竖放喂入，结果必须一致。
    """
    portrait = _plan_duplex(1200, 2000)
    landscape = _plan_duplex(2000, 1200)
    assert portrait[1] == landscape[1] == (2000, 1200)
    assert portrait[4] == landscape[4] == pdfgen.FEATHER  # 羽化没被裁没
    assert not any(kind == "crop" for kind, _ in portrait[0])


def test_wide_original_also_rotates_instead_of_shrinking():
    # 宽度溢出但转 90° 能 1:1 放下：只看高度溢出会白白掉进兜底缩放
    ops, size, _, _, _, scale = pdfgen._plan(
        3508, 2480, 300, pdfgen.A4_H, 0, pdfgen.SINGLE_MARGIN
    )
    assert [kind for kind, _ in ops] == ["rotate"]
    assert size == (2480, 3508) and scale == 1.0


def test_oversized_fallback_scales_and_reports_it():
    # 双面模式下找边失败回退整幅原图：放不下就缩，但缩了必须报出来
    ops, _, _, _, _, scale = _plan_duplex(2550, 3508)
    assert any(kind == "resize" for kind, _ in ops)
    assert scale < 1.0
    assert _pdf([_card(2550, 3508)] * 2).startswith(b"%PDF")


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


def test_full_platen_original_cannot_keep_true_size_on_a4():
    """玻璃板 215.9mm 宽而 A4 画布只有 210mm，铺满玻璃板的内容必然被缩。

    这不是可以修的 bug（宽于 A4 的东西没法在 A4 上 1:1 印全），但**必须报出来**：
    1:1 是项目根基，静默破掉比破掉本身更糟。上一版测试用 2480 宽——恰好是唯一
    不触发缩放的宽度，所以没挡住。
    """
    assert pdfgen.render_scale([(2550, 3508)], 300, [0]) < 0.98
    # 正好 A4 宽：不缩，1:1 完好
    assert pdfgen.render_scale([(pdfgen.A4_W, pdfgen.A4_H)], 300, [0]) == 1.0
    # 正常尺寸的证件双面：更不会缩
    assert pdfgen.render_scale([(1012, 638), (1012, 638)], 300) == 1.0


def test_duplex_mode_still_confines_each_side_to_half_page():
    # 同一张整幅 A4 原件走双面模式时必须缩进半页，不能溢出到另一半
    full = _card(pdfgen.A4_W, pdfgen.A4_H, color=(200, 60, 40))
    canvas = pdfgen.compose_canvas([full, _card()], 300, bg_color=(255, 255, 255))
    # 上半页正中被正面占据，下半页正中应是反面那张小卡而非溢出的正面
    assert canvas.getpixel((pdfgen.A4_W // 2, pdfgen.A4_H // 4)) == (200, 60, 40)
    assert canvas.getpixel((5, pdfgen.A4_H // 2 + 5)) == (255, 255, 255)


def test_white_ground_works_even_when_canvas_fill_is_already_white():
    """原件铺满玻璃板时画布填充色被换成纯白，白底不能因此退化成恒等映射。

    那种页面恰恰是最费墨的一种。基准必须从画布自身取，不能用 bg_color——
    它同时还是画布填充色和旋转填充色，一参三用。
    """
    page = Image.new("RGB", (pdfgen.A4_W, pdfgen.A4_H), (232, 232, 232))
    canvas = pdfgen.compose_canvas(
        [page], 300, bg_color=(255, 255, 255), margins_px=[0], white_ground=True
    )
    assert canvas.getpixel((pdfgen.A4_W // 2, pdfgen.A4_H // 2)) == (255, 255, 255)


def test_white_ground_is_a_global_transform():
    # 全局性是接缝不可见的前提：同一个输入值在任何位置都要映射到同一个输出值
    page = Image.new("RGB", (pdfgen.A4_W, pdfgen.A4_H), (230, 230, 230))
    page.paste(Image.new("RGB", (400, 400), (120, 120, 120)), (100, 100))
    page.paste(Image.new("RGB", (400, 400), (120, 120, 120)), (1500, 2500))
    canvas = pdfgen.compose_canvas([page], 300, margins_px=[0], white_ground=True)
    assert canvas.getpixel((200, 200)) == canvas.getpixel((1600, 2600))
    assert canvas.getpixel((50, 50)) == (255, 255, 255)


SAFE_PX = round(8.0 / 25.4 * pdfgen.CANVAS_DPI)  # 见 ipp.PRINT_SAFE_MM


def test_exceeds_print_area_flags_only_content_near_the_edges():
    small = (1012, 638)
    assert not pdfgen.exceeds_print_area([small, small], 300, SAFE_PX)
    # 铺满画布的单页内容一定伸进那一圈
    assert pdfgen.exceeds_print_area([(pdfgen.A4_W, pdfgen.A4_H)], 300, SAFE_PX, [0])


def test_exceeds_print_area_rejects_impossible_page_counts():
    # 与 compose_canvas 保持同一条校验，否则 zip 会静默截断成 2 张
    with pytest.raises(ValueError):
        pdfgen.exceeds_print_area([(100, 100)] * 3, 300, SAFE_PX)


def test_canvas_uses_scan_background_color():
    bg = (238, 236, 230)
    data = _pdf([_card(), _card()], bg_color=bg)
    reader = PdfReader(io.BytesIO(data))
    page_img = next(iter(reader.pages[0].images)).image.convert("RGB")
    corner = page_img.getpixel((5, 5))
    # PDF 内嵌 JPEG 有轻微有损，允许小容差
    assert all(abs(a - b) <= 6 for a, b in zip(corner, bg))
