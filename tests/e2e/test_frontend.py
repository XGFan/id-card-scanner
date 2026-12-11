"""前端 E2E：重点覆盖框选的坐标换算。

为什么是这条链路：预览 900px ↔ 原图 2550px ↔ 可旋转矩形的角度，这套换算错了
不会报任何错，只会产出一张裁歪的复印件，用户未必立刻发现。模式切换和打印面板
都是「错了立刻看得见」的，顺带覆盖即可。
"""

from __future__ import annotations

import json

RECT = {"cx": 1200, "cy": 1500, "w": 900, "h": 560, "angle": 20}


def _scan(page, side: str) -> None:
    page.evaluate(f"() => scan({json.dumps(side)})")
    page.wait_for_function(f"() => lastState[{json.dumps(side)}] && !scanning")


def test_mode_switch_rebuilds_tabs_and_buttons(page):
    assert page.eval_on_selector_all("#tabs .tab", "els => els.map(e => e.dataset.tab)") == [
        "front",
        "back",
        "composite",
    ]
    page.click('#modebar .tab[data-mode="single"]')
    page.wait_for_function("() => lastState.mode === 'single'")
    assert page.is_hidden("#modeconfirm")  # 没有扫描结果，直接切换
    assert page.eval_on_selector_all("#tabs .tab", "els => els.map(e => e.dataset.tab)") == [
        "single",
        "composite",
    ]
    labels = page.eval_on_selector_all(
        ".actions button:not([hidden]) .label", "els => els.map(e => e.textContent)"
    )
    assert labels == ["开始扫描"]


def _server_state(page) -> dict:
    return page.evaluate("async () => (await fetch('/api/state')).json()")


def test_mode_switch_with_results_confirms_in_place(page):
    """有扫描结果时切模式先在模式栏下原地确认；取消、Esc、点别处、窗口失焦都不切、不清。"""
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    _scan(page, "front")
    _scan(page, "back")
    single = '#modebar .tab[data-mode="single"]'

    page.click(single)
    assert page.is_visible("#modeconfirm")
    assert page.text_content("#modeconfirm-text") == "切换会清空 2 条扫描结果"
    # 确认按钮不抢默认焦点
    assert page.evaluate("() => document.activeElement.id") == "btn-mode-cancel"
    page.click("#btn-mode-cancel")
    assert page.is_hidden("#modeconfirm")
    assert page.evaluate("() => document.activeElement.dataset.mode") == "single"

    page.click(single)
    page.keyboard.press("Escape")
    assert page.is_hidden("#modeconfirm")

    page.click(single)
    page.click("h1")
    assert page.is_hidden("#modeconfirm")

    # 切到别的标签页或应用：收起，且不把焦点抢回模式栏
    page.click(single)
    page.evaluate("() => window.dispatchEvent(new Event('blur'))")
    assert page.is_hidden("#modeconfirm")
    assert page.evaluate("() => document.activeElement.dataset.mode") is None

    state = _server_state(page)
    assert state["mode"] == "duplex" and state["front"] and state["back"]
    assert page.evaluate("() => lastState.mode") == "duplex"

    page.click(single)
    page.click("#btn-mode-confirm")
    page.wait_for_function("() => lastState.mode === 'single'")
    assert page.is_hidden("#modeconfirm")
    state = _server_state(page)
    assert state["mode"] == "single" and state["single"] is None
    assert dialogs == []


def test_manual_selection_round_trips_through_the_server(page):
    """前端画的框 == 服务端裁的框：这是整条链路唯一会静默出错的地方。"""
    _scan(page, "front")
    page.click('#tabs .tab[data-tab="front"]')
    page.click("#btn-crop")

    page.evaluate(f"() => {{ crop.rect = {json.dumps(RECT)}; drawCrop(); }}")
    page.evaluate("() => applyCrop()")
    page.wait_for_function("() => lastState.front.manual === true")

    back = page.evaluate("() => rectFromQuad(lastState.front.quad)")
    for key, expected in RECT.items():
        assert abs(back[key] - expected) < 0.5, f"{key} 没有往返回来：{back[key]}"


def test_corner_drag_keeps_opposite_corner_fixed(page):
    """旋转框拖角时对角必须钉死——算错了框会整体漂移，用户只会看到裁偏。"""
    _scan(page, "front")
    page.click('#tabs .tab[data-tab="front"]')
    page.click("#btn-crop")
    page.evaluate(f"() => {{ crop.rect = {json.dumps(RECT)}; drawCrop(); }}")

    corner = page.locator('#view-overlay [data-role="corner"][data-sx="1"][data-sy="1"]')
    box = corner.bounding_box()
    start = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    opposite = "(r) => { const a = r.angle * Math.PI / 180, c = Math.cos(a), s = Math.sin(a); return { x: r.cx - r.w / 2 * c + r.h / 2 * s, y: r.cy - r.w / 2 * s - r.h / 2 * c }; }"
    before = page.evaluate(f"() => ({opposite})(crop.rect)")

    page.mouse.move(*start)
    page.mouse.down()
    page.mouse.move(start[0] + 60, start[1] + 30, steps=5)
    page.mouse.up()

    after = page.evaluate(f"() => ({opposite})(crop.rect)")
    rect = page.evaluate("() => crop.rect")
    assert rect["w"] > RECT["w"] and rect["h"] > RECT["h"]
    assert abs(rect["angle"] - RECT["angle"]) < 1e-6
    assert abs(after["x"] - before["x"]) < 1.0 and abs(after["y"] - before["y"]) < 1.0


