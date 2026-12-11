"""发现设备、读取状态、共享数据并保存串口日志及八路采集数据。"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

if __package__:
    from .probe_client import Client, decode_uart_event
    from .logic_capture import CaptureSession, save_capture
    from .usb_transport import USB, list_devices
    from .data_server import DataServer, SharedData
else:
    from probe_client import Client, decode_uart_event
    from logic_capture import CaptureSession, save_capture
    from usb_transport import USB, list_devices
    from data_server import DataServer, SharedData


def share_data(client, port):
    shared = SharedData()
    shared.set_device(client.info())
    shared.set_status(client.status())

    def collect(frame):
        _, data = decode_uart_event(frame)
        shared.append_log(frame.channel, data)

    client.on_event = collect
    server = DataServer(shared, port=port)
    try:
        client.set_log_stream(True)
        print(json.dumps({"host": "127.0.0.1", "port": server.server_address[1]}), flush=True)
        next_status = time.monotonic() + 1
        try:
            while True:
                if time.monotonic() >= next_status:
                    shared.set_status(client.status())
                    next_status = time.monotonic() + 1
                else:
                    client.poll_events()
        except KeyboardInterrupt:
            pass
    finally:
        try:
            client.set_log_stream(False)
        finally:
            server.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, default=0, help="设备序号，默认0")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "info", "status"):
        commands.add_parser(name)
    uart = commands.add_parser("uart-config", help="配置目标串口接收")
    uart.add_argument("--channel", type=int, choices=(0, 1), default=0)
    uart.add_argument("--baud", type=int, default=100000)
    uart.add_argument("--disable", action="store_true")
    logs = commands.add_parser("log")
    logs.add_argument("--seconds", type=float, default=10)
    logs.add_argument("--output", type=Path, default=Path("uart.bin"))
    logs.add_argument("--channel", type=int, choices=(0, 1), default=0)
    capture = commands.add_parser("capture")
    capture.add_argument("--rate", type=int, default=1000000)
    capture.add_argument("--samples", type=int, default=65536)
    capture.add_argument("--output", type=Path, default=Path("capture.bin"))
    sharing = commands.add_parser("share", help="在本机 TCP 端口共享设备信息和串口日志")
    sharing.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.command == "log" and args.seconds <= 0:
        parser.error("seconds必须大于0")
    if args.command == "share" and not 1024 <= args.port <= 65535:
        parser.error("端口范围为1024～65535")
    if args.command == "capture" and (not 2000 <= args.rate <= 25000000 or
                                       not 0 < args.samples <= 262144 or args.samples % 8):
        parser.error("rate需为2000~25000000，samples需为8的倍数且不超过262144")
    paths = list_devices()
    if args.command == "list":
        print(json.dumps(paths, ensure_ascii=False, indent=2))
        return
    if not 0 <= args.device < len(paths):
        raise RuntimeError("未发现指定设备，请检查原生USB连接；Windows 需确认 WinUSB 驱动绑定")
    with USB(paths[args.device]) as transport:
        client = Client(transport)
        if args.command == "info":
            print(json.dumps(client.info(), indent=2))
        elif args.command == "status":
            print(json.dumps(client.status(), indent=2))
        elif args.command == "uart-config":
            client.configure_uart(args.channel, not args.disable, args.baud)
            print(json.dumps(client.status(), indent=2))
        elif args.command == "share":
            share_data(client, args.port)
        elif args.command == "log":
            session = {"device": client.info(), "initial_status": client.status(),
                       "channel": args.channel, "timestamp_kind": "主循环出队时间"}
            if not session["initial_status"]["uart"][args.channel]["enabled"]:
                raise RuntimeError("所选UART未启用，默认仅启用通道0的GP5")
            with args.output.open("wb") as raw, Path(str(args.output) + ".jsonl").open("w", encoding="utf-8") as metadata:
                def save(frame):
                    if frame.channel != args.channel:
                        return
                    record, data = decode_uart_event(frame)
                    record["file_offset"] = raw.tell()
                    raw.write(data)
                    metadata.write(json.dumps(record) + "\n")
                client.on_event = save
                client.set_log_stream(True)
                deadline = time.monotonic() + args.seconds
                try:
                    while time.monotonic() < deadline:
                        client.poll_events()
                finally:
                    client.set_log_stream(False)
                session["final_status"] = client.status()
                print(json.dumps(session["final_status"], indent=2))
            with args.output.open("rb") as raw:
                session["sha256"] = hashlib.file_digest(raw, "sha256").hexdigest()
            Path(str(args.output) + ".meta.json").write_text(json.dumps(session, ensure_ascii=False, indent=2), encoding="utf-8")
        elif args.command == "capture":
            session = CaptureSession(client, args.rate, args.samples)
            try:
                while session.result is None:
                    session.step()
                    if session.current["state"] == 1:
                        time.sleep(0.02)
                save_capture(session.result, args.output)
                print(json.dumps(session.result.capture, indent=2))
            finally:
                if session.result is None and not session.cancelled:
                    session.cancel()



if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
