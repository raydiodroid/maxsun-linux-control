import struct
import tempfile
import unittest
from pathlib import Path

from maxsun_control.hidraw import MockHidTransport
from maxsun_control.ms_argb import (
    AURA_HID_PACKET_SIZE,
    AURA_HID_REPORT_ID,
    BM_REQ_VENDOR_IN,
    BM_REQ_VENDOR_OUT,
    BREQ_READ_REGS,
    BREQ_WRITE_REGS,
    EneAuraHidController,
    EneWinUsbController,
    FLOW_PRESET_NAMES,
    MaxsunArgbSafetyError,
    REG_CHIP_CONNECT,
    REG_COLOR_BUFFER_BASE,
    REG_FAN_DUTY_BASE,
    REG_FAN_RPM_BASE,
    REG_GROUP_BASE,
    REG_GROUP_LED_COUNTS,
    REG_TOTAL_GROUPS,
    REG_WINUSB_FW_VER,
    generate_flow_frame,
    parse_color,
    resolve_effect_id,
    rgb_to_wire_bytes,
    scale_brightness,
    temp_flow_speed_multiplier,
    temp_to_argb_color,
    validate_safe_write_range,
)
from maxsun_control.usb_control import MockUsbControlTransport, discover_usb_devices


def _make_populated_ene_mock() -> MockUsbControlTransport:
    mock = MockUsbControlTransport()
    # WinUSB FW probe at 0xB500: [0x71, 0x01, 0x02, 0x01, 0x00]
    mock.memory[REG_WINUSB_FW_VER : REG_WINUSB_FW_VER + 5] = bytes([0x71, 0x01, 0x02, 0x01, 0x00])
    # Chip ID / connect at 0x4000
    mock.memory[REG_CHIP_CONNECT : REG_CHIP_CONNECT + 2] = bytes([0x77, 0x50])
    # 3 ARGB groups: 16 LEDs, 32 LEDs, 8 LEDs (big-endian uint16 per SK43.dll)
    mock.memory[REG_TOTAL_GROUPS] = 3
    struct.pack_into(">HHH", mock.memory, REG_GROUP_LED_COUNTS, 16, 32, 8)
    # Fan 0: 1450 RPM (little-endian), duty 65
    struct.pack_into("<H", mock.memory, REG_FAN_RPM_BASE, 1450)
    mock.memory[REG_FAN_DUTY_BASE] = 65
    return mock


class TestColorAndSafetyHelpers(unittest.TestCase):
    def test_parse_color_hex_and_names(self) -> None:
        self.assertEqual(parse_color("#00d4ff"), (0, 212, 255))
        self.assertEqual(parse_color("ff8010"), (255, 128, 16))
        self.assertEqual(parse_color("CYAN"), (0, 212, 255))
        self.assertEqual(parse_color("off"), (0, 0, 0))
        with self.assertRaises(ValueError):
            parse_color("not-a-color")

    def test_scale_brightness(self) -> None:
        self.assertEqual(scale_brightness((200, 100, 50), 50), (100, 50, 25))
        self.assertEqual(scale_brightness((255, 255, 255), 0), (0, 0, 0))
        with self.assertRaises(ValueError):
            scale_brightness((1, 2, 3), 101)

    def test_rgb_to_wire_bytes_default_rbg_matches_sk43(self) -> None:
        # SK43.dll EneSDKSetColor writes [R, B, G]
        self.assertEqual(rgb_to_wire_bytes((0x11, 0x22, 0x33)), bytes([0x11, 0x33, 0x22]))
        self.assertEqual(rgb_to_wire_bytes((0x11, 0x22, 0x33), "rgb"), bytes([0x11, 0x22, 0x33]))
        self.assertEqual(rgb_to_wire_bytes((0x11, 0x22, 0x33), "grb"), bytes([0x22, 0x11, 0x33]))

    def test_safety_guard_blocks_flash_and_reset_registers(self) -> None:
        # Safe RGB registers allowed
        validate_safe_write_range(0xE021, 1)
        validate_safe_write_range(0xE300, 96)
        # Flash / 8051 MCU stop-reset range 0xF000..0xFFFF MUST be blocked
        for bad_addr in (0xF000, 0xF01C, 0xFF00, 0x0000, 0x4000, 0xB500, 0xE000, 0xE100):
            with self.assertRaises(MaxsunArgbSafetyError):
                validate_safe_write_range(bad_addr, 1)
        # Range straddling boundary MUST be blocked
        with self.assertRaises(MaxsunArgbSafetyError):
            validate_safe_write_range(0xEFF0, 32)

    def test_resolve_effect_id_and_temp_gradient(self) -> None:
        self.assertEqual(resolve_effect_id("static"), 0x01)
        self.assertEqual(resolve_effect_id("rainbow"), 0x05)
        self.assertEqual(resolve_effect_id("0x0a"), 0x0A)
        self.assertEqual(temp_to_argb_color(30.0), (0, 180, 255))
        self.assertEqual(temp_to_argb_color(90.0), (255, 24, 24))
        mid = temp_to_argb_color(62.5)
        self.assertTrue(0 < mid[0] < 255 and mid[1] > 150)

    def test_generate_flow_frames_and_temp_flow(self) -> None:
        counts = (16, 24, 8)
        for preset in FLOW_PRESET_NAMES:
            frame0 = generate_flow_frame(counts, 0.0, preset=preset, brightness=80, temp_c=48.0)
            frame1 = generate_flow_frame(counts, 0.25, preset=preset, brightness=80, temp_c=48.0)
            self.assertEqual(tuple(len(g) for g in frame0), counts)
            # Frame must vary spatially across LEDs and temporally across phase
            self.assertGreater(len(set(frame0[0])), 4)
            self.assertNotEqual(frame0[0], frame1[0])
            # Respect brightness cap (<= 80% of 255 = 204)
            for grp in frame0:
                for r, g, b in grp:
                    self.assertTrue(0 <= r <= 204 and 0 <= g <= 204 and 0 <= b <= 204)

        # temp-flow cool/normal stays cool blue/cyan/violet (high blue channel, never yellow-green)
        cool = generate_flow_frame((16,), 0.0, preset="temp-flow", brightness=100, temp_c=50.0)[0]
        avg_b_cool = sum(c[2] for c in cool) / len(cool)
        avg_r_cool = sum(c[0] for c in cool) / len(cool)
        self.assertGreater(avg_b_cool, 180)
        self.assertLess(avg_r_cool, 80)

        # temp-flow hot alert shifts strongly to red/orange and speeds up
        hot = generate_flow_frame((16,), 0.0, preset="temp-flow", brightness=100, temp_c=82.0)[0]
        avg_r_hot = sum(c[0] for c in hot) / len(hot)
        self.assertGreater(avg_r_hot, 180)
        self.assertEqual(temp_flow_speed_multiplier(45.0), 1.0)
        self.assertGreater(temp_flow_speed_multiplier(82.0), 1.5)

        with self.assertRaises(ValueError):
            generate_flow_frame(counts, 0.0, preset="nonexistent")


