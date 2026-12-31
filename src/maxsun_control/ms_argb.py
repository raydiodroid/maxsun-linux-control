"""MAXSUN ENE MS-ARGB lighting controller driver (0cf2:7750 ENE MS-ARGB).

Implements BOTH:
  1. Primary backend (`EneWinUsbController`):
     Exact SK43.dll / CppWindowsService.exe (MAXSUN Sync 1.1.9) WinUSB register
     protocol over Endpoint 0 USB Control Transfers:
       - ReadRegs:  bmRequestType=0xC0, bRequest=0x81, wValue=addr>>16, wIndex=addr&0xFFFF
       - WriteRegs: bmRequestType=0x40, bRequest=0x80, wValue=addr>>16, wIndex=addr&0xFFFF
       - Probe registers: 0xB500 (5B FW ver), 0x4000 (2B chip/connect), 0xE0A1 (group count),
         0xE0A2 + 2*g (big-endian uint16 LED count per group)
       - Color buffer: 0xE300 + 3 * sum(led_counts[:group]), wire order R, B, G
       - Group control: 0xE020 + group*0x10 (+0x01 effect_id, +0x02 speed, +0x03 dir,
         +0x09 brightness, +0x0F commit=0x01)
     Strict hardware safety guard unconditionally blocks writes outside LED/effect
     registers (0xE020..0xE0FF and 0xE300..0xEFFF), preventing any write to MCU
     flash/reset registers (0xF000..0xFFFF).

  2. Secondary backend (`EneAuraHidController`):
     HID Report ID 0xEC (UsagePage 0xFF72 / Usage 0xA1, 65-byte report) present on
     Interface 1 of 0cf2:7750. Supports read-only 0xEC 0x82 / 0xEC 0xB0 probing and
     Aura-style 0xEC 0x35 / 0xEC 0x36 / 0xEC 0x3F / 0xEC 0x40 lighting commands.
"""

from __future__ import annotations

import colorsys
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from . import PID_MS_ARGB, VID_ENE
from .hidraw import (
    HidDeviceInfo,
    HidTransport,
    LinuxHidrawTransport,
    discover_hidraw_devices,
)
from .usb_control import (
    LinuxUsbControlTransport,
    UsbControlTransport,
    UsbDeviceInfo,
    discover_usb_devices,
)

# SK43.dll WinUSB Control Transfer constants
BM_REQ_VENDOR_IN = 0xC0
BM_REQ_VENDOR_OUT = 0x40
BREQ_READ_REGS = 0x81
BREQ_WRITE_REGS = 0x80
MAX_CONTROL_CHUNK = 0x1000

# Verified SK43.dll register addresses
REG_CHIP_CONNECT = 0x4000
REG_WINUSB_FW_VER = 0xB500
REG_GROUP_BASE = 0xE020
REG_GROUP_STRIDE = 0x10
REG_GROUP_OFF_EFFECT = 0x01
REG_GROUP_OFF_SPEED = 0x02
REG_GROUP_OFF_DIRECTION = 0x03
REG_GROUP_OFF_BRIGHTNESS = 0x09
REG_GROUP_OFF_COMMIT = 0x0F

REG_TOTAL_GROUPS = 0xE0A1
REG_GROUP_LED_COUNTS = 0xE0A2
REG_COLOR_BUFFER_BASE = 0xE300

# Read-only fan telemetry registers (SK43.dll Ec_GetFanRPM / Ec_GetFanDuty)
REG_FAN_RPM_BASE = 0xE800
REG_FAN_DUTY_BASE = 0xE830

# Strict allowlist for register writes: ONLY RGB effect/control & color RAM!
# Explicitly forbids 0xF000..0xFFFF (8051 flash/srow erase/reset) & 0x0000..0xDFFF.
SAFE_WRITE_RANGES: tuple[tuple[int, int], ...] = (
    (0xE020, 0xE0FF),
    (0xE300, 0xEFFF),
)

# Known ENE RGB effect IDs (0x01 verified in CppWindowsService::Apply; others standard ENE)
EFFECT_NAME_TO_ID: dict[str, int] = {
    "off": 0x00,
    "static": 0x01,
    "breathing": 0x02,
    "strobe": 0x03,
    "cycle": 0x04,
    "rainbow": 0x05,
    "rainbow-breathing": 0x06,
    "chase-fade": 0x07,
    "chase": 0x08,
    "flicker": 0x09,
    "chase-rainbow": 0x0A,
    "wave": 0x0B,
}

NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "off": (0, 0, 0),
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "warmwhite": (255, 214, 170),
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "cyan": (0, 212, 255),
    "magenta": (255, 0, 180),
    "purple": (138, 43, 226),
    "yellow": (255, 215, 0),
    "amber": (255, 140, 0),
    "orange": (255, 80, 0),
    "emerald": (46, 229, 157),
    "pink": (255, 105, 180),
}

# Aura / ENE Interface 1 HID constants (Report ID 0xEC, 65 bytes including report ID)
AURA_HID_REPORT_ID = 0xEC
AURA_HID_PACKET_SIZE = 65
AURA_CMD_FIRMWARE = 0x82
AURA_CMD_CONFIG_TABLE = 0xB0
AURA_CMD_EFFECT = 0x35
AURA_CMD_EFFECT_COLOR = 0x36
AURA_CMD_COMMIT = 0x3F
AURA_CMD_DIRECT = 0x40


class MaxsunArgbSafetyError(ValueError):
    """Raised when a register write targets an address outside safe RGB RAM."""


def parse_color(value: str) -> tuple[int, int, int]:
    """Parse a hex RGB color (#RRGGBB / RRGGBB) or common color name."""
    s = value.strip().lower()
    if s in NAMED_COLORS:
        return NAMED_COLORS[s]
    if s.startswith("#"):
        s = s[1:]
    elif s.startswith("0x"):
        s = s[2:]
    if len(s) != 6:
        raise ValueError(f"Expected 6-digit hex color or named color, got {value!r}")
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError as exc:
        raise ValueError(f"Invalid hex color {value!r}") from exc
    return (r, g, b)


def scale_brightness(rgb: tuple[int, int, int], brightness: int) -> tuple[int, int, int]:
    """Scale an (R, G, B) tuple by brightness percentage 0..100."""
    if not 0 <= brightness <= 100:
        raise ValueError(f"Brightness must be 0..100, got {brightness}")
    if brightness == 100:
        return rgb
    return (
        (rgb[0] * brightness) // 100,
        (rgb[1] * brightness) // 100,
        (rgb[2] * brightness) // 100,
    )


def rgb_to_wire_bytes(rgb: tuple[int, int, int], color_order: str = "rbg") -> bytes:
    """Pack a single RGB LED into 3 wire bytes.

    SK43.dll!EneSDKSetColor swizzles input [R, G, B, 0] -> [R, B, G], so 'rbg' is
    the verified default for ENE 6K7750.
    """
    r, g, b = (int(c) & 0xFF for c in rgb)
    order = color_order.lower()
    mapping = {"r": r, "g": g, "b": b}
    if len(order) != 3 or set(order) != {"r", "g", "b"}:
        raise ValueError(f"Invalid color_order {color_order!r}; expected permutation of 'rgb'")
    return bytes((mapping[order[0]], mapping[order[1]], mapping[order[2]]))


def resolve_effect_id(effect: str | int) -> int:
    """Resolve a named effect or numeric byte (0..255) to an ENE effect ID."""
    if isinstance(effect, int):
        if not 0 <= effect <= 0xFF:
            raise ValueError(f"Effect ID must be 0..255, got {effect}")
        return effect
    key = effect.strip().lower()
    if key in EFFECT_NAME_TO_ID:
        return EFFECT_NAME_TO_ID[key]
    try:
        val = int(key, 0)
    except ValueError as exc:
        valid = ", ".join(sorted(EFFECT_NAME_TO_ID))
        raise ValueError(f"Unknown effect {effect!r}. Valid names: {valid} (or 0..255)") from exc
    if not 0 <= val <= 0xFF:
        raise ValueError(f"Effect ID must be 0..255, got {val}")
    return val


def validate_safe_write_range(address: int, length: int) -> None:
    """Enforce that register writes only touch safe LED/effect RAM."""
    if length <= 0:
        raise ValueError(f"Write length must be positive, got {length}")
    end = address + length - 1
    for lo, hi in SAFE_WRITE_RANGES:
        if lo <= address and end <= hi:
            return
    raise MaxsunArgbSafetyError(
        f"Blocked unsafe ENE register write to 0x{address:04X}..0x{end:04X}. "
        f"Only safe RGB ranges {[f'0x{a:04X}..0x{b:04X}' for a, b in SAFE_WRITE_RANGES]} are permitted."
    )


