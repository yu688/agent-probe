"""单设备采集核心：唯一 USB 线程、任务缓存和有界事件广播，不依赖 Qt。"""
import base64
from collections import OrderedDict, deque
from concurrent.futures import Future
import copy
import queue
import threading
import time
import uuid

if __package__:
    from .probe_client import Client, decode_uart_event
    from .logic_capture import CaptureSession
    from .usb_transport import USB, list_devices
else:
    from probe_client import Client, decode_uart_event
    from logic_capture import CaptureSession
    from usb_transport import USB, list_devices


class ServiceError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class Subscription:
    def __init__(self, capacity):
        self.events = deque(maxlen=capacity)
        self.lock = threading.Lock()
        self.dropped = 0

    def push(self, event):
        with self.lock:
            if len(self.events) == self.events.maxlen:
                self.dropped += 1
            self.events.append(event)

    def pop(self):
        with self.lock:
            if self.dropped:
                lost, self.dropped = self.dropped, 0
                return {"type": "gap", "reason": "slow_consumer", "dropped_events": lost,
                        "next_event_id": self.events[0]["event_id"] if self.events else None}
            return self.events.popleft() if self.events else None


class EventBus:
    def __init__(self, history=1024, subscriber_capacity=256):
        self.service_id = uuid.uuid4().hex
        self.history = deque(maxlen=history)
        self.capacity = subscriber_capacity
        self.lock = threading.Lock()
        self.sequence = 0
        self.subscribers = set()

    def publish(self, kind, **data):
        with self.lock:
            self.sequence += 1
            event = dict(data, type=kind, event_id=self.sequence, service_id=self.service_id)
            self.history.append(event)
            for subscriber in self.subscribers:
                subscriber.push(event)

    def subscribe(self, after=None, service_id=None):
        subscriber = Subscription(self.capacity)
        with self.lock:
            subscriber.initial_event_id = self.sequence
            # 订阅和历史快照在同一把锁内完成，避免重放与实时事件间的缺口。
            if after is not None:
                reset = service_id != self.service_id or after > self.sequence
                oldest = self.history[0]["event_id"] if self.history else self.sequence + 1
                replay = list(self.history) if reset else [e for e in self.history if e["event_id"] > after]
                missing = reset or after < oldest - 1
                # 历史容量可大于单订阅队列，只重放可容纳部分并明确报告缺口。
                truncated = len(replay) > self.capacity - 1
                replay = replay[-(self.capacity - 1):]
                if missing or truncated:
                    subscriber.push({"type": "gap", "reason": "service_reset" if reset else "history_expired",
                                     "service_id": self.service_id,
                                     "next_event_id": replay[0]["event_id"] if replay else self.sequence + 1})
                for event in replay:
                    subscriber.push(event)
            self.subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber):
        with self.lock:
            self.subscribers.discard(subscriber)


