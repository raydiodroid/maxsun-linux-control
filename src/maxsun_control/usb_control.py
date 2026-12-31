"""Pure-Python Linux usbdevfs control-transfer transport and sysfs USB discovery.

Uses Linux kernel ioctl USBDEVFS_CONTROL directly on /dev/bus/usb/BBB/DDD with
zero external dependency on libusb or pyusb.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

# Linux ioctl encoding helpers (<asm-generic/ioctl.h>)
_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, ioc_type: int, nr: int, size: int) -> int:
    return (
        (direction << _IOC_DIRSHIFT)
        | (ioc_type << _IOC_TYPESHIFT)
        | (nr << _IOC_NRSHIFT)
        | (size << _IOC_SIZESHIFT)
    )


class _UsbdevfsCtrlTransfer(ctypes.Structure):
    """Exact ABI match for struct usbdevfs_ctrltransfer in <linux/usbdevice_fs.h>."""

    _fields_ = [
        ("bRequestType", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
        ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


USBDEVFS_CONTROL = _ioc(_IOC_READ | _IOC_WRITE, ord("U"), 0, ctypes.sizeof(_UsbdevfsCtrlTransfer))
USBDEVFS_CLAIMINTERFACE = _ioc(_IOC_READ, ord("U"), 15, ctypes.sizeof(ctypes.c_uint))
USBDEVFS_RELEASEINTERFACE = _ioc(_IOC_READ, ord("U"), 16, ctypes.sizeof(ctypes.c_uint))


@dataclass(frozen=True)
class UsbDeviceInfo:
    """Discovered Linux USB device metadata from /sys/bus/usb/devices."""

    dev_path: str
    sysfs_name: str
    busnum: int
    devnum: int
    vid: int
    pid: int
    manufacturer: str
    product: str
    serial: str
    num_interfaces: int

    @property
    def vid_pid(self) -> str:
        return f"{self.vid:04x}:{self.pid:04x}"


def _read_sysfs_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def discover_usb_devices(
    vid: int | None = None,
    pid: int | None = None,
    sysfs_root: str | Path = "/sys/bus/usb/devices",
    dev_root: str | Path = "/dev/bus/usb",
) -> list[UsbDeviceInfo]:
    """Enumerate USB devices from Linux sysfs without requiring libusb."""
    root = Path(sysfs_root)
    if not root.exists():
        return []

    found: list[UsbDeviceInfo] = []
    for entry in sorted(root.iterdir()):
        vid_text = _read_sysfs_text(entry / "idVendor")
        pid_text = _read_sysfs_text(entry / "idProduct")
        if not vid_text or not pid_text:
            continue
        try:
            dev_vid = int(vid_text, 16)
            dev_pid = int(pid_text, 16)
            busnum = int(_read_sysfs_text(entry / "busnum"))
            devnum = int(_read_sysfs_text(entry / "devnum"))
        except ValueError:
            continue

        if vid is not None and dev_vid != vid:
            continue
        if pid is not None and dev_pid != pid:
            continue

        num_if_text = _read_sysfs_text(entry / "bNumInterfaces")
        try:
            num_if = int(num_if_text)
        except ValueError:
            num_if = 0

        dev_path = str(Path(dev_root) / f"{busnum:03d}" / f"{devnum:03d}")
        found.append(
            UsbDeviceInfo(
                dev_path=dev_path,
                sysfs_name=entry.name,
                busnum=busnum,
                devnum=devnum,
                vid=dev_vid,
                pid=dev_pid,
                manufacturer=_read_sysfs_text(entry / "manufacturer"),
                product=_read_sysfs_text(entry / "product"),
                serial=_read_sysfs_text(entry / "serial"),
                num_interfaces=num_if,
            )
        )
    return found


class UsbControlTransport(Protocol):
    """Abstract USB Endpoint 0 Control Transfer transport."""

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = 1000,
    ) -> bytes: ...

    def control_out(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        data: bytes,
        timeout_ms: int = 1000,
    ) -> int: ...

    def close(self) -> None: ...


class LinuxUsbControlTransport:
    """Direct Linux /dev/bus/usb/BBB/DDD control transfer transport."""

    def __init__(self, dev_path: str, claim_interface: int | None = None) -> None:
        self.dev_path = dev_path
        self._fd = os.open(dev_path, os.O_RDWR)
        self._claimed_interface: int | None = None
        if claim_interface is not None:
            try:
                intf = ctypes.c_uint(claim_interface)
                fcntl.ioctl(self._fd, USBDEVFS_CLAIMINTERFACE, intf)
                self._claimed_interface = claim_interface
            except OSError:
                os.close(self._fd)
                self._fd = -1
                raise

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = 1000,
    ) -> bytes:
        if length < 0 or length > 0xFFFF:
            raise ValueError(f"Invalid control_in length: {length}")
        buf = ctypes.create_string_buffer(length)
        ctrl = _UsbdevfsCtrlTransfer(
            bRequestType=bm_request_type & 0xFF,
            bRequest=b_request & 0xFF,
            wValue=w_value & 0xFFFF,
            wIndex=w_index & 0xFFFF,
            wLength=length,
            timeout=timeout_ms,
            data=ctypes.addressof(buf) if length > 0 else 0,
        )
        n = fcntl.ioctl(self._fd, USBDEVFS_CONTROL, ctrl)
        return bytes(buf.raw[:n])

    def control_out(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        data: bytes,
        timeout_ms: int = 1000,
    ) -> int:
        if len(data) > 0xFFFF:
            raise ValueError(f"Invalid control_out length: {len(data)}")
        buf = ctypes.create_string_buffer(data, len(data)) if data else None
        ctrl = _UsbdevfsCtrlTransfer(
            bRequestType=bm_request_type & 0xFF,
            bRequest=b_request & 0xFF,
            wValue=w_value & 0xFFFF,
            wIndex=w_index & 0xFFFF,
            wLength=len(data),
            timeout=timeout_ms,
            data=ctypes.addressof(buf) if buf is not None else 0,
        )
        return int(fcntl.ioctl(self._fd, USBDEVFS_CONTROL, ctrl))

    def close(self) -> None:
        if self._fd >= 0:
            if self._claimed_interface is not None:
                try:
                    intf = ctypes.c_uint(self._claimed_interface)
                    fcntl.ioctl(self._fd, USBDEVFS_RELEASEINTERFACE, intf)
                except OSError:
                    pass
                self._claimed_interface = None
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> "LinuxUsbControlTransport":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


@dataclass
class RecordedControlTransfer:
    """Recorded USB control transfer for offline testing."""

    direction: str  # "IN" or "OUT"
    bm_request_type: int
    b_request: int
    w_value: int
    w_index: int
    data: bytes


@dataclass
class MockUsbControlTransport:
    """In-memory ENE-style register-space mock for offline testing."""

    memory: bytearray = field(default_factory=lambda: bytearray(0x10000))
    transfers: list[RecordedControlTransfer] = field(default_factory=list)
    closed: bool = False

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = 1000,
    ) -> bytes:
        addr = ((w_value & 0xFFFF) << 16) | (w_index & 0xFFFF)
        if addr + length > len(self.memory):
            raise IndexError(f"Mock register read out of range: 0x{addr:04x}+{length}")
        out = bytes(self.memory[addr : addr + length])
        self.transfers.append(
            RecordedControlTransfer("IN", bm_request_type, b_request, w_value, w_index, out)
        )
        return out

    def control_out(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        data: bytes,
        timeout_ms: int = 1000,
    ) -> int:
        addr = ((w_value & 0xFFFF) << 16) | (w_index & 0xFFFF)
        if addr + len(data) > len(self.memory):
            raise IndexError(f"Mock register write out of range: 0x{addr:04x}+{len(data)}")
        self.memory[addr : addr + len(data)] = data
        self.transfers.append(
            RecordedControlTransfer("OUT", bm_request_type, b_request, w_value, w_index, bytes(data))
        )
        return len(data)

    def close(self) -> None:
        self.closed = True
