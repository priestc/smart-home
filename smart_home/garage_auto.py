"""Camera-based garage automation: close a car's door after it drives off, and
open it again when the window camera sees THAT car coming back.

Replaces the iPhone-presence auto open/close (removed 12/14: a stale
"re-open on return" flag opened the big door when the user left in the DB11).

Each garage car is tied to one door (DB11 -> small door, GV80 -> large door).

Departure -- runs on every *outbound* driveway episode (driveway_alert.py):
  * the car is the one whose door opened within DEPART_WINDOW_S before it
    (garage_events, written by the monitor's door poll); if none did, it
    wasn't a garage car (a visitor or the truck) and nothing happens;
  * if the truck detector logged the truck leaving at the same time, it was
    the truck, so nothing happens either;
  * otherwise the car is marked *away*, a 'left' vehicle_event is logged, and
    if its door is still open CLOSE_AFTER_S later the door is closed (verified,
    retried, push on failure).

Arrival -- watches the 'garage_approach' zone (the driveway past the stone
arch, where visitors rarely go). When something moves there AND some garage
car is away AND it's daylight, frames of the car's front are shown to the
vision model, which must name that same car with high confidence. Only then
is its door opened. If both cars are home, nothing can ever open. At night
the camera sees only headlight glare, so night auto-open is disabled (user,
12/14) -- the user opens the door themselves.

An away car whose door is opened by hand (a night return, or the remote) is
marked home, so a stale 'away' can never open a door later.
"""
from __future__ import annotations

import base64
import datetime
import json
import threading
import time
from pathlib import Path

from smart_home import garage as _garage
from smart_home import push as _push

_CONFIG_FILE = Path.home() / ".config" / "smart-home" / "garage_auto.json"
SNAP_DIR = Path.home() / "camera-recordings" / "garage-auto"

DEFAULT_CONFIG = {
    "enabled": True,
    "camera": "window",
    "zone": "garage_approach",
    # Region (x0, y0, x1, y1, normalized) shown to the model: the approach
    # zone plus room above it, so a car still crossing the arch line is whole.
    "id_crop": [0.06, 0.44, 0.62, 0.88],
    "cars": [
        {"car": "DB11", "door": "small-garage-door",
         "description": "Aston Martin DB11 -- a gray, low two-door sports coupe with "
                        "the wide Aston Martin grille and long hood"},
        {"car": "GV80", "door": "large-garage-door",
         "description": "Genesis GV80 -- a gray/silver large SUV with a big "
                        "shield-shaped crest grille and two thin parallel headlight bars"},
    ],
}

DEPART_WINDOW_S = 600    # the car's door must have opened this long before it drove off
CLOSE_AFTER_S   = 30     # then close its door if it's still open this long after
LEAVE_LOOKBACK_S = 120  # the car's door was open within this long before it drove off
TRUCK_WINDOW_S  = 90     # a truck 'left' event this close to the episode = it was the truck
VERIFY_EVERY_S  = 30
CLOSE_RETRIES   = 3
MOTION_PIX      = 25     # gray-level change that counts a pixel as moving
MOTION_TRIGGER  = 0.04   # fraction of zone pixels moving that starts an ID attempt
ID_TRIES        = 5      # frames tried per approach, ~1 s apart
ID_WINDOW_S     = 20     # give up identifying this long after motion started
REARM_S         = 60     # no new attempt this soon after one ended
# An arriving car first moves in at the zone's arch-side (top/right) edge; a
# departing one appears at the garage side (bottom-left). Measured 12/14:
# DB11 arrival first motion (0.42, 0.59), departure (0.12, 0.71).
ARRIVE_MIN_X    = 0.30
# Departures start at the far (garage) left: DB11 12/14 x=0.12, GV80 night
# 12/13 x=0.15. A neighbor's headlights sweeping the lot start mid-zone
# (x~0.39, y~0.73) and must count as neither.
DEPART_MAX_X    = 0.25
DEPART_LINK_S   = 60     # the garage-side motion must be this recent at the outbound episode
# Night (no front-of-car check possible): headlights past the arch AND an
# iPhone that left with the car just came home, within NIGHT_LINK_S of each
# other. The phone must have been away PHONE_MIN_AWAY_S (Wi-Fi blips at home
# last ~15 s) and come home within PHONE_BACK_WITHIN_S.
NIGHT_LINK_S        = 180
PHONE_MIN_AWAY_S    = 300
PHONE_BACK_WITHIN_S = 300
PHONE_LEFT_SLACK_S  = 300   # phone went away no earlier than this before the car was marked away
ARRIVE_MAX_Y    = 0.635


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if _CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(_CONFIG_FILE.read_text()))
        except (OSError, ValueError) as e:
            print(f"[garage-auto] ignoring unreadable {_CONFIG_FILE}: {e}")
    return cfg


