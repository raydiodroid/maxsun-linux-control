"""Open-source Linux controller for MAXSUN motherboard RGB and View LCD hardware."""

__version__ = "0.1.0"

VID_ENE = 0x0CF2
PID_MS_ARGB = 0x7750

VID_NUVOTON = 0x0416
PID_MAXSUN_VIEW = 0x5021

__all__ = [
    "__version__",
    "VID_ENE",
    "PID_MS_ARGB",
    "VID_NUVOTON",
    "PID_MAXSUN_VIEW",
]
