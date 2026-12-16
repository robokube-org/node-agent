from __future__ import annotations

import glob
import os
import platform
import re
import subprocess
from typing import Any


def _discover_windows_dshow_cameras() -> list[dict[str, str]]:
    """Discover USB cameras natively on Windows via ffmpeg DirectShow (no usbipd needed)."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            timeout=10,
            errors="ignore",
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return []

    output = (proc.stderr or "") + "\n" + (proc.stdout or "")
    cameras: list[dict[str, str]] = []
    pending_name: str | None = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if "Alternative name" in line and pending_name:
            m = re.search(r'"([^"]+)"', line)
            if m:
                alt = m.group(1)
                id_match = re.search(r"#\d+&([0-9a-fA-F]+)&", alt)
                short_id = id_match.group(1) if id_match else (alt.split("&")[-1][:8] if "&" in alt else alt[-8:])
                cameras.append({"device": alt, "label": f"{pending_name} ({short_id})"})
                pending_name = None
            continue
        if "(video)" in line:
            if pending_name:
                cameras.append({"device": pending_name, "label": pending_name})
            m = re.search(r'"([^"]+)"', line)
            pending_name = m.group(1) if m else None
    if pending_name:
        cameras.append({"device": pending_name, "label": pending_name})
    return cameras


def _query_v4l2_capture(device_path: str) -> tuple[bool, str]:
    """Return (is_video_capture, card_name) via Linux VIDIOC_QUERYCAP ioctl."""
    import fcntl
    import struct

    VIDIOC_QUERYCAP = 0x80685600
    V4L2_CAP_VIDEO_CAPTURE = 0x00000001
    V4L2_CAP_DEVICE_CAPS = 0x80000000

    buf = bytearray(104)
    try:
        fd = os.open(device_path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf, True)
        finally:
            os.close(fd)
    except OSError:
        return False, ""

    card = bytes(buf[16:48]).split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    caps, dev_caps = struct.unpack_from("<II", buf, 84)
    effective_caps = dev_caps if (caps & V4L2_CAP_DEVICE_CAPS) else caps
    return bool(effective_caps & V4L2_CAP_VIDEO_CAPTURE), card


def _clean_camera_card(card: str) -> str:
    # Many UVC cameras report duplicated "USB Camera: USB Camera".
    parts = [p.strip() for p in card.split(":") if p.strip()]
    if len(parts) == 2 and parts[0] == parts[1]:
        return parts[0]
    return card or "Camera"


def _discover_cameras() -> list[dict[str, str]]:
    if platform.system() == "Windows":
        return _discover_windows_dshow_cameras()

    cameras: list[dict[str, str]] = []
    seen_real: set[str] = set()

    # Prefer by-path so identical cameras with duplicate USB serial numbers stay distinct.
    by_path = sorted(glob.glob("/dev/v4l/by-path/*-video-index0"))
    for path in by_path:
        if "-usbv2-" in path:
            continue
        real = os.path.realpath(path)
        if real in seen_real:
            continue
        is_capture, card = _query_v4l2_capture(real)
        if not is_capture:
            continue
        seen_real.add(real)
        short = os.path.basename(path).replace("-video-index0", "")
        video_name = os.path.basename(real)
        port_tag = short.split("-")[-1]
        cameras.append({"device": path, "label": f"{_clean_camera_card(card)} ({video_name} · {port_tag})"})

    if cameras:
        return cameras

    for path in sorted(glob.glob("/dev/v4l/by-id/*video-index0")):
        real = os.path.realpath(path)
        if real in seen_real:
            continue
        is_capture, _ = _query_v4l2_capture(real)
        if not is_capture:
            continue
        seen_real.add(real)
        name = os.path.basename(path).replace("-video-index0", "").replace("_", " ")
        cameras.append({"device": path, "label": name})

    if cameras:
        return cameras

    for path in sorted(glob.glob("/dev/video*")):
        is_capture, card = _query_v4l2_capture(path)
        if is_capture:
            cameras.append({"device": path, "label": f"{_clean_camera_card(card)} ({os.path.basename(path)})"})
    return cameras


def _discover_can_interfaces() -> list[str]:
    interfaces: list[str] = []
    for path in sorted(glob.glob("/sys/class/net/can*")) + sorted(glob.glob("/sys/class/net/vcan*")):
        interfaces.append(os.path.basename(path))
    return interfaces


def _discover_serial_ports() -> list[str]:
    return sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))


def _parse_gpio_chip_ioctl(path: str) -> dict[str, Any] | None:
    """Read /dev/gpiochip* metadata and line info via standard Linux GPIO v1 character ioctl ABI."""
    import fcntl
    import struct

    GPIO_GET_CHIPINFO_IOCTL = 0x8044B401  # struct gpiochip_info { char name[32]; char label[32]; uint32 lines; }
    GPIO_GET_LINEINFO_IOCTL = 0xC048B402  # struct gpioline_info { uint32 offset; uint32 flags; char name[32]; char consumer[32]; }
    GPIOLINE_FLAG_KERNEL = 1 << 0
    GPIOLINE_FLAG_IS_OUT = 1 << 1

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        buf = bytearray(68)
        fcntl.ioctl(fd, GPIO_GET_CHIPINFO_IOCTL, buf, True)
        name_raw, label_raw, num_lines = struct.unpack("<32s32sI", buf)
        chip_name = name_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace") or os.path.basename(path)
        chip_label = label_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        lines: list[dict[str, Any]] = []
        for offset in range(min(num_lines, 256)):
            lbuf = bytearray(72)
            struct.pack_into("<I", lbuf, 0, offset)
            try:
                fcntl.ioctl(fd, GPIO_GET_LINEINFO_IOCTL, lbuf, True)
            except OSError:
                continue
            _, flags, lname_raw, cons_raw = struct.unpack("<II32s32s", lbuf)
            lname = lname_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            consumer = cons_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            used = bool(flags & GPIOLINE_FLAG_KERNEL) or bool(consumer)
            lines.append({
                "line": offset,
                "name": lname or None,
                "used": used,
                "consumer": consumer or None,
                "direction": "output" if (flags & GPIOLINE_FLAG_IS_OUT) else "input",
            })
        return {"chip": chip_name, "label": chip_label, "numLines": num_lines, "lines": lines}
    except OSError:
        return None
    finally:
        os.close(fd)


def _discover_gpio_chips() -> list[dict[str, Any]]:
    if platform.system() != "Linux":
        return []
    chips: list[dict[str, Any]] = []
    paths = sorted(
        glob.glob("/dev/gpiochip*"),
        key=lambda p: (len(p), p),
    )
    for path in paths:
        entry = _parse_gpio_chip_ioctl(path)
        if entry is not None:
            chips.append(entry)
    return chips


def _discover_can_devices(interfaces: list[str]) -> list[dict[str, Any]]:
    if not interfaces or platform.system() != "Linux":
        return []
    devices: list[dict[str, Any]] = []
    try:
        from .hal.registry import scan_can_devices
    except Exception:
        return []
    bitrate = int(os.getenv("ROBOKUBE_CAN_BITRATE", "1000000"))
    for iface in interfaces:
        if iface.startswith("vcan"):
            continue
        try:
            for dev_id in scan_can_devices("socketcan", iface, bitrate=bitrate):
                devices.append({"interface": iface, "hardwareId": dev_id})
        except Exception:
            continue
    return devices


def discover_hardware() -> dict[str, Any]:
    can_interfaces = _discover_can_interfaces()
    try:
        from .hal.registry import list_supported_protocols
        supported_protocols = list_supported_protocols()
    except Exception:
        supported_protocols = []
    return {
        "cameras": _discover_cameras(),
        "canInterfaces": can_interfaces,
        "canDevices": _discover_can_devices(can_interfaces),
        "serialPorts": _discover_serial_ports(),
        "gpioChips": _discover_gpio_chips(),
        "supportedProtocols": supported_protocols,
        "platform": f"{platform.system().lower()}-{platform.machine()}",
    }