# Software per-LED dynamic flowing light presets (driven smoothly via 0xE300 color RAM)
FLOW_PRESET_NAMES: tuple[str, ...] = (
    "aurora",
    "ocean",
    "rainbow",
    "cyber",
    "temp-flow",
)

_FLOW_PALETTES: dict[str, tuple[tuple[int, int, int], ...]] = {
    # Aurora: pure ice-cyan -> sapphire blue -> aurora purple -> indigo violet
    "aurora": (
        (0, 210, 255),
        (20, 92, 255),
        (145, 38, 255),
        (76, 36, 255),
    ),
    # Ocean wave: deep cobalt -> electric blue -> ice cyan -> moonlit mist
    "ocean": (
        (10, 48, 230),
        (0, 155, 255),
        (0, 235, 255),
        (115, 230, 255),
    ),
    # Cyberpunk neon: ice cyan -> neon magenta -> deep violet -> electric blue
    "cyber": (
        (0, 230, 255),
        (255, 24, 185),
        (115, 22, 255),
        (18, 125, 255),
    ),
}


def _lerp_rgb(
    c0: tuple[int, int, int],
    c1: tuple[int, int, int],
    frac: float,
) -> tuple[int, int, int]:
    f = max(0.0, min(1.0, frac))
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * f)),
        int(round(c0[1] + (c1[1] - c0[1]) * f)),
        int(round(c0[2] + (c1[2] - c0[2]) * f)),
    )


def _sample_cyclic_palette(
    palette: Sequence[tuple[int, int, int]],
    pos: float,
) -> tuple[int, int, int]:
    """Smoothly sample a cyclic RGB palette at normalized phase `pos` (wraps modulo 1.0)."""
    n = len(palette)
    if n == 0:
        return (0, 0, 0)
    if n == 1:
        return palette[0]
    u = (pos % 1.0) * n
    i0 = int(math.floor(u)) % n
    i1 = (i0 + 1) % n
    frac = u - math.floor(u)
    # Cosine ease between stops for silky gradient transitions
    smooth = 0.5 - 0.5 * math.cos(math.pi * frac)
    return _lerp_rgb(palette[i0], palette[i1], smooth)


def _temp_flow_palette_and_speed(
    temp_c: float | None,
) -> tuple[tuple[tuple[int, int, int], ...], float]:
    """Build a tasteful, flowing temperature-reactive palette (never jarring yellow-green).

    <= 56°C: cool aurora (ice-cyan / sapphire / soft violet), 1.0x speed
       68°C: warm load blend (electric violet / coral-pink / cyan shimmer), 1.25x speed
    >= 78°C: high-temp alert pulse (crimson red / hot orange / deep magenta), 1.8x speed
    """
    cool_pal = (
        (0, 218, 255),
        (18, 102, 255),
        (118, 48, 255),
        (0, 196, 255),
    )
    warm_pal = (
        (125, 42, 255),
        (255, 72, 130),
        (255, 118, 45),
        (40, 165, 255),
    )
    hot_pal = (
        (255, 22, 26),
        (255, 92, 10),
        (210, 16, 80),
        (255, 36, 18),
    )
    if temp_c is None or temp_c <= 56.0:
        return cool_pal, 1.0
    if temp_c <= 68.0:
        frac = (temp_c - 56.0) / 12.0
        blended = tuple(_lerp_rgb(a, b, frac) for a, b in zip(cool_pal, warm_pal))
        return blended, 1.0 + 0.25 * frac
    if temp_c < 78.0:
        frac = (temp_c - 68.0) / 10.0
        blended = tuple(_lerp_rgb(a, b, frac) for a, b in zip(warm_pal, hot_pal))
        return blended, 1.25 + 0.55 * frac
    return hot_pal, 1.8


