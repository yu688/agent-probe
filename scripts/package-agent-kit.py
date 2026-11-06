"""生成供其他 Agent 使用的独立目录和 ZIP；只复制明确允许的源码文件。"""
import hashlib
import json
from pathlib import Path
import shutil
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAME = "agent-probe-agent-kit-v1"
OUTPUT = ROOT / "build/distributions" / NAME

README = """# Agent Probe Agent 工具包 V1

从 [AGENT_START_HERE.md](AGENT_START_HERE.md) 开始，然后按需查阅 [Agent服务V1.md](Agent服务V1.md)。

这个目录可独立复制、解压到其他位置使用，要求 Python 3.11 或更高版本。

| 路径 | 内容 |
| --- | --- |
| `AGENT_START_HERE.md` | 其他 Agent 的安装、连接与调用入口 |
| `Agent服务V1.md` | 完整 HTTP / WebSocket API、鉴权、任务及事件语义 |
| `docs/Agent服务V1.md` | 同一份文档，保留源码目录结构 |
| `host/probe_remote.py` | Agent 网络客户端，优先使用此脚本 |
| `host/requirements-client.txt` | 网络客户端依赖，日志订阅需要 aiohttp |
| `host/probe_server.py` | 可选的无界面服务端 |
| `host/probe_gui.py` | 可选的 GUI 与内嵌服务 |
| `host/requirements-service.txt` / `host/requirements-gui.txt` | 服务端 / GUI 依赖 |
| `host/` 中其余 Python 文件 | 服务运行所需的 USB、协议、采集与波形模块 |
| `tests/` | 协议、服务、客户端和可选 GUI 回归测试 |
| `MANIFEST.json` | 打包文件清单和 SHA256 |

本包不包含令牌、虚拟环境、USB 驱动二进制、固件和采集记录。依赖通过 pip 安装。
连接已运行的服务时，必须用 `--token-file` 指定该服务实际使用的令牌文件；不要依赖工具包内的默认令牌路径。

服务默认只接受本机回环连接。Agent 在容器、远程电脑或受限环境中运行时，需要先确保能访问服务所在电脑的端口；仅复制这个目录不会改变网络可达性。

若需独立启动包内服务，从本目录创建 `.venv`，安装 `host/requirements-service.txt` 后运行 `host/probe_server.py --connect 0`。
这时令牌会生成在本目录的 `build/service/token`。GUI 模式改装 `host/requirements-gui.txt` 并运行 `host/probe_gui.py`。
两种服务入口二选一启动；完整固件编译仍使用原项目。

可选验证：`python -m unittest discover -s tests -v`。完整验证需安装 GUI 依赖并允许绑定本机临时端口。
工具包没有固件构建产物，因此实际 ELF 描述符测试会跳过。
"""

