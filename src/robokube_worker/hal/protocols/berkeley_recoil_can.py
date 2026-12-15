from __future__ import annotations

import logging
import struct
import time
from typing import Any

from ..base import ActuatorSpec, ActuatorState
from ..transports.can import CanProtocolDriver, CanTransport, ensure_socketcan_up

log = logging.getLogger(__name__)

# Recoil CANopen-like frame IDs: arb_id = (func_id << 7) | (device_id & 0x7F)
FUNC_ID_POS = 7
DEVICE_ID_MSK = 0x7F

FUNC_NMT = 0b0000
FUNC_HEARTBEAT = 0b0001
FUNC_RECEIVE_SDO = 0b1100
FUNC_RECEIVE_PDO_1 = 0b0011
FUNC_TRANSMIT_PDO_1 = 0b0100
FUNC_RECEIVE_PDO_2 = 0b0101
FUNC_TRANSMIT_PDO_2 = 0b0110

MODE_MAP = {
    "idle": 0x01,
    "damping": 0x02,
    "position": 0x13,
    "velocity": 0x12,
    "effort": 0x11,
}

PARAM_POSITION_KP = 0x020
PARAM_VELOCITY_KP = 0x028  # used as kd in Recoil position mode
PARAM_TORQUE_LIMIT = 0x030


