"""Keep camera zones on target when the camera gets knocked.

The window camera turns whenever its cable is touched (12/14: -6.7 deg while
an SD card went in), and every zone drawn in /camera/zones then sits off
target -- the truck zone on empty ground, the privacy blur missing the
neighbours' houses. So:

  * When zones are saved, the frame they were drawn on is saved with them: the
    camera's *reference* (zone-refs/<camera>.jpg + <camera>.json, which also
    holds a copy of the zone geometry).
  * A frame is matched to the reference (ORB features + RANSAC, a rotation +
    shift + scale fit; works on night frames too, with fewer matches) to get
    A, the 2x3 affine taking reference pixels to the frame's pixels.
  * Zones are used through `aligned_cam(cam, A)`: cameras.json keeps the
    geometry as drawn; consumers get it moved by A.
  * Live: the vehicles service measures every ALIGN_INTERVAL. A confirmed move
    is written to zone-refs/<camera>-current.json, logged to the
    camera_alignment table, pushed to the phone, and the service restarts so
    every detector reloads its zones.
  * Past footage: `transform_at(camera, when)` measures frames recorded around
    that moment (used to blur shared night-sky images correctly).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import shutil
from pathlib import Path

from smart_home import camera as _camera

REF_DIR = Path.home() / ".config" / "smart-home" / "zone-refs"
REC_BASE = Path.home() / "camera-recordings"

MIN_INLIERS = 12            # night frames give ~20-25, day frames 1000+
MIN_INLIER_RATIO = 0.2
MOVE_ANGLE = 0.3            # deg: smaller turns are measurement noise
MOVE_SHIFT = 6.0            # px (full-res) at the frame centre
ALIGN_INTERVAL = 600        # s between live checks
CONFIRM_AFTER = 60          # s: a move must be seen twice this far apart

IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]


# --- Reference -----------------------------------------------------------------

def _paths(camera: str) -> tuple[Path, Path, Path]:
    return REF_DIR / f"{camera}.jpg", REF_DIR / f"{camera}.json", REF_DIR / f"{camera}-current.json"


def reference_meta(camera: str) -> dict | None:
    _, meta, _ = _paths(camera)
    if not meta.is_file():
        return None
    return json.loads(meta.read_text())


_ref_cache: dict[str, tuple[float, object]] = {}


def reference_gray(camera: str):
    """The reference frame (grayscale), or None if the camera has none."""
    import cv2
    jpg, _, _ = _paths(camera)
    if not jpg.is_file():
        return None
    m = jpg.stat().st_mtime
    hit = _ref_cache.get(camera)
    if hit and hit[0] == m:
        return hit[1]
    g = cv2.imread(str(jpg), cv2.IMREAD_GRAYSCALE)
    if g is None:
        raise RuntimeError(f"zone reference {jpg} is unreadable")
    _ref_cache[camera] = (m, g)
    return g


def save_reference(camera: str, jpg_bytes: bytes, zones: list, extras: dict | None = None,
                   note: str = "zones saved") -> dict:
    """Make `jpg_bytes` the frame `zones` (normalized points) were drawn on.

    The previous reference is archived under zone-refs/history/. `extras` are
    other geometries kept in step with the camera (e.g. night_sky's horizon);
    without it, the previous reference's extras are carried over, moved by the
    camera's current alignment so they stay on the same scenery.
    """
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(jpg_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("the camera frame for the zone reference could not be decoded")
    jpg, meta, cur = _paths(camera)
    REF_DIR.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now()
    old = reference_meta(camera)
    if extras is None:
        extras = {}
        if old and old.get("extras"):
            A = current(camera)["A"]
            extras = {k: transform_points(v, A) for k, v in old["extras"].items()}
    if old and jpg.is_file():
        hist = REF_DIR / "history"
        hist.mkdir(exist_ok=True)
        stamp = old.get("saved_at", "old").replace(":", "").replace("-", "").replace("T", "-")
        shutil.copy2(jpg, hist / f"{camera}-{stamp}.jpg")
        shutil.copy2(meta, hist / f"{camera}-{stamp}.json")
    h, w = img.shape[:2]
    rec = {"camera": camera, "saved_at": now.isoformat(timespec="seconds"), "width": w, "height": h,
           "note": note, "zones": zones, "extras": extras}
    jpg.write_bytes(jpg_bytes)
    meta.write_text(json.dumps(rec, indent=1))
    _write_current(camera, {"A": IDENTITY, "angle": 0.0, "dx": 0.0, "dy": 0.0, "scale": 1.0,
                            "inliers": None, "measured_at": rec["saved_at"],
                            "note": "reference saved"})
    return rec


def _write_current(camera: str, al: dict) -> None:
    _, _, cur = _paths(camera)
    tmp = cur.with_suffix(".tmp")
    tmp.write_text(json.dumps(al, indent=1))
    tmp.replace(cur)


def current(camera: str) -> dict:
    """The camera's live alignment vs its reference (identity if never moved)."""
    _, _, cur = _paths(camera)
    if not cur.is_file():
        return {"A": IDENTITY, "angle": 0.0, "dx": 0.0, "dy": 0.0, "scale": 1.0,
                "measured_at": None, "note": "no alignment measured"}
    return json.loads(cur.read_text())


# --- Geometry --------------------------------------------------------------------

W_FULL, H_FULL = 2304, 1296     # points are fractions of the frame; A works in pixels


def transform_points(points: list, A, w: int = W_FULL, h: int = H_FULL) -> list:
    """Move normalized [x, y] points by A (reference px -> frame px)."""
    out = []
    for x, y in points:
        px, py = x * w, y * h
        out.append([(A[0][0] * px + A[0][1] * py + A[0][2]) / w,
                    (A[1][0] * px + A[1][1] * py + A[1][2]) / h])
    return out


def aligned_cam(cam: dict, A=None) -> dict:
    """A copy of `cam` whose zones are moved by A (default: its live alignment)."""
    if A is None:
        A = current(cam["name"])["A"]
    if A == IDENTITY:
        return cam
    out = dict(cam)
    out["zones"] = [{**z, "points": transform_points(z["points"], A)} if z.get("points") else z
                    for z in cam.get("zones", [])]
    out["alignment_A"] = A
    return out


def describe(A) -> dict:
    """angle (deg), scale, and dx/dy = where the frame centre moved (px)."""
    ang = math.degrees(math.atan2(A[1][0], A[0][0]))
    sc = math.hypot(A[0][0], A[1][0])
    cx, cy = W_FULL / 2, H_FULL / 2
    return {"angle": ang, "scale": sc,
            "dx": A[0][0] * cx + A[0][1] * cy + A[0][2] - cx,
            "dy": A[1][0] * cx + A[1][1] * cy + A[1][2] - cy}


def differs(A, B) -> bool:
    a, b = describe(A), describe(B)
    return (abs(a["angle"] - b["angle"]) > MOVE_ANGLE
            or math.hypot(a["dx"] - b["dx"], a["dy"] - b["dy"]) > MOVE_SHIFT)


def _feature_mask(g):
    import numpy as np
    m = np.full(g.shape, 255, np.uint8)
    m[:110 * g.shape[0] // H_FULL + 1, :760 * g.shape[1] // W_FULL + 1] = 0   # on-screen clock
    m[:g.shape[0] // 4] = 0          # upper sky: clouds and stars move on their own
    return m


def estimate(ref_gray, gray) -> dict:
    """Fit reference -> frame. Returns describe() + A, inliers, matches, ok, why."""
    import cv2
    import numpy as np
    clahe = cv2.createCLAHE(3.0, (8, 8))
    orb = cv2.ORB_create(8000)
    k1, d1 = orb.detectAndCompute(clahe.apply(ref_gray), _feature_mask(ref_gray))
    k2, d2 = orb.detectAndCompute(clahe.apply(gray), _feature_mask(gray))
    res = {"A": None, "inliers": 0, "matches": 0, "ok": False}
    if d1 is None or d2 is None or len(k1) < 10 or len(k2) < 10:
        return {**res, "why": "too few features (frame dark or blank?)"}
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(d1, d2, k=2)
    good = [a for a, b in (p for p in pairs if len(p) == 2) if a.distance < 0.8 * b.distance]
    res["matches"] = len(good)
    if len(good) < MIN_INLIERS:
        return {**res, "why": f"only {len(good)} feature matches"}
    src = np.float32([k1[m.queryIdx].pt for m in good])
    dst = np.float32([k2[m.trainIdx].pt for m in good])
    A, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=4)
    if A is None:
        return {**res, "why": "no consistent fit"}
    # scale to full-res pixel units if the frames aren't full size
    sx, sy = W_FULL / ref_gray.shape[1], H_FULL / ref_gray.shape[0]
    A = [[float(A[0][0]), float(A[0][1]), float(A[0][2]) * sx],
         [float(A[1][0]), float(A[1][1]), float(A[1][2]) * sy]]
    n = int(inl.sum())
    d = describe(A)
    ok = n >= MIN_INLIERS and n / len(good) >= MIN_INLIER_RATIO and 0.97 < d["scale"] < 1.03
    why = None if ok else f"weak fit ({n}/{len(good)} inliers, scale {d['scale']:.3f})"
    return {**res, **d, "A": A, "inliers": n, "ok": ok, "why": why}


def _record(conn, camera: str, ts: dt.datetime, source: str, est: dict, note: str | None = None):
    if conn is None:
        return
    meta = reference_meta(camera) or {}
    conn.execute(
        "INSERT INTO camera_alignment (ts, camera, source, ok, angle, dx, dy, scale, inliers, matches, "
        "A, ref_saved, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts.strftime("%Y-%m-%d %H:%M:%S"), camera, source, int(bool(est.get("ok"))),
         est.get("angle"), est.get("dx"), est.get("dy"), est.get("scale"), est.get("inliers"),
         est.get("matches"), json.dumps(est["A"]) if est.get("A") else None,
         meta.get("saved_at"), note or est.get("why")))
    conn.commit()


# --- Live check (vehicles service) -------------------------------------------

class LiveAligner:
    """Measure a camera's alignment now and then; on a confirmed move, save it.

    check() returns True when the alignment just changed -- the caller then
    restarts so every detector reloads its zones moved to the new position."""

    def __init__(self, cam: dict, conn, log=print):
        self.cam, self.conn, self.log = cam, conn, log
        self.name = cam["name"]
        self.next_at = 0.0
        self.pending: dict | None = None
        self.last_warn = None

    def due(self, now: float) -> bool:
        return now >= self.next_at

    def check(self, now: float, gray) -> bool:
        ref = reference_gray(self.name)
        self.next_at = now + ALIGN_INTERVAL
        if ref is None:
            return False
        if ref.shape != gray.shape:
            msg = (f"[zones] {self.name}: frame size {gray.shape[1]}x{gray.shape[0]} != reference "
                   f"{ref.shape[1]}x{ref.shape[0]}; re-save the zones at /camera/zones")
            if msg != self.last_warn:
                self.log(msg)
            self.last_warn = msg
            return False
        est = estimate(ref, gray)
        ts = dt.datetime.fromtimestamp(now)
        _record(self.conn, self.name, ts, "live", est)
        if not est["ok"]:
            self.pending = None
            return False
        cur = current(self.name)
        if not differs(est["A"], cur["A"]):
            self.pending = None
            return False
        if self.pending is None or differs(est["A"], self.pending["A"]):
            self.pending = est            # seen once: look again shortly to be sure
            self.next_at = now + CONFIRM_AFTER
            self.log(f"[zones] {self.name}: camera looks moved ({est['angle']:+.2f} deg, "
                     f"shift {est['dx']:+.0f},{est['dy']:+.0f} px, {est['inliers']} inliers); confirming")
            return False
        was = cur.get("angle", 0.0)
        _write_current(self.name, {"A": est["A"], "angle": est["angle"], "dx": est["dx"], "dy": est["dy"],
                                   "scale": est["scale"], "inliers": est["inliers"],
                                   "measured_at": ts.isoformat(timespec="seconds"),
                                   "note": "camera moved; zones re-aligned"})
        _record(self.conn, self.name, ts, "moved", est, f"applied (was {was:+.2f} deg)")
        msg = (f"{self.name} camera turned {est['angle'] - was:+.1f}° (now {est['angle']:+.1f}° "
               f"from when the zones were drawn). Zones re-aligned automatically.")
        self.log(f"[zones] {msg}")
        try:
            from smart_home import push as _push
            _push.send_notification("Camera moved", msg, thread_id="camera-alignment")
        except Exception as e:
            self.log(f"[zones] push about the camera move failed: {type(e).__name__}: {e}")
        return True


# --- Past footage -------------------------------------------------------------

def _seg_start(p: Path) -> dt.datetime | None:
    m = re.search(r"(\d{8})-(\d{6})", p.name)
    return dt.datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S") if m else None


def _frame_at(camera: str, when: dt.datetime):
    """Grayscale recorded frame nearest `when`, or None."""
    import cv2
    segs = sorted((s, p) for p in (REC_BASE / camera).glob(f"{camera}-*.mp4") if (s := _seg_start(p)))
    seg = None
    for s, p in segs:
        if s <= when:
            seg = (s, p)
        else:
            break
    if seg is None:
        return None
    cap = cv2.VideoCapture(str(seg[1]))
    cap.set(cv2.CAP_PROP_POS_MSEC, (when - seg[0]).total_seconds() * 1000)
    ok, f = cap.read()
    cap.release()
    return cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) if ok else None


