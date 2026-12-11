"""流式采集分帧、会话计数与时序分析，不需要实板。"""
from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from logic_stream import Chunk, GlitchFilter, StreamSession, TimingAnalyzer
from protocol import (Frame, LOGIC_DATA, LOGIC_STREAM_START, LOGIC_STREAM_STOP,
                      decode_logic_event, decode_stream_status, encode)


def logic_frame(end_us, first_index, flags, data):
    return Frame(LOGIC_DATA, channel=0,
                 payload=struct.pack("<QQHH", end_us, first_index, len(data), flags) + data)


def square_wave(samples, high_samples, low_samples, bit=0, start_high=False):
    """在指定通道位生成占空比固定的方波字节序列。"""
    out = bytearray()
    level = 1 if start_high else 0
    run = 0
    period = high_samples if level else low_samples
    for _ in range(samples):
        if run == period:
            level ^= 1
            run = 0
            period = high_samples if level else low_samples
        out.append(level << bit)
        run += 1
    return bytes(out)


class FakeClient:
    def __init__(self, chunks, actual_rate=100000, capabilities=27):
        self.device = {"capabilities": capabilities, "serial": "test", "firmware": "0.3.0"}
        self.chunks = list(chunks)
        self.actual_rate = actual_rate
        self.on_event = None
        self.calls = []

    def info(self):
        return self.device

    def request(self, kind, payload=b""):
        self.calls.append(kind)
        if kind == LOGIC_STREAM_START:
            return struct.pack("<II", self.actual_rate, 5)
        if kind == LOGIC_STREAM_STOP:
            return struct.pack("<5I2Q", 0, self.actual_rate, 5, 0, 0, 4000, 4000)
        raise AssertionError(kind)

    def read_frames(self):
        if not self.chunks:
            return []
        return [logic_frame(*self.chunks.pop(0))]


class ProtocolTests(unittest.TestCase):
    def test_logic_event_roundtrip(self):
        data = bytes(range(16))
        frame = logic_frame(123456, 42, 1, data)
        end_us, first_index, flags, payload = decode_logic_event(frame)
        self.assertEqual((end_us, first_index, flags, payload), (123456, 42, 1, data))

    def test_bad_event_length_rejected(self):
        frame = Frame(LOGIC_DATA, payload=struct.pack("<QQHH", 1, 0, 8, 0) + b"abc")
        with self.assertRaises(ValueError):
            decode_logic_event(frame)
        with self.assertRaises(ValueError):
            decode_logic_event(Frame(0x40, payload=b"\0" * 24))

    def test_stream_status_length(self):
        with self.assertRaises(ValueError):
            decode_stream_status(b"\0" * 35)
        status = decode_stream_status(struct.pack("<5I2Q", 1, 1000, 3, 2, 1, 8, 8))
        self.assertEqual((status["state"], status["gaps"], status["produced"]), (1, 2, 8))

    def test_frame_encoding_carries_new_types(self):
        encoded = encode(Frame(LOGIC_STREAM_START, payload=struct.pack("<I", 500000)))
        self.assertEqual(encoded[:4], b"RPD1")

    def test_request_preserves_logic_frames_until_pump(self):
        from probe_client import Client

        class Transport:
            def __init__(self):
                self.writes = []
                self.reads = 0

            def write(self, data):
                self.writes.append(data)

            def read(self):
                self.reads += 1
                if self.reads > 1:
                    return b""
                return (encode(logic_frame(100, 0, 0, b"\x01\x02")) +
                        encode(Frame(LOGIC_STREAM_START | 0x80, request_id=1,
                                     payload=struct.pack("<I", 0) +
                                     struct.pack("<II", 500000, 1))))

        client = Client(Transport())
        reply = client.request(LOGIC_STREAM_START, struct.pack("<I", 500000))
        self.assertEqual(reply, struct.pack("<II", 500000, 1))
        frames = client.read_frames()
        self.assertEqual([frame.kind for frame in frames], [LOGIC_DATA])


class SessionTests(unittest.TestCase):
    def test_requires_stream_capability(self):
        client = FakeClient([], capabilities=11)
        with self.assertRaisesRegex(RuntimeError, "不支持"):
            StreamSession(client, 100000)

    def test_rate_bounds(self):
        for rate in (1000, 1000001):
            with self.assertRaises(ValueError):
                StreamSession(FakeClient([]), rate)

    def test_pump_counts_samples_and_gaps(self):
        chunks = [(1000, 0, 0, b"\0" * 100), (1010, 150, 0, b"\0" * 100)]
        client = FakeClient(chunks)
        session = StreamSession(client, 100000)
        self.assertEqual(session.actual_rate, 100000)
        first = session.pump()
        second = session.pump()
        self.assertEqual(len(first) + len(second), 2)
        self.assertEqual(session.samples, 200)
        # 第二帧首序号从150开始，说明丢失50点。
        self.assertEqual(session.discontinuities, 1)
        final = session.stop()
        self.assertEqual(final["produced"], 4000)
        self.assertEqual(client.calls, [LOGIC_STREAM_START, LOGIC_STREAM_STOP])
        self.assertIs(session.stop(), final)


