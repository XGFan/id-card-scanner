# 打印走 IPP 直打，且发 image/jpeg 而不是我们自己生成的 PDF

这个项目自己合成复印件页 PDF、页面上也挂着「下载 PDF」，所以打印的直觉做法是把那份 PDF 发给打印机——**但这条路是死的：实测 HP DeskJet 5135 的 `document-format-supported` 里根本没有 `application/pdf`**（只有 `application/vnd.hp-PCL`、`image/urf`、`image/pwg-raster`、`application/PCLm`、`image/jpeg`）。我们改为服务端直接向同一台设备的 IPP 端点（`ipp://<host>:631/ipp/print`）提交 `Print-Job`，body 是复印件页画布导出的 300dpi JPEG，附 `print-scaling=none` + `media=iso_a4_210x297mm` 保住 1:1 物理尺寸。这与 ADR 0001 选 eSCL 直连是同一个理由的延伸：同一台设备、纯 HTTP、零驱动依赖，服务端不绑操作系统，任何设备的浏览器都能触发。

## Considered Options

- **浏览器打印（`window.print()` / 让用户自己打 PDF）**：服务端零改动，但打印对话框默认「适应页面」加自带页边距，必然缩放——而 1:1 物理尺寸是这个项目的全部价值，用户每次都得手动设「缩放 100% / 无边距」，设错了没有任何提示。且要求用户设备先配好这台打印机，与「零驱动依赖」的产品形态背离。
- **image/pwg-raster / PCLm**：光栅页头显式携带分辨率和页面尺寸，物理尺寸是确定性的、不依赖固件对 `print-scaling` 的实现，但要自己写光栅编码器与行程压缩。作为退路保留，不作为首选。
- **image/jpeg + `print-scaling=none`（选定）**：复用现成的 `compose_canvas()` 输出，编码器约 120 行，与 `escl.py` 对称。

## Consequences

1:1 的正确性依赖固件对 `print-scaling=none` 的实现——部分 AirPrint 固件会把 JPEG 当照片无脑铺满纸张。**这一条必须打真纸拿尺子量来验证**，不能靠推理。若固件不认，退路有二：降级 `print-scaling=fit`（内容完整但缩到约 94.7%，放弃 1:1），或改发 `image/pwg-raster`。

打印机的可打印区是 204×281.3mm（`media-*-margin-supported`：左/右/上 2.96mm，**底部 12.7mm**），小于 A4。单页模式下贴近整幅 A4 的原件，底部约 13mm 会被物理裁掉；这是喷墨无法出血的固有限制，下载的 PDF 不受影响。
