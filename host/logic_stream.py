"""连续流式采集：分块接收、时间轴换算与八路数字时序统计。

固件侧每个采样点占一个字节，bit0~bit7 依次对应 GP16~GP23。事件帧携带
块末设备时间、首样本序号、样本数和标志位；本模块只依赖标准库。
"""
from dataclasses import dataclass
import struct

if __package__:
    from .protocol import (LOGIC_DATA, LOGIC_STREAM_START, LOGIC_STREAM_STOP,
                           UART_DATA, decode_logic_event, decode_stream_status)
else:
    from protocol import (LOGIC_DATA, LOGIC_STREAM_START, LOGIC_STREAM_STOP,
                          UART_DATA, decode_logic_event, decode_stream_status)

STREAM_MIN_RATE = 2000
STREAM_MAX_RATE = 1000000
FRAME_SAMPLES = 1000
# 与固件 agent_config.h 的 AGENT_LOGIC_STREAM_BLOCK_SAMPLES 保持一致。
STREAM_BLOCK_SAMPLES = 8192
CHANNELS = 8
BASE_PIN = 16


@dataclass(frozen=True)
class Chunk:
    end_us: int
    first_index: int
    flags: int
    data: bytes


class StreamSession:
    """保持一个连续流式采集会话；每次pump只读取一次USB。"""

    def __init__(self, client, rate):
        if not STREAM_MIN_RATE <= rate <= STREAM_MAX_RATE:
            raise ValueError("流式采样率需为 2000～1000000 S/s")
        self.client = client
        self.device = client.info()
        if not self.device["capabilities"] & 0x10:
            raise RuntimeError("当前固件不支持连续流式采集，请烧录 0.3.0 或更新固件")
        reply = client.request(LOGIC_STREAM_START, struct.pack("<I", rate))
        if len(reply) != 8:
            raise ValueError("流式启动应答长度错误")
        self.requested_rate = rate
        self.actual_rate, self.stream_id = struct.unpack("<II", reply)
        if not 0 < self.actual_rate <= rate:
            raise ValueError("设备返回的实际采样率无效")
        self.period_ns = 1e9 / self.actual_rate
        self.expected_index = 0
        self.samples = 0
        self.chunks = 0
        self.discontinuities = 0
        self.time_jumps = 0
        self.last_end_us = None
        self.running = True
        self.final = None

    def pump(self):
        """读取并返回本批完整数据块，同时处理串口日志事件。"""
        chunks = []
        for frame in self.client.read_frames():
            if frame.kind == LOGIC_DATA:
                chunk = self._chunk(frame)
                self._account(chunk)
                chunks.append(chunk)
            elif frame.kind == UART_DATA and self.client.on_event:
                self.client.on_event(frame)
        return chunks

    @staticmethod
    def _chunk(frame):
        end_us, first_index, flags, data = decode_logic_event(frame)
        return Chunk(end_us, first_index, flags, data)

    def _account(self, chunk):
        discontinuous = bool(chunk.flags & 1) or chunk.first_index != self.expected_index
        if not discontinuous and self.last_end_us is not None:
            nominal_us = len(chunk.data) * self.period_ns / 1000.0
            if chunk.end_us - self.last_end_us > nominal_us + 2 * self.period_ns / 1000.0:
                self.time_jumps += 1
                discontinuous = True
        if discontinuous:
            self.discontinuities += 1
        self.expected_index = chunk.first_index + len(chunk.data)
        self.last_end_us = chunk.end_us
        self.samples += len(chunk.data)
        self.chunks += 1

    def stop(self):
        """停止采集并返回固件侧累计计数；重复调用是安全的。"""
        if not self.running:
            return self.final
        self.running = False
        reply = self.client.request(LOGIC_STREAM_STOP)
        self.final = decode_stream_status(reply)
        return self.final


class _Channel:
    # 只保留有限个周期样本：中位数足以抵抗偶发窄脉冲，且内存有界。
    PERIOD_CAP = 4096

    def __init__(self, pin):
        self.pin = pin
        self.level = 0
        self.transitions = 0
        self.first_edge_ns = None
        self.last_edge_ns = None
        self.last_rise_ns = None
        self.last_fall_ns = None
        self.high_ns = 0.0
        self.low_ns = 0.0
        self.min_high_ns = None
        self.max_high_ns = None
        self.min_low_ns = None
        self.max_low_ns = None
        self.period_count = 0
        self.periods = []


