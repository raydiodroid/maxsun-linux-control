"""Unit tests for the MAXSUN View (0416:5021) USB HID screen driver."""

from __future__ import annotations

import struct
import unittest

from PIL import Image

from maxsun_control.hidraw import MockHidTransport
from maxsun_control.ms_view import (
    CMD_DEVICE_STATE,
    CMD_FLASH_MEDIA,
    CMD_REAL_JPG,
    CMD_SCREEN_CLEAR,
    CMD_SCREEN_CLOSE,
    CMD_SCREEN_LIGHT,
    CMD_SCREEN_OPEN,
    CMD_SCREEN_RESET,
    CMD_SLEEP_PLAY,
    CMD_SYNC_JPG,
    DATA_CHUNK_SIZE,
    MaxsunViewController,
    MaxsunViewSafetyError,
    _build_cmd_header,
    build_device_state_frame,
    build_real_jpg_header,
    build_screen_brightness_frame,
    build_screen_clear_frame,
    build_screen_close_frame,
    build_screen_open_frame,
    build_screen_reset_frame,
    build_sleep_play_frame,
    build_sync_jpg_header,
    calc_byte_checksum,
    calc_pack_count,
    iter_data_chunks,
    parse_device_state,
)


class MaxsunViewProtocolTests(unittest.TestCase):
    def test_simple_control_frames_exact_bytes(self) -> None:
        self.assertEqual(build_device_state_frame()[:5], bytes([CMD_DEVICE_STATE, 0x01, 0x00, 0x80, 0x00]))
        self.assertEqual(len(build_device_state_frame()), 64)

        self.assertEqual(build_screen_open_frame()[:5], bytes([CMD_SCREEN_OPEN, 0x01, 0x00, 0x80, 0x01]))
        self.assertEqual(build_screen_close_frame()[:5], bytes([CMD_SCREEN_CLOSE, 0x01, 0x00, 0x80, 0x01]))
        self.assertEqual(build_screen_reset_frame()[:5], bytes([CMD_SCREEN_RESET, 0x01, 0x00, 0x80, 0x01]))
        self.assertEqual(build_screen_clear_frame()[:5], bytes([CMD_SCREEN_CLEAR, 0x01, 0x00, 0x80, 0x00]))
        self.assertEqual(build_screen_brightness_frame(75)[:5], bytes([CMD_SCREEN_LIGHT, 0x01, 0x00, 0x80, 75]))
        self.assertEqual(build_sleep_play_frame(True)[:5], bytes([CMD_SLEEP_PLAY, 0x01, 0x00, 0x80, 1]))
        self.assertEqual(build_sleep_play_frame(False)[:5], bytes([CMD_SLEEP_PLAY, 0x01, 0x00, 0x80, 0]))

    def test_brightness_bounds(self) -> None:
        with self.assertRaises(ValueError):
            build_screen_brightness_frame(-1)
        with self.assertRaises(ValueError):
            build_screen_brightness_frame(101)

    def test_firmware_flash_command_blocked(self) -> None:
        with self.assertRaises(MaxsunViewSafetyError):
            _build_cmd_header(CMD_FLASH_MEDIA, b"\x04\x01\x00\x00\x00")

        ctrl = MockHidTransport()
        bulk = MockHidTransport()
        dev = MaxsunViewController(ctrl, bulk, inter_header_delay_s=0)
        bad = bytearray(64)
        bad[0] = CMD_FLASH_MEDIA
        bad[1] = 0x01
        bad[3] = 0x80
        bad[4] = 0x04
        with self.assertRaises(MaxsunViewSafetyError):
            dev._write_cmd(bytes(bad))
        self.assertEqual(len(ctrl.written), 0)

    def test_real_jpg_and_sync_jpg_headers(self) -> None:
        payload = bytes(range(256)) * 5  # 1280 bytes -> 2 packets
        self.assertEqual(calc_pack_count(len(payload)), 2)
        expected_sum = sum(payload) & 0xFFFFFFFF
        self.assertEqual(calc_byte_checksum(payload), expected_sum)

        hdr = build_real_jpg_header(payload)
        self.assertEqual(len(hdr), 64)
        self.assertEqual(hdr[:4], bytes([CMD_REAL_JPG, 0x01, 0x00, 0x80]))
        packs, csum, size = struct.unpack_from("<III", hdr, 4)
        self.assertEqual((packs, csum, size), (2, expected_sum, 1280))

        shdr = build_sync_jpg_header(payload, slot=2)
        self.assertEqual(shdr[:5], bytes([CMD_SYNC_JPG, 0x01, 0x00, 0x80, 2]))
        spacks, scsum, ssize = struct.unpack_from("<III", shdr, 5)
        self.assertEqual((spacks, scsum, ssize), (2, expected_sum, 1280))

    def test_chunk_zero_padding(self) -> None:
        chunks = iter_data_chunks(b"ABC" * 400)  # 1200 bytes
        self.assertEqual(len(chunks), 2)
        self.assertEqual(len(chunks[0]), DATA_CHUNK_SIZE)
        self.assertEqual(len(chunks[1]), DATA_CHUNK_SIZE)
        self.assertTrue(chunks[1][176:] == bytes(DATA_CHUNK_SIZE - 176))

    def test_query_state_and_realtime_image_mock_roundtrip(self) -> None:
        reply = bytearray(64)
        reply[0:4] = b"\x01\x01\x00\x80"
        reply[4] = 0x02
        reply[5] = 16  # Firmware V16
        reply[9] = 0
        reply[10] = 0
        struct.pack_into("<I", reply, 14, 0x12345678)
        reply[19] = 1

        ctrl = MockHidTransport(responses=[bytes(reply)])
        bulk = MockHidTransport()
        dev = MaxsunViewController(ctrl, bulk, inter_header_delay_s=0)

        state = dev.query_state()
        self.assertTrue(state.is_ready)
        self.assertEqual(state.firmware_version, 16)
        self.assertEqual(state.media_checksum, 0x12345678)
        self.assertEqual(ctrl.written[0][0], 0x00)  # Report ID 0x00 prepended
        self.assertEqual(len(ctrl.written[0]), 65)

        img = Image.new("RGB", (412, 960), (10, 20, 30))
        chunks = dev.send_realtime_image(img, quality=80)
        self.assertGreater(chunks, 0)
        self.assertEqual(len(bulk.written), chunks)
        self.assertTrue(all(len(pkt) == 1025 and pkt[0] == 0x00 for pkt in bulk.written))

    def test_parse_device_state_short_reply(self) -> None:
        st = parse_device_state(b"")
        self.assertFalse(st.is_ready)
        self.assertFalse(st.header_valid)


if __name__ == "__main__":
    unittest.main()
