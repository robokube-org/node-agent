from __future__ import annotations

import logging
import os
import platform
import subprocess
from typing import Any

from .base import VideoSource

log = logging.getLogger(__name__)


class UvcVideoSource(VideoSource):
    """
    Captures MJPEG frames from a USB camera via ffmpeg.
    - Linux (Ubuntu / Orange Pi): V4L2 (/dev/v4l/by-path/... or /dev/videoN).
    - Windows (native dev, no usbipd): DirectShow (video=@device_pnp_...).
    Set ROBOKUBE_UVC_COPY=1 on native Linux USB to pass MJPEG through with zero CPU re-encoding.
    """

    def __init__(self, cam_id: str, device: str, label: str, width: int, height: int, fps: int, fmt: str) -> None:
        super().__init__(cam_id, device, label, width, height, fps, fmt)
        self._proc: subprocess.Popen[bytes] | None = None
        self._buf = bytearray()

    def open(self) -> None:
        is_windows = platform.system() == "Windows" or self.device.startswith("@device_")
        use_copy = os.getenv("ROBOKUBE_UVC_COPY", "0") == "1" and self.fmt == "mjpeg"

        if is_windows:
            cmd = [
                "ffmpeg",
                "-loglevel", "error",
                "-fflags", "nobuffer",
                "-flags", "low_delay",
                "-f", "dshow",
                *(["-vcodec", "mjpeg"] if self.fmt == "mjpeg" else []),
                "-video_size", f"{self.width}x{self.height}",
                "-i", f"video={self.device}",
                *(["-c:v", "copy"] if use_copy else ["-r", str(self.fps), "-c:v", "mjpeg", "-q:v", "5"]),
                "-flush_packets", "1",
                "-f", "mjpeg",
                "pipe:1",
            ]
            target = f"dshow:{self.device}"
        else:
            real = os.path.realpath(self.device)
            cmd = [
                "ffmpeg",
                "-loglevel", "error",
                "-fflags", "nobuffer",
                "-flags", "low_delay",
                "-f", "v4l2",
                "-input_format", "mjpeg" if self.fmt == "mjpeg" else "yuyv422",
                "-video_size", f"{self.width}x{self.height}",
                "-framerate", str(self.fps),
                "-i", real,
                *(["-c:v", "copy"] if use_copy else ["-c:v", "mjpeg", "-q:v", "5"]),
                "-flush_packets", "1",
                "-f", "mjpeg",
                "pipe:1",
            ]
            target = f"{self.device} -> {real}"

        self._buf.clear()
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        log.info(
            "Opened UVC camera %s via ffmpeg (%s) %dx%d @ %dfps fmt=%s copy=%s",
            self.cam_id, target, self.width, self.height, self.fps, self.fmt, use_copy,
        )

    def read_jpeg(self, overlay_text: str = "") -> bytes | None:
        if self._proc is None or self._proc.stdout is None:
            return None
        while True:
            start = self._buf.find(b"\xff\xd8")
            if start != -1:
                if start > 0:
                    del self._buf[:start]
                next_soi = self._buf.find(b"\xff\xd8", 2)
                eoi = self._buf.find(b"\xff\xd9", 2)
                if eoi != -1 and (next_soi == -1 or eoi < next_soi):
                    frame = bytes(self._buf[: eoi + 2])
                    del self._buf[: eoi + 2]
                    return frame
                if next_soi != -1:
                    # Handle cameras that omit JPEG EOI marker.
                    frame = bytes(self._buf[:next_soi]) + b"\xff\xd9"
                    del self._buf[:next_soi]
                    return frame

            chunk = self._proc.stdout.read(16384)
            if not chunk:
                err = ""
                if self._proc.stderr is not None:
                    err = self._proc.stderr.read().decode("utf-8", errors="ignore").strip()
                log.warning("ffmpeg exited for camera %s: %s", self.cam_id, err or "EOF")
                self.close()
                return None
            self._buf.extend(chunk)
            if len(self._buf) > 4 * 1024 * 1024:
                log.warning("Camera %s buffer overflow (>4MB without JPEG frame marker); resetting", self.cam_id)
                self._buf.clear()

    def close(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
        self._buf.clear()