class TestEneWinUsbController(unittest.TestCase):
    def test_probe_read_only_and_topology(self) -> None:
        mock = _make_populated_ene_mock()
        ctl = EneWinUsbController(mock)
        info = ctl.probe()

        self.assertTrue(info.fw_probe_valid)
        self.assertEqual(info.connect_raw, b"\x77\x50")
        self.assertEqual(info.total_groups, 3)
        self.assertEqual(info.group_led_counts, (16, 32, 8))
        self.assertEqual(info.total_leds, 56)
        # Strictly read-only: ZERO OUT transfers emitted during probe
        self.assertTrue(all(t.direction == "IN" for t in mock.transfers))
        self.assertTrue(all(t.bm_request_type == BM_REQ_VENDOR_IN and t.b_request == BREQ_READ_REGS for t in mock.transfers))

    def test_group_color_offsets_and_static_commit(self) -> None:
        mock = _make_populated_ene_mock()
        ctl = EneWinUsbController(mock)
        ctl.probe()

        self.assertEqual(ctl.group_color_offset(0), 0xE300)
        self.assertEqual(ctl.group_color_offset(1), 0xE300 + 16 * 3)
        self.assertEqual(ctl.group_color_offset(2), 0xE300 + 48 * 3)

        ctl.set_static_color((0x10, 0x20, 0x30), group=1, brightness=100)
        # Group 1 RAM starts at 0xE300 + 48 = 0xE330, 32 LEDs * [R, B, G] = [0x10, 0x30, 0x20]
        g1_start = REG_COLOR_BUFFER_BASE + 16 * 3
        self.assertEqual(mock.memory[g1_start : g1_start + 6], bytes([0x10, 0x30, 0x20, 0x10, 0x30, 0x20]))
        # Group 1 effect register 0xE031 == 0x01, commit register 0xE03F == 0x01
        self.assertEqual(mock.memory[REG_GROUP_BASE + 0x10 + 0x01], 0x01)
        self.assertEqual(mock.memory[REG_GROUP_BASE + 0x10 + 0x0F], 0x01)

        out_xfers = [t for t in mock.transfers if t.direction == "OUT"]
        self.assertTrue(all(t.bm_request_type == BM_REQ_VENDOR_OUT and t.b_request == BREQ_WRITE_REGS for t in out_xfers))

    def test_set_group_effect_writes_all_registers(self) -> None:
        mock = _make_populated_ene_mock()
        ctl = EneWinUsbController(mock)
        ctl.set_group_effect(2, "breathing", color=(100, 200, 50), speed=3, direction=1, brightness=50)

        g2_ram = REG_COLOR_BUFFER_BASE + 48 * 3
        # Scaled by 50%: (50, 100, 25) -> wire RBG (50, 25, 100)
        self.assertEqual(mock.memory[g2_ram : g2_ram + 3], bytes([50, 25, 100]))
        g2_base = REG_GROUP_BASE + 2 * 0x10
        self.assertEqual(mock.memory[g2_base + 0x01], 0x02)  # breathing
        self.assertEqual(mock.memory[g2_base + 0x02], 3)     # speed
        self.assertEqual(mock.memory[g2_base + 0x03], 1)     # direction
        self.assertEqual(mock.memory[g2_base + 0x09], 0x00)  # BIOS-matching brightness reg default
        self.assertEqual(mock.memory[g2_base + 0x0F], 0x01)  # commit

    def test_write_regs_blocks_unsafe_address_at_driver_layer(self) -> None:
        mock = _make_populated_ene_mock()
        ctl = EneWinUsbController(mock)
        with self.assertRaises(MaxsunArgbSafetyError):
            ctl.write_regs(0xF010, b"\x01")
        self.assertEqual(mock.transfers, [])

    def test_write_all_group_colors_contiguous_fast_path(self) -> None:
        mock = _make_populated_ene_mock()
        ctl = EneWinUsbController(mock)
        counts = ctl.get_group_led_counts()
        frame = generate_flow_frame(counts, 0.1, preset="aurora", brightness=75)
        mock.transfers.clear()

        # First frame: 1 contiguous 0xE300 write + 3*(effect + brightness_reg + commit) = 10 OUT transfers
        ctl.write_all_group_colors(frame, commit=True, set_effect_static=True)
        out1 = [t for t in mock.transfers if t.direction == "OUT"]
        self.assertEqual(len(out1), 10)
        self.assertEqual(out1[0].w_index, REG_COLOR_BUFFER_BASE)
        self.assertEqual(len(out1[0].data), sum(counts) * 3)

        # Subsequent frame: 1 contiguous 0xE300 write + 3*commit = 4 OUT transfers
        mock.transfers.clear()
        ctl.write_all_group_colors(frame, commit=True, set_effect_static=False)
        out2 = [t for t in mock.transfers if t.direction == "OUT"]
        self.assertEqual(len(out2), 4)
        self.assertEqual(out2[0].w_index, REG_COLOR_BUFFER_BASE)

    def test_read_fan_telemetry(self) -> None:
        mock = _make_populated_ene_mock()
        ctl = EneWinUsbController(mock)
        self.assertEqual(ctl.read_fan_rpm(0), 1450)
        self.assertEqual(ctl.read_fan_duty(0), 65)


