"""Command-line interface (`maxsun-ctl`) for MAXSUN motherboard RGB & View LCD hardware."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Sequence

from . import PID_MAXSUN_VIEW, PID_MS_ARGB, VID_ENE, VID_NUVOTON, __version__
from .hidraw import discover_hidraw_devices
from .ms_argb import (
    EFFECT_NAME_TO_ID,
    FLOW_PRESET_NAMES,
    EneAuraHidController,
    EneWinUsbController,
    generate_flow_frame,
    parse_color,
    resolve_effect_id,
    scale_brightness,
    temp_flow_speed_multiplier,
    temp_to_argb_color,
)
from .ms_view import (
    MaxsunViewController,
    encode_image_for_view,
    find_maxsun_view_interfaces,
)
from .renderer import DEFAULT_HEIGHT, DEFAULT_WIDTH, prepare_custom_image, render_telemetry_dashboard
from .telemetry import TelemetryCollector
from .usb_control import discover_usb_devices


def _lock_file_path(name: str) -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and Path(runtime_dir).is_dir():
        return Path(runtime_dir) / f"maxsun-control-{name}.lock"
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path("/tmp") / f"maxsun-control-{uid}-{name}.lock"


@contextlib.contextmanager
def device_lock(name: str, timeout_s: float = 5.0) -> Iterator[None]:
    """Advisory per-controller file lock to prevent interleaved USB/HID frames."""
    path = _lock_file_path(name)
    flags = os.O_CREAT | os.O_RDWR
    fd = os.open(str(path), flags, 0o600)
    try:
        deadline = time.monotonic() + max(0.05, timeout_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for lock {path} (another maxsun-ctl process is busy)"
                    ) from None
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


class _RateLimitedLogger:
    """Rate-limit repetitive daemon warnings so journal logs stay clean."""

    def __init__(self, min_interval_s: float = 60.0) -> None:
        self._min_interval_s = min_interval_s
        self._last_sent: dict[str, float] = {}

    def warn(self, key: str, message: str) -> None:
        now = time.monotonic()
        last = self._last_sent.get(key)
        if last is None or (now - last) >= self._min_interval_s:
            self._last_sent[key] = now
            print(f"[daemon] WARN: {message}", file=sys.stderr)

    def reset(self, key: str, recovery_message: str | None = None) -> None:
        was_failing = key in self._last_sent
        self._last_sent.pop(key, None)
        if was_failing and recovery_message:
            print(f"[daemon] INFO: {recovery_message}", file=sys.stderr)


def _run_probe(live: bool = False, as_json: bool = False) -> int:
    usb_argb = discover_usb_devices(vid=VID_ENE, pid=PID_MS_ARGB)
    hid_argb = discover_hidraw_devices(vid=VID_ENE, pid=PID_MS_ARGB)
    hid_view = discover_hidraw_devices(vid=VID_NUVOTON, pid=PID_MAXSUN_VIEW)
    view_ctrl, view_bulk = find_maxsun_view_interfaces()

    report: dict[str, Any] = {
        "version": __version__,
        "devices": {
            "argb_usb": [
                {
                    "dev_path": d.dev_path,
                    "sysfs": d.sysfs_name,
                    "vid_pid": d.vid_pid,
                    "manufacturer": d.manufacturer,
                    "product": d.product,
                    "serial": d.serial,
                    "num_interfaces": d.num_interfaces,
                }
                for d in usb_argb
            ],
            "argb_hidraw": [
                {
                    "path": d.path,
                    "vid_pid": d.vid_pid,
                    "name": d.name,
                    "interface": d.interface,
                    "usage_page": f"0x{d.descriptor.usage_page:04X}" if d.descriptor.usage_page is not None else None,
                    "usage": f"0x{d.descriptor.usage:02X}" if d.descriptor.usage is not None else None,
                    "report_ids": [f"0x{r:02X}" for r in d.descriptor.report_ids],
                    "input_bytes": d.descriptor.input_bytes,
                    "output_bytes": d.descriptor.output_bytes,
                }
                for d in hid_argb
            ],
            "view_hidraw": [
                {
                    "path": d.path,
                    "vid_pid": d.vid_pid,
                    "name": d.name,
                    "interface": d.interface,
                    "role": (
                        "control_64b"
                        if (view_ctrl and d.path == view_ctrl.path)
                        else "bulk_1024b"
                        if (view_bulk and d.path == view_bulk.path)
                        else "unknown"
                    ),
                    "input_bytes": d.descriptor.input_bytes,
                    "output_bytes": d.descriptor.output_bytes,
                }
                for d in hid_view
            ],
        },
        "live": {},
    }

    if live:
        # 1. Strictly read-only MAXSUN View query (0x01)
        if view_ctrl is not None:
            try:
                with device_lock("view"), MaxsunViewController.open_default() as view:
                    st = view.query_state(timeout_ms=1000)
                report["live"]["view"] = {
                    "ok": True,
                    "header_valid": st.header_valid,
                    "mode": st.mode,
                    "firmware_version": st.firmware_version,
                    "is_ready": st.is_ready,
                    "status_b9": st.status_b9,
                    "status_b10": st.status_b10,
                    "ready_b19": st.ready_b19,
                    "media_checksum": f"0x{st.media_checksum:08X}",
                    "raw_prefix": st.raw[:20].hex(),
                }
            except Exception as exc:
                report["live"]["view"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            report["live"]["view"] = {"ok": False, "error": "0416:5021 not found"}

        # 2. Strictly read-only ENE MS-ARGB WinUSB EP0 probe (SK43.dll)
        if usb_argb:
            try:
                with device_lock("argb"), EneWinUsbController.open(usb_argb[0].dev_path) as argb:
                    info = argb.probe()
                report["live"]["argb_winusb"] = {
                    "ok": True,
                    "fw_probe_valid": info.fw_probe_valid,
                    "fw_probe_raw": info.fw_probe_raw.hex(),
                    "connect_raw": info.connect_raw.hex(),
                    "total_groups": info.total_groups,
                    "group_led_counts": list(info.group_led_counts),
                    "total_leds": info.total_leds,
                }
            except Exception as exc:
                report["live"]["argb_winusb"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            report["live"]["argb_winusb"] = {"ok": False, "error": "0cf2:7750 USB node not found"}

        # 3. Strictly read-only ENE MS-ARGB Interface-1 HID 0xEC probe
        if hid_argb:
            try:
                with device_lock("argb"), EneAuraHidController.open(hid_argb[0].path) as hid_ctl:
                    hinfo = hid_ctl.probe()
                report["live"]["argb_hid_0xec"] = {
                    "ok": True,
                    "firmware_string": hinfo.firmware_string,
                    "firmware_raw_prefix": hinfo.firmware_raw[:20].hex(),
                    "config_table_prefix": hinfo.config_table_raw[:36].hex(),
                    "num_argb_headers": hinfo.num_argb_headers,
                    "num_fixed_leds": hinfo.num_fixed_leds,
                }
            except Exception as exc:
                report["live"]["argb_hid_0xec"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            report["live"]["argb_hid_0xec"] = {"ok": False, "error": "0cf2:7750 hidraw node not found"}

    if as_json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"maxsun-linux-control v{__version__}")
    print("=" * 60)
    print(f"[RGB] 0cf2:7750 USB nodes   : {len(usb_argb)}")
    for d in usb_argb:
        print(f"  - {d.dev_path} ({d.sysfs_name}) {d.manufacturer} {d.product} serial={d.serial} ifaces={d.num_interfaces}")
    print(f"[RGB] 0cf2:7750 hidraw nodes: {len(hid_argb)}")
    for d in hid_argb:
        rids = ",".join(f"0x{r:02X}" for r in d.descriptor.report_ids) or "none"
        print(f"  - {d.path} ({d.interface}) report_ids=[{rids}] in={d.descriptor.input_bytes}B out={d.descriptor.output_bytes}B")
    print(f"[LCD] 0416:5021 hidraw nodes: {len(hid_view)}")
    for d in hid_view:
        role = "control_64b" if (view_ctrl and d.path == view_ctrl.path) else "bulk_1024b" if (view_bulk and d.path == view_bulk.path) else "other"
        print(f"  - {d.path} ({d.interface}, {role}) in={d.descriptor.input_bytes}B out={d.descriptor.output_bytes}B")

    if live:
        print("-" * 60)
        print("Live Read-Only Hardware Probe:")
        for key in ("view", "argb_winusb", "argb_hid_0xec"):
            entry = report["live"].get(key, {})
            if entry.get("ok"):
                summary = {k: v for k, v in entry.items() if k != "ok"}
                print(f"  [{key}] OK: {summary}")
            else:
                print(f"  [{key}] ERR: {entry.get('error')}")
    return 0


def _open_argb_winusb(color_order: str) -> EneWinUsbController:
    return EneWinUsbController.open(color_order=color_order)


def _run_rgb(args: argparse.Namespace) -> int:
    backend: str = getattr(args, "backend", "winusb")
    color_order: str = getattr(args, "color_order", "rbg")
    group: int | None = getattr(args, "group", None)

    if args.rgb_cmd == "flow":
        stop_flag = False

        def _handle_flow_sig(_signum: int, _frame: object) -> None:
            nonlocal stop_flag
            stop_flag = True

        prev_int = signal.signal(signal.SIGINT, _handle_flow_sig)
        prev_term = signal.signal(signal.SIGTERM, _handle_flow_sig)
        fps = max(1.0, min(60.0, float(args.fps)))
        frame_dt = 1.0 / fps
        end_at = (time.monotonic() + float(args.duration)) if args.duration and args.duration > 0 else None
        phase = 0.0
        first_frame = True
        frames_sent = 0
        t_start = time.monotonic()
        try:
            with _open_argb_winusb(color_order) as ctl:
                counts = ctl.get_group_led_counts()
                targets = None if group is None else [group]
                t_prev = time.monotonic()
                next_frame_at = t_prev
                while not stop_flag:
                    now = time.monotonic()
                    if end_at is not None and now >= end_at:
                        break
                    dt = max(0.0, now - t_prev)
                    t_prev = now
                    phase = (phase + dt * 0.24 * float(args.speed)) % 1.0
                    all_groups = generate_flow_frame(
                        counts,
                        phase,
                        preset=args.preset,
                        brightness=args.brightness,
                        temp_c=args.temp,
                    )
                    frame_payload = all_groups if targets is None else [all_groups[targets[0]]]
                    with device_lock("argb"):
                        ctl.write_all_group_colors(
                            frame_payload,
                            groups=targets,
                            commit=True,
                            set_effect_static=first_frame,
                            color_order=color_order,
                        )
                    first_frame = False
                    frames_sent += 1
                    next_frame_at += frame_dt
                    sleep_s = next_frame_at - time.monotonic()
                    if sleep_s < -frame_dt * 2:
                        next_frame_at = time.monotonic()
                    elif sleep_s > 0 and not stop_flag:
                        time.sleep(min(sleep_s, 0.05))
        finally:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
        elapsed = max(0.001, time.monotonic() - t_start)
        print(
            f"ENE MS-ARGB flow={args.preset}: sent {frames_sent} frames in {elapsed:.2f}s "
            f"({frames_sent / elapsed:.1f} fps, brightness={args.brightness}%)"
        )
        return 0

    with device_lock("argb"):
        if args.rgb_cmd == "fans":
            with _open_argb_winusb(color_order) as ctl:
                for idx in range(args.count):
                    rpm = ctl.read_fan_rpm(idx)
                    duty = ctl.read_fan_duty(idx)
                    print(f"FAN{idx}: {rpm:5d} RPM  (duty raw={duty})")
            return 0

        if backend == "hid":
            with EneAuraHidController.open(color_order=color_order) as ctl:
                ch = 0 if group is None else group
                if args.rgb_cmd == "off":
                    ctl.set_effect_mode(ch, 0x00, (0, 0, 0), commit=True)
                    print(f"HID 0xEC channel {ch}: OFF")
                    return 0
                if args.rgb_cmd == "static":
                    rgb = scale_brightness(parse_color(args.color), args.brightness)
                    ctl.set_effect_mode(ch, 0x01, rgb, commit=True)
                    print(f"HID 0xEC channel {ch}: static RGB={rgb}")
                    return 0
                if args.rgb_cmd == "effect":
                    eff_id = resolve_effect_id(args.name)
                    rgb = scale_brightness(parse_color(args.color), args.brightness)
                    ctl.set_effect_mode(ch, eff_id, rgb, commit=True)
                    print(f"HID 0xEC channel {ch}: effect=0x{eff_id:02X} RGB={rgb}")
                    return 0
            return 0

        with _open_argb_winusb(color_order) as ctl:
            if args.rgb_cmd == "static":
                rgb = parse_color(args.color)
                groups = ctl.set_static_color(rgb, group=group, brightness=args.brightness, color_order=color_order)
                print(f"ENE MS-ARGB groups {groups}: static RGB={scale_brightness(rgb, args.brightness)} (order={color_order})")
                return 0
            if args.rgb_cmd == "off":
                groups = ctl.set_off(group=group)
                print(f"ENE MS-ARGB groups {groups}: OFF")
                return 0
            if args.rgb_cmd == "effect":
                eff_id = resolve_effect_id(args.name)
                rgb = parse_color(args.color) if args.color else None
                counts = ctl.get_group_led_counts()
                targets = list(range(len(counts))) if group is None else [group]
                for g in targets:
                    ctl.set_group_effect(
                        g,
                        eff_id,
                        color=rgb,
                        speed=args.speed,
                        direction=args.direction,
                        brightness=args.brightness,
                        color_order=color_order,
                    )
                print(
                    f"ENE MS-ARGB groups {targets}: effect={args.name} (0x{eff_id:02X}) "
                    f"speed={args.speed} dir={args.direction} brightness={args.brightness}%"
                )
                return 0
    return 1


def _run_screen(args: argparse.Namespace) -> int:
    if args.screen_cmd == "dashboard":
        collector = TelemetryCollector()
        sample = collector.sample()
        img = render_telemetry_dashboard(
            sample,
            width=DEFAULT_WIDTH,
            height=DEFAULT_HEIGHT,
            title=args.title,
            rotate=args.rotate,
        )
        if args.save_preview:
            out_path = Path(args.save_preview)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_path)
            print(f"Saved dashboard preview to {out_path} ({img.size[0]}x{img.size[1]})")
        if args.dry_run:
            jpeg_bytes = encode_image_for_view(img, quality=args.quality)
            print(f"Dry-run OK: encoded {len(jpeg_bytes)} bytes JPEG ({DEFAULT_WIDTH}x{DEFAULT_HEIGHT})")
            return 0
        with device_lock("view"), MaxsunViewController.open_default() as view:
            chunks = view.send_realtime_image(img, quality=args.quality)
        print(f"Pushed live telemetry dashboard ({chunks} x 1024B packets)")
        return 0

    if args.screen_cmd == "image":
        img = prepare_custom_image(
            args.path,
            width=DEFAULT_WIDTH,
            height=DEFAULT_HEIGHT,
            fit=args.fit,
            rotate=args.rotate,
        )
        jpeg_bytes = encode_image_for_view(img, quality=args.quality)
        if args.dry_run:
            print(f"Dry-run OK: encoded {len(jpeg_bytes)} bytes JPEG from {args.path}")
            return 0
        with device_lock("view"), MaxsunViewController.open_default() as view:
            if args.mode == "sync":
                chunks, ack = view.send_sync_jpeg(jpeg_bytes, slot=args.slot)
                print(f"Synced JPEG to slot {args.slot} ({chunks} packets, ack={ack[:8].hex()})")
            else:
                chunks = view.send_realtime_jpeg(jpeg_bytes)
                print(f"Pushed realtime JPEG ({chunks} packets, {len(jpeg_bytes)} bytes)")
        return 0

    with device_lock("view"), MaxsunViewController.open_default() as view:
        if args.screen_cmd == "status":
            st = view.query_state()
            print(
                f"MAXSUN View: header_valid={st.header_valid} fw=v{st.firmware_version} "
                f"mode={st.mode} ready={st.is_ready} checksum=0x{st.media_checksum:08X}"
            )
            return 0
        if args.screen_cmd == "on":
            ack = view.screen_on()
            print(f"Screen ON (ack={ack[:8].hex()})")
            return 0
        if args.screen_cmd == "off":
            ack = view.screen_off()
            print(f"Screen OFF (ack={ack[:8].hex()})")
            return 0
        if args.screen_cmd == "clear":
            ack = view.clear_overlay()
            print(f"Cleared overlay (ack={ack[:8].hex()})")
            return 0
        if args.screen_cmd == "reset":
            view.screen_reset()
            print("Sent screen reset (0x0A)")
            return 0
        if args.screen_cmd == "brightness":
            ack = view.set_brightness(args.percent)
            print(f"Set brightness={args.percent}% (ack={ack[:8].hex()})")
            return 0
        if args.screen_cmd == "sleep-play":
            enabled = args.state == "on"
            ack = view.set_sleep_play(enabled)
            print(f"Set sleep-play={'on' if enabled else 'off'} (ack={ack[:8].hex()})")
            return 0
    return 1


def _close_quietly(obj: Any) -> None:
    if obj is not None:
        try:
            obj.close()
        except Exception:
            pass


def _run_daemon(args: argparse.Namespace) -> int:
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    prev_int = signal.signal(signal.SIGINT, _handle_signal)
    prev_term = signal.signal(signal.SIGTERM, _handle_signal)

    collector = TelemetryCollector()
    logger = _RateLimitedLogger(min_interval_s=60.0)
    view_ctl: MaxsunViewController | None = None
    argb_ctl: EneWinUsbController | None = None
    next_view_retry = 0.0
    next_argb_retry = 0.0
    reconnect_backoff_s: float = getattr(args, "reconnect_interval", 5.0)
    screen_brightness: int | None = getattr(args, "screen_brightness", None)
    rgb_hysteresis: float = max(0.0, float(getattr(args, "rgb_hysteresis", 1.5)))
    rgb_fps: float = max(1.0, min(60.0, float(getattr(args, "rgb_fps", 35.0))))
    rgb_speed: float = max(0.05, float(getattr(args, "rgb_speed", 1.0)))
    rgb_hw_effect: str = str(getattr(args, "rgb_effect", "rainbow"))
    is_flow_mode = args.rgb_mode in FLOW_PRESET_NAMES

    static_applied = False
    last_rgb: tuple[int, int, int] | None = None
    last_temp_c: float | None = None
    shared_ref_temp: list[float | None] = [None]
    iterations = 0
    rgb_thread: threading.Thread | None = None

    def _rgb_flow_worker() -> None:
        """Dedicated ARGB streaming thread — completely decoupled from nvidia-smi & LCD HID I/O."""
        worker_ctl: EneWinUsbController | None = None
        next_retry = 0.0
        effect_initialized = False
        phase = 0.0
        frame_period = 1.0 / rgb_fps
        last_ts = time.monotonic()
        next_frame_at = last_ts
        try:
            while not stop_event.is_set():
                now = time.monotonic()
                if worker_ctl is None:
                    if now < next_retry:
                        stop_event.wait(min(0.1, next_retry - now))
                        continue
                    try:
                        worker_ctl = EneWinUsbController.open(color_order=args.color_order)
                        effect_initialized = False
                        last_ts = time.monotonic()
                        next_frame_at = last_ts
                        logger.reset("argb", "ENE MS-ARGB controller connected.")
                    except Exception as exc:
                        logger.warn("argb", f"cannot open ENE MS-ARGB controller (will retry): {exc}")
                        next_retry = time.monotonic() + reconnect_backoff_s
                        continue

                dt = max(0.0, min(0.25, now - last_ts))
                last_ts = now
                ref_t = shared_ref_temp[0]
                speed_mult = temp_flow_speed_multiplier(ref_t) if args.rgb_mode == "temp-flow" else 1.0
                phase = (phase + dt * 0.24 * rgb_speed * speed_mult) % 1.0
                try:
                    counts = worker_ctl.get_group_led_counts()
                    targets = None if args.rgb_group is None else [args.rgb_group]
                    all_groups = generate_flow_frame(
                        counts,
                        phase,
                        preset=args.rgb_mode,
                        brightness=args.rgb_brightness,
                        temp_c=ref_t,
                    )
                    payload = all_groups if targets is None else [all_groups[targets[0]]]
                    with device_lock("argb"):
                        worker_ctl.write_all_group_colors(
                            payload,
                            groups=targets,
                            commit=True,
                            set_effect_static=not effect_initialized,
                            color_order=args.color_order,
                        )
                    effect_initialized = True
                    logger.reset("argb_io", "ENE MS-ARGB updates recovered.")
                except OSError as exc:
                    logger.warn("argb_io", f"RGB USB I/O error (reconnecting): {exc}")
                    _close_quietly(worker_ctl)
                    worker_ctl = None
                    effect_initialized = False
                    next_retry = time.monotonic() + reconnect_backoff_s
                    continue
                except Exception as exc:
                    logger.warn("argb_io", f"RGB flow update failed: {exc}")

                next_frame_at += frame_period
                sleep_for = next_frame_at - time.monotonic()
                if sleep_for < -frame_period * 2:
                    next_frame_at = time.monotonic()
                elif sleep_for > 0:
                    stop_event.wait(sleep_for)
        finally:
            _close_quietly(worker_ctl)

    try:
        if is_flow_mode:
            rgb_thread = threading.Thread(target=_rgb_flow_worker, name="maxsun-rgb-flow", daemon=True)
            rgb_thread.start()

        while not stop_event.is_set():
            now = time.monotonic()

            # Ensure LCD handle is open (with automatic reconnect after suspend/USB reset)
            if args.screen_mode == "dashboard" and view_ctl is None and now >= next_view_retry:
                try:
                    view_ctl = MaxsunViewController.open_default()
                    if screen_brightness is not None:
                        with device_lock("view"):
                            view_ctl.set_brightness(screen_brightness, wait_ack=False)
                    logger.reset("view", "MAXSUN View LCD connected.")
                except Exception as exc:
                    logger.warn("view", f"cannot open MAXSUN View LCD (will retry): {exc}")
                    next_view_retry = now + reconnect_backoff_s

            # Ensure ARGB handle is open for non-flow modes
            if not is_flow_mode and args.rgb_mode != "none" and argb_ctl is None and now >= next_argb_retry:
                try:
                    argb_ctl = EneWinUsbController.open(color_order=args.color_order)
                    static_applied = False
                    last_rgb = None
                    last_temp_c = None
                    logger.reset("argb", "ENE MS-ARGB controller connected.")
                except Exception as exc:
                    logger.warn("argb", f"cannot open ENE MS-ARGB controller (will retry): {exc}")
                    next_argb_retry = now + reconnect_backoff_s

            sample = collector.sample()
            gpu_temps = [g.temp_c for g in sample.gpus if g.temp_c is not None]
            current_ref_temp = max(gpu_temps) if gpu_temps else sample.cpu_temp_c
            shared_ref_temp[0] = current_ref_temp

            if view_ctl is not None:
                try:
                    img = render_telemetry_dashboard(
                        sample,
                        width=DEFAULT_WIDTH,
                        height=DEFAULT_HEIGHT,
                        title=args.title,
                        rotate=args.rotate,
                    )
                    with device_lock("view"):
                        view_ctl.send_realtime_image(img, quality=args.quality)
                    logger.reset("view_io", "MAXSUN View LCD frame updates recovered.")
                except OSError as exc:
                    logger.warn("view_io", f"LCD USB I/O error (reconnecting): {exc}")
                    _close_quietly(view_ctl)
                    view_ctl = None
                    next_view_retry = time.monotonic() + reconnect_backoff_s
                except Exception as exc:
                    logger.warn("view_io", f"LCD frame update failed: {exc}")

            if not is_flow_mode and argb_ctl is not None:
                try:
                    if args.rgb_mode == "static" and not static_applied:
                        rgb = parse_color(args.rgb_color)
                        with device_lock("argb"):
                            argb_ctl.set_static_color(
                                rgb,
                                group=args.rgb_group,
                                brightness=args.rgb_brightness,
                                color_order=args.color_order,
                            )
                        static_applied = True
                    elif args.rgb_mode == "hw-effect" and not static_applied:
                        eff_id = resolve_effect_id(rgb_hw_effect)
                        rgb = parse_color(args.rgb_color) if args.rgb_color else None
                        with device_lock("argb"):
                            counts = argb_ctl.get_group_led_counts()
                            targets = list(range(len(counts))) if args.rgb_group is None else [args.rgb_group]
                            hw_speed = max(0, min(255, int(round(rgb_speed * 2))))
                            for g in targets:
                                argb_ctl.set_group_effect(
                                    g,
                                    eff_id,
                                    color=rgb,
                                    speed=hw_speed,
                                    direction=0,
                                    brightness=args.rgb_brightness,
                                    color_order=args.color_order,
                                )
                        static_applied = True
                    elif args.rgb_mode == "temp":
                        ref_temp = current_ref_temp
                        should_eval = (
                            last_rgb is None
                            or ref_temp is None
                            or last_temp_c is None
                            or abs(ref_temp - last_temp_c) >= rgb_hysteresis
                        )
                        if should_eval:
                            rgb = temp_to_argb_color(ref_temp)
                            if rgb != last_rgb:
                                with device_lock("argb"):
                                    argb_ctl.set_static_color(
                                        rgb,
                                        group=args.rgb_group,
                                        brightness=args.rgb_brightness,
                                        color_order=args.color_order,
                                    )
                                last_rgb = rgb
                                last_temp_c = ref_temp
                    logger.reset("argb_io", "ENE MS-ARGB updates recovered.")
                except OSError as exc:
                    logger.warn("argb_io", f"RGB USB I/O error (reconnecting): {exc}")
                    _close_quietly(argb_ctl)
                    argb_ctl = None
                    next_argb_retry = time.monotonic() + reconnect_backoff_s
                except Exception as exc:
                    logger.warn("argb_io", f"RGB update failed: {exc}")

            iterations += 1
            if args.max_iterations is not None and iterations >= args.max_iterations:
                break

            deadline = time.monotonic() + max(0.2, args.interval)
            while not stop_event.is_set() and time.monotonic() < deadline:
                stop_event.wait(min(0.1, max(0.0, deadline - time.monotonic())))
    finally:
        stop_event.set()
        if rgb_thread is not None:
            rgb_thread.join(timeout=2.0)
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        _close_quietly(view_ctl)
        _close_quietly(argb_ctl)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="maxsun-ctl",
        description="Open-source Linux controller for MAXSUN motherboard ARGB (0cf2:7750) and View LCD (0416:5021).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # probe
    p_probe = sub.add_parser("probe", help="Discover MAXSUN USB/HID controllers (read-only)")
    p_probe.add_argument("--live", action="store_true", help="Send strictly read-only probe queries to hardware")
    p_probe.add_argument("--json", action="store_true", help="Output JSON report")

    # rgb
    p_rgb = sub.add_parser("rgb", help="Control onboard ENE MS-ARGB lighting (0cf2:7750)")
    rgb_sub = p_rgb.add_subparsers(dest="rgb_cmd", required=True)

    p_rgb_static = rgb_sub.add_parser("static", help="Set static RGB color")
    p_rgb_static.add_argument("color", help="Hex color (#00d4ff) or color name (cyan, red, white, ...)")
    p_rgb_static.add_argument("--group", type=int, default=None, help="Target group index (default: all groups)")
    p_rgb_static.add_argument("--brightness", type=int, default=100, help="Brightness 0..100 (default: 100)")
    p_rgb_static.add_argument("--color-order", default="rbg", help="Wire byte order (default: rbg)")
    p_rgb_static.add_argument("--backend", choices=("winusb", "hid"), default="winusb")

    p_rgb_eff = rgb_sub.add_parser("effect", help="Set hardware RGB effect")
    p_rgb_eff.add_argument(
        "name",
        help=f"Effect name ({', '.join(sorted(EFFECT_NAME_TO_ID))}) or numeric byte ID (0..255)",
    )
    p_rgb_eff.add_argument("--color", default="cyan", help="Base color for effects that use one")
    p_rgb_eff.add_argument("--speed", type=int, default=2, help="Effect speed byte (default: 2)")
    p_rgb_eff.add_argument("--direction", type=int, choices=(0, 1), default=0, help="Direction 0 or 1")
    p_rgb_eff.add_argument("--brightness", type=int, default=100, help="Brightness 0..100")
    p_rgb_eff.add_argument("--group", type=int, default=None, help="Target group index (default: all)")
    p_rgb_eff.add_argument("--color-order", default="rbg", help="Wire byte order (default: rbg)")
    p_rgb_eff.add_argument("--backend", choices=("winusb", "hid"), default="winusb")

    p_rgb_flow = rgb_sub.add_parser("flow", help="Stream smooth per-LED dynamic flowing light effect")
    p_rgb_flow.add_argument("preset", choices=FLOW_PRESET_NAMES, help="Flowing light preset")
    p_rgb_flow.add_argument("--brightness", type=int, default=75, help="Brightness 0..100 (default: 75)")
    p_rgb_flow.add_argument("--fps", type=float, default=35.0, help="Animation frame rate 1..60 (default: 35)")
    p_rgb_flow.add_argument("--speed", type=float, default=1.0, help="Flow speed multiplier (default: 1.0)")
    p_rgb_flow.add_argument("--duration", type=float, default=0.0, help="Seconds to run (0 = until Ctrl+C)")
    p_rgb_flow.add_argument("--temp", type=float, default=None, help="Simulated temp (°C) for temp-flow preview")
    p_rgb_flow.add_argument("--group", type=int, default=None, help="Target group index (default: all)")
    p_rgb_flow.add_argument("--color-order", default="rbg", help="Wire byte order (default: rbg)")

    p_rgb_off = rgb_sub.add_parser("off", help="Turn off ARGB lighting")
    p_rgb_off.add_argument("--group", type=int, default=None, help="Target group index (default: all)")
    p_rgb_off.add_argument("--color-order", default="rbg", help="Wire byte order (default: rbg)")
    p_rgb_off.add_argument("--backend", choices=("winusb", "hid"), default="winusb")

    p_rgb_fans = rgb_sub.add_parser("fans", help="Read-only ENE EC fan tachometer/duty query")
    p_rgb_fans.add_argument("--count", type=int, default=6, help="Number of fan channels to read (default: 6)")

    # screen
    p_scr = sub.add_parser("screen", help="Control onboard 3.4\" MAXSUN View LCD (0416:5021)")
    scr_sub = p_scr.add_subparsers(dest="screen_cmd", required=True)
    scr_sub.add_parser("status", help="Read-only firmware & readiness status query")
    scr_sub.add_parser("on", help="Turn display backlight ON")
    scr_sub.add_parser("off", help="Turn display backlight OFF")
    scr_sub.add_parser("clear", help="Clear PNG/ARGB overlay")
    scr_sub.add_parser("reset", help="Reset display controller")

    p_scr_br = scr_sub.add_parser("brightness", help="Set display backlight brightness (0..100)")
    p_scr_br.add_argument("percent", type=int, help="Brightness percentage 0..100")

    p_scr_sp = scr_sub.add_parser("sleep-play", help="Enable/disable sleep playback mode")
    p_scr_sp.add_argument("state", choices=("on", "off"))

    p_scr_img = scr_sub.add_parser("image", help="Display an image on the 3.4\" LCD")
    p_scr_img.add_argument("path", help="Path to PNG/JPG/WebP image")
    p_scr_img.add_argument("--fit", choices=("cover", "contain", "stretch"), default="cover")
    p_scr_img.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0)
    p_scr_img.add_argument("--quality", type=int, default=85, help="JPEG quality 1..95 (default: 85)")
    p_scr_img.add_argument("--mode", choices=("realtime", "sync"), default="realtime")
    p_scr_img.add_argument("--slot", type=int, default=0, help="Sync slot 0..5 (only for --mode sync)")
    p_scr_img.add_argument("--dry-run", action="store_true", help="Encode without writing to hardware")

    p_scr_dash = scr_sub.add_parser("dashboard", help="Render & push one live CPU/RAM/GPU telemetry frame")
    p_scr_dash.add_argument("--title", default="Z890 PACIFIC", help="Header title text")
    p_scr_dash.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0)
    p_scr_dash.add_argument("--quality", type=int, default=85, help="JPEG quality 1..95 (default: 85)")
    p_scr_dash.add_argument("--save-preview", default=None, help="Optional PNG path to save rendered frame")
    p_scr_dash.add_argument("--dry-run", action="store_true", help="Render without pushing to hardware")

    # daemon
    p_dmn = sub.add_parser("daemon", help="Continuously update LCD telemetry dashboard & optional reactive RGB")
    p_dmn.add_argument("--interval", type=float, default=2.0, help="Update interval in seconds (default: 2.0)")
    p_dmn.add_argument("--title", default="Z890 PACIFIC", help="Dashboard header title")
    p_dmn.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0)
    p_dmn.add_argument("--quality", type=int, default=85)
    p_dmn.add_argument("--screen-mode", choices=("dashboard", "none"), default="dashboard")
    p_dmn.add_argument("--screen-brightness", type=int, default=None, help="Optional LCD brightness 0..100 on connect")
    p_dmn.add_argument(
        "--rgb-mode",
        choices=("temp", "temp-flow", "aurora", "ocean", "rainbow", "cyber", "hw-effect", "static", "none"),
        default="none",
    )
    p_dmn.add_argument("--rgb-color", default="cyan", help="Color for --rgb-mode static / hw-effect")
    p_dmn.add_argument("--rgb-effect", default="rainbow", help="Hardware effect name for --rgb-mode hw-effect")
    p_dmn.add_argument("--rgb-brightness", type=int, default=75, help="Brightness 0..100 for daemon RGB")
    p_dmn.add_argument("--rgb-fps", type=float, default=35.0, help="Animation FPS (1..60) for flowing RGB modes")
    p_dmn.add_argument("--rgb-speed", type=float, default=1.0, help="Flow speed multiplier (default: 1.0)")
    p_dmn.add_argument("--rgb-hysteresis", type=float, default=1.5, help="Temp delta (°C) required before updating RGB")
    p_dmn.add_argument("--rgb-group", type=int, default=None, help="Group index for daemon RGB")
    p_dmn.add_argument("--color-order", default="rbg", help="Wire color order for ENE MS-ARGB")
    p_dmn.add_argument("--reconnect-interval", type=float, default=5.0, help="Seconds before USB reconnect retry")
    p_dmn.add_argument("--max-iterations", type=int, default=None, help="Stop after N ticks (testing/scripting)")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "probe":
            return _run_probe(live=args.live, as_json=args.json)
        if args.command == "rgb":
            return _run_rgb(args)
        if args.command == "screen":
            return _run_screen(args)
        if args.command == "daemon":
            return _run_daemon(args)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
