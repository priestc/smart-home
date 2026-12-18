"""Driveway alerter: push a realtime alert, with a photo and the local vision
model's identification, whenever a vehicle pulls into the driveway.

How it decides, cheapest first:

  1. Pixel gate on the camera's ``alert`` zone (the spot where the dirt road
     meets the parking area, so every vehicle coming or going crosses it). Every
     second the zone is compared with the previous frame; motion above
     ALERT_MOTION opens an *episode*, which closes once the zone has been still
     for SETTLE_SECONDS. Calibrated on the 2026-12-12 09:12 departure: a vehicle
     crossing reads 0.10-0.23, while the camera's periodic whole-frame flicker
     peaks at ~0.06.

  2. Direction from the motion centroid. As a vehicle comes down the driveway
     toward the camera its changed pixels move *down* the frame (y grows); a
     departure moves them up (measured 0.59 -> 0.46 on 12/12). Departures never
     alert, and cost no model call.

  3. The vision model (the service delegator's ``vehicle-detector`` task) is
     shown the parking area as it looks once the episode settles -- by then an
     arriving vehicle has come into the lot, close to the camera -- and asked
     what it is. No vehicle seen (a person, a dog, a dust devil) -> no alert.

  4. Own-vehicle suppression: the user's own truck pulling in must not alert.
     If the truck is already parked in its spot, the arrival can't be it, so the
     alert goes out at once. If the truck is away, the alert is held (status
     'pending') for up to OWN_HOLD_SECONDS waiting for the truck detector
     (vehicles.py) to log it 'returned'; if it does, the alert is dropped as
     'own_vehicle', otherwise it is sent late.

Every episode is recorded in driveway_alerts (with the photo), whatever was
decided, so the detector can be tuned from real history.
"""
from __future__ import annotations

import base64
import datetime
import json
import threading
import time
from pathlib import Path

from smart_home import camera as _camera
from smart_home import delegated
from smart_home import push as _push
from smart_home.db import open_db

_CONFIG_FILE = Path.home() / ".config" / "smart-home" / "driveway_alert.json"

# --- Gate tuning (window camera, calibrated 2026-12-12) ----------------------
SAMPLE_INTERVAL  = 1.0    # the RTSP adapter serves 1 fps
ALERT_MOTION     = 0.08   # frame-to-frame zone diff that opens an episode
QUIET_MOTION     = 0.04   # below this the zone is still
SETTLE_SECONDS   = 3.0    # still this long -> the episode is over
MAX_EPISODE_S    = 45.0   # force a decision if motion never settles
MIN_ACTIVE       = 2      # frames above ALERT_MOTION needed (rejects flicker)
DIR_MIN_DY       = 0.01   # net centroid travel (fraction of frame height)
                          # needed to call a direction; else 'unknown'
CENTROID_PIX     = 30     # per-pixel diff counted as 'changed' for the centroid
CENTROID_MIN_N   = 150    # changed pixels needed for a usable centroid
CENTROID_PAD     = 1.0    # centroid region = alert bbox grown by this per side
OWN_BEFORE_S     = 90.0   # own-vehicle 'left' this long before an episode
                          # means the crossing was the user leaving
OWN_HOLD_SECONDS = 90.0   # wait this long for the own truck to park

# --- Night (calibrated on the 2026-12-13 GV80 night departure/arrival) --------
NIGHT_SKY_MAX    = 110    # mean brightness of the 'sky' zone below this = night
                          # (night ~70, day ~157)
SAT_PIX          = 245    # a pixel this bright is blown out by headlights
SAT_BUSY         = 0.30   # alert zone this washed out is NOT 'quiet', even if
                          # nothing moves: headlights pointed at the camera hold
                          # a still glare over the zone (56-77% saturated) for
                          # ~10s while the car is still coming. Counting that as
                          # quiet closed the 19:38 episode before the car passed.
NIGHT_DY         = 0.015  # at night, inbound travel this strong alerts even when
                          # the model can't see a vehicle (only lights). Passing
                          # cars' sweeping lights read |dy| < 0.01; the GV80
                          # arriving +0.018 over its full (glare-extended) episode.
NIGHT_MODEL_FRAMES = 3    # clearest night frames shown to the model
# Night: the lights must come DOWN the driveway. The neighbour's driveway
# crosses the top of the alert zone, so their headlights sweeping sideways
# through it open an episode (12/17 18:00 pushed on that, 18:05 again). A car
# pulling in lights up the driveway below the alert zone for many seconds
# (12/13 GV80: 21 of 26 frames); the neighbour's sideways sweep, only by
# glare for 1-2 frames.
LIGHT_PIX        = 220    # a pixel this bright ...
LIGHT_GAIN       = 60     # ... that was this much darker before the episode = new light
LOW_LIGHT_FRAC   = 0.03   # of the lower driveway lit by new light = lights in it
                          # (GV80 arrival 0.04-1.0; neighbour glare peaks ~0.04)
