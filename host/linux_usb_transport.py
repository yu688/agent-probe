"""Linux 的厂商自定义 Bulk USB 接口，使用系统 libusb（PyUSB 后端）。

接口与 macOS 版本一致，只是后端来自系统 libusb，并额外处理内核驱动解绑。
"""
import os


def _usb():
    # 延迟导入，使协议测试和 Windows/macOS 入口不需要 Linux 的可选依赖。
    try:
        import usb.core
        import usb.util
    except ImportError as error:
        raise OSError("请安装 PyUSB 与系统 libusb："
                      "sudo apt install libusb-1.0-0 && pip install pyusb") from error
    return usb.core, usb.util


def _find(core):
    return core.find(find_all=True,
                     idVendor=int(os.environ.get("AGENT_USB_VID", "0xCAFE"), 0),
                     idProduct=int(os.environ.get("AGENT_USB_PID", "0x40F0"), 0))


def _path(device):
    return f"libusb:{device.bus}:{device.address}"


def list_devices():
    core, _ = _usb()
    return sorted(_path(device) for device in _find(core))


class USB:
    def __init__(self, path):
        self.core, self.util = _usb()
        self.device = None
        self.claimed = False
        self.kernel_driver = False
        for device in _find(self.core):
            if _path(device) == path:
                self.device = device
                break
        if self.device is None:
            raise OSError("设备已断开或地址改变，请重新扫描")
        try:
            config = self.device.get_active_configuration()
            if config.bConfigurationValue != 1:
                self.device.set_configuration(1)
                config = self.device.get_active_configuration()
            interface = config[(0, 0)]
            endpoints = {ep.bEndpointAddress: ep for ep in interface}
            if (interface.bInterfaceClass != 0xFF or
                    any(address not in endpoints or endpoints[address].bmAttributes & 3 != 2
                        for address in (0x01, 0x81))):
                raise OSError("设备接口与 Agent Probe Bulk 协议不匹配")
            # 厂商自定义接口通常没有内核驱动；若发行版自行绑定则先解绑。
            try:
                if self.device.is_kernel_driver_active(0):
                    self.device.detach_kernel_driver(0)
                    self.kernel_driver = True
            except (NotImplementedError, self.core.USBError):
                pass
            self.util.claim_interface(self.device, 0)
            self.claimed = True
        except Exception:
            self.close()
            raise

    def write(self, data):
        if self.device is None:
            raise OSError("USB 会话已关闭")
        count = self.device.write(0x01, data, timeout=200)
        if count != len(data):
            raise OSError("USB 写入不完整，需重新建立会话")

    def read(self):
        if self.device is None:
            raise OSError("USB 会话已关闭")
        try:
            return bytes(self.device.read(0x81, 4096, timeout=200))
        except self.core.USBTimeoutError:
            return b""

    def close(self):
        device, self.device = self.device, None
        if device is not None:
            try:
                if self.claimed:
                    self.util.release_interface(device, 0)
            finally:
                self.claimed = False
                if self.kernel_driver:
                    try:
                        device.attach_kernel_driver(0)
                    except (NotImplementedError, self.core.USBError):
                        pass
                    self.kernel_driver = False
                self.util.dispose_resources(device)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
