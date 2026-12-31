"""Pure-Python Linux /dev/hidraw transport, sysfs discovery, and HID report descriptor parser."""

from __future__ import annotations

import errno
import fcntl
import os
import select
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


# Linux HIDRAW ioctl constants (from <linux/hidraw.h>)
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


def hidioc_sfeature(length: int) -> int:
    return _ioc(_IOC_WRITE | _IOC_READ, ord("H"), 0x06, length)


def hidioc_gfeature(length: int) -> int:
    return _ioc(_IOC_WRITE | _IOC_READ, ord("H"), 0x07, length)


@dataclass(frozen=True)
class HidDescriptorSummary:
    """Decoded summary of a USB HID Report Descriptor."""

    usage_page: int | None = None
    usage: int | None = None
    report_ids: tuple[int, ...] = ()
    input_bytes: int = 0
    output_bytes: int = 0
    feature_bytes: int = 0
    raw_hex: str = ""


def parse_hid_report_descriptor(desc: bytes) -> HidDescriptorSummary:
    """Parse key global/local/main items from a standard USB HID report descriptor."""
    i = 0
    usage_page: int | None = None
    first_usage_page: int | None = None
    first_usage: int | None = None
    report_size = 0
    report_count = 0
    report_ids: list[int] = []
    input_bits = 0
    output_bits = 0
    feature_bits = 0

    n = len(desc)
    while i < n:
        prefix = desc[i]
        i += 1
        if prefix == 0xFE:  # Long item
            if i + 1 >= n:
                break
            data_size = desc[i]
            i += 2 + data_size
            continue

        size_code = prefix & 0x03
        data_size = 4 if size_code == 3 else size_code
        item_type = (prefix >> 2) & 0x03  # 0=Main, 1=Global, 2=Local
        tag = (prefix >> 4) & 0x0F

        if i + data_size > n:
            break
        raw = desc[i : i + data_size]
        i += data_size
        val = int.from_bytes(raw, "little", signed=False) if raw else 0

        if item_type == 1:  # Global
            if tag == 0x0:  # Usage Page
                usage_page = val
                if first_usage_page is None:
                    first_usage_page = val
            elif tag == 0x7:  # Report Size (bits)
                report_size = val
            elif tag == 0x8:  # Report ID
                if val not in report_ids:
                    report_ids.append(val)
            elif tag == 0x9:  # Report Count
                report_count = val
        elif item_type == 2:  # Local
            if tag == 0x0 and first_usage is None:  # Usage
                first_usage = val
        elif item_type == 0:  # Main
            bits = report_size * report_count
            if tag == 0x8:  # Input
                input_bits += bits
            elif tag == 0x9:  # Output
                output_bits += bits
            elif tag == 0xB:  # Feature
                feature_bits += bits

    return HidDescriptorSummary(
        usage_page=first_usage_page if first_usage_page is not None else usage_page,
        usage=first_usage,
        report_ids=tuple(report_ids),
        input_bytes=(input_bits + 7) // 8,
        output_bytes=(output_bits + 7) // 8,
        feature_bytes=(feature_bits + 7) // 8,
        raw_hex=desc.hex(),
    )


@dataclass(frozen=True)
class HidDeviceInfo:
    """Discovered Linux hidraw device metadata from sysfs."""

    path: str
    vid: int
    pid: int
    name: str
    phys: str
    uniq: str
    interface: str
    descriptor: HidDescriptorSummary

    @property
    def vid_pid(self) -> str:
        return f"{self.vid:04x}:{self.pid:04x}"


class HidTransport(Protocol):
    """Abstract HID report transport (real Linux /dev/hidraw or test mock)."""

    def write(self, data: bytes) -> int: ...

    def read(self, size: int, timeout_ms: int = 1000) -> bytes: ...

    def send_feature_report(self, data: bytes) -> int: ...

    def get_feature_report(self, report_id: int, size: int) -> bytes: ...

    def close(self) -> None: ...