def generate_flow_frame(
    led_counts: Sequence[int],
    phase: float,
    *,
    preset: str = "aurora",
    brightness: int = 75,
    temp_c: float | None = None,
    wavelength_leds: float = 28.0,
    group_phase_step: float = 0.14,
) -> list[list[tuple[int, int, int]]]:
    """Generate one per-LED animation frame for all ARGB groups.

    Uses a fan-friendly spatial wavelength (`wavelength_leds` ~ 20 LEDs) so both
    compact 12-16 LED case fans and long 60+ LED strips show vivid, continuous
    flowing waves rather than uniform color shifts.
    """
    key = preset.strip().lower()
    if key not in FLOW_PRESET_NAMES:
        valid = ", ".join(FLOW_PRESET_NAMES)
        raise ValueError(f"Unknown flow preset {preset!r}. Valid presets: {valid}")
    if not 0 <= brightness <= 100:
        raise ValueError(f"Brightness must be 0..100, got {brightness}")
    wl = max(4.0, float(wavelength_leds))

    palette: Sequence[tuple[int, int, int]] | None = None
    if key == "temp-flow":
        palette, _ = _temp_flow_palette_and_speed(temp_c)
    elif key in _FLOW_PALETTES:
        palette = _FLOW_PALETTES[key]

    groups_out: list[list[tuple[int, int, int]]] = []
    for g_idx, count in enumerate(led_counts):
        g_phase = phase + g_idx * group_phase_step
        leds: list[tuple[int, int, int]] = []
        for led_idx in range(count):
            pos = (led_idx / wl - g_phase) % 1.0
            if key == "rainbow":
                rf, gf, bf = colorsys.hsv_to_rgb(pos, 1.0, 1.0)
                rgb = (int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255)))
            else:
                assert palette is not None
                rgb = _sample_cyclic_palette(palette, pos)
            # Subtle travelling shimmer highlight (+0..18% crest) for fluid depth
            shimmer = 0.84 + 0.16 * (0.5 + 0.5 * math.sin(2.0 * math.pi * (pos * 2.0)))
            eff_br = min(100, int(round(brightness * shimmer)))
            leds.append(scale_brightness(rgb, eff_br))
        groups_out.append(leds)
    return groups_out


def temp_flow_speed_multiplier(temp_c: float | None) -> float:
    """Return flow speed multiplier for `temp-flow` mode given temperature."""
    _, mult = _temp_flow_palette_and_speed(temp_c)
    return mult


def temp_to_argb_color(temp_c: float | None) -> tuple[int, int, int]:
    """Smoothly map GPU/CPU temperature (°C) to an ambient case RGB color.

    <= 40°C: cool cyan (0, 180, 255)
       55°C: emerald   (0, 230, 120)
       70°C: amber     (255, 160, 0)
    >= 82°C: alert red (255, 24, 24)
    """
    if temp_c is None:
        return (0, 180, 255)
    stops: list[tuple[float, tuple[int, int, int]]] = [
        (40.0, (0, 180, 255)),
        (55.0, (0, 230, 120)),
        (70.0, (255, 160, 0)),
        (82.0, (255, 24, 24)),
    ]
    if temp_c <= stops[0][0]:
        return stops[0][1]
    if temp_c >= stops[-1][0]:
        return stops[-1][1]
    for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
        if t0 <= temp_c <= t1:
            frac = (temp_c - t0) / (t1 - t0)
            return (
                int(round(c0[0] + (c1[0] - c0[0]) * frac)),
                int(round(c0[1] + (c1[1] - c0[1]) * frac)),
                int(round(c0[2] + (c1[2] - c0[2]) * frac)),
            )
    return stops[-1][1]


@dataclass(frozen=True)
class EneArgbProbeInfo:
    """Read-only probe snapshot from ENE 6K7750 WinUSB register interface."""

    fw_probe_raw: bytes
    fw_probe_valid: bool
    connect_raw: bytes
    total_groups: int
    group_led_counts: tuple[int, ...]

    @property
    def total_leds(self) -> int:
        return sum(self.group_led_counts)


@dataclass(frozen=True)
class AuraHidProbeInfo:
    """Read-only probe snapshot from Interface 1 HID 0xEC channel."""

    firmware_string: str
    firmware_raw: bytes
    config_table_raw: bytes
    num_argb_headers: int | None = None
    num_fixed_leds: int | None = None