class DeviceService:
    def __init__(self, transport_factory=USB, discover=list_devices, client_factory=Client,
                 cache_size=16, bus=None):
        if cache_size < 1:
            raise ValueError("采集缓存至少需要保留一条任务")
        self.transport_factory, self.discover = transport_factory, discover
        self.client_factory = client_factory
        self.cache_size = cache_size
        self.bus = bus or EventBus()
        self.commands = queue.Queue(maxsize=64)
        self.stop = threading.Event()
        self.lifecycle = threading.Lock()
        self.thread = None
        # 以下设备状态仅允许工作线程访问。
        self.client = None
        self.info = None
        self.status = None
        self.path = None
        self.stream_id = None
        self.offsets = [0, 0]
        self.active = None
        self.jobs = OrderedDict()
        self.results = {}
        self.next_status = 0

    def start(self):
        with self.lifecycle:
            if self.stop.is_set():
                raise ServiceError("采集服务已关闭", 503)
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="probe-usb", daemon=True)
                self.thread.start()
        return self

    def submit(self, action, argument=None):
        future = Future()
        with self.lifecycle:
            if self.thread is None or self.stop.is_set():
                future.set_exception(ServiceError("采集服务未运行", 503))
            else:
                try:
                    self.commands.put_nowait((future, action, argument))
                except queue.Full:
                    future.set_exception(ServiceError("命令队列已满，请稍后重试", 503))
        return future

    def close(self):
        with self.lifecycle:
            self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=12)
            if self.thread.is_alive():
                raise RuntimeError("USB 工作线程未能及时关闭")

    def _snapshot(self):
        return copy.deepcopy(dict(connected=self.client is not None, path=self.path, info=self.info,
                                  status=self.status, stream_id=self.stream_id,
                                  active_job=self.active[0] if self.active else None,
                                  service_id=self.bus.service_id))

    def _require_device(self):
        if self.client is None:
            raise ServiceError("设备未连接")

    def _job(self, job_id):
        if job_id not in self.jobs:
            raise ServiceError("任务不存在或已从缓存淘汰", 404)
        return copy.deepcopy(self.jobs[job_id])

    def _publish_job(self, job_id):
        self.bus.publish("capture", job=self._job(job_id))

    def _collect(self, frame):
        metadata, data = decode_uart_event(frame)
        channel = frame.channel
        if channel not in (0, 1):
            return
        offset = self.offsets[channel]
        self.offsets[channel] += len(data)
        self.bus.publish("uart", stream_id=self.stream_id, byte_offset=offset,
                         data_base64=base64.b64encode(data).decode("ascii"), **metadata)

    def _disconnect(self):
        if self.active:
            job_id, session = self.active
            self.active = None
            try:
                session.cancel()
                self.jobs[job_id].update(state="cancelled", error="设备会话已断开")
            except Exception as error:
                self.jobs[job_id].update(state="failed", error=str(error))
            self._publish_job(job_id)
        if self.client is not None:
            client, self.client = self.client, None
            try:
                client.set_log_stream(False)
            except (OSError, RuntimeError, ValueError):
                pass
            try:
                client.transport.close()
            except OSError:
                pass
        self.info = self.status = self.path = None
        self.bus.publish("device", snapshot=self._snapshot())

    def _command(self, action, argument):
        if action == "scan":
            return self.discover()
        if action == "snapshot":
            return self._snapshot()
        if action == "jobs":
            return [self._job(job_id) for job_id in reversed(self.jobs)]
        if action == "job":
            return self._job(argument)
        if action == "result":
            job = self._job(argument)
            if job["state"] != "completed":
                raise ServiceError("采集结果尚未就绪")
            return self.results[argument]
        if action == "disconnect":
            self._disconnect()
            return self._snapshot()
        if action == "connect":
            if self.client is not None:
                if argument == self.path:
                    return self._snapshot()
                raise ServiceError("已有设备连接，请先断开")
            if argument not in self.discover():
                raise ServiceError("未找到指定 USB 设备", 404)
            self.client = self.client_factory(self.transport_factory(argument), self._collect)
            self.path = argument
            self.stream_id = uuid.uuid4().hex
            self.offsets = [0, 0]
            try:
                self.info = self.client.info()
                # USB 持续排空，GUI 的“停止接收”只停止自身显示，不中断 Agent 订阅。
                self.client.set_log_stream(True)
                self.status = self.client.status()
            except Exception:
                self._disconnect()
                raise
            self.next_status = time.monotonic() + 1
            self.bus.publish("device", snapshot=self._snapshot())
            return self._snapshot()
        self._require_device()
        if action == "refresh":
            self.info, self.status = self.client.info(), self.client.status()
            snapshot = self._snapshot()
            self.bus.publish("device", snapshot=snapshot)
            return snapshot
        if action == "configure":
            channel, enabled, baud = argument
            self.client.configure_uart(channel, enabled, baud)
            self.status = self.client.status()
            self.bus.publish("status", status=self.status)
            return copy.deepcopy(self.status)
        if action == "capture":
            if self.active is not None:
                raise ServiceError("已有逻辑采集任务正在运行或下载")
            session = CaptureSession(self.client, *argument)
            job_id = uuid.uuid4().hex
            while len(self.jobs) >= self.cache_size:
                old, _ = self.jobs.popitem(last=False)
                self.results.pop(old, None)
            self.jobs[job_id] = dict(job_id=job_id, state="capturing", progress=0,
                                     capture=dict(session.current), device=dict(session.device))
            self.active = (job_id, session)
            self._publish_job(job_id)
            return self._job(job_id)
        if action == "cancel_capture":
            job_id = argument
            self._job(job_id)
            if self.active is None or self.active[0] != job_id:
                raise ServiceError("该任务已结束")
            self.active[1].cancel()
            self.active = None
            self.jobs[job_id].update(state="cancelled")
            self._publish_job(job_id)
            return self._job(job_id)
        raise ServiceError("未知操作", 400)

    def _poll(self):
        if self.active:
            job_id, session = self.active
            result = session.step()
            job = self.jobs[job_id]
            previous = (job["state"], job["progress"])
            job["capture"] = dict(session.current)
            if result is not None:
                self.results[job_id] = result
                self.active = None
                job.update(state="completed", progress=100, metadata=result.metadata())
            elif session.current["state"] == 2:
                job.update(state="downloading", progress=len(session.data) * 100 // session.current["bytes"])
            if previous != (job["state"], job["progress"]):
                self._publish_job(job_id)
        elif self.client is not None:
            self.client.poll_events()
        if self.client is not None and time.monotonic() >= self.next_status:
            self.status = self.client.status()
            self.next_status = time.monotonic() + 1
            self.bus.publish("status", status=self.status)

    def _fault(self, error):
        if self.active:
            job_id, session = self.active
            self.active = None
            self.jobs[job_id].update(state="failed", error=str(error))
            self._publish_job(job_id)
            try:
                session.cancel()
            except (OSError, RuntimeError, ValueError):
                pass
        self._disconnect()
        self.bus.publish("error", message=str(error))

    def _run(self):
        try:
            while not self.stop.is_set():
                try:
                    # 串口一帧最多 256 B，连接期间不能按 GUI 的刷新频率限速读取。
                    future, action, argument = self.commands.get(timeout=0.001 if self.client else 0.05)
                except queue.Empty:
                    future = None
                if future is not None and future.set_running_or_notify_cancel():
                    try:
                        result = self._command(action, argument)
                    except (ServiceError, ValueError) as error:
                        future.set_exception(error)
                    except Exception as error:
                        self._fault(error)
                        future.set_exception(error)
                    else:
                        future.set_result(result)
                try:
                    self._poll()
                except Exception as error:
                    self._fault(error)
        finally:
            self._disconnect()
            while True:
                try:
                    future, _, _ = self.commands.get_nowait()
                except queue.Empty:
                    break
                if not future.done():
                    future.set_exception(ServiceError("采集服务已关闭", 503))
