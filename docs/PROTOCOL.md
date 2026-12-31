# MAXSUN MS-iCraft Z890 Pacific — USB HID Protocol Specification

This document records the reverse-engineered USB HID protocols for the two onboard controllers on the **MAXSUN MS-iCraft Z890 Pacific** motherboard (`BIOS E2.2D`), separated strictly into:

- **Hardware-observed facts**: captured directly from Linux `/sys/class/hidraw/hidraw*/device/{uevent,report_descriptor}`.
- **Binary-observed facts**: extracted via static disassembly and DWARF debug analysis of the official MAXSUN Windows utilities (`MAXSUN_View.exe` V2.0.0.4 and `MAXSUN Sync` / `MAXSUN_RGB` V1.1.9).
- **Hardware-verified behavior**: confirmed on live Linux hardware (`MAXSUN MS-iCraft Z890 Pacific`).

---

## 1. Onboard 3.4" Display Controller — `0416:5021` (`Maxsun USB_HID` / MAXSUN View)

### 1.1 Hardware USB HID Descriptors (Observed on MS-iCraft Z890 Pacific)

- **VID:PID**: `0416:5021` (Nuvoton Technology Corp., product string `Maxsun USB_HID`)
- **Interfaces**: 2 HID interfaces on the same onboard USB device:
  - **Interface 0 (`input0`) — Command & ACK channel**:
    - Report Descriptor (27 bytes): `05 01 09 00 a1 01 15 00 25 ff 19 01 29 08 95 40 75 08 81 02 19 01 29 08 91 02 c0`
    - Unnumbered HID report (no Report ID): **64-byte Input**, **64-byte Output**.
    - On Linux `/dev/hidraw*` and `hidapi`, prepend a single `0x00` Report ID byte on write (**65 bytes total**).
  - **Interface 1 (`input1`) — Bulk Media channel**:
    - Report Descriptor (27 bytes): `05 01 09 00 a1 01 15 00 25 ff 19 01 29 08 95 80 75 40 81 02 19 01 29 08 91 02 c0`
    - Unnumbered HID report (no Report ID): **1024-byte Input**, **1024-byte Output** (`128 × 64 bits`).
    - On Linux `/dev/hidraw*` and `hidapi`, prepend a single `0x00` Report ID byte on write (**1025 bytes total**).

### 1.2 Static Binary Provenance

- **Artifact**: `MAXSUN_View_V2.0.0.4_Setup.exe` (NSIS-3 Unicode) → `MAXSUN_View.exe` (32-bit MinGW Qt5 PE32 with intact DWARF-4 debug sections).
- **Key Compile Units & Symbols**:
  - `..\MAXSUN\usbhidapi.cpp` (`USBHidApi::openHid(0, 1)` at `0x00470d64`, `setData` at `0x0047154a`, `getResponse` at `0x004717b4`, `slot_usbSendData` at `0x00471ace`).
  - `..\MAXSUN\usbprotocol.cpp` (`USBProtocol::frame*`, `checkDeviceState`, `checkCommonResData`, `calcFilePackCount`, `calcFileSizeCount`, `calcFileChecksum` at `0x0047223e..0x00476ed4`).
  - `..\MAXSUN\mainwidget.cpp` (`onUsbHidInit` at `0x0041eb9c`, `onUsbParseStateData` at `0x0041fcbc`, `onUsbSendRealJPG` at `0x00420efc` / `0x004213ac`, `slot_usbRecvData` at `0x00421e74`, `slot_lightValueChange` at `0x00458fa2`).

### 1.3 Command Frame Layout (`input0`, 64-byte payload)

All commands are zero-initialized 64-byte payloads with a common 4-byte header:

| Offset | Value / Type | Meaning |
| --- | --- | --- |
| `0` | `uint8` | Command opcode (`cmd`) |
| `1` | `0x01` | Constant version/direction marker |
| `2` | `0x00` | Constant reserved byte |
| `3` | `0x80` | Constant host-to-device flag (`-0x80` signed char) |
| `4..63` | Command payload | Command arguments (zero-padded to 64 bytes) |

### 1.4 Command Opcode Table (Observed in `USBProtocol`)