LOW_LIGHT_FRAMES = 5      # frames that must show it, or it's not a car pulling in

DEFAULT_CONFIG = {
    "camera": "window",
    "zone": "alert",
    # Zones whose combined bbox is cropped for the photo / the model.
    "photo_zones": ["alert", "driveway"],
    # The vehicles.py zone where the user's own vehicle parks. None disables
    # own-vehicle suppression (every arrival alerts).
    "own_vehicle_zone": "truck",
    # Testing: push even when an arrival is judged to be the user's own vehicle
    # (normally recorded as 'own_vehicle' and muted). The push is marked as such.
    "alert_own_vehicles": False,
}

_PROMPT = (
    "This is a security-camera view of a home's gravel driveway and parking "
    "area. Is there a motor vehicle in it? If so, identify it as specifically "
    "as you can: type, color, make and model (best guess, or 'unknown'), and "
    "any company name, logo or markings (e.g. USPS, FedEx, UPS, Amazon, a "
    "utility company). Ignore buildings and vehicles far in the background. "
    "Answer in JSON."
)

_NIGHT_PROMPT = (
    "This is a NIGHT security-camera view of a home's gravel driveway and "
    "parking area. A vehicle at night may show mostly as headlights, tail "
    "lights, or a lit-up shape. Is there a motor vehicle in the driveway or "
    "parking area -- counting one you can only make out by its lights? If so, "
    "identify what you can (type, color, make and model -- 'unknown' if you "
    "can't tell) and describe what you see. Ignore lights from distant houses "
    "and the road in the background. Answer in JSON."
)

