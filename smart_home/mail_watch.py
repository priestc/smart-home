"""Mailman chime: when the mail truck stops at our mailbox, the kitchen speaker
plays a chime and says "Mail delivery".

The carrier drives up the street serving the far side (right to left in the
window camera), then a few minutes later comes back left to right on our side.
Mailboxes on the far side are only served right to left; ours and one neighbour's
only left to right, the neighbour's first. Many days the truck stops just there,
so the chime needs a truck that came from the neighbour's mailbox and stopped
alongside ours: the camera's ``neighbor mailbox`` and ``mailbox`` zones, drawn on
the Camera page. Both are approximate (bushes hide the mailboxes).

  1. Every second the street strip is compared with the median of the last
     minute, and vehicle-sized changes are linked into tracks.
  2. A track that came from the left and pauses at the mailbox is a candidate.
  3. It must be as short as the mail truck (vans and pickups are longer).
  4. The vision model (the service delegator's ``vehicle-detector`` task) looks
     at the truck; only a USPS vehicle plays the chime. FedEx, UPS and pickups
     stop near there too.

Once a vehicle is out of sight, the model is also asked which carrier it was, and
every delivery vehicle goes in the delivery log with a clip (deliveries.py,
/deliveries): "delivered" if the mail truck stopped at our mailbox, otherwise "no
delivery". Positions below are pixels of the 2304x1296
zone reference frame; frames are turned back to it if the camera has moved
(zone_align). Runs inside driveway_alert.watch's 1 fps loop.
"""
from __future__ import annotations

import base64
import datetime
import itertools
import json
import queue
import threading
from collections import deque
from typing import NamedTuple

from smart_home import delegated
from smart_home import deliveries as _deliveries
from smart_home import push as _push
from smart_home import speaker as _speaker
from smart_home.db import open_db
from smart_home.zone_align import W_FULL

CAMERA = "window"
SOUND = "mail-delivery"

# --- Street strip and tracker (calibrated on footage of 12/12 and 12/21-12/29) -
X0, Y0, X1, Y1 = 640, 490, 1760, 650        # strip that is searched
ROAD_X = (775, 1275, 1675, 2000)            # height of a vehicle's middle on the road
ROAD_Y = (581, 559, 548, 534)
ROAD_TOL = 45
BG_EVERY_S = 3.0          # a background frame this often ...
BG_FRAMES = 20            # ... and the median of this many (a minute) is "empty street"
BG_MIN = 7
DIFF_PIX = 35
MIN_AREA, MIN_W, MIN_H = 250, 22, 12
MAX_W, MAX_H = 260, 110
MAX_CHANGED = 0.15        # more of the strip than this changed = light, not a vehicle
TRACK_GAP_S = 4.5         # a track with nothing seen this long is over
MAX_SPEED = 130           # px/s
MAX_JOINED_W = 110        # pieces of one vehicle (a bush in between) together at most this wide

# --- The stop at our mailbox ---------------------------------------------------
ZONE = "mailbox"
ZONE_X = (1299, 1361)     # that zone when this was calibrated; used if it's missing
NEIGHBOR_ZONE = "neighbor mailbox"
NEIGHBOR_ZONE_X = (1115, 1193)
HALF_TRUCK = 40           # alongside = the truck overlaps the zone: its middle is within
                          # this much of it
STOP_SECONDS = 2.5        # deliveries stay there 4 s; drive-pasts 1 s
VIEW_X = 1230             # the mouth of our driveway: no bushes in front of the truck
# The mail truck is short: 80-87 px wide in the open on six days. Vans and pickups
# are 100-140. The model alone isn't enough: it called a white cargo van USPS.
WIDTH_X = (860, 1290)     # where the width is measured
MAX_TRUCK_W = 98
COOLDOWN_S = 600.0
LOG_ERROR_EVERY_S = 6 * 3600.0   # at most one push this often if the log can't be kept

