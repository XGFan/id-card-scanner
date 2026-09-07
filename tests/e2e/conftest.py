"""E2E 用的假设备服务：真起一个 uvicorn，但扫描仪和打印机都是假的。

默认跳过——需要浏览器，CI 里既没有浏览器也没有扫描仪。本地改前端后跑：
    E2E=1 uv run pytest tests/e2e
"""

from __future__ import annotations

import os
import pathlib
import socket
import threading
import time

import cv2
import numpy as np
import pytest


def pytest_collection_modifyitems(config, items) -> None:
    """默认跳过整个 e2e 目录。

    不能用 conftest 里的 pytestmark——那对测试用例不生效（只作用于 conftest
    自身收集到的东西），必须走这个钩子。
    """
    if os.environ.get("E2E") == "1":
        return
    # 这个钩子拿到的是整个会话的用例，不只是本目录的——必须按路径过滤
    here = pathlib.Path(__file__).parent
    skip = pytest.mark.skip(reason="E2E 需要浏览器，默认跳过（设 E2E=1 开启）")
    for item in items:
        if here in pathlib.Path(str(item.path)).parents:
            item.add_marker(skip)

# 打印任务记录。必须通过 fixture 取用：tests/e2e 没有 __init__.py，
# `from tests.e2e.conftest import ...` 会把 conftest 再导入一次，
# 拿到的是另一个模块实例里的另一份列表。
_PRINTED: list[dict] = []


def _platen_jpeg() -> bytes:
    """假的整幅玻璃板扫描图：浅色底 + 一张倾斜的深色卡。"""
    img = np.full((3508, 2550, 3), 242, dtype=np.uint8)
    box = cv2.boxPoints(((1200, 1500), (1012, 638), 8)).astype(np.int32)
    cv2.fillPoly(img, [box], (150, 90, 50))
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def app_url() -> str:
    import uvicorn

    from app import main

    async def fake_scan(base_url: str, dpi: int) -> bytes:
        return _platen_jpeg()

    async def fake_available(url: str) -> bool:
        return True

    async def fake_print(url, jpeg, **kwargs):
        _PRINTED.append({"url": url, **kwargs})
        return 7

    # 必须用 MonkeyPatch 而不是直接赋值：main.escl / main.settings 就是那几个模块
    # 本身，直接赋值会在整个 pytest 会话里一直生效，污染其它测试（test_settings
    # 曾因此挂掉）。session 级 fixture 结束时 undo。
    patch = pytest.MonkeyPatch()
    main._sides.clear()
    main._mode = main.DEFAULT_MODE
    patch.setattr(main, "_device", {"name": "E2E 扫描仪", "url": "http://e2e-printer:8080"})
    patch.setattr(main.escl, "scan_jpeg", fake_scan)
    patch.setattr(main.devices, "is_available", fake_available)
    patch.setattr(main.ipp, "is_available", fake_available)
    patch.setattr(main.ipp, "print_jpeg", fake_print)

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "测试服务没起来"
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    patch.undo()


@pytest.fixture()
def printed() -> list[dict]:
    return _PRINTED


@pytest.fixture()
def page(app_url):
    from playwright.sync_api import sync_playwright

    from app import main

    # 服务是 session 级的，会话状态会跨用例泄漏，每个用例前清干净
    main._sides.clear()
    main._mode = main.DEFAULT_MODE
    _PRINTED.clear()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(app_url)
        page.wait_for_function("() => typeof lastState !== 'undefined' && lastState.mode")
        yield page
        browser.close()