def _now_str(epoch: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(time.time() if epoch is None else epoch
                                           ).strftime("%Y-%m-%d %H:%M:%S")


def _door(name: str) -> dict | None:
    return next((g for g in _garage.load_config() if g["name"] == name), None)


# --- car state --------------------------------------------------------------

def car_states(conn, cfg: dict) -> dict[str, dict]:
    rows = {r["car"]: dict(r) for r in conn.execute("SELECT * FROM garage_cars")}
    return {c["car"]: rows.get(c["car"], {"car": c["car"], "status": "home", "since": None,
                                          "door": c["door"], "detail": None})
            for c in cfg["cars"]}


def set_car(conn, car: str, door: str, status: str, detail: str, log=print) -> None:
    conn.execute(
        "INSERT INTO garage_cars (car, door, status, since, detail) VALUES (?,?,?,?,?) "
        "ON CONFLICT(car) DO UPDATE SET door=excluded.door, status=excluded.status, "
        "since=excluded.since, detail=excluded.detail",
        (car, door, status, _now_str(), detail))
    conn.commit()
    log(f"[garage-auto] {car} -> {status} ({detail})")


def _event(conn, car: str, event: str, ts: str, notes: str) -> None:
    conn.execute("INSERT INTO vehicle_events (ts, camera, zone, vehicle, event, vehicle_type, notes) "
                 "VALUES (?,?,?,?,?,?,?)", (ts, "window", "driveway", car, event, "car", notes))
    conn.commit()


# --- departure --------------------------------------------------------------

def _last_open(conn, door: str, since: str, until: str | None = None) -> str | None:
    r = conn.execute("SELECT MAX(ts) AS t FROM garage_events WHERE name=? AND state='open' "
                     "AND ts>=? AND ts<=?", (door, since, until or "9999")).fetchone()
    return r["t"] if r else None


def _open_until(conn, door: str, lo: str, hi: str) -> str | None:
    """When the door was last open during [lo, hi]: hi if it was open at hi,
    else the time it closed; None if it was shut throughout."""
    before = conn.execute("SELECT state FROM garage_events WHERE name=? AND ts<=? "
                          "ORDER BY ts DESC LIMIT 1", (door, lo)).fetchone()
    is_open = before is not None and before["state"] == "open"
    last = lo if is_open else None
    for r in conn.execute("SELECT ts, state FROM garage_events WHERE name=? AND ts>? AND ts<=? "
                          "ORDER BY ts", (door, lo, hi)):
        if r["state"] == "open":
            is_open = True
        elif is_open:
            is_open, last = False, r["ts"]
    return hi if is_open else last


def departing_car(conn, cfg: dict, ep_start: float, ep_end: float) -> tuple[dict | None, str]:
    """(car, why): the garage car that drove off in this outbound episode, if any.
    It's the car whose door was open most recently before it drove off (a
    door is polled every 15 s, and the user often shuts it right behind them),
    provided that door opened within DEPART_WINDOW_S."""
    lo, hi = _now_str(ep_start - LEAVE_LOOKBACK_S), _now_str(ep_start)
    since = _now_str(ep_start - DEPART_WINDOW_S)
    cands = []
    for c in cfg["cars"]:
        opened = _last_open(conn, c["door"], since, hi)
        until = _open_until(conn, c["door"], lo, hi)
        if opened and until:
            cands.append((until, opened, c))
    if not cands:
        return None, "no garage door was open just before"
    truck = conn.execute(
        "SELECT COALESCE(corrected_ts, ts) AS t FROM vehicle_events WHERE zone='truck' AND event='left' "
        "AND COALESCE(corrected_ts, ts) BETWEEN ? AND ?",
        (_now_str(ep_start - TRUCK_WINDOW_S), _now_str(ep_end + TRUCK_WINDOW_S))).fetchone()
    if truck:
        return None, f"the truck left at {truck['t']}"
    from smart_home import bike_watch
    if bike_watch.rode_between(ep_start - DEPART_LINK_S, ep_end):
        return None, "it was the bike"
    until, opened, car = max(cands, key=lambda x: x[0])
    why = f"{car['door']} opened {opened}, " + ("still open" if until == hi else f"closed {until}")
    others = [c["door"] for _, _, c in cands if c is not car]
    if others:
        why += f" (also open earlier: {', '.join(others)})"
    return car, why


def handle_departure(db_path: str, cfg: dict, ep_start: float, ep_end: float, log=print) -> None:
    """Run in its own thread: waits for the truck detector + the close delay."""
    from smart_home.db import open_db
    time.sleep(max(0.0, ep_end + CLOSE_AFTER_S - time.time()))
    conn = open_db(db_path)
    try:
        car, why = departing_car(conn, cfg, ep_start, ep_end)
        if car is None:
            log(f"[garage-auto] outbound {_now_str(ep_start)}: not a garage car ({why})")
            return
        if car_states(conn, cfg)[car["car"]]["status"] == "away":
            log(f"[garage-auto] outbound {_now_str(ep_start)}: {car['car']} already away ({why})")
            return
        set_car(conn, car["car"], car["door"], "away", f"left {_now_str(ep_start)}; {why}", log)
        _event(conn, car["car"], "left", _now_str(ep_start),
               f"garage-auto: outbound driveway episode; {why}")
        close_if_open(car["door"], f"{car['car']} left", log)
    finally:
        conn.close()


def close_if_open(door: str, reason: str, log=print) -> None:
    g = _door(door)
    if g is None:
        log(f"[garage-auto] no garage named {door!r} in garages.json; can't close it")
        _push.send_notification("Garage auto-close failed", f"No garage named '{door}' is configured")
        return
    try:
        if _garage.get_status(g["ip"]).get("door_closed") is not False:
            log(f"[garage-auto] '{door}' already closed ({reason})")
            return
        for attempt in range(CLOSE_RETRIES + 1):
            if attempt:
                log(f"[garage-auto] '{door}' still open -- retry {attempt}/{CLOSE_RETRIES}")
            else:
                log(f"[garage-auto] closing '{door}' ({reason})")
            _garage.trigger(g["ip"], g.get("pulse_seconds", 0.5))
            time.sleep(VERIFY_EVERY_S)
            if _garage.get_status(g["ip"]).get("door_closed") is True:
                log(f"[garage-auto] '{door}' verified closed")
                _push.send_notification("Garage door closed", f"Closed '{door}' -- {reason}")
                return
        _push.send_notification("Garage door left open",
                                f"Could not confirm '{door}' closed after {reason} -- please check")
        log(f"[garage-auto] gave up closing '{door}'")
    except Exception as e:
        log(f"[garage-auto] auto-close of '{door}' failed: {type(e).__name__}: {e}")
        _push.send_notification("Garage auto-close failed", f"'{door}': {e}")


# --- arrival ----------------------------------------------------------------

_SCHEMA = {
    "type": "object",
    "properties": {
        "match": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string"},
    },
    "required": ["match", "confidence", "reason"],
}


def _prompt(cfg: dict) -> tuple[str, list[str]]:
    names = [c["car"] for c in cfg["cars"]]
    opts = "; ".join(f"'{c['car']}' = {c['description']}" for c in cfg["cars"])
    return ("This is a security-camera photo of a vehicle coming up a home's driveway toward the "
            "garage. Look closely at the FRONT of the vehicle (grille shape, headlights, hood, body "
            f"shape). Which of these is it? {opts}; 'other' = any other vehicle (including a "
            "different sports car or SUV); 'none' = no vehicle visible. Only answer a car's name "
            "if the front really matches it. Answer in JSON."), names + ["other", "none"]


def identify_car(jpg: bytes, cfg: dict, timeout: float = 60.0) -> tuple[dict | None, str | None]:
    """Ask the vision model which garage car (if any) this is. Never raises."""
    import httpx
    from smart_home import delegated
    prompt, enum = _prompt(cfg)
    schema = json.loads(json.dumps(_SCHEMA))
    schema["properties"]["match"]["enum"] = enum
    try:
        resp = httpx.post(f"{delegated.SERVICE_DELEGATOR_URL}/api/ask",
                          json={"task": "vehicle-detector", "project": "smart-home", "prompt": prompt,
                                "images": [base64.standard_b64encode(jpg).decode("ascii")],
                                "json_schema": schema}, timeout=timeout)
        body = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        return None, f"vision model request failed: {e}"
    if resp.status_code != 200:
        return None, body.get("error") or f"delegator returned HTTP {resp.status_code}"
    try:
        data = json.loads(body.get("text") or "")
    except json.JSONDecodeError:
        return None, f"unparseable model response: {(body.get('text') or '')[:200]}"
    if data.get("match") not in enum:
        return None, f"model answered {data.get('match')!r}"
    data["_model"] = body.get("model")
    return data, None


def crop(jpg: bytes, box: list[float]) -> bytes:
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
    h, w = img.shape[:2]
    x0, y0, x1, y1 = box
    ok, out = cv2.imencode(".jpg", img[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)],
                           [cv2.IMWRITE_JPEG_QUALITY, 92])
    return out.tobytes()


