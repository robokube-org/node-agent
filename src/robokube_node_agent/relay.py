from __future__ import annotations

import asyncio
import io
import logging
import os
import signal
from typing import Any

import httpx
from dotenv import load_dotenv
from PIL import Image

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


log = logging.getLogger("robokube-relay")


async def relay_camera_to_livekit(
    *,
    livekit_url: str,
    publish_token: str,
    camera_id: str,
    mjpeg_url: str,
    headers: dict[str, str],
    width: int,
    height: int,
    fps: int,
    stop_event: asyncio.Event,
) -> None:
    """
    Server-side relay: decodes raw MJPEG frames from a thin edge worker
    and publishes them as a WebRTC VideoTrack into LiveKit.
    """
    try:
        from livekit import rtc  # type: ignore
    except ImportError as exc:
        raise RuntimeError("Install LiveKit SDK: pip install -e '.[livekit]'") from exc

    room = rtc.Room()
    await room.connect(livekit_url, publish_token)
    source = rtc.VideoSource(width, height)
    track = rtc.LocalVideoTrack.create_video_track(camera_id, source)
    options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_CAMERA)
    await room.local_participant.publish_track(track, options)
    log.info("Relay connected and publishing track '%s' to %s", camera_id, livekit_url)

    boundary = b"--robokubeframe"
    frames_sent = 0
    decode_errors = 0
    try:
        async with httpx.AsyncClient(timeout=None, headers=headers) as client:
            async with client.stream("GET", mjpeg_url) as resp:
                resp.raise_for_status()
                buf = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=16384):
                    if stop_event.is_set():
                        break
                    buf.extend(chunk)
                    while True:
                        start = buf.find(b"\xff\xd8")
                        if start == -1:
                            break
                        end = buf.find(b"\xff\xd9", start + 2)
                        if end == -1:
                            break
                        jpeg_bytes = bytes(buf[start : end + 2])
                        del buf[: end + 2]
                        # Drop stale prefix before next boundary if buffer grew.
                        if len(buf) > 512_000:
                            last_b = buf.rfind(boundary)
                            if last_b > 0:
                                del buf[:last_b]

                        try:
                            img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGBA")
                        except Exception as exc:
                            decode_errors += 1
                            if decode_errors <= 5 or decode_errors % 50 == 0:
                                log.warning("Pillow decode error #%d for '%s' (%d bytes): %s", decode_errors, camera_id, len(jpeg_bytes), exc)
                            continue
                        if img.size != (width, height):
                            img = img.resize((width, height))
                        frame = rtc.VideoFrame(width, height, rtc.VideoBufferType.RGBA, img.tobytes())
                        source.capture_frame(frame)
                        frames_sent += 1
                        if frames_sent == 1 or frames_sent % 50 == 0:
                            log.info("Relayed frame #%d for '%s' (%d bytes, %dx%d)", frames_sent, camera_id, len(jpeg_bytes), width, height)
                        await asyncio.sleep(0)
    finally:
        await room.disconnect()
        log.info("Relay disconnected for camera '%s'", camera_id)


async def _async_main() -> None:
    load_dotenv()
    _configure_logging()
    server_url = os.getenv("ROBOKUBE_SERVER_URL", "http://127.0.0.1:3010").rstrip("/")
    tenant_id = os.getenv("ROBOKUBE_TENANT_ID", "").strip()
    node_id = os.getenv("ROBOKUBE_NODE_ID", "node-1").strip()
    node_token = os.getenv("ROBOKUBE_NODE_TOKEN", "").strip()
    reg_secret = os.getenv("ROBOKUBE_REGISTRATION_SECRET", "").strip()
    auth_token = node_token or reg_secret
    if not tenant_id or not auth_token:
        raise SystemExit("Set ROBOKUBE_TENANT_ID and ROBOKUBE_REGISTRATION_SECRET (or ROBOKUBE_NODE_TOKEN) in .env")

    headers = {"Authorization": f"Bearer {auth_token}", "x-robokube-tenant-id": tenant_id}
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    # Active relays keyed by camera_id -> (signature, stop_ev, task)
    active: dict[str, tuple[tuple[int, int, int], asyncio.Event, asyncio.Task[None]]] = {}

    async with httpx.AsyncClient(timeout=5.0, headers=headers) as client:
        try:
            while not stop_event.is_set():
                try:
                    cfg_resp = await client.get(f"{server_url}/api/nodes/{node_id}/config")
                    cfg_resp.raise_for_status()
                    manifest: dict[str, Any] = cfg_resp.json()["manifest"]
                    desired: dict[str, tuple[int, int, int]] = {
                        str(cam["id"]): (
                            int(cam.get("width", 640)),
                            int(cam.get("height", 480)),
                            int(cam.get("fps", 15)),
                        )
                        for cam in manifest.get("cameras", [])
                    }

                    # Stop removed or changed cameras.
                    for cid in list(active.keys()):
                        sig_cur, cam_stop, task = active[cid]
                        if cid not in desired or desired[cid] != sig_cur or task.done():
                            cam_stop.set()
                            task.cancel()
                            try:
                                await task
                            except (asyncio.CancelledError, Exception):
                                pass
                            del active[cid]

                    # Start newly added or updated cameras.
                    for cid, (w, h, fps) in desired.items():
                        if cid in active:
                            continue
                        tok_resp = await client.post(
                            f"{server_url}/api/nodes/{node_id}/livekit-publish-token",
                            json={"cameraId": cid},
                        )
                        tok_resp.raise_for_status()
                        tok = tok_resp.json()
                        cam_stop = asyncio.Event()
                        task = asyncio.create_task(
                            relay_camera_to_livekit(
                                livekit_url=tok["serverUrl"],
                                publish_token=tok["token"],
                                camera_id=cid,
                                mjpeg_url=f"{server_url}/api/nodes/{node_id}/cameras/{cid}/stream",
                                headers=headers,
                                width=w,
                                height=h,
                                fps=fps,
                                stop_event=cam_stop,
                            )
                        )
                        active[cid] = ((w, h, fps), cam_stop, task)
                        log.info("Started dynamic relay for '%s' (%dx%d @ %dfps)", cid, w, h, fps)
                except Exception as exc:
                    log.warning("Manifest sync error in relay: %s", exc)

                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
        finally:
            for _sig, cam_stop, task in active.values():
                cam_stop.set()
                task.cancel()
            if active:
                await asyncio.gather(*(t for _, _, t in active.values()), return_exceptions=True)


def main() -> None:
    asyncio.run(_async_main())


if __name__ == "__main__":
    main()

