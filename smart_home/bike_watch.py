"""Bike rides: close the garage door behind the user, and open it again when the
same rider comes back.

Fed every window-camera frame by driveway_alert.watch (1 fps), like GarageAuto.

Leaving: only looked for while a garage door is open (or was moments ago). The
vision model must see a cyclist in what moved on the driveway, and the rider
must then go out of the top of the driveway (by the mailbox). The door that
opened last is closed, and a 'left' vehicle_event is logged for 'bike' with the
rider's clothes, helmet and bike colours. Photos of the rider are kept.

Returning: only while the bike is away, in daylight. Every new picture costs the
model ~5 s, about half the ride down the driveway, so whatever moves down it is
first followed by pixels alone; once it's well onto the driveway the model gets
one picture, the departure photos beside the arriving rider. Only if it says
that's the same rider is that same door opened.

State is in STATE_FILE so a service restart mid-ride doesn't lose it.
Deleting that file (the "Bike returned" button on /vehicles does) ends the ride
without opening anything.
"""
from __future__ import annotations

import base64
import datetime
import json
import threading
import time
from collections import deque
from pathlib import Path

from smart_home import garage as _garage
from smart_home import push as _push

SNAP_DIR = Path.home() / "camera-recordings" / "bike"
STATE_FILE = SNAP_DIR / "state.json"
VEHICLE = "bike"
BY_HAND_NOTE = "marked returned by hand"    # the "Bike returned" button on /vehicles

DOOR_POLL_S     = 3
DOOR_OPEN_MAX_S = 1200    # a door that opened longer ago than this isn't for this ride
DOOR_SHUT_S     = 90      # still look for the rider this long after the door shut
PIX             = 22      # gray-level change that counts a pixel as moving
MIN_BLOB        = 12      # moving pixels (quarter-size frame) in the biggest blob
TOP_MARGIN      = 0.02    # this close to the top of the driveway counts as out
GONE_S          = 4       # nothing moving for this long after that = gone past the mailbox
TRACK_LOST_S    = 90      # a rider not seen this long went back in
HEAT_RATE       = 0.005   # how fast a pixel is learned to be always moving (grass in wind)
HEAT_MAX        = 0.07    # pixels moving more than about this share of the time are ignored
ARRIVE_START_Y  = 0.53    # a returning rider first shows up above this line
ARRIVE_LOST_S   = 5
RETURN_MIN_Y    = 0.50    # the rider must be this far down our driveway: close enough to compare
HORIZON_Y       = 0.42    # where things on the driveway shrink to nothing
FAST_TRIES      = 40      # after this many frames without a cyclist (wind, shadows),
SLOW_TRY_S      = 3       # only ask the model this often
REARM_S         = 120     # quiet period after a ride starts or ends
MIN_AWAY_S      = 60
MAX_AWAY_S      = 12 * 3600

# Confirmed cyclist sightings, so garage_auto doesn't credit the ride to a car.
_sightings: deque = deque(maxlen=500)


def rode_between(lo: float, hi: float) -> bool:
    return any(lo <= t <= hi for t in list(_sightings))


