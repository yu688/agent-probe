"""八路逻辑 IO 的读取与时序分析入口。

- `stream`：连续流式采集，最高 1 MS/s，适合长期观察低速信号。
- `burst`：定长高速采集，最高 25 MS/s，适合 1 MHz 级高频信号。
- `snapshot`：短暂采样后报告八路当前电平。
- `status`：只读固件侧流式状态。

仅使用标准库；Windows 走 WinUSB，macOS 走 libusb。输出结构化 JSON，供 Agent
或脚本直接解析。
"""
import argparse
import json
from pathlib import Path
import sys
import time

if __package__:
    from .logic_capture import CaptureSession
    from .logic_stream import (STREAM_BLOCK_SAMPLES, STREAM_MAX_RATE, STREAM_MIN_RATE,
                               Chunk, GlitchFilter, StreamSession, TimingAnalyzer)
    from .probe_client import Client
    from .protocol import LOGIC_STREAM_STATUS, decode_stream_status
    from .usb_transport import USB, list_devices
else:
    from logic_capture import CaptureSession
    from logic_stream import (STREAM_BLOCK_SAMPLES, STREAM_MAX_RATE, STREAM_MIN_RATE,
                              Chunk, GlitchFilter, StreamSession, TimingAnalyzer)
    from probe_client import Client
    from protocol import LOGIC_STREAM_STATUS, decode_stream_status
    from usb_transport import USB, list_devices

BURST_MAX_RATE = 25000000
BURST_MAX_SAMPLES = 262144


def open_client(index):
    paths = list_devices()
    if not 0 <= index < len(paths):
        raise RuntimeError("未发现指定设备，请检查原生 USB 连接与 WinUSB 绑定")
    transport = USB(paths[index])
    return Client(transport), transport


def channel_warnings(channels, actual_rate=None):
    warnings = []
    for channel in channels:
        if (channel["transitions"] and channel["min_high_us"] is not None
                and channel["max_high_us"] is not None
                and channel["min_high_us"] < 5.0
                and channel["max_high_us"] > 100 * max(channel["min_high_us"], 0.01)):
            warnings.append(
                f'GP{channel["pin"]} 出现远窄于主脉宽的脉冲'
                f'（{channel["min_high_us"]:.1f} µs vs {channel["max_high_us"]:.1f} µs）：'
                "可能是边沿振铃、地线过长或探头接触不良")
        if (actual_rate and channel["min_high_us"] is not None
                and channel["min_high_us"] * actual_rate / 1e6 < 3):
            warnings.append(
                f'GP{channel["pin"]} 的最窄脉宽接近采样分辨率'
                f'（{channel["min_high_us"]:.3f} µs，采样周期 {1e6 / actual_rate:.3f} µs），'
                "占空比误差会偏大")
    return warnings


def skew_warnings(pairs, channels):
    warnings = []
    frequencies = {channel["pin"]: channel["freq_hz"] for channel in channels}
    for pair in pairs:
        first, second = (int(name[2:]) for name in pair["pair"].split("/"))
        low, high = frequencies.get(first), frequencies.get(second)
        if low and high and max(low, high) / min(low, high) > 2:
            warnings.append(
                f'{pair["pair"]} 的频率相差超过 2 倍（{low:.4g} Hz 与 {high:.4g} Hz），'
                "该 skew 只是偶发近邻边沿的巧合，不能解释为同步或固定延迟")
    return warnings


def collect(session, analyzer, seconds, max_samples, glitch=None):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and analyzer.samples < max_samples:
        chunks = session.pump()
        for chunk in chunks:
            analyzer.feed(chunk if glitch is None else Chunk(
                chunk.end_us, chunk.first_index, chunk.flags, glitch.feed(chunk.data)))
    return analyzer


def glitch_filter(width_us, actual_rate):
    if width_us <= 0:
        return None
    return GlitchFilter(max(2, round(width_us * actual_rate / 1e6)))