| Opcode | Method | `buf[4..]` Layout | Notes |
| --- | --- | --- | --- |
| `0x01` | `frameDeviceState()` | All `0x00` | Read-only status query. Reply echoes `01 01 00 80`, `resp[4]` mode, `resp[5]` firmware version (e.g. `16`), `resp[9]==0 && resp[10]==0 && resp[19]==1` ready, `resp[14:18]` LE32 stored media checksum. |
| `0x02` | `frameVideoH264(path, slot)` / `frameImageJpg(img, slot)` | `buf[4]=slot (u8)`, `buf[5:9]=pack_count (u32le)`, `buf[9:13]=checksum (u32le)`, `buf[13:17]=byte_size (u32le)` | Flash-stored H.264 video (`416×960` Baseline Level 1.0) or JPG. Completion ACK `0xA2`. **WARNING: `buf[4] == 0x04` is `frameFwUpdate` (firmware flash) — PERMANENTLY BLOCKED in `maxsun-linux-control`.** |
| `0x03` | `frameSyncJpg(img, slot)` | `buf[4]=slot (0..5)`, `buf[5:9]=pack_count`, `buf[9:13]=checksum`, `buf[13:17]=byte_size` | Synced `412×960` baseline JPEG. Wait for `input0` echo ACK (`resp[0]==0x03`), stream 1024B chunks on `input1`, wait for `0xA3`. |
| `0x04` | `frameSyncPng(img)` | `buf[4:8]=pack_count`, `buf[8:12]=checksum`, `buf[12:16]=byte_size` | Raw ARGB32 (`QImage::Format_ARGB32`, `format==5`) `412×960` overlay buffer. Completion/ready ACK `0xBE`. |
| `0x07` | `frameScreenOpen()` | `buf[4]=0x01` | Turn screen ON; device echoes frame on `input0`. |
| `0x08` | `frameScreenClose()` | `buf[4]=0x01` | Turn screen OFF; device echoes frame on `input0`. |
| `0x0A` | `frameScreenReset()` | `buf[4]=0x01` | Reset display controller. |
| `0x0C` | `frameScreenLight(pct)` | `buf[4]=pct (0..100)` | Set backlight brightness in percent (`0..100`). |
| `0x0D` | `frameVideoHtxt(path, slot)` | `buf[4]=slot`, `buf[5:9]=pack_count`, `buf[9:13]=checksum`, `buf[13:17]=byte_size` | Upload H.264 NAL frame-length index file (`.htxt`). Completion ACK `0xAD`. |
| `0x0E` | `frameRealJpg(img)` | `buf[4:8]=pack_count`, `buf[8:12]=checksum`, `buf[12:16]=byte_size` | **Live real-time `412×960` JPEG frame push (RAM, no flash wear)**. Send 64B header on `input0`, sleep ~1–2 ms, stream 1024B zero-padded chunks on `input1`. |
| `0x0F` | `frameScreenClear()` | All `0x00` | Clear overlay layer. |
| `0x10` | `frameSleepPlay(en)` | `buf[4]=0 or 1` | Toggle playback during system sleep. |
| `0x11` | `frameCheckSelf(en)` | `buf[4]=0 or 1` | Toggle self-check mode. |

### 1.5 Checksum & Packetization (`USBProtocol::calc*` & `USBHidApi::slot_usbSendData`)

- `pack_count = (len(payload) + 1023) // 1024` (encoded as `uint32` little-endian).
- `checksum = sum(payload) & 0xFFFFFFFF` (unsigned byte sum, encoded as `uint32` little-endian).
- `byte_size = len(payload)` (encoded as `uint32` little-endian).
- Bulk transfer splits `payload` into sequential 1024-byte chunks; the final partial chunk is right-padded with `0x00` bytes to 1024 bytes. Each chunk is written to `input1` with leading Report ID `0x00` (1025 bytes).

### 1.6 Resolution Detail

- **JPEG & ARGB32 overlay (`0x0E`, `0x03`, `0x04`)**: Official `MainWidget` explicitly scales frames to **`412 × 960`** (`0x19C × 0x3C0`) before encoding (`onUsbSendRealJPG` at `0x00420fa6`, `onUsbSendSyncPNG` at `0x0042180e`, `onBlendThemeJPGImage` at `0x0042e793`).
- **H.264 video (`0x02`)**: Encoded at **`416 × 960`** (`0x1A0 × 0x3C0`, 16-pixel macroblock aligned) using `libx264 -profile:v baseline -level 1.0 -crf 18 -r 24 -an -f h264`.

---

## 2. Onboard Motherboard RGB Controller — `0cf2:7750` (`ENE MS-ARGB`)

### 2.1 Hardware USB Descriptors (Observed on MS-iCraft Z890 Pacific)

