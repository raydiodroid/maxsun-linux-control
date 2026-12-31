"""MAXSUN View onboard 3.4" LCD USB HID driver (0416:5021 Maxsun USB_HID).

Protocol reverse-engineered from official MAXSUN_View.exe (V2.0.0.4):
  - Interface 0 (input0): 64-byte Interrupt OUT/IN command & ACK channel
  - Interface 1 (input1): 1024-byte Interrupt OUT bulk media channel
  - Unnumbered HID reports: every hidraw write prepends Report ID byte 0x00
    (65 bytes on input0, 1025 bytes on input1).
  - Real-time JPEG / Sync JPEG / Sync ARGB32 overlay resolution: 412 x 960.
  - Firmware update opcode (cmd=0x02, sub=0x04) is unconditionally blocked for safety.
"""

from __future__ import annotations

import io
import struct
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from . import PID_MAXSUN_VIEW, VID_NUVOTON
from .hidraw import (
    HidDeviceInfo,
    HidTransport,
    LinuxHidrawTransport,
    discover_hidraw_devices,
)
from .renderer import DEFAULT_HEIGHT, DEFAULT_WIDTH

CMD_REPORT_SIZE = 64
DATA_CHUNK_SIZE = 1024

# Verified opcodes from USBProtocol (MAXSUN_View.exe V2.0.0.4)
CMD_DEVICE_STATE = 0x01
CMD_FLASH_MEDIA = 0x02  # sub=0x04 is FW update (FORBIDDEN); sub=0x01..0x03/0x05 is H.264/JPG
CMD_SYNC_JPG = 0x03
CMD_SYNC_PNG = 0x04
CMD_SCREEN_OPEN = 0x07
CMD_SCREEN_CLOSE = 0x08
CMD_SCREEN_RESET = 0x0A
CMD_SCREEN_LIGHT = 0x0C
CMD_VIDEO_HTXT = 0x0D
CMD_REAL_JPG = 0x0E
CMD_SCREEN_CLEAR = 0x0F
CMD_SLEEP_PLAY = 0x10
CMD_CHECK_SELF = 0x11

ACK_SYNC_JPG_DONE = 0xA3
ACK_MEDIA_DONE = 0xA2
ACK_HTXT_DONE = 0xAD
ACK_SYNC_PNG_READY = 0xBE

SUBTYPE_FW_UPDATE_FORBIDDEN = 0x04


class MaxsunViewSafetyError(ValueError):
    """Raised if a caller attempts to emit a forbidden firmware-flashing packet."""


@dataclass(frozen=True)
class ViewDeviceState:
    """Decoded response from CMD_DEVICE_STATE (0x01 0x01 0x00 0x80)."""

    raw: bytes
    header_valid: bool
    mode: int
    firmware_version: int
    status_b9: int
    status_b10: int
    media_checksum: int
    ready_b19: int

    @property
    def is_ready(self) -> bool:
        return self.header_valid and self.status_b9 == 0 and self.status_b10 == 0 and self.ready_b19 == 1


def calc_pack_count(size: int) -> int:
    """Number of 1024-byte packets needed to transmit `size` bytes."""
    if size <= 0:
        return 0
    return (size + DATA_CHUNK_SIZE - 1) // DATA_CHUNK_SIZE


def calc_byte_checksum(payload: bytes) -> int:
    """Unsigned 32-bit sum of all bytes, matching USBProtocol::calcFileChecksum."""
    return sum(payload) & 0xFFFFFFFF


def _build_cmd_header(opcode: int, body: bytes = b"") -> bytes:
    if opcode == CMD_FLASH_MEDIA and len(body) >= 1 and body[0] == SUBTYPE_FW_UPDATE_FORBIDDEN:
        raise MaxsunViewSafetyError(
            "Firmware flashing command (0x02 sub 0x04) is permanently disabled for hardware safety."
        )
    buf = bytearray(CMD_REPORT_SIZE)
    buf[0] = opcode & 0xFF
    buf[1] = 0x01
    buf[2] = 0x00
    buf[3] = 0x80
    if body:
        if 4 + len(body) > CMD_REPORT_SIZE:
            raise ValueError(f"Command body too large: {len(body)} bytes")
        buf[4 : 4 + len(body)] = body
    return bytes(buf)


def build_device_state_frame() -> bytes:
    return _build_cmd_header(CMD_DEVICE_STATE)


def build_screen_open_frame() -> bytes:
    return _build_cmd_header(CMD_SCREEN_OPEN, b"\x01")


def build_screen_close_frame() -> bytes:
    return _build_cmd_header(CMD_SCREEN_CLOSE, b"\x01")


def build_screen_reset_frame() -> bytes:
    return _build_cmd_header(CMD_SCREEN_RESET, b"\x01")


def build_screen_clear_frame() -> bytes:
    return _build_cmd_header(CMD_SCREEN_CLEAR)


