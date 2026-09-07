"""校准页脚本的冒烟测试：两种页面都要能画出来、尺寸是 A4。

值得写是因为这个脚本没有别的调用者——一旦某个页面构建函数引用了被删掉的
辅助函数，只有真去打印那一张才会发现（`--pattern ruler` 就这样坏过一次）。
"""

import pytest

from scripts import print_test_page as page


@pytest.mark.parametrize("pattern", sorted(page.PAGES))
def test_page_renders_at_a4_300dpi(pattern):
    image = page.PAGES[pattern]()
    assert image.size == (page.A4_W, page.A4_H)


def test_margin_page_reaches_every_canvas_edge():
    # 四把边尺必须从画布边缘起画：内缩一点点就会把打印机的裁切量读大
    image = page.build_margin_page().convert("L")
    w, h = image.size
    assert image.getpixel((w // 2, 0)) < 128       # 上
    assert image.getpixel((w // 2, h - 1)) < 128   # 下
    assert image.getpixel((0, h // 2)) < 128       # 左
    assert image.getpixel((w - 1, h // 2)) < 128   # 右
