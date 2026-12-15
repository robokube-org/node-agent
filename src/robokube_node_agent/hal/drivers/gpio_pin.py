from __future__ import annotations

import logging
import subprocess
from typing import Any

from ..base import IoChannel

log = logging.getLogger(__name__)


def parse_gpio_pin(pin: int | str) -> tuple[str, int]:
    """Parse 'gpiochip0:72' or integer line 72 -> ('gpiochip0', 72)."""
    if isinstance(pin, int):
        return "gpiochip0", pin
    raw = str(pin).strip()
    if ":" in raw:
        chip, line_str = raw.split(":", 1)
        chip = chip.strip() or "gpiochip0"
        if chip.startswith("/dev/"):
            chip = chip.split("/")[-1]
        return chip, int(line_str.strip())
    return "gpiochip0", int(raw)


class GpioChannel(IoChannel):
    """
    Linux GPIO character-device channel (/dev/gpiochip*) for MOSFETs, lights, relays, and limit switches.
    Supports python-gpiod (v2/v1) with libgpiod CLI (gpioset/gpioget) fallback.
    """

    def __init__(
        self,
        channel_id: str,
        pin: int | str,
        label: str,
        kind: str = "switch",
        active_low: bool = False,
        default_value: float = 0.0,
    ) -> None:
        super().__init__(channel_id, pin, label, kind)
        self.chip_name, self.line_offset = parse_gpio_pin(pin)
        self.active_low = bool(active_low)
        self._value = 1.0 if default_value > 0 else 0.0
        self._gpiod_req: Any = None
        self._gpiod_line: Any = None
        self._gpiod_ver = 0
        self._backend = "uninitialized"
        self._init_backend()

    def _init_backend(self) -> None:
        dev_path = f"/dev/{self.chip_name}"
        is_input = self.kind == "digital_in"
        try:
            import gpiod  # type: ignore

            if hasattr(gpiod, "request_lines") and hasattr(gpiod, "LineSettings"):
                direction = gpiod.line.Direction.INPUT if is_input else gpiod.line.Direction.OUTPUT
                init_val = (
                    gpiod.line.Value.ACTIVE
                    if (self._value > 0) ^ self.active_low
                    else gpiod.line.Value.INACTIVE
                )
                settings = gpiod.LineSettings(
                    direction=direction,
                    active_low=self.active_low,
                    output_value=init_val,
                )
                self._gpiod_req = gpiod.request_lines(
                    dev_path,
                    consumer=f"robokube:{self.channel_id}",
                    config={self.line_offset: settings},
                )
                self._gpiod_ver = 2
                self._backend = "gpiod2"
                return

            chip = gpiod.Chip(dev_path)
            line = chip.get_line(self.line_offset)
            req_type = gpiod.LINE_REQ_DIR_IN if is_input else gpiod.LINE_REQ_DIR_OUT
            flags = getattr(gpiod, "LINE_REQ_FLAG_ACTIVE_LOW", 0) if self.active_low else 0
            line.request(
                consumer=f"robokube:{self.channel_id}",
                type=req_type,
                flags=flags,
                default_val=1 if self._value > 0 else 0,
            )
            self._gpiod_line = line
            self._gpiod_ver = 1
            self._backend = "gpiod1"
            return
        except Exception as exc:
            log.debug("gpiod backend unavailable for %s:%d (%s), trying CLI", self.chip_name, self.line_offset, exc)

        self._backend = "cli"
        if not is_input:
            self.set_value(self._value)

    def set_value(self, value: float) -> None:
        if self.kind == "digital_in":
            return
        logical_on = float(value) > 0.0
        self._value = 1.0 if logical_on else 0.0

        if self._gpiod_ver == 2 and self._gpiod_req is not None:
            import gpiod  # type: ignore

            v = gpiod.line.Value.ACTIVE if logical_on else gpiod.line.Value.INACTIVE
            self._gpiod_req.set_value(self.line_offset, v)
            return

        if self._gpiod_ver == 1 and self._gpiod_line is not None:
            self._gpiod_line.set_value(1 if logical_on else 0)
            return

        phys = 1 if (logical_on ^ self.active_low) else 0
        try:
            subprocess.run(
                ["gpioset", self.chip_name, f"{self.line_offset}={phys}"],
                capture_output=True,
                timeout=1.5,
            )
        except Exception as exc:
            log.warning("GPIO set failed on %s:%d: %s", self.chip_name, self.line_offset, exc)

    def get_value(self) -> float:
        if self.kind != "digital_in":
            return self._value
        if self._gpiod_ver == 2 and self._gpiod_req is not None:
            import gpiod  # type: ignore

            val = self._gpiod_req.get_value(self.line_offset)
            return 1.0 if val == gpiod.line.Value.ACTIVE else 0.0
        if self._gpiod_ver == 1 and self._gpiod_line is not None:
            return 1.0 if self._gpiod_line.get_value() else 0.0
        try:
            proc = subprocess.run(
                ["gpioget", self.chip_name, str(self.line_offset)],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if proc.returncode == 0:
                raw = proc.stdout.strip().split("=")[-1]
                phys = 1 if raw in ("1", "active") else 0
                return 1.0 if (bool(phys) ^ self.active_low) else 0.0
        except Exception:
            pass
        return self._value

    def close(self) -> None:
        if self.kind != "digital_in":
            try:
                self.set_value(0.0)
            except Exception:
                pass
        if self._gpiod_req is not None:
            try:
                self._gpiod_req.release()
            except Exception:
                pass
            self._gpiod_req = None
        if self._gpiod_line is not None:
            try:
                self._gpiod_line.release()
            except Exception:
                pass
            self._gpiod_line = None

