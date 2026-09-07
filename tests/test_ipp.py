import struct

import pytest

from app import ipp


def test_derive_url_from_scanner_address():
    # eSCL 在 8080，IPP 在同一主机的 631
    assert ipp.derive_url("http://192.168.1.100:8080") == "http://192.168.1.100:631/ipp/print"
    assert ipp.derive_url("http://printer.local:8080/eSCL") == "http://printer.local:631/ipp/print"


def test_printer_uri_drops_default_port():
    # 设备自报的 printer-uri 不带 :631，属性值要与之一致
    assert ipp._printer_uri("http://10.0.0.5:631/ipp/print") == "ipp://10.0.0.5/ipp/print"
    assert ipp._printer_uri("http://10.0.0.5:6310/ipp/print") == "ipp://10.0.0.5:6310/ipp/print"


def test_print_job_encodes_expected_attributes():
    # 请求与响应的属性组编码相同，可以直接拿 parse_message 做往返验证
    request = ipp.build_print_job(
        "http://10.0.0.5:631/ipp/print", copies=3, monochrome=True, scaling="fit"
    )
    operation, attrs = ipp.parse_message(request)

    assert operation == ipp.OP_PRINT_JOB
    assert request[:2] == b"\x02\x00"
    assert attrs["attributes-charset"] == ["utf-8"]
    assert attrs["printer-uri"] == ["ipp://10.0.0.5/ipp/print"]
    assert attrs["document-format"] == ["image/jpeg"]
    assert attrs["copies"] == [3]
    assert attrs["media"] == [ipp.MEDIA_A4]
    assert attrs["print-scaling"] == ["fit"]
    assert attrs["print-color-mode"] == ["monochrome"]


def test_print_job_defaults_to_true_one_to_one_and_color():
    _, attrs = ipp.parse_message(ipp.build_print_job("http://10.0.0.5:631/ipp/print"))
    assert attrs["print-scaling"] == ["none"]
    assert attrs["print-color-mode"] == ["color"]
    assert attrs["copies"] == [1]


def test_print_job_document_data_follows_end_tag():
    request = ipp.build_print_job("http://10.0.0.5:631/ipp/print")
    assert request.endswith(bytes([0x03]))
    # 解析在 end tag 处停下，附在后面的图像数据不会被当成属性
    _, attrs = ipp.parse_message(request + b"\xff\xd8\xff\xe0garbage")
    assert "job-id" not in attrs


@pytest.mark.parametrize("copies", [0, 100])
def test_print_job_rejects_out_of_range_copies(copies):
    with pytest.raises(ipp.PrintError):
        ipp.build_print_job("http://10.0.0.5:631/ipp/print", copies=copies)


def _response(code: int, body: bytes = b"") -> bytes:
    return b"\x02\x00" + struct.pack(">H", code) + struct.pack(">I", 1) + b"\x01" + body + b"\x03"


def _attr(tag: int, name: str, value: bytes) -> bytes:
    raw = name.encode()
    return bytes([tag]) + struct.pack(">H", len(raw)) + raw + struct.pack(">H", len(value)) + value


def test_parse_multi_value_attribute():
    # 多值属性靠「名称长度为 0」续接，printer-state-reasons 常是多值
    body = _attr(0x44, "printer-state-reasons", b"media-empty") + _attr(0x44, "", b"cover-open")
    _, attrs = ipp.parse_message(_response(0x0000, body))
    assert attrs["printer-state-reasons"] == ["media-empty", "cover-open"]


def test_ensure_ok_accepts_successful_range():
    # successful-ok-ignored-or-substituted-attributes 也算成功
    ipp.ensure_ok(0x0000, {})
    ipp.ensure_ok(0x0001, {})


def test_ensure_ok_raises_readable_error():
    with pytest.raises(ipp.PrintError, match="图像格式"):
        ipp.ensure_ok(0x040A, {})


def test_ensure_ready_passes_when_idle():
    ipp.ensure_ready({"printer-state": [3], "printer-is-accepting-jobs": [True]})


def test_ensure_ready_passes_while_printing():
    # processing 只是正在打上一份，任务会排队，不该拦
    ipp.ensure_ready({"printer-state": [4], "printer-is-accepting-jobs": [True]})


def test_ensure_ready_ignores_low_ink_warning():
    # 墨量偏低不能拦，否则快没墨时就再也打不了了
    ipp.ensure_ready(
        {
            "printer-state": [3],
            "printer-is-accepting-jobs": [True],
            "printer-state-reasons": ["marker-supply-low-report"],
        }
    )


def test_ensure_ready_reports_stopped_reason_in_chinese():
    with pytest.raises(ipp.PrintError, match="缺纸"):
        ipp.ensure_ready(
            {
                "printer-state": [5],
                "printer-is-accepting-jobs": [True],
                "printer-state-reasons": ["media-empty-error"],
            }
        )


def test_ensure_ready_rejects_when_not_accepting_jobs():
    with pytest.raises(ipp.PrintError):
        ipp.ensure_ready({"printer-state": [3], "printer-is-accepting-jobs": [False]})