def transform_at(camera: str, when: dt.datetime, conn=None, log=print) -> dict:
    """The camera's alignment at a past moment, measured from its recordings.

    Samples frames over +-10 min, keeps the good fits, and returns the one
    with the most inliers among those agreeing with the median angle. Raises
    if nothing could be measured -- callers must not guess (a wrong guess
    would e.g. leave a neighbour's house unblurred)."""
    import statistics
    ref = reference_gray(camera)
    if ref is None:
        raise RuntimeError(f"camera {camera!r} has no zone reference image; save its zones at /camera/zones")
    fits, why = [], []
    for off in (0, -300, 300, -600, 600):
        t = when + dt.timedelta(seconds=off)
        g = _frame_at(camera, t)
        if g is None:
            why.append(f"{t:%H:%M}: no recording")
            continue
        est = estimate(ref, g)
        if est["ok"]:
            fits.append((t, est))
        else:
            why.append(f"{t:%H:%M}: {est['why']}")
    if not fits:
        raise RuntimeError(f"could not measure {camera!r} camera alignment at {when:%Y-%m-%d %H:%M} "
                           f"({'; '.join(why)})")
    med = statistics.median(e["angle"] for _, e in fits)
    agree = [(t, e) for t, e in fits if abs(e["angle"] - med) <= MOVE_ANGLE]
    t, best = max(agree, key=lambda te: te[1]["inliers"])
    _record(conn, camera, t, "recording", best, f"for {when:%Y-%m-%d %H:%M:%S}; {len(agree)}/{len(fits)} fits agree")
    log(f"[zones] {camera} at {when:%Y-%m-%d %H:%M}: {best['angle']:+.2f} deg, shift "
        f"{best['dx']:+.0f},{best['dy']:+.0f} px ({best['inliers']} inliers, {len(agree)}/{len(fits)} fits agree)")
    return best


def snapshot(cam: dict) -> bytes:
    jpg, err = _camera.get_snapshot_jpeg(cam["url"], cam.get("snapshot_path", "/snapshot"))
    if err:
        raise RuntimeError(f"could not get a frame from camera {cam['name']!r}: {err}")
    return jpg
