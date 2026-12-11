import asyncio

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import main


def _fake_platen_jpeg() -> bytes:
    img = np.full((3508, 2550, 3), 242, dtype=np.uint8)
    box = cv2.boxPoints(((1200, 1500), (1012, 638), 8)).astype(np.int32)
    cv2.fillPoly(img, [box], (150, 90, 50))
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


printed: list[dict] = []


@pytest.fixture()
def client(monkeypatch):
    printed.clear()
    # 锁在首次使用时绑定事件循环。E2E 的 uvicorn 跑在自己的循环里，同一个会话里
    # 先跑过 E2E 再跑这些用例，复用同一把锁会 RuntimeError（生产只有一个循环，
    # 不受影响）。每个用例换一批新锁。
    main._scan_lock = asyncio.Lock()
    main._print_lock = asyncio.Lock()
    main._render_lock = asyncio.Lock()
    main._sides.clear()
    main._mode = main.DEFAULT_MODE
    main._device = {"name": "测试扫描仪", "url": "http://fake-printer:8080"}

    async def fake_scan(base_url: str, dpi: int) -> bytes:
        return _fake_platen_jpeg()

    async def fake_available(url: str) -> bool:
        return True

    async def fake_print(url, jpeg, **kwargs):
        printed.append({"url": url, "jpeg": jpeg, **kwargs})
        return 42

    monkeypatch.setattr(main.escl, "scan_jpeg", fake_scan)
    monkeypatch.setattr(main.devices, "is_available", fake_available)
    monkeypatch.setattr(main.ipp, "is_available", fake_available)
    monkeypatch.setattr(main.ipp, "print_jpeg", fake_print)
    monkeypatch.setattr(main.settings, "save", lambda data: None)
    return TestClient(main.app)


def test_full_flow(client):
    resp = client.post("/api/scan/front")
    assert resp.status_code == 200
    assert resp.json()["front"]["detected"] is True

    # 只有一面时不能出 PDF / 复印件预览
    assert client.get("/api/pdf").status_code == 409
    assert client.get("/api/composite").status_code == 409

    assert client.post("/api/scan/back").status_code == 200

    pdf = client.get("/api/pdf")
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")
    assert pdf.headers["content-type"] == "application/pdf"

    img = client.get("/api/image/front")
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/jpeg"

    preview = client.get("/api/preview/front")
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "image/jpeg"
    assert preview.content.startswith(b"\xff\xd8")

    composite = client.get("/api/composite")
    assert composite.status_code == 200
    assert composite.headers["content-type"] == "image/jpeg"
    assert composite.content.startswith(b"\xff\xd8")

    state = client.post("/api/reset").json()
    assert state["mode"] == "duplex"
    assert state["front"] is None and state["back"] is None


def test_single_mode_needs_only_one_scan(client):
    assert client.post("/api/mode", json={"mode": "single"}).json()["mode"] == "single"
    # 单页模式下 front/back 这两个面不存在
    assert client.post("/api/scan/front").status_code == 404

    assert client.get("/api/pdf").status_code == 409
    assert client.post("/api/scan/single").status_code == 200

    pdf = client.get("/api/pdf")
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")
    assert client.get("/api/composite").status_code == 200


def test_switching_mode_clears_scanned_sides(client):
    client.post("/api/scan/front")
    assert client.get("/api/state").json()["front"] is not None

    client.post("/api/mode", json={"mode": "single"})
    state = client.get("/api/state").json()
    assert state["mode"] == "single" and state["single"] is None
    assert "front" not in state and "back" not in state

    # 切回来同样是空的，不会把上一轮的正面翻出来
    client.post("/api/mode", json={"mode": "duplex"})
    assert client.get("/api/state").json()["front"] is None


