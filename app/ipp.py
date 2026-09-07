"""IPP (AirPrint) 客户端——纯 HTTP 驱动打印机，无驱动依赖。

协议时序（见 docs/adr/0002-ipp-print-image-jpeg.md）：
POST Get-Printer-Attributes 确认打印机能接活 → POST Print-Job 提交 JPEG。
提交后不跟踪任务状态：纸出没出来用户抬头就看见，轮询的信息价值抵不上
它要引入的后台任务，与「请求内做完」的现有架构也不搭。

打印发的是 image/jpeg 而不是本项目自己生成的 PDF——不是绕远路，是设备的
document-format-supported 里根本没有 application/pdf。1:1 物理尺寸靠
print-scaling=none + JPEG 自带的 300dpi JFIF density 保证。

消息格式（RFC 8011 §4.1）：8 字节头（版本 2 + 操作码/状态码 2 + 请求 id 4），
其后是若干属性组，每组以定界符 tag 开头，0x03 收尾。请求与响应的属性组编码
完全一致，所以 parse_message 同时用来解析两者（单测靠这点做往返验证）。
"""

from __future__ import annotations

import struct
from urllib.parse import urlsplit

import httpx

IPP_PORT = 631
IPP_PATH = "/ipp/print"
MEDIA_A4 = "iso_a4_210x297mm"

# 打印时画布四边吃不到的宽度（真机实测，见 ADR 0002）：打印机把画布 1:1 居中摆进
# 比 A4 小的可打区，上下各裁 8mm、左右各约 4mm。取最坏的 8mm。这是设备属性，
# 所以住在这里而不是 pdfgen——它只用来提示，绝不参与版面计算。
PRINT_SAFE_MM = 8.0

_VERSION = b"\x02\x00"
OP_PRINT_JOB = 0x0002
OP_GET_PRINTER_ATTRIBUTES = 0x000B

# 定界符 tag
_TAG_OPERATION_ATTRS = 0x01
_TAG_JOB_ATTRS = 0x02
_TAG_END = 0x03
_DELIMITERS = (0x01, 0x02, 0x03, 0x04, 0x05)

# 值 tag
_TAG_INTEGER = 0x21
_TAG_BOOLEAN = 0x22
_TAG_ENUM = 0x23
_TAG_TEXT = 0x41
_TAG_NAME = 0x42
_TAG_KEYWORD = 0x44
_TAG_URI = 0x45
_TAG_CHARSET = 0x47
_TAG_LANGUAGE = 0x48
_TAG_MIME = 0x49

_SUCCESS_MAX = 0x00FF  # 0x0000-0x00FF 都属 successful-*

_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
# IPP 状态响应只有几 KB。不封顶的话响应大小完全由对端决定，配合 POST /api/device
# 能指定任意地址，一次请求就能让进程吃下几百 MB 而被 OOM 杀掉。
_MAX_RESPONSE = 1 << 20

# 打印机停机原因 → 人话。IPP 允许原因带 -error/-warning/-report 后缀，先剥掉再查。
_STATE_REASONS = {
    "media-empty": "缺纸",
    "media-needed": "缺纸",
    "media-jam": "卡纸",
    "cover-open": "盖子没关",
    "door-open": "盖子没关",
    "input-tray-missing": "纸盒没装好",
    "marker-supply-empty": "墨盒用尽",
    "output-tray-missing": "出纸盒没装好",
    "output-area-full": "出纸区已满",
    "offline": "打印机离线",
    "shutdown": "打印机已关机",
    "paused": "打印机已暂停",
    "spool-area-full": "打印机队列已满",
}

_STATUS_MESSAGES = {
    0x0400: "打印机拒绝了请求（格式错误）",
    0x0405: "打印机不支持该操作",
    0x040A: "打印机不接受该图像格式",
    0x040B: "打印机不支持请求的打印属性",
    0x0501: "打印机内部错误",
    0x0503: "打印机服务不可用",
    0x0507: "打印机正忙，请稍后再试",
}


class PrintError(Exception):
    """打印失败，message 面向用户展示。"""