class GarageAuto:
    """Fed every camera frame by driveway_alert.watch (same 1 fps loop)."""

    def __init__(self, db_path: str, cam: dict, log=print, cfg: dict | None = None,
                 act: bool = True):
        self.db_path, self.cam, self.log = db_path, cam, log
        self.cfg = cfg or load_config()
        self.act = act            # False in replay: decide, but never touch a door
        self.mask = None
        self.prev = None
        self.night = False
        self.latest: tuple[float, bytes] | None = None
        self.worker: threading.Thread | None = None
        self.last_attempt_end = 0.0
        self.last_manual_check = 0.0
        self.decisions: list[dict] = []   # replay/test record
        self.pending = None
        self.last_departing = 0.0
        self.night_motion_at = 0.0
        self.night_why = None
        self.presence = None
        if act:
            from smart_home.phone_presence import PhonePresence
            self.presence = PhonePresence(log)
        from smart_home.driveway_alert import _zone
        self.zone = _zone(cam, self.cfg["zone"])
        if self.zone is None:
            log(f"[garage-auto] camera {cam['name']!r} has no zone {self.cfg['zone']!r}; "
                "auto-open disabled (draw it at /camera)")

    def _motion(self, gray) -> tuple[float, float, float]:
        """(fraction of zone pixels moving, centroid x, centroid y) -- normalized."""
        import cv2
        import numpy as np
        small = cv2.resize(gray, (gray.shape[1] // 4, gray.shape[0] // 4), interpolation=cv2.INTER_AREA)
        if self.mask is None:
            h, w = small.shape
            self.mask = np.zeros((h, w), np.uint8)
            cv2.fillPoly(self.mask, [np.array([[int(x * w), int(y * h)] for x, y in self.zone],
                                              np.int32)], 1)
        prev, self.prev = self.prev, small
        if prev is None:
            return 0.0, 0.0, 0.0
        moving = (cv2.absdiff(small, prev) > MOTION_PIX) & (self.mask > 0)
        n = int(moving.sum())
        if not n:
            return 0.0, 0.0, 0.0
        ys, xs = np.nonzero(moving)
        h, w = small.shape
        return n / max(1, int(self.mask.sum())), float(xs.mean()) / w, float(ys.mean()) / h

    def feed(self, now: float, gray, jpg: bytes) -> None:
        if not self.cfg.get("enabled") or self.zone is None:
            return
        from smart_home.driveway_alert import is_night
        self.latest = (now, jpg)
        motion, cx, cy = self._motion(gray)
        if getattr(self, "pending", None):
            self._replay_try()
            return
        busy = self.worker is not None and self.worker.is_alive()
        if motion < MOTION_TRIGGER or busy or now - self.last_attempt_end < REARM_S:
            if not busy:
                self.night = is_night(self.cam, gray)   # judged before any headlights
            if now - self.last_manual_check > 15:
                self.last_manual_check = now
                self._mark_manual_returns()
                self._presence_tick(now)
            return
        if cx < DEPART_MAX_X:
            # Came out of the garage side: a garage car leaving. Remembered so
            # the outbound episode that follows can be credited to it.
            self.last_attempt_end = self.last_departing = now
            self.log(f"[garage-auto] {_now_str(now)} car leaving from the garage side "
                     f"({cx:.2f}, {cy:.2f})")
            self.decisions.append({"t": now, "result": "departing"})
            return
        if not (cx >= ARRIVE_MIN_X and cy <= ARRIVE_MAX_Y):
            return                       # e.g. headlights sweeping the lot: neither
        from smart_home.db import open_db
        conn = open_db(self.db_path)
        try:
            away = [c for c in self.cfg["cars"]
                    if car_states(conn, self.cfg)[c["car"]]["status"] == "away"]
        finally:
            conn.close()
        if not away:
            return                       # both cars home: nothing can open
        if self.night:
            # Can't see the car's front in headlight glare: needs the iPhone.
            self.last_attempt_end = self.night_motion_at = now
            self.night_why = None
            self.log(f"[garage-auto] {_now_str(now)} headlights past the arch with "
                     f"{', '.join(c['car'] for c in away)} away (night) -- checking iPhone presence")
            self.decisions.append({"t": now, "result": "night"})
            self._night_try(now)
            return
        self.log(f"[garage-auto] {_now_str(now)} motion past the arch ({motion:.3f}); "
                 f"{', '.join(c['car'] for c in away)} away -- checking the car's front")
        if not self.act:                 # replay: one try per frame, in line
            self.pending = {"start": now, "away": away, "tries": 0}
            self._replay_try()
            return
        self.worker = threading.Thread(target=self._identify_and_open, args=(now, away),
                                       name="garage-auto-id", daemon=True)
        self.worker.start()

    def _replay_try(self) -> None:
        p = self.pending
        t, jpg = self.latest
        if p["tries"] >= ID_TRIES or t - p["start"] > ID_WINDOW_S:
            self.decisions.append({"t": p["start"], "result": "no_match"})
            self.log("[garage-auto] no confirmed match; door left closed")
            self.pending, self.last_attempt_end = None, t
            return
        p["tries"] += 1
        if self._try_once(p["tries"], t, jpg, p["away"]):
            self.pending, self.last_attempt_end = None, t

    def _identify_and_open(self, start: float, away: list[dict]) -> None:
        try:
            self._attempt(start, away)
        except Exception as e:            # never kill the watcher; surface it
            self.log(f"[garage-auto] arrival check failed: {type(e).__name__}: {e}")
            _push.send_notification("Garage auto-open error", f"{type(e).__name__}: {e}")
        finally:
            self.last_attempt_end = self.latest[0] if self.latest else time.time()

    def _attempt(self, start: float, away: list[dict]) -> None:
        seen, tries = set(), 0
        while tries < ID_TRIES and self.latest and self.latest[0] - start <= ID_WINDOW_S:
            t, jpg = self.latest
            if t in seen:
                time.sleep(0.3)
                continue
            seen.add(t)
            tries += 1
            if self._try_once(tries, t, jpg, away):
                return
        self.decisions.append({"t": start, "result": "no_match"})
        self.log(f"[garage-auto] no confirmed match for {', '.join(c['car'] for c in away)}; "
                 "door left closed")

    def _try_once(self, i: int, t: float, jpg: bytes, away: list[dict]) -> bool:
        img = crop(jpg, self.cfg["id_crop"])
        res, err = identify_car(img, self.cfg)
        verdict = err or f"{res['match']} ({res['confidence']}): {res['reason'][:160]}"
        self.log(f"[garage-auto]   try {i} @ {_now_str(t)}: {verdict}")
        self._save(img, t, res, err)
        if err:
            return False
        car = next((c for c in away if c["car"] == res["match"]), None)
        if car and res["confidence"] == "high":
            self.decisions.append({"t": t, "result": "open", "car": car["car"]})
            self._open(car, t, res)
            return True
        return False

    def _save(self, img: bytes, t: float, res, err) -> None:
        try:
            SNAP_DIR.mkdir(parents=True, exist_ok=True)
            tag = err and "error" or f"{res['match']}-{res['confidence']}"
            (SNAP_DIR / f"{datetime.datetime.fromtimestamp(t):%Y%m%d-%H%M%S}-{tag}.jpg").write_bytes(img)
        except OSError as e:
            self.log(f"[garage-auto] couldn't save ID frame: {e}")

    def _open(self, car: dict, t: float, res: dict) -> None:
        from smart_home.db import open_db
        door = car["door"]
        if not self.act:
            self.log(f"[garage-auto] REPLAY: would open '{door}' for {car['car']}")
            return
        g = _door(door)
        if g is None:
            raise RuntimeError(f"no garage named {door!r} in garages.json")
        if _garage.get_status(g["ip"]).get("door_closed") is not True:
            self.log(f"[garage-auto] {car['car']} arriving but '{door}' isn't closed; not pressing it")
            return
        _garage.trigger(g["ip"], g.get("pulse_seconds", 0.5))
        conn = open_db(self.db_path)
        try:
            set_car(conn, car["car"], door, "home", f"auto-opened {door} at {_now_str()}", self.log)
            _event(conn, car["car"], "returned", _now_str(t),
                   f"garage-auto ({res.get('_model')}): {res['reason'][:200]}; "
                   f"opened {door}")
        finally:
            conn.close()
        self.log(f"[garage-auto] opened '{door}' -- {car['car']} arriving")
        _push.send_notification("Garage opening", f"Opening '{door}' -- {car['car']} arriving")

    def _presence_tick(self, now: float) -> None:
        """Track the iPhone only while a garage car is away; and if headlights
        came past the arch recently, see whether the phone has now arrived."""
        if self.presence is None:
            return
        from smart_home.db import open_db
        conn = open_db(self.db_path)
        try:
            any_away = any(st["status"] == "away" for st in car_states(conn, self.cfg).values())
        finally:
            conn.close()
        self.presence.set_active(any_away)
        if now - self.night_motion_at <= NIGHT_LINK_S:
            self._night_try(now)

    def _night_try(self, now: float) -> None:
        if not self.act or now - self.night_motion_at > NIGHT_LINK_S:
            return
        from smart_home.db import open_db
        from smart_home.phone_presence import left_and_back
        conn = open_db(self.db_path)
        try:
            states = car_states(conn, self.cfg)
        finally:
            conn.close()
        cands, why_not = [], []
        for c in self.cfg["cars"]:
            st = states[c["car"]]
            if st["status"] != "away" or not st.get("since"):
                continue
            since = datetime.datetime.strptime(st["since"], "%Y-%m-%d %H:%M:%S").timestamp()
            phone, why = left_and_back(_now_str(since - PHONE_LEFT_SLACK_S), PHONE_MIN_AWAY_S,
                                       PHONE_BACK_WITHIN_S, now)
            (cands.append((c, why)) if phone else why_not.append(f"{c['car']}: {why}"))
        if len(cands) == 1:
            car, why = cands[0]
            self.night_motion_at = 0.0
            self._open(car, now, {"reason": f"night: headlights past the arch and {why}",
                                  "_model": "iPhone presence"})
        elif len(cands) > 1:
            self.night_motion_at = 0.0
            msg = (f"Headlights past the arch and your iPhone is home, but "
                   f"{' and '.join(c['car'] for c, _ in cands)} are both away -- open the right door yourself")
            self.log(f"[garage-auto] {msg}")
            _push.send_notification("Garage: which car?", msg)
        else:
            why = "; ".join(why_not) or "no car away"
            if why != self.night_why:      # log each new reason once, not every 15 s
                self.night_why = why
                self.log(f"[garage-auto] night arrival not confirmed yet: {why}")

    def _mark_manual_returns(self) -> None:
        """An away car whose door opened by hand came home without us."""
        if not self.act:
            return
        from smart_home.db import open_db
        conn = open_db(self.db_path)
        try:
            for car, st in car_states(conn, self.cfg).items():
                if st["status"] != "away" or not st.get("since"):
                    continue
                door = next(c["door"] for c in self.cfg["cars"] if c["car"] == car)
                t = _last_open(conn, door, st["since"])
                if t and t > st["since"]:
                    set_car(conn, car, door, "home", f"'{door}' opened by hand at {t}", self.log)
        finally:
            conn.close()

    def on_episode(self, direction: str, ep_start: float, ep_end: float) -> None:
        if direction != "outbound" or not self.cfg.get("enabled") or not self.act:
            return
        if not (ep_start - DEPART_LINK_S <= self.last_departing <= ep_end):
            self.log(f"[garage-auto] outbound {_now_str(ep_start)}: nothing came out of the "
                     "garage side just before -- not a garage car")
            return
        threading.Thread(target=handle_departure,
                         args=(self.db_path, self.cfg, ep_start, ep_end, self.log),
                         name="garage-auto-depart", daemon=True).start()


def replay(clip: str, db_path: str, start: str, away: list[str], log=print) -> list[dict]:
    """Run a recorded clip through the arrival check without touching any door.
    `away` = cars to treat as away. start = clip's wall-clock start."""
    import cv2
    from smart_home import camera as _camera
    cfg = load_config()
    cam = next(c for c in _camera.load_config() if c["name"] == cfg["camera"])
    ga = GarageAuto(db_path, cam, log=log, cfg=cfg, act=False)
    t0 = datetime.datetime.strptime(start, "%Y-%m-%d %H:%M:%S").timestamp()
    global car_states
    real = car_states
    car_states = lambda conn, cfg: {c["car"]: {"status": "away" if c["car"] in away else "home"}
                                    for c in cfg["cars"]}
    try:
        cap = cv2.VideoCapture(clip)
        last = -1.0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if t - last < 1.0:           # live loop samples ~1 fps
                continue
            last = t
            ok, enc = cv2.imencode(".jpg", frame)
            ga.feed(t0 + t, cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), enc.tobytes())
    finally:
        car_states = real
    return ga.decisions