def test_full_page_original_falls_back_to_white_ground(client):
    # 识别成功且铺满：采样环带落在玻璃板边缘暗带上，用它会在页面顶底留下深灰边条
    assert main._bg_color(
        {"detected": True, "coverage": 0.99, "bg": (116, 116, 116)}
    ) == (255, 255, 255)
    # 正常大小的原件：环带取到的是真实扫描背景，照常用
    assert main._bg_color(
        {"detected": True, "coverage": 0.30, "bg": (224, 222, 218)}
    ) == (224, 222, 218)
    # 识别失败：coverage 同样是 1.0，但 bg 是全图中位数这个好值，不能换成纯白，
    # 否则缩小后的整幅原图周围会露出一圈白边
    assert main._bg_color(
        {"detected": False, "coverage": 1.0, "bg": (224, 222, 218)}
    ) == (224, 222, 218)


def test_state_reports_lost_true_size(client, monkeypatch):
    # 单页模式扫一张铺满玻璃板的原件：内容比 A4 画布宽，1:1 保不住，state 必须说出来
    def full_platen() -> bytes:
        img = np.full((3508, 2550, 3), 60, dtype=np.uint8)
        cv2.rectangle(img, (10, 10), (2540, 3498), (235, 235, 235), -1)
        ok, buf = cv2.imencode(".jpg", img)
        assert ok
        return buf.tobytes()

    async def fake_scan(base_url: str, dpi: int) -> bytes:
        return full_platen()

    monkeypatch.setattr(main.escl, "scan_jpeg", fake_scan)
    client.post("/api/mode", json={"mode": "single"})
    state = client.post("/api/scan/single").json()
    assert state["scale"] < 0.99, state["scale"]

    # 正常大小的证件不受影响。注意不能用 monkeypatch.undo()——client fixture 用的是
    # 同一个 monkeypatch 实例，undo 会把它的假扫描也一起撤掉、退回真设备
    async def small_card(base_url: str, dpi: int) -> bytes:
        return _fake_platen_jpeg()

    monkeypatch.setattr(main.escl, "scan_jpeg", small_card)
    client.post("/api/reset")
    client.post("/api/mode", json={"mode": "duplex"})
    client.post("/api/scan/front")
    assert client.post("/api/scan/back").json()["scale"] == 1.0


@pytest.mark.parametrize(
    "body",
    [{"copies": 0}, {"copies": 100}, {"scaling": "auto"}],
)
def test_print_rejects_bad_options_before_touching_device(client, body):
    # 422 而不是 502：这是客户端输入错误，不该先跟打印机往返一次再报成设备故障
    client.post("/api/scan/front")
    client.post("/api/scan/back")
    assert client.post("/api/print", json=body).status_code == 422
    assert not printed


def test_unknown_mode_rejected(client):
    assert client.post("/api/mode", json={"mode": "triplex"}).status_code == 422


def test_manual_crop_reuses_raw_without_rescanning(client):
    client.post("/api/scan/front")
    scans = len(main._sides["front"]["raw"])

    resp = client.post(
        "/api/crop/front", json={"cx": 1200, "cy": 1500, "w": 900, "h": 560, "angle": 8}
    )
    assert resp.status_code == 200
    front = resp.json()["front"]
    assert front["manual"] is True
    assert front["detected"] is True
    # 原始扫描图没动过，说明没有重新扫描
    assert len(main._sides["front"]["raw"]) == scans

    # 手动框的语义是原件边界：裁出来还要外扩 12mm 余量，所以比框大
    assert main._sides["front"]["size"][0] > 900


def test_crop_auto_restores_detection(client):
    client.post("/api/scan/front")
    client.post("/api/crop/front", json={"cx": 1200, "cy": 1500, "w": 900, "h": 560})
    assert client.get("/api/state").json()["front"]["manual"] is True

    resp = client.post("/api/crop/front/auto")
    assert resp.status_code == 200
    assert resp.json()["front"]["manual"] is False


@pytest.mark.parametrize(
    "rect",
    [
        {"cx": 100, "cy": 100, "w": 0, "h": 100},          # 非正宽高
        {"cx": 99999, "cy": 100, "w": 10, "h": 10},        # 框心出界
        # 巨大的框会直接变成 _warp 的输出分配尺寸，是最实际的一条 OOM 路径
        {"cx": 1200, "cy": 1500, "w": 30000, "h": 30000},
    ],
)
def test_crop_rejects_bad_rect(client, rect):
    client.post("/api/scan/front")
    assert client.post("/api/crop/front", json=rect).status_code == 422