def derive_url(scan_url: str) -> str:
    """由扫描仪地址推导同一台一体机的 IPP 端点（eSCL 走 8080，IPP 走 631）。

    资源路径按主流设备硬编码为 /ipp/print，与 devices.py 把 eSCL 根路径
    假定为 /eSCL 是同一个取舍。

    hostname 会剥掉 IPv6 字面量的方括号，直接拼回去会得到 http://::1:631/...
    这种畸形地址，后续解析 port 时抛 ValueError——而设备是先落盘再探测的，
    于是一个请求就能让服务重启后依然 500。含冒号即补回方括号。
    """
    host = urlsplit(scan_url).hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{IPP_PORT}{IPP_PATH}"


def _printer_uri(url: str) -> str:
    """HTTP 端点 → printer-uri 属性值（ipp:// 方案，默认端口省略以匹配设备自报值）。"""
    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if ":" in netloc:
        netloc = f"[{netloc}]"
    if parts.port and parts.port != IPP_PORT:
        netloc = f"{netloc}:{parts.port}"
    return f"ipp://{netloc}{parts.path or IPP_PATH}"


def _attr(tag: int, name: str, value: bytes) -> bytes:
    raw = name.encode()
    return bytes([tag]) + struct.pack(">H", len(raw)) + raw + struct.pack(">H", len(value)) + value


def _text_attr(tag: int, name: str, value: str) -> bytes:
    return _attr(tag, name, value.encode())


def _int_attr(name: str, value: int) -> bytes:
    return _attr(_TAG_INTEGER, name, struct.pack(">i", value))


def _header(operation: int, request_id: int) -> bytes:
    return _VERSION + struct.pack(">H", operation) + struct.pack(">I", request_id)


def _operation_group(url: str, user: str) -> bytes:
    # 顺序遵循 RFC 8011：charset 与 language 必须排在最前
    return (
        bytes([_TAG_OPERATION_ATTRS])
        + _text_attr(_TAG_CHARSET, "attributes-charset", "utf-8")
        + _text_attr(_TAG_LANGUAGE, "attributes-natural-language", "zh-cn")
        + _text_attr(_TAG_URI, "printer-uri", _printer_uri(url))
        + _text_attr(_TAG_NAME, "requesting-user-name", user)
    )


def build_get_printer_attributes(url: str, user: str = "card-scan", request_id: int = 1) -> bytes:
    return (
        _header(OP_GET_PRINTER_ATTRIBUTES, request_id)
        + _operation_group(url, user)
        + bytes([_TAG_END])
    )


def build_print_job(
    url: str,
    *,
    job_name: str = "复印件",
    copies: int = 1,
    monochrome: bool = False,
    scaling: str = "none",
    user: str = "card-scan",
    request_id: int = 1,
) -> bytes:
    """Print-Job 请求头（不含图像数据，调用方拼在末尾）。

    scaling 直接映射 IPP 的 print-scaling：none 是真 1:1（超出可打区的部分被
    打印机裁掉），fit 让打印机把整页缩进可打区（内容完整但放弃 1:1）。
    """
    if not 1 <= copies <= 99:
        raise PrintError("份数需要在 1–99 之间")
    if scaling not in ("none", "fit"):
        raise PrintError(f"不支持的缩放方式：{scaling}")
    return (
        _header(OP_PRINT_JOB, request_id)
        + _operation_group(url, user)
        + _text_attr(_TAG_NAME, "job-name", job_name)
        + _text_attr(_TAG_MIME, "document-format", "image/jpeg")
        + bytes([_TAG_JOB_ATTRS])
        + _int_attr("copies", copies)
        + _text_attr(_TAG_KEYWORD, "media", MEDIA_A4)
        + _text_attr(_TAG_KEYWORD, "print-scaling", scaling)
        + _text_attr(
            _TAG_KEYWORD, "print-color-mode", "monochrome" if monochrome else "color"
        )
        + bytes([_TAG_END])
    )


