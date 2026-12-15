from __future__ import annotations

import logging
import os
import signal
import threading
import time
from typing import Any

import httpx
from dotenv import load_dotenv

from .discovery import discover_hardware
from .hal import (
    ActuatorBus,
    ActuatorSpec,
    ActuatorState,
    IoChannel,
    VideoSource,
    create_actuator_bus,
    create_io_channel,
    create_video_source,
)

def _configure_logging() -> None:
    level_name = os.getenv("ROBOKUBE_LOG_LEVEL", "OFF").strip().upper()
    if level_name in ("", "OFF", "NONE", "0", "FALSE"):
        logging.disable(logging.CRITICAL)
        return
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(level=level, format="[%(asctime)s] %(levelname)s %(message)s")
    if level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


log = logging.getLogger("robokube-worker")


class EdgeWorker:
    def __init__(
        self,
        server_url: str,
        node_id: str,
        tenant_id: str,
        token: str = "",
        registration_secret: str = "",
        node_name: str | None = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.node_id = node_id
        self.tenant_id = tenant_id
        self.node_name = node_name or node_id
        self.token = token
        self.registration_secret = registration_secret
        self.headers = {
            "Authorization": f"Bearer {token}",
            "x-robokube-tenant-id": tenant_id,
        }
        self.client = httpx.Client(timeout=3.0, headers=self.headers)

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._manifest_version = 0
        self._control_rate_hz = 50
        self._send_caps = True

        self._buses: list[ActuatorBus] = []
        self._cameras: list[VideoSource] = []
        self._io: dict[str, IoChannel] = {}
        self._actuator_to_bus: dict[str, ActuatorBus] = {}
        self._states: dict[str, ActuatorState] = {}
        self._cam_threads: list[threading.Thread] = []
        self._cam_stop = threading.Event()

    def register(self) -> dict[str, Any]:
        resp = httpx.post(
            f"{self.server_url}/api/nodes/register",
            headers={"Authorization": f"Bearer {self.registration_secret}"},
            json={
                "tenantId": self.tenant_id,
                "nodeId": self.node_id,
                "name": self.node_name,
            },
            timeout=5.0,
        )
        resp.raise_for_status()
        data = resp.json()
        self.token = str(data["nodeToken"])
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "x-robokube-tenant-id": self.tenant_id,
        }
        self.client.headers.update(self.headers)
        log.info("Registered node '%s' under tenant '%s'", self.node_id, self.tenant_id)
        return data["manifest"]

    def fetch_manifest(self) -> dict[str, Any]:
        resp = self.client.get(f"{self.server_url}/api/nodes/{self.node_id}/config")
        resp.raise_for_status()
        return resp.json()["manifest"]

    def apply_manifest(self, manifest: dict[str, Any]) -> None:
        self._teardown_hal()

        self._manifest_version = int(manifest.get("version", 1))
        self._control_rate_hz = int(manifest.get("controlRateHz", 50))

        actuators_by_bus: dict[str, list[ActuatorSpec]] = {}
        for raw in manifest.get("actuators", []):
            spec = ActuatorSpec(
                id=str(raw["id"]),
                bus_id=str(raw["busId"]),
                hardware_id=int(raw["hardwareId"]),
                name=str(raw.get("name") or raw.get("jointName") or raw["id"]),
                gear_ratio=float(raw.get("gearRatio", 1.0)),
                direction=int(raw.get("direction", 1)),
                min_rad=float(raw.get("minRad", -3.1416)),
                max_rad=float(raw.get("maxRad", 3.1416)),
                kp=float(raw.get("kp", 20.0)),
                kd=float(raw.get("kd", 1.0)),
                torque_limit=float(raw.get("torqueLimit", 2.0)),
                protocol=str(raw.get("protocol") or ""),
            )
            actuators_by_bus.setdefault(spec.bus_id, []).append(spec)

        for bus_cfg in manifest.get("buses", []):
            bus_id = str(bus_cfg["id"])
            specs = actuators_by_bus.get(bus_id, [])
            bus = create_actuator_bus(bus_cfg, specs)
            bus.connect()
            self._buses.append(bus)
            for s in specs:
                self._actuator_to_bus[s.id] = bus

        for io_cfg in manifest.get("ioChannels", []):
            ch = create_io_channel(io_cfg)
            self._io[ch.channel_id] = ch

        self._cam_stop.clear()
        for cam_cfg in manifest.get("cameras", []):
            cam = create_video_source(cam_cfg)
            cam.open()
            self._cameras.append(cam)
            t = threading.Thread(target=self._camera_loop, args=(cam,), daemon=True)
            t.start()
            self._cam_threads.append(t)

        log.info(
            "Loaded manifest v%d: %d buses, %d actuators, %d cameras, %d IO",
            self._manifest_version,
            len(self._buses),
            len(self._actuator_to_bus),
            len(self._cameras),
            len(self._io),
        )

    def _teardown_hal(self) -> None:
        self._cam_stop.set()
        for t in self._cam_threads:
            t.join(timeout=1.0)
        self._cam_threads.clear()

        for cam in self._cameras:
            try:
                cam.close()
            except Exception:
                pass
        self._cameras.clear()

        for bus in self._buses:
            try:
                bus.close()
            except Exception:
                pass
        self._buses.clear()
        self._actuator_to_bus.clear()

        for ch in self._io.values():
            try:
                ch.close()
            except Exception:
                pass
        self._io.clear()
        self._states.clear()

    def _camera_loop(self, cam: VideoSource) -> None:
        period = 1.0 / max(1, cam.fps)
        url = f"{self.server_url}/api/nodes/{self.node_id}/cameras/{cam.cam_id}/frame"
        sent = 0
        errors = 0
        with httpx.Client(timeout=2.0, headers=self.headers) as cam_client:
            while not self._stop_event.is_set() and not self._cam_stop.is_set():
                t0 = time.monotonic()
                jpeg = cam.read_jpeg()
                if jpeg:
                    try:
                        resp = cam_client.post(url, content=jpeg, headers={"Content-Type": "image/jpeg"})
                        if resp.status_code == 200:
                            sent += 1
                            if sent == 1 or sent % 50 == 0:
                                log.info("Camera %s sent frame #%d (%d bytes)", cam.cam_id, sent, len(jpeg))
                        else:
                            errors += 1
                            if errors <= 5 or errors % 50 == 0:
                                log.warning("Camera %s frame POST HTTP %d: %s", cam.cam_id, resp.status_code, resp.text[:120])
                    except Exception as exc:
                        errors += 1
                        if errors <= 5 or errors % 50 == 0:
                            log.warning("Camera %s frame POST error: %s", cam.cam_id, exc)
                elapsed = time.monotonic() - t0
                if elapsed < period:
                    time.sleep(period - elapsed)

    def _dispatch_to_buses(self, actuator_ids: list[str] | None, fn: Any) -> None:
        if actuator_ids:
            by_bus_ids: dict[ActuatorBus, list[str]] = {}
            for aid in actuator_ids:
                bus = self._actuator_to_bus.get(aid)
                if bus is not None:
                    by_bus_ids.setdefault(bus, []).append(aid)
            for bus, bus_ids in by_bus_ids.items():
                fn(bus, bus_ids)
        else:
            for bus in self._buses:
                fn(bus, None)

    def _handle_commands(self, commands: list[dict[str, Any]]) -> bool:
        reload_needed = False
        for cmd in commands:
            ctype = cmd.get("type")
            if ctype == "set_targets":
                targets = cmd.get("targets") or {}
                by_bus: dict[ActuatorBus, dict[str, float]] = {}
                for aid, val in targets.items():
                    bus = self._actuator_to_bus.get(aid)
                    if bus is not None:
                        by_bus.setdefault(bus, {})[aid] = float(val)
                for bus, bus_targets in by_bus.items():
                    bus.write_targets(bus_targets)
            elif ctype == "set_mode":
                mode = str(cmd.get("mode", "idle"))
                ids = cmd.get("actuatorIds")
                log.info("Command set_mode=%s actuatorIds=%s", mode, ids)
                self._dispatch_to_buses(ids, lambda bus, bus_ids: bus.set_mode(mode, bus_ids))
            elif ctype == "set_zero":
                self._dispatch_to_buses(cmd.get("actuatorIds"), lambda bus, bus_ids: bus.set_zero(bus_ids))
            elif ctype == "set_control":
                key = str(cmd.get("key", ""))
                value = cmd.get("value")
                if key:
                    self._dispatch_to_buses(
                        cmd.get("actuatorIds"),
                        lambda bus, bus_ids: bus.set_control(key, value, bus_ids),
                    )
            elif ctype == "run_action":
                key = str(cmd.get("key", ""))
                if key:
                    self._dispatch_to_buses(
                        cmd.get("actuatorIds"),
                        lambda bus, bus_ids: bus.run_action(key, bus_ids),
                    )
            elif ctype == "set_io":
                values = cmd.get("values") or {}
                for cid, val in values.items():
                    if cid in self._io:
                        self._io[cid].set_value(float(val))
            elif ctype == "reload_config":
                reload_needed = True
            elif ctype == "scan_hardware":
                self._send_caps = True
        return reload_needed

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self.registration_secret and not self.token:
                    manifest = self.register()
                else:
                    manifest = self.fetch_manifest()
                self.apply_manifest(manifest)
                break
            except Exception as exc:
                log.warning("Waiting for control plane (%s): %s", self.server_url, exc)
                time.sleep(2.0)

        dt = 1.0 / max(5, self._control_rate_hz)
        last_sync = 0.0
        sync_interval = 0.05  # 20 Hz telemetry/command sync

        try:
            while not self._stop_event.is_set():
                t0 = time.monotonic()

                with self._lock:
                    merged: dict[str, ActuatorState] = {}
                    for bus in self._buses:
                        merged.update(bus.step(dt))
                    self._states = merged

                if t0 - last_sync >= sync_interval:
                    last_sync = t0
                    telemetry = {
                        "timestampNs": time.time_ns(),
                        "actuators": {aid: st.to_dict() for aid, st in self._states.items()},
                        "io": {cid: ch.get_value() for cid, ch in self._io.items()},
                    }
                    try:
                        payload: dict[str, Any] = {"telemetry": telemetry}
                        sending_caps = self._send_caps
                        if sending_caps:
                            payload["capabilities"] = discover_hardware()
                        resp = self.client.post(
                            f"{self.server_url}/api/nodes/{self.node_id}/sync",
                            json=payload,
                        )
                        if resp.status_code == 200:
                            if sending_caps:
                                self._send_caps = False
                            data = resp.json()
                            commands = data.get("commands", [])
                            server_ver = int(data.get("manifestVersion", self._manifest_version))
                            with self._lock:
                                need_reload = self._handle_commands(commands) or server_ver != self._manifest_version
                            if need_reload:
                                self.apply_manifest(self.fetch_manifest())
                    except Exception:
                        pass

                elapsed = time.monotonic() - t0
                if elapsed < dt:
                    time.sleep(dt - elapsed)
        finally:
            self._teardown_hal()
            self.client.close()

    def stop(self) -> None:
        self._stop_event.set()