class EneWinUsbController:
    """MAXSUN 0cf2:7750 RGB controller using SK43.dll EP0 USB Control Transfers."""

    def __init__(
        self,
        transport: UsbControlTransport,
        color_order: str = "rbg",
        timeout_ms: int = 1000,
    ) -> None:
        self.transport = transport
        self.color_order = color_order
        self.timeout_ms = timeout_ms
        self._cached_led_counts: tuple[int, ...] | None = None

    @classmethod
    def discover(
        cls,
        sysfs_root: str = "/sys/bus/usb/devices",
        dev_root: str = "/dev/bus/usb",
    ) -> list[UsbDeviceInfo]:
        return discover_usb_devices(
            vid=VID_ENE,
            pid=PID_MS_ARGB,
            sysfs_root=sysfs_root,
            dev_root=dev_root,
        )

    @classmethod
    def open(
        cls,
        dev_path: str | None = None,
        color_order: str = "rbg",
        timeout_ms: int = 1000,
    ) -> "EneWinUsbController":
        if dev_path is None:
            devs = cls.discover()
            if not devs:
                raise FileNotFoundError(
                    f"ENE MS-ARGB USB device ({VID_ENE:04x}:{PID_MS_ARGB:04x}) not found in sysfs"
                )
            dev_path = devs[0].dev_path
        transport = LinuxUsbControlTransport(dev_path)
        return cls(transport, color_order=color_order, timeout_ms=timeout_ms)

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "EneWinUsbController":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read_regs(self, address: int, length: int) -> bytes:
        """Read `length` bytes starting at ENE register `address` (0xC0 / 0x81)."""
        if address < 0 or address > 0xFFFFFFFF:
            raise ValueError(f"Invalid register address: 0x{address:X}")
        if length <= 0:
            raise ValueError(f"Read length must be positive, got {length}")

        out = bytearray()
        offset = 0
        while offset < length:
            chunk = min(MAX_CONTROL_CHUNK, length - offset)
            cur = address + offset
            data = self.transport.control_in(
                BM_REQ_VENDOR_IN,
                BREQ_READ_REGS,
                (cur >> 16) & 0xFFFF,
                cur & 0xFFFF,
                chunk,
                timeout_ms=self.timeout_ms,
            )
            out.extend(data)
            if len(data) < chunk:
                break
            offset += chunk
        return bytes(out)

    def write_regs(self, address: int, data: bytes) -> int:
        """Write `data` to ENE register `address` (0x40 / 0x80) after safety check."""
        validate_safe_write_range(address, len(data))
        written = 0
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + MAX_CONTROL_CHUNK]
            cur = address + offset
            written += self.transport.control_out(
                BM_REQ_VENDOR_OUT,
                BREQ_WRITE_REGS,
                (cur >> 16) & 0xFFFF,
                cur & 0xFFFF,
                chunk,
                timeout_ms=self.timeout_ms,
            )
            offset += len(chunk)
        return written

    def probe(self) -> EneArgbProbeInfo:
        """Strictly read-only probe matching SK43.dll initialization & topology queries."""
        fw_raw = self.read_regs(REG_WINUSB_FW_VER, 5)
        fw_valid = len(fw_raw) >= 4 and fw_raw[0] == 0x71 and fw_raw[3] in (0, 1)
        connect_raw = self.read_regs(REG_CHIP_CONNECT, 2)
        total_raw = self.read_regs(REG_TOTAL_GROUPS, 1)
        total_groups = total_raw[0] if total_raw else 0
        # Cap sanity to 16 groups in case an uninitialized controller returns 0xFF
        safe_groups = min(total_groups, 16)
        led_counts: list[int] = []
        if safe_groups > 0:
            raw_counts = self.read_regs(REG_GROUP_LED_COUNTS, safe_groups * 2)
            for idx in range(safe_groups):
                if 2 * idx + 2 <= len(raw_counts):
                    led_counts.append(struct.unpack_from(">H", raw_counts, 2 * idx)[0])
        counts_tuple = tuple(led_counts)
        self._cached_led_counts = counts_tuple
        return EneArgbProbeInfo(
            fw_probe_raw=fw_raw,
            fw_probe_valid=fw_valid,
            connect_raw=connect_raw,
            total_groups=total_groups,
            group_led_counts=counts_tuple,
        )

    def get_group_led_counts(self, refresh: bool = False) -> tuple[int, ...]:
        """Return tuple of per-group LED counts from 0xE0A1 / 0xE0A2."""
        if self._cached_led_counts is None or refresh:
            info = self.probe()
            return info.group_led_counts
        return self._cached_led_counts

    def group_color_offset(self, group: int, led_counts: Sequence[int] | None = None) -> int:
        """Compute byte offset in 0xE300 color RAM for `group` (matches EneSDKSetColor)."""
        counts = led_counts if led_counts is not None else self.get_group_led_counts()
        if group < 0 or group >= len(counts):
            raise IndexError(f"Group {group} out of range (discovered {len(counts)} groups)")
        return REG_COLOR_BUFFER_BASE + 3 * sum(counts[:group])

    def write_group_colors(
        self,
        group: int,
        colors: Sequence[tuple[int, int, int]],
        *,
        commit: bool = True,
        effect_id: int = EFFECT_NAME_TO_ID["static"],
        color_order: str | None = None,
    ) -> None:
        """Write per-LED colors for a single group and optionally commit static/direct mode."""
        counts = self.get_group_led_counts()
        addr = self.group_color_offset(group, counts)
        order = color_order or self.color_order
        payload = bytearray()
        for rgb in colors:
            payload.extend(rgb_to_wire_bytes(rgb, order))
        if payload:
            self.write_regs(addr, bytes(payload))
        if commit:
            g_base = REG_GROUP_BASE + group * REG_GROUP_STRIDE
            self.write_regs(g_base + REG_GROUP_OFF_EFFECT, bytes([effect_id & 0xFF]))
            self.write_regs(g_base + REG_GROUP_OFF_COMMIT, b"\x01")

    def write_all_group_colors(
        self,
        group_colors: Sequence[Sequence[tuple[int, int, int]]],
        *,
        groups: Sequence[int] | None = None,
        commit: bool = True,
        set_effect_static: bool = True,
        color_order: str | None = None,
    ) -> list[int]:
        """Fast per-LED frame push across multiple/all groups for smooth dynamic flow.

        When updating all discovered groups contiguously, writes the entire 0xE300
        color RAM in ONE USB control transfer instead of N separate RAM transfers.
        """
        counts = self.get_group_led_counts()
        targets = list(range(len(counts))) if groups is None else list(groups)
        order = color_order or self.color_order
        static_id = bytes([EFFECT_NAME_TO_ID["static"]])

        if groups is None and len(group_colors) == len(counts) and sum(counts) > 0:
            payload = bytearray()
            for g, count in enumerate(counts):
                leds = group_colors[g]
                for idx in range(count):
                    rgb = leds[idx] if idx < len(leds) else (0, 0, 0)
                    payload.extend(rgb_to_wire_bytes(rgb, order))
            self.write_regs(REG_COLOR_BUFFER_BASE, bytes(payload))
            if commit:
                for g in targets:
                    if counts[g] > 0:
                        g_base = REG_GROUP_BASE + g * REG_GROUP_STRIDE
                        if set_effect_static:
                            self.write_regs(g_base + REG_GROUP_OFF_EFFECT, static_id)
                            self.write_regs(g_base + REG_GROUP_OFF_BRIGHTNESS, b"\x00")
                        self.write_regs(g_base + REG_GROUP_OFF_COMMIT, b"\x01")
            return targets

        for idx, g in enumerate(targets):
            n_leds = counts[g]
            if n_leds <= 0:
                continue
            leds = group_colors[idx] if idx < len(group_colors) else ()
            padded = [leds[i] if i < len(leds) else (0, 0, 0) for i in range(n_leds)]
            addr = self.group_color_offset(g, counts)
            payload = bytearray()
            for rgb in padded:
                payload.extend(rgb_to_wire_bytes(rgb, order))
            self.write_regs(addr, bytes(payload))
            if commit:
                g_base = REG_GROUP_BASE + g * REG_GROUP_STRIDE
                if set_effect_static:
                    self.write_regs(g_base + REG_GROUP_OFF_EFFECT, static_id)
                self.write_regs(g_base + REG_GROUP_OFF_COMMIT, b"\x01")
        return targets

    def set_group_effect(
        self,
        group: int,
        effect: str | int,
        *,
        color: tuple[int, int, int] | None = None,
        speed: int = 0,
        direction: int = 0,
        brightness: int = 100,
        brightness_reg: int | None = None,
        color_order: str | None = None,
    ) -> None:
        """Apply hardware effect + parameters to a single group (matches EneSDKSetEffect).

        Note: On ENE 6K7750 (MS-iCraft Z890 Pacific), BIOS defaults 0xE029 to 0x00 for
        full-brightness hardware effects; passing a raw percentage like 75 (0x4B) dims
        the LEDs to black. By default `brightness_reg` writes 0x00 (unless brightness==0)
        while still scaling `color` in 0xE300 by `brightness`.
        """
        counts = self.get_group_led_counts()
        if group < 0 or group >= len(counts):
            raise IndexError(f"Group {group} out of range (discovered {len(counts)} groups)")
        if not 0 <= speed <= 0xFF:
            raise ValueError(f"speed must be 0..255, got {speed}")
        if direction not in (0, 1):
            raise ValueError(f"direction must be 0 or 1, got {direction}")
        if not 0 <= brightness <= 100:
            raise ValueError(f"brightness must be 0..100, got {brightness}")

        eff_id = resolve_effect_id(effect)
        if color is not None and counts[group] > 0:
            scaled = scale_brightness(color, brightness)
            self.write_group_colors(
                group,
                [scaled] * counts[group],
                commit=False,
                color_order=color_order,
            )

        reg_br = brightness_reg if brightness_reg is not None else 0x00
        g_base = REG_GROUP_BASE + group * REG_GROUP_STRIDE
        self.write_regs(g_base + REG_GROUP_OFF_EFFECT, bytes([eff_id]))
        self.write_regs(g_base + REG_GROUP_OFF_SPEED, bytes([speed]))
        self.write_regs(g_base + REG_GROUP_OFF_DIRECTION, bytes([direction]))
        self.write_regs(g_base + REG_GROUP_OFF_BRIGHTNESS, bytes([reg_br & 0xFF]))
        self.write_regs(g_base + REG_GROUP_OFF_COMMIT, b"\x01")

    def _resolve_groups(self, group: int | None) -> list[int]:
        counts = self.get_group_led_counts()
        if group is None:
            return list(range(len(counts)))
        if group < 0 or group >= len(counts):
            raise IndexError(f"Group {group} out of range (discovered {len(counts)} groups)")
        return [group]

    def set_static_color(
        self,
        rgb: tuple[int, int, int],
        *,
        group: int | None = None,
        brightness: int = 100,
        color_order: str | None = None,
    ) -> list[int]:
        """Set a uniform static color on one group or all discovered groups."""
        counts = self.get_group_led_counts()
        targets = self._resolve_groups(group)
        scaled = scale_brightness(rgb, brightness)
        for g in targets:
            n_leds = counts[g]
            if n_leds > 0:
                self.write_group_colors(
                    g,
                    [scaled] * n_leds,
                    commit=True,
                    effect_id=EFFECT_NAME_TO_ID["static"],
                    color_order=color_order,
                )
        return targets

    def set_off(self, *, group: int | None = None) -> list[int]:
        """Turn off lighting on one group or all discovered groups."""
        counts = self.get_group_led_counts()
        targets = self._resolve_groups(group)
        for g in targets:
            n_leds = counts[g]
            if n_leds > 0:
                self.write_group_colors(
                    g,
                    [(0, 0, 0)] * n_leds,
                    commit=True,
                    effect_id=EFFECT_NAME_TO_ID["off"],
                )
            else:
                g_base = REG_GROUP_BASE + g * REG_GROUP_STRIDE
                self.write_regs(g_base + REG_GROUP_OFF_EFFECT, b"\x00")
                self.write_regs(g_base + REG_GROUP_OFF_COMMIT, b"\x01")
        return targets

    def read_fan_rpm(self, fan_index: int) -> int:
        """Read-only fan tachometer query from 0xE800 + 2*fan_index (SK43.dll Ec_GetFanRPM)."""
        if not 0 <= fan_index <= 15:
            raise ValueError(f"fan_index must be 0..15, got {fan_index}")
        raw = self.read_regs(REG_FAN_RPM_BASE + 2 * fan_index, 2)
        if len(raw) < 2:
            return 0
        return struct.unpack("<H", raw)[0]

    def read_fan_duty(self, fan_index: int) -> int:
        """Read-only fan PWM duty query from 0xE830 + 2*fan_index (SK43.dll Ec_GetFanDuty)."""
        if not 0 <= fan_index <= 15:
            raise ValueError(f"fan_index must be 0..15, got {fan_index}")
        raw = self.read_regs(REG_FAN_DUTY_BASE + 2 * fan_index, 1)
        return raw[0] if raw else 0


