"""Agent Probe 本机 HTTP / WebSocket 服务，可无界面运行。"""
import argparse
import asyncio
import hmac
import os
from pathlib import Path
import secrets
import threading

from aiohttp import web

if __package__:
    from .device_service import DeviceService, ServiceError
else:
    from device_service import DeviceService, ServiceError

DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[1] / "build/service/token"


def load_token(path=DEFAULT_TOKEN_FILE):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        token = path.read_text(encoding="utf-8").strip()
    else:
        token = secrets.token_urlsafe(32)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(token + "\n")
    if len(token) < 32:
        raise ValueError(f"令牌文件内容无效：{path}")
    return token


def integer(data, key, default=None, minimum=0, maximum=2**31-1):
    value = data.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} 必须是 {minimum}～{maximum} 范围的整数")
    return value


def create_app(service, token):
    sockets = set()

    @web.middleware
    async def guard(request, handler):
        expected = f"Bearer {token}".encode()
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), expected):
            return web.json_response({"error": "需要 Authorization: Bearer <token>"}, status=401)
        try:
            return await handler(request)
        except ServiceError as error:
            return web.json_response({"error": str(error)}, status=error.status)
        except (ValueError, TypeError, KeyError) as error:
            return web.json_response({"error": str(error)}, status=400)
        except (OSError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=503)

    app = web.Application(middlewares=[guard], client_max_size=8192)

    async def call(action, argument=None):
        return await asyncio.wrap_future(service.submit(action, argument))

    async def body(request, allowed):
        data = await request.json()
        if not isinstance(data, dict) or set(data) - set(allowed):
            raise ValueError(f"JSON 对象仅允许字段：{', '.join(allowed)}")
        return data

    async def health(request):
        return web.json_response(dict(api_version=1, service_id=service.bus.service_id,
                                      cache_size=service.cache_size))

    async def devices(request):
        return web.json_response(await call("scan"))

    async def snapshot(request):
        return web.json_response(await call("snapshot"))

    async def connect(request):
        data = await body(request, ["device"])
        index = integer(data, "device", 0)
        paths = await call("scan")
        if index >= len(paths):
            raise ServiceError("未找到指定设备", 404)
        return web.json_response(await call("connect", paths[index]))

    async def disconnect(request):
        await body(request, [])
        return web.json_response(await call("disconnect"))

    async def configure(request):
        data = await body(request, ["channel", "enabled", "baud"])
        channel = integer(data, "channel", 0, maximum=1)
        baud = integer(data, "baud", 100000, minimum=1200, maximum=1000000)
        enabled = data.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("enabled 必须是布尔值")
        return web.json_response(await call("configure", (channel, enabled, baud)))

    async def captures(request):
        return web.json_response(await call("jobs"))

    async def start_capture(request):
        data = await body(request, ["rate", "samples"])
        rate = integer(data, "rate", 1000000, minimum=2000, maximum=25000000)
        count = integer(data, "samples", 65536, minimum=8, maximum=262144)
        if count % 8:
            raise ValueError("samples 必须是 8 的倍数")
        job = await call("capture", (rate, count))
        return web.json_response(job, status=202)

    async def job(request):
        return web.json_response(await call("job", request.match_info["job_id"]))

    async def cancel(request):
        await body(request, [])
        return web.json_response(await call("cancel_capture", request.match_info["job_id"]))

    async def download(request):
        result = await call("result", request.match_info["job_id"])
        metadata = result.metadata()
        metadata.update(job_id=request.match_info["job_id"], service_id=service.bus.service_id)
        if request.match_info["format"] == "metadata":
            return web.json_response(metadata)
        return web.Response(body=result.data, content_type="application/octet-stream",
                            headers={"Content-Disposition": 'attachment; filename="capture.bin"',
                                     "X-Content-SHA256": metadata["sha256"]})

    async def events(request):
        if len(sockets) >= 16:
            raise ServiceError("订阅连接已达上限", 503)
        after = request.query.get("after")
        if after is not None:
            after = int(after)
            if after < 0:
                raise ValueError("after 不能小于 0")
        channel = request.query.get("channel")
        if channel not in (None, "0", "1"):
            raise ValueError("channel 必须是 0 或 1")
        subscriber = service.bus.subscribe(after, request.query.get("service_id"))
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8192)
        sockets.add(ws)
        tasks = []
        try:
            await ws.prepare(request)
            await ws.send_json(dict(type="hello", api_version=1, service_id=service.bus.service_id,
                                    last_event_id=subscriber.initial_event_id,
                                    snapshot=await call("snapshot")))

            async def send():
                while not ws.closed:
                    event = subscriber.pop()
                    if event is None:
                        await asyncio.sleep(0.01)
                        continue
                    if event["type"] == "uart" and channel is not None and event["channel"] != int(channel):
                        continue
                    await asyncio.wait_for(ws.send_json(event), timeout=3)

            async def receive():
                async for _ in ws:
                    pass  # 此连接只推送事件，控制操作统一走 HTTP。

            tasks = [asyncio.create_task(send()), asyncio.create_task(receive())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            service.bus.unsubscribe(subscriber)
            sockets.discard(ws)
            await ws.close()
        return ws

    app.add_routes([
        web.get("/v1/health", health), web.get("/v1/devices", devices),
        web.get("/v1/device", snapshot), web.post("/v1/device/connect", connect),
        web.post("/v1/device/disconnect", disconnect), web.post("/v1/uart/config", configure),
        web.get("/v1/captures", captures), web.post("/v1/captures", start_capture),
        web.get("/v1/captures/{job_id}", job), web.post("/v1/captures/{job_id}/cancel", cancel),
        web.get("/v1/captures/{job_id}/{format:metadata|data}", download),
        web.get("/v1/events", events),
    ])

    async def shutdown(app):
        await asyncio.gather(*(ws.close(code=1001, message=b"service stopped") for ws in list(sockets)))

    app.on_shutdown.append(shutdown)
    return app


class ServerThread:
    """供 GUI 嵌入的网络线程；所有 USB 操作仍由 DeviceService 执行。"""
    def __init__(self, service, token, port=8765):
        self.service, self.token, self.port = service, token, port
        self.ready = threading.Event()
        self.loop = None
        self.error = None
        self.thread = threading.Thread(target=self._run, name="probe-http", daemon=True)

    def start(self):
        self.thread.start()
        if not self.ready.wait(10):
            raise RuntimeError("网络服务启动超时")
        if self.error is not None:
            raise self.error
        return self

    def _run(self):
        async def serve():
            runner = web.AppRunner(create_app(self.service, self.token), access_log=None, shutdown_timeout=3)
            try:
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", self.port)
                await site.start()
                self.port = runner.addresses[0][1]
                self.finished = asyncio.Event()
                self.ready.set()
                await self.finished.wait()
            finally:
                await runner.cleanup()
        try:
            with asyncio.Runner() as runner:
                self.loop = runner.get_loop()
                runner.run(serve())
        except Exception as error:
            self.error = error
        finally:
            self.ready.set()

    def close(self):
        if self.loop is not None and self.thread.is_alive() and hasattr(self, "finished"):
            self.loop.call_soon_threadsafe(self.finished.set)
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            raise RuntimeError("网络服务未能及时关闭")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    parser.add_argument("--connect", type=int, help="启动时连接设备序号；省略则通过 API 连接")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port 需为 1～65535")
    service = DeviceService().start()
    try:
        if args.connect is not None:
            paths = service.submit("scan").result(timeout=5)
            if not 0 <= args.connect < len(paths):
                raise ValueError("未找到指定设备")
            service.submit("connect", paths[args.connect]).result(timeout=10)
        print(f"Agent API：http://127.0.0.1:{args.port}/v1\n令牌文件：{args.token_file}", flush=True)
        web.run_app(create_app(service, load_token(args.token_file)), host="127.0.0.1", port=args.port,
                    access_log=None, shutdown_timeout=3)
    finally:
        service.close()


if __name__ == "__main__":
    main()
