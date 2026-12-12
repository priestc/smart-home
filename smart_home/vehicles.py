"""Vehicle presence watcher: log when a vehicle leaves a camera zone and returns.

Unlike CameraWatcher (smart_home/camera.py), which flags *motion* through a zone
via background subtraction, this detects whether a (static) vehicle is *present*
in the zone -- the signal you need to tell "the truck is parked" from "the truck
is gone".

A tight pixel-reference match can't do that job. Measured on the first live
capture (2026-12-12): it caught the truck leaving cleanly, but could not confirm
the return, because the truck re-parked a little off its old spot and a fixed
zone of pixels no longer matched the reference; empty ground drifting under
moving shadows over the hour had the same effect. So each poll crops a generous
region around the zone and asks a local vision model -- through the service
delegator's "vehicle-detector" task -- "is a vehicle parked here?". The model is
robust to re-parking and lighting (and reads badges/decals, which later lets us
tell one car from another).

Design notes:
  * Polls are seconds-scale (a VLM call is ~5-7s warm) -- far slower than
    CameraWatcher. Leave/return events don't need sub-second timing.
  * A state change is confirmed over CONFIRM consecutive agreeing reads, so a
    single misread never logs a phantom come/go.
  * A failed snapshot or a failed model call is surfaced (never swallowed) and
    the poll is skipped -- crucially it is NOT treated as "absent", which would
    fake a departure.
  * State is persisted in vehicle_state, so restarting the service doesn't log a
    spurious transition.
"""
from __future__ import annotations

import base64
import datetime
import json
import time
from pathlib import Path

from smart_home import camera as _camera
from smart_home import delegated
from smart_home import push as _push
from smart_home.db import open_db

_CONFIG_DIR = Path.home() / ".config" / "smart-home"
_VEHICLES_FILE = _CONFIG_DIR / "vehicles.json"

# Reads needed to confirm a state change (or the initial baseline).
CONFIRM = 2
DEFAULT_INTERVAL = 20  # seconds between polls
DEFAULT_PAD = 1.2      # expand the zone bbox by this * its size on each side

# Watched by default when no vehicles.json exists: the truck zone of the window
# camera, with a scene hint that helps the model ignore this view's distractors.
DEFAULT_WATCH = [{
    "camera": "window",
    "zone": "truck",
    "label": "truck",
    "pad": DEFAULT_PAD,
    "interval": DEFAULT_INTERVAL,
    "scene_hint": "The setting is a desert dirt/gravel lot beside a stone wall "
                  "with an arch.",
}]

_PROMPT = (
    "This image is a cropped view of an outdoor area where a vehicle may be "
    "parked. {hint}Is there a parked motor vehicle (pickup truck, car, SUV, or "
    "van) visible in this crop? Ignore walls, plants, rocks, shadows, and any "
    "distant buildings or vehicles far in the background. Answer in JSON."
)

_SCHEMA = {
    "type": "object",
    "properties": {
        "vehicle_present": {"type": "boolean"},
        "vehicle_type": {"type": "string"},
        "notes": {"type": "string"},
    },
    "required": ["vehicle_present", "vehicle_type", "notes"],
}


def load_config() -> list[dict]:
    """Which (camera, zone) pairs to watch for a vehicle. Geometry lives in
    cameras.json; this only names the zones and per-zone detection settings."""
    if _VEHICLES_FILE.exists():
        try:
            with open(_VEHICLES_FILE) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, ValueError):
            pass
    return [dict(w) for w in DEFAULT_WATCH]


def _zone_points(cam: dict, zone_name: str) -> list | None:
    for z in cam.get("zones", []):
        if z.get("name") == zone_name:
            pts = z.get("points")
            if pts and len(pts) >= 3:
                return pts
    return None