class FilterTests(unittest.TestCase):
    def test_single_sample_pulse_removed(self):
        flt = GlitchFilter(2)
        self.assertEqual(flt.feed(bytes([1, 0, 0, 0])), bytes([0, 0, 0, 0]))

    def test_two_sample_pulse_kept(self):
        flt = GlitchFilter(2)
        self.assertEqual(flt.feed(bytes([1, 1, 0, 0])), bytes([0, 1, 1, 0]))

    def test_state_persists_across_chunks(self):
        flt = GlitchFilter(2)
        self.assertEqual(flt.feed(bytes([1])), bytes([0]))
        self.assertEqual(flt.feed(bytes([1, 0, 0])), bytes([1, 1, 0]))

    def test_invalid_width(self):
        with self.assertRaises(ValueError):
            GlitchFilter(1)


class AnalyzerTests(unittest.TestCase):
    def analyze(self, data, rate=100000, end_us=100000, first_index=0, flags=0):
        analyzer = TimingAnalyzer(rate)
        analyzer.feed(Chunk(end_us, first_index, flags, data))
        return analyzer.summary()

    def test_square_wave_frequency_and_duty(self):
        data = square_wave(190, 10, 10)
        result = self.analyze(data)
        channel = result["channels"][0]
        self.assertEqual(channel["transitions"], 18)
        self.assertAlmostEqual(channel["freq_hz"], 5000.0, delta=1.0)
        self.assertAlmostEqual(channel["duty"], 0.5, delta=0.01)
        self.assertAlmostEqual(channel["min_high_us"], 100.0, delta=0.01)
        self.assertAlmostEqual(channel["max_high_us"], 100.0, delta=0.01)

    def test_unused_channels_stay_silent(self):
        result = self.analyze(square_wave(190, 10, 10))
        silent = result["channels"][1:]
        self.assertTrue(all(channel["transitions"] == 0 for channel in silent))
        self.assertEqual(result["last_levels"]["GP17"], 0)

    def test_skew_between_two_channels(self):
        first = bytearray()
        level = 0
        for index in range(100):
            if index in (20, 40):
                level ^= 1
            first.append(level)
        second = bytearray()
        level = 0
        for index in range(100):
            if index in (22, 42):
                level ^= 1
            second.append(level)
        combined = bytes(a | (b << 1) for a, b in zip(first, second))
        result = self.analyze(combined)
        pair = result["skew"][0]
        self.assertEqual(pair["pair"], "GP16/GP17")
        self.assertEqual(pair["count"], 2)
        self.assertAlmostEqual(pair["mean_abs_ns"], 20000.0, delta=1.0)
        self.assertEqual(pair["later"], {"GP17": 2})

    def test_gap_resets_edge_boundary(self):
        analyzer = TimingAnalyzer(100000)
        first = square_wave(100, 10, 10, start_high=False)
        analyzer.feed(Chunk(1000, 0, 0, first))
        analyzer.feed(Chunk(1010, 150, 1, first))
        result = analyzer.summary()
        self.assertEqual(result["discontinuities"], 1)
        # 两块各自独立统计，跨块不产生额外边沿。
        self.assertEqual(result["channels"][0]["transitions"], 18)

    def test_time_jump_detected_without_flag(self):
        analyzer = TimingAnalyzer(100000)
        analyzer.feed(Chunk(1000, 0, 0, b"\0" * 100))
        analyzer.feed(Chunk(3000, 100, 0, b"\0" * 100))
        self.assertEqual(analyzer.summary()["time_jumps"], 1)

    def test_custom_skew_window_pairs_larger_delay(self):
        data = bytearray(60)
        for index in range(20, 60):
            data[index] |= 1 << 0
        for index in range(25, 60):
            data[index] |= 1 << 1
        # 默认窗口约2个采样周期（2 µs @1 MS/s），5 µs 的延迟不会配对。
        default = TimingAnalyzer(1000000)
        default.feed(Chunk(100, 0, 0, bytes(data)))
        self.assertEqual(default.summary()["skew"], [])
        widened = TimingAnalyzer(1000000, skew_window_ns=10000)
        widened.feed(Chunk(100, 0, 0, bytes(data)))
        pairs = widened.summary()["skew"]
        self.assertEqual(pairs[0]["pair"], "GP16/GP17")
        self.assertEqual(pairs[0]["count"], 1)
        self.assertAlmostEqual(pairs[0]["mean_abs_ns"], 5000.0, delta=1.0)

    def test_empty_and_invalid_rate(self):
        self.assertEqual(self.analyze(b"")["samples"], 0)
        with self.assertRaises(ValueError):
            TimingAnalyzer(0)


if __name__ == "__main__":
    unittest.main()