_SCHEMA = {
    "type": "object",
    "properties": {
        "vehicle_present": {"type": "boolean"},
        "vehicle_type": {"type": "string"},
        "color": {"type": "string"},
        "make_model": {"type": "string"},
        "markings": {"type": "string"},
        "description": {"type": "string"},
    },
    "required": ["vehicle_present", "vehicle_type", "color", "make_model",
                 "markings", "description"],
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if _CONFIG_FILE.exists():
        try:
            with open(_CONFIG_FILE) as f:
                cfg.update(json.load(f))
        except (OSError, ValueError) as e:
            print(f"[driveway] ignoring unreadable {_CONFIG_FILE}: {e}")
    return cfg


def _now_str(epoch: float | None = None) -> str:
    dt = datetime.datetime.fromtimestamp(epoch if epoch is not None else time.time())
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _zone(cam: dict, name: str) -> list | None:
    for z in cam.get("zones", []):
        if z.get("name") == name and len(z.get("points") or []) >= 3:
            return z["points"]
    return None


def is_night(cam: dict, gray) -> bool:
    """True if the frame is a night frame: its 'sky' zone (or, without one, the
    top fifth of the frame) is dark. Pass a frame from *before* any headlights
    arrive -- glare can briefly brighten the whole picture."""
    import cv2
    import numpy as np
    h, w = gray.shape[:2]
    pts = _zone(cam, "sky")
    if pts:
        m = np.zeros((h, w), np.uint8)
        cv2.fillPoly(m, [np.array([[int(x * w), int(y * h)] for x, y in pts], np.int32)], 255)
        sky = float(gray[m > 0].mean())
    else:
        sky = float(gray[: h // 5].mean())
    return sky < NIGHT_SKY_MAX


def _bbox(points: list, padx: float, pady: float) -> tuple[float, float, float, float]:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    bw, bh = x1 - x0, y1 - y0
    return (max(0.0, x0 - padx * bw), max(0.0, y0 - pady * bh),
            min(1.0, x1 + padx * bw), min(1.0, y1 + pady * bh))


# --- Stage 1+2: episode tracker (pure: shared by the live loop and replay) ----

class Episode:
    def __init__(self, start: float):
        self.start = start
        self.end = start
        self.samples: list[dict] = []   # {t, motion, cy, jpg, scene, focus}
        self.base_sig = None             # alert zone just before the episode
        self.base_gray = None
        self.night = False               # judged from the frame before it
        self.low_light_frames = 0        # night: frames with new light in the lower driveway
        self.direction = "unknown"
        self.dy = 0.0
        self.peak_motion = 0.0

    def active_samples(self):
        return [s for s in self.samples if s["motion"] > ALERT_MOTION]


class AlertTracker:
    """Feed it frames (gray + jpeg) once a second; it returns a finished Episode
    when a burst of motion in the alert zone has settled, else None."""

    def __init__(self, cam: dict, zone_points: list):
        self.cam = cam
        self.pts = zone_points
        self.mask = None
        self.rect = None
        self.prev_sig = None
        self.prev_gray = None
        self.low_mask = None             # the driveway below the alert zone
        self.ep: Episode | None = None
        self.quiet_since: float | None = None

    def _setup(self, w: int, h: int):
        import cv2
        import numpy as np
        poly = np.array([[int(x * w), int(y * h)] for x, y in self.pts], np.int32)
        self.mask = np.zeros((h, w), np.uint8)
        cv2.fillPoly(self.mask, [poly], 255)
        drive = _zone(self.cam, "driveway")
        if drive:
            low = np.zeros((h, w), np.uint8)
            cv2.fillPoly(low, [np.array([[int(x * w), int(y * h)] for x, y in drive], np.int32)], 255)
            low[self.mask > 0] = 0
            if low.any():
                self.low_mask = low
        x0, y0, x1, y1 = _bbox(self.pts, CENTROID_PAD, CENTROID_PAD)
        self.rect = (int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h))

    def _sig(self, gray):
        import numpy as np
        vals = gray[self.mask > 0]
        c = gray.astype(np.float32) - float(vals.mean())
        c[self.mask == 0] = 0.0
        return c

    def _centroid_y(self, gray, h: int) -> float | None:
        import cv2
        import numpy as np
        x0, y0, x1, y1 = self.rect
        d = cv2.absdiff(gray[y0:y1, x0:x1], self.prev_gray[y0:y1, x0:x1])
        ys, _ = np.nonzero(d > CENTROID_PIX)
        if len(ys) < CENTROID_MIN_N:
            return None
        return (float(ys.mean()) + y0) / h

    def _focus(self, gray, base_gray, w: int, h: int) -> tuple[float, float] | None:
        """Normalized (x, y) center of what differs from the empty driveway
        around the alert zone -- i.e. where the vehicle is in the frame."""
        import cv2
        import numpy as np
        x0, y0, x1, y1 = self.rect
        d = cv2.absdiff(gray[y0:y1, x0:x1], base_gray[y0:y1, x0:x1])
        ys, xs = np.nonzero(d > CENTROID_PIX)
        if len(xs) < CENTROID_MIN_N:
            return None
        return (float(np.median(xs)) + x0) / w, (float(np.median(ys)) + y0) / h

    def feed(self, now: float, gray, jpg: bytes) -> Episode | None:
        import numpy as np
        h, w = gray.shape[:2]
        if self.mask is None:
            self._setup(w, h)
        sig = self._sig(gray)
        if self.prev_sig is None:
            self.prev_sig, self.prev_gray = sig, gray
            return None
        motion = float(np.abs(sig - self.prev_sig)[self.mask > 0].mean()) / 255.0
        cy = self._centroid_y(gray, h) if motion > ALERT_MOTION else None
        before_sig, before_gray = self.prev_sig, self.prev_gray
        self.prev_sig, self.prev_gray = sig, gray

        if self.ep is None:
            if motion <= ALERT_MOTION:
                return None
            self.ep = Episode(now)
            # The empty driveway just before the vehicle arrived: each frame's
            # difference from it says how much of the zone the vehicle covers
            # (-> the photo frame) and where it is (-> the photo's focus).
            self.ep.base_sig, self.ep.base_gray = before_sig, before_gray
            self.ep.night = is_night(self.cam, before_gray)
            self.quiet_since = None
        ep = self.ep
        scene = float(np.abs(sig - ep.base_sig)[self.mask > 0].mean()) / 255.0
        focus = self._focus(gray, ep.base_gray, w, h) if scene > ALERT_MOTION else None
        sat = float((gray[self.mask > 0] > SAT_PIX).mean())
        low_light = None
        if ep.night and self.low_mask is not None:
            import cv2
            lit = (gray > LIGHT_PIX) & (cv2.absdiff(gray, ep.base_gray) > LIGHT_GAIN)
            low_light = float(lit[self.low_mask > 0].mean())
            if low_light >= LOW_LIGHT_FRAC:
                ep.low_light_frames += 1
        ep.samples.append({"t": now, "motion": motion, "cy": cy, "jpg": jpg,
                           "scene": scene, "focus": focus, "sat": sat,
                           "low_light": low_light})
        ep.end = now
        if motion >= QUIET_MOTION or sat >= SAT_BUSY:
            self.quiet_since = None
        elif self.quiet_since is None:
            self.quiet_since = now
        settled = self.quiet_since is not None and now - self.quiet_since >= SETTLE_SECONDS
        if not settled and now - ep.start < MAX_EPISODE_S:
            return None

        self.ep = None
        self.quiet_since = None
        if len(ep.active_samples()) < MIN_ACTIVE:
            return None                    # a flicker, not a crossing
        _classify(ep)
        return ep


def _classify(ep: Episode) -> None:
    """Set ep.direction from the least-squares slope of the motion centroid."""
    pts = [(s["t"], s["cy"]) for s in ep.active_samples() if s["cy"] is not None]
    ep.peak_motion = max(s["motion"] for s in ep.samples)
    if len(pts) < 2:
        ep.direction, ep.dy = "unknown", 0.0
        return
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    my = sum(y for _, y in pts) / n
    var = sum((t - mt) ** 2 for t, _ in pts)
    slope = sum((t - mt) * (y - my) for t, y in pts) / var if var else 0.0
    ep.dy = slope * (pts[-1][0] - pts[0][0])
    if ep.dy > DIR_MIN_DY:
        ep.direction = "inbound"
    elif ep.dy < -DIR_MIN_DY:
        ep.direction = "outbound"
    else:
        ep.direction = "unknown"


# --- Stage 3: the vision model ----------------------------------------------

def photo_crop(jpg: bytes, cam: dict, zones: list[str], hide: str | None = None) -> bytes:
    """The parking-area crop used for the alert photo and the model. `hide`
    names a zone to black out first -- the model's copy hides the user's own
    parking spot, so their parked truck at the crop's edge can't be described
    in place of the vehicle that just arrived."""
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("could not decode camera frame")
    pts = [p for z in zones for p in (_zone(cam, z) or [])]
    if not pts:
        return jpg
    h, w = img.shape[:2]
    hide_pts = _zone(cam, hide) if hide else None
    if hide_pts:
        poly = np.array([[int(x * w), int(y * h)] for x, y in hide_pts], np.int32)
        cv2.fillPoly(img, [poly], (0, 0, 0))
    x0, y0, x1, y1 = _bbox(pts, 0.1, 0.25)
    crop = img[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]
    ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise ValueError("could not encode the photo crop")
    return buf.tobytes()


def identify(photo: bytes, timeout: float = 120.0,
             night: bool = False) -> tuple[dict | None, str | None]:
    """Ask the vision model what vehicle (if any) is in the photo. Returns
    (result, None) or (None, error). Never raises."""
    import httpx
    try:
        resp = httpx.post(
            f"{delegated.SERVICE_DELEGATOR_URL}/api/ask",
            json={"task": "vehicle-detector", "project": "smart-home",
                  "prompt": _NIGHT_PROMPT if night else _PROMPT,
                  "images": [base64.standard_b64encode(photo).decode("ascii")],
                  "json_schema": _SCHEMA},
            timeout=timeout)
    except httpx.HTTPError as e:
        return None, f"could not reach the service delegator: {e}"
    try:
        body = resp.json()
    except ValueError:
        return None, f"delegator returned HTTP {resp.status_code}: {resp.text[:200]}"
    if resp.status_code != 200:
        return None, body.get("error") or f"delegator returned HTTP {resp.status_code}"
    text = body.get("text") or ""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None, f"unparseable model response from {body.get('model')}: {text[:200]}"
    if "vehicle_present" not in data:
        return None, f"model response missing vehicle_present: {text[:200]}"
    data["_model"] = body.get("model")
    return data, None


PHOTO_HEIGHT = 0.6   # alert photo height, as a fraction of the frame
PHOTO_ASPECT = 0.9   # width / height: near-square, so it fills a portrait phone
                     # screen without zooming in so far it turns to mush
NOTIFY_ZOOM  = 3.75  # the push attachment is cut this much tighter around the
                     # vehicle: notifications show the image fit-to-width, and on
                     # the Apple Watch the junction-sized vehicle was too small
                     # (user, 12/13). The app background uses the stored photo.
NIGHT_TEXT = "Vehicle pulled into driveway"   # all a night alert says
NIGHT_NOTIFY_ZOOM = 1.5  # at night a tight crop is only blown-out headlights;
                         # wider keeps the car's outline and the lot in view


def _peak_sample(ep: Episode) -> dict:
    """The frame where the vehicle covers the most of the alert zone (versus
    the empty driveway) -- its biggest, clearest view there; shown to the model."""
    return max(ep.samples, key=lambda s: s.get("scene") or 0.0)


def photo_sample(ep: Episode) -> dict:
    """The frame for the alert photo. For an arrival: the first frame the
    vehicle is detected in -- the moment it turns off the road onto the top of
    the driveway, the earliest point it's known to be pulling in rather than
    driving by (user's choice, 12/13, accepting the vehicle is small there).
    Otherwise the peak frame."""
    if ep.direction == "inbound":
        for s in ep.samples:
            if s.get("focus") is not None:
                return s
    return _peak_sample(ep)


def vehicle_photo(jpg: bytes, focus: tuple[float, float] | None, cam: dict,
                  zone: str) -> tuple[bytes, float, float]:
    """Crop the frame around the vehicle. Returns (jpeg, fx, fy) where (fx, fy)
    is the vehicle's normalized position inside the crop -- the point the app
    centers on screen (it can't always be the crop's center near a frame edge)."""
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("could not decode camera frame")
    h, w = img.shape[:2]
    if focus is None:                      # fall back to the alert zone's center
        pts = _zone(cam, zone) or [[0.5, 0.5]]
        focus = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    ch = int(h * PHOTO_HEIGHT)
    cw = min(w, int(ch * PHOTO_ASPECT))
    cx, cy = focus[0] * w, focus[1] * h
    x0 = int(min(max(0, cx - cw / 2), w - cw))
    y0 = int(min(max(0, cy - ch / 2), h - ch))
    crop = img[y0:y0 + ch, x0:x0 + cw]
    ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise ValueError("could not encode the alert photo")
    return buf.tobytes(), (cx - x0) / cw, (cy - y0) / ch


def _night_focus(jpg: bytes, base_gray, cam: dict, zones: list[str]) -> tuple[float, float] | None:
    """At night, where the car is = its headlights: pixels in the parking area
    that are bright now but weren't before the car arrived. (The plain
    changed-pixel focus drifts toward long tail-light streaks.)"""
    import cv2
    import numpy as np
    gray = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None or base_gray is None or gray.shape != base_gray.shape:
        return None
    h, w = gray.shape
    pts = [p for z in zones for p in (_zone(cam, z) or [])]
    if not pts:
        return None
    x0, y0, x1, y1 = _bbox(pts, 0.1, 0.25)
    X0, Y0, X1, Y1 = int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h)
    g, b = gray[Y0:Y1, X0:X1], base_gray[Y0:Y1, X0:X1]
    ys, xs = np.nonzero((g > 220) & (cv2.absdiff(g, b) > 60))
    if len(xs) < 50:
        return None
    return (float(np.median(xs)) + X0) / w, (float(np.median(ys)) + Y0) / h


def _night_samples(ep: Episode) -> list[dict]:
    """At night: the frames where the car itself is most visible -- the most
    motion in the zone, skipping ones blown out by headlights pointed at the
    camera (the 12/13 arrival shows only a white glow in those)."""
    clear = [s for s in ep.samples if s.get("sat", 0) < SAT_BUSY]
    return sorted(clear or ep.samples, key=lambda s: s["motion"],
                  reverse=True)[:NIGHT_MODEL_FRAMES]


def _candidate_frames(ep: Episode) -> list[bytes]:
    """Frames to show the model, best first: the peak frame (the vehicle filling
    the alert zone -- closer and bigger than at the road junction, so it's
    identified more reliably), then the settled end of the episode (an
    arriving vehicle is in the lot by then, near the camera)."""
    out = [_peak_sample(ep)["jpg"]]
    if ep.samples[-1]["jpg"] is not out[0]:
        out.append(ep.samples[-1]["jpg"])
    return out


def summarize(res: dict) -> str:
    """'White Ford F-150 pickup truck (FedEx)' from a model result."""
    def ok(v, maxlen=40):
        # Short, informative values only: at night the model sometimes stuffs
        # a whole description into a field, or answers 'Unknown'.
        s = str(v or "").strip()
        return bool(s) and len(s) <= maxlen and s.lower() not in (
            "unknown", "none", "n/a", "not visible", "no markings")
    parts = [str(res[k]).strip() for k in ("color", "make_model") if ok(res.get(k))]
    vtype = (res.get("vehicle_type") or "").strip()
    if ok(vtype) and not any(vtype.lower() in p.lower() for p in parts):
        parts.append(vtype)
    s = " ".join(parts) or "Unidentified vehicle"
    s = s[0].upper() + s[1:]
    m = res.get("markings")
    if ok(m) and not any(w in str(m).lower() for w in ("license plate", "unknown", "none")):
        s += f" ({m})"
    return s


# --- Stage 4: own-vehicle check + delivery ---------------------------------

def own_vehicle_verdict(conn, camera: str, own_zone: str | None, ep_start: float,
                        ep_end: float, now: float) -> tuple[str, str]:
    """('own'|'foreign'|'wait', why) for an inbound/unknown crossing."""
    if not own_zone:
        return "foreign", "own-vehicle check disabled"
    lo = _now_str(ep_start - OWN_BEFORE_S)
    rows = conn.execute(
        "SELECT COALESCE(corrected_ts, ts) AS t, event FROM vehicle_events "
        "WHERE camera=? AND zone=? AND COALESCE(corrected_ts, ts) >= ? "
        "AND event IN ('left','returned')", (camera, own_zone, lo)).fetchall()
    for r in rows:
        if r["event"] == "returned" and r["t"] >= _now_str(ep_start - 10):
            return "own", f"own {own_zone} parked at {r['t']}"
        if r["event"] == "left" and r["t"] <= _now_str(ep_end + 10):
            return "own", f"own {own_zone} left at {r['t']}"
    st = conn.execute("SELECT present FROM vehicle_state WHERE camera=? AND zone=?",
                      (camera, own_zone)).fetchone()
    if st is not None and st["present"] == 1:
        return "foreign", f"own {own_zone} is parked, so this isn't it"
    if now - ep_end >= OWN_HOLD_SECONDS:
        return "foreign", (f"own {own_zone} is away and didn't park within "
                           f"{int(OWN_HOLD_SECONDS)}s")
    return "wait", f"own {own_zone} is away; waiting to see if this is it"


def send_alert(conn, alert_id: int, log=print) -> bool:
    row = conn.execute("SELECT * FROM driveway_alerts WHERE id=?", (alert_id,)).fetchone()
    if row is None:
        return False
    title = "Vehicle pulled in"
    if row["status"] == "own_vehicle":     # only sent with alert_own_vehicles on
        title += " (own vehicle, test alert)"
    if row["night"]:
        body = NIGHT_TEXT
        if row["detail"] and "model error" in row["detail"]:
            body += f" (model check failed: {row['detail']})"
    elif row["make_model"] or row["vehicle_type"]:
        body = summarize(dict(row))
        if row["description"]:
            body += f"\n{row['description']}"
    else:
        body = "A vehicle crossed into the driveway" + (
            f" (couldn't identify it: {row['detail']})" if row["detail"] else "")
    try:
        ok = _push.send_notification(title, body,
                                     image_path=f"/api/driveway-alerts/{alert_id}/image.jpg"
                                                f"?zoom={NIGHT_NOTIFY_ZOOM if row['night'] else NOTIFY_ZOOM}",
                                     thread_id="driveway")
    except Exception as e:                 # never let a push failure stop the watcher
        log(f"[driveway] push for alert {alert_id} failed: {e}")
        ok = False
    conn.execute("UPDATE driveway_alerts SET notified=? WHERE id=?", (int(ok), alert_id))
    conn.commit()
    log(f"[driveway] alert {alert_id} {'sent' if ok else 'NOT delivered'}: {body!r}")
    return ok


def _came_down_driveway(ep: Episode, cam: dict, log=print) -> bool:
    """At night, did the episode's new light reach the driveway below the alert
    zone in enough frames to be a car pulling in? Without a 'driveway' zone it
    can't be told, so it isn't held against the episode (and that's logged)."""
    if _zone(cam, "driveway") is None:
        log(f"[driveway] camera {cam['name']!r} has no 'driveway' zone: can't tell the "
            "neighbour's headlights from a car pulling in")
        return True
    return ep.low_light_frames >= LOW_LIGHT_FRAMES


def process_episode(conn, ep: Episode, cfg: dict, cam: dict, log=print,
                    own_check: bool = True, detail_prefix: str = "") -> int:
    """Record an episode, identify the vehicle, and decide its status.
    Returns the driveway_alerts row id. Does not send the push."""
    zones = cfg.get("photo_zones") or [cfg["zone"]]
    res, err = None, None
    # At night the photo is the clearest frame of the car (the first-detection
    # frame is just headlight glare); by day it's the road/driveway junction.
    ps = _night_samples(ep)[0] if ep.night else photo_sample(ep)
    night_note = ""
    if ep.direction == "outbound":
        status = "outbound"
    elif ep.night and not _came_down_driveway(ep, cam, log):
        # Lights that crossed the top of the driveway without coming down it:
        # the neighbour's car on their own driveway. No model call needed.
        status = "no_vehicle"
        night_note = (f"night: lights never came down the driveway ({ep.low_light_frames} "
                      f"frames lit it, need {LOW_LIGHT_FRAMES}) -- neighbour's driveway")
    else:
        cands = ([s["jpg"] for s in _night_samples(ep)] if ep.night
                 else _candidate_frames(ep))
        for jpg in cands:
            res, err = identify(photo_crop(jpg, cam, zones, hide=cfg.get("own_vehicle_zone")),
                                night=ep.night)
            if err or res["vehicle_present"]:
                if ep.night and not err:
                    ps = next(s for s in ep.samples if s["jpg"] is jpg)
                break
        # A model failure still alerts (saying it couldn't identify): something
        # crossed in, and the error must be visible rather than swallowed.
        status = "no_vehicle" if not err and not res["vehicle_present"] else "alerted"
        if status == "no_vehicle" and ep.night and ep.dy >= NIGHT_DY:
            # Dark enough that the model sees only light, but the lights clearly
            # travelled in toward the house -- that's a car pulling in.
            status = "alerted"
            night_note = (f"night: model saw no vehicle, alerted on inbound lights "
                          f"(dy {ep.dy:+.3f} >= {NIGHT_DY})")
        if status == "alerted" and ep.night:
            # Headlights wash out the night image, so the model's identification
            # isn't trustworthy (user, 12/14): keep it only as a debugging note
            # and alert generically.
            if res and res.get("vehicle_present") and not night_note:
                night_note = "night: model saw: " + (res.get("description") or summarize(res))
            res = {"vehicle_present": True, "_model": (res or {}).get("_model"),
                   "description": NIGHT_TEXT}
    focus = ps.get("focus")
    if ep.night:
        focus = _night_focus(ps["jpg"], ep.base_gray, cam, zones) or focus
    photo, fx, fy = vehicle_photo(ps["jpg"], focus, cam, cfg["zone"])
    detail = "; ".join(x for x in (detail_prefix.strip("; "),
                                   "night" if ep.night and not night_note else night_note,
                                   f"model error: {err}" if err else "") if x)
    if status == "alerted" and own_check:
        verdict, why = own_vehicle_verdict(conn, cam["name"], cfg.get("own_vehicle_zone"),
                                           ep.start, ep.end, time.time())
        detail = (detail + "; " if detail else "") + why
        status = {"own": "own_vehicle", "wait": "pending"}.get(verdict, "alerted")
    r = res or {}
    cur = conn.execute(
        "INSERT INTO driveway_alerts (ts, decided_at, camera, zone, direction, dy, "
        "peak_motion, status, vehicle_type, color, make_model, markings, description, "
        "model, detail, image, focus_x, focus_y, night) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (_now_str(ep.start), _now_str(), cam["name"], cfg["zone"], ep.direction,
         round(ep.dy, 4), round(ep.peak_motion, 4), status,
         r.get("vehicle_type"), r.get("color"), r.get("make_model"), r.get("markings"),
         r.get("description"), r.get("_model"), detail or None, photo,
         round(fx, 4), round(fy, 4), int(ep.night)))
    conn.commit()
    log(f"[driveway] episode {_now_str(ep.start)}-{_now_str(ep.end)[11:]} "
        f"dir={ep.direction} dy={ep.dy:+.3f} peak={ep.peak_motion:.3f} -> {status}"
        + (f" [{summarize(r)}]" if r.get("vehicle_present") else "")
        + (f" ({detail})" if detail else ""))
    return cur.lastrowid


