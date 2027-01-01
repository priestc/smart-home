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
from collections import deque
import re
import shutil
import subprocess
import tempfile
import threading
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

DEFAULT_PAD = 0.25         # expand the zone bbox by this * its size per side for
                           # the model crop. Deliberately tight: a wide crop let a
                           # truck *driving away up the road* sit inside the frame
                           # and read as still-parked, so a departure was missed.
                           # Measured 2026-12-12: at a departure the model said
                           # present at pad 1.2 but (correctly) empty at 0.25, while
                           # a re-parked truck still read present at 0.25.

# --- Event-clip preservation ------------------------------------------------
# Each detected leave/return is kept as a permanent clip (test data for tuning
# the detector) spanning CLIP_BUFFER_S before and after the event, cut from the
# raw recordings into a sibling dir the 7-day pruner never touches.
REC_BASE = Path.home() / "camera-recordings"
ALIGN_RETRY = 300                # s: retry a failed camera-alignment check
CLIP_SWEEP_INTERVAL = 300.0 # re-scan for events whose clip can now be cut
# Per-event-type clip window = (seconds before the event, seconds after). Interim
# fixed ~30s windows until the detector can mark the exact frame-entry/exit:
#   left (departure): start 3s before the truck pulls out, run forward ~30s;
#   returned (arrival): end 3s after it parks, reaching ~27s back to catch the
#     approach (ideally the moment it first enters frame).
# Anything else falls back to a symmetric buffer.
CLIP_BUFFER_S = 120.0
CLIP_WINDOWS = {
    "left":       (3.0, 27.0),
    "false_left": (3.0, 27.0),   # a 'left' later found erroneous (see _retract_false_left)
    "returned":   (27.0, 3.0),
}
# A bike is slower: from the garage to past the mailbox, and back.
BIKE_CLIP_WINDOWS = {"left": (10.0, 75.0), "returned": (45.0, 30.0)}

# --- Cross-checks against the driveway (driveway_alert.py's episodes) ---------
# The truck can only really leave or come back by driving through the driveway's
# alert zone, which driveway_alert records as an episode in driveway_alerts.
OVERNIGHT_RECHECK_S = 1200.0  # an overnight change is only logged once two daylight
                              # checks at least this far apart both see it (the
                              # dawn model misread a parked truck as gone on
                              # 2026-12-16 06:13; the next check read it fine)
PASSAGE_WAIT_S = 60.0         # how long to wait for the driveway thread to record
                              # an arrival's episode before concluding there was none


def _clip_window(event: str) -> tuple[float, float]:
    return CLIP_WINDOWS.get(event, (CLIP_BUFFER_S, CLIP_BUFFER_S))

