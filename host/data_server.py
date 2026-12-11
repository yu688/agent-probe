"""通过 TCP JSON Lines 共享上位机缓存，网络线程仅访问缓存。"""
import base64
import json
import socketserver
import threading
import uuid


class SharedData:
    def __init__(self):
        self.lock = threading.Lock()
        self.device = self.status = self.capture = None
        self.session_id = None
        self.capture_token = None
        self.logs = [bytearray(), bytearray()]
        self.ends = [0, 0]

    def set_device(self, device):
        with self.lock:
            if device is not None and self.device is None:
                self.session_id = uuid.uuid4().hex
                self.logs = [bytearray(), bytearray()]
                self.ends = [0, 0]
            self.device = device
            if device is None:
                self.status = None

    def set_status(self, status):
        with self.lock:
            self.status = status

    def set_capture(self, result):
        with self.lock:
            self.capture = result
            self.capture_token = uuid.uuid4().hex

    def append_log(self, channel, data):
        if channel not in (0, 1):
            raise ValueError("串口事件通道无效")
        with self.lock:
            self.logs[channel].extend(data)
            self.ends[channel] += len(data)
            del self.logs[channel][:-65536]

    @staticmethod
    def integer(request, name, default, minimum, maximum):
        value = request.get(name, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{name} 超出允许范围")
        return value

    def query(self, request):
        if not isinstance(request, dict):
            raise ValueError("请求必须为 JSON 对象")
        with self.lock:
            op = request.get("op")
            if op == "info":
                return {"connected": self.device is not None, "session_id": self.session_id,
                        "device": self.device, "status": self.status}
            if op == "logs":
                if request.get("session_id", self.session_id) != self.session_id:
                    raise ValueError("USB 会话已更新，请重新读取日志起点")
                channel = self.integer(request, "channel", 0, 0, 1)
                count = self.integer(request, "count", 4096, 1, 4096)
                end = self.ends[channel]
                first = end - len(self.logs[channel])
                offset = self.integer(request, "offset", first, 0, end)
                start = max(offset, first)
                data = bytes(self.logs[channel][start - first:start - first + count])
                return {"session_id": self.session_id, "channel": channel, "offset": start,
                        "next_offset": start + len(data), "dropped": start - offset,
                        "data_base64": base64.b64encode(data).decode("ascii")}
            if op == "capture":
                if self.capture is None:
                    return None
                expected = request.get("capture_token")
                metadata = self.capture.metadata()
                if expected is not None and expected != self.capture_token:
                    raise ValueError("采集结果已更新，请重新读取元数据")
                offset = self.integer(request, "offset", 0, 0, len(self.capture.data))
                if offset and expected is None:
                    raise ValueError("分块续读必须提供 capture_token")
                count = self.integer(request, "count", 4096, 0, 4096)
                data = self.capture.data[offset:offset + count]
                return {"metadata": metadata, "capture_token": self.capture_token,
                        "offset": offset, "next_offset": offset + len(data),
                        "data_base64": base64.b64encode(data).decode("ascii")}
            raise ValueError("支持的 op 为 info、logs、capture")


class _Handler(socketserver.StreamRequestHandler):
    timeout = 2

    def handle(self):
        while not self.server.stopping.is_set():
            try:
                line = self.rfile.readline(4097)
                if not line or self.server.stopping.is_set():
                    return
                if len(line) > 4096 or not line.endswith(b"\n"):
                    return
                try:
                    result = self.server.shared.query(json.loads(line))
                    response = {"ok": True, "result": result}
                except (ValueError, UnicodeError) as error:
                    response = {"ok": False, "error": str(error)}
                payload = json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n"
                self.wfile.write(payload)
                self.wfile.flush()
            except OSError:
                return


class DataServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, shared, host="127.0.0.1", port=8765):
        self.shared = shared
        self.stopping = threading.Event()
        self.slots = threading.BoundedSemaphore(8)
        super().__init__((host, port), _Handler)
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def process_request(self, request, client_address):
        if self.slots.acquire(blocking=False):
            try:
                super().process_request(request, client_address)
            except Exception:
                self.slots.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def close(self):
        self.stopping.set()
        self.shutdown()
        self.server_close()
        self.thread.join()
