# Socket 共享协议

电脑端提供 TCP JSON Lines 服务，GUI 中点击“开始共享”后监听 127.0.0.1 与所选端口，默认端口 8765。CLI 的 `share` 子命令提供相同服务并持续接收串口。Socket 客户端可同时读取缓存，硬件操作由持有 USB 的 GUI 或 CLI 完成。

每条请求是 UTF-8 编码的 JSON 对象，以 LF 换行结束，最长 4096 字节。成功应答包含 `ok=true` 和 `result`，失败包含 `ok=false` 和 `error`。支持最多 8 个并发连接，连接空闲 2 秒后关闭，客户端可按需重连。客户端须持续读取到换行，单次 TCP recv 可能只取得部分应答。

| 请求 op | 可选字段 | result |
| --- | --- | --- |
| info | 无 | connected、USB session_id、device、status。设备状态由 USB 持有者更新 |
| logs | channel 默认 0、offset 默认最早缓存位置、count 默认 4096、session_id | 原始字节的 Base64、offset、next_offset、dropped、session_id、channel |
| capture | offset 默认 0、count 默认 4096、capture_token | metadata、data_base64、offset、next_offset、capture_token。尚无结果时为 null |

日志通道为 0 或 1，每路缓存最近 64 KiB，count 范围 1～4096。offset 是本次 USB 会话内的字节偏移。缓存覆盖后，服务从最早仍保留的位置返回，dropped 报告跳过字节数。后续请求使用返回的 next_offset 和 session_id；USB 重连后 session_id 改变，旧会话请求会报错。

采集 count 范围 0～4096，设为 0 可仅读元数据。第一次从 offset=0 获取 capture_token；续读必须带上该 token，以保证多个请求属于同一记录。GUI 完成新采集后旧 token 失效。metadata 的 sample_format 为 u8 或 packed4，valid_mask 和 pins 描述通道，capture 中的 actual_rate 为时间换算依据，sha256 可校验完整原始文件。客户端将 Base64 解码为字节，按 next_offset 续读至 capture.bytes。

该服务默认监听本机回环地址。调用示例在 GUI 开启共享后执行。

```python
import json
import socket

with socket.create_connection(("127.0.0.1", 8765), timeout=2) as connection:
    connection.sendall(b'{"op":"info"}\n')
    with connection.makefile("rb") as stream:
        response = json.loads(stream.readline())
        print(response)
```