@pytest.mark.parametrize("bad", [float("inf"), float("nan")])
def test_rect_rejects_non_finite(bad):
    # 非有限值用标准 JSON 送不进来，但 float 字段理论上可由非标准 JSON 携带，
    # 而 inf 会让 _warp 的尺寸计算直接抛 OverflowError，守卫留着
    body = main.RectIn(cx=100, cy=100, w=bad, h=100)
    with pytest.raises(main.HTTPException) as err:
        main._rect_from(body, {"raw_size": (2550, 3508)})
    assert err.value.status_code == 422


def test_crop_404_before_scan(client):
    assert client.post(
        "/api/crop/front", json={"cx": 100, "cy": 100, "w": 10, "h": 10}
    ).status_code == 404


def test_state_exposes_quad_for_frontend_overlay(client):
    client.post("/api/scan/front")
    state = client.get("/api/state").json()
    assert state["preview_w"] == main.PREVIEW_W
    assert state["front"]["raw_size"] == [2550, 3508]
    quad = state["front"]["quad"]
    assert len(quad) == 4 and len(quad[0]) == 2


def test_preview_has_no_burned_in_box(client):
    # 框由前端画；服务端再烧一个静态框会和交互框打架
    client.post("/api/scan/front")
    import cv2
    import numpy as np

    preview = client.get("/api/preview/front").content
    img = cv2.imdecode(np.frombuffer(preview, np.uint8), cv2.IMREAD_COLOR)
    b, g, r = cv2.split(img)
    green = ((g > 150) & (b < 120) & (r < 120)).sum()
    assert green == 0


def test_print_sends_canvas_to_printer(client):
    client.post("/api/scan/front")
    client.post("/api/scan/back")

    resp = client.post("/api/print", json={"copies": 3, "monochrome": True})
    assert resp.status_code == 200
    assert resp.json() == {"job": 42, "copies": 3}

    job = printed[0]
    assert job["url"] == "http://fake-printer:631/ipp/print"
    assert job["copies"] == 3 and job["monochrome"] is True
    assert job["scaling"] == "none"  # 默认真 1:1
    assert job["jpeg"].startswith(b"\xff\xd8")


def test_print_requires_all_sides(client):
    client.post("/api/scan/front")
    assert client.post("/api/print", json={}).status_code == 409
    assert not printed


def test_print_surfaces_device_error(client, monkeypatch):
    client.post("/api/scan/front")
    client.post("/api/scan/back")

    async def failing(url, jpeg, **kwargs):
        raise main.ipp.PrintError("打印机当前无法打印：缺纸")

    monkeypatch.setattr(main.ipp, "print_jpeg", failing)
    resp = client.post("/api/print", json={})
    assert resp.status_code == 502
    assert "缺纸" in resp.json()["detail"]


def test_white_basis_uses_sampled_background_when_there_is_one(client):
    """有真实扫描背景时白点必须用采样色，不能从整页猜分位数。

    双面版面里两张卡含余量占整页约 27.5%，只要原件比背景亮，90 分位就落进卡面
    而不是背景——白卡放白盖板（本项目的招牌场景）会只从 224 抬到 227，省墨在
    它最该起作用的地方失效。
    """
    assert main._white_basis(
        {"detected": True, "coverage": 0.30, "bg": (224, 222, 218)}
    ) == (224, 222, 218)
    # 识别失败时 bg 是全图中位数，同样是好值
    assert main._white_basis(
        {"detected": False, "coverage": 1.0, "bg": (224, 222, 218)}
    ) == (224, 222, 218)
    # 原件铺满玻璃板：采样环带落在边缘暗带上，值不可用 → 交给分位数兜底
    assert main._white_basis(
        {"detected": True, "coverage": 0.99, "bg": (116, 116, 116)}
    ) is None