def build_screen_brightness_frame(percent: int) -> bytes:
    if not 0 <= percent <= 100:
        raise ValueError(f"Brightness percent must be 0..100, got {percent}")
    return _build_cmd_header(CMD_SCREEN_LIGHT, bytes([percent]))


def build_sleep_play_frame(enabled: bool) -> bytes:
    return _build_cmd_header(CMD_SLEEP_PLAY, bytes([1 if enabled else 0]))


def build_check_self_frame(enabled: bool) -> bytes:
    return _build_cmd_header(CMD_CHECK_SELF, bytes([1 if enabled else 0]))


def build_real_jpg_header(jpeg_bytes: bytes) -> bytes:
    """Build 64-byte header for CMD_REAL_JPG (0x0E) live JPEG streaming."""
    body = struct.pack(
        "<III",
        calc_pack_count(len(jpeg_bytes)),
        calc_byte_checksum(jpeg_bytes),
        len(jpeg_bytes),
    )
    return _build_cmd_header(CMD_REAL_JPG, body)


def build_sync_jpg_header(jpeg_bytes: bytes, slot: int = 0) -> bytes:
    """Build 64-byte header for CMD_SYNC_JPG (0x03) synced static JPEG."""
    if not 0 <= slot <= 5:
        raise ValueError(f"slot must be 0..5, got {slot}")
    body = struct.pack(
        "<BIII",
        slot,
        calc_pack_count(len(jpeg_bytes)),
        calc_byte_checksum(jpeg_bytes),
        len(jpeg_bytes),
    )
    return _build_cmd_header(CMD_SYNC_JPG, body)


def build_sync_png_header(argb_bytes: bytes) -> bytes:
    """Build 64-byte header for CMD_SYNC_PNG (0x04) raw ARGB32 overlay buffer."""
    body = struct.pack(
        "<III",
        calc_pack_count(len(argb_bytes)),
        calc_byte_checksum(argb_bytes),
        len(argb_bytes),
    )
    return _build_cmd_header(CMD_SYNC_PNG, body)


def parse_device_state(response: bytes) -> ViewDeviceState:
    """Parse 64-byte device state reply (accepting optional leading 0x00 report ID)."""
    data = response[1:] if len(response) == 65 and response[0] == 0x00 else response
    if len(data) < 20:
        return ViewDeviceState(
            raw=bytes(response),
            header_valid=False,
            mode=0,
            firmware_version=0,
            status_b9=0xFF,
            status_b10=0xFF,
            media_checksum=0,
            ready_b19=0,
        )
    header_valid = data[0:4] == b"\x01\x01\x00\x80"
    media_checksum = struct.unpack_from("<I", data, 14)[0]
    return ViewDeviceState(
        raw=bytes(data[:CMD_REPORT_SIZE]),
        header_valid=header_valid,
        mode=data[4],
        firmware_version=data[5],
        status_b9=data[9],
        status_b10=data[10],
        media_checksum=media_checksum,
        ready_b19=data[19],
    )


def encode_image_for_view(
    image: Image.Image,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    quality: int = 85,
) -> bytes:
    """Resize/convert a Pillow Image to baseline RGB JPEG matching MAXSUN View expectations."""
    rgb = image.convert("RGB")
    if rgb.size != (width, height):
        rgb = rgb.resize((width, height), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, progressive=False, optimize=False)
    return buf.getvalue()


def iter_data_chunks(payload: bytes) -> list[bytes]:
    """Split payload into exact 1024-byte zero-padded chunks matching USBHidApi::slot_usbSendData."""
    if not payload:
        return []
    chunks: list[bytes] = []
    for offset in range(0, len(payload), DATA_CHUNK_SIZE):
        part = payload[offset : offset + DATA_CHUNK_SIZE]
        if len(part) < DATA_CHUNK_SIZE:
            part = part + bytes(DATA_CHUNK_SIZE - len(part))
        chunks.append(part)
    return chunks


def find_maxsun_view_interfaces(
    sysfs_root: Path = Path("/sys/class/hidraw"),
) -> tuple[HidDeviceInfo | None, HidDeviceInfo | None]:
    """Locate (control_64b_iface, bulk_1024b_iface) for 0416:5021 Maxsun USB_HID."""
    devs = discover_hidraw_devices(vid=VID_NUVOTON, pid=PID_MAXSUN_VIEW, sysfs_root=sysfs_root)
    ctrl: HidDeviceInfo | None = None
    bulk: HidDeviceInfo | None = None
    for d in devs:
        if d.descriptor.output_bytes == CMD_REPORT_SIZE or d.interface == "input0":
            ctrl = d
        elif d.descriptor.output_bytes == DATA_CHUNK_SIZE or d.interface == "input1":
            bulk = d
    return (ctrl, bulk)


