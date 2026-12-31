"""Unit tests for the Pillow MAXSUN View dashboard and image renderer."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from maxsun_control.renderer import (
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    prepare_custom_image,
    render_telemetry_dashboard,
    temp_to_rgb,
)
from maxsun_control.telemetry import GpuStats, SystemTelemetry


class RendererTests(unittest.TestCase):
    def test_temp_color_bands(self) -> None:
        self.assertEqual(temp_to_rgb(None), (120, 140, 165))
        self.assertEqual(temp_to_rgb(35.0), (0, 212, 255))
        self.assertEqual(temp_to_rgb(55.0), (46, 229, 157))
        self.assertEqual(temp_to_rgb(70.0), (255, 190, 59))
        self.assertEqual(temp_to_rgb(82.0), (255, 71, 87))

    def test_render_dashboard_4gpu_dimensions(self) -> None:
        telemetry = SystemTelemetry(
            cpu_temp_c=45.0,
            cpu_util_pct=20.0,
            cpu_freq_mhz=5100.0,
            ram_used_gb=16.0,
            ram_total_gb=64.0,
            ram_util_pct=25.0,
            gpus=(
                GpuStats(0, "NVIDIA GeForce RTX 4090", 38.0, 10.0, 12000, 24576, 35.0, 30.0),
                GpuStats(1, "NVIDIA GeForce RTX 4080", 46.0, 80.0, 12288, 16384, 220.0, None),
                GpuStats(2, "NVIDIA GeForce RTX 4070", 45.0, 78.0, 8192, 12288, 185.0, None),
                GpuStats(3, "NVIDIA GeForce RTX 4060", 48.0, 5.0, 1024, 8192, 22.0, 40.0),
            ),
        )
        img = render_telemetry_dashboard(telemetry)
        self.assertEqual(img.size, (DEFAULT_WIDTH, DEFAULT_HEIGHT))
        self.assertEqual(img.mode, "RGB")

        rotated = render_telemetry_dashboard(telemetry, rotate=90)
        self.assertEqual(rotated.size, (DEFAULT_HEIGHT, DEFAULT_WIDTH))

    def test_prepare_custom_image_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "wide.png"
            Image.new("RGB", (1920, 1080), (40, 80, 120)).save(src_path)
            for fit in ("cover", "contain", "stretch"):
                out = prepare_custom_image(src_path, width=416, height=960, fit=fit)
                self.assertEqual(out.size, (416, 960))


if __name__ == "__main__":
    unittest.main()