_LOOK = {
    "type": "object",
    "properties": {
        "cyclist": {"type": "boolean"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "coat_color": {"type": "string"},
        "pants_color": {"type": "string"},
        "helmet_color": {"type": "string"},
        "bike_color": {"type": "string"},
    },
    "required": ["cyclist", "confidence", "coat_color", "pants_color", "helmet_color", "bike_color"],
}
_LOOK_PROMPT = (
    "This is a crop from a security camera looking at a home's dirt driveway. Is there a person "
    "riding or pushing a bicycle? A person on foot without a bicycle, a car, a shadow or a bush is "
    "not a cyclist. If there is one, give the color of their coat or top, their pants, their helmet "
    "and the bicycle; write 'unclear' for anything you can't see. Answer in JSON.")
_SAME = {
    "type": "object",
    "properties": {
        "right_is_cyclist": {"type": "boolean"},
        "coat_color": {"type": "string"},
        "pants_color": {"type": "string"},
        "helmet_color": {"type": "string"},
        "bike_color": {"type": "string"},
        "same_rider": {"type": "boolean"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string"},
    },
    "required": ["right_is_cyclist", "coat_color", "pants_color", "helmet_color", "bike_color",
                 "same_rider", "confidence", "reason"],
}
_SAME_PROMPT = (
    "Three security-camera pictures side by side. LEFT and MIDDLE: a cyclist leaving home earlier "
    "today, wearing: {wearing}. RIGHT: whatever is coming up the driveway now. Look only at the "
    "RIGHT picture first: is there a person on a bicycle in it, and what color are THEIR coat, "
    "pants, helmet and bicycle ('unclear' if you can't see)? Then decide if it is the same rider in "
    "the same clothes. A different coat color means it is NOT the same rider. Ignore pose, "
    "direction, size and lighting. Keep the reason under 15 words. Answer in JSON.")


def _ask(images: list[bytes], prompt: str, schema: dict) -> dict:
    import httpx
    from smart_home import delegated
    r = httpx.post(f"{delegated.SERVICE_DELEGATOR_URL}/api/ask", timeout=60.0, json={
        "task": "vehicle-detector", "project": "smart-home", "prompt": prompt,
        "images": [base64.standard_b64encode(i).decode("ascii") for i in images],
        "json_schema": schema})
    body = r.json()
    if r.status_code != 200:
        raise RuntimeError(body.get("error") or f"delegator returned HTTP {r.status_code}")
    return json.loads(body.get("text") or "")


def describe(look: dict) -> str:
    return ", ".join(f"{k} {look.get(k + '_color') or 'unclear'}"
                     for k in ("coat", "pants", "helmet", "bike"))


def _ts(t: float) -> str:
    return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


class BikeWatch:
    def __init__(self, db_path: str, cam: dict, log=print, act: bool = True):
        from smart_home.driveway_alert import _zone
        self.db_path, self.cam, self.log, self.act = db_path, cam, log, act
        self.polys = [z for n in ("garage_approach", "driveway", "alert") if (z := _zone(cam, n))]
        drive = _zone(cam, "driveway")
        self.top = min(y for _, y in drive) if drive else None
        if self.top is None:
            log(f"[bike] camera {cam['name']!r} has no 'driveway' zone; bike watch is off")
        self.mask = self.prev = self.heat = None
        self.doors: dict[str, dict] = {}
        self.quiet_until = 0.0
        self.night = False
        self.lock = threading.Lock()
        self._reset()
        self.state = self._load()
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        if act:
            threading.Thread(target=self._poll_doors, name="bike-doors", daemon=True).start()
            log("[bike] watching for bike rides" + (
                f"; bike is away since {self.state['left']}, door {self.state['door']}"
                if self.state else ""))

    def _reset(self) -> None:
        self.pass_id = getattr(self, "pass_id", 0) + 1
        self.track: list[tuple[float, float, float]] = []      # the confirmed rider: (t, x, feet y)
        self.queue: deque = deque(maxlen=6)
        self.looks: list[dict] = []
        self.arriving: list[list] = []     # tracks coming down: [[(t, x, feet y), ...], ...]
        self.tries = 0
        self.last_try = 0.0
        self.asking = False

    def _load(self) -> dict | None:
        try:
            return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else None
        except (OSError, ValueError) as e:
            self.log(f"[bike] can't read {STATE_FILE}: {e}")
            _push.send_notification("Bike watch error", f"Can't read the saved ride: {e}")
            return None

    # --- doors ---
    def _poll_doors(self) -> None:
        bad = set()
        while True:
            for g in _garage.load_config():
                n = g["name"]
                try:
                    closed = _garage.get_status(g["ip"])["door_closed"]
                    bad.discard(n)
                except Exception as e:
                    if n not in bad:
                        self.log(f"[bike] can't read door '{n}': {type(e).__name__}: {e}")
                        bad.add(n)
                    continue
                d = self.doors.setdefault(n, {"opened": 0.0, "shut": 0.0, "closed": None})
                if closed is False and d["closed"] is not False:
                    d["opened"] = time.time()
                elif closed is True and d["closed"] is False:
                    d["shut"] = time.time()
                if closed is not None:
                    d["closed"] = closed
            time.sleep(DOOR_POLL_S)

    def _ride_door(self, now: float) -> str | None:
        """The door that opened last, if it could be for a ride starting now."""
        c = [(d["opened"], n) for n, d in list(self.doors.items())
             if now - d["opened"] <= DOOR_OPEN_MAX_S
             and (d["closed"] is False or now - d["shut"] <= DOOR_SHUT_S)]
        return max(c)[1] if c else None

    # --- frames ---
    def _blobs(self, gray) -> list:
        """[(x, feet y, box), ...] of what's moving on the driveway, normalized,
        biggest for its distance first. Grass that keeps swaying is ignored."""
        import cv2
        import numpy as np
        small = cv2.resize(gray, (gray.shape[1] // 4, gray.shape[0] // 4), interpolation=cv2.INTER_AREA)
        h, w = small.shape
        if self.mask is None:
            m = np.zeros((h, w), np.uint8)
            for p in self.polys:
                cv2.fillPoly(m, [np.array([[int(x * w), int(y * h)] for x, y in p], np.int32)], 1)
            self.mask = cv2.dilate(m, np.ones((9, 9), np.uint8))
            self.heat = np.zeros((h, w), np.float32)
        prev, self.prev = self.prev, small
        if prev is None:
            return []
        d = ((cv2.absdiff(small, prev) > PIX) & (self.mask > 0)).astype(np.uint8)
        always = self.heat > HEAT_MAX
        near = cv2.dilate(d, np.ones((5, 5), np.uint8))
        self.heat += HEAT_RATE * (near - self.heat)
        d[always] = 0
        n, lab = cv2.connectedComponents(cv2.dilate(d, np.ones((7, 7), np.uint8)))
        counts = np.bincount(lab[d > 0], minlength=n)
        out = []
        for k in range(1, n):
            if counts[k] < MIN_BLOB:
                continue
            ys, xs = np.nonzero((lab == k) & (d > 0))
            feet = float(ys.max()) / h
            out.append((counts[k] / max(0.02, feet - HORIZON_Y) ** 2,
                        (float(xs.mean()) / w, feet,
                         (float(xs.min()) / w, float(ys.min()) / h, float(xs.max()) / w, feet))))
        return [b for _, b in sorted(out, key=lambda o: -o[0])[:4]]

    def _follow(self, now: float, blobs: list, track: list):
        """The blob that continues a track, if any."""
        t, x, y = track[-1]
        reach = (0.04 + 0.3 * max(0.0, y - HORIZON_Y)) * min(4.0, max(1.0, now - t))
        near = [(((b[0] - x) ** 2 + (b[1] - y) ** 2) ** 0.5, b) for b in blobs]
        near = [n for n in near if n[0] <= reach]
        return min(near, key=lambda n: n[0])[1] if near else None

    def _crop(self, jpg: bytes, box) -> bytes:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        H, W = img.shape[:2]
        x0, y0, x1, y1 = box[0] * W, box[1] * H, box[2] * W, box[3] * H
        side = min(H, max(200, 1.5 * max(x1 - x0, y1 - y0)))
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2 - side * 0.08
        a, b = int(min(max(0, cx - side / 2), W - side)), int(min(max(0, cy - side / 2), H - side))
        c = img[b:b + int(side), a:a + int(side)]
        # Always 640: bigger crops took the model 5-9 s instead of 1 s.
        c = cv2.resize(c, (640, 640), interpolation=cv2.INTER_CUBIC if side < 640 else cv2.INTER_AREA)
        return cv2.imencode(".jpg", c, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes()

    def feed(self, now: float, gray, jpg: bytes) -> None:
        if self.top is None:
            return
        from smart_home.driveway_alert import is_night
        blobs = self._blobs(gray)
        if not blobs and not self.track:
            self.night = is_night(self.cam, gray)
        if self.night or now < self.quiet_until:
            return
        if self.act and self.state and not STATE_FILE.exists():
            # Ended by hand: the bike came home another way (e.g. in the truck).
            self.log("[bike] ride ended by hand; the door won't be opened for it")
            self.state = None
        away = self.state
        door = away["door"] if away else self._ride_door(now)
        if door is None or (away and now - away["at"] < MIN_AWAY_S):
            if self.track or self.tries:
                self._reset()
            return
        if away and now - away["at"] > MAX_AWAY_S:
            self.log("[bike] away too long; the door won't be opened automatically")
            _push.send_notification("Bike ride timed out",
                                    "The garage door won't open by itself for this ride any more")
            self._save(None)
            return
        if away:
            self._watch_return(now, blobs, jpg, away)
            return
        if self.track:
            b = self._follow(now, blobs, self.track)
            if b is not None:
                self.track.append((now, b[0], b[1]))
            elif now - self.track[-1][0] > TRACK_LOST_S:
                self.log("[bike] lost sight of the rider; starting over")
                self._reset()
                return
        else:
            b = blobs[0] if blobs else None
            if b is None and self.tries and now - self.last_try > 30:
                self.tries = 0
        if b is not None and (self.track or self.tries < FAST_TRIES or now - self.last_try >= SLOW_TRY_S):
            self.queue.append((now, b, jpg))
        if self.queue and not self.asking:
            self.asking = True
            item = self.queue[-1]
            self.queue.clear()
            self.tries += 1
            self.last_try = now
            threading.Thread(target=self._look, args=(self.pass_id, item),
                             name="bike-look", daemon=True).start()
        if self.track:
            t, _, y = self.track[-1]
            went_up = max(p[2] for p in self.track) - y > 0.03
            near_top = y <= self.top + TOP_MARGIN + 0.03 and now - t >= GONE_S
            # A rider far up the driveway can get too small to see before the top.
            faded = y <= self.top + 0.09 and now - t >= 3 * GONE_S
            if went_up and (near_top or faded):
                self._leave(door)

    def _watch_return(self, now: float, blobs: list, jpg: bytes, away: dict) -> None:
        self.arriving = [t for t in self.arriving if now - t[-1][0] <= ARRIVE_LOST_S]
        for tr in self.arriving:
            b = self._follow(now, blobs, tr)
            if b is None:
                continue
            blobs = [x for x in blobs if x is not b]
            tr.append((now, b[0], b[1]))
            if (len(tr) >= 3 and b[1] >= RETURN_MIN_Y and b[1] - min(p[2] for p in tr) > 0.02
                    and not self.asking):
                self.asking = True
                threading.Thread(target=self._compare, args=(now, b, jpg, away),
                                 name="bike-compare", daemon=True).start()
        self.arriving += [[(now, b[0], b[1])] for b in blobs if b[1] <= ARRIVE_START_Y]

    # --- model ---
    def _look(self, pass_id: int, item) -> None:
        t, b, jpg = item
        try:
            img = self._crop(jpg, b[2])
            look = _ask([img], _LOOK_PROMPT, _LOOK)
            yes = bool(look["cyclist"]) and look["confidence"] != "low"
            tag = "cyclist" if yes else "no"
            (SNAP_DIR / f"{datetime.datetime.fromtimestamp(t):%Y%m%d-%H%M%S}-{tag}.jpg").write_bytes(img)
            self.log(f"[bike] {_ts(t)} ({b[0]:.2f}, {b[1]:.2f}): "
                     + (f"cyclist ({look['confidence']}): {describe(look)}" if yes else "not a cyclist"))
            if not yes or pass_id != self.pass_id:
                return
            _sightings.append(t)
            look.update(t=t, y=b[1], img=img)
            self.looks.append(look)
            if not self.track or t > self.track[-1][0]:
                self.track.append((t, b[0], b[1]))
        except Exception as e:                # keep watching; tell the user once per pass
            self.log(f"[bike] model check failed: {type(e).__name__}: {e}")
            if self.tries <= 1:
                _push.send_notification("Bike watch error", f"{type(e).__name__}: {e}")
        finally:
            if pass_id == self.pass_id:
                self.asking = False

    def _compare(self, t: float, b, jpg: bytes, away: dict) -> None:
        import cv2
        import numpy as np
        try:
            img = self._crop(jpg, b[2])
            refs = [Path(p).read_bytes() for p in away["photos"]]
            refs = (refs * 2)[:2]
            row = [cv2.resize(cv2.imdecode(np.frombuffer(x, np.uint8), cv2.IMREAD_COLOR), (512, 512),
                              interpolation=cv2.INTER_AREA) for x in refs + [img]]
            sheet = cv2.imencode(".jpg", np.hstack(row), [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes()
            (SNAP_DIR / f"{datetime.datetime.fromtimestamp(t):%Y%m%d-%H%M%S}-arriving.jpg").write_bytes(sheet)
            res = _ask([sheet], _SAME_PROMPT.format(wearing=away["wearing"]), _SAME)
            same = res["right_is_cyclist"] and res["same_rider"] and res["confidence"] != "low"
            self.log(f"[bike] {_ts(t)} ({b[0]:.2f}, {b[1]:.2f}) "
                     f"{'same rider' if same else 'NOT the rider'} ({res['confidence']}, cyclist "
                     f"{res['right_is_cyclist']}): {describe(res)}; {res['reason'][:160]}")
            if same:
                self._return(dict(res, t=t), res, away)
        except Exception as e:                # keep watching; surface it
            self.log(f"[bike] return check failed: {type(e).__name__}: {e}")
            _push.send_notification("Bike return check failed", f"{type(e).__name__}: {e}")
        finally:
            self.asking = False

    # --- acting ---
    def _save(self, state: dict | None) -> None:
        if self.act and state is not None:
            STATE_FILE.write_text(json.dumps(state, indent=2))
        self.state = state
        if self.act and state is None:
            STATE_FILE.unlink(missing_ok=True)

    def _event(self, event: str, ts: str, notes: str) -> None:
        from smart_home.db import open_db
        conn = open_db(self.db_path)
        try:
            conn.execute("INSERT INTO vehicle_events (ts, camera, zone, vehicle, event, vehicle_type, notes) "
                         "VALUES (?,?,?,?,?,?,?)",
                         (ts, self.cam["name"], "driveway", VEHICLE, event, "bicycle", notes))
            conn.commit()
        finally:
            conn.close()

    def _leave(self, door: str) -> None:
        start, best = self.track[0][0], sorted(self.looks, key=lambda k: -k["y"])[:2]
        self._reset()
        self.quiet_until = time.time() + REARM_S if self.act else 0.0
        wearing = describe(best[0])
        self.log(f"[bike] bike leaving at {_ts(start)} via '{door}'; {wearing}")
        if not self.act:
            self.decision = ("left", door, wearing)
            return
        threading.Thread(target=self._leave_job, args=(door, start, best, wearing),
                         name="bike-leave", daemon=True).start()

    def _leave_job(self, door: str, start: float, best: list[dict], wearing: str) -> None:
        from smart_home.garage_auto import close_if_open
        close = threading.Thread(target=close_if_open, args=(door, "bike leaving", self.log))
        close.start()                         # first: nothing below may hold up the door
        try:
            photos = []
            for i, k in enumerate(best):
                p = SNAP_DIR / f"ride-{datetime.datetime.fromtimestamp(start):%Y%m%d-%H%M%S}-{i}.jpg"
                p.write_bytes(k["img"])
                photos.append(str(p))
            self._save({"at": time.time(), "left": _ts(start), "door": door,
                        "wearing": wearing, "photos": photos})
            self._event("left", _ts(start), f"bike leaving: {wearing}; {door}")
        except Exception as e:
            self.log(f"[bike] couldn't record the ride: {type(e).__name__}: {e}")
            _push.send_notification("Bike ride not recorded", f"{type(e).__name__}: {e}")
        close.join()

    def _return(self, look: dict, res: dict, away: dict) -> None:
        with self.lock:
            if self.state is not away:
                return                        # already handled
            door = away["door"]
            if not self.act:
                self.decision = ("returned", door, res["reason"])
                self.state = None
                return
            g = next((g for g in _garage.load_config() if g["name"] == door), None)
            if g is None:
                raise RuntimeError(f"no garage named {door!r} in garages.json")
            if _garage.get_status(g["ip"])["door_closed"] is True:
                _garage.trigger(g["ip"], g.get("pulse_seconds", 0.5))
                did = f"opened {door}"
            else:
                did = f"{door} was already open"
            self._save(None)
            self.quiet_until = time.time() + REARM_S
        self.log(f"[bike] bike returned: {did}")
        _push.send_notification("Welcome back", f"Bike returned -- {did}")
        self._event("returned", _ts(look["t"]),
                    f"bike returning: {describe(look)}; {did}; {res['reason'][:200]}")


def replay(clip: str, start: str, door: str = "small-garage-door", log=print) -> "BikeWatch":
    """Run a recording through the departure check without touching a door."""
    import cv2
    from smart_home import camera as _camera
    from smart_home import zone_align as _za
    cam = _za.aligned_cam(next(c for c in _camera.load_config() if c["name"] == "window"))
    bw = BikeWatch(":memory:", cam, log, act=False)
    bw._ride_door = lambda now: door
    bw.decision = None
    t0 = datetime.datetime.strptime(start, "%Y-%m-%d %H:%M:%S").timestamp()
    cap, last = cv2.VideoCapture(clip), -1.0
    while True:
        ok, f = cap.read()
        if not ok:
            return bw
        t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
        if t - last < 1.0:
            continue
        last = t
        bw.feed(t0 + t, cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), cv2.imencode(".jpg", f)[1].tobytes())
        while bw.asking:
            time.sleep(0.02)
