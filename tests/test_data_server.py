import base64
import json
from pathlib import Path
import socket
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from data_server import DataServer, SharedData
from logic_capture import CaptureResult


class DataServerTests(unittest.TestCase):
    def setUp(self):
        self.shared = SharedData()
        self.shared.set_device({"capabilities": 11, "serial": "test"})

    def test_independent_log_cursors_and_overflow(self):
        self.shared.append_log(0, b"x" * 65536 + b"end")
        first = self.shared.query({"op": "logs", "offset": 0, "count": 10})
        self.assertEqual(first["dropped"], 3)
        self.assertEqual(first["next_offset"], 13)
        self.assertEqual(first, self.shared.query({"op": "logs", "offset": 0, "count": 10}))
        session = first["session_id"]
        self.shared.set_device(None)
        self.shared.set_device({"capabilities": 11, "serial": "test"})
        self.assertNotEqual(session, self.shared.query({"op": "info"})["session_id"])
        with self.assertRaises(ValueError):
            self.shared.query({"op": "logs", "session_id": session})

    def test_capture_consistency_token_and_high_bits(self):
        result = CaptureResult(bytes([128, 255]), {"samples": 2, "actual_rate": 1000000},
                               {"capabilities": 11})
        self.shared.set_capture(result)
        reply = self.shared.query({"op": "capture", "count": 1})
        self.assertEqual(base64.b64decode(reply["data_base64"]), b"\x80")
        token = reply["capture_token"]
        self.shared.set_capture(CaptureResult(b"\x01", {"samples": 1}, {"capabilities": 11}))
        with self.assertRaises(ValueError):
            self.shared.query({"op": "capture", "capture_token": token})

    def test_tcp_fragmented_requests_and_errors(self):
        server = DataServer(self.shared, port=0)
        self.addCleanup(server.close)
        with socket.create_connection(server.server_address, timeout=2) as connection:
            stream = connection.makefile("rb")
            connection.sendall(b'{"op":')
            connection.sendall(b'"info"}\n{"op":"unknown"}\n{"op":"logs","count":99999}\n')
            self.assertTrue(json.loads(stream.readline())["result"]["connected"])
            self.assertFalse(json.loads(stream.readline())["ok"])
            self.assertFalse(json.loads(stream.readline())["ok"])
            stream.close()
        with socket.create_connection(server.server_address, timeout=2) as connection:
            connection.sendall(b"x" * 4097)
            self.assertEqual(connection.recv(1), b"")


if __name__ == "__main__":
    unittest.main()
