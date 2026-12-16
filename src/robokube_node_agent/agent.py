from __future__ import annotations

import asyncio
import io
import logging
import os
import signal
import threading
import time
from typing import Any

import httpx
from dotenv import load_dotenv
from PIL import Image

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
        self._availability: dict[str, dict[str, str]] = {}
        self._bus_meta: dict[ActuatorBus, tuple[str, dict[str, Any], list[ActuatorSpec]]] = {}
        self._io_meta: dict[str, dict[str, Any]] = {}
        self._failed_buses: dict[str, tuple[dict[str, Any], list[ActuatorSpec]]] = {}
        self._failed_io: dict[str, dict[str, Any]] = {}
        self._failed_cameras: dict[str, dict[str, Any]] = {}
        self._cam_threads: list[threading.Thread] = []
        self._cam_stop = threading.Event()

    def _mark_online(self, key: str) -> None:
        self._availability[key] = {"state": "online"}

    def _mark_unavailable(self, key: str, reason: str, message: str) -> None:
        self._availability[key] = {"state": "unavailable", "reason": reason, "message": message}

    def _open_bus(self, bus_cfg: dict[str, Any], specs: list[ActuatorSpec], *, is_reconnect: bool = False) -> bool:
        bus_id = str(bus_cfg["id"])
        try:
            bus = create_actuator_bus(bus_cfg, specs)
            bus.connect()
            if is_reconnect:
                try:
                    bus.set_mode("idle", None)
                except Exception:
                    pass
            self._buses.append(bus)
            self._bus_meta[bus] = (bus_id, bus_cfg, specs)
            for s in specs:
                self._actuator_to_bus[s.id] = bus
                self._mark_online(f"actuator:{s.id}")
            self._failed_buses.pop(bus_id, None)
            self._mark_online(f"bus:{bus_id}")
            if is_reconnect:
                log.info("Reconnected bus '%s'", bus_id)
            return True
        except Exception as exc:
            msg = str(exc)
            if bus_id not in self._failed_buses:
                log.warning("Bus '%s' unavailable: %s", bus_id, msg)
            self._failed_buses[bus_id] = (bus_cfg, specs)
            self._mark_unavailable(f"bus:{bus_id}", "hardware_unavailable", msg)
            for s in specs:
                self._mark_unavailable(f"actuator:{s.id}", "bus_offline", f"{bus_id}: {msg}")
            return False

    def _open_io(self, io_cfg: dict[str, Any], *, is_reconnect: bool = False) -> bool:
        cid = str(io_cfg.get("id", "unknown"))
        try:
            ch = create_io_channel(io_cfg)
            self._io[ch.channel_id] = ch
            self._io_meta[ch.channel_id] = io_cfg
            self._failed_io.pop(cid, None)
            self._mark_online(f"io:{ch.channel_id}")
            if is_reconnect:
                log.info("Reconnected IO channel '%s'", ch.channel_id)
            return True
        except Exception as exc:
            msg = str(exc)
            if cid not in self._failed_io:
                log.warning("IO channel '%s' unavailable: %s", cid, msg)
            self._failed_io[cid] = io_cfg
            self._mark_unavailable(f"io:{cid}", "hardware_unavailable", msg)
            return False

    def _open_camera(self, cam_cfg: dict[str, Any], *, is_reconnect: bool = False) -> bool:
        cam_id = str(cam_cfg.get("id", "unknown"))
        try:
            cam = create_video_source(cam_cfg)
            cam.open()
            self._cameras.append(cam)
            t = threading.Thread(target=self._camera_loop, args=(cam,), daemon=True)
            t.start()
            self._cam_threads.append(t)
            self._failed_cameras.pop(cam_id, None)
            self._mark_online(f"camera:{cam_id}")
            if is_reconnect:
                log.info("Reconnected camera '%s'", cam_id)
            return True
        except Exception as exc:
            msg = str(exc)
            if cam_id not in self._failed_cameras:
                log.warning("Camera '%s' unavailable: %s", cam_id, msg)
            self._failed_cameras[cam_id] = cam_cfg
            self._mark_unavailable(f"camera:{cam_id}", "hardware_unavailable", msg)
            return False

    def _retry_failed_hardware(self) -> None:
        if not (self._failed_buses or self._failed_io or self._failed_cameras):
            return
        with self._lock:
            for bus_id, (bus_cfg, specs) in list(self._failed_buses.items()):
                self._open_bus(bus_cfg, specs, is_reconnect=True)
            for cid, io_cfg in list(self._failed_io.items()):
                self._open_io(io_cfg, is_reconnect=True)
            for cam_id, cam_cfg in list(self._failed_cameras.items()):
                self._open_camera(cam_cfg, is_reconnect=True)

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
        self._availability.clear()
        self._bus_meta.clear()
        self._io_meta.clear()
        self._failed_buses.clear()
        self._failed_io.clear()
        self._failed_cameras.clear()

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
            self._open_bus(bus_cfg, specs)

        for io_cfg in manifest.get("ioChannels", []):
            self._open_io(io_cfg)

        self._cam_stop.clear()
        for cam_cfg in manifest.get("cameras", []):
            self._open_camera(cam_cfg)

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
        try:
            from livekit import rtc  # type: ignore
        except ImportError:
            log.warning("LiveKit SDK not installed; falling back to HTTP frame upload for %s", cam.cam_id)
            self._camera_http_loop(cam)
            return

        asyncio.run(self._camera_livekit_loop(cam, rtc))

    async def _camera_livekit_loop(self, cam: VideoSource, rtc: Any) -> None:
        period = 1.0 / max(1, cam.fps)
        token_url = f"{self.server_url}/api/nodes/{self.node_id}/livekit-publish-token"

        while not self._stop_event.is_set() and not self._cam_stop.is_set():
            room = None
            try:
                async with httpx.AsyncClient(timeout=5.0, headers=self.headers) as client:
                    resp = await client.post(token_url, json={"cameraId": cam.cam_id})
                if resp.status_code == 503:
                    log.info("LiveKit not configured on server; falling back to HTTP frames for %s", cam.cam_id)
                    await asyncio.to_thread(self._camera_http_loop, cam)
                    return
                resp.raise_for_status()
                tok = resp.json()

                room = rtc.Room()
                await room.connect(tok["serverUrl"], tok["token"])
                source = rtc.VideoSource(cam.width, cam.height)
                track = rtc.LocalVideoTrack.create_video_track(cam.cam_id, source)
                options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_CAMERA)
                await room.local_participant.publish_track(track, options)
                log.info("Camera %s publishing directly to LiveKit (%s)", cam.cam_id, tok["serverUrl"])

                sent = 0
                while not self._stop_event.is_set() and not self._cam_stop.is_set():
                    t0 = time.monotonic()
                    jpeg = await asyncio.to_thread(cam.read_jpeg)
                    if jpeg:
                        try:
                            img = Image.open(io.BytesIO(jpeg)).convert("RGBA")
                            if img.size != (cam.width, cam.height):
                                img = img.resize((cam.width, cam.height))
                            frame = rtc.VideoFrame(
                                cam.width, cam.height, rtc.VideoBufferType.RGBA, img.tobytes()
                            )
                            source.capture_frame(frame)
                            sent += 1
                            if sent == 1 or sent % 150 == 0:
                                log.info("Camera %s published LiveKit frame #%d (%dx%d)", cam.cam_id, sent, cam.width, cam.height)
                        except Exception as exc:
                            log.warning("Camera %s frame decode error: %s", cam.cam_id, exc)
                    elapsed = time.monotonic() - t0
                    if elapsed < period:
                        await asyncio.sleep(period - elapsed)
                    else:
                        await asyncio.sleep(0)
            except Exception as exc:
                log.warning("Camera %s LiveKit publish error, retrying in 3s: %s", cam.cam_id, exc)
                await asyncio.sleep(3.0)
            finally:
                if room is not None:
                    try:
                        await room.disconnect()
                    except Exception:
                        pass

    def _camera_http_loop(self, cam: VideoSource) -> None:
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
        last_reconnect = 0.0
        reconnect_interval = 5.0

        try:
            while not self._stop_event.is_set():
                t0 = time.monotonic()

                if t0 - last_reconnect >= reconnect_interval:
                    last_reconnect = t0
                    self._retry_failed_hardware()

                with self._lock:
                    merged: dict[str, ActuatorState] = {}
                    failed_buses: list[ActuatorBus] = []
                    for bus in self._buses:
                        try:
                            merged.update(bus.step(dt))
                        except Exception as exc:
                            meta = self._bus_meta.get(bus)
                            bus_id = meta[0] if meta else getattr(bus, "bus_id", str(bus))
                            log.warning("Bus '%s' failed during step, detaching: %s", bus_id, exc)
                            self._mark_unavailable(f"bus:{bus_id}", "hardware_lost", str(exc))
                            if meta:
                                self._failed_buses[bus_id] = (meta[1], meta[2])
                                for s in meta[2]:
                                    self._mark_unavailable(f"actuator:{s.id}", "bus_offline", f"{bus_id}: {exc}")
                            failed_buses.append(bus)
                    for bus in failed_buses:
                        if bus in self._buses:
                            self._buses.remove(bus)
                        self._bus_meta.pop(bus, None)
                        for aid, mapped_bus in list(self._actuator_to_bus.items()):
                            if mapped_bus is bus:
                                self._actuator_to_bus.pop(aid, None)
                        try:
                            bus.close()
                        except Exception:
                            pass
                    self._states = merged

                if t0 - last_sync >= sync_interval:
                    last_sync = t0
                    io_values: dict[str, float] = {}
                    for cid, ch in list(self._io.items()):
                        try:
                            io_values[cid] = ch.get_value()
                        except Exception as exc:
                            log.warning("IO channel '%s' read failed, detaching: %s", cid, exc)
                            self._mark_unavailable(f"io:{cid}", "hardware_lost", str(exc))
                            io_cfg = self._io_meta.pop(cid, None)
                            if io_cfg:
                                self._failed_io[cid] = io_cfg
                            try:
                                ch.close()
                            except Exception:
                                pass
                            self._io.pop(cid, None)
                    telemetry = {
                        "timestampNs": time.time_ns(),
                        "actuators": {aid: st.to_dict() for aid, st in self._states.items()},
                        "io": io_values,
                    }
                    try:
                        payload: dict[str, Any] = {
                            "telemetry": telemetry,
                            "availability": dict(self._availability),
                        }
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
