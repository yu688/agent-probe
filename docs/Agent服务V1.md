# Agent 本机服务 V1

单设备 USB 采集服务。GUI 和 Agent 共用一个 `DeviceService`，所有 USB 操作仅在 `probe-usb` 线程执行。网络层使用 HTTP / WebSocket，默认监听 `127.0.0.1:8765`，API 前缀 `/v1`。无需修改 RP2350 固件。

## 启动

macOS 在仓库根目录执行：

```sh
.venv/bin/python -m pip install -r host/requirements-gui.txt
.venv/bin/python host/probe_gui.py
```

在 GUI 扫描、连接设备后，Agent 即可连接同一服务。界面顶部显示地址和令牌文件位置。关闭 GUI 会停止其内嵌服务并释放 USB。

无界面运行时只安装服务依赖，然后启动：

```sh
.venv/bin/python -m pip install -r host/requirements-service.txt
.venv/bin/python host/probe_server.py --connect 0
```

Windows 使用 `.venv\Scripts\python.exe` 替代 `.venv/bin/python`，USB 仍使用原有 WinUSB。服务依赖中的 macOS USB 包有平台条件，不会安装到 Windows。

GUI 与无界面服务二选一启动；这一版 GUI 内嵌共享服务，尚不支持 GUI 附加到另一个无界面服务进程。不要让原有直连 USB 的 `probe_cli.py` 与服务同时占用同一设备；使用下面的网络客户端。

两个入口均支持 `--port 8765`、`--token-file <路径>`。端口被占用时启动失败，不会自动连接或接管其他进程。无界面服务省略 `--connect` 时先监听，随后可通过 API 连接设备。

令牌默认首次生成于 `build/service/token`，以后复用。该目录已被 Git 忽略；令牌不写入 URL 或日志。macOS 创建文件时权限为 0600。每个 HTTP 请求及 WebSocket 握手均须携带：

```text
Authorization: Bearer <令牌文件内容>
```

当前版本仅绑定 IPv4 回环地址，不接受局域网直接连接。

## Agent 快速使用

保持 GUI 或无界面服务运行，在另一个终端执行：

```sh
.venv/bin/python host/probe_remote.py list
# 如果服务尚未连接设备：
.venv/bin/python host/probe_remote.py connect --device 0
.venv/bin/python host/probe_remote.py info
.venv/bin/python host/probe_remote.py status
.venv/bin/python host/probe_remote.py capture --rate 1000000 --samples 65536 --output build/capture.bin
.venv/bin/python host/probe_remote.py log --seconds 10 --output build/uart.bin
```

网络客户端不直接打开 USB。采集下载会检查长度和 SHA256，并生成 BIN 与追加 `.json` 的元数据；日志保存原始字节与 `.jsonl` 事件记录，报告 `gap_events`。串口字节按原样保存，不进行 UTF-8 解码。可在子命令之前用 `--url http://127.0.0.1:8765` 和 `--token-file <路径>` 指定服务。

Python 工具也可直接导入：

```python
from pathlib import Path
from host.probe_remote import RemoteClient

client = RemoteClient("http://127.0.0.1:8765", Path("build/service/token").read_text().strip())
snapshot = client.request("GET", "/device")
job = client.capture(1_000_000, 65_536, "build/capture.bin")
```

## HTTP 接口

所有控制请求的正文都是 JSON 对象，包括取消、断开时的 `{}`。未知字段或错误类型返回 400；令牌缺失或错误返回 401；任务不存在或被淘汰返回 404；设备未连接、任务冲突或结果未就绪返回 409；命令队列拥塞、USB 故障返回 503。错误正文为 `{"error":"说明"}`。

| 方法 | 路径 | 用途 / 参数 |
| --- | --- | --- |
| GET | `/v1/health` | API 版本、服务实例 ID、缓存容量 |
| GET | `/v1/devices` | 扫描可用设备，返回路径数组 |
| GET | `/v1/device` | 已连接设备、INFO、最近 STATUS、串口流 ID、当前任务 ID |
| POST | `/v1/device/connect` | `{"device":0}`，连接扫描结果中的设备序号 |
| POST | `/v1/device/disconnect` | `{}`，取消当前采集并释放共享 USB |
| POST | `/v1/uart/config` | `{"channel":0,"enabled":true,"baud":100000}` |
| GET | `/v1/captures` | 最近任务列表，最新在前 |
| POST | `/v1/captures` | `{"rate":1000000,"samples":65536}`，成功返回 202 和任务对象 |
| GET | `/v1/captures/{job_id}` | 查询状态、进度、参数及错误 |
| POST | `/v1/captures/{job_id}/cancel` | `{}`，取消当前任务 |
| GET | `/v1/captures/{job_id}/metadata` | 成功结果的参数、引脚、SHA256、任务及服务 ID |
| GET | `/v1/captures/{job_id}/data` | 成功结果的打包二进制，`application/octet-stream` |
| GET / WS | `/v1/events` | 订阅事件，见下一节 |

