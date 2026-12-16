from __future__ import annotations

import logging
import os
import platform
import subprocess
import threading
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
        self._cond = threading.Condition()
        self._latest_jpeg: bytes | None = None
        self._latest_seq = 0
        self._last_read_seq = 0
        self._reader_stop = threading.Event()
        self._reader_thread: threading.Thread | None = None

    def open(self) -> None:
        is_windows = platform.system() == "Windows" or self.device.startswith("@device_")
        default_copy = "0" if is_windows else "1"
        use_copy = os.getenv("ROBOKUBE_UVC_COPY", default_copy) == "1" and self.fmt == "mjpeg"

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
        self._latest_jpeg = None
        self._latest_seq = 0
        self._last_read_seq = 0
        self._reader_stop.clear()
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()
        log.info(
            "Opened UVC camera %s via ffmpeg (%s) %dx%d @ %dfps fmt=%s copy=%s",
            self.cam_id, target, self.width, self.height, self.fps, self.fmt, use_copy,
        )

    def _extract_frame_locked(self) -> bytes | None:
        """Consume at most one complete JPEG from self._buf; keep latest if multiple queued."""
        latest: bytes | None = None
        while True:
            start = self._buf.find(b"\xff\xd8")
            if start == -1:
                break
            if start > 0:
                del self._buf[:start]
            next_soi = self._buf.find(b"\xff\xd8", 2)
            eoi = self._buf.find(b"\xff\xd9", 2)
            if eoi != -1 and (next_soi == -1 or eoi < next_soi):
                latest = bytes(self._buf[: eoi + 2])
                del self._buf[: eoi + 2]
                continue
            if next_soi != -1:
                # Handle cameras that omit JPEG EOI marker.
                latest = bytes(self._buf[:next_soi]) + b"\xff\xd9"
                del self._buf[:next_soi]
                continue
            break
        return latest

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        while not self._reader_stop.is_set():
            chunk = proc.stdout.read(32768)
            if not chunk:
                err = ""
                if proc.stderr is not None and not self._reader_stop.is_set():
                    try:
                        err = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                    except Exception:
                        pass
                if not self._reader_stop.is_set():
                    log.warning("ffmpeg exited for camera %s: %s", self.cam_id, err or "EOF")
                with self._cond:
                    self._cond.notify_all()
                return
            self._buf.extend(chunk)
            if len(self._buf) > 4 * 1024 * 1024:
                log.warning("Camera %s buffer overflow (>4MB without JPEG frame marker); resetting", self.cam_id)
                self._buf.clear()
                continue
            latest = self._extract_frame_locked()
            if latest is not None:
                with self._cond:
                    self._latest_jpeg = latest
                    self._latest_seq += 1
                    self._cond.notify_all()

    def read_jpeg(self, overlay_text: str = "") -> bytes | None:
        if self._proc is None:
            return None
        with self._cond:
            if self._latest_seq == self._last_read_seq:
                self._cond.wait(timeout=1.0)
            if self._latest_seq == self._last_read_seq or self._latest_jpeg is None:
                return None
            self._last_read_seq = self._latest_seq
            return self._latest_jpeg

    def close(self) -> None:
        self._reader_stop.set()
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=1.0)
            self._reader_thread = None
        with self._cond:
            self._latest_jpeg = None
            self._cond.notify_all()
        self._buf.clear()