class TestEneAuraHidControllerAndUsbDiscovery(unittest.TestCase):
    def test_aura_hid_probe_and_effect(self) -> None:
        fw_reply = bytearray(AURA_HID_PACKET_SIZE)
        fw_reply[0] = AURA_HID_REPORT_ID
        fw_reply[1] = 0x02
        fw_reply[2:14] = b"AULA3-AR32-0"
        cfg_reply = bytearray(AURA_HID_PACKET_SIZE)
        cfg_reply[0] = AURA_HID_REPORT_ID
        cfg_reply[1] = 0x30
        cfg_reply[6] = 6
        cfg_reply[28] = 3

        hid = MockHidTransport(responses=[bytes(fw_reply), bytes(cfg_reply)])
        ctl = EneAuraHidController(hid)
        info = ctl.probe()
        self.assertEqual(info.firmware_string, "AULA3-AR32-0")
        self.assertEqual(info.num_fixed_leds, 6)
        self.assertEqual(info.num_argb_headers, 3)
        self.assertEqual(len(hid.written), 2)
        self.assertEqual(hid.written[0][:2], bytes([0xEC, 0x82]))
        self.assertEqual(hid.written[1][:2], bytes([0xEC, 0xB0]))

        ctl.set_effect_mode(0, 0x01, (0xAA, 0xBB, 0xCC), commit=True)
        self.assertEqual(len(hid.written), 5)
        self.assertEqual(hid.written[2][:6], bytes([0xEC, 0x35, 0x00, 0x00, 0x00, 0x01]))
        self.assertEqual(hid.written[4][:3], bytes([0xEC, 0x3F, 0x55]))

    def test_discover_usb_devices_from_mock_sysfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sys"
            dev = root / "1-7"
            dev.mkdir(parents=True)
            (dev / "idVendor").write_text("0cf2\n")
            (dev / "idProduct").write_text("7750\n")
            (dev / "busnum").write_text("1\n")
            (dev / "devnum").write_text("9\n")
            (dev / "manufacturer").write_text("ENE\n")
            (dev / "product").write_text("MS-ARGB\n")
            (dev / "serial").write_text("9876543210\n")
            (dev / "bNumInterfaces").write_text("2\n")

            found = discover_usb_devices(vid=0x0CF2, pid=0x7750, sysfs_root=root, dev_root="/dev/bus/usb")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].dev_path, "/dev/bus/usb/001/009")
            self.assertEqual(found[0].product, "MS-ARGB")
            self.assertEqual(found[0].num_interfaces, 2)


if __name__ == "__main__":
    unittest.main()