def _resolve_pending(conn, cfg: dict, cam: dict, log) -> None:
    rows = conn.execute(
        "SELECT id, ts, detail FROM driveway_alerts "
        "WHERE status='pending' AND camera=?", (cam["name"],)).fetchall()
    for r in rows:
        start = datetime.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S").timestamp()
        verdict, why = own_vehicle_verdict(conn, cam["name"], cfg.get("own_vehicle_zone"),
                                           start, start, time.time())
        if verdict == "wait":
            continue
        new = "own_vehicle" if verdict == "own" else "alerted"
        conn.execute("UPDATE driveway_alerts SET status=?, decided_at=?, detail=? WHERE id=?",
                     (new, _now_str(), ((r["detail"] or "") + "; " + why).lstrip("; "),
                      r["id"]))
        conn.commit()
        log(f"[driveway] alert {r['id']} resolved -> {new} ({why})")
        if verdict == "foreign" or cfg.get("alert_own_vehicles"):
            send_alert(conn, r["id"], log)


# --- Live loop -------------------------------------------------------------

def watch(db_path: str, log=print, stop: threading.Event | None = None) -> None:
    """Run the alerter until `stop` is set. Started as a thread by
    vehicles.watch so it shares the smart-home-vehicles service."""
    import cv2
    import numpy as np
    from smart_home import zone_align as _za
    cfg = load_config()
    cam = next((c for c in _camera.load_config() if c["name"] == cfg["camera"]), None)
    if cam is None:
        log(f"[driveway] no camera {cfg['camera']!r} in cameras.json; alerter not running")
        return
    cam = _za.aligned_cam(cam)       # zones moved to where the camera points now (GarageAuto too)
    pts = _zone(cam, cfg["zone"])
    if pts is None:
        log(f"[driveway] camera {cfg['camera']!r} has no polygon zone {cfg['zone']!r}; "
            f"alerter not running")
        return
    conn = open_db(db_path)
    tracker = AlertTracker(cam, pts)
    from smart_home.garage_auto import GarageAuto
    garage = GarageAuto(db_path, cam, log)
    log(f"[driveway] watching {cam['name']}/{cfg['zone']} for vehicles pulling in "
        f"(own vehicle zone: {cfg.get('own_vehicle_zone')}"
        + ("; TEST: alerting own vehicles too" if cfg.get("alert_own_vehicles") else "") + ")")
    last_err = None
    while stop is None or not stop.is_set():
        t0 = time.time()
        try:
            jpg, err = _camera.get_snapshot_jpeg(cam["url"], cam.get("snapshot_path", "/snapshot"))
            if err:
                if err != last_err:
                    log(f"[driveway] snapshot failed: {err}")
                last_err = err
            else:
                if last_err:
                    log("[driveway] snapshots recovered")
                last_err = None
                img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_GRAYSCALE)
                if img is None:
                    log("[driveway] could not decode camera frame")
                else:
                    try:
                        garage.feed(t0, img, jpg)
                    except Exception as e:     # never stop the alerter; surface it
                        log(f"[garage-auto] error: {type(e).__name__}: {e}")
                    ep = tracker.feed(t0, img, jpg)
                    if ep is not None:
                        garage.on_episode(ep.direction, ep.start, ep.end)
                        aid = process_episode(conn, ep, cfg, cam, log)
                        row = conn.execute("SELECT status FROM driveway_alerts WHERE id=?",
                                           (aid,)).fetchone()
                        if row["status"] == "alerted" or (
                                row["status"] == "own_vehicle" and cfg.get("alert_own_vehicles")):
                            send_alert(conn, aid, log)
            _resolve_pending(conn, cfg, cam, log)
        except Exception as e:             # keep watching; surface it in the log
            log(f"[driveway] error: {type(e).__name__}: {e}")
        time.sleep(max(0.0, SAMPLE_INTERVAL - (time.time() - t0)))