class MaxsunViewController:
    """High-level controller for the MAXSUN View 3.4\" onboard display (0416:5021)."""

    def __init__(
        self,
        ctrl_transport: HidTransport,
        bulk_transport: HidTransport | None = None,
        inter_header_delay_s: float = 0.002,
    ) -> None:
        self._ctrl = ctrl_transport
        self._bulk = bulk_transport
        self._inter_header_delay_s = inter_header_delay_s

    @classmethod
    def open_default(cls) -> MaxsunViewController:
        ctrl_info, bulk_info = find_maxsun_view_interfaces()
        if ctrl_info is None:
            raise FileNotFoundError(
                f"MAXSUN View control interface ({VID_NUVOTON:04x}:{PID_MAXSUN_VIEW:04x} input0) not found."
            )
        ctrl = LinuxHidrawTransport(ctrl_info.path)
        bulk = LinuxHidrawTransport(bulk_info.path) if bulk_info is not None else None
        return cls(ctrl, bulk)

    def __enter__(self) -> MaxsunViewController:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._ctrl.close()
        if self._bulk is not None:
            self._bulk.close()

    def _write_cmd(self, frame_64: bytes) -> None:
        if len(frame_64) != CMD_REPORT_SIZE:
            raise ValueError(f"Expected {CMD_REPORT_SIZE}-byte command frame, got {len(frame_64)}")
        if frame_64[0] == CMD_FLASH_MEDIA and frame_64[4] == SUBTYPE_FW_UPDATE_FORBIDDEN:
            raise MaxsunViewSafetyError("Refusing to send firmware update command.")
        # Prepend Report ID 0x00 for unnumbered HID report (matching USBHidApi::setData)
        self._ctrl.write(b"\x00" + frame_64)

    def _read_ack(self, timeout_ms: int = 1000) -> bytes:
        return self._ctrl.read(CMD_REPORT_SIZE + 1, timeout_ms=timeout_ms)

    def _stream_bulk(self, payload: bytes) -> int:
        if self._bulk is None:
            raise RuntimeError("MAXSUN View bulk interface (input1 / 1024B) is not open.")
        chunks = iter_data_chunks(payload)
        for chunk in chunks:
            self._bulk.write(b"\x00" + chunk)
        return len(chunks)

    def query_state(self, timeout_ms: int = 1000) -> ViewDeviceState:
        """Send read-only CMD_DEVICE_STATE query and parse device status/firmware version."""
        self._write_cmd(build_device_state_frame())
        resp = self._read_ack(timeout_ms=timeout_ms)
        return parse_device_state(resp)

    def screen_on(self, wait_ack: bool = True) -> bytes:
        self._write_cmd(build_screen_open_frame())
        return self._read_ack() if wait_ack else b""

    def screen_off(self, wait_ack: bool = True) -> bytes:
        self._write_cmd(build_screen_close_frame())
        return self._read_ack() if wait_ack else b""

    def screen_reset(self) -> None:
        self._write_cmd(build_screen_reset_frame())

    def clear_overlay(self, wait_ack: bool = True) -> bytes:
        self._write_cmd(build_screen_clear_frame())
        return self._read_ack() if wait_ack else b""

    def set_brightness(self, percent: int, wait_ack: bool = True) -> bytes:
        self._write_cmd(build_screen_brightness_frame(percent))
        return self._read_ack() if wait_ack else b""

    def set_sleep_play(self, enabled: bool, wait_ack: bool = True) -> bytes:
        self._write_cmd(build_sleep_play_frame(enabled))
        return self._read_ack() if wait_ack else b""

    def send_realtime_jpeg(self, jpeg_bytes: bytes) -> int:
        """Push a live JPEG frame via CMD_REAL_JPG (0x0E) without writing flash."""
        hdr = build_real_jpg_header(jpeg_bytes)
        self._write_cmd(hdr)
        if self._inter_header_delay_s > 0:
            time.sleep(self._inter_header_delay_s)
        return self._stream_bulk(jpeg_bytes)

    def send_realtime_image(
        self,
        image: Image.Image,
        quality: int = 85,
        width: int = DEFAULT_WIDTH,
        height: int = DEFAULT_HEIGHT,
    ) -> int:
        """Encode a Pillow image as 412x960 baseline JPEG and push it live to the LCD."""
        jpeg_bytes = encode_image_for_view(image, width=width, height=height, quality=quality)
        return self.send_realtime_jpeg(jpeg_bytes)

    def send_sync_jpeg(self, jpeg_bytes: bytes, slot: int = 0, timeout_ms: int = 2000) -> tuple[int, bytes]:
        """Upload a synced JPEG via CMD_SYNC_JPG (0x03) with header ACK handshake."""
        hdr = build_sync_jpg_header(jpeg_bytes, slot=slot)
        self._write_cmd(hdr)
        ack1 = self._read_ack(timeout_ms=timeout_ms)
        if not ack1:
            raise TimeoutError("Timed out waiting for CMD_SYNC_JPG header ACK on input0")
        chunks = self._stream_bulk(jpeg_bytes)
        ack2 = self._read_ack(timeout_ms=timeout_ms)
        return (chunks, ack2)