def _build_aura_hid_packet(cmd: int, payload: bytes = b"") -> bytes:
    buf = bytearray(AURA_HID_PACKET_SIZE)
    buf[0] = AURA_HID_REPORT_ID
    buf[1] = cmd & 0xFF
    if payload:
        if 2 + len(payload) > AURA_HID_PACKET_SIZE:
            raise ValueError(f"Aura HID payload too large: {len(payload)} bytes")
        buf[2 : 2 + len(payload)] = payload
    return bytes(buf)


class EneAuraHidController:
    """Secondary Interface-1 HID 0xEC driver for 0cf2:7750 (Aura-compatible HID channel)."""

    def __init__(
        self,
        transport: HidTransport,
        color_order: str = "rgb",
        timeout_ms: int = 1000,
    ) -> None:
        self.transport = transport
        self.color_order = color_order
        self.timeout_ms = timeout_ms

    @classmethod
    def discover(cls, sysfs_root: str | Path = "/sys/class/hidraw") -> list[HidDeviceInfo]:
        return discover_hidraw_devices(vid=VID_ENE, pid=PID_MS_ARGB, sysfs_root=Path(sysfs_root))

    @classmethod
    def open(
        cls,
        hidraw_path: str | None = None,
        color_order: str = "rgb",
        timeout_ms: int = 1000,
    ) -> "EneAuraHidController":
        if hidraw_path is None:
            devs = cls.discover()
            if not devs:
                raise FileNotFoundError(
                    f"ENE MS-ARGB hidraw device ({VID_ENE:04x}:{PID_MS_ARGB:04x}) not found"
                )
            # Prefer descriptor with Report ID 0xEC if multiple exist
            chosen = next((d for d in devs if AURA_HID_REPORT_ID in d.descriptor.report_ids), devs[0])
            hidraw_path = chosen.path
        return cls(LinuxHidrawTransport(hidraw_path), color_order=color_order, timeout_ms=timeout_ms)

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "EneAuraHidController":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _exchange(self, cmd: int, payload: bytes = b"") -> bytes:
        pkt = _build_aura_hid_packet(cmd, payload)
        self.transport.write(pkt)
        return self.transport.read(AURA_HID_PACKET_SIZE, timeout_ms=self.timeout_ms)

    def probe(self) -> AuraHidProbeInfo:
        """Strictly read-only Aura HID probe (0xEC 0x82 firmware string + 0xEC 0xB0 config)."""
        fw_resp = self._exchange(AURA_CMD_FIRMWARE)
        fw_str = ""
        if len(fw_resp) >= 18 and fw_resp[0] == AURA_HID_REPORT_ID and fw_resp[1] == 0x02:
            fw_str = fw_resp[2:18].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()

        cfg_resp = self._exchange(AURA_CMD_CONFIG_TABLE)
        num_argb: int | None = None
        num_fixed: int | None = None
        if len(cfg_resp) >= 34 and cfg_resp[0] == AURA_HID_REPORT_ID and cfg_resp[1] == 0x30:
            # Standard Aura USB config table layout (offset +4..): byte 6=fixed LEDs, byte 28=ARGB headers
            num_fixed = cfg_resp[6]
            num_argb = cfg_resp[28]

        return AuraHidProbeInfo(
            firmware_string=fw_str,
            firmware_raw=fw_resp,
            config_table_raw=cfg_resp,
            num_argb_headers=num_argb,
            num_fixed_leds=num_fixed,
        )

    def set_effect_mode(
        self,
        channel: int,
        effect_id: int,
        color: tuple[int, int, int] = (0, 212, 255),
        *,
        commit: bool = True,
    ) -> None:
        """Send standard Aura 0xEC 0x35 (mode) + 0xEC 0x36 (color) + 0xEC 0x3F 0x55 (commit)."""
        self.transport.write(_build_aura_hid_packet(AURA_CMD_EFFECT, bytes([channel & 0xFF, 0x00, 0x00, effect_id & 0xFF])))
        wire = rgb_to_wire_bytes(color, self.color_order)
        # Set mask 0xFF (all LEDs on channel) with uniform color
        self.transport.write(
            _build_aura_hid_packet(
                AURA_CMD_EFFECT_COLOR,
                bytes([channel & 0xFF, 0x00, 0xFF]) + wire * 20,
            )
        )
        if commit:
            self.transport.write(_build_aura_hid_packet(AURA_CMD_COMMIT, b"\x55"))

    def set_direct_colors(
        self,
        channel: int,
        colors: Iterable[tuple[int, int, int]],
        *,
        apply: bool = True,
    ) -> None:
        """Send standard Aura 0xEC 0x40 direct LED packets (up to 20 LEDs per packet)."""
        color_list = list(colors)
        max_per_pkt = 20
        for start in range(0, max(1, len(color_list)), max_per_pkt):
            chunk = color_list[start : start + max_per_pkt]
            is_last = (start + max_per_pkt) >= len(color_list)
            flags = (0x80 if (apply and is_last) else 0x00) | (channel & 0x0F)
            payload = bytearray([flags, start & 0xFF, len(chunk) & 0xFF])
            for rgb in chunk:
                payload.extend(rgb_to_wire_bytes(rgb, self.color_order))
            self.transport.write(_build_aura_hid_packet(AURA_CMD_DIRECT, bytes(payload)))