- **VID:PID**: `0cf2:7750` (ENE Technology Inc., product string `MS-ARGB`, factory serial `9876543210`)
- **Topology**: Onboard USB device, `bNumInterfaces = 2`:
  - **Interface 0**: Vendor-specific WinUSB interface (auto-matched on Windows via WCID / MS OS descriptors to `SK43.dll` GUID `{6987b675-8cbc-4bd3-a557-c627cea223dc}` for normal runtime, `{8b0f5a33-31d5-4532-b75b-79d41c7c3283}` for bootloader).
  - **Interface 1 (`input1`)**: HID Vendor-Defined interface (`UsagePage 0xFF72`, `Usage 0xA1`, Report ID `0xEC`, 64-byte payload / 65 bytes including Report ID).

### 2.2 Static Binary Provenance

- **Artifact**: `MAXSUN_RGB.zip` → `MAXSUNSetup.msi` (`MAXSUN Sync` V1.1.9, Dec 10 2024):
  - **`SK43.dll`** (PE32, PDB `EneEc_dll.pdb`, chip family `0x7750` referenced at `0x10004a09`, `0x1000535c`, `0x10005895`, `0x10007542`, `0x100088bc`, `0x10008c73`).
  - **`CppWindowsService.exe`** (PE32 lighting service importing `SK43.dll!Ec_Init`, `Ec_Exit`, `Ec_GetTotalGroupNum`, `Ec_GetGroupLedNum`, `Ec_WriteRegs`, `EneSDKSetColor`).
- **Ruled-out legacy HALs inside `MAXSUN_RGB.zip`**:
  - `MaxSunMBLightHalSetup.exe`: legacy I2C STC MCU (`0x43`) via `\\.\MXLC0001`.
  - `MaxSunScreenLightHalSetup.exe`: Windows named-pipe bridge `\\.\pipe\MAXSUN_RGBSERVER`.
  - `Aac3572MbHal_x64.exe`: ASUS-only `0x0B05` USB VIDs.

### 2.3 Primary Transport — WinUSB EP0 Vendor Control Transfers (`SK43.dll`)

`SK43.dll` accesses the ENE 6K7750 16-bit/32-bit internal XDATA register space directly over Endpoint 0 USB Control Transfers (`0x10004430` read, `0x100044f0` write; chunked at max `0x1000` bytes per transfer):

| Operation | `bmRequestType` | `bRequest` | `wValue` | `wIndex` | `wLength` |
| --- | --- | --- | --- | --- | --- |
| **ReadRegs(`addr`, `len`)** | `0xC0` (IN \| Vendor \| Device) | `0x81` | `(addr >> 16) & 0xFFFF` | `addr & 0xFFFF` | `1..0x1000` |
| **WriteRegs(`addr`, `buf`)** | `0x40` (OUT \| Vendor \| Device) | `0x80` | `(addr >> 16) & 0xFFFF` | `addr & 0xFFFF` | `1..0x1000` |

Because `bmRequestType` targets the **Device** recipient (`0x00`), Linux `usbdevfs` (`USBDEVFS_CONTROL` ioctl on `/dev/bus/usb/BBB/DDD`) can perform these control transfers without detaching `usbhid` from Interface 1.

### 2.4 Register Map (Observed in `SK43.dll` & `CppWindowsService.exe`)

| Address | Size | Access | Meaning / Binary Evidence |
| --- | --- | --- | --- |
| `0xB500` | 5 B | RO | WinUSB firmware probe (`0x10004125`): expects `resp[0] == 0x71` and `resp[3] in {0x00, 0x01}`. |
| `0x4000` | 2 B | RO | Chip / connection status (`Ec_CheckConnected`). |
| `0xE0A1` | 1 B | RO | Total ARGB lighting group count (`Ec_GetTotalGroupNum`). |
| `0xE0A2 + 2*g` | 2 B (`>H`) | RO | Big-endian `uint16` LED count for group `g` (`Ec_GetGroupLedNum` / `EneSDKSetColor`). |
| `0xE300 + 3*sum(counts[:g])` | `3 * N` B | RW | Per-LED RGB RAM for group `g` (`EneSDKSetColor` at `0x100022d0`). **Wire byte order is `[R, B, G]`**: `MyEneDevice::Apply()` (`0x404330`) packs `(B<<16)\|(G<<8)\|R` (`[R, G, B, 0]`) and `EneSDKSetColor` (`0x100023f2`) writes `[in[0], in[2], in[1]]`. |
| `0xE021 + g*0x10` | 1 B | RW | Group `g` effect ID (`0x00` Off, `0x01` Static/Direct verified in `MyEneDevice::Apply()`, `0x02..0x0B` ENE built-in effects). |
| `0xE022 + g*0x10` | 1 B | RW | Group `g` effect speed (`EneSDKSetEffect` at `0x10002647`). |
| `0xE023 + g*0x10` | 1 B | RW | Group `g` effect direction (`0` forward, `1` reverse). |
| `0xE029 + g*0x10` | 1 B | RW | Group `g` hardware brightness/dimming register (`EneSDKSetEffect`). **Hardware quirk**: BIOS defaults this register to `0x00` for full brightness; writing raw percentages such as `75` (`0x4B`) dims LEDs to black. Keep `0x00` and scale RGB values in `0xE300` instead. |
| `0xE02F + g*0x10` | 1 B | W | Group `g` **commit** register — write `0x01` to latch colors/effect (`MyEneDevice::Apply()` at `0x404400` / `0x40446c`). |
| `0xE800 + 2*f` | 2 B | RO | Fan `f` tachometer RPM (`Ec_GetFanRPM`). |
| `0xE830 + 2*f` | 1 B | RO | Fan `f` PWM duty (`Ec_GetFanDuty`). |
| `0xF000..0xFFFF` | — | **FORBIDDEN** | 8051 MCU flash / SROW erase / stop-reset registers (`Ec_EraseSrow`, `Ec_WriteSrow`, `Ec_ResetAndStop`). **Unconditionally blocked in `maxsun-linux-control`.** |