def test_restore_auto_clears_manual_flag(page):
    _scan(page, "front")
    page.click('#tabs .tab[data-tab="front"]')
    page.click("#btn-crop")
    page.evaluate(f"() => {{ crop.rect = {json.dumps(RECT)}; drawCrop(); }}")
    page.evaluate("() => applyCrop()")
    page.wait_for_function("() => lastState.front.manual === true")

    page.click("#btn-crop-auto")
    page.wait_for_function("() => lastState.front.manual === false")


def test_print_panel_sends_chosen_options(page, printed):
    _scan(page, "front")
    _scan(page, "back")
    page.wait_for_selector("#printbar:not([hidden])")

    page.fill("#copies", "3")
    page.check("#mono")
    page.check("#white")
    page.click("#btn-print")
    page.wait_for_function("() => document.getElementById('hint').textContent.includes('已发送')")

    assert printed and printed[0]["copies"] == 3
    assert printed[0]["monochrome"] is True
    assert printed[0]["scaling"] == "none"  # 默认真 1:1


def test_lost_true_size_is_reported_not_swallowed(page):
    """1:1 破掉必须说出来，且不能再声称「下载的 PDF 完整」。

    玻璃板 215.9mm 宽而 A4 画布只有 210mm，单页模式铺满玻璃板必然缩 2.7%。
    上一版这里显示的是「下载的 PDF 完整」——在这个场景下是句假话。
    """
    _scan(page, "front")
    _scan(page, "back")
    page.evaluate("() => render({ ...lastState, scale: 0.9729, clipped: true })")
    note = page.text_content("#scalenote")
    assert "2.7%" in note and "不再是 1:1" in note
    assert "PDF 完整" not in page.text_content("#clipnote")

    # 没缩的时候照旧只报裁边，并明确 PDF 是完整的
    page.evaluate("() => render({ ...lastState, scale: 1.0, clipped: true })")
    assert page.is_hidden("#scalenote")
    assert "PDF 完整" in page.text_content("#clipnote")

    page.evaluate("() => render({ ...lastState, scale: 1.0, clipped: false })")
    assert page.is_hidden("#clipnote")


def test_shrink_warning_survives_a_printerless_device(page):
    """设备不支持 IPP 时打印面板整块隐藏，但「PDF 不再是 1:1」必须照样看得见。"""
    _scan(page, "front")
    _scan(page, "back")
    page.evaluate("() => { canPrint = false; render({ ...lastState, scale: 0.988 }); }")
    assert page.is_hidden("#printbar")
    assert page.is_visible("#scalenote")
    assert "1.2%" in page.text_content("#scalenote")


def test_white_ground_reaches_preview_and_pdf_links(page):
    _scan(page, "front")
    _scan(page, "back")
    page.check("#white")
    page.click('#tabs .tab[data-tab="composite"]')
    page.wait_for_function("() => viewImg.dataset.src.includes('white=true')")
    assert "white=true" in page.get_attribute("#download", "href")


def _assert_same_height(page, selectors: list[str], target: float, tol: float = 0.5) -> None:
    boxes = [page.locator(sel).bounding_box() for sel in selectors]
    for sel, box in zip(selectors, boxes):
        assert box is not None, f"{sel} 不可见"
        assert abs(box["height"] - target) <= tol, f"{sel} 高度为 {box['height']}px，期望 {target}px"
    first = boxes[0]["height"]
    for sel, box in zip(selectors[1:], boxes[1:]):
        assert abs(box["height"] - first) <= tol, f"{sel} ({box['height']}px) 与 {selectors[0]} ({first}px) 不等高"


def test_same_row_controls_are_30px_and_equal_height(page):
    """同一行控件（输入框与按钮）桌面 30px 且等高，触屏兜底 44px 且等高。"""
    # 扫描操作行
    _assert_same_height(page, ["#btn-a", "#btn-b", "#btn-reset"], 30.0)

    # 设备手动输入行：输入框 + 连接按钮
    page.evaluate("() => { document.getElementById('picker').hidden = false; }")
    _assert_same_height(page, ["#dev-url", "#btn-manual"], 30.0)

    # 打印栏：打印按钮 + 份数输入框
    _scan(page, "front")
    _scan(page, "back")
    page.wait_for_selector("#printbar:not([hidden])")
    _assert_same_height(page, ["#btn-print", "#copies"], 30.0)

    # 触屏兜底（data-pointer="coarse"）：放大到 44px 且仍等高
    page.evaluate("() => document.documentElement.setAttribute('data-pointer', 'coarse')")
    _assert_same_height(page, ["#dev-url", "#btn-manual"], 44.0)
    _assert_same_height(page, ["#btn-print", "#copies"], 44.0)