def start_thread(db_path: str, log=print) -> threading.Thread:
    t = threading.Thread(target=watch, args=(db_path, log), name="driveway-alert",
                         daemon=True)
    t.start()
    return t


# --- Replay (testing on recorded footage) ----------------------------------

def replay(clip: str, db_path: str | None = None, reverse: bool = False,
           start: str | None = None, notify: bool = False, log=print) -> list[int]:
    """Run a recorded clip through the alerter at the live 1 fps sample rate.

    reverse=True plays it backwards -- a departure becomes a synthetic arrival.
    start = the clip's first wall-clock time ('YYYY-MM-DD HH:MM:SS'), used to
    timestamp episodes. With db_path, each episode is saved to driveway_alerts
    (detail marks it as a replay); with notify, alert-worthy ones are pushed.
    The own-vehicle check is skipped (it reads live state), so a replayed
    arrival is treated as a stranger's. Returns the saved row ids."""
    import cv2
    cfg = load_config()
    cam = next((c for c in _camera.load_config() if c["name"] == cfg["camera"]), None)
    if cam is None:
        raise RuntimeError(f"no camera {cfg['camera']!r} in cameras.json")
    pts = _zone(cam, cfg["zone"])
    if pts is None:
        raise RuntimeError(f"camera {cfg['camera']!r} has no zone {cfg['zone']!r}")
    cap = cv2.VideoCapture(clip)
    if not cap.isOpened():
        raise RuntimeError(f"could not open {clip}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
    step = max(1, int(round(fps * SAMPLE_INTERVAL)))
    frames, i = [], 0
    while True:
        ok, f = cap.read()
        if not ok:
            break
        if i % step == 0:
            ok2, buf = cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 90])
            frames.append((cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), buf.tobytes()))
        i += 1
    if reverse:
        frames.reverse()
    t_base = (datetime.datetime.strptime(start, "%Y-%m-%d %H:%M:%S").timestamp()
              if start else time.time())
    log(f"[driveway] replaying {len(frames)} frames of {clip}"
        f"{' (reversed)' if reverse else ''}")
    # Pad with copies of the last frame so a crossing at the very end still settles.
    frames += [frames[-1]] * int(SETTLE_SECONDS + 2)
    tracker = AlertTracker(cam, pts)
    # Without a db, decide against a throwaway in-memory one: a dry run goes
    # through exactly the same decision code as the live watcher.
    conn = open_db(db_path or ":memory:")
    ids = []
    for k, (gray, jpg) in enumerate(frames):
        ep = tracker.feed(t_base + k * SAMPLE_INTERVAL, gray, jpg)
        if ep is None:
            continue
        aid = process_episode(conn, ep, cfg, cam, log, own_check=False,
                              detail_prefix=f"replay of {Path(clip).name}"
                                            f"{' reversed' if reverse else ''}; ")
        row = conn.execute("SELECT * FROM driveway_alerts WHERE id=?", (aid,)).fetchone()
        if row["description"]:
            log(f"[driveway]   model said: {row['description']}")
        if not db_path:
            continue
        ids.append(aid)
        if notify and row["status"] == "alerted":
            send_alert(conn, aid, log)
    return ids
