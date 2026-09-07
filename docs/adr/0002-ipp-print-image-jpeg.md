# 打印走 IPP 直打，且发 image/jpeg 而不是我们自己生成的 PDF

这个项目自己合成复印件页 PDF、页面上也挂着「下载 PDF」，所以打印的直觉做法是把那份 PDF 发给打印机——**但这条路是死的：实测 HP DeskJet 5135 的 `document-format-supported` 里根本没有 `application/pdf`**（只有 `application/vnd.hp-PCL`、`image/urf`、`image/pwg-raster`、`application/PCLm`、`image/jpeg`）。我们改为服务端直接向同一台设备的 IPP 端点（`ipp://<host>:631/ipp/print`）提交 `Print-Job`，body 是复印件页画布导出的 300dpi JPEG，附 `print-scaling=none` + `media=iso_a4_210x297mm` 保住 1:1 物理尺寸。这与 ADR 0001 选 eSCL 直连是同一个理由的延伸：同一台设备、纯 HTTP、零驱动依赖，服务端不绑操作系统，任何设备的浏览器都能触发。

## Considered Options

- **浏览器打印（`window.print()` / 让用户自己打 PDF）**：服务端零改动，但打印对话框默认「适应页面」加自带页边距，必然缩放——而 1:1 物理尺寸是这个项目的全部价值，用户每次都得手动设「缩放 100% / 无边距」，设错了没有任何提示。且要求用户设备先配好这台打印机，与「零驱动依赖」的产品形态背离。
- **image/pwg-raster / PCLm**：光栅页头显式携带分辨率和页面尺寸，物理尺寸是确定性的、不依赖固件对 `print-scaling` 的实现，但要自己写光栅编码器与行程压缩。作为退路保留，不作为首选。
- **image/jpeg + `print-scaling=none`（选定）**：复用现成的 `compose_canvas()` 输出，编码器约 120 行，与 `escl.py` 对称。

## Consequences

**已真机验证（2026-09-07，HP DeskJet 5135）**：打 200mm 标尺量得正好 200mm，`print-scaling=none` 是真 1:1，退路（`print-scaling=fit` 降级、或改发 `image/pwg-raster`）都不需要动用。验证方法值得复用——量 54mm 的证件时 5% 缩放只差 2.7mm，会被卷尺与纸张形变吃掉；量 200mm 标尺，5% 就是 10mm，一眼可辨。

打印机的可打印区是 204×281.3mm（`media-*-margin-supported`：左/右/上 2.96mm，**底部 12.7mm**），小于 A4，且不支持无边距（该属性里没有 0 这个值），因此**墨到不了纸的物理边缘**。打印机把 297mm 高的画布 1:1 居中摆进 281.34mm 高的可打区，上下各溢出 7.83mm 被裁——四边尺实测上下各 8mm、左右各约 4mm，与推算一致。**所以画布四边各 8mm 是不保证印出来的安全区**（单页模式贴近整幅 A4 的原件会丢掉这一圈；下载的 PDF 不受影响）。

安全区只作提示，**不写进版面参数**：画布是设备无关的产物，PDF 要能给别的打印机、发给别人，把这台 HP 的可打区烙进 `pdfgen` 的边距是错的。

排查经验：左右白边不等**先查进纸**。实测左裁 5mm / 右裁 3mm 那次，纸在进纸道里相对打印头偏了约 2mm；把纸靠紧导轨后左右即对齐。这类偏移软件补不了——图本来就已铺到画布左右边缘，往任一侧挪只会让另一侧露白，越不过打印机的物理边界。
