"""按主机平台选择 USB 传输层；Windows 继续使用标准库 WinUSB。"""
import sys

if sys.platform == "win32":
    if __package__:
        from .winusb_transport import WinUSB as USB, list_devices
    else:
        from winusb_transport import WinUSB as USB, list_devices
elif sys.platform == "darwin":
    if __package__:
        from .macos_usb_transport import USB, list_devices
    else:
        from macos_usb_transport import USB, list_devices
elif sys.platform.startswith("linux"):
    if __package__:
        from .linux_usb_transport import USB, list_devices
    else:
        from linux_usb_transport import USB, list_devices
else:
    def list_devices():
        raise OSError("当前 USB 传输层支持 Windows、macOS 和 Linux")

    class USB:
        def __init__(self, path):
            raise OSError("当前 USB 传输层支持 Windows、macOS 和 Linux")