class LinuxHidrawTransport:
    """Direct non-blocking-capable Linux /dev/hidraw transport using stdlib only."""

    def __init__(self, device_path: str) -> None:
        self.device_path = device_path
        try:
            self._fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
        except PermissionError as exc:
            raise PermissionError(
                f"Permission denied opening {device_path}. "
                "Install udev/60-maxsun-linux-control.rules or run with appropriate hidraw permissions."
            ) from exc

    def __enter__(self) -> LinuxHidrawTransport:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def write(self, data: bytes, timeout_ms: int = 1000) -> int:
        if self._fd < 0:
            raise OSError(errno.EBADF, "HID device is closed")
        deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting to write {len(data)} bytes to {self.device_path}")
            try:
                _, writable, _ = select.select([], [self._fd], [], remaining)
            except InterruptedError:
                continue
            if not writable:
                raise TimeoutError(f"Timed out waiting to write {len(data)} bytes to {self.device_path}")
            try:
                written = os.write(self._fd, data)
            except (BlockingIOError, InterruptedError):
                time.sleep(0.002)
                continue
            if written != len(data):
                raise OSError(f"Short HID write on {self.device_path}: {written}/{len(data)} bytes")
            return written

    def read(self, size: int, timeout_ms: int = 1000) -> bytes:
        if self._fd < 0:
            raise OSError(errno.EBADF, "HID device is closed")
        ready, _, _ = select.select([self._fd], [], [], max(0.0, timeout_ms / 1000.0))
        if not ready:
            return b""
        try:
            return os.read(self._fd, size)
        except BlockingIOError:
            return b""

    def send_feature_report(self, data: bytes) -> int:
        if self._fd < 0:
            raise OSError(errno.EBADF, "HID device is closed")
        buf = bytearray(data)
        return fcntl.ioctl(self._fd, hidioc_sfeature(len(buf)), buf, True)

    def get_feature_report(self, report_id: int, size: int) -> bytes:
        if self._fd < 0:
            raise OSError(errno.EBADF, "HID device is closed")
        buf = bytearray(size)
        buf[0] = report_id & 0xFF
        fcntl.ioctl(self._fd, hidioc_gfeature(size), buf, True)
        return bytes(buf)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


@dataclass
class MockHidTransport:
    """In-memory mock HID transport for deterministic offline protocol testing."""

    responses: list[bytes] = field(default_factory=list)
    written: list[bytes] = field(default_factory=list)
    feature_sent: list[bytes] = field(default_factory=list)
    feature_responses: dict[int, bytes] = field(default_factory=dict)
    closed: bool = False

    def write(self, data: bytes) -> int:
        if self.closed:
            raise OSError(errno.EBADF, "Mock HID device is closed")
        self.written.append(bytes(data))
        return len(data)

    def read(self, size: int, timeout_ms: int = 1000) -> bytes:
        if self.closed:
            raise OSError(errno.EBADF, "Mock HID device is closed")
        if not self.responses:
            return b""
        return self.responses.pop(0)[:size]

    def send_feature_report(self, data: bytes) -> int:
        if self.closed:
            raise OSError(errno.EBADF, "Mock HID device is closed")
        self.feature_sent.append(bytes(data))
        return len(data)

    def get_feature_report(self, report_id: int, size: int) -> bytes:
        if self.closed:
            raise OSError(errno.EBADF, "Mock HID device is closed")
        return self.feature_responses.get(report_id, bytes([report_id]) + bytes(size - 1))[:size]

    def close(self) -> None:
        self.closed = True


def _parse_uevent(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def discover_hidraw_devices(
    vid: int | None = None,
    pid: int | None = None,
    sysfs_root: Path = Path("/sys/class/hidraw"),
) -> list[HidDeviceInfo]:
    """Enumerate Linux hidraw devices from sysfs without requiring open() permissions."""
    if not sysfs_root.exists():
        return []

    devices: list[HidDeviceInfo] = []
    for entry in sorted(sysfs_root.iterdir(), key=lambda p: p.name):
        if not entry.name.startswith("hidraw"):
            continue
        uevent_path = entry / "device" / "uevent"
        if not uevent_path.exists():
            continue
        try:
            uevent = _parse_uevent(uevent_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue

        hid_id = uevent.get("HID_ID", "")
        parts = hid_id.split(":")
        if len(parts) != 3:
            continue
        try:
            dev_vid = int(parts[1], 16)
            dev_pid = int(parts[2], 16)
        except ValueError:
            continue

        if vid is not None and dev_vid != vid:
            continue
        if pid is not None and dev_pid != pid:
            continue

        phys = uevent.get("HID_PHYS", "")
        interface = phys.rsplit("/", 1)[-1] if "/" in phys else ""
        rdesc_path = entry / "device" / "report_descriptor"
        raw_desc = b""
        if rdesc_path.exists():
            try:
                raw_desc = rdesc_path.read_bytes()
            except OSError:
                raw_desc = b""

        devices.append(
            HidDeviceInfo(
                path=f"/dev/{entry.name}",
                vid=dev_vid,
                pid=dev_pid,
                name=uevent.get("HID_NAME", ""),
                phys=phys,
                uniq=uevent.get("HID_UNIQ", ""),
                interface=interface,
                descriptor=parse_hid_report_descriptor(raw_desc),
            )
        )
    return devices
