import os

# 显式覆盖用；正常流程走设备发现 + settings 持久化（见 devices.py / settings.py）
PRINTER_URL = os.environ.get("PRINTER_URL", "")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5135"))
SCAN_DPI = 300

# 打印：同一台一体机的 IPP 端点，留空则由扫描仪地址推导（见 app/ipp.py）
IPP_URL = os.environ.get("IPP_URL", "")