### 2.5 Secondary Interface — HID Report ID `0xEC` (Interface 1)

Interface 1 exposes a 65-byte HID channel (`UsagePage 0xFF72 / Usage 0xA1`, Report ID `0xEC`). On live `MS-iCraft Z890 Pacific` hardware, `0xEC 0x82` and `0xEC 0xB0` return empty responses, confirming that lighting control on this board runs through the primary **Interface 0 / EP0 `SK43` register protocol** (`0xC0/0x81`, `0x40/0x80`).

---

## 3. Live Hardware Verification Log (`MAXSUN MS-iCraft Z890 Pacific`, Ubuntu 24.04)

Verified on live Linux hardware (`/dev/hidraw*` & `/dev/bus/usb/BBB/DDD`, non-root via `udev/60-maxsun-linux-control.rules`):

1. **`0416:5021` (`Maxsun USB_HID` 3.4" LCD)**:
   - `CMD_DEVICE_STATE (0x01)` returned valid `01 01 00 80` header, **`firmware_version = 18` (`0x12`)**, `mode = 1`, `is_ready = true`.
   - `CMD_REAL_JPG (0x0E)` live push of `412×960` baseline JPEG (~53 × 1024-byte packets on `input1`, ~118 ms per frame) succeeded without error, updated live device state (`ready = true`, `checksum = 0x00000000`), and was visually confirmed displaying crisp portrait telemetry on the onboard 3.4" screen with `rotate=0`.
2. **`0cf2:7750` (`ENE MS-ARGB`)**:
   - `lsusb -v` confirmed Interface 0 is `bInterfaceClass = 255` (Vendor Specific, EP0 control only) and Interface 1 is HID (`wDescriptorLength = 36`, Report ID `0xEC`).
   - EP0 `ReadRegs` (`0xC0 / 0x81`):
     - `0xB500` (5B) → `71 43 ff 01 02` (`fw_probe_valid = true`).
     - `0x4000` (2B) → `77 43` (ENE 6K7740/7750 family).
     - `0xE0A1` (1B) → `5` groups; `0xE0A2` (10B BE16) → **`[128, 128, 1, 1, 6]`** (264 total LEDs).
     - Default BIOS register snapshot (`0xE020..0xE02F`): `00 05 00 00 00 05 00 00 00 00 00 00 00 00 00 00` (effect `0x05` Rainbow, speed `0x00`, brightness register `0x00`).
     - `0xE800` fan registers return repeating `ff 00 / 00 ff / 00 00` on this standalone USB ARGB chip (not wired to motherboard fan tachometers on Z890 Pacific).
   - EP0 `WriteRegs` (`0x40 / 0x80`):
     - Writing contiguous `[R, B, G]` color RAM (`0xE300..0xE617`, 792 bytes) takes ~3.8 ms over USB, while the 8051 MCU takes **`37–57 ms`** to process and auto-clear `0xE02F` (`commit = 0x01`). Running a dedicated RGB worker thread at **15 fps (`66.7 ms/frame`)** decoupled from `nvidia-smi` and LCD HID I/O produces smooth, stutter-free per-LED flowing animations (`aurora`, `ocean`, `rainbow`, `cyber`, `temp-flow`).
     - Hardware MCU native effects (e.g. `0x05` Rainbow) require `0xE029 = 0x00`; writing raw percentage values such as `0x4B` (`75`) causes the hardware effect to go dark.