STATUS 为后台每秒刷新的快照。一个服务只持有一台设备；已连接另一台时返回 409，需显式断开后重连。连接期间持续排空 USB 串口数据；GUI 的“开始/停止接收”只控制自身显示。UART 配置和设备断开是全局操作，会影响所有订阅者。

逻辑任务状态为 `capturing → downloading → completed`，也可能进入 `cancelled` 或 `failed`。任务 ID 是电脑生成的 UUID，与固件 `capture_id` 分开；采集和下载期间新的采集请求返回 409。网络连接断开不会自动取消任务，客户端可重新查询；超时后可显式取消。

缓存保留最近 16 条任务及其成功结果，采用先进先出淘汰，包括失败、取消的任务。成功结果在电脑中独立保存，下一次设备采集不会覆盖它；设备断开后仍可下载。缓存仅在内存中，服务退出或重启后失效，需要长期保存时请及时下载。二进制结果最多 128 KiB，每字节低四位是较早样本，bit0～3 对应 GP16～GP19。下载响应的 `X-Content-SHA256` 与元数据 `sha256` 一致。

控制请求不自动重试。若发起采集时应答丢失，可先查询 `/v1/captures` 和 `/v1/device`，避免重复启动任务。

## WebSocket 事件

握手地址：`ws://127.0.0.1:8765/v1/events`，鉴权使用 HTTP Header，不使用查询参数传递令牌。连接只接收事件，控制操作使用 HTTP。最多 16 个网络订阅者。

首条消息为 `hello`，包含 `api_version`、`service_id`、`last_event_id`、`snapshot`。后续事件类型包括 `uart`、`capture`、`device`、`status`、`error`，均含本服务单调递增的 `event_id` 和 `service_id`。

串口事件示例：

```json
{
  "type": "uart",
  "service_id": "...",
  "event_id": 32,
  "stream_id": "...",
  "channel": 0,
  "byte_offset": 256,
  "data_base64": "YWJj",
  "bytes": 3,
  "sequence": 100,
  "dequeue_us": 123456,
  "timestamp_kind": 1,
  "received": 259,
  "dropped": 0,
  "errors": 0
}
```

`data_base64` 解码后为原始字节；`byte_offset` 是当前设备连接会话、当前通道的主机接收字节偏移。重新连接会生成新的 `stream_id` 并从 0 计数。它不能消除设备端此前发生的丢弃：设备 `dropped/errors`、重连区间必须单独检查。

`sequence` 来自固件，命令应答也占用此序号，不能把它的跳号直接解释为串口日志丢失。`dequeue_us` 仍是设备出队时间，不能解释成每字节精确到达时间。

可通过 `?channel=0` 或 `?channel=1` 过滤 UART 通道；其他控制、状态、任务事件仍会推送。逻辑任务事件只推送任务状态及进度，二进制结果使用 HTTP 下载。

断线后携带已处理的游标重连：

```text
/v1/events?after=32&service_id=<上次的服务实例ID>
```

服务保存最近 1024 条事件。每个订阅者独立队列最多 256 条；可重放的数量受队列容量限制。无法完整补取时先推送 `gap`，`reason` 为 `history_expired`、`service_reset` 或 `slow_consumer`，并尽可能给出 `next_event_id`；慢消费者还带有 `dropped_events`。慢客户端不会阻塞 USB，队列满时淘汰最旧事件；发送持续阻塞会断开连接。

`hello.last_event_id` 是订阅建立时的服务游标，重放事件可能小于它。客户端应在处理每条实际事件后更新游标；不要在尚未处理重放消息时直接用 hello 游标覆盖旧值。`gap` 是控制通知，不保证自身具有事件 ID。

本版只提供有界短期补取，不保证无限日志重放；长期采集请将原始字节与事件元数据落盘。

## 验证

安装依赖后执行：

```sh
AGENT_RP2350_BUILD_DIR=build/macos/rp2350 .venv/bin/python -m unittest discover -s tests -v
```

HTTP/WebSocket 测试需要允许绑定本机临时端口；无 GUI 或网络依赖时，相应可选测试会跳过。实板烟雾测试确认网络发起的 25 MS/s、262144 点采集完整下载、SHA256 匹配、两个订阅者收到完成事件，并与 GUI 显示同一结果。未接已知 UART/逻辑码型源，持续满速串口和波形边沿准确性仍需进一步验证。