def parse_message(data: bytes) -> tuple[int, dict[str, list]]:
    """解析 IPP 消息，返回（状态码/操作码，属性名 → 值列表）。

    请求和响应的属性组编码相同，故两者共用此函数。名称长度为 0 表示该值
    属于上一个属性（多值属性），集合类型（media-col 等）本项目用不到，
    按原始文本收下即可，不做结构化。
    """
    if len(data) < 8:
        raise PrintError("打印机返回的响应不完整")
    code = struct.unpack(">H", data[2:4])[0]
    attrs: dict[str, list] = {}
    name = None
    i = 8
    while i < len(data):
        tag = data[i]
        if tag in _DELIMITERS:
            i += 1
            if tag == _TAG_END:
                break
            continue
        i += 1
        if i + 2 > len(data):
            break
        name_len = struct.unpack(">H", data[i : i + 2])[0]
        i += 2
        if name_len:
            name = data[i : i + name_len].decode("utf-8", "replace")
        i += name_len
        if i + 2 > len(data):
            break
        value_len = struct.unpack(">H", data[i : i + 2])[0]
        i += 2
        raw = data[i : i + value_len]
        i += value_len
        if name is None:
            continue
        # 按 raw 的**实际**长度判断，不是声明的 value_len：响应在末尾被截断时
        # 切片会短于声明值，照声明解码会抛 struct.error / IndexError
        if tag in (_TAG_INTEGER, _TAG_ENUM) and len(raw) == 4:
            value = struct.unpack(">i", raw)[0]
        elif tag == _TAG_BOOLEAN and len(raw) == 1:
            value = bool(raw[0])
        else:
            value = raw.decode("utf-8", "replace")
        attrs.setdefault(name, []).append(value)
    return code, attrs


def ensure_ok(code: int, attrs: dict[str, list]) -> None:
    if code <= _SUCCESS_MAX:
        return
    detail = attrs.get("status-message") or []
    message = _STATUS_MESSAGES.get(code, f"打印机拒绝了请求（IPP 状态 0x{code:04x}）")
    raise PrintError(f"{message}{('：' + detail[0]) if detail else ''}")


def ensure_ready(attrs: dict[str, list]) -> None:
    """提交前的状态检查，对齐 escl._scan 开头的 ScannerStatus 检查。

    只在打印机真的停机（printer-state=stopped）或明确不收任务时拦截；
    墨量偏低之类的 -warning/-report 原因不拦，否则快没墨时就再也打不了了。
    """
    accepting = attrs.get("printer-is-accepting-jobs")
    state = (attrs.get("printer-state") or [3])[0]
    reasons = [r for r in attrs.get("printer-state-reasons", []) if r and r != "none"]
    if state != 5 and (accepting is None or accepting[0]):
        return
    hints = []
    for reason in reasons:
        base = reason.rsplit("-", 1)[0] if reason.endswith(
            ("-error", "-warning", "-report")
        ) else reason
        text = _STATE_REASONS.get(base)
        if text and text not in hints:
            hints.append(text)
    raise PrintError("打印机当前无法打印：" + ("、".join(hints) if hints else "已停止"))


async def get_printer_attributes(url: str) -> dict[str, list]:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await _post(client, url, build_get_printer_attributes(url))
    code, attrs = parse_message(resp)
    ensure_ok(code, attrs)
    return attrs


async def is_available(url: str) -> bool:
    """快速探测：能取回打印机属性即视为可打印。

    探测**绝不能抛**：它挂在 /api/device 上，一台行为异常的设备不该让页面打不开。
    """
    try:
        await get_printer_attributes(url)
        return True
    except (PrintError, httpx.HTTPError, ValueError, IndexError, struct.error):
        return False


async def print_jpeg(
    url: str,
    jpeg: bytes,
    *,
    job_name: str = "复印件",
    copies: int = 1,
    monochrome: bool = False,
    scaling: str = "none",
) -> int | None:
    """提交一份 JPEG 打印任务，返回 job-id（设备未回则为 None）。"""
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        try:
            status = await _post(client, url, build_get_printer_attributes(url))
            code, attrs = parse_message(status)
            ensure_ok(code, attrs)
            ensure_ready(attrs)

            request = build_print_job(
                url,
                job_name=job_name,
                copies=copies,
                monochrome=monochrome,
                scaling=scaling,
                request_id=2,
            )
            resp = await _post(client, url, request + jpeg)
        except httpx.HTTPError as exc:
            raise PrintError(f"与打印机通信失败（{url}）：{exc}") from exc
    code, attrs = parse_message(resp)
    ensure_ok(code, attrs)
    job_id = attrs.get("job-id")
    return job_id[0] if job_id else None


async def _post(client: httpx.AsyncClient, url: str, body: bytes) -> bytes:
    async with client.stream(
        "POST", url, content=body, headers={"Content-Type": "application/ipp"}
    ) as resp:
        if resp.status_code != 200:
            raise PrintError(f"打印机拒绝了请求（HTTP {resp.status_code}）")
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > _MAX_RESPONSE:
                raise PrintError("打印机返回的响应过大，已中断")
            chunks.append(chunk)
    return b"".join(chunks)