def _region_bbox(points: list, w: int, h: int, pad: float) -> tuple[int, int, int, int]:
    """Pixel bbox of the zone polygon, expanded by `pad` * its size on each
    side (clamped to the frame): a generous region so a vehicle that re-parks a
    bit off its spot is still fully inside the crop."""
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    bw, bh = x1 - x0, y1 - y0
    X0 = max(0.0, x0 - pad * bw)
    X1 = min(1.0, x1 + pad * bw)
    Y0 = max(0.0, y0 - pad * bh)
    Y1 = min(1.0, y1 + pad * bh)
    return int(X0 * w), int(Y0 * h), int(X1 * w), int(Y1 * h)


def detect(frame_bytes: bytes, points: list, pad: float, scene_hint: str = "",
           timeout: float = 120.0) -> tuple[dict | None, str | None]:
    """Ask the vision model whether a vehicle is parked in the zone's region.

    Returns (result, None) where result has vehicle_present / vehicle_type /
    notes (and _model), or (None, error_message) on any failure. Never raises:
    a detection failure must not be mistaken for 'no vehicle'.
    """
    import cv2
    import numpy as np
    import httpx

    img = cv2.imdecode(np.frombuffer(frame_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None, "could not decode camera frame"
    h, w = img.shape[:2]
    x0, y0, x1, y1 = _region_bbox(points, w, h, pad)
    crop = img[y0:y1, x0:x1]
    if crop.size == 0:
        return None, "empty crop region (check the zone geometry)"
    ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        return None, "could not encode the cropped region"

    prompt = _PROMPT.format(hint=(scene_hint.strip() + " ") if scene_hint else "")
    try:
        resp = httpx.post(
            f"{delegated.SERVICE_DELEGATOR_URL}/api/ask",
            json={
                "task": "vehicle-detector",
                "project": "smart-home",
                "prompt": prompt,
                "images": [base64.standard_b64encode(buf.tobytes()).decode("ascii")],
                "json_schema": _SCHEMA,
            },
            timeout=timeout,
        )
    except httpx.HTTPError as e:
        return None, (f"could not reach the service delegator at "
                      f"{delegated.SERVICE_DELEGATOR_URL}: {e}")
    try:
        body = resp.json()
    except ValueError:
        return None, f"delegator returned HTTP {resp.status_code}: {resp.text[:200]}"
    if resp.status_code != 200:
        notes = "; ".join(body.get("notes") or [])
        return None, ((body.get("error") or f"delegator returned HTTP {resp.status_code}")
                      + (f" ({notes})" if notes else ""))
    text = body.get("text") or ""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None, f"unparseable model response from {body.get('model')}: {text[:200]}"
    if "vehicle_present" not in data:
        return None, f"model response missing vehicle_present: {text[:200]}"
    data["_model"] = body.get("model")
    return data, None


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _get_state(conn, camera: str, zone: str) -> bool | None:
    row = conn.execute(
        "SELECT present FROM vehicle_state WHERE camera=? AND zone=?", (camera, zone)
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return bool(row[0])


def _set_state(conn, camera: str, zone: str, present: bool, vtype: str | None) -> None:
    conn.execute(
        "INSERT INTO vehicle_state (camera, zone, present, vehicle_type, updated_at) "
        "VALUES (?,?,?,?,?) ON CONFLICT(camera, zone) DO UPDATE SET "
        "present=excluded.present, vehicle_type=excluded.vehicle_type, "
        "updated_at=excluded.updated_at",
        (camera, zone, int(present), vtype, _now()),
    )
    conn.commit()


def _handle(conn, wv: dict, camera: str, zone: str, present: bool, res: dict,
            frame: bytes, pend: dict, log) -> None:
    """Advance the per-zone state machine for one reading."""
    key = (camera, zone)
    vtype = res.get("vehicle_type")
    cur = _get_state(conn, camera, zone)
    log(f"[vehicle:{camera}/{zone}] present={present} type={vtype!r} "
        f"state={'?' if cur is None else ('present' if cur else 'absent')} "
        f"model={res.get('_model')}")

    # Count how many agreeing reads in a row we've seen (a run of the same
    # value). A state flip, or the initial baseline, needs CONFIRM of them.
    pend_present, count = pend.get(key, (present, 0))
    count = count + 1 if pend_present == present else 1
    pend[key] = (present, count)

    if cur is None:
        # Establish the baseline silently -- no event for the first state.
        if count >= CONFIRM:
            _set_state(conn, camera, zone, present, vtype)
            pend[key] = (present, 0)
            log(f"[vehicle:{camera}/{zone}] baseline established: "
                f"{'present' if present else 'absent'}")
        return

    if present == cur:
        pend[key] = (present, 0)  # reading agrees with state; reset candidate
        return

    if count >= CONFIRM:
        event = "returned" if present else "left"
        ts = _now()
        conn.execute(
            "INSERT INTO vehicle_events (ts, camera, zone, vehicle, event, "
            "vehicle_type, notes, screenshot) VALUES (?,?,?,?,?,?,?,?)",
            (ts, camera, zone, wv.get("label"), event, vtype, res.get("notes"), frame),
        )
        _set_state(conn, camera, zone, present, vtype)
        pend[key] = (present, 0)
        label = wv.get("label") or zone
        log(f"[{ts}] VEHICLE {event.upper()}: {label} ({camera}/{zone}) [{vtype}]")
        try:
            verb = "returned" if present else "left"
            _push.send_notification(
                title=f"{label.capitalize()} {verb}",
                body=f"The {label} {verb} ({camera}/{zone})"
                     + (f" — {res.get('notes')}" if res.get("notes") else ""),
            )
        except Exception as e:  # a push failure must not stop the watcher
            log(f"[vehicle:{camera}/{zone}] push notification failed: {e}")


def watch(db_path: str, once: bool = False, log=print) -> None:
    """Poll each configured vehicle zone and log leave/return events.

    With once=True, runs a single pass over every zone and returns (useful for
    testing the detector without starting the long-running loop)."""
    cams = {c["name"]: c for c in _camera.load_config()}
    resolved = []
    for wv in load_config():
        cam = cams.get(wv.get("camera"))
        if not cam:
            log(f"[vehicles] no camera named {wv.get('camera')!r} in cameras.json; skipping")
            continue
        pts = _zone_points(cam, wv.get("zone"))
        if not pts:
            log(f"[vehicles] camera {wv.get('camera')!r} has no polygon zone "
                f"{wv.get('zone')!r}; skipping")
            continue
        resolved.append((wv, cam, pts))

    if not resolved:
        log("[vehicles] nothing to watch (no matching camera zones). "
            "Add a polygon zone in the camera UI and list it in vehicles.json.")
        return

    conn = open_db(db_path)
    interval = min((wv.get("interval", DEFAULT_INTERVAL) for wv, _, _ in resolved),
                   default=DEFAULT_INTERVAL)
    log(f"[vehicles] watching {len(resolved)} zone(s); poll every {interval}s: "
        + ", ".join(f"{c['name']}/{wv['zone']}" for wv, c, _ in resolved))

    pend: dict = {}
    while True:
        t0 = time.time()
        for wv, cam, pts in resolved:
            camera, zone = cam["name"], wv["zone"]
            frame, err = _camera.get_snapshot_jpeg(cam["url"], cam.get("snapshot_path", "/snapshot"))
            if err:
                log(f"[vehicle:{camera}/{zone}] snapshot failed: {err}")
                continue
            res, derr = detect(frame, pts, wv.get("pad", DEFAULT_PAD), wv.get("scene_hint", ""))
            if derr:
                log(f"[vehicle:{camera}/{zone}] detection failed: {derr}")
                continue
            _handle(conn, wv, camera, zone, bool(res["vehicle_present"]), res, frame, pend, log)
        if once:
            return
        time.sleep(max(0.0, interval - (time.time() - t0)))
