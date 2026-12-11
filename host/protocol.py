"""与固件共享的字节流协议，只依赖 Python 标准库。"""
from dataclasses import dataclass
import struct
import zlib

MAGIC = b"RPD1"
VERSION = 1
MAX_PAYLOAD = 1024
# 小端，固定 24 字节。依次为魔数、版本、类型、通道、标志、请求号、帧序号、长度、保留字段和 CRC。
HEADER = struct.Struct("<4sBBBBIIHHI")
INFO, STATUS, UART_CONFIG, LOG_STREAM = 1, 2, 3, 4
CAPTURE_START, CAPTURE_STATUS, CAPTURE_READ, CAPTURE_CANCEL = range(0x10, 0x14)
LOGIC_STREAM_START, LOGIC_STREAM_STOP, LOGIC_STREAM_STATUS = range(0x14, 0x17)
UART_DATA = 0x40
LOGIC_DATA = 0x41
CAPABILITY_STREAM = 0x10


@dataclass(frozen=True)
class Frame:
    # request_id 用于匹配请求和应答，sequence 是设备发送帧的序号。
    kind: int
    channel: int = 0
    flags: int = 0
    request_id: int = 0
    sequence: int = 0
    payload: bytes = b""


def encode(frame):
    if len(frame.payload) > MAX_PAYLOAD:
        raise ValueError("业务负载超过1024字节")
    header = HEADER.pack(MAGIC, VERSION, frame.kind, frame.channel, frame.flags,
                         frame.request_id, frame.sequence, len(frame.payload), 0, 0)
    # 与固件一致，CRC 覆盖头部前 20 字节和 payload。
    crc = zlib.crc32(header[:20] + frame.payload)
    return header[:20] + struct.pack("<I", crc) + frame.payload


class Parser:
    def __init__(self):
        self.buffer = bytearray()
        self.bad_frames = 0

    def feed(self, data):
        # 一次读取可能只有半帧，也可能包含多帧。未解析的尾部留待下次读取。
        self.buffer.extend(data)
        frames = []
        while len(self.buffer) >= 4:
            if self.buffer[:4] != MAGIC:
                # 逐字节找回帧起点，避免跳过后续的有效帧。
                del self.buffer[0]
                continue
            if len(self.buffer) < HEADER.size:
                break
            _, version, kind, channel, flags, request, sequence, length, reserved, crc = HEADER.unpack_from(self.buffer)
            if version != VERSION or length > MAX_PAYLOAD or reserved:
                self.bad_frames += 1
                del self.buffer[0]
                continue
            total = HEADER.size + length
            if len(self.buffer) < total:
                break
            payload = bytes(self.buffer[HEADER.size:total])
            if zlib.crc32(bytes(self.buffer[:20]) + payload) != crc:
                self.bad_frames += 1
                del self.buffer[0]
                continue
            frames.append(Frame(kind, channel, flags, request, sequence, payload))
            del self.buffer[:total]
        return frames


def decode_capture(data):
    if len(data) != 44:
        raise ValueError("采集状态长度错误")
    values = struct.unpack("<7I2Q", data)
    names = ("capture_id", "state", "requested_rate", "actual_rate", "samples",
             "bytes", "flags", "start_us", "end_us")
    return dict(zip(names, values))


def decode_stream_status(data):
    if len(data) != 36:
        raise ValueError("流式状态长度错误")
    state, actual_rate, stream_id, gaps, flags = struct.unpack_from("<5I", data)
    produced, delivered = struct.unpack_from("<2Q", data, 20)
    return {"state": state, "actual_rate": actual_rate, "stream_id": stream_id,
            "gaps": gaps, "flags": flags, "produced": produced, "delivered": delivered}


def decode_logic_event(frame):
    """把 0x41 事件拆成块元数据与原始八路样本字节。"""
    if frame.kind != LOGIC_DATA:
        raise ValueError("不是逻辑流事件")
    if len(frame.payload) < 20:
        raise ValueError("逻辑流事件长度错误")
    end_us, first_index, count, flags = struct.unpack_from("<QQHH", frame.payload)
    data = frame.payload[20:20 + count]
    if len(data) != count:
        raise ValueError("逻辑流事件样本数与声明不符")
    return end_us, first_index, flags, data
