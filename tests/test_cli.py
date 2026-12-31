import errno
import io
import json
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from maxsun_control.cli import device_lock, main
from maxsun_control.hidraw import MockHidTransport
from maxsun_control.ms_argb import (
    EneWinUsbController,
    REG_GROUP_LED_COUNTS,
    REG_TOTAL_GROUPS,
    REG_WINUSB_FW_VER,
)
from maxsun_control.ms_view import MaxsunViewController
from maxsun_control.telemetry import GpuStats, SystemTelemetry
from maxsun_control.usb_control import MockUsbControlTransport


def _fake_telemetry(gpu0_temp: float = 64.0) -> SystemTelemetry:
    return SystemTelemetry(
        timestamp=1700000000.0,
        cpu_temp_c=48.0,
        cpu_util_pct=22.5,
        cpu_freq_mhz=4800.0,
        ram_used_gb=32.0,
        ram_total_gb=128.0,
        ram_util_pct=25.0,
        gpus=(
            GpuStats(0, "NVIDIA GeForce RTX 4090", gpu0_temp, 45.0, 4096.0, 24576.0, 180.0, 52.0),
            GpuStats(1, "NVIDIA GeForce RTX 4080", 38.0, 0.0, 512.0, 16384.0, 28.0, None),
        ),
    )


def _make_usb_mock() -> MockUsbControlTransport:
    usb_mock = MockUsbControlTransport()
    usb_mock.memory[REG_WINUSB_FW_VER : REG_WINUSB_FW_VER + 5] = bytes([0x71, 0x01, 0x00, 0x01, 0x00])
    usb_mock.memory[REG_TOTAL_GROUPS] = 2
    struct.pack_into(">HH", usb_mock.memory, REG_GROUP_LED_COUNTS, 8, 12)
    return usb_mock


class _FlakyHidTransport(MockHidTransport):
    """Fails once with ENODEV on write to exercise daemon USB reconnect."""

    def __init__(self, fail_on_write: int = 1) -> None:
        super().__init__()
        self._remaining_fails = fail_on_write

    def write(self, data: bytes) -> int:
        if self._remaining_fails > 0:
            self._remaining_fails -= 1
            raise OSError(errno.ENODEV, "No such device")
        return super().write(data)