QUICKSTART = """# 其他 Agent 从这里开始

目标：通过已运行的 Agent Probe 服务读取串口和逻辑采集数据，与 GUI 共用 USB。

## 1. 准备客户端

在工具包根目录执行，Python 版本需为 3.11 或更高：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r host/requirements-client.txt
```

Windows 使用 `python` 创建环境，后续将 `.venv/bin/python` 替换为 `.venv\\Scripts\\python.exe`。
只查询设备或下载逻辑数据时客户端使用标准库；串口 WebSocket 订阅需要上述 aiohttp 依赖。

## 2. 获取连接参数

- 服务地址默认为 `http://127.0.0.1:8765`，URL 不附加 `/v1`。
- 令牌文件位置显示在提供服务的 GUI 顶部；原项目默认是其根目录下的 `build/service/token`。
- 以下示例的 `/absolute/path/to/service/token` 必须替换为真实令牌文件绝对路径。
- 参数 `--url`、`--token-file` 必须放在子命令之前。脚本会读取文件，不会在命令行中暴露令牌内容。

```sh
.venv/bin/python host/probe_remote.py --url http://127.0.0.1:8765 --token-file /absolute/path/to/service/token info
.venv/bin/python host/probe_remote.py --url http://127.0.0.1:8765 --token-file /absolute/path/to/service/token status
```

如果设备未连接，先让用户在 GUI 中连接，或执行同参数的 `list` 和 `connect --device 0`。

## 3. 获取数据

保存 10 秒通道 0 串口数据：

```sh
.venv/bin/python host/probe_remote.py --url http://127.0.0.1:8765 --token-file /absolute/path/to/service/token log --seconds 10 --channel 0 --output uart.bin
```

得到 `uart.bin` 原始字节、`uart.bin.jsonl` 元数据。检查输出中的 `gap_events` 及元数据中的设备 `dropped/errors`，判断数据是否有缺口。

采集四路 GP16～GP19，1 MS/s、65536 点：

```sh
.venv/bin/python host/probe_remote.py --url http://127.0.0.1:8765 --token-file /absolute/path/to/service/token capture --rate 1000000 --samples 65536 --output capture.bin
```

得到 `capture.bin` 和 `capture.bin.json`。客户端已检查长度与 SHA256。
每字节先取低四位、再取高四位；每个四位样本的 bit0～3 对应 GP16～GP19。时间间隔使用元数据中的 `actual_rate`。

## 4. Python 工具调用

在工具包根目录运行，或将该目录加入 Python 模块搜索路径：

```python
from pathlib import Path
from host.probe_remote import RemoteClient

token = Path("/absolute/path/to/service/token").read_text().strip()
client = RemoteClient("http://127.0.0.1:8765", token)
snapshot = client.request("GET", "/device")
job = client.capture(1_000_000, 65_536, "capture.bin")
# 异步串口保存：await client.log(10, "uart.bin", channel=0)
```

异步逻辑任务、取消、历史结果下载、WebSocket 游标补取等接口见 [Agent服务V1.md](Agent服务V1.md)。

## 使用约定

- 访问正在提供服务的同一个进程，使用 `probe_remote.py`；`probe_cli.py` 是直接 USB 调试入口，不能与服务同时占用设备。
- 同时最多一个逻辑采集任务，冲突返回 HTTP 409；不要自动重试有副作用的请求。
- 缓存仅保留最近 16 条任务，服务重启后失效，完成后及时保存。
- UART 配置、取消当前任务、断开设备会影响共享会话中的其他使用者。
- 设备时间戳表示出队或 CPU 标记，不能当作每字节或首采样沿的精确时间。
"""


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    files = [*sorted((ROOT / "host").glob("*.py")),
             *sorted((ROOT / "host").glob("requirements*.txt")),
             *sorted((ROOT / "tests").glob("*.py")),
             ROOT / "docs/Agent服务V1.md", ROOT / "THIRD_PARTY_NOTICES.md"]
    allowed = {str(path.relative_to(ROOT)) for path in files}
    allowed.update({"README.md", "AGENT_START_HERE.md", "Agent服务V1.md", "MANIFEST.json"})
    # 拒绝混有运行输出的旧目录，避免误打包令牌，也不删除用户额外放入的文件。
    if OUTPUT.is_symlink():
        raise RuntimeError("输出目录不能是符号链接")
    for path in OUTPUT.rglob("*"):
        if path.is_symlink() or (path.is_file() and str(path.relative_to(OUTPUT)) not in allowed):
            raise RuntimeError(f"输出目录中存在额外文件，请先另行保存：{path}")
    for path in files:
        target = OUTPUT / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    (OUTPUT / "Agent服务V1.md").write_bytes((ROOT / "docs/Agent服务V1.md").read_bytes())
    (OUTPUT / "README.md").write_text(README, encoding="utf-8")
    (OUTPUT / "AGENT_START_HERE.md").write_text(QUICKSTART, encoding="utf-8")
    manifest = {"name": NAME, "api_version": 1, "files": {}}
    for relative in sorted(allowed - {"MANIFEST.json"}):
        path = OUTPUT / relative
        manifest["files"][relative] = {"bytes": path.stat().st_size,
                                       "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    (OUTPUT / "MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    archive = OUTPUT.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
        for relative in sorted(allowed):
            output.write(OUTPUT / relative, arcname=f"{NAME}/{relative}")
    print(f"目录：{OUTPUT}\nZIP：{archive}\n文件数：{len(allowed)}")


if __name__ == "__main__":
    main()
