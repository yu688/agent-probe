import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import queue
import struct
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from device_service import DeviceService, EventBus, ServiceError
from protocol import Frame, UART_DATA, CAPTURE_START, CAPTURE_STATUS
from test_logic_capture import CaptureDevice


class FakeTransport:
    def __init__(self, path):
        self.path = path
        self.events = queue.Queue()
        self.hold = threading.Event()
        self.removed = threading.Event()
        self.closed = False
        self.threads = set()

    def close(self):
        self.threads.add(threading.get_ident())
        self.closed = True


class FakeClient(CaptureDevice):
    def __init__(self, transport, on_event):
        super().__init__()
        self.transport, self.on_event = transport, on_event
        self.streaming = False
        self.received = 0

    def touch(self):
        self.transport.threads.add(threading.get_ident())
        if self.transport.removed.is_set():
            raise OSError('USB removed')

    def info(self):
        self.touch()
        return dict(super().info(), firmware='0.1.0', sys_hz=150000000, uart_a_rx=5, uart_b_rx=13)

    def request(self, kind, payload=b''):
        self.touch()
        if kind == CAPTURE_START:
            self.state = 1
            self.capture_id += 1
        if kind == CAPTURE_STATUS and self.transport.hold.is_set():
            return self.status_bytes()
        return super().request(kind, payload)

    def set_log_stream(self, enabled):
        self.touch()
        self.streaming = enabled

    def status(self):
        self.touch()
        uart = dict(enabled=1, baud=100000, received=self.received, dropped=0, errors=0, buffered=0)
        return dict(uptime_us=1, bad_frames=0, streaming=int(self.streaming), uart=[uart, dict(uart, enabled=0)])

    def configure_uart(self, channel, enabled, baud):
        self.touch()

    def poll_events(self):
        self.touch()
        try:
            channel, data = self.transport.events.get(timeout=0.005)
        except queue.Empty:
            return
        self.received += len(data)
        self.on_event(Frame(UART_DATA, channel=channel, sequence=self.received,
                            payload=struct.pack('<Q4I', 10, self.received, 0, 0, 1) + data))


def make_service(**kwargs):
    transports = []
    def factory(path):
        transport = FakeTransport(path)
        transports.append(transport)
        return transport
    service = DeviceService(factory, lambda: ['fake-usb'], FakeClient, **kwargs).start()
    return service, transports


def wait_job(service, job_id, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = service.submit('job', job_id).result(timeout=1)
        if job['state'] not in ('capturing', 'downloading'):
            return job
        time.sleep(0.01)
    raise AssertionError('job did not finish')


def next_kind(subscription, kind, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        event = subscription.pop()
        if event is not None and event['type'] == kind:
            return event
        time.sleep(0.005)
    raise AssertionError(f'no {kind} event')


class DeviceServiceTests(unittest.TestCase):
    def setUp(self):
        self.service, self.transports = make_service(cache_size=2)
        self.addCleanup(self.service.close)
        self.service.submit('connect', 'fake-usb').result(timeout=2)

    def test_all_usb_operations_use_one_thread(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(lambda: self.service.submit('refresh').result(timeout=2)) for _ in range(16)]
            for future in futures:
                self.assertTrue(future.result()['connected'])
        self.assertEqual(len(self.transports[0].threads), 1)
        self.assertNotIn(threading.get_ident(), self.transports[0].threads)

    def test_multisubscriber_binary_uart_offsets(self):
        a, b = self.service.bus.subscribe(), self.service.bus.subscribe()
        self.transports[0].events.put((0, b'\x00\xff\n'))
        first, second = next_kind(a, 'uart'), next_kind(b, 'uart')
        self.assertEqual(first, second)
        self.assertEqual(base64.b64decode(first['data_base64']), b'\x00\xff\n')
        self.assertEqual(first['byte_offset'], 0)
        self.transports[0].events.put((0, b'next'))
        self.assertEqual(next_kind(a, 'uart')['byte_offset'], 3)

    def test_busy_cancel_and_capture_recovery(self):
        self.transports[0].hold.set()
        job = self.service.submit('capture', (2000, 262144)).result(timeout=2)
        with self.assertRaises(ServiceError):
            self.service.submit('capture', (2000, 8)).result(timeout=2)
        self.assertTrue(self.service.submit('snapshot').result()['connected'])
        cancelled = self.service.submit('cancel_capture', job['job_id']).result(timeout=2)
        self.assertEqual(cancelled['state'], 'cancelled')
        with self.assertRaises(ServiceError):
            self.service.submit('result', job['job_id']).result()
        self.transports[0].hold.clear()
        job = self.service.submit('capture', (1000000, 4096)).result(timeout=2)
        self.assertEqual(wait_job(self.service, job['job_id'])['state'], 'completed')

    def test_result_cache_survives_new_capture_and_evicts_oldest(self):
        ids = []
        for count in (8, 16):
            job = self.service.submit('capture', (2000, count)).result(timeout=2)
            ids.append(job['job_id'])
            wait_job(self.service, ids[-1])
        self.assertEqual(len(self.service.submit('result', ids[0]).result().data), 4)
        job = self.service.submit('capture', (2000, 24)).result(timeout=2)
        wait_job(self.service, job['job_id'])
        with self.assertRaises(ServiceError) as caught:
            self.service.submit('job', ids[0]).result()
        self.assertEqual(caught.exception.status, 404)

    def test_unplug_fails_task_and_releases_session(self):
        self.transports[0].hold.set()
        job = self.service.submit('capture', (2000, 262144)).result(timeout=2)
        self.transports[0].removed.set()
        self.assertEqual(wait_job(self.service, job['job_id'])['state'], 'failed')
        self.assertFalse(self.service.submit('snapshot').result()['connected'])
        self.assertTrue(self.transports[0].closed)
        old_stream = self.service.stream_id
        snapshot = self.service.submit('connect', 'fake-usb').result(timeout=2)
        self.assertNotEqual(old_stream, snapshot['stream_id'])

    def test_shutdown_rejects_commands_and_closes_usb(self):
        self.service.close()
        self.assertTrue(self.transports[0].closed)
        with self.assertRaises(ServiceError):
            self.service.submit('snapshot').result()


class EventBusTests(unittest.TestCase):
    def test_slow_reader_does_not_block_other_subscribers(self):
        bus = EventBus(history=10, subscriber_capacity=3)
        slow, fast = bus.subscribe(), bus.subscribe()
        for index in range(8):
            bus.publish('uart', value=index)
            self.assertEqual(fast.pop()['value'], index)
        self.assertEqual(slow.pop()['dropped_events'], 5)
        self.assertEqual([slow.pop()['value'] for _ in range(3)], [5, 6, 7])

    def test_replay_gap_and_restart_detection(self):
        bus = EventBus(history=3, subscriber_capacity=8)
        for index in range(5):
            bus.publish('uart', value=index)
        replay = bus.subscribe(after=3, service_id=bus.service_id)
        self.assertEqual([replay.pop()['event_id'] for _ in range(2)], [4, 5])
        expired = bus.subscribe(after=0, service_id=bus.service_id)
        self.assertEqual(expired.pop()['reason'], 'history_expired')
        reset = bus.subscribe(after=5, service_id='previous-process')
        self.assertEqual(reset.pop()['reason'], 'service_reset')
        bus.unsubscribe(replay)
        self.assertNotIn(replay, bus.subscribers)


if __name__ == '__main__':
    unittest.main()