class TestCli(unittest.TestCase):
    def test_probe_json_without_hardware(self) -> None:
        buf = io.StringIO()
        with (
            patch("maxsun_control.cli.discover_usb_devices", return_value=[]),
            patch("maxsun_control.cli.discover_hidraw_devices", return_value=[]),
            patch("maxsun_control.cli.find_maxsun_view_interfaces", return_value=(None, None)),
            redirect_stdout(buf),
        ):
            rc = main(["probe", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["devices"]["argb_usb"], [])
        self.assertEqual(parsed["devices"]["view_hidraw"], [])

    def test_screen_dashboard_dry_run_saves_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            preview = Path(tmp) / "dash.png"
            buf = io.StringIO()
            with (
                patch("maxsun_control.cli.TelemetryCollector.sample", return_value=_fake_telemetry()),
                redirect_stdout(buf),
            ):
                rc = main(["screen", "dashboard", "--dry-run", "--save-preview", str(preview)])
            self.assertEqual(rc, 0)
            self.assertTrue(preview.exists())
            with Image.open(preview) as im:
                self.assertEqual(im.size, (412, 960))

    def test_screen_image_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test.png"
            Image.new("RGB", (600, 600), (20, 120, 220)).save(src)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["screen", "image", str(src), "--dry-run", "--fit", "cover"])
            self.assertEqual(rc, 0)
            self.assertIn("Dry-run OK", buf.getvalue())

    def test_device_lock_mutual_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}):
                with device_lock("unit-test", timeout_s=0.2):
                    with self.assertRaises(TimeoutError):
                        with device_lock("unit-test", timeout_s=0.06):
                            pass
                # Lock released cleanly
                with device_lock("unit-test", timeout_s=0.2):
                    pass

    def test_daemon_single_iteration_with_brightness_and_mocked_hardware(self) -> None:
        ctrl_hid = MockHidTransport()
        bulk_hid = MockHidTransport()
        view_ctl = MaxsunViewController(ctrl_hid, bulk_hid, inter_header_delay_s=0.0)
        usb_mock = _make_usb_mock()
        argb_ctl = EneWinUsbController(usb_mock)

        with (
            patch("maxsun_control.cli.TelemetryCollector.sample", return_value=_fake_telemetry()),
            patch("maxsun_control.cli.MaxsunViewController.open_default", return_value=view_ctl),
            patch("maxsun_control.cli.EneWinUsbController.open", return_value=argb_ctl),
        ):
            rc = main([
                "daemon",
                "--interval",
                "0.2",
                "--screen-mode",
                "dashboard",
                "--screen-brightness",
                "75",
                "--rgb-mode",
                "temp",
                "--rgb-brightness",
                "80",
                "--max-iterations",
                "1",
            ])
        self.assertEqual(rc, 0)
        # LCD received 1 brightness cmd (0x0C, 75) + 1 CMD_REAL_JPG header (0x0E) + bulk 1024B chunks
        self.assertEqual(len(ctrl_hid.written), 2)
        self.assertEqual(ctrl_hid.written[0][1], 0x0C)
        self.assertEqual(ctrl_hid.written[0][5], 75)
        self.assertEqual(ctrl_hid.written[1][1], 0x0E)
        self.assertGreater(len(bulk_hid.written), 5)
        self.assertTrue(any(t.direction == "OUT" for t in usb_mock.transfers))
        self.assertTrue(ctrl_hid.closed)
        self.assertTrue(usb_mock.closed)

    def test_daemon_rgb_hysteresis_and_lcd_reconnect(self) -> None:
        # Tick 1: flaky LCD fails with ENODEV -> closes & schedules reconnect; RGB sets 60C
        # Tick 2: LCD reconnects & succeeds; temp moves only +0.5C (< 1.5C hysteresis) -> NO new RGB write
        # Tick 3: temp jumps to 72C (>= 1.5C) -> RGB updates!
        flaky_ctrl = _FlakyHidTransport(fail_on_write=1)
        flaky_bulk = MockHidTransport()
        good_ctrl = MockHidTransport()
        good_bulk = MockHidTransport()
        view1 = MaxsunViewController(flaky_ctrl, flaky_bulk, inter_header_delay_s=0.0)
        view2 = MaxsunViewController(good_ctrl, good_bulk, inter_header_delay_s=0.0)

        usb_mock = _make_usb_mock()
        argb_ctl = EneWinUsbController(usb_mock)

        samples = [_fake_telemetry(60.0), _fake_telemetry(60.5), _fake_telemetry(72.0)]
        with (
            patch("maxsun_control.cli.TelemetryCollector.sample", side_effect=samples),
            patch("maxsun_control.cli.MaxsunViewController.open_default", side_effect=[view1, view2]),
            patch("maxsun_control.cli.EneWinUsbController.open", return_value=argb_ctl),
        ):
            rc = main([
                "daemon",
                "--interval",
                "0.2",
                "--reconnect-interval",
                "0.0",
                "--screen-mode",
                "dashboard",
                "--rgb-mode",
                "temp",
                "--rgb-hysteresis",
                "1.5",
                "--max-iterations",
                "3",
            ])
        self.assertEqual(rc, 0)
        self.assertTrue(flaky_ctrl.closed)
        # Reconnected view2 pushed frames on tick 2 & tick 3
        self.assertEqual(len(good_ctrl.written), 2)
        # Only 2 RGB updates (60C on tick 1, 72C on tick 3); tick 2 skipped by hysteresis!
        # Each static update across 2 groups emits 6 OUT transfers (2 * (color + effect + commit))
        out_count = sum(1 for t in usb_mock.transfers if t.direction == "OUT")
        self.assertEqual(out_count, 12)

    def test_rgb_flow_cli_and_daemon_decoupled_flow(self) -> None:
        usb_mock = _make_usb_mock()
        argb_ctl = EneWinUsbController(usb_mock)
        buf = io.StringIO()
        with (
            patch("maxsun_control.cli.EneWinUsbController.open", return_value=argb_ctl),
            redirect_stdout(buf),
        ):
            rc = main(["rgb", "flow", "aurora", "--fps", "25", "--duration", "0.10", "--brightness", "70"])
        self.assertEqual(rc, 0)
        self.assertIn("flow=aurora", buf.getvalue())
        self.assertGreaterEqual(sum(1 for t in usb_mock.transfers if t.direction == "OUT"), 5)

        # Daemon with temp-flow streams multiple RGB frames between 2 LCD dashboard updates
        ctrl_hid = MockHidTransport()
        bulk_hid = MockHidTransport()
        view_ctl = MaxsunViewController(ctrl_hid, bulk_hid, inter_header_delay_s=0.0)
        usb_mock2 = _make_usb_mock()
        argb_ctl2 = EneWinUsbController(usb_mock2)
        with (
            patch("maxsun_control.cli.TelemetryCollector.sample", return_value=_fake_telemetry(46.0)),
            patch("maxsun_control.cli.MaxsunViewController.open_default", return_value=view_ctl),
            patch("maxsun_control.cli.EneWinUsbController.open", return_value=argb_ctl2),
        ):
            rc2 = main([
                "daemon",
                "--interval",
                "0.22",
                "--screen-mode",
                "dashboard",
                "--rgb-mode",
                "temp-flow",
                "--rgb-fps",
                "20",
                "--rgb-brightness",
                "75",
                "--max-iterations",
                "2",
            ])
        self.assertEqual(rc2, 0)
        # LCD pushed exactly 2 frames, while RGB streamed >= 4 contiguous 0xE300 frames in between
        self.assertEqual(len(ctrl_hid.written), 2)
        ram_writes = [t for t in usb_mock2.transfers if t.direction == "OUT" and t.w_index == 0xE300]
        self.assertGreaterEqual(len(ram_writes), 4)


if __name__ == "__main__":
    unittest.main()