class BerkeleyRecoilCanDriver(CanProtocolDriver):
    """Firmware protocol translator for Berkeley Recoil / B-G431B-ESC1 CAN."""

    protocol_id = "berkeley_recoil_can"
    label = "Berkeley Recoil CAN (B-G431B-ESC1)"
    aliases = ("recoil_can",)

    @classmethod
    def describe_schema(cls) -> dict[str, Any]:
        return {
            "controls": [
                {
                    "key": "mode",
                    "type": "enum_in",
                    "label": "Mode",
                    "semantic": "mode",
                    "options": ["idle", "damping", "position", "velocity"],
                    "default": "idle",
                },
                {
                    "key": "target_pos",
                    "type": "number_in",
                    "label": "Target Position",
                    "semantic": "target_position",
                    "domain": "joint",
                    "unit": "rad",
                    "step": 0.02,
                },
                {
                    "key": "kp",
                    "type": "number_in",
                    "label": "kp",
                    "semantic": "stiffness",
                    "min": 0.0,
                    "max": 100.0,
                    "step": 0.5,
                    "default": 20.0,
                },
                {
                    "key": "kd",
                    "type": "number_in",
                    "label": "kd",
                    "semantic": "damping",
                    "min": 0.0,
                    "max": 20.0,
                    "step": 0.1,
                    "default": 1.0,
                },
                {
                    "key": "torque_limit",
                    "type": "number_in",
                    "label": "Torque Limit",
                    "semantic": "effort_limit",
                    "domain": "joint",
                    "unit": "Nm",
                    "min": 0.0,
                    "max": 20.0,
                    "step": 0.5,
                    "default": 2.0,
                },
                {
                    "key": "zero",
                    "type": "action",
                    "label": "Zero",
                    "semantic": "zero",
                },
            ],
            "telemetry": [
                {
                    "key": "pos",
                    "type": "number_out",
                    "label": "Position",
                    "semantic": "position",
                    "domain": "joint",
                    "unit": "rad",
                    "precision": 2,
                },
                {
                    "key": "vel",
                    "type": "number_out",
                    "label": "Velocity",
                    "semantic": "velocity",
                    "domain": "joint",
                    "unit": "rad/s",
                    "precision": 2,
                },
                {
                    "key": "error",
                    "type": "text_out",
                    "label": "Error",
                    "semantic": "error",
                },
            ],
            "roleDefaults": {
                "position": "pos",
                "velocity": "vel",
                "target_position": "target_pos",
                "mode": "mode",
                "enable_mode": "position",
                "disable_mode": "idle",
                "zero_action": "zero",
            },
        }

    @classmethod
    def scan(cls, interface: str = "socketcan", channel: str = "can0", bitrate: int = 1_000_000) -> list[int]:
        """Probe CAN IDs 1..32 with RPDO1 ping and return responding IDs."""
        try:
            import can  # type: ignore
        except ImportError:
            return []

        if interface == "socketcan":
            ensure_socketcan_up(channel, bitrate)

        found: set[int] = set()
        try:
            bus = can.interface.Bus(
                interface=interface,
                channel=int(channel) if interface == "gs_usb" and str(channel).isdigit() else channel,
                bitrate=bitrate,
            )
        except Exception as exc:
            log.debug("CAN scan open failed on %s:%s: %s", interface, channel, exc)
            return []

        try:
            ping_payload = bytes([0xCA, 0, 0, 0, 0, 0, 0, 0])
            for dev_id in range(1, 33):
                arb_id = (FUNC_RECEIVE_PDO_1 << FUNC_ID_POS) | dev_id
                try:
                    bus.send(can.Message(arbitration_id=arb_id, is_extended_id=False, data=ping_payload))
                except Exception:
                    break
                time.sleep(0.002)

            deadline = time.monotonic() + 0.15
            while time.monotonic() < deadline:
                msg = bus.recv(timeout=0.02)
                if msg is None:
                    continue
                if getattr(msg, "is_error_frame", False):
                    continue
                func_id = msg.arbitration_id >> FUNC_ID_POS
                dev_id = msg.arbitration_id & DEVICE_ID_MSK
                if dev_id > 0 and func_id in (FUNC_TRANSMIT_PDO_1, FUNC_TRANSMIT_PDO_2, FUNC_HEARTBEAT):
                    found.add(dev_id)
        finally:
            try:
                bus.shutdown()
            except Exception:
                pass
        return sorted(found)

    @staticmethod
    def _arb(device_id: int, func_id: int) -> int:
        return (func_id << FUNC_ID_POS) | (device_id & DEVICE_ID_MSK)

    def _write_param_f32(self, transport: CanTransport, device_id: int, param_id: int, value: float) -> None:
        payload = struct.pack("<BHBf", 0x01 << 5, param_id, 0, float(value))
        transport.send(self._arb(device_id, FUNC_RECEIVE_SDO), payload)

    def on_set_control(self, transport: CanTransport, spec: ActuatorSpec, key: str, value: Any) -> bool:
        if key == "kp":
            spec.kp = float(value)
            self._write_param_f32(transport, spec.hardware_id, PARAM_POSITION_KP, spec.kp)
            return True
        if key == "kd":
            spec.kd = float(value)
            self._write_param_f32(transport, spec.hardware_id, PARAM_VELOCITY_KP, spec.kd)
            return True
        if key == "torque_limit":
            spec.torque_limit = float(value)
            self._write_param_f32(transport, spec.hardware_id, PARAM_TORQUE_LIMIT, spec.torque_limit)
            return True
        return False

    def on_connect(self, transport: CanTransport, spec: ActuatorSpec) -> None:
        transport.send(self._arb(spec.hardware_id, FUNC_NMT), struct.pack("<BB", MODE_MAP["idle"], spec.hardware_id))
        time.sleep(0.002)
        self._write_param_f32(transport, spec.hardware_id, PARAM_POSITION_KP, spec.kp)
        time.sleep(0.002)
        self._write_param_f32(transport, spec.hardware_id, PARAM_VELOCITY_KP, spec.kd)
        time.sleep(0.002)
        self._write_param_f32(transport, spec.hardware_id, PARAM_TORQUE_LIMIT, spec.torque_limit)
        time.sleep(0.002)
        transport.send(self._arb(spec.hardware_id, FUNC_HEARTBEAT))

    def on_set_mode(
        self,
        transport: CanTransport,
        spec: ActuatorSpec,
        mode: str,
        target_rad: float,
        offset_rad: float,
    ) -> None:
        recoil_mode = MODE_MAP.get(mode)
        if recoil_mode is None:
            log.warning("Unknown mode '%s' for BerkeleyRecoilCanDriver", mode)
            return
        transport.send(self._arb(spec.hardware_id, FUNC_HEARTBEAT))
        transport.send(self._arb(spec.hardware_id, FUNC_NMT), struct.pack("<BB", recoil_mode, spec.hardware_id))
        # Firmware MotorController_reset() resets position_target = 0.f on NMT mode change;
        # immediately overwrite it with the latched target before the motor can jump.
        ratio = max(1e-6, abs(spec.gear_ratio))
        pos_cmd = (target_rad + offset_rad) * spec.direction * ratio
        transport.send(self._arb(spec.hardware_id, FUNC_RECEIVE_PDO_2), struct.pack("<ff", pos_cmd, 0.0))

    def on_step(
        self,
        transport: CanTransport,
        spec: ActuatorSpec,
        state: ActuatorState,
        target_rad: float,
        offset_rad: float,
        send_heartbeat: bool,
        send_idle_poll: bool,
    ) -> None:
        if send_heartbeat:
            transport.send(self._arb(spec.hardware_id, FUNC_HEARTBEAT))
        if state.mode == "idle" and not send_idle_poll:
            return
        ratio = max(1e-6, abs(spec.gear_ratio))
        pos_cmd = (target_rad + offset_rad) * spec.direction * ratio
        vel_cmd = 0.0
        if state.mode == "velocity":
            pos_cmd = 0.0
            vel_cmd = target_rad * spec.direction * ratio
        transport.send(self._arb(spec.hardware_id, FUNC_RECEIVE_PDO_2), struct.pack("<ff", pos_cmd, vel_cmd))

    def decode_rx(
        self,
        spec: ActuatorSpec,
        arbitration_id: int,
        data: bytes,
        offset_rad: float,
    ) -> tuple[float, float] | None:
        dev_id = arbitration_id & DEVICE_ID_MSK
        if dev_id != spec.hardware_id:
            return None
        func_id = arbitration_id >> FUNC_ID_POS
        if func_id == FUNC_TRANSMIT_PDO_2 and len(data) >= 8:
            meas_pos, meas_vel = struct.unpack("<ff", data[:8])
            ratio = max(1e-6, abs(spec.gear_ratio))
            pos = (meas_pos / ratio) * spec.direction - offset_rad
            vel = (meas_vel / ratio) * spec.direction
            return pos, vel
        return None