def test_white_ground_lightens_page(client):
    client.post("/api/scan/front")
    client.post("/api/scan/back")

    import cv2
    import numpy as np

    def corner(white: bool) -> int:
        data = client.get(f"/api/composite?white={str(white).lower()}").content
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        return int(img[5, 5].mean())

    assert corner(False) < 250
    assert corner(True) > 250


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True}


def test_invalid_side_rejected(client):
    assert client.post("/api/scan/top").status_code == 404


def test_image_404_before_scan(client):
    assert client.get("/api/image/front").status_code == 404
    assert client.get("/api/preview/front").status_code == 404


def test_scan_error_surfaces_as_502(client, monkeypatch):
    from app import escl

    async def failing_scan(base_url: str, dpi: int) -> bytes:
        raise escl.ScanError("扫描仪当前状态为 Processing，请稍后再试")

    monkeypatch.setattr(main.escl, "scan_jpeg", failing_scan)
    resp = client.post("/api/scan/front")
    assert resp.status_code == 502
    assert "Processing" in resp.json()["detail"]


def test_scan_requires_device(client):
    main._device = None
    resp = client.post("/api/scan/front")
    assert resp.status_code == 409
    assert "选择" in resp.json()["detail"]


def test_single_mode_allows_originals_larger_than_a5(client, monkeypatch):
    # 双面模式的 A5 上限会拒掉大原件（回退整幅原图 detected=False），
    # 单页模式放开上限后同一张图应当能被找到边
    def a4_sheet_jpeg() -> bytes:
        img = np.full((3508, 2550, 3), 90, dtype=np.uint8)
        box = cv2.boxPoints(((1275, 1754), (2400, 3300), 0)).astype(np.int32)
        cv2.fillPoly(img, [box], (240, 240, 240))
        ok, buf = cv2.imencode(".jpg", img)
        assert ok
        return buf.tobytes()

    async def fake_scan(base_url: str, dpi: int) -> bytes:
        return a4_sheet_jpeg()

    monkeypatch.setattr(main.escl, "scan_jpeg", fake_scan)

    assert client.post("/api/scan/front").json()["front"]["detected"] is False

    client.post("/api/mode", json={"mode": "single"})
    assert client.post("/api/scan/single").json()["single"]["detected"] is True


def test_get_device_none(client):
    main._device = None
    assert client.get("/api/device").json() == {
        "device": None,
        "available": False,
        "can_print": False,
    }


def test_device_reports_print_capability(client):
    assert client.get("/api/device").json()["can_print"] is True


def test_ipp_url_derived_from_scanner(client, monkeypatch):
    # 扫描仪走 8080，打印机走同一主机的 631；IPP_URL 显式覆盖优先
    assert main._ipp_url() == "http://fake-printer:631/ipp/print"
    monkeypatch.setattr(main.config, "IPP_URL", "http://other:631/ipp/print")
    assert main._ipp_url() == "http://other:631/ipp/print"


def test_set_device_and_get(client):
    resp = client.post(
        "/api/device",
        json={"name": "HP DeskJet 5135", "url": "http://scanner.local:8080",
              "model": "HP DeskJet 5100 series", "location": "书房"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True
    assert body["device"]["name"] == "HP DeskJet 5135"

    info = client.get("/api/device").json()
    assert info["device"]["url"] == "http://scanner.local:8080"


def test_set_device_rejects_non_http(client):
    resp = client.post("/api/device", json={"name": "x", "url": "ftp://nope"})
    assert resp.status_code == 422


def test_discover_devices(client, monkeypatch):
    async def fake_discover(timeout: float = 3.0):
        return [{"name": "HP DeskJet 5135", "url": "http://10.0.0.5:8080",
                 "model": "HP DeskJet 5100 series", "location": "书房"}]

    monkeypatch.setattr(main.devices, "discover", fake_discover)
    devices = client.get("/api/devices/discover").json()["devices"]
    assert len(devices) == 1
    assert devices[0]["location"] == "书房"


def test_static_joy_tokens_css(client):
    resp = client.get("/static/styles/joy/tokens.css")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/css")
    assert "--joy-bg:" in resp.text
