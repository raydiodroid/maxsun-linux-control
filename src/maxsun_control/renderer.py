"""Pillow-based 416x960 (and arbitrary resolution) dashboard & media renderer for MAXSUN View."""

from __future__ import annotations

import functools
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .telemetry import GpuStats, SystemTelemetry

DEFAULT_WIDTH = 412
DEFAULT_HEIGHT = 960
H264_WIDTH = 416
H264_HEIGHT = 960

_FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)
_FONT_CANDIDATES_MONO = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
)
_FONT_CANDIDATES_REG = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)


@functools.lru_cache(maxsize=32)
def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def temp_to_rgb(temp_c: float | None) -> tuple[int, int, int]:
    """Map temperature in Celsius to a vivid status color (cyan -> green -> amber -> red)."""
    if temp_c is None:
        return (120, 140, 165)
    if temp_c < 45.0:
        return (0, 212, 255)  # Cool cyan
    if temp_c < 62.0:
        return (46, 229, 157)  # Healthy emerald
    if temp_c < 75.0:
        return (255, 190, 59)  # Warm amber
    return (255, 71, 87)  # Hot crimson


def _shorten_gpu_name(name: str) -> str:
    cleaned = name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "").strip()
    return cleaned[:22]


def _draw_progress_bar(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    ratio: float,
    fill: tuple[int, int, int],
    bg: tuple[int, int, int] = (28, 36, 52),
) -> None:
    clamped = max(0.0, min(1.0, ratio))
    r = h // 2
    draw.rounded_rectangle((x, y, x + w, y + h), radius=r, fill=bg)
    fw = int(round(w * clamped))
    if fw >= h:
        draw.rounded_rectangle((x, y, x + fw, y + h), radius=r, fill=fill)
    elif fw > 0:
        draw.rectangle((x, y, x + fw, y + h), fill=fill)