# Watched by default when no vehicles.json exists: the truck zone of the window
# camera, with a scene hint that helps the model ignore this view's distractors.
DEFAULT_WATCH = [{
    "camera": "window",
    "zone": "truck",
    "label": "truck",
    "pad": DEFAULT_PAD,
    # Optional: the name of another polygon zone (drawn in the camera UI, stored in
    # cameras.json) to shape the model crop to. Everything outside that polygon is
    # blacked out before the model sees it, so a neighbor's car parked or driving
    # just outside your driveway can't read as a vehicle in your spot. None -> use
    # the rectangular pad-expanded bbox of `zone`.
    "mask_zone": None,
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


_DELIVERY_LOCATIONS_FILE = _CONFIG_DIR / "delivery_locations.json"


def load_delivery_locations() -> list[dict]:
    """In-frame spots where delivery trucks park, each mapped to the real address
    they're delivering to -- so a future detector can attribute a dwelling delivery
    truck to the right house ("a FedEx parked at this spot => delivering to 4875 …").

    Each entry: {address, relation, camera, bbox:[x0,y0,x1,y1] normalized, center,
    observed_carriers, notes}. Kept in LOCAL config only (never the repo): the repo
    is public and these are neighbors' addresses. Returns [] if the file is absent.
    """
    try:
        with open(_DELIVERY_LOCATIONS_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    locs = data.get("locations") if isinstance(data, dict) else data
    return locs if isinstance(locs, list) else []


def _zone_points(cam: dict, zone_name: str) -> list | None:
    for z in cam.get("zones", []):
        if z.get("name") == zone_name:
            pts = z.get("points")
            if pts and len(pts) >= 3:
                return pts
    return None


def pii_points(cam: dict) -> list | None:
    """Points of the camera's privacy zone -- the area holding personally
    identifiable detail (neighbours' houses, plates, faces) that must be blurred
    before any frame goes public. Matches a zone named 'personally identifiable'
    (trailing punctuation ignored), 'pii', or 'private'. None if there is none."""
    for z in cam.get("zones", []):
        name = (z.get("name") or "").strip().lower().rstrip(".")
        if name in ("personally identifiable", "pii", "private"):
            pts = z.get("points")
            if pts and len(pts) >= 3:
                return pts
    return None


def scrub_pii_image(img, cam: dict, kernel: int = 0):
    """Return a copy of a BGR frame with the camera's privacy zone heavily blurred.
    Call this on ANY frame that may become public-facing (an export, a shared clip
    frame, a published image). No-op (returns the input) if the camera has no
    privacy zone. Internal review imagery is left untouched -- blur only at the
    public boundary, since the privacy zone is also where delivery trucks appear."""
    import cv2
    pts = pii_points(cam)
    if not pts:
        return img
    h, w = img.shape[:2]
    k = kernel or ((max(w, h) // 18) | 1)        # ~5% of the frame, forced odd
    blurred = cv2.GaussianBlur(img, (k, k), 0)
    mask = _zone_mask(pts, w, h)
    out = img.copy()
    out[mask > 0] = blurred[mask > 0]
    return out


def scrub_pii_file(in_path: str, out_path: str, cam: dict) -> bool:
    """Blur the privacy zone of an image file into out_path. Returns True if a zone
    was blurred, False if the camera has no privacy zone (file copied unchanged)."""
    import cv2
    img = cv2.imread(in_path)
    if img is None:
        raise ValueError(f"could not read image {in_path}")
    if pii_points(cam) is None:
        cv2.imwrite(out_path, img)
        return False
    cv2.imwrite(out_path, scrub_pii_image(img, cam))
    return True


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
           timeout: float = 120.0, mask_points: list | None = None
           ) -> tuple[dict | None, str | None]:
    """Ask the vision model whether a vehicle is parked in the zone's region.

    Returns (result, None) where result has vehicle_present / vehicle_type /
    notes (and _model), or (None, error_message) on any failure. Never raises:
    a detection failure must not be mistaken for 'no vehicle'.

    `mask_points` (optional, normalized full-frame polygon): when given, the crop
    is shaped to that polygon -- it is cut to the polygon's bbox and everything
    *outside* the polygon is blacked out -- so the model sees only the region you
    drew (e.g. your driveway and the road you use) and a neighbor's car parked or
    passing just outside it can't be mistaken for a vehicle in your spot. When
    None, the rectangular pad-expanded bbox of `points` is used (the default).
    """
    import cv2
    import numpy as np
    import httpx

    img = cv2.imdecode(np.frombuffer(frame_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None, "could not decode camera frame"
    h, w = img.shape[:2]
    if mask_points:
        x0, y0, x1, y1 = _region_bbox(mask_points, w, h, 0.05)
        crop = img[y0:y1, x0:x1]
        if crop.size == 0:
            return None, "empty crop region (check the mask geometry)"
        poly = np.array([[int(px * w - x0), int(py * h - y0)] for px, py in mask_points],
                        dtype=np.int32)
        keep = np.zeros(crop.shape[:2], dtype=np.uint8)
        cv2.fillPoly(keep, [poly], 255)
        crop = crop.copy()
        crop[keep == 0] = 0          # hide everything outside the ROI polygon
    else:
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
               jpg: bytes, reason: str, mask_points: list | None = None
               ) -> tuple[dict | None, str | None]:
    """detect() plus a row in vehicle_model_runs (shown in the camera UI), so
    every model call the watcher makes is logged whether it succeeds or not."""
    res, err = detect(jpg, pts, pad, hint, mask_points=mask_points)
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


def _now_from(epoch: float, offset_s: float = 0.0) -> str:
    return datetime.datetime.fromtimestamp(epoch + offset_s).strftime("%Y-%m-%d %H:%M:%S")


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


def _driveway_passages(conn, camera: str, since: str, directions: tuple) -> list:
    """Driveway episodes (driveway_alerts rows) on this camera that started at or
    after `since`, with one of `directions`. Each is a vehicle that drove through
    the alert zone -- the only way the truck really leaves or comes back."""
    q = ",".join("?" * len(directions))
    return conn.execute(
        f"SELECT ts, direction, status FROM driveway_alerts WHERE camera=? AND ts >= ? "
        f"AND direction IN ({q}) ORDER BY ts", (camera, since, *directions)).fetchall()


def _last_left(conn, camera: str, zone: str):
    """The newest 'left' event for this zone, if the newest left/returned is one."""
    row = conn.execute(
        "SELECT id, ts, COALESCE(corrected_ts, ts) AS t, event FROM vehicle_events "
        "WHERE camera=? AND zone=? AND event IN ('left','returned') "
        "ORDER BY COALESCE(corrected_ts, ts) DESC LIMIT 1", (camera, zone)).fetchone()
    return row if row is not None and row["event"] == "left" else None


def _retract_false_left(conn, wv: dict, camera: str, zone: str, left, st: dict,
                        vtype: str | None, why: str, log) -> None:
    """The vehicle reads as parked again without having driven back in, so the
    'left' that said it was gone was wrong. Re-label that event 'false_left'
    (kept, with its clip, as a negative test fixture; every left/returned reader
    ignores it), restore 'present', and tell the user."""
    note = f"FALSE: retracted {_now()} -- {why}"
    conn.execute("UPDATE vehicle_events SET event='false_left', "
                 "notes = ? || COALESCE(' | ' || notes, '') WHERE id=?", (note, left["id"]))
    st["present"] = True
    st["night_change"] = False
    st.pop("overnight_pending", None)
    _set_state(conn, camera, zone, True, vtype)
    conn.commit()
    label = wv.get("label") or zone
    log(f"[vehicle:{camera}/{zone}] RETRACTED false 'left' #{left['id']} at {left['t']}: {why}")
    try:
        _push.send_notification(
            title=f"{label.capitalize()} never left",
            body=f"The {label} 'left' at {left['t'][11:16]} was a false alarm: it is "
                 f"still parked and nothing drove back in.")
    except Exception as e:                # a push failure must not stop the watcher
        log(f"[vehicle:{camera}/{zone}] push notification failed: {e}")


def _check(conn, wv: dict, cam: dict, pts: list, jpg: bytes, st: dict,
           reason: str, log) -> None:
    """Run the vision model (stage 2) for one confirmed change and log any
    leave/return. Updates st['present'] and the DB."""
    camera, zone = cam["name"], wv["zone"]
    pad = wv.get("pad", DEFAULT_PAD)
    hint = wv.get("scene_hint", "")
    mask_points = wv.get("mask_points")      # inline polygon takes precedence
    mz = wv.get("mask_zone")
    if mask_points is None and mz:
        mask_points = _zone_points(cam, mz)
        if mask_points is None:
            log(f"[vehicle:{camera}/{zone}] mask_zone {mz!r} not a polygon zone "
                f"in cameras.json; falling back to the detection zone polygon")
    if mask_points is None:
        mask_points = pts    # default: shape the model crop to the detection zone
                             # polygon itself (everything outside blacked out), so
                             # the model sees only where the vehicle actually parks
    res, err = _run_model(conn, camera, zone, pts, pad, hint, jpg, reason, mask_points)
    if err:
        log(f"[vehicle:{camera}/{zone}] model check failed ({reason}): {err}")
        return
    present = bool(res["vehicle_present"])
    vtype = res.get("vehicle_type")
    cur = st["present"]
    night = _frame_is_night(cam, jpg)
    log(f"[vehicle:{camera}/{zone}] model check ({reason}): present={present} "
        f"type={vtype!r} state={'?' if cur is None else ('present' if cur else 'absent')} "
        f"model={res.get('_model')}{' [night]' if night else ''}")

    # At night the model can't see a parked truck (it said 'no vehicle' at every
    # night re-sync on 2026-12-13), and headlights/brake lights change the zone's
    # pixels enough to pass the pixel veto -- together they faked a 'left' at
    # 19:38. So in the dark the model never establishes or flips state. A real
    # change seen at night is remembered and settled by the first daylight check.
    if night and (cur is None or present != cur):
        if cur is not None and (st.get("cur_scene") or 0) > SCENE_CHANGE:
            if not st.get("night_change"):
                st["night_change_at"] = st.get("cur_now") or time.time()
            st["night_change"] = True
        log(f"[vehicle:{camera}/{zone}] night: not trusting the model's "
            f"{'present' if present else 'absent'} in the dark"
            + ("; will re-check in daylight" if st.get("night_change") else ""))
        return

    if cur is None:                       # establish baseline silently, no event
        st["present"] = present
        _set_state(conn, camera, zone, present, vtype)
        log(f"[vehicle:{camera}/{zone}] baseline established: "
            f"{'present' if present else 'absent'}")
        return

    if present == cur:                    # no change; refresh type/updated_at
        if not night:
            if st.get("night_change") or st.get("overnight_pending"):
                log(f"[vehicle:{camera}/{zone}] daylight check agrees nothing changed "
                    f"overnight; still {'present' if cur else 'absent'}")
            st["night_change"] = False    # daylight agrees nothing changed overnight
            st.pop("overnight_pending", None)
        _set_state(conn, camera, zone, present, vtype)
        return

    # Reads as parked again: it can only really be back if it drove in through the
    # driveway. If nothing came in since it 'left', that 'left' was a misread --
    # retract it (2026-12-16: a dawn misread logged a false 'left' at 06:13, and
    # then the pixel veto below blocked every correct 'present' read all day).
    if present and not cur:
        left = _last_left(conn, camera, zone)
        if left is not None:
            ins = ("inbound", "unknown")
            passages = _driveway_passages(conn, camera, left["t"], ins)
            if not passages and (st.get("cur_scene") or 0) > SCENE_CHANGE:
                # The zone really changed, like an arrival: give the driveway thread
                # time to record the episode (it is written after its own model call).
                deadline = time.time() + PASSAGE_WAIT_S
                while not passages and time.time() < deadline:
                    time.sleep(5)
                    passages = _driveway_passages(conn, camera, left["t"], ins)
            if not passages:
                _, jpg2, ferr = _fetch_gray(cam)
                res2, err2 = (_run_model(conn, camera, zone, pts, pad, hint, jpg2,
                                         reason + " (confirm parked)", mask_points)
                              if ferr is None else (None, ferr))
                if err2 or res2 is None or not res2["vehicle_present"]:
                    log(f"[vehicle:{camera}/{zone}] reads present with no driveway arrival "
                        f"since 'left' #{left['id']}, but the second read "
                        f"{'failed: ' + str(err2) if err2 else 'disagrees'}; leaving state absent")
                    return
                _retract_false_left(
                    conn, wv, camera, zone, left, st, vtype,
                    f"it reads parked again ({reason}, confirmed by a second read) and "
                    f"nothing drove in through the driveway since {left['t']}", log)
                return

    # First daylight check after a change seen at night: the pixel baseline has
    # adapted to the new scene by now, so the veto below would wrongly block it.
    overnight = bool(st.get("night_change"))
    if overnight:
        # Dawn/low-sun frames still fool the model, so an overnight change needs two
        # daylight checks at least OVERNIGHT_RECHECK_S apart that both see it.
        now = time.time()
        pend = st.get("overnight_pending")
        if pend is None or pend["present"] != present:
            st["overnight_pending"] = {"present": present, "at": now}
            st["last_model"] = now - (FALLBACK_SECONDS - OVERNIGHT_RECHECK_S)
            log(f"[vehicle:{camera}/{zone}] daylight check says "
                f"{'present' if present else 'absent'} after a change seen at night; "
                f"re-checking in {int(OVERNIGHT_RECHECK_S // 60)} min before trusting it")
            return
        if now - pend["at"] < OVERNIGHT_RECHECK_S:
            return                        # wait for the scheduled re-check
        if not present:
            since = _now_from(st.get("night_change_at") or pend["at"], -600)
            if not _driveway_passages(conn, camera, since, ("outbound", "unknown")):
                st["night_change"] = False
                st.pop("overnight_pending", None)
                log(f"[vehicle:{camera}/{zone}] model keeps saying absent, but nothing "
                    f"drove out through the driveway since {since}; not logging a "
                    f"departure (treating it as a misread)")
                return

    # A flip (present<->absent). Require pixel corroboration before trusting it:
    # the zone must look materially different from its settled baseline. A truck
    # physically leaving or arriving always moves the zone by ~0.2; a truck sitting
    # still reads ~0.05. This vetoes a lone vision-model misread flipping the state
    # -- e.g. the 2026-12-12 14:54 false "left", where a periodic re-sync's model
    # call hallucinated "empty" on a plainly-parked truck while the pixels were
    # unchanged (0.05). The cheap, reliable pixel signal is the source of truth for
    # *whether anything changed*; the model only labels a change that really happened.
    cur_scene = st.get("cur_scene")
    if cur_scene is not None and cur_scene <= SCENE_CHANGE and not overnight:
        log(f"[vehicle:{camera}/{zone}] model says "
            f"{'present' if present else 'absent'} (flip from "
            f"{'present' if cur else 'absent'}) but the zone pixels are unchanged "
            f"(scene={cur_scene:.3f} ≤ {SCENE_CHANGE}); ignoring as a likely misread")
        return

    # Confirm with a second, fresh read before logging an event.
    _, jpg2, ferr = _fetch_gray(cam)
    res2, err2 = (_run_model(conn, camera, zone, pts, pad, hint, jpg2,
                             reason + " (confirm)", mask_points)
                  if ferr is None else (None, ferr))
    if err2 or res2 is None or bool(res2["vehicle_present"]) != present:
        log(f"[vehicle:{camera}/{zone}] flip to "
            f"{'present' if present else 'absent'} not confirmed by second read; "
            f"leaving state unchanged")
        return

    event = "returned" if present else "left"
    notes = res.get("notes")
    if overnight:
        # Happened in the dark; the true time isn't known. Log it now, flagged
        # inaccurate so it's never used as a timing test fixture.
        st["night_change"] = False
        st.pop("overnight_pending", None)
        ev_now = time.time()
        notes = "Changed overnight; time is when daylight confirmed it. " + (notes or "")
    else:
        # The model confirms seconds late; back-time the event to when the spot
        # actually changed, so the logged ts marks the real departure/arrival moment.
        ev_now = _backtrack_event_time(list(st.get("scene_log") or []),
                                       st.get("cur_scene"), st.get("cur_now") or time.time())
        if not present:
            # A real departure drives out through the driveway right after the spot
            # empties. Wait for the driveway thread to record that episode; without
            # one, the "empty" spot is a misread (shadow, glare, someone in front).
            since = _now_from(ev_now, -60)
            outs = ("outbound", "unknown")
            deadline = time.time() + PASSAGE_WAIT_S
            passages = _driveway_passages(conn, camera, since, outs)
            while not passages and time.time() < deadline:
                time.sleep(5)
                passages = _driveway_passages(conn, camera, since, outs)
            if not passages:
                log(f"[vehicle:{camera}/{zone}] model says the spot is empty, but nothing "
                    f"drove out through the driveway since {since}; not logging a "
                    f"departure (treating it as a misread)")
                return
    ts = datetime.datetime.fromtimestamp(ev_now).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO vehicle_events (ts, camera, zone, vehicle, event, "
        "vehicle_type, notes, screenshot, inaccurate) VALUES (?,?,?,?,?,?,?,?,?)",
        (ts, camera, zone, wv.get("label"), event, vtype, notes, jpg2 or jpg, int(overnight)),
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


def _frame_is_night(cam: dict, jpg: bytes) -> bool:
    """Is this frame from the dark (by the camera's sky zone)? False if the frame
    can't be decoded, so a bad frame never suspends detection."""
    import cv2
    import numpy as np
    from smart_home.driveway_alert import is_night
    gray = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_GRAYSCALE)
    return gray is not None and is_night(cam, gray)


def _segment_start(path: Path, camera: str) -> datetime.datetime | None:
    """Parse a recording segment's start time from its name (strftime-encoded by
    the adapter: e.g. window-20261212-091244.mp4 -> that wall-clock time)."""
    m = re.match(rf"{re.escape(camera)}-(\d{{8}}-\d{{6}})\.mp4$", path.name)
    if not m:
        return None
    try:
        return datetime.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def _ffprobe_duration(path: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nk=1:nw=1", str(path)],
            capture_output=True, text=True, timeout=30)
        return float(out.stdout.strip())
    except (subprocess.SubprocessError, ValueError):
        return None


def _cut_event_clip(camera: str, start: datetime.datetime, end: datetime.datetime,
                    out_path: Path, log) -> str | None:
    """Cut wall-clock [start, end] from the camera's recording segments into
    out_path (re-encoded H.264). Returns None on success or an error string.

    Robust to recording gaps: each overlapping segment is cut by its own accurate
    offset and the pieces are concatenated, so a gap simply drops out rather than
    skewing the timing of everything after it."""
    rec_dir = REC_BASE / camera
    segs = []
    for p in sorted(rec_dir.glob(f"{camera}-*.mp4")):
        s = _segment_start(p, camera)
        # Segments are ~5 min: don't probe a week of files that can't overlap.
        if s is None or s >= end or s < start - datetime.timedelta(hours=1):
            continue
        d = _ffprobe_duration(p)
        if d is None:
            continue
        segs.append((s, s + datetime.timedelta(seconds=d), p))
    overlapping = [(s, e, p) for (s, e, p) in segs if e > start and s < end]
    if not overlapping:
        return (f"no recording segments cover {start:%Y-%m-%d %H:%M:%S}–{end:%H:%M:%S} "
                f"in {rec_dir} (already pruned, or not recorded)")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        pieces = []
        for i, (s, e, p) in enumerate(overlapping):
            ss = max(0.0, (start - s).total_seconds())
            to = min((e - s).total_seconds(), (end - s).total_seconds())
            if to - ss <= 0:
                continue
            piece = Path(td) / f"p{i}.mp4"
            r = subprocess.run(
                ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                 "-i", str(p), "-ss", f"{ss:.3f}", "-t", f"{to - ss:.3f}",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                 "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart", str(piece)],
                capture_output=True, text=True)
            if r.returncode != 0 or not piece.exists():
                return f"ffmpeg cut failed on {p.name}: {r.stderr.strip()[:200]}"
            pieces.append(piece)
        if not pieces:
            return "overlapping segments yielded no usable footage"
        if len(pieces) == 1:
            shutil.move(str(pieces[0]), str(out_path))
            return None
        listf = Path(td) / "list.txt"
        listf.write_text("".join(f"file '{p}'\n" for p in pieces))
        r = subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
             "-f", "concat", "-safe", "0", "-i", str(listf),
             "-c", "copy", "-movflags", "+faststart", str(out_path)],
            capture_output=True, text=True)
        if r.returncode != 0 or not out_path.exists():
            return f"ffmpeg concat failed: {r.stderr.strip()[:200]}"
    return None


def save_pending_event_clips(conn, log=print) -> int:
    """Cut and store the permanent ±CLIP_BUFFER_S clip for every vehicle event
    that lacks one and whose trailing buffer has fully elapsed. Returns the count
    saved. Errors are logged (never swallowed) and leave clip_path NULL so the
    event is retried on the next sweep."""
    from smart_home.bike_watch import BY_HAND_NOTE
    rows = conn.execute(
        "SELECT id, ts, camera, zone, event, vehicle FROM vehicle_events "
        "WHERE clip_path IS NULL AND COALESCE(notes, '') != ? ORDER BY ts",
        (BY_HAND_NOTE,)          # its time is when the button was pressed: nothing to see
    ).fetchall()
    saved = 0
    now = datetime.datetime.now()
    for r in rows:
        try:
            ev_dt = datetime.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            log(f"[vehicles] event {r['id']} has unparseable ts {r['ts']!r}; no clip")
            continue
        pre, post = ((BIKE_CLIP_WINDOWS.get(r["event"]) if r["vehicle"] == "bike" else None)
                     or _clip_window(r["event"]))
        end = ev_dt + datetime.timedelta(seconds=post)
        if (now - end).total_seconds() < 15:
            continue  # trailing buffer not fully recorded/flushed yet
        start = ev_dt - datetime.timedelta(seconds=pre)
        out_path = REC_BASE / f"{r['camera']}-events" / (
            f"{r['camera']}-{r['zone']}-{r['event']}-{ev_dt:%Y%m%d-%H%M%S}.mp4")
        err = _cut_event_clip(r["camera"], start, end, out_path, log)
        if err:
            log(f"[vehicles] clip for event {r['id']} "
                f"({r['camera']}/{r['zone']} {r['event']} @ {r['ts']}): {err}")
            continue
        conn.execute("UPDATE vehicle_events SET clip_path=? WHERE id=?",
                     (str(out_path), r["id"]))
        conn.commit()
        saved += 1
        log(f"[vehicles] saved event clip {out_path} "
            f"(-{pre:.0f}s/+{post:.0f}s around {r['ts']})")
    return saved


def _delivery_clips(db_path: str, log) -> None:
    """Thread: save the delivery log's clips (deliveries.py). Cutting takes a while,
    so it's kept off the truck watcher's loop."""
    from smart_home import deliveries as _del
    conn = open_db(db_path)
    while True:
        try:
            _del.save_pending_clips(conn, log)
        except Exception as e:            # keep going; surface it
            conn.rollback()
            log(f"[deliveries] clip sweep failed: {type(e).__name__}: {e}")
        time.sleep(60)


def watch(db_path: str, once: bool = False, log=print) -> None:
    """Watch each configured vehicle zone and log leave/return events.

    Stage 1 (cheap) runs every TRIGGER_INTERVAL; stage 2 (the vision model) runs
    only on a settled scene change or the periodic re-sync. With once=True, runs
    a single model check per zone and returns (a detector smoke test)."""
    from smart_home import zone_align as _za
    # zones moved to where the camera points now (it turns when its cable is touched)
    cams = {c["name"]: _za.aligned_cam(c) for c in _camera.load_config()}
    for c in cams.values():
        if c.get("alignment_A"):
            d = _za.current(c["name"])
            log(f"[zones] {c['name']}: zones re-aligned for camera turn {d['angle']:+.2f} deg, "
                f"shift {d['dx']:+.0f},{d['dy']:+.0f} px (measured {d['measured_at']})")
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
                      "present": None, "scene_log": deque(maxlen=160),
                      "cur_scene": None, "cur_now": 0.0})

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

    # The driveway alerter (vehicles pulling in) runs alongside in its own thread
    # so its 1 fps sampling isn't stalled by this loop's model calls. It reads
    # this watcher's truck state from the DB to suppress the user's own truck.
    from smart_home import driveway_alert as _driveway
    _driveway.start_thread(db_path, log)

    threading.Thread(target=_delivery_clips, args=(db_path, log), name="delivery-clips",
                     daemon=True).start()
    try:                                  # catch up any events still missing a clip
        save_pending_event_clips(conn, log)
    except Exception as e:
        log(f"[vehicles] initial clip sweep failed: {e}")
    last_sweep = time.time()
    aligners = [_za.LiveAligner(c, conn, log) for c in cams.values()
                if _za.reference_meta(c["name"]) is not None]
    for c in cams.values():
        if _za.reference_meta(c["name"]) is None:
            log(f"[zones] {c['name']}: no zone reference image, so camera moves can't be detected "
                f"(save its zones at /camera/zones)")

    while True:
        t0 = time.time()
        for z in zones:
            _tick(conn, z, log)
        for al in aligners:
            if not al.due(t0):
                continue
            try:
                gray, _jpg, err = _fetch_gray(al.cam)
                if err:
                    log(f"[zones] {al.name}: alignment check skipped, snapshot failed: {err}")
                    al.next_at = t0 + 60
                elif al.check(t0, gray):
                    log("[zones] restarting so every detector reloads the re-aligned zones")
                    raise SystemExit(3)        # systemd (Restart=on-failure) starts us again
            except SystemExit:
                raise
            except Exception as e:             # never stop the watcher; surface it
                log(f"[zones] {al.name}: alignment check failed: {type(e).__name__}: {e}")
                al.next_at = t0 + ALIGN_RETRY
        if t0 - last_sweep >= CLIP_SWEEP_INTERVAL:
            last_sweep = t0
            try:
                save_pending_event_clips(conn, log)
            except Exception as e:        # clip saving must never stop the watcher
                log(f"[vehicles] clip sweep failed: {e}")
        time.sleep(max(0.0, TRIGGER_INTERVAL - (time.time() - t0)))