# --- Which passes go to the model for the delivery log --------------------------
OPEN_TOL = 100            # px from VIEW_X that still shows the vehicle in the open
NEAR_TOL, NEAR_KEEP = 400, 8   # pictures to pick from for vans and trucks
PASS_SPAN = 300           # it must have moved this far along the street
MIN_PASS_W = 55           # narrower = a shadow, a walker or a bike (the mail truck is 75+)
CLIP_PRE, CLIP_POST = 6.0, 8.0          # clip: this long before/after it was in view
CLIP_PRE_MID, CLIP_POST_MID = 25.0, 45.0  # ... if it was first/last seen mid-street (it was
                                        # standing still and blended into the background)
EDGE_X = (900, 1580)      # between these = mid-street

_PROMPT = (
    "Security-camera pictures of one vehicle on a residential street, partly "
    "behind bushes. Is it a United States Postal Service (USPS) mail truck? "
    "The usual one is a small, boxy white truck with a tall square cargo body, a "
    "short sloped hood, an open sliding side door and a blue eagle logo. Pickup "
    "trucks, SUVs, cars, and FedEx, UPS or Amazon vans are not. Answer in JSON."
)
_SCHEMA = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "carrier": {"type": "string",
                    "enum": ["USPS", "FedEx", "UPS", "Amazon", "other", "none"]},
        "is_usps_mail_truck": {"type": "boolean"},
    },
    "required": ["description", "carrier", "is_usps_mail_truck"],
}


_CARRIER_PROMPT = (
    "Security-camera pictures of one vehicle on a residential street, partly behind "
    "bushes. Which delivery company, if any, does it belong to? USPS: a small, boxy "
    "white truck with a tall square cargo body, a short sloped hood and a blue eagle "
    "logo. FedEx: a white box truck or van with 'FedEx' in large purple and orange "
    "letters. UPS: a dark brown box truck with a gold shield. Amazon: a tall van "
    "with the light blue 'smile' arrow clearly visible. DHL: a yellow van with red "
    "letters. Ordinary cars, SUVs, minivans, "
    "pickup trucks, plain unmarked vans, trailers and garbage trucks are 'none'. Name a "
    "company only if you can see its logo, or its unmistakable shape and color. "
    "Answer in JSON."
)
_CARRIER_SCHEMA = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "vehicle_type": {"type": "string", "enum": ["mail truck", "box truck", "van",
                                                    "pickup truck", "SUV", "car", "other"]},
        "carrier": {"type": "string", "enum": [*_deliveries.CARRIERS, "none"]},
    },
    "required": ["description", "vehicle_type", "carrier"],
}


class Stops(NamedTuple):
    """Where a vehicle's middle is (reference-frame x) at the mailbox stops."""
    lo: float                 # alongside ours: lo..hi
    hi: float
    came_from: float          # it must have been this far left first (the neighbour's)
    neighbor: tuple[float, float]


def load_stops(log=print) -> Stops:
    from smart_home import camera as _camera
    # As drawn, i.e. in reference-frame coordinates like everything here.
    cam = next((c for c in _camera.load_config() if c["name"] == CAMERA), {})

    def span(name, default):
        pts = next((z.get("points") for z in cam.get("zones", []) if z.get("name") == name), None)
        if not pts:
            log(f"[mail] camera {CAMERA!r} has no {name!r} zone; using the built-in position")
            return default
        xs = [p[0] * W_FULL for p in pts]
        return min(xs), max(xs)

    x0, x1 = span(ZONE, ZONE_X)
    n0, n1 = span(NEIGHBOR_ZONE, NEIGHBOR_ZONE_X)
    lo = x0 - HALF_TRUCK
    if n1 >= lo:
        log(f"[mail] the {NEIGHBOR_ZONE!r} zone isn't clearly left of the {ZONE!r} zone; "
            f"redraw them or the chime will be unreliable")
    return Stops(lo, x1 + HALF_TRUCK, min(n1, lo), (n0 - HALF_TRUCK, n1 + HALF_TRUCK))