class GlitchFilter:
    """抑制短于 width 个采样点的脉冲，状态跨块保持。"""

    def __init__(self, width, channels=CHANNELS):
        if width < 2:
            raise ValueError("毛刺宽度至少为2个采样点")
        self.width = width
        self.channels = channels
        self.stable = 0
        self.pending = [0] * channels

    def feed(self, data):
        out = bytearray(len(data))
        stable = self.stable
        pending = self.pending
        width = self.width
        for index, sample in enumerate(data):
            changed = sample ^ stable
            if not changed:
                for channel in range(self.channels):
                    pending[channel] = 0
                out[index] = stable
                continue
            for channel in range(self.channels):
                mask = 1 << channel
                if changed & mask:
                    level = 1 if sample & mask else 0
                    pending[channel] += 1
                    if pending[channel] >= width:
                        stable = (stable | mask) if level else (stable & ~mask)
                        pending[channel] = 0
                else:
                    pending[channel] = 0
            out[index] = stable
        self.stable = stable
        self.pending = pending
        return bytes(out)


class TimingAnalyzer:
    """增量统计八路边沿、脉宽、周期、频率、占空比与通道间先后。"""

    def __init__(self, actual_rate, skew_window_ns=None):
        if actual_rate <= 0:
            raise ValueError("实际采样率必须大于0")
        self.period_ns = 1e9 / actual_rate
        # 默认只把相距约两个采样周期的边沿视为"近同时"；可显式放宽。
        self.window_ns = max(2 * self.period_ns, 200.0)
        if skew_window_ns:
            self.window_ns = max(self.window_ns, float(skew_window_ns))
        self.channels = [_Channel(BASE_PIN + index) for index in range(CHANNELS)]
        self.samples = 0
        self.chunks = 0
        self.first_sample_ns = None
        self.last_sample_ns = None
        self.prev_byte = None
        self.expected_index = 0
        self.last_end_us = None
        self.discontinuities = 0
        self.time_jumps = 0
        self.last_levels = 0
        self.first_edges = []
        self.max_first_edges = 32
        self.pairs = {}
        self._finished = False

    def feed(self, chunk):
        data = chunk.data
        if not data:
            return
        count = len(data)
        end_ns = chunk.end_us * 1000.0
        start_ns = end_ns - (count - 1) * self.period_ns
        discontinuous = bool(chunk.flags & 1) or chunk.first_index != self.expected_index
        if not discontinuous and self.last_end_us is not None:
            nominal_us = count * self.period_ns / 1000.0
            if chunk.end_us - self.last_end_us > nominal_us + 2 * self.period_ns / 1000.0:
                self.time_jumps += 1
                discontinuous = True
        if discontinuous:
            self.discontinuities += 1
        self.expected_index = chunk.first_index + count
        self.last_end_us = chunk.end_us
        if self.first_sample_ns is None:
            self.first_sample_ns = start_ns
        self.last_sample_ns = end_ns
        self.samples += count
        self.chunks += 1
        self.last_levels = data[-1]

        first = 0
        if self.prev_byte is None or discontinuous:
            # 首块或缺口后无法判断跨块边沿，只从本块内部开始统计。
            for bit, channel in enumerate(self.channels):
                channel.level = (data[0] >> bit) & 1
                channel.last_edge_ns = None
                # 起始时刻不是真实边沿，不据此计算首个脉宽。
                channel.last_rise_ns = None
                channel.last_fall_ns = None
            self.prev_byte = data[0]
            first = 1

        for index in range(first, count):
            current = data[index]
            previous = self.prev_byte
            if current == previous:
                continue
            moment = start_ns + index * self.period_ns
            delta = previous ^ current
            changed = []
            while delta:
                bit = (delta & -delta).bit_length() - 1
                delta &= delta - 1
                changed.append(bit)
                self._edge(bit, (current >> bit) & 1, moment)
            self._skew(changed, moment)
            self.prev_byte = current

    def _edge(self, bit, level, moment):
        channel = self.channels[bit]
        if channel.last_edge_ns is not None:
            span = moment - channel.last_edge_ns
            if span > 0:
                if channel.level:
                    channel.high_ns += span
                else:
                    channel.low_ns += span
        if level:
            # 上升沿：上一段低电平脉宽 = 距上次下降沿；周期按相邻上升沿间隔统计。
            if channel.last_fall_ns is not None:
                width = moment - channel.last_fall_ns
                channel.min_low_ns = width if channel.min_low_ns is None else min(channel.min_low_ns, width)
                channel.max_low_ns = width if channel.max_low_ns is None else max(channel.max_low_ns, width)
            if channel.last_rise_ns is not None:
                period = moment - channel.last_rise_ns
                if period > 0:
                    channel.period_count += 1
                    if len(channel.periods) < channel.PERIOD_CAP:
                        channel.periods.append(period)
            channel.last_rise_ns = moment
        else:
            # 下降沿：高电平脉宽 = 距上次上升沿。
            if channel.last_rise_ns is not None:
                width = moment - channel.last_rise_ns
                channel.min_high_ns = width if channel.min_high_ns is None else min(channel.min_high_ns, width)
                channel.max_high_ns = width if channel.max_high_ns is None else max(channel.max_high_ns, width)
            channel.last_fall_ns = moment
        channel.transitions += 1
        channel.last_edge_ns = moment
        channel.level = level
        if channel.first_edge_ns is None:
            channel.first_edge_ns = moment
        if len(self.first_edges) < self.max_first_edges:
            self.first_edges.append((moment, channel.pin, level))

    def _skew(self, changed, moment):
        # 同一字节内的多个通道变化视为同时，与采样分辨率同量级。
        for position, first in enumerate(changed):
            for second in changed[position + 1:]:
                self._pair(first, second, 0.0)
            for other, channel in enumerate(self.channels):
                if other in changed:
                    continue
                last = channel.last_edge_ns
                if last is None:
                    continue
                delta = moment - last
                if 0.0 <= delta <= self.window_ns:
                    self._pair(first, other, delta)

    def _pair(self, first, second, delta_ns):
        low, high = (first, second) if first < second else (second, first)
        entry = self.pairs.get((low, high))
        if entry is None:
            entry = {"count": 0, "sum": 0.0, "abs_sum": 0.0, "square_sum": 0.0,
                     "min": None, "max": None, "later": [0] * CHANNELS, "same": 0}
            self.pairs[(low, high)] = entry
        signed = delta_ns if first == low else -delta_ns
        entry["count"] += 1
        entry["sum"] += signed
        entry["abs_sum"] += abs(signed)
        entry["square_sum"] += signed * signed
        entry["min"] = abs(signed) if entry["min"] is None else min(entry["min"], abs(signed))
        entry["max"] = abs(signed) if entry["max"] is None else max(entry["max"], abs(signed))
        if signed > 0:
            entry["later"][low] += 1
        elif signed < 0:
            entry["later"][high] += 1
        else:
            entry["same"] += 1

    def finish(self):
        if self._finished:
            return
        self._finished = True
        if self.last_sample_ns is None:
            return
        for channel in self.channels:
            if channel.last_edge_ns is not None:
                span = self.last_sample_ns - channel.last_edge_ns
                if span > 0:
                    if channel.level:
                        channel.high_ns += span
                    else:
                        channel.low_ns += span

    @staticmethod
    def _median(values):
        ordered = sorted(values)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[middle]
        return (ordered[middle - 1] + ordered[middle]) / 2.0

    def summary(self):
        self.finish()
        duration_s = ((self.last_sample_ns - self.first_sample_ns) / 1e9
                      if self.first_sample_ns is not None else 0.0)
        channels = []
        for channel in self.channels:
            total_ns = channel.high_ns + channel.low_ns
            median_period = self._median(channel.periods) if channel.periods else None
            # 用中位数绝对偏差衡量抖动：偶发窄脉冲不会把它放大。
            jitter = None
            if median_period:
                jitter = self._median([abs(period - median_period) for period in channel.periods])
            channels.append({
                "pin": channel.pin,
                "level": channel.level,
                "transitions": channel.transitions,
                "edges_per_s": (channel.transitions / duration_s if duration_s else None),
                "first_edge_us": (channel.first_edge_ns / 1000.0
                                  if channel.first_edge_ns is not None else None),
                "freq_hz": (1e9 / median_period if median_period else None),
                "period_jitter_ns": jitter,
                "duty": (channel.high_ns / total_ns if total_ns else None),
                "min_high_us": (channel.min_high_ns / 1000.0
                                if channel.min_high_ns is not None else None),
                "max_high_us": (channel.max_high_ns / 1000.0
                                if channel.max_high_ns is not None else None),
                "min_low_us": (channel.min_low_ns / 1000.0
                               if channel.min_low_ns is not None else None),
                "max_low_us": (channel.max_low_ns / 1000.0
                               if channel.max_low_ns is not None else None),
            })
        skew = []
        for (low, high), entry in sorted(self.pairs.items(), key=lambda item: -item[1]["count"]):
            count = entry["count"]
            skew.append({
                "pair": f"GP{BASE_PIN + low}/GP{BASE_PIN + high}",
                "count": count,
                "mean_abs_ns": entry["abs_sum"] / count,
                "mean_signed_ns": entry["sum"] / count,
                "min_abs_ns": entry["min"],
                "max_abs_ns": entry["max"],
                "later": {"GP%d" % (BASE_PIN + index): value
                          for index, value in enumerate(entry["later"]) if value},
                "simultaneous": entry["same"],
            })
        edges = [{"offset_us": (moment - self.first_sample_ns) / 1000.0, "pin": pin, "level": level}
                 for moment, pin, level in self.first_edges] if self.first_sample_ns is not None else []
        return {
            "samples": self.samples,
            "duration_ms": duration_s * 1000.0,
            "chunks": self.chunks,
            "discontinuities": self.discontinuities,
            "time_jumps": self.time_jumps,
            "last_levels": {"GP%d" % (BASE_PIN + bit): (self.last_levels >> bit) & 1
                            for bit in range(CHANNELS)},
            "channels": channels,
            "skew": skew,
            "first_edges": edges,
        }
