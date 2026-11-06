"""Agent 使用的网络客户端；与 GUI 共用服务，不直接打开 USB。"""
import argparse
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[1] / "build/service/token"


class RemoteClient:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    def request(self, method, path, body=None, binary=False):
        headers = dict(self.headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.url + "/v1" + path, method=method, headers=headers,
                          data=json.dumps(body).encode() if body is not None else None)
        try:
            with urlopen(request, timeout=10) as response:
                data = response.read()
        except HTTPError as error:
            try:
                message = json.loads(error.read()).get("error", str(error))
            except (ValueError, AttributeError):
                message = str(error)
            raise RuntimeError(f"HTTP {error.code}: {message}") from error
        return data if binary else json.loads(data)

    def capture(self, rate, samples, output):
        job = self.request("POST", "/captures", {"rate": rate, "samples": samples})
        path = "/captures/" + job["job_id"]
        deadline = time.monotonic() + samples / rate + 15
        completed = False
        try:
            while job["state"] in ("capturing", "downloading"):
                if time.monotonic() > deadline:
                    raise TimeoutError("远程采集超时")
                time.sleep(0.05)
                job = self.request("GET", path)
            completed = job["state"] == "completed"
            if not completed:
                raise RuntimeError(f"采集未成功：{job}")
            metadata = self.request("GET", path + "/metadata")
            data = self.request("GET", path + "/data", binary=True)
            if len(data) != metadata["capture"]["bytes"] or hashlib.sha256(data).hexdigest() != metadata["sha256"]:
                raise ValueError("下载的采集数据长度或 SHA256 不匹配")
            output = Path(output)
            output.write_bytes(data)
            Path(str(output) + ".json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            return job
        finally:
            if not completed and job["state"] in ("capturing", "downloading"):
                try:
                    self.request("POST", path + "/cancel", {})
                except (OSError, RuntimeError):
                    pass

    async def log(self, seconds, output, channel=0):
        import aiohttp
        url = self.url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        with Path(output).open("wb") as raw, Path(str(output) + ".jsonl").open("w", encoding="utf-8") as records:
            async with aiohttp.ClientSession(headers=self.headers) as session:
                async with session.ws_connect(url + f"/v1/events?channel={channel}") as ws:
                    deadline = time.monotonic() + seconds
                    total = 0
                    gaps = 0
                    while time.monotonic() < deadline:
                        try:
                            message = await asyncio.wait_for(ws.receive(), timeout=deadline - time.monotonic())
                        except asyncio.TimeoutError:
                            break
                        if message.type != aiohttp.WSMsgType.TEXT:
                            raise OSError("事件连接已断开")
                        event = json.loads(message.data)
                        if event["type"] == "hello" and not event["snapshot"]["connected"]:
                            raise RuntimeError("设备未连接，请先通过 GUI 或 connect 命令连接")
                        if event["type"] == "uart":
                            data = base64.b64decode(event.pop("data_base64"), validate=True)
                            event["file_offset"] = raw.tell()
                            raw.write(data)
                            total += len(data)
                        elif event["type"] == "gap":
                            gaps += 1
                        if event["type"] in ("hello", "uart", "gap", "device", "error"):
                            records.write(json.dumps(event, ensure_ascii=False) + "\n")
                    return {"bytes": total, "gap_events": gaps, "output": str(output),
                            "metadata": str(output) + ".jsonl"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("list", "info", "status", "disconnect"):
        commands.add_parser(command)
    connect = commands.add_parser("connect")
    connect.add_argument("--device", type=int, default=0)
    capture = commands.add_parser("capture")
    capture.add_argument("--rate", type=int, default=1000000)
    capture.add_argument("--samples", type=int, default=65536)
    capture.add_argument("--output", type=Path, default=Path("capture.bin"))
    log = commands.add_parser("log")
    log.add_argument("--seconds", type=float, default=10)
    log.add_argument("--channel", type=int, choices=(0, 1), default=0)
    log.add_argument("--output", type=Path, default=Path("uart.bin"))
    args = parser.parse_args()
    client = RemoteClient(args.url, args.token_file.read_text(encoding="utf-8").strip())
    if args.command == "capture":
        result = client.capture(args.rate, args.samples, args.output)
    elif args.command == "log":
        if not 0 < args.seconds <= 86400:
            parser.error("seconds 必须大于 0 且不超过 86400")
        result = asyncio.run(client.log(args.seconds, args.output, args.channel))
    elif args.command == "connect":
        result = client.request("POST", "/device/connect", {"device": args.device})
    elif args.command == "disconnect":
        result = client.request("POST", "/device/disconnect", {})
    elif args.command == "list":
        result = client.request("GET", "/devices")
    else:
        snapshot = client.request("GET", "/device")
        result = snapshot[args.command]
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
