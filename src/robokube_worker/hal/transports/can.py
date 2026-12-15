from __future__ import annotations

import logging
import math
import platform
import subprocess
import time
from abc import ABC, abstractmethod
from typing import Any

from ..base import ActuatorBus, ActuatorSpec, ActuatorState

log = logging.getLogger(__name__)


def ensure_socketcan_up(channel: str = "can0", bitrate: int = 1_000_000) -> None:
    """Bring up a Linux SocketCAN interface automatically if it is down or in BUS-OFF."""
    if platform.system() != "Linux":
        return
    try:
        info = subprocess.run(
            ["ip", "-details", "link", "show", channel],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if info.returncode != 0:
            return
        details = info.stdout or ""
        if "state UP" in details and "BUS-OFF" not in details:
            return

        cmds = [
            ["sudo", "-n", "ip", "link", "set", channel, "down"],
            [
                "sudo", "-n", "ip", "link", "set", channel,
                "type", "can", "bitrate", str(bitrate), "restart-ms", "100",
            ],
            ["sudo", "-n", "ip", "link", "set", channel, "txqueuelen", "1000"],
            ["sudo", "-n", "ip", "link", "set", channel, "up"],
        ]
        for cmd in cmds:
            subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        log.info(
            "Brought SocketCAN interface %s UP at %d bps (restart-ms=100, txqueuelen=1000)",
            channel,
            bitrate,
        )
    except Exception as exc:
        log.warning("Could not auto-configure SocketCAN %s: %s", channel, exc)


class CanTransport:
    """Shared python-can socket wrapper with TX buffer backoff."""

    def __init__(self, bus_id: str, interface: str, channel: int | str, bitrate: int) -> None:
        self.bus_id = bus_id
        self.interface = interface
        self.channel = channel
        self.bitrate = bitrate
        self._can: Any = None
        self._can_bus: Any = None
        self._tx_errors = 0
        self.tx_backoff_until = 0.0

    def open(self) -> None:
        try:
            import can  # type: ignore
        except ImportError as exc:
            raise RuntimeError("python-can is required for CAN protocols: pip install -e '.[can]'") from exc

        self._can = can
        if self.interface == "socketcan":
            ensure_socketcan_up(str(self.channel), self.bitrate)

        self._can_bus = can.interface.Bus(
            interface=self.interface,
            channel=self.channel,
            bitrate=self.bitrate,
        )

    def close(self) -> None:
        if self._can_bus is not None:
            try:
                self._can_bus.shutdown()
            except Exception:
                pass
            self._can_bus = None

    @property
    def is_open(self) -> bool:
        return self._can_bus is not None

    def send(self, arbitration_id: int, data: bytes = b"", extended_id: bool = False) -> None:
        if self._can_bus is None or self._can is None:
            return
        msg = self._can.Message(arbitration_id=arbitration_id, is_extended_id=extended_id, data=data)
        try:
            self._can_bus.send(msg)
        except Exception as exc:
            self._tx_errors += 1
            self.tx_backoff_until = time.monotonic() + 0.02
            if self._tx_errors <= 3 or self._tx_errors % 100 == 0:
                log.warning("CAN TX error #%d on %s (arb=0x%x): %s", self._tx_errors, self.bus_id, arbitration_id, exc)

    def recv(self, timeout: float = 0.0) -> Any:
        if self._can_bus is None:
            return None
        return self._can_bus.recv(timeout=timeout)


class CanProtocolDriver(ABC):
    """Per-firmware CAN frame translator plugged into CanBusMux."""

    protocol_id: str = ""
    label: str = ""
    aliases: tuple[str, ...] = ()

    @classmethod
    def describe_schema(cls) -> dict[str, Any]:
        return {"controls": [], "telemetry": [], "roleDefaults": {}}

    @classmethod
    def scan(cls, interface: str, channel: str, bitrate: int = 1_000_000) -> list[int]:
        return []

    @abstractmethod
    def on_connect(self, transport: CanTransport, spec: ActuatorSpec) -> None: ...

    @abstractmethod
    def on_set_mode(
        self,
        transport: CanTransport,
        spec: ActuatorSpec,
        mode: str,
        target_rad: float,
        offset_rad: float,
    ) -> None: ...

    @abstractmethod
    def on_step(
        self,
        transport: CanTransport,
        spec: ActuatorSpec,
        state: ActuatorState,
        target_rad: float,
        offset_rad: float,
        send_heartbeat: bool,
        send_idle_poll: bool,
    ) -> None: ...

    @abstractmethod
    def decode_rx(
        self,
        spec: ActuatorSpec,
        arbitration_id: int,
        data: bytes,
        offset_rad: float,
    ) -> tuple[float, float] | None: ...

    def on_set_control(self, transport: CanTransport, spec: ActuatorSpec, key: str, value: Any) -> bool:
        return False

    def on_run_action(self, transport: CanTransport, spec: ActuatorSpec, key: str) -> bool:
        return False


class CanBusMux(ActuatorBus):
    """
    Unified CAN ActuatorBus that shares one physical CAN socket across actuators
    and dispatches each actuator to its configured firmware protocol translator.
    """

    def __init__(
        self,
        bus_id: str,
        transport: dict[str, Any],
        actuators: list[ActuatorSpec],
        default_protocol: str,
        driver_factory: Any,
    ) -> None:
        super().__init__(bus_id, transport, actuators)
        interface = str(transport.get("interface", "socketcan"))
        raw_channel = transport.get("channel", "can0")
        channel: int | str = int(raw_channel) if interface == "gs_usb" and str(raw_channel).isdigit() else str(raw_channel)
        bitrate = int(transport.get("bitrate", 1_000_000))

        self._can_transport = CanTransport(bus_id, interface, channel, bitrate)
        self._specs: dict[str, ActuatorSpec] = {a.id: a for a in actuators}
        self._hw_to_specs: dict[int, list[ActuatorSpec]] = {}
        for a in actuators:
            self._hw_to_specs.setdefault(a.hardware_id, []).append(a)

        self._drivers: dict[str, CanProtocolDriver] = {}
        driver_instances: dict[str, CanProtocolDriver] = {}
        for a in actuators:
            proto = a.protocol or default_protocol
            if proto not in driver_instances:
                driver_instances[proto] = driver_factory(proto)
            self._drivers[a.id] = driver_instances[proto]

        self._states: dict[str, ActuatorState] = {a.id: ActuatorState() for a in actuators}
        self._targets: dict[str, float] = {a.id: 0.0 for a in actuators}
        self._offsets: dict[str, float] = {a.id: 0.0 for a in actuators}
        self._last_feed = 0.0
        self._last_idle_poll = 0.0

    def connect(self) -> None:
        self._can_transport.open()
        log.info(
            "Connected CAN bus %s (%s:%s @ %d) with %d actuators",
            self.bus_id,
            self._can_transport.interface,
            self._can_transport.channel,
            self._can_transport.bitrate,
            len(self.actuators),
        )
        for spec in self.actuators:
            self._drivers[spec.id].on_connect(self._can_transport, spec)

    def close(self) -> None:
        if self._can_transport.is_open:
            try:
                self.set_mode("idle")
            except Exception:
                pass
            self._can_transport.close()

    def set_mode(self, mode: str, actuator_ids: list[str] | None = None) -> None:
        ids = actuator_ids if actuator_ids is not None else list(self._states.keys())
        for aid in ids:
            spec = self._specs.get(aid)
            if spec is None:
                continue
            # Bumpless transfer: latch target to current position before entering active mode.
            self._targets[aid] = self._states[aid].pos
            self._drivers[aid].on_set_mode(
                self._can_transport,
                spec,
                mode,
                self._targets[aid],
                self._offsets[aid],
            )
            self._states[aid].mode = mode
            self._states[aid].error = None

    def set_zero(self, actuator_ids: list[str] | None = None) -> None:
        ids = actuator_ids if actuator_ids is not None else list(self._states.keys())
        for aid in ids:
            if aid not in self._states:
                continue
            self._offsets[aid] += self._states[aid].pos
            self._states[aid].pos = 0.0
            self._targets[aid] = 0.0
            log.info("Zeroed actuator %s (offset=%.4f rad)", aid, self._offsets[aid])

    def write_targets(self, targets: dict[str, float]) -> None:
        for aid, value in targets.items():
            spec = self._specs.get(aid)
            if spec is None:
                continue
            val = float(value)
            if not math.isfinite(val):
                continue
            self._targets[aid] = max(spec.min_rad, min(spec.max_rad, val))

    def set_control(self, key: str, value: Any, actuator_ids: list[str] | None = None) -> None:
        ids = actuator_ids if actuator_ids is not None else list(self._states.keys())
        for aid in ids:
            spec = self._specs.get(aid)
            if spec is None:
                continue
            if key == "mode" and isinstance(value, str):
                self.set_mode(value, [aid])
                continue
            if key == "target_pos":
                self.write_targets({aid: float(value)})
                continue
            self._drivers[aid].on_set_control(self._can_transport, spec, key, value)

    def run_action(self, key: str, actuator_ids: list[str] | None = None) -> None:
        ids = actuator_ids if actuator_ids is not None else list(self._states.keys())
        for aid in ids:
            spec = self._specs.get(aid)
            if spec is None:
                continue
            if key == "zero":
                self.set_zero([aid])
                continue
            self._drivers[aid].on_run_action(self._can_transport, spec, key)

    def _drain_rx(self) -> None:
        if not self._can_transport.is_open:
            return
        while True:
            msg = self._can_transport.recv(timeout=0.0)
            if msg is None:
                break
            if getattr(msg, "is_error_frame", False):
                continue
            dev_id = msg.arbitration_id & 0x7F
            candidates = self._hw_to_specs.get(dev_id) or self.actuators
            data = bytes(msg.data)
            for spec in candidates:
                decoded = self._drivers[spec.id].decode_rx(
                    spec,
                    msg.arbitration_id,
                    data,
                    self._offsets[spec.id],
                )
                if decoded is not None:
                    self._states[spec.id].pos, self._states[spec.id].vel = decoded
                    break

    def step(self, dt: float) -> dict[str, ActuatorState]:
        if not self._can_transport.is_open:
            return self._states

        now = time.monotonic()
        if now < self._can_transport.tx_backoff_until:
            self._drain_rx()
            return self._states

        send_heartbeat = now - self._last_feed >= 0.2
        if send_heartbeat:
            self._last_feed = now
        send_idle_poll = now - self._last_idle_poll >= 0.1
        if send_idle_poll:
            self._last_idle_poll = now

        for spec in self.actuators:
            self._drivers[spec.id].on_step(
                self._can_transport,
                spec,
                self._states[spec.id],
                self._targets[spec.id],
                self._offsets[spec.id],
                send_heartbeat,
                send_idle_poll,
            )
            self._drain_rx()

        self._drain_rx()
        return self._states