def render_telemetry_dashboard(
    telemetry: SystemTelemetry,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    title: str = "Z890 PACIFIC",
    rotate: int = 0,
) -> Image.Image:
    """Render a crisp dark-mode multi-GPU telemetry dashboard for the 3.4\" MAXSUN View screen."""
    # Always design on canonical 416x960 portrait canvas, then resize/rotate if caller asks.
    cw, ch = DEFAULT_WIDTH, DEFAULT_HEIGHT
    img = Image.new("RGB", (cw, ch), (9, 13, 22))
    draw = ImageDraw.Draw(img)

    # Subtle top accent glow bar
    draw.rectangle((0, 0, cw, 6), fill=(0, 212, 255))

    f_title = _load_font(_FONT_CANDIDATES_BOLD, 24)
    f_clock = _load_font(_FONT_CANDIDATES_MONO, 22)
    f_sec = _load_font(_FONT_CANDIDATES_BOLD, 16)
    f_big = _load_font(_FONT_CANDIDATES_MONO, 34)
    f_med = _load_font(_FONT_CANDIDATES_MONO, 19)
    f_small = _load_font(_FONT_CANDIDATES_REG, 15)

    # Header
    now_str = time.strftime("%H:%M:%S", time.localtime(telemetry.timestamp))
    draw.text((20, 22), title, fill=(235, 245, 255), font=f_title)
    draw.text((cw - 126, 24), now_str, fill=(0, 212, 255), font=f_clock)
    draw.line((20, 60, cw - 20, 60), fill=(30, 44, 66), width=2)

    # CPU + RAM Card
    y = 76
    draw.rounded_rectangle((16, y, cw - 16, y + 172), radius=16, fill=(16, 23, 36), outline=(34, 50, 74), width=2)
    draw.text((32, y + 14), "CPU & MEMORY", fill=(132, 160, 196), font=f_sec)

    cpu_temp = telemetry.cpu_temp_c
    cpu_col = temp_to_rgb(cpu_temp)
    temp_text = f"{cpu_temp:.0f}°C" if cpu_temp is not None else "--°C"
    draw.text((32, y + 42), temp_text, fill=cpu_col, font=f_big)

    cpu_util = telemetry.cpu_util_pct if telemetry.cpu_util_pct is not None else 0.0
    freq_txt = f"{telemetry.cpu_freq_mhz / 1000.0:.2f} GHz" if telemetry.cpu_freq_mhz else "-- GHz"
    draw.text((178, y + 44), f"LOAD {cpu_util:4.0f}%", fill=(224, 234, 248), font=f_med)
    draw.text((178, y + 70), f"FREQ {freq_txt}", fill=(154, 178, 208), font=f_small)
    _draw_progress_bar(draw, 32, y + 98, cw - 64, 12, cpu_util / 100.0, cpu_col)

    ram_pct = telemetry.ram_util_pct if telemetry.ram_util_pct is not None else 0.0
    if telemetry.ram_used_gb is not None and telemetry.ram_total_gb is not None:
        ram_txt = f"RAM  {telemetry.ram_used_gb:.1f} / {telemetry.ram_total_gb:.0f} GB ({ram_pct:.0f}%)"
    else:
        ram_txt = "RAM  -- / -- GB"
    draw.text((32, y + 122), ram_txt, fill=(195, 214, 238), font=f_small)
    _draw_progress_bar(draw, 32, y + 146, cw - 64, 10, ram_pct / 100.0, (124, 110, 255))

    # GPU Cards (supports 1..4 GPUs cleanly)
    y = 266
    gpus: tuple[GpuStats, ...] = telemetry.gpus[:4]
    if not gpus:
        draw.rounded_rectangle((16, y, cw - 16, y + 140), radius=16, fill=(16, 23, 36), outline=(34, 50, 74), width=2)
        draw.text((32, y + 54), "No NVIDIA GPUs detected", fill=(140, 160, 185), font=f_med)
    else:
        card_h = 152 if len(gpus) <= 4 else 120
        gap = 14
        for gpu in gpus:
            gcol = temp_to_rgb(gpu.temp_c)
            draw.rounded_rectangle(
                (16, y, cw - 16, y + card_h),
                radius=16,
                fill=(16, 23, 36),
                outline=(34, 50, 74),
                width=2,
            )
            # Left status stripe
            draw.rounded_rectangle((18, y + 14, 24, y + card_h - 14), radius=3, fill=gcol)

            label = f"GPU{gpu.index}  {_shorten_gpu_name(gpu.name)}"
            draw.text((34, y + 12), label, fill=(224, 236, 250), font=f_sec)

            gt = f"{gpu.temp_c:.0f}°C" if gpu.temp_c is not None else "--°C"
            draw.text((34, y + 40), gt, fill=gcol, font=f_big)

            util = gpu.util_pct if gpu.util_pct is not None else 0.0
            pwr = f"{gpu.power_w:.0f}W" if gpu.power_w is not None else "--W"
            fan = f"FAN {gpu.fan_pct:.0f}%" if gpu.fan_pct is not None else "WATER/NA"
            draw.text((166, y + 42), f"UTIL {util:3.0f}%  {pwr}", fill=(220, 232, 246), font=f_med)
            draw.text((166, y + 68), fan, fill=(140, 166, 198), font=f_small)

            # GPU utilization bar
            _draw_progress_bar(draw, 34, y + 96, cw - 68, 10, util / 100.0, gcol)

            # VRAM bar
            if gpu.vram_used_mb is not None and gpu.vram_total_mb:
                v_used_gb = gpu.vram_used_mb / 1024.0
                v_tot_gb = gpu.vram_total_mb / 1024.0
                v_ratio = gpu.vram_used_mb / gpu.vram_total_mb
                v_txt = f"VRAM {v_used_gb:.1f} / {v_tot_gb:.1f} GB"
            else:
                v_ratio = 0.0
                v_txt = "VRAM -- / -- GB"
            draw.text((34, y + 112), v_txt, fill=(170, 196, 224), font=f_small)
            _draw_progress_bar(draw, 228, y + 118, cw - 262, 8, v_ratio, (0, 180, 255))

            y += card_h + gap

    # Footer
    draw.text((20, ch - 28), "maxsun-linux-control • open-source", fill=(78, 100, 130), font=f_small)

    if (width, height) != (cw, ch):
        img = img.resize((width, height), Image.Resampling.LANCZOS)
    if rotate % 360 != 0:
        img = img.rotate(rotate, expand=True)
    return img


def prepare_custom_image(
    image_path: str | Path,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fit: str = "cover",
    rotate: int = 0,
) -> Image.Image:
    """Load and resize/crop an arbitrary image for the MAXSUN View LCD."""
    src = Image.open(image_path).convert("RGB")
    if fit == "cover":
        out = ImageOps.fit(src, (width, height), method=Image.Resampling.LANCZOS)
    elif fit == "contain":
        out = ImageOps.pad(src, (width, height), method=Image.Resampling.LANCZOS, color=(0, 0, 0))
    else:
        out = src.resize((width, height), Image.Resampling.LANCZOS)
    if rotate % 360 != 0:
        out = out.rotate(rotate, expand=True)
    return out