class Track:
    def __init__(self, stops: Stops):
        self.stops = stops
        self.pts: list[tuple[float, int, int, int, int]] = []   # t, cx, cy, w, h
        self.views: dict[str, tuple] = {}     # 'open' / 'stop' -> (score, t, jpg, box)
        self.near: list[tuple] = []           # (score, t, jpg, box, width) closest to the open
        self.fired = False
        self.mail: dict | None = None         # the model's answer, if it said mail truck
        self.stopped_at: float | None = None  # start of the longest stop at our mailbox

    def rightward(self) -> bool:
        return self.fired or self.pts[-1][1] > self.pts[0][1]

    def stop_seconds(self) -> float:
        """Longest stay at our mailbox, arriving left to right. A truck going right
        to left never counts, even if it stops here or wobbles over the edge. The
        track may start with that earlier pass the other way."""
        best, came, since = 0.0, False, None
        for t, cx, *_ in self.pts:
            if cx <= self.stops.came_from:
                came = True
            elif cx > self.stops.hi:
                came = False
            if came and cx >= self.stops.lo:
                since = t if since is None else since
                if t - since > best:
                    best, self.stopped_at = t - since, since
            else:
                since = None
        return best

    def neighbor_seconds(self) -> float:
        """Time alongside the neighbour's mailbox (for the log)."""
        ts = [p[0] for p in self.pts if self.stops.neighbor[0] <= p[1] <= self.stops.neighbor[1]]
        return ts[-1] - ts[0] if ts else 0.0

    def width(self) -> float | None:
        """Typical width in the open, or None if it wasn't seen there."""
        ws = sorted(p[3] for p in self.pts if WIDTH_X[0] <= p[1] <= WIDTH_X[1])
        return float(ws[len(ws) // 2]) if len(ws) >= 3 else None


def _join_pieces(boxes: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """A bush in front of the truck can cut it in two. Left apart, the front piece
    starts a new track that never came from the left, and the delivery is missed
    (12/29 13:04)."""
    out: list[tuple[int, int, int, int]] = []
    for cx, cy, w, h in sorted(boxes, key=lambda b: b[0] - b[2] / 2):
        if out:
            px, py, pw, ph = out[-1]
            l = min(px - pw / 2, cx - w / 2)
            r = max(px + pw / 2, cx + w / 2)
            if r - l <= MAX_JOINED_W and abs(cy - py) < 40:
                t, b = min(py - ph / 2, cy - h / 2), max(py + ph / 2, cy + h / 2)
                out[-1] = (int((l + r) / 2), int((t + b) / 2), int(r - l), int(b - t))
                continue
        out.append((cx, cy, w, h))
    return out


class MailTracker:
    """Feed it a frame a second. Returns the Track that just completed a stop at
    our mailbox, else None. `on_done(track)` sees every finished track."""

    def __init__(self, stops: Stops, A=None, on_done=None):
        self.stops = stops
        self.A = A                       # reference px -> frame px; None = camera hasn't moved
        self.on_done = on_done
        self.buf: deque = deque(maxlen=BG_FRAMES)
        self.bg = None
        self.last_bg = 0.0
        self.tracks: list[Track] = []

    def _strip(self, gray):
        import cv2
        import numpy as np
        if self.A is None:
            s = gray[Y0:Y1, X0:X1]
        else:
            M = np.array(self.A, np.float64)
            M[:, 2] += M[:, :2] @ np.array([X0, Y0], np.float64)
            s = cv2.warpAffine(gray, M, (X1 - X0, Y1 - Y0),
                               flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
        return cv2.GaussianBlur(s, (3, 3), 0)

    def _vehicles(self, s) -> list[tuple[int, int, int, int]]:
        import cv2
        import numpy as np
        m = (cv2.absdiff(s, self.bg) > DIFF_PIX).astype(np.uint8)
        if m.mean() > MAX_CHANGED:
            return []
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 15), np.uint8))
        n, _, st, _ = cv2.connectedComponentsWithStats(m)
        out = []
        for x, y, w, h, a in st[1:n]:
            cx, cy = int(x + w / 2 + X0), int(y + h / 2 + Y0)
            if (a >= MIN_AREA and MIN_W <= w <= MAX_W and MIN_H <= h <= MAX_H
                    and abs(cy - np.interp(cx, ROAD_X, ROAD_Y)) < ROAD_TOL):
                out.append((cx, cy, int(w), int(h)))
        return _join_pieces(out)

    def feed(self, now: float, gray, jpg: bytes) -> Track | None:
        import numpy as np
        s = self._strip(gray)
        hits = self._vehicles(s) if self.bg is not None else []
        if now - self.last_bg >= BG_EVERY_S:
            self.last_bg = now
            self.buf.append(s)
            if len(self.buf) >= BG_MIN and (self.bg is None or len(self.buf) % 2 == 0):
                self.bg = np.median(np.stack(self.buf), axis=0).astype(np.uint8)
        fired = None
        for cx, cy, w, h in hits:
            best = None
            for tr in self.tracks:
                t, x, y = tr.pts[-1][:3]
                if t < now and abs(cx - x) < MAX_SPEED * (now - t) + 40 and abs(cy - y) < 40:
                    if best is None or abs(cx - x) < abs(cx - best.pts[-1][1]):
                        best = tr
            if best is None:
                best = Track(self.stops)
                self.tracks.append(best)
            best.pts.append((now, cx, cy, w, h))
            self._keep_view(best, now, cx, cy, jpg)
            if not best.fired and best.stop_seconds() >= STOP_SECONDS:
                best.fired = True
                fired = best
        for tr in [t for t in self.tracks if now - t.pts[-1][0] > TRACK_GAP_S]:
            self.tracks.remove(tr)
            if self.on_done:
                self.on_done(tr)
        return fired

    @staticmethod
    def _keep_view(tr: Track, now, cx, cy, jpg) -> None:
        """The clearest frame in the open, and the latest at the mailbox."""
        off = abs(cx - VIEW_X)
        if off < OPEN_TOL and ("open" not in tr.views or off < tr.views["open"][0]):
            tr.views["open"] = (off, now, jpg, (cx, cy))
        if off <= NEAR_TOL and (len(tr.near) < NEAR_KEEP or off < tr.near[-1][0]):
            tr.near = sorted([*tr.near, (off, now, jpg, (cx, cy), tr.pts[-1][3])],
                             key=lambda v: v[0])[:NEAR_KEEP]
        if tr.stops.lo <= cx <= tr.stops.hi:
            tr.views["stop"] = (0, now, jpg, (cx, cy))


# --- What is it? ---------------------------------------------------------------

def crops(tr: Track, A=None) -> list[bytes]:
    """Enlarged pictures of the vehicle: in the open first, then at the mailbox."""
    import cv2
    import numpy as np
    out = []
    for key in ("open", "stop"):
        if key not in tr.views:
            continue
        _, _, jpg, (cx, cy) = tr.views[key]
        img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            continue
        if A is not None:
            cx, cy = (int(v) for v in np.array(A) @ np.array([cx, cy, 1.0]))
        h, w = img.shape[:2]
        c = img[max(0, cy - 60):min(h, cy + 60), max(0, cx - 90):min(w, cx + 90)]
        ok, buf = cv2.imencode(".jpg", cv2.resize(c, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC),
                               [cv2.IMWRITE_JPEG_QUALITY, 92])
        if ok:
            out.append(buf.tobytes())
    return out


def long_views(tr: Track, n: int = 3) -> list[tuple]:
    """The pictures nearest the open that show all of a van or truck: half of one
    behind a bush is measured short and its middle is off."""
    full = 0.8 * (tr.width() or 0)
    return [v for v in tr.near if v[4] >= full][:n]


def long_crops(tr: Track, A=None) -> list[bytes]:
    import cv2
    import numpy as np
    out = []
    for _, _, jpg, (cx, cy), _ in long_views(tr):
        img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            continue
        if A is not None:
            cx, cy = (int(v) for v in np.array(A) @ np.array([cx, cy, 1.0]))
        c = img[max(0, cy - 60):cy + 60, max(0, cx - 110):cx + 110]
        ok, buf = cv2.imencode(".jpg", cv2.resize(c, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC),
                               [cv2.IMWRITE_JPEG_QUALITY, 92])
        if ok:
            out.append(buf.tobytes())
    return out


def photo(tr: Track, A=None) -> bytes | None:
    """The vehicle and its surroundings, for the delivery log."""
    import cv2
    import numpy as np
    view = (tr.views.get("stop") if tr.fired else None) or \
        next(iter(long_views(tr)), None) or tr.views.get("open")
    img = cv2.imdecode(np.frombuffer(view[2], np.uint8), cv2.IMREAD_COLOR) if view else None
    if img is None:
        return None
    cx, cy = view[3]
    if A is not None:
        cx, cy = (int(v) for v in np.array(A) @ np.array([cx, cy, 1.0]))
    y, x = max(0, cy - 90), max(0, cx - 160)
    ok, buf = cv2.imencode(".jpg", img[y:y + 180, x:x + 320], [cv2.IMWRITE_JPEG_QUALITY, 90])
    return buf.tobytes() if ok else None


def identify(photos: list[bytes], timeout: float = 90.0, prompt: str = _PROMPT,
             schema: dict = _SCHEMA) -> dict:
    """Ask the vision model whether it's the mail truck (or, with the carrier
    prompt, whose vehicle it is). Raises on any failure."""
    import httpx
    resp = httpx.post(
        f"{delegated.SERVICE_DELEGATOR_URL}/api/ask",
        json={"task": "vehicle-detector", "project": "smart-home", "prompt": prompt,
              "images": [base64.standard_b64encode(p).decode("ascii") for p in photos],
              "json_schema": schema},
        timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(f"delegator returned HTTP {resp.status_code}: {resp.text[:200]}")
    data = json.loads(resp.json().get("text") or "")
    if missing := [k for k in schema["required"] if k not in data]:
        raise RuntimeError(f"model answer is missing {', '.join(missing)}: {data}")
    return data


def is_mail(res: dict) -> bool:
    return bool(res["is_usps_mail_truck"]) and res.get("carrier") == "USPS"


# --- The delivery log --------------------------------------------------------------

def is_pass(tr: Track) -> bool:
    """A vehicle worth asking the model about: it moved along the street and was
    seen in the open (cloud shadows and walkers mostly aren't)."""
    xs = [p[1] for p in tr.pts]
    return tr.fired or ("open" in tr.views and len(xs) >= 4 and max(xs) - min(xs) >= PASS_SPAN
                        and (tr.width() or 0) >= MIN_PASS_W)


def whose(tr: Track, A=None) -> tuple[str | None, str | None]:
    """(carrier or None, the model's description). Raises if the model fails.
    The vehicle's length decides which question is asked: the mail truck is short,
    every other carrier's van or truck is long (110+ px)."""
    if tr.mail is not None:
        return "USPS", tr.mail.get("description")
    small = (tr.width() or 0) <= MAX_TRUCK_W
    photos = crops(tr, A)[:1] if small else long_crops(tr, A)
    if not photos:
        raise RuntimeError("no usable picture of the vehicle")
    if small:
        res = identify(photos)
        return ("USPS" if is_mail(res) else None), res.get("description")
    res = identify(photos, prompt=_CARRIER_PROMPT, schema=_CARRIER_SCHEMA)
    carrier = res["carrier"]
    return (None if carrier in ("none", "USPS") else carrier), res["description"]


def log_visit(conn, tr: Track, A=None, log=print) -> int | None:
    """Put a vehicle that's out of sight in the delivery log, if it was a delivery
    vehicle. Raises if the model fails."""
    carrier, notes = whose(tr, A)
    if carrier is None:
        return None
    stop, right = tr.stop_seconds(), tr.rightward()
    delivered = carrier == "USPS" and stop >= STOP_SECONDS
    if stop >= STOP_SECONDS:
        place = f"Stopped at your mailbox for about {stop:.0f} seconds"
    elif not right:
        place = "Went by the other way, along the far side of the street"
    elif tr.neighbor_seconds() >= STOP_SECONDS:
        place = "Slowed or stopped at your neighbor's mailbox, then drove past yours"
    else:
        place = "Drove past your mailbox without stopping"
    (t0, x0, *_), (t1, x1, *_) = tr.pts[0], tr.pts[-1]
    mid = lambda x: EDGE_X[0] < x < EDGE_X[1]
    st = _deliveries.stamp
    did = _deliveries.record(
        conn, started=st(t0), ended=st(t1), carrier=carrier, delivered=delivered, place=place,
        stopped_at=st(tr.stopped_at) if stop >= STOP_SECONDS else None,
        direction="right" if right else "left", notes=notes, photo=photo(tr, A),
        clip_start=st(t0 - (CLIP_PRE_MID if mid(x0) else CLIP_PRE)),
        clip_end=st(t1 + (CLIP_POST_MID if mid(x1) else CLIP_POST)))
    log(f"[deliveries] {carrier} at {st(t0)}: {'delivered' if delivered else 'no delivery'} -- "
        f"{place} (delivery {did})")
    return did


# --- Live ------------------------------------------------------------------------

def judge(tr: Track, A=None, log=print) -> dict | None:
    """The model's answer if it's the mail truck, else None. Raises if the model fails."""
    width = tr.width()
    if width is not None and width > MAX_TRUCK_W:
        log(f"[mail] vehicle stopped at the mailbox: too long for the mail truck ({width:.0f} px)")
        return None
    photos = crops(tr, A)
    if not photos:
        raise RuntimeError("no usable picture of the vehicle")
    res = identify(photos[:1])          # the clearest: in the open if it was seen there
    log(f"[mail] vehicle stopped at the mailbox: {res.get('carrier')}, "
        f"mail truck={res['is_usps_mail_truck']}: {res.get('description')!r}")
    return res if is_mail(res) else None


class MailWatch:
    """The live watcher: feed() is called with every frame and returns at once;
    the model call and the chime happen on a worker thread."""

    def __init__(self, db_path: str, cam: dict, log=print):
        self.db_path, self.log = db_path, log
        self.camera = cam["name"]
        self.A = cam.get("alignment_A")
        self.tracker = MailTracker(load_stops(log), self.A, self._done)
        self.last_chime = 0.0
        self.last_log_error = 0.0
        self.jobs: queue.PriorityQueue = queue.PriorityQueue()   # the chime goes first
        self.seq = itertools.count()
        threading.Thread(target=self._worker, name="mail-worker", daemon=True).start()
        log(f"[mail] watching {self.camera} for the mail truck stopping at our mailbox "
            f"(truck's middle at x {self.tracker.stops.lo:.0f}-{self.tracker.stops.hi:.0f}, "
            f"coming from {self.tracker.stops.came_from:.0f} or further left)")

    def feed(self, now: float, gray, jpg: bytes) -> None:
        tr = self.tracker.feed(now, gray, jpg)
        if tr is not None:
            self.jobs.put((0, next(self.seq), now, tr))

    def _done(self, tr: Track) -> None:
        """The vehicle is out of sight: queue it for the delivery log. Slow
        drive-pasts are also printed, so a missed delivery can be looked into."""
        if is_pass(tr):
            self.jobs.put((1, next(self.seq), tr.pts[-1][0], tr))
        xs = [p[1] for p in tr.pts]
        secs = tr.pts[-1][0] - tr.pts[0][0]
        if not tr.fired and xs[-1] - min(xs) > 350 and secs >= 8:
            self.log(f"[mail] slow vehicle went past without stopping at our mailbox "
                     f"({secs:.0f}s in view, {tr.neighbor_seconds():.0f}s at the neighbour's, "
                     f"{tr.stop_seconds():.0f}s at ours)")

    def _worker(self) -> None:
        conn = open_db(self.db_path)
        while True:
            stage, _, now, tr = self.jobs.get()
            try:
                if stage == 0:
                    tr.mail = judge(tr, self.A, self.log)
                    if tr.mail is not None:
                        self._chime(now)
                else:
                    log_visit(conn, tr, self.A, self.log)
            except Exception as e:         # keep watching; tell the user
                conn.rollback()
                what = "check" if stage == 0 else "delivery log"
                self.log(f"[mail] {what} failed: {type(e).__name__}: {e}")
                if stage == 0:
                    _push.send_notification(
                        "Mail chime error", "A vehicle stopped at the mailbox, but it couldn't be "
                        f"checked: {type(e).__name__}: {e}", thread_id="mail")
                elif now - self.last_log_error > LOG_ERROR_EVERY_S:
                    self.last_log_error = now
                    _push.send_notification(
                        "Delivery log error", "A passing vehicle couldn't be checked, so a "
                        f"delivery may be missing from the log: {type(e).__name__}: {e}",
                        thread_id="mail")

    def _chime(self, now: float) -> None:
        if now - self.last_chime < COOLDOWN_S:
            self.log("[mail] same delivery as the last chime; not repeated")
            return
        self.last_chime = now
        _speaker.play_async(SOUND, self.log)
        self.log(f"[mail] mail delivered at {_deliveries.stamp(now - STOP_SECONDS)}")


# --- Replay (testing on recorded footage) ------------------------------------------

def replay(clip: str, start: str | None = None, seek: float = 0.0, seconds: float | None = None,
           chime: bool = False, conn=None, log=print) -> int:
    """Run a recording through the same tracker and model at the live 1 fps.
    Returns the number of mail deliveries. `chime` plays the sound. With conn (and
    start), the delivery vehicles go in the delivery log; otherwise nothing is saved."""
    import cv2
    from smart_home import zone_align as _za
    cap = cv2.VideoCapture(clip)
    if not cap.isOpened():
        raise RuntimeError(f"could not open {clip}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
    if seek:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(seek * fps))
    t0 = datetime.datetime.fromisoformat(start).timestamp() if start else 0.0
    if conn is not None and not start:
        raise ValueError("saving to the delivery log needs the clip's start time")
    step, i, n, tracker, A = max(1, round(fps)), 0, 0, None, None
    done: list[Track] = []
    while seconds is None or i < seconds * fps:
        if not cap.grab():
            break
        if i % step == 0:
            ok, img = cap.retrieve()
            if not ok:
                break
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            if tracker is None:
                est = _za.estimate(_za.reference_gray(CAMERA), gray)
                if not est["ok"]:
                    raise RuntimeError(f"can't line the clip up with the zones: {est['why']}")
                A = est["A"] if _za.differs(est["A"], _za.IDENTITY) else None
                tracker = MailTracker(load_stops(log), A, done.append)
            jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()
            now = t0 + seek + i / fps
            tr = tracker.feed(now, gray, jpg)
            if tr is not None:
                when = (datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
                        if start else f"{now:.0f}s")
                log(f"[mail] stop at the mailbox at {when}")
                tr.mail = judge(tr, A, log)
                if tr.mail:
                    n += 1
                    log("[mail] -> MAIL DELIVERY")
                    if chime:
                        _speaker.play(SOUND, log)
        i += 1
    if conn is not None and tracker is not None:
        for tr in done + tracker.tracks:
            if is_pass(tr):
                log_visit(conn, tr, A, log)
    return n
