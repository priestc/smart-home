"""Vehicle presence watcher: log when a vehicle leaves a camera zone and returns.

Unlike CameraWatcher (smart_home/camera.py), which flags *motion* through a zone,
this reports whether a (static) vehicle is *present* in the zone -- the signal
you need to tell "the truck is parked" from "the truck is gone".

Two stages, so the expensive model is rarely called:

  1. A cheap, always-on change gate. Every ~1.5s we grab the snapshot and look
     at the zone's pixels (grayscale, mean-centered so uniform lighting shifts
     don't count). Frame-to-frame difference measures *motion* (is something
     changing right now); difference from a slowly-adapted baseline measures
     whether the settled scene actually *changed*. When nothing moves, the
     baseline drifts with the light and no model call ever happens -- a parked
     truck sitting still for hours costs nothing.

  2. Only when motion starts and then settles into a scene that differs from the
     baseline do we crop a region and ask the local vision model, through the
     service delegator's "vehicle-detector" task, what's actually there now. A
     truck leaving or arriving triggers exactly one such check.

Why a model at all, instead of just pixels: measured 2026-12-12, a truck that
re-parks a little off its old spot changes the zone's pixels as much as leaving
does (both ~0.24). Pixels can say *that* it changed, not *what* it is now. The
model is robust to re-parking and lighting, and even reads decals (useful later
for telling cars apart).

Safeguards:
  * A state flip (present<->absent) is confirmed by a second model read, so one
    misread never logs a phantom come/go.
  * A failed snapshot or model call is surfaced (never swallowed) and the check
    is skipped -- never mistaken for "absent", which would fake a departure.
  * A periodic re-sync (default every 30 min) calls the model once to correct
    any state the cheap gate missed, and establishes the baseline at startup.
  * Presence is persisted in vehicle_state, so a restart logs no spurious event.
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

# Hand-confirmed moments a vehicle actually left/returned, shipped with the
# package. Ground truth for scoring iterations of this detector -- see the file's
# _comment for the evaluation rule. Detection may be offline (backtracking
# through recordings) and lag the true moment by up to tolerance_s.
_TRUTH_FILE = Path(__file__).with_name("vehicle_detection_truth.json")


def load_ground_truth():
    """The ground-truth label set for evaluating detection, or {} if missing."""
    try:
        with open(_TRUTH_FILE) as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        # Surface it rather than silently returning nothing useful.
        print(f"[vehicles] could not read ground-truth {_TRUTH_FILE}: {e}")
        return {}

# --- Change-gate tuning (calibrated against the window/truck zone 2026-12-12:
# static frame-to-frame motion maxed at 0.037; a truck<->empty scene jump was
# ~0.24). All are mean-abs differences of the mean-centered zone, scaled 0..1.
TRIGGER_INTERVAL = 1.5     # seconds between cheap change checks (source is 1 fps)
MOTION_TRIGGER   = 0.06    # frame-to-frame diff that counts as activity starting
MOTION_QUIET     = 0.04    # below this, motion has stopped
SETTLE_SECONDS   = 4.0     # motion must stay stopped this long before we judge
SCENE_CHANGE     = 0.10    # settled scene must differ from baseline this much to
                           # bother the model (above noise ~0.04, below a real
                           # change ~0.24; catches both departures and re-parks)
ADAPT_RATE       = 0.02    # how fast the quiescent baseline follows the light
FALLBACK_SECONDS = 1800.0  # force a model re-sync at least this often (and once
                           # at startup, to establish the baseline)

DEFAULT_PAD = 1.2          # expand the zone bbox by this * its size per side for
                           # the model crop (so a re-parked vehicle stays in view)

# Watched by default when no vehicles.json exists: the truck zone of the window
# camera, with a scene hint that helps the model ignore this view's distractors.
DEFAULT_WATCH = [{
    "camera": "window",
    "zone": "truck",
    "label": "truck",
    "pad": DEFAULT_PAD,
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


# --- Cheap change gate ------------------------------------------------------

def _zone_mask(points: list, w: int, h: int):
    import cv2
    import numpy as np
    pts = np.array([[int(px * w), int(py * h)] for px, py in points], dtype=np.int32)
    mask = np.zeros((h, w), dtype=np.uint8)
    cv2.fillPoly(mask, [pts], 255)
    return mask


def _signature(gray, mask):
    """Mean-centered grayscale over the mask (float32). Centering inside the
    mask makes comparisons robust to uniform brightness drift."""
    import numpy as np
    vals = gray[mask > 0]
    if vals.size == 0:
        return gray.astype(np.float32)
    centered = gray.astype(np.float32) - float(vals.mean())
    centered[mask == 0] = 0.0
    return centered


def _masked_diff(a, b, mask) -> float:
    import numpy as np
    return float(np.abs(a - b)[mask > 0].mean()) / 255.0


def _fetch_gray(cam: dict):
    """Return (gray, jpeg_bytes, None) or (None, None, error). Never raises."""
    import cv2
    import numpy as np
    jpg, err = _camera.get_snapshot_jpeg(cam["url"], cam.get("snapshot_path", "/snapshot"))
    if err:
        return None, None, err
    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None, None, "could not decode camera frame"
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), jpg, None


# --- Vision-model check -----------------------------------------------------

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
    data["_duration_ms"] = body.get("duration_ms")
    return data, None


def _run_model(conn, camera: str, zone: str, pts: list, pad: float, hint: str,
               jpg: bytes, reason: str) -> tuple[dict | None, str | None]:
    """detect() plus a row in vehicle_model_runs (shown in the camera UI), so
    every model call the watcher makes is logged whether it succeeds or not."""
    res, err = detect(jpg, pts, pad, hint)
    ts = _now()
    if err:
        conn.execute(
            "INSERT INTO vehicle_model_runs (ts, camera, zone, reason, status, "
            "present, vehicle_type, model, duration_ms, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts, camera, zone, reason, "error", None, None, None, None, err),
        )
    else:
        conn.execute(
            "INSERT INTO vehicle_model_runs (ts, camera, zone, reason, status, "
            "present, vehicle_type, model, duration_ms, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts, camera, zone, reason, "ok", int(bool(res["vehicle_present"])),
             res.get("vehicle_type"), res.get("_model"), res.get("_duration_ms"),
             res.get("notes")),
        )
    conn.commit()
    return res, err


# --- State ------------------------------------------------------------------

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


def _check(conn, wv: dict, cam: dict, pts: list, jpg: bytes, st: dict,
           reason: str, log) -> None:
    """Run the vision model (stage 2) for one confirmed change and log any
    leave/return. Updates st['present'] and the DB."""
    camera, zone = cam["name"], wv["zone"]
    pad = wv.get("pad", DEFAULT_PAD)
    hint = wv.get("scene_hint", "")
    res, err = _run_model(conn, camera, zone, pts, pad, hint, jpg, reason)
    if err:
        log(f"[vehicle:{camera}/{zone}] model check failed ({reason}): {err}")
        return
    present = bool(res["vehicle_present"])
    vtype = res.get("vehicle_type")
    cur = st["present"]
    log(f"[vehicle:{camera}/{zone}] model check ({reason}): present={present} "
        f"type={vtype!r} state={'?' if cur is None else ('present' if cur else 'absent')} "
        f"model={res.get('_model')}")

    if cur is None:                       # establish baseline silently, no event
        st["present"] = present
        _set_state(conn, camera, zone, present, vtype)
        log(f"[vehicle:{camera}/{zone}] baseline established: "
            f"{'present' if present else 'absent'}")
        return

    if present == cur:                    # no change; refresh type/updated_at
        _set_state(conn, camera, zone, present, vtype)
        return

    # A flip: confirm with a second, fresh read before logging an event.
    _, jpg2, ferr = _fetch_gray(cam)
    res2, err2 = (_run_model(conn, camera, zone, pts, pad, hint, jpg2, reason + " (confirm)")
                  if ferr is None else (None, ferr))
    if err2 or res2 is None or bool(res2["vehicle_present"]) != present:
        log(f"[vehicle:{camera}/{zone}] flip to "
            f"{'present' if present else 'absent'} not confirmed by second read; "
            f"leaving state unchanged")
        return

    event = "returned" if present else "left"
    ts = _now()
    conn.execute(
        "INSERT INTO vehicle_events (ts, camera, zone, vehicle, event, "
        "vehicle_type, notes, screenshot) VALUES (?,?,?,?,?,?,?,?)",
        (ts, camera, zone, wv.get("label"), event, vtype, res.get("notes"), jpg2 or jpg),
    )
    st["present"] = present
    _set_state(conn, camera, zone, present, vtype)
    conn.commit()
    label = wv.get("label") or zone
    log(f"[{ts}] VEHICLE {event.upper()}: {label} ({camera}/{zone}) [{vtype}]")
    try:
        _push.send_notification(
            title=f"{label.capitalize()} {event}",
            body=f"The {label} {event} ({camera}/{zone})"
                 + (f" — {res.get('notes')}" if res.get("notes") else ""),
        )
    except Exception as e:                # a push failure must not stop the watcher
        log(f"[vehicle:{camera}/{zone}] push notification failed: {e}")


def watch(db_path: str, once: bool = False, log=print) -> None:
    """Watch each configured vehicle zone and log leave/return events.

    Stage 1 (cheap) runs every TRIGGER_INTERVAL; stage 2 (the vision model) runs
    only on a settled scene change or the periodic re-sync. With once=True, runs
    a single model check per zone and returns (a detector smoke test)."""
    cams = {c["name"]: c for c in _camera.load_config()}
    zones = []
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
        zones.append({"wv": wv, "cam": cam, "pts": pts, "mask": None,
                      "prev": None, "base": None, "active": False,
                      "quiet_since": None, "last_model": 0.0,
                      "present": None})

    if not zones:
        log("[vehicles] nothing to watch (no matching camera zones). Add a "
            "polygon zone in the camera UI and list it in vehicles.json.")
        return

    conn = open_db(db_path)
    for z in zones:
        z["present"] = _get_state(conn, z["cam"]["name"], z["wv"]["zone"])
    log(f"[vehicles] watching {len(zones)} zone(s), change-gated "
        f"(check every {TRIGGER_INTERVAL}s, model only on change / every "
        f"{int(FALLBACK_SECONDS)}s): "
        + ", ".join(f"{z['cam']['name']}/{z['wv']['zone']}" for z in zones))

    if once:
        for z in zones:
            gray, jpg, err = _fetch_gray(z["cam"])
            if err:
                log(f"[vehicle:{z['cam']['name']}/{z['wv']['zone']}] snapshot failed: {err}")
                continue
            _check(conn, z["wv"], z["cam"], z["pts"], jpg, z, "once", log)
        return

    while True:
        t0 = time.time()
        for z in zones:
            _tick(conn, z, log)
        time.sleep(max(0.0, TRIGGER_INTERVAL - (time.time() - t0)))


def _tick(conn, z: dict, log) -> None:
    """One cheap change check for one zone; fire the model only when warranted."""
    cam, wv, pts = z["cam"], z["wv"], z["pts"]
    name = f"{cam['name']}/{wv['zone']}"
    gray, jpg, err = _fetch_gray(cam)
    if err:
        log(f"[vehicle:{name}] snapshot failed: {err}")
        return

    h, w = gray.shape[:2]
    if z["mask"] is None:
        z["mask"] = _zone_mask(pts, w, h)
    sig = _signature(gray, z["mask"])
    if z["base"] is None:                 # first frame: seed baseline
        z["base"] = sig
        z["prev"] = sig
    motion = _masked_diff(sig, z["prev"], z["mask"])
    scene = _masked_diff(sig, z["base"], z["mask"])
    z["prev"] = sig
    now = time.time()

    reason = None
    if motion > MOTION_TRIGGER:
        if not z["active"]:
            log(f"[vehicle:{name}] activity (motion={motion:.3f})")
        z["active"] = True
        z["quiet_since"] = None
    elif z["active"]:
        if motion < MOTION_QUIET:
            if z["quiet_since"] is None:
                z["quiet_since"] = now
            elif now - z["quiet_since"] >= SETTLE_SECONDS:
                z["active"] = False
                z["quiet_since"] = None
                if scene > SCENE_CHANGE:
                    reason = f"scene changed (diff={scene:.3f})"
                else:
                    z["base"] = sig       # settled back to the same scene
                    log(f"[vehicle:{name}] activity settled, no net change")
        else:
            z["quiet_since"] = None
    elif scene < SCENE_CHANGE:            # quiescent: let baseline follow the light
        z["base"] = (1 - ADAPT_RATE) * z["base"] + ADAPT_RATE * sig

    if reason is None and now - z["last_model"] >= FALLBACK_SECONDS:
        reason = "periodic re-sync" if z["present"] is not None else "startup baseline"

    if reason:
        z["last_model"] = now
        _check(conn, wv, cam, pts, jpg, z, reason, log)
        z["base"] = sig                   # re-baseline to the scene just judged
