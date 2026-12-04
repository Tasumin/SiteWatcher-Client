import base64
import os
import time
from datetime import datetime, timezone

import requests

from .checks import RTSPProbeSkipped, rtsp, capture_snapshot
from .viewing_window import is_viewing
from .rtsp_confirmation import confirmation_delay

SERVER = os.environ["SITEWATCH_SERVER_URL"].rstrip("/")
TOKEN = os.environ["SITEWATCH_AGENT_TOKEN"]
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
SNAPSHOT_INTERVAL = max(30, int(os.getenv("SITEWATCH_SNAPSHOT_INTERVAL_SECONDS", "300")))


def api(method: str, path: str, **kwargs):
    return requests.request(method, SERVER + path, headers=HEADERS, timeout=25, **kwargs)


def _snapshot_payload(device_id: str, stream: dict, snapshot: dict, validation_requested_at=None):
    payload = {
        "deviceId": device_id,
        "streamId": stream["id"],
        "capturedAt": datetime.now(timezone.utc).isoformat(),
        "contentType": "image/jpeg",
        "imageBase64": base64.b64encode(snapshot["jpeg"]).decode("ascii"),
        "width": snapshot.get("width"),
        "height": snapshot.get("height"),
    }
    if validation_requested_at:
        payload["validationRequestedAt"] = validation_requested_at
    return payload


def _capture(device, stream, url, username, password, timeout):
    fake_device = {
        "id": f"nvr-{stream['id']}",
        "name": stream.get("name") or f"Channel {stream.get('channel')}",
        "type": "camera",
        "host": device.get("host"),
        "timeoutSeconds": timeout,
        "checks": [{
            "type": "rtsp",
            "url": url,
            "username": username,
            "password": password,
        }],
    }
    return capture_snapshot(fake_device)


def nvr_stream_loop():
    # The live-stream control WebSocket is owned by service_entry.py.  This
    # worker only performs NVR channel health checks, validation and snapshots.
    print(f"[nvr] camera stream worker started server={SERVER}", flush=True)
    next_due = {}
    last_snapshot = {}
    while True:
        try:
            response = api("GET", "/api/agent/config")
            response.raise_for_status()
            cfg = response.json()
            now = time.time()
            for device in cfg.get("devices", []):
                streams = device.get("nvrStreams") or []
                if not streams:
                    continue
                interval = max(10, int(device.get("checkIntervalSeconds", 60)))
                timeout = max(1, int(device.get("timeoutSeconds", 8)))
                for stream in streams:
                    sid = stream.get("id")
                    validation_requested_at = stream.get("validationRequestedAt")
                    draft = stream.get("validationDraft") or {}
                    force_validation = bool(validation_requested_at)
                    preview_validation = bool(force_validation and draft)
                    url = draft.get("url") if preview_validation else stream.get("url")
                    username = draft.get("username") if preview_validation else stream.get("username")
                    password = draft.get("password") if preview_validation else stream.get("password")
                    channel = draft.get("channel") if preview_validation else stream.get("channel")
                    if not sid or not url:
                        continue
                    if not force_validation and now < next_due.get(sid, 0):
                        continue
                    next_due[sid] = now + interval
                    if not force_validation and is_viewing("nvr_stream", str(sid)):
                        print(f"[nvr] RTSP probe skipped stream={sid} name={stream.get('name')} channel={channel} reason=viewing_window", flush=True)
                        continue
                    started = time.monotonic()
                    if force_validation:
                        print(f"[nvr] validating {stream.get('name')} channel={channel} request={validation_requested_at} preview={preview_validation}", flush=True)
                    try:
                        ok, latency, error = rtsp(
                            url,
                            username,
                            password,
                            timeout,
                            probe_context=f"nvr_stream={sid} name={stream.get('name')} channel={channel}",
                            viewing_source=None if force_validation else ("nvr_stream", str(sid)),
                            use_probe_limit=not force_validation,
                        )
                    except RTSPProbeSkipped:
                        print(f"[nvr] RTSP probe skipped stream={sid} name={stream.get('name')} channel={channel} reason=viewing_window", flush=True)
                        continue
                    message = "RTSP stream available" if ok else (error or "RTSP stream unavailable")
                    payload = {
                        "deviceId": device["id"],
                        "streamId": sid,
                        "streamName": stream.get("name"),
                        "channel": channel,
                        "observedAt": datetime.now(timezone.utc).isoformat(),
                        "overallOk": ok,
                        "latencyMs": latency,
                        "message": message,
                        "url": url,
                        "validationRequestedAt": validation_requested_at,
                        "previewValidation": preview_validation,
                    }
                    try:
                        r = api("POST", "/api/agent/nvr-stream-results", json=payload)
                        if not r.ok:
                            print(f"[nvr] {stream.get('name')}: result HTTP {r.status_code}: {r.text[:250]}", flush=True)
                        elif not force_validation and r.json().get("confirmationPending") is True:
                            delay=confirmation_delay({**device,**stream}, r.json().get("confirmationDelaySeconds"))
                            if delay is not None:next_due[sid]=time.time()+delay
                        elif force_validation:
                            print(f"[nvr] validation {stream.get('name')}: {'PASS' if ok else 'FAIL'} {message}", flush=True)
                    except Exception as exc:
                        print(f"[nvr] {stream.get('name')}: result upload failed: {exc}", flush=True)

                    # A manual/draft validation always attempts to capture a real frame immediately.
                    if ok and force_validation:
                        try:
                            snapshot = _capture(device, stream, url, username, password, timeout)
                            if snapshot:
                                sr = api("POST", "/api/agent/nvr-stream-snapshot", json=_snapshot_payload(device["id"], stream, snapshot, validation_requested_at))
                                if sr.ok:
                                    print(f"[nvr] validation preview captured {stream.get('name')} {snapshot.get('width')}x{snapshot.get('height')}", flush=True)
                                else:
                                    print(f"[nvr] {stream.get('name')}: validation snapshot HTTP {sr.status_code}: {sr.text[:250]}", flush=True)
                        except Exception as exc:
                            print(f"[nvr] {stream.get('name')}: validation snapshot failed: {exc}", flush=True)

                    if ok and not force_validation and now - last_snapshot.get(sid, 0) >= SNAPSHOT_INTERVAL:
                        try:
                            snapshot = _capture(device, stream, url, username, password, timeout)
                            if snapshot:
                                sr = api("POST", "/api/agent/nvr-stream-snapshot", json=_snapshot_payload(device["id"], stream, snapshot))
                                if sr.ok:
                                    last_snapshot[sid] = time.time()
                                else:
                                    print(f"[nvr] {stream.get('name')}: snapshot HTTP {sr.status_code}: {sr.text[:250]}", flush=True)
                        except Exception as exc:
                            print(f"[nvr] {stream.get('name')}: snapshot failed: {exc}", flush=True)
                    elapsed = time.monotonic() - started
                    if elapsed > timeout + 5:
                        print(f"[nvr] {stream.get('name')}: cycle took {elapsed:.1f}s", flush=True)
        except Exception as exc:
            print(f"[nvr] worker error: {exc}", flush=True)
        time.sleep(5)
