"""可选 PyQt6 测试：GUI 与网络共用的核心、取消及本地显示控制。"""
import os
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from test_device_service import make_service
try:
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PyQt6.QtWidgets import QApplication
    from probe_gui import DeviceWorker
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, '安装 GUI 依赖后执行界面测试')
class LogicWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.service, self.transports = make_service()
        self.worker = DeviceWorker(self.service)
        self.service.submit('connect', 'fake-usb').result(timeout=2)
        self.addCleanup(self.service.close)
        self.addCleanup(self.worker.shutdown)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.worker.poll()
            if predicate():
                return
            time.sleep(0.01)
        self.fail('GUI event was not delivered')

    def test_network_capture_delivers_same_result_to_gui(self):
        results = []
        self.worker.capture_ready.connect(results.append)
        job = self.service.submit('capture', (1000000, 4096)).result(timeout=2)
        self.wait_for(lambda: bool(results))
        self.assertIs(results[0], self.service.submit('result', job['job_id']).result())
        self.assertEqual(len(results[0].data), 2048)

    def test_gui_cancel_uses_current_shared_job(self):
        self.transports[0].hold.set()
        job = self.service.submit('capture', (2000, 262144)).result(timeout=2)
        self.wait_for(lambda: self.worker.current_job == job['job_id'])
        self.worker.run_action('cancel_capture', None)
        self.wait_for(lambda: self.worker.current_job is None)
        self.assertEqual(self.service.submit('job', job['job_id']).result()['state'], 'cancelled')

    def test_gui_stop_display_does_not_stop_agent_uart(self):
        logs = []
        self.worker.log_bytes.connect(logs.append)
        subscriber = self.service.bus.subscribe()
        self.worker.run_action('stream', False)
        self.transports[0].events.put((0, b'agent-only'))
        deadline = time.monotonic() + 2
        event = None
        while time.monotonic() < deadline:
            candidate = subscriber.pop()
            self.worker.poll()
            if candidate and candidate['type'] == 'uart':
                event = candidate
                break
            time.sleep(0.01)
        self.assertIsNotNone(event)
        self.assertEqual(logs, [])
        self.assertEqual(self.service.submit('snapshot').result()['status']['streaming'], 1)


if __name__ == '__main__':
    unittest.main()
