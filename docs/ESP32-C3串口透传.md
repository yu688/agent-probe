# ESP32-C3 USB CDC 与 UART1 透传

本次移植参考 `D:\Work_Space\esp32-off-Line-tools-main\esp32-off-line-tools\main\usb_serial_task.c` 的 C3 分支，使用 ESP-IDF 6.1 自带的 `esp_driver_usb_serial_jtag`，不引入参考工程的自定义 USB 驱动、离线烧录数据流、Wi-Fi、屏幕或 TinyUSB。参考工程的 UART 初始化位于 `#if 0` 中，本项目补全独立的双向 UART 透传。

## 接线和默认参数

| 接口 | 默认连接 |
| --- | --- |
| 原生 USB D− / D+ | GPIO18 / GPIO19 |
| UART1 TX | GPIO4 → 目标 RX |
| UART1 RX | GPIO5 ← 目标 TX |
| GND | 与目标共地 |
| UART 参数 | 921600 baud、8N1，无 RTS/CTS |

使用 3.3 V TTL 电平。仅监听时可以只接 GPIO5 和 GND。板上 USB 插座必须连接 C3 原生 USB；若它连接 CH340/CP210x 等转换芯片，该插座不是本透传固件的 USB 通道。GPIO4/5 与外部 JTAG 引脚复用，本固件使用 UART1。

C3 的 USB Serial/JTAG 是固定功能硬件，提供 CDC 串口与 JTAG；不采用 S2/S3 的 USB OTG TinyUSB 路径。芯片 USB 引脚参见 [Espressif 串口连接文档](https://docs.espressif.com/projects/esp-idf/en/stable/esp32c3/get-started/establish-serial-connection.html)。

## 构建和烧录

在已激活 ESP-IDF 6.1 的 PowerShell 中，从仓库根目录运行：

```powershell
$C3Config = Join-Path $PWD 'build/esp32c3/sdkconfig'
idf.py -C firmware/esp32 -B build/esp32c3 -D "SDKCONFIG=$C3Config" build
# 将 COMx 替换成实际设备端口；关闭占用该端口的串口工具。
idf.py -C firmware/esp32 -B build/esp32c3 -D "SDKCONFIG=$C3Config" -p COMx flash
```

macOS 使用 `bash scripts/build-macos.sh esp32`，产物位于 `build/macos/esp32c3/`。后续 `idf.py` 命令使用相同的 `-B` 和 `-D SDKCONFIG=绝对路径`。不要复用旧 S3 的 build 或 sdkconfig。

修改参数时，在上述 Windows 命令中将 `build` 换成 `menuconfig`，进入 `USB-UART bridge`，设置 TX、RX 和波特率，然后重新编译烧录。默认值已得到本次需求确认。GPIO12～17（Flash）和 GPIO18/19（USB）禁止作为桥接 UART 引脚，RX/TX 也不能相同；其他引脚仍需核对具体核心板接线和启动绑带功能。

`sdkconfig.defaults` 关闭主、次控制台和 bootloader 日志。已有配置不会自动被 defaults 覆盖，复用配置时应核对这些选项。桥接源码对控制台配置做编译期检查。ROM 输出、芯片复位和重新枚举仍可能打断数据流，固件不修改 eFuse。

## 数据行为与上位机边界

- 两个 FreeRTOS 任务分别转发 USB→UART 和 UART→USB；按字节透明转发，支持 `0x00` 和二进制数据，不增加换行或协议头。
- USB 和 UART 驱动各自的 RX/TX 缓冲为 8 KiB，每次最多读取 512 字节。发送未完成时保留当前块并重试。
- 缓冲有限，目标 UART 没有流控。电脑停止读取、USB 断开或发送速度持续超过下游处理能力，均可能导致数据丢失；本版本不提供丢失计数、时间戳或无限离线缓存。重新打开可能先读到此前积压数据，不能把它视为新会话。
- USB CDC 的电脑端波特率设置不联动 UART1；ESP-IDF 的 USB Serial/JTAG 驱动没有提供 CDC line-coding 回调。本版本 UART 参数在固件中固定，不提供 DTR/RTS 到目标引脚映射、自动复位或烧录控制。
- 本次不修改 `host/`。后续上位机应通过 CDC 串口传输层接入，独立于当前 RP2350 WinUSB/libusb 协议；CDC 原始数据不能直接发送给现有 RP2350 协议解析器。不能仅凭 Espressif VID/PID 区分所有使用相同原生 USB 控制器的设备。

## 上板验证

1. 烧录并复位，确认系统出现 C3 原生 USB 串口，关闭 IDF monitor 等端口占用程序。
2. 临时短接 GPIO4 与 GPIO5，在串口工具中关闭本地回显，发送文本和包含 `00 FF 0A 0D` 的二进制数据，核对收到的字节与发送内容完全一致。
3. 移除短接，与另一台 921600 8N1 串口设备交叉连接并共地，分别验证两个方向和同时收发。
4. 用已知字节序列持续收发并比较长度、内容；暂停电脑读取、断开重连，确认积压和丢失行为符合使用要求。不要以回环通过代替吞吐量或长时间可靠性验证。

2026-11-09 已使用本机 ESP-IDF 6.1 完成 ESP32-C3 交叉编译，应用源码启用 `-Wall -Wextra -Werror`。核对生成配置为 C3、GPIO4/5、921600，主次控制台与 bootloader 日志均关闭。产物位于 `build/esp32c3/`，包含应用、bootloader、分区表与 `flash_args`。

尚未执行烧录、USB 枚举、回环或真实目标收发验证；以上上板项目不视为通过。macOS 构建入口已同步至独立 C3 目录，未在 macOS 实机执行。