def main() -> None:
    load_dotenv()
    _configure_logging()
    server_url = os.getenv("ROBOKUBE_SERVER_URL", "http://127.0.0.1:3010")
    tenant_id = os.getenv("ROBOKUBE_TENANT_ID", "").strip()
    node_id = os.getenv("ROBOKUBE_NODE_ID", "node-1").strip()
    node_name = os.getenv("ROBOKUBE_NODE_NAME", "").strip() or node_id
    token = os.getenv("ROBOKUBE_NODE_TOKEN", "").strip()
    registration_secret = os.getenv("ROBOKUBE_REGISTRATION_SECRET", "").strip()

    if not tenant_id:
        raise SystemExit("Set ROBOKUBE_TENANT_ID in .env (copy from RoboKube Profile -> Worker .env).")
    if not token and not registration_secret:
        raise SystemExit("Set ROBOKUBE_REGISTRATION_SECRET or ROBOKUBE_NODE_TOKEN in .env.")

    worker = EdgeWorker(
        server_url=server_url,
        node_id=node_id,
        tenant_id=tenant_id,
        token=token,
        registration_secret=registration_secret,
        node_name=node_name,
    )
    signal.signal(signal.SIGINT, lambda *_: worker.stop())
    signal.signal(signal.SIGTERM, lambda *_: worker.stop())
    worker.run()


if __name__ == "__main__":
    main()
