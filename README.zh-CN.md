# maxsun-linux-control

[English](README.md) | **简体中文**

适用于 **铭瑄（MAXSUN）** 主板板载 ARGB 灯控与 **MAXSUN View** 3.4 英寸 USB 副屏的 Linux 开源驱动、命令行工具（`maxsun-ctl`）与系统监控后台服务 —— 基于 **MAXSUN MS-iCraft Z890 Pacific**（Ubuntu 24.04）实机逆向并验证。

![maxsun-linux-control 功能展示](docs/assets/demo-showcase.png)

- **零原生 C / libusb 编译依赖**：直接使用 Python 标准库 + `Pillow`，通过 Linux `/dev/hidraw*` 与 `/dev/bus/usb/BBB/DDD`（`USBDEVFS_CONTROL`）与硬件通信。
- **独立线程流畅动态流光**：ARGB 渲染运行在独立线程（15 fps 逐灯写入 `0xE300` 显存），与 `nvidia-smi` 轮询和 LCD 帧推送彻底解耦，避免掉帧卡顿。
- **硬件安全保护**：固件刷写指令（`0416:5021` 的 `cmd=0x02 sub=0x04`）与 ENE 8051 Flash 擦写/停机重置寄存器区间（`0cf2:7750` 的 `0xF000..0xFFFF`）在驱动层**无条件禁止**，防止误操作变砖。

## 支持硬件

| 子系统 | USB VID:PID | 设备名称 | 通信协议 |
| --- | --- | --- | --- |
| **板载 3.4" 副屏（`MAXSUN View`）** | `0416:5021` | `Maxsun USB_HID` | 双 HID 通道（`input0` 64B 命令/应答 + `input1` 1024B 批量推送 `412×960` 实时 JPEG） |
| **板载 ARGB 控制器（`MAXSUN Sync`）** | `0cf2:7750` | `ENE MS-ARGB` | ENE `SK43` EP0 USB 控制传输寄存器（`0xC0/0x81`, `0x40/0x80`）+ Interface 1 HID `0xEC` 探测 |

完整的逆向协议说明、寄存器映射与实机验证记录见 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)。

## 安装

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### 配置 udev 规则（免 root 权限）

```bash
sudo cp udev/60-maxsun-linux-control.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=hidraw --subsystem-match=usb
```

请确保当前用户位于 `plugdev` 用户组（或在本地桌面会话中通过 `uaccess` 自动获得权限）。

## 快速上手（`maxsun-ctl`）

### 1. 只读硬件探测

```bash
# 仅扫描 sysfs 设备节点
maxsun-ctl probe

# 实机只读探测（查询副屏固件版本/就绪状态 + ARGB 分组及灯珠数）
maxsun-ctl probe --live
```

### 2. 板载 3.4" 副屏控制（`0416:5021`）

```bash
# 查询副屏状态与固件版本
maxsun-ctl screen status

# 推送一帧实时 CPU / 内存 / 多显卡监控看板（纯 RAM 帧推送，不磨损副屏 Flash）
maxsun-ctl screen dashboard --title "Z890 PACIFIC"

# 仅生成预览 PNG，不写入硬件
maxsun-ctl screen dashboard --dry-run --save-preview /tmp/preview.png

# 推送自定义图片（自动缩放/裁剪至 412x960）
maxsun-ctl screen image ./wallpaper.png --fit cover --quality 85

# 背光亮度与开关屏
maxsun-ctl screen brightness 80
maxsun-ctl screen on
maxsun-ctl screen off
```

### 3. 板载 ARGB 灯效控制（`0cf2:7750`）

```bash
# 全组或单组静态纯色（支持 Hex 色值或颜色名）
maxsun-ctl rgb static "#00d4ff" --brightness 80
maxsun-ctl rgb static emerald --group 0

# 逐灯动态流光预览（内置预设：aurora、ocean、rainbow、cyber、temp-flow）
maxsun-ctl rgb flow aurora --brightness 75 --fps 15 --speed 0.55 --duration 10

# 切换 ENE MCU 硬件原生灯效（off、static、breathing、strobe、cycle、rainbow、wave 等）
maxsun-ctl rgb effect rainbow --speed 0 --brightness 75

# 关闭所有主板 ARGB 接口灯光
maxsun-ctl rgb off

# 只读查询 ENE EC 风扇转速寄存器
maxsun-ctl rgb fans
```

### 4. 后台持续监控 + 动态流光守护进程

```bash
# 每 2 秒刷新一次多卡监控看板 + 独立线程 15 fps 蓝紫极光流光
# 可选 RGB 模式：aurora（默认）、ocean、rainbow、cyber、temp-flow、hw-effect、temp、static、none
maxsun-ctl daemon --interval 2.0 --screen-mode dashboard --rgb-mode aurora --rgb-fps 15 --rgb-speed 0.55 --rgb-brightness 75
```

仓库内置了用户级 `systemd` 服务模板：[`systemd/maxsun-control.service`](systemd/maxsun-control.service)。
部署后，随时可以通过修改 `~/.config/maxsun-control.env` 切换灯效预设与亮度：

```bash
cat <<'EOF' > ~/.config/maxsun-control.env
MAXSUN_RGB_MODE=aurora
MAXSUN_RGB_BRIGHTNESS=75
MAXSUN_RGB_FPS=15
MAXSUN_RGB_SPEED=0.55
EOF
systemctl --user restart maxsun-control.service
```

## 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## 开源协议

MIT License — 详见 [`LICENSE`](LICENSE)。
