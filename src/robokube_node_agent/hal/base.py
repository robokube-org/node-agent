from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class ActuatorSpec:
    id: str
    bus_id: str
    hardware_id: int
    name: str
    gear_ratio: float
    direction: int
    min_rad: float
    max_rad: float
    kp: float
    kd: float
    torque_limit: float
    protocol: str = ""


@dataclass(slots=True)
class ActuatorState:
    pos: float = 0.0
    vel: float = 0.0
    effort: float = 0.0
    mode: str = "idle"
    temp_c: float | None = None
    error: str | None = None
    extras: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pos": round(self.pos, 4),
            "vel": round(self.vel, 4),
            "effort": round(self.effort, 4),
            "mode": self.mode,
        }
        if self.temp_c is not None:
            data["tempC"] = self.temp_c
        if self.error is not None:
            data["error"] = self.error
        if self.extras:
            data["extras"] = self.extras
        return data


class ActuatorBus(ABC):
    def __init__(self, bus_id: str, transport: dict[str, Any], actuators: list[ActuatorSpec]) -> None:
        self.bus_id = bus_id
        self.transport = transport
        self.actuators = actuators

    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def set_mode(self, mode: str, actuator_ids: list[str] | None = None) -> None: ...

    def set_zero(self, actuator_ids: list[str] | None = None) -> None:
        pass

    @abstractmethod
    def write_targets(self, targets: dict[str, float]) -> None: ...

    def set_control(self, key: str, value: Any, actuator_ids: list[str] | None = None) -> None:
        pass

    def run_action(self, key: str, actuator_ids: list[str] | None = None) -> None:
        pass

    @abstractmethod
    def step(self, dt: float) -> dict[str, ActuatorState]: ...


class VideoSource(ABC):
    def __init__(self, cam_id: str, device: str, label: str, width: int, height: int, fps: int, fmt: str) -> None:
        self.cam_id = cam_id
        self.device = device
        self.label = label
        self.width = width
        self.height = height
        self.fps = fps
        self.fmt = fmt

    @abstractmethod
    def open(self) -> None: ...

    @abstractmethod
    def read_jpeg(self, overlay_text: str = "") -> bytes | None: ...

    @abstractmethod
    def close(self) -> None: ...


class IoChannel(ABC):
    def __init__(self, channel_id: str, pin: int | str, label: str, kind: str) -> None:
        self.channel_id = channel_id
        self.pin = pin
        self.label = label
        self.kind = kind

    @abstractmethod
    def set_value(self, value: float) -> None: ...

    @abstractmethod
    def get_value(self) -> float: ...

    def close(self) -> None:
        pass

