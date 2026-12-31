# maxsun-linux-control

**English** | [简体中文](README.zh-CN.md)

Open-source Linux driver, CLI (`maxsun-ctl`), and telemetry daemon for **MAXSUN** motherboard onboard RGB lighting and **MAXSUN View** 3.4" USB LCD screens — built and reverse-engineered for the **MAXSUN MS-iCraft Z890 Pacific** on Ubuntu 24.04.

![maxsun-linux-control showcase](docs/assets/demo-showcase.png)

- **Zero native C/libusb build dependencies**: talks directly to Linux `/dev/hidraw*` and `/dev/bus/usb/BBB/DDD` (`USBDEVFS_CONTROL`) using Python's standard library + `Pillow`.
- **Hardware-safe by design**: firmware-flashing opcodes (`0416:5021` `cmd=0x02 sub=0x04`) and ENE 8051 flash/erase/reset registers (`0cf2:7750` `0xF000..0xFFFF`) are **unconditionally blocked** in driver code.

## Supported Hardware

| Subsystem | USB VID:PID | Product String | Protocol |
| --- | --- | --- | --- |
| **Onboard 3.4" LCD (`MAXSUN View`)** | `0416:5021` | `Maxsun USB_HID` | Dual HID (`input0` 64B cmd/ACK + `input1` 1024B bulk JPEG `412×960`) |
| **Onboard ARGB Controller (`MAXSUN Sync`)** | `0cf2:7750` | `ENE MS-ARGB` | ENE `SK43` EP0 USB Control Transfer registers (`0xC0/0x81`, `0x40/0x80`) + Interface 1 HID `0xEC` fallback |

Full reverse-engineered protocol notes and binary provenance live in [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

## Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### udev Rules (Non-Root Access)

```bash
sudo cp udev/60-maxsun-linux-control.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=hidraw --subsystem-match=usb
```

Make sure your user is in the `plugdev` group (or logged into a local seat with `uaccess`).

## Quick Start (`maxsun-ctl`)

### 1. Read-Only Hardware Probe

```bash
# Sysfs discovery only
maxsun-ctl probe

# Read-only live probe (LCD firmware/ready state + ARGB groups/LED counts)
maxsun-ctl probe --live
```

### 2. Onboard 3.4" LCD (`0416:5021`)

```bash
# Query LCD firmware & readiness
maxsun-ctl screen status

# Push a live multi-GPU / CPU / RAM telemetry dashboard frame (RAM-only, no flash wear)
maxsun-ctl screen dashboard --title "Z890 PACIFIC"

# Render a preview PNG without touching hardware
maxsun-ctl screen dashboard --dry-run --save-preview /tmp/preview.png

# Push a custom image (auto-fit to 412x960)
maxsun-ctl screen image ./wallpaper.png --fit cover --quality 85

# Backlight & power control
maxsun-ctl screen brightness 80
maxsun-ctl screen on
maxsun-ctl screen off
```

### 3. Onboard ARGB Lighting (`0cf2:7750`)

```bash
# Static color across all ARGB groups (supports hex or color names)
maxsun-ctl rgb static "#00d4ff" --brightness 80
maxsun-ctl rgb static emerald --group 0

# Dynamic per-LED flowing light preview (aurora, ocean, rainbow, cyber, temp-flow)
maxsun-ctl rgb flow aurora --brightness 75 --fps 15 --speed 0.55 --duration 10

# Hardware MCU RGB effect (off, static, breathing, strobe, cycle, rainbow, wave, ...)
maxsun-ctl rgb effect rainbow --speed 0 --brightness 75

# Turn off all motherboard ARGB headers
maxsun-ctl rgb off

# Read-only ENE EC fan tachometer query
maxsun-ctl rgb fans
```

### 4. Continuous Telemetry & Dynamic Flowing RGB Daemon

```bash
# Live multi-GPU dashboard every 2s + smooth dedicated-thread per-LED flowing RGB (15 fps)
# Modes: aurora (default), ocean, rainbow, cyber, temp-flow, hw-effect, temp, static, none
maxsun-ctl daemon --interval 2.0 --screen-mode dashboard --rgb-mode aurora --rgb-fps 15 --rgb-speed 0.55 --rgb-brightness 75
```

An example systemd user service is provided in [`systemd/maxsun-control.service`](systemd/maxsun-control.service).
You can switch the running daemon's lighting preset anytime via `~/.config/maxsun-control.env`:

```bash
cat <<'EOF' > ~/.config/maxsun-control.env
MAXSUN_RGB_MODE=aurora
MAXSUN_RGB_BRIGHTNESS=75
MAXSUN_RGB_FPS=15
MAXSUN_RGB_SPEED=0.55
EOF
systemctl --user restart maxsun-control.service
```

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT — see [`LICENSE`](LICENSE).