def _backtrack_event_time(samples: list, final_scene: float | None,
                          fallback_now: float, frac: float = 0.5) -> float:
    """Pinpoint *when* a confirmed state change actually happened.

    The model only confirms a leave/return once the scene has settled -- seconds
    after the truck began moving. But each cheap frame recorded how far the zone
    had drifted from its parked baseline (`scene`), and that rises smoothly as the
    truck clears (or fills) the spot. Given those (epoch, scene) samples leading up
    to the confirmation and the settled `final_scene`, return the epoch at which
    scene first crossed `frac` of that total change -- the midpoint of the
    transition, i.e. the moment the truck was half in/out of the spot. This lets an
    after-the-fact confirmation still report the true departure time to within a
    frame or two. Falls back to `fallback_now` if there's no usable transition.

    Scanning back from the newest sample anchors to the transition nearest the
    confirmation, so an earlier unrelated flicker doesn't pull the time backward.
    """
    if not samples or final_scene is None or final_scene < SCENE_CHANGE:
        return fallback_now
    thr = frac * final_scene
    for i in range(len(samples) - 1, -1, -1):
        if samples[i][1] < thr:
            return samples[i + 1][0] if i + 1 < len(samples) else samples[i][0]
    return samples[0][0]            # whole buffer already past the threshold


def _gate_decide(z: dict, sig, motion: float, scene: float, now: float,
                 name: str, log) -> str | None:
    """Stage-1 change gate: update the zone's gate state from this frame's
    metrics and return a reason to run stage 2 (the model), else None.

    Pure w.r.t. I/O (no fetch, no DB) so the live watcher (_tick) and the offline
    evaluator (tools/eval_vehicle_detector.py) drive the *same* decision logic.
    Mutates z's gate fields (active, quiet_since, base)."""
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
    return reason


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
    # Remember this frame's drift-from-baseline so a later confirmed flip can be
    # back-timed to the moment the spot actually changed (see _backtrack_event_time).
    z["cur_scene"], z["cur_now"] = scene, now
    z["scene_log"].append((now, scene))

    reason = _gate_decide(z, sig, motion, scene, now, name, log)
    if reason:
        z["last_model"] = now
        _check(conn, wv, cam, pts, jpg, z, reason, log)
        z["base"] = sig                   # re-baseline to the scene just judged