def describe_stream(result, session, final, glitch_us, skew_window_us):
    stream = {
        "mode": "stream",
        "requested_rate": session.requested_rate,
        "actual_rate": session.actual_rate,
        "stream_id": session.stream_id,
        "serial": session.device.get("serial"),
        "firmware": session.device.get("firmware"),
        "produced": final["produced"],
        "delivered": final["delivered"],
        "gaps": final["gaps"],
        "flags": final["flags"],
        "glitch_filter_us": glitch_us if glitch_us and glitch_us > 0 else 0.0,
        "skew_window_us": skew_window_us if skew_window_us and skew_window_us > 0 else 0.0,
    }
    warnings = []
    if final["gaps"] or result["discontinuities"] or result["time_jumps"]:
        warnings.append("存在丢样或时间不连续：跨缺口的边沿与脉宽统计不完整，"
                        "结论只适用于连续区间")
    if final["delivered"] + 2 * STREAM_BLOCK_SAMPLES < final["produced"]:
        warnings.append(f'设备产生 {final["produced"]} 点但只交付 {final["delivered"]} 点，'
                        "超过一个乒乓块的正常尾部差额")
    if session.actual_rate != session.requested_rate:
        warnings.append(f'实际采样率为 {session.actual_rate} S/s，低于请求值')
    if result["duration_ms"] < 0.5:
        warnings.append("采集窗口短于 0.5 ms，频率与占空比含义有限")
    if result["samples"] < 64:
        warnings.append("样本过少，统计结果不稳定")
    warnings.extend(channel_warnings(result["channels"], session.actual_rate))
    warnings.extend(skew_warnings(result["skew"], result["channels"]))
    result["stream"] = stream
    result["warnings"] = warnings
    return result


def run_stream(client, args):
    session = StreamSession(client, args.rate)
    analyzer = TimingAnalyzer(session.actual_rate,
                              args.skew_window_us * 1000.0 if args.skew_window_us else None)
    glitch = glitch_filter(args.glitch_us, session.actual_rate)
    try:
        collect(session, analyzer, args.seconds, args.max_samples, glitch)
    finally:
        final = session.stop()
    result = describe_stream(analyzer.summary(), session, final,
                             args.glitch_us, args.skew_window_us)
    if analyzer.samples >= args.max_samples and result["duration_ms"] < args.seconds * 1000.0:
        result["warnings"].append(
            f"达到样本上限 {args.max_samples}，实际窗口短于请求的 {args.seconds:g} s；"
            "需要更长记录时提高 --max-samples")
    return result


def run_snapshot(client, args):
    session = StreamSession(client, args.rate)
    analyzer = TimingAnalyzer(session.actual_rate)
    try:
        collect(session, analyzer, 2.0, args.samples)
    finally:
        final = session.stop()
    result = describe_stream(analyzer.summary(), session, final, 0.0, 0.0)
    result.pop("channels", None)
    result.pop("skew", None)
    result.pop("first_edges", None)
    result["levels"] = result.pop("last_levels")
    result["pin_map"] = {"GP16": "bit0", "GP17": "bit1", "GP18": "bit2", "GP19": "bit3",
                         "GP20": "bit4", "GP21": "bit5", "GP22": "bit6", "GP23": "bit7"}
    return result


def run_burst(client, args):
    session = CaptureSession(client, args.rate, args.samples)
    try:
        while session.result is None:
            session.step()
    finally:
        if session.result is None and not session.cancelled:
            session.cancel()
    capture = session.result
    actual_rate = capture.capture["actual_rate"]
    analyzer = TimingAnalyzer(actual_rate,
                              args.skew_window_us * 1000.0 if args.skew_window_us else None)
    data = capture.data
    glitch = glitch_filter(args.glitch_us, actual_rate)
    if glitch is not None:
        data = glitch.feed(data)
    analyzer.feed(Chunk(capture.capture["end_us"], 0, 0, data))
    result = analyzer.summary()
    result["capture"] = capture.capture
    result["device"] = capture.device
    result["requested_rate"] = args.rate
    warnings = []
    if capture.capture["flags"]:
        warnings.append(f'采集错误标志为 {capture.capture["flags"]}，数据可能不完整')
    if result["samples"] < 64:
        warnings.append("样本过少，统计结果不稳定")
    warnings.extend(channel_warnings(result["channels"], actual_rate))
    warnings.extend(skew_warnings(result["skew"], result["channels"]))
    frequencies = [channel["freq_hz"] for channel in result["channels"] if channel["freq_hz"]]
    if frequencies and actual_rate < 4 * max(frequencies):
        warnings.append(
            f'采样率 {actual_rate:,} S/s 低于最高读数频率的 4 倍，可能已混叠；'
            "请提高 --rate")
    result["mode"] = "burst"
    result["warnings"] = warnings
    result["skew_window_us"] = args.skew_window_us if args.skew_window_us else 0.0
    result["glitch_filter_us"] = args.glitch_us if args.glitch_us else 0.0
    return result


