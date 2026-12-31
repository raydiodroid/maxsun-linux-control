"""Unit tests for hidraw descriptor parsing, sysfs discovery, and telemetry helpers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from maxsun_control.hidraw import (
    MockHidTransport,
    discover_hidraw_devices,
    parse_hid_report_descriptor,
)
from maxsun_control.telemetry import GpuStats, SystemTelemetry, read_ram_stats


# Exact report descriptors captured from MAXSUN MS-iCraft Z890 Pacific on Ubuntu 24.04:
Z890_MS_ARGB_DESC = bytes.fromhex(
    "0672ff09a1a10185ec0910150026ff007508954081020911150026ff00750895409102c0"
)
Z890_VIEW_INPUT0_DESC = bytes.fromhex(
    "05010900a101150025ff19012908954075088102190129089102c0"
)
Z890_VIEW_INPUT1_DESC = bytes.fromhex(
    "05010900a101150025ff19012908958075408102190129089102c0"
)


class HidDescriptorTests(unittest.TestCase):
    def test_parse_ms_argb_descriptor(self) -> None:
        info = parse_hid_report_descriptor(Z890_MS_ARGB_DESC)
        self.assertEqual(info.usage_page, 0xFF72)
        self.assertEqual(info.usage, 0xA1)
        self.assertEqual(info.report_ids, (0xEC,))
        self.assertEqual(info.input_bytes, 64)
        self.assertEqual(info.output_bytes, 64)

    def test_parse_maxsun_view_input0_descriptor(self) -> None:
        info = parse_hid_report_descriptor(Z890_VIEW_INPUT0_DESC)
        self.assertEqual(info.usage_page, 0x01)
        self.assertEqual(info.report_ids, ())
        self.assertEqual(info.input_bytes, 64)
        self.assertEqual(info.output_bytes, 64)

    def test_parse_maxsun_view_input1_descriptor(self) -> None:
        info = parse_hid_report_descriptor(Z890_VIEW_INPUT1_DESC)
        self.assertEqual(info.usage_page, 0x01)
        self.assertEqual(info.report_ids, ())
        self.assertEqual(info.input_bytes, 1024)
        self.assertEqual(info.output_bytes, 1024)

    def test_discover_hidraw_from_mock_sysfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create hidraw0 (MS-ARGB)
            d0 = root / "hidraw0" / "device"
            d0.mkdir(parents=True)
            (d0 / "uevent").write_text(
                "HID_ID=0003:00000CF2:00007750\n"
                "HID_NAME=ENE MS-ARGB\n"
                "HID_PHYS=usb-0000:00:14.0-7/input1\n"
                "HID_UNIQ=9876543210\n",
                encoding="utf-8",
            )
            (d0 / "report_descriptor").write_bytes(Z890_MS_ARGB_DESC)

            # Create hidraw1 & hidraw2 (MAXSUN View input0 + input1)
            for idx, iface, desc in [
                (1, "input0", Z890_VIEW_INPUT0_DESC),
                (2, "input1", Z890_VIEW_INPUT1_DESC),
            ]:
                dn = root / f"hidraw{idx}" / "device"
                dn.mkdir(parents=True)
                (dn / "uevent").write_text(
                    "HID_ID=0003:00000416:00005021\n"
                    "HID_NAME=Maxsun USB_HID\n"
                    f"HID_PHYS=usb-0000:00:14.0-8/{iface}\n"
                    "HID_UNIQ=\n",
                    encoding="utf-8",
                )
                (dn / "report_descriptor").write_bytes(desc)

            all_devs = discover_hidraw_devices(sysfs_root=root)
            self.assertEqual(len(all_devs), 3)

            rgb_devs = discover_hidraw_devices(vid=0x0CF2, pid=0x7750, sysfs_root=root)
            self.assertEqual(len(rgb_devs), 1)
            self.assertEqual(rgb_devs[0].path, "/dev/hidraw0")
            self.assertEqual(rgb_devs[0].descriptor.report_ids, (0xEC,))

            view_devs = discover_hidraw_devices(vid=0x0416, pid=0x5021, sysfs_root=root)
            self.assertEqual(len(view_devs), 2)
            by_iface = {d.interface: d for d in view_devs}
            self.assertEqual(by_iface["input0"].descriptor.output_bytes, 64)
            self.assertEqual(by_iface["input1"].descriptor.output_bytes, 1024)

    def test_mock_transport_roundtrip(self) -> None:
        mock = MockHidTransport(responses=[b"\xec\x02VERSION"])
        mock.write(b"\xec\x82" + bytes(63))
        self.assertEqual(mock.read(65), b"\xec\x02VERSION")
        self.assertEqual(len(mock.written), 1)
        mock.close()
        with self.assertRaises(OSError):
            mock.write(b"\x00")


class TelemetryTests(unittest.TestCase):
    def test_read_ram_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "meminfo"
            p.write_text(
                "MemTotal:       65536000 kB\n"
                "MemFree:        10000000 kB\n"
                "MemAvailable:   32768000 kB\n",
                encoding="utf-8",
            )
            used, total, pct = read_ram_stats(p)
            self.assertAlmostEqual(total or 0, 62.5, places=1)
            self.assertAlmostEqual(used or 0, 31.2, places=1)
            self.assertEqual(pct, 50.0)

    def test_max_gpu_temp(self) -> None:
        t = SystemTelemetry(
            gpus=(
                GpuStats(0, "RTX 4090", temp_c=42.0),
                GpuStats(1, "RTX 4080", temp_c=58.0),
            )
        )
        self.assertEqual(t.max_gpu_temp_c, 58.0)


if __name__ == "__main__":
    unittest.main()
