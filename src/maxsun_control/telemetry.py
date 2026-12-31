"""Linux host telemetry collector (CPU, RAM, NVIDIA multi-GPU) for MAXSUN View & reactive RGB."""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class GpuStats:
    index: int
    name: str
    temp_c: float | None = None
    util_pct: float | None = None
    vram_used_mb: float | None = None
    vram_total_mb: float | None = None
    power_w: float | None = None
    fan_pct: float | None = None


@dataclass(frozen=True)
class SystemTelemetry:
    cpu_temp_c: float | None = None
    cpu_util_pct: float | None = None
    cpu_freq_mhz: float | None = None
    ram_used_gb: float | None = None
    ram_total_gb: float | None = None
    ram_util_pct: float | None = None
    gpus: tuple[GpuStats, ...] = field(default_factory=tuple)
    timestamp: float = field(default_factory=time.time)

    @property
    def max_gpu_temp_c(self) -> float | None:
        temps = [g.temp_c for g in self.gpus if g.temp_c is not None]
        return max(temps) if temps else None

    @property
    def primary_gpu(self) -> GpuStats | None:
        return self.gpus[0] if self.gpus else None


def _parse_float(value: str) -> float | None:
    s = value.strip()
    if not s or s.upper() in {"N/A", "[N/A]", "NONE", "-"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def read_cpu_temp_c(hwmon_root: Path = Path("/sys/class/hwmon")) -> float | None:
    """Read CPU package temperature from Linux hwmon (preferring coretemp / k10temp / zenpower)."""
    if not hwmon_root.exists():
        return None
    preferred = ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz")
    candidates: dict[str, list[float]] = {}
    for hw in sorted(hwmon_root.iterdir()):
        name_file = hw / "name"
        if not name_file.exists():
            continue
        try:
            name = name_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
        except OSError:
            continue
        if name not in preferred:
            continue
        for temp_input in sorted(hw.glob("temp*_input")):
            try:
                milli_c = int(temp_input.read_text(encoding="utf-8").strip())
                if 0 < milli_c < 130_000:
                    candidates.setdefault(name, []).append(milli_c / 1000.0)
            except (OSError, ValueError):
                continue
    for driver in preferred:
        vals = candidates.get(driver)
        if vals:
            return round(vals[0], 1)
    return None


def read_cpu_freq_mhz() -> float | None:
    """Read current CPU frequency in MHz."""
    cpufreq = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    if cpufreq.exists():
        try:
            khz = int(cpufreq.read_text(encoding="utf-8").strip())
            return round(khz / 1000.0, 1)
        except (OSError, ValueError):
            pass
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        try:
            for line in cpuinfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.lower().startswith("cpu mhz"):
                    _, val = line.split(":", 1)
                    return round(float(val.strip()), 1)
        except (OSError, ValueError):
            pass
    return None


def read_ram_stats(meminfo_path: Path = Path("/proc/meminfo")) -> tuple[float | None, float | None, float | None]:
    """Return (used_gb, total_gb, util_pct) from /proc/meminfo."""
    if not meminfo_path.exists():
        return (None, None, None)
    vals: dict[str, int] = {}
    try:
        for line in meminfo_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                vals[key] = int(parts[0])
    except OSError:
        return (None, None, None)

    total_kb = vals.get("MemTotal")
    avail_kb = vals.get("MemAvailable", vals.get("MemFree"))
    if not total_kb or avail_kb is None:
        return (None, None, None)
    used_kb = max(0, total_kb - avail_kb)
    total_gb = round(total_kb / (1024.0 * 1024.0), 1)
    used_gb = round(used_kb / (1024.0 * 1024.0), 1)
    pct = round(100.0 * used_kb / total_kb, 1)
    return (used_gb, total_gb, pct)


def read_nvidia_gpus(timeout_s: float = 3.0) -> tuple[GpuStats, ...]:
    """Query all NVIDIA GPUs using nvidia-smi."""
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw,fan.speed",
        "--format=csv,noheader,nounits",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ()
    if proc.returncode != 0:
        return ()

    gpus: list[GpuStats] = []
    for line in proc.stdout.splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < 8:
            continue
        try:
            idx = int(cols[0])
        except ValueError:
            continue
        gpus.append(
            GpuStats(
                index=idx,
                name=cols[1],
                temp_c=_parse_float(cols[2]),
                util_pct=_parse_float(cols[3]),
                vram_used_mb=_parse_float(cols[4]),
                vram_total_mb=_parse_float(cols[5]),
                power_w=_parse_float(cols[6]),
                fan_pct=_parse_float(cols[7]),
            )
        )
    return tuple(gpus)


class TelemetryCollector:
    """Stateful collector that computes smooth /proc/stat CPU utilization deltas."""

    def __init__(self) -> None:
        self._prev_cpu: tuple[int, int] | None = None

    def _read_cpu_util_pct(self, proc_stat: Path = Path("/proc/stat")) -> float | None:
        if not proc_stat.exists():
            return None
        try:
            first = proc_stat.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
        except (OSError, IndexError):
            return None
        parts = first.split()
        if len(parts) < 5 or parts[0] != "cpu":
            return None
        nums = [int(x) for x in parts[1:] if x.isdigit()]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        prev = self._prev_cpu
        self._prev_cpu = (idle, total)
        if prev is None:
            return 0.0
        d_idle = idle - prev[0]
        d_total = total - prev[1]
        if d_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, 100.0 * (1.0 - d_idle / d_total))), 1)

    def sample(self) -> SystemTelemetry:
        used_gb, total_gb, ram_pct = read_ram_stats()
        return SystemTelemetry(
            cpu_temp_c=read_cpu_temp_c(),
            cpu_util_pct=self._read_cpu_util_pct(),
            cpu_freq_mhz=read_cpu_freq_mhz(),
            ram_used_gb=used_gb,
            ram_total_gb=total_gb,
            ram_util_pct=ram_pct,
            gpus=read_nvidia_gpus(),
            timestamp=time.time(),
        )