def parse(parser):
    parser.add_argument("--device", type=int, default=0, help="设备序号，默认0")
    commands = parser.add_subparsers(dest="command", required=True)

    snapshot = commands.add_parser("snapshot", help="抓取一小段并报告八路当前电平")
    snapshot.add_argument("--rate", type=int, default=1000000, help="采样率 S/s，默认1M")
    snapshot.add_argument("--samples", type=int, default=2048, help="目标样本数，默认2048")

    stream = commands.add_parser("stream", help="连续采样并分析时序，最高1 MS/s")
    stream.add_argument("--rate", type=int, default=500000, help="采样率 S/s，默认500k")
    stream.add_argument("--seconds", type=float, default=2.0, help="采集时长秒，默认2")
    stream.add_argument("--max-samples", type=int, default=10000000,
                        help="样本上限，默认10000000；分析是增量进行的")
    stream.add_argument("--glitch-us", type=float, default=0.0,
                        help="抑制短于该宽度的脉冲，单位微秒；默认关闭")
    stream.add_argument("--skew-window-us", type=float, default=0.0,
                        help="skew 配对的边沿时间窗，单位微秒；默认约2个采样周期")
    stream.add_argument("--output", type=Path, help="同时把 JSON 写入该文件")

    burst = commands.add_parser("burst", help="定长高速采集并分析，最高25 MS/s")
    burst.add_argument("--rate", type=int, default=25000000, help="采样率 S/s，默认25M")
    burst.add_argument("--samples", type=int, default=BURST_MAX_SAMPLES,
                       help="点数，默认262144，必须是8的倍数")
    burst.add_argument("--glitch-us", type=float, default=0.0,
                       help="抑制短于该宽度的脉冲，单位微秒；默认关闭")
    burst.add_argument("--skew-window-us", type=float, default=0.0,
                       help="skew 配对的边沿时间窗，单位微秒；默认约2个采样周期")
    burst.add_argument("--output", type=Path, help="同时把 JSON 写入该文件")

    commands.add_parser("status", help="只读取固件侧流式状态")
    return parser


def main():
    parser = parse(argparse.ArgumentParser(description=__doc__))
    args = parser.parse_args()
    if args.command in ("snapshot", "stream"):
        if not STREAM_MIN_RATE <= args.rate <= STREAM_MAX_RATE:
            parser.error(f"rate 需为 {STREAM_MIN_RATE}～{STREAM_MAX_RATE} S/s")
    if args.command == "snapshot" and args.samples <= 0:
        parser.error("samples 必须大于0")
    if args.command == "stream":
        if args.seconds <= 0:
            parser.error("seconds 必须大于0")
        if args.max_samples <= 0:
            parser.error("max-samples 必须大于0")
    if args.command == "burst":
        if not 2000 <= args.rate <= BURST_MAX_RATE:
            parser.error(f"rate 需为 2000～{BURST_MAX_RATE} S/s")
        if not 0 < args.samples <= BURST_MAX_SAMPLES or args.samples % 8:
            parser.error(f"samples 需为8的倍数且不超过 {BURST_MAX_SAMPLES}")
    if args.command in ("stream", "burst"):
        if args.glitch_us < 0:
            parser.error("glitch-us 不能为负数")
        if args.skew_window_us < 0:
            parser.error("skew-window-us 不能为负数")

    client, transport = open_client(args.device)
    try:
        if args.command == "status":
            print(json.dumps(decode_stream_status(client.request(LOGIC_STREAM_STATUS)),
                             ensure_ascii=False, indent=2))
            return
        if args.command == "stream":
            result = run_stream(client, args)
        elif args.command == "snapshot":
            result = run_snapshot(client, args)
        else:
            result = run_burst(client, args)
        text = json.dumps(result, ensure_ascii=False, indent=2)
        print(text)
        if args.output is not None:
            args.output.write_text(text, encoding="utf-8")
    finally:
        client.transport.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
