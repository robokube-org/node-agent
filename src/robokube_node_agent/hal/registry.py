from __future__ import annotations

from typing import Any

from .base import ActuatorBus, ActuatorSpec, IoChannel, VideoSource
from .drivers import GpioChannel
from .protocols import BerkeleyRecoilCanDriver
from .transports.can import CanBusMux, CanProtocolDriver
from .uvc_camera import UvcVideoSource

CAN_DRIVER_CLASSES: tuple[type[CanProtocolDriver], ...] = (
    BerkeleyRecoilCanDriver,
)

CAN_PROTOCOLS: dict[str, type[CanProtocolDriver]] = {}
for _cls in CAN_DRIVER_CLASSES:
    CAN_PROTOCOLS[_cls.protocol_id] = _cls
    for _alias in _cls.aliases:
        CAN_PROTOCOLS[_alias] = _cls


def list_supported_protocols() -> list[dict[str, Any]]:
    """Return canonical list of firmware protocols and their UI/API schemas supported by this worker."""
    return [
        {
            "id": cls.protocol_id,
            "label": cls.label,
            "transport": "can",
            "schema": cls.describe_schema(),
        }
        for cls in CAN_DRIVER_CLASSES
    ]


def get_can_driver(protocol: str) -> CanProtocolDriver:
    cls = CAN_PROTOCOLS.get(protocol)
    if cls is None:
        raise ValueError(f"Unsupported CAN actuator protocol: {protocol}")
    return cls()


def scan_can_devices(interface: str, channel: str, bitrate: int = 1_000_000) -> list[int]:
    """Run all registered CAN protocol scanners and return sorted unique device IDs."""
    found: set[int] = set()
    for cls in CAN_DRIVER_CLASSES:
        try:
            for dev_id in cls.scan(interface=interface, channel=channel, bitrate=bitrate):
                found.add(dev_id)
        except Exception:
            continue
    return sorted(found)


def create_actuator_bus(bus_cfg: dict[str, Any], actuators: list[ActuatorSpec]) -> ActuatorBus:
    protocol = str(bus_cfg.get("protocol") or "")
    bus_id = str(bus_cfg["id"])
    transport = dict(bus_cfg.get("transport") or {})
    if protocol in CAN_PROTOCOLS:
        return CanBusMux(bus_id, transport, actuators, default_protocol=protocol, driver_factory=get_can_driver)
    raise ValueError(f"Unsupported actuator protocol: {protocol}")


def create_video_source(cam_cfg: dict[str, Any]) -> VideoSource:
    driver = cam_cfg.get("driver")
    args = (
        str(cam_cfg["id"]),
        str(cam_cfg["device"]),
        str(cam_cfg.get("label", cam_cfg["id"])),
        int(cam_cfg.get("width", 640)),
        int(cam_cfg.get("height", 360)),
        int(cam_cfg.get("fps", 15)),
        str(cam_cfg.get("format", "mjpeg")),
    )
    if driver == "uvc":
        return UvcVideoSource(*args)
    raise ValueError(f"Unsupported video driver: {driver}")


def create_io_channel(io_cfg: dict[str, Any]) -> IoChannel:
    driver = io_cfg.get("driver")
    if driver == "gpio":
        return GpioChannel(
            channel_id=str(io_cfg["id"]),
            pin=io_cfg["pin"],
            label=str(io_cfg.get("label", io_cfg["id"])),
            kind=str(io_cfg.get("kind", "switch")),
            active_low=bool(io_cfg.get("activeLow", False)),
            default_value=float(io_cfg.get("defaultValue", 0.0)),
        )
    raise ValueError(f"Unsupported IO driver: {driver}")
