"""Night sky: find meteors in the window camera's overnight recordings.

Started 12/14 after the user saw a shooting star driving home on 12/13 --
the Geminid peak. A scan of that night's footage found 64 meteors (36 checked
by eye, all real), so this is now a nightly job (`smart-home sky-scan`, run
each morning by smart-home-sky-scan.timer, before the 7-day prune).

How a meteor is told apart:
  * per frame, a *transient* is sky brighter than the max of the frames 2-3 s
    before AND after it -- stars and static lights cancel out;
  * only the camera's "sky" zone is looked at (see SKY_ZONE);
  * transients are linked into tracks; a meteor is short (<= MAX_DUR s),
    streaky or fast, and bright;
  * not a meteor: anything near a long (> LONG_DUR s) track -- planes and
    satellites take minutes to cross; moments when many places light up at
    once -- headlights, the camera switching day/night mode; and twilight
    (segments whose sky isn't dark are skipped).
Each meteor gets a 10 s clip and a stacked image (the brightest value of
each pixel over the meteor's frames, so the streak shows whole).

Each night also gets a composite (composite.gif in the night's folder): every
meteor replayed over a single frame of the sky, all starting on the same
frame, as if they fell at once. A meteor's light is its frames minus the sky
in the seconds just before it, so only the meteor itself is added.
"""
from __future__ import annotations

import datetime as dt
import functools
import json
import math
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

REC_DIR = Path.home() / "camera-recordings" / "window"
OUT_DIR = Path.home() / "camera-recordings" / "sky-events"

S = 2                      # analysis downscale
THR = 28                   # brightness above the before/after max
MIN_AREA = 3
LAG = (8, 12)              # frames compared before/after (~2-3 s at night's ~4 fps)
# Only the camera's "sky" zone (cameras.json, drawn on the zone page) is
# scanned: everything else -- the skyline, the road, the houses -- is masked
# off, so headlights can't pass for meteors (12/16: a car's lights low on the
# horizon did). The zone is moved to where the camera pointed that night
# (zone_align), and pulled in by SKY_MARGIN px so glow bleeding up from a
# light just below its edge stays out too.
SKY_ZONE = "sky"
SKY_MARGIN = 16            # full-res px
DARK_SKY_MAX = 120         # median sky gray: night-mode ~74 (high gain), twilight/day 150+
MAX_DUR = 6.0
LONG_DUR = 8.0
CLIP_PRE, CLIP_LEN = 4.0, 10.0


def sky_zone_for(when: dt.datetime, conn=None, log=print) -> list:
    """The camera's "sky" zone (full-res px) as the camera pointed at `when`.

    Raises if the camera has no sky zone: scanning the whole frame is what
    let headlights in, so there's no fallback to it."""
    from smart_home import camera as _camera
    from smart_home import zone_align as _za
    cam = next((c for c in _camera.load_config() if c.get("name") == CAMERA), None)
    if cam is None:
        raise RuntimeError(f"no camera {CAMERA!r} in cameras.json, so no sky zone to scan")
    zone = next((z for z in cam.get("zones", [])
                 if z.get("name", "").strip().strip(".").lower() == SKY_ZONE and z.get("points")), None)
    if zone is None:
        raise RuntimeError(f"camera {CAMERA!r} has no {SKY_ZONE!r} zone; draw one on its zones page "
                           "(the scan only looks inside it)")
    try:
        A = _za.transform_at(CAMERA, when, conn=conn, log=log)["A"]
    except RuntimeError as e:
        A = _za.current(CAMERA)["A"]
        log(f"[sky] {e}; using the camera's live alignment for the sky zone instead")
    return [(x * 2304, y * 1296) for x, y in _za.transform_points(zone["points"], A)]


def sky_rows(zone: list) -> int:
    """Full-res frame rows to decode: down to the zone's lowest point."""
    bottom = max(y for _, y in zone)
    return int(min(1296, max(2 * S, math.ceil(bottom / (2 * S)) * 2 * S)))


def _sky_mask(zone: list):
    import cv2
    import numpy as np
    h = sky_rows(zone)
    m = np.zeros((h // S, 2304 // S), np.uint8)
    cv2.fillPoly(m, [np.array([(round(x / S), round(y / S)) for x, y in zone], np.int32)], 1)
    r = SKY_MARGIN // S
    if r > 0:
        # erode inside the frame only: the zone's frame-edge sides aren't horizons
        pad = cv2.copyMakeBorder(m, r, r, r, r, cv2.BORDER_REPLICATE)
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
        m = cv2.erode(pad, k)[r:-r, r:-r]
    m[:100 // S, :700 // S] = 0     # on-screen clock
    return m


def seg_start(path) -> dt.datetime:
    d, t = re.search(r"(\d{8})-(\d{6})", str(path)).groups()
    return dt.datetime.strptime(d + t, "%Y%m%d%H%M%S")


def scan_segment(path: str, zone: list) -> dict:
    """Transient blobs in one recording segment (run in a worker process)."""
    import cv2
    import numpy as np
    cv2.setNumThreads(1)           # one decoder thread per worker (12/14: 8 workers
                                   # with default threads pushed tank2's load to 114)
    t0 = seg_start(path)
    mask = _sky_mask(zone)
    rows = sky_rows(zone)
    cap = cv2.VideoCapture(path, cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
    frames, ts = [], []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        g = cv2.cvtColor(f[:rows], cv2.COLOR_BGR2GRAY)
        frames.append(cv2.resize(g, (2304 // S, rows // S), interpolation=cv2.INTER_AREA))
        ts.append(cap.get(cv2.CAP_PROP_POS_MSEC) / 1000)
    if not frames:
        return {"path": path, "frames": 0, "dark": False, "dets": [], "error": "no frames decoded"}
    sky_level = float(np.median([fr[mask > 0].mean() for fr in frames[:: max(1, len(frames) // 20)]]))
    if sky_level > DARK_SKY_MAX:
        return {"path": path, "frames": len(frames), "dark": False, "dets": [], "sky": sky_level}
    dets = []
    L = max(LAG)
    for i in range(L, len(frames) - L):
        ref = np.maximum.reduce([frames[i - k] for k in LAG] + [frames[i + k] for k in LAG])
        d = (frames[i].astype(np.int16) - ref) * mask
        b = (d > THR).astype(np.uint8)
        if not b.any():
            continue
        n, lab, st, cen = cv2.connectedComponentsWithStats(b, 8)
        for j in range(1, n):
            if st[j, 4] < MIN_AREA:
                continue
            dets.append({"t": (t0 + dt.timedelta(seconds=ts[i])).isoformat(timespec="milliseconds"),
                         "x": float(cen[j][0] * S), "y": float(cen[j][1] * S),
                         "w": int(st[j, 2] * S), "h": int(st[j, 3] * S),
                         "peak": int(d[lab == j].max()), "seg": os.path.basename(path),
                         "pts": round(ts[i], 3)})
    return {"path": path, "frames": len(frames), "dark": True, "dets": dets, "sky": sky_level}


def link(dets: list[dict], max_gap: float = 1.2, max_dist: float = 90) -> list[list[dict]]:
    dets = sorted(dets, key=lambda d: d["t"])
    tracks: list[list[dict]] = []
    open_: list[list[dict]] = []           # tracks still within max_gap
    for d in dets:
        t = dt.datetime.fromisoformat(d["t"])
        open_ = [tr for tr in open_ if (t - dt.datetime.fromisoformat(tr[-1]["t"])).total_seconds() <= max_gap]
        best = None
        for tr in open_:
            last = tr[-1]
            if (t - dt.datetime.fromisoformat(last["t"])).total_seconds() > 0 and \
                    math.hypot(d["x"] - last["x"], d["y"] - last["y"]) < max_dist:
                best = tr
                break
        if best is None:
            best = [d]
            tracks.append(best)
            open_.append(best)
        else:
            best.append(d)
    return tracks


def pick_meteors(tracks: list[list[dict]]) -> list[dict]:
    P = dt.datetime.fromisoformat
    summ = []
    for tr in tracks:
        t0, t1 = P(tr[0]["t"]), P(tr[-1]["t"])
        summ.append({"start": t0, "end": t1, "dur": (t1 - t0).total_seconds(), "frames": len(tr),
                     "move": math.hypot(tr[-1]["x"] - tr[0]["x"], tr[-1]["y"] - tr[0]["y"]),
                     "streak": max(max(d["w"], d["h"]) for d in tr),
                     "peak": max(d["peak"] for d in tr), "dets": tr})
    long_ = [s for s in summ if s["dur"] > LONG_DUR]
    busy = Counter(s["start"].replace(microsecond=0) for s in summ)

    def crowded(s):
        s0 = s["start"].replace(microsecond=0)
        return sum(busy[s0 + dt.timedelta(seconds=k)] for k in range(-3, 4)) > 4

    def near_long(s):
        x, y = s["dets"][0]["x"], s["dets"][0]["y"]
        return any(abs((P(d["t"]) - s["start"]).total_seconds()) < 15 and math.hypot(d["x"] - x, d["y"] - y) < 120
                   for L in long_ for d in L["dets"])

    out = []
    for s in summ:
        if s["dur"] > MAX_DUR or s["frames"] < 2 or s["peak"] < 60 or s["streak"] > 400:
            continue
        speed = s["move"] / max(s["dur"], 0.25)
        if not (s["streak"] >= 24 or (s["move"] >= 30 and speed >= 15)):
            continue
        if crowded(s) or near_long(s):
            continue
        out.append(s)
    out.sort(key=lambda s: s["start"])
    merged: list[dict] = []                 # one meteor can split into 2-3 tracks
    for s in out:
        if merged and (s["start"] - merged[-1]["end"]).total_seconds() < 3 and \
                math.hypot(s["dets"][0]["x"] - merged[-1]["dets"][-1]["x"],
                           s["dets"][0]["y"] - merged[-1]["dets"][-1]["y"]) < 200:
            m = merged[-1]
            m["dets"] = sorted(m["dets"] + s["dets"], key=lambda d: d["t"])
            m["end"] = max(m["end"], s["end"])
            m["peak"] = max(m["peak"], s["peak"])
            m["streak"] = max(m["streak"], s["streak"])
        else:
            merged.append(s)
    for m in merged:
        m["dur"] = (m["end"] - m["start"]).total_seconds()
        xs = [d["x"] for d in m["dets"]]
        ys = [d["y"] for d in m["dets"]]
        m["x"], m["y"] = sum(xs) / len(xs), sum(ys) / len(ys)
        m["length"] = max(math.hypot(m["dets"][-1]["x"] - m["dets"][0]["x"],
                                     m["dets"][-1]["y"] - m["dets"][0]["y"]), m["streak"])
    return merged


def _stack_image(m: dict, out: Path) -> None:
    """Brightest-pixel stack of the meteor's frames, cropped around it."""
    import cv2
    import numpy as np
    first = m["dets"][0]
    seg = REC_DIR / first["seg"]
    start = max(first["pts"] - 0.3, 0)
    dur = (m["end"] - m["start"]).total_seconds() + 1.0
    cap = cv2.VideoCapture(str(seg))
    cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000)
    stack = None
    while True:
        ok, f = cap.read()
        if not ok or cap.get(cv2.CAP_PROP_POS_MSEC) / 1000 > start + dur:
            break
        stack = f if stack is None else np.maximum(stack, f)
    if stack is None:
        raise RuntimeError(f"no frames read from {seg.name} at {start:.1f}s")
    h, w = stack.shape[:2]
    cw, ch = 640, 360
    x0 = int(min(max(m["x"] - cw / 2, 0), w - cw))
    y0 = int(min(max(m["y"] - ch / 2, 0), h - ch))
    cv2.imwrite(str(out), stack[y0:y0 + ch, x0:x0 + cw], [cv2.IMWRITE_JPEG_QUALITY, 90])


def _segment_at(ts: dt.datetime) -> Path | None:
    """The recording segment that holds wall-clock time `ts`."""
    best = None
    for p in sorted(REC_DIR.glob("window-*.mp4")):
        try:
            if seg_start(p) <= ts:
                best = p
            else:
                break
        except AttributeError:
            continue
    return best


def _frames(cap, t0: float, t1: float) -> list:
    """The frames between t0 and t1 s of an open recording."""
    import cv2
    cap.set(cv2.CAP_PROP_POS_MSEC, max(t0, 0) * 1000)
    out = []
    while True:
        ok, f = cap.read()
        if not ok or cap.get(cv2.CAP_PROP_POS_MSEC) / 1000 > t1:
            break
        out.append(f)
    return out


def composite_path(night: dt.date) -> Path:
    return OUT_DIR / night.strftime("%Y%m%d") / "composite.gif"


GIF_SCALE = 0.5        # 2304 wide -> 1152
GIF_CROP_H = 720       # full-res rows kept: the sky plus the skyline
GIF_FPS = 6            # night footage is ~4 fps; a little faster reads better
GIF_LEAD, GIF_TAIL = 4, 6      # frames of empty sky before / after the burst
TRAIL_DECAY = 0.72     # how fast a streak fades once its meteor is gone


def _encode_gif(frames_dir: Path, out: Path) -> None:
    res = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-framerate", str(GIF_FPS), "-i", str(frames_dir / "f%04d.png"),
         "-vf", "split[a][b];[a]palettegen=max_colors=256[p];[b][p]paletteuse=dither=bayer:bayer_scale=4",
         "-loop", "0", str(out)], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg could not make the GIF: {res.stderr.strip()[-400:]}")


def build_composite(db_path: str, night: dt.date, log=print) -> Path:
    """An animated GIF of all a night's meteors going off at the same moment.

    Each meteor's frames, minus the sky just before it (so only its own light
    is left, and only in a box around it), are lined up to start on the same
    GIF frame and played over one frame of the night's sky, with a fading
    trail. Works from the sky_events rows alone, so it can be rebuilt for any
    night whose recordings are still on disk (they're pruned after ~7 days).
    """
    import shutil
    import tempfile
    import cv2
    import numpy as np
    from smart_home.db import open_db
    key = night.isoformat()
    conn = open_db(db_path)
    rows = conn.execute("SELECT ts, duration_s, x, y, length_px FROM sky_events "
                        "WHERE night=? AND kind='meteor' ORDER BY ts", (key,)).fetchall()
    if not rows:
        raise RuntimeError(f"no meteors logged for the night of {key}")
    P = lambda ts: dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f")

    def small(img):
        img = img[:GIF_CROP_H]
        return cv2.resize(img, (round(img.shape[1] * GIF_SCALE), round(img.shape[0] * GIF_SCALE)),
                          interpolation=cv2.INTER_AREA)

    base, used, problems = None, 0, []
    anim: list = []                        # per GIF frame: brightest meteor light so far
    mid = P(rows[len(rows) // 2]["ts"])
    for r in rows:
        start = P(r["ts"])
        seg = _segment_at(start)
        if seg is None:
            problems.append(f"{start:%H:%M:%S}: no recording")
            continue
        pts = (start - seg_start(seg)).total_seconds()
        cap = cv2.VideoCapture(str(seg))
        frames = _frames(cap, pts - 0.3, pts + r["duration_s"] + 0.7)
        # the sky just before (or, at a segment's start, just after) the meteor
        bgf = (_frames(cap, pts - 2.8, pts - 0.6) if pts >= 2.0
               else _frames(cap, pts + r["duration_s"] + 1.0, pts + r["duration_s"] + 3.2))
        cap.release()
        if not frames or not bgf:
            problems.append(f"{start:%H:%M:%S}: frames unreadable in {seg.name}")
            continue
        bg = np.maximum.reduce(bgf)
        if base is None or abs((start - mid).total_seconds()) < abs((base[1] - mid).total_seconds()):
            # sky nearest the night's middle meteor; the median of a few frames is less grainy
            base = (np.median(np.stack(bgf), axis=0).astype(np.uint8), start)
        keep = np.zeros(bg.shape[:2], np.uint8)    # only around this meteor, not planes/bugs elsewhere
        half = r["length_px"] / 2 + 80
        x0, y0 = int(max(r["x"] - half, 0)), int(max(r["y"] - half, 0))
        keep[y0:int(r["y"] + half), x0:int(r["x"] + half)] = 1
        lights = []
        for f in frames:
            d = cv2.subtract(f, bg)                # meteor light only (saturates at 0)
            d[d < 18] = 0                          # sensor noise
            d *= keep[:, :, None]
            if lights or d.any():                  # line every meteor up on its first lit frame
                lights.append(small(d))
        if not lights:
            problems.append(f"{start:%H:%M:%S}: no streak above the noise")
            continue
        for k, d in enumerate(lights):
            if k < len(anim):
                anim[k] = np.maximum(anim[k], d)
            else:
                anim.append(d)
        used += 1
    if base is None or not anim:
        raise RuntimeError(f"night of {key}: no meteor frames readable ({'; '.join(problems)})")

    sky = small(base[0]).astype(np.float32)
    glow = np.zeros_like(sky)
    seq = [sky] * GIF_LEAD
    for d in anim + [None] * 10:                   # the burst, then its trails fading out
        glow = glow * TRAIL_DECAY
        if d is not None:
            glow = np.maximum(glow, d.astype(np.float32))
        seq.append(sky + glow)
    seq += [sky] * GIF_TAIL
    label = f"{night:%b %-d, %Y} - {used} meteor{'s' if used != 1 else ''}"
    out = composite_path(night)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="sky-gif-"))
    try:
        for i, fr in enumerate(seq):
            img = np.clip(fr, 0, 255).astype(np.uint8)
            # cover the camera's clock (it would show one moment) with the night's label
            cv2.rectangle(img, (0, 0), (380, 48), (0, 0, 0), -1)
            cv2.putText(img, label, (12, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
            cv2.imwrite(str(tmp / f"f{i:04d}.png"), img)
        _encode_gif(tmp, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    old = out.with_name("composite.jpg")            # the earlier still version
    if old.exists():
        old.unlink()
    log(f"[sky] {key}: GIF of {used}/{len(rows)} meteors at once, {len(seq)} frames, "
        f"{out.stat().st_size // 1024} KB -> {out}"
        + (f" ({len(problems)} skipped: {'; '.join(problems)})" if problems else ""))
    return out


def _clip(m: dict, out: Path) -> None:
    first = m["dets"][0]
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", str(max(first["pts"] - CLIP_PRE, 0)),
                    "-i", str(REC_DIR / first["seg"]), "-t", str(CLIP_LEN), "-c", "copy", str(out)],
                   check=True, capture_output=True)


def night_segments(night: dt.date) -> list[Path]:
    """Segments recorded from 16:00 on `night` to 08:00 the next morning."""
    lo = dt.datetime.combine(night, dt.time(16, 0))
    hi = lo + dt.timedelta(hours=16)
    out = []
    for p in sorted(REC_DIR.glob("window-*.mp4")):
        try:
            if lo <= seg_start(p) < hi:
                out.append(p)
        except AttributeError:
            continue
    return out


def scan_night(db_path: str, night: dt.date, workers: int = 6, force: bool = False, log=print) -> dict:
    """Scan one night (evening of `night` to next morning) and store its meteors."""
    import multiprocessing
    from smart_home.db import open_db
    conn = open_db(db_path)
    key = night.isoformat()
    if conn.execute("SELECT 1 FROM sky_scans WHERE night=?", (key,)).fetchone() and not force:
        log(f"[sky] {key} already scanned (use --force to redo)")
        return {}
    segs = night_segments(night)
    if not segs:
        raise RuntimeError(f"no recordings for the night of {key} in {REC_DIR}")
    # the camera turns when its cable is touched: put the sky zone where it pointed that night
    zone = sky_zone_for(dt.datetime.combine(night, dt.time(22, 0)), conn=conn, log=log)
    log(f"[sky] scanning {len(segs)} segments for the night of {key} with {workers} workers")
    results, errors = [], []
    # spawn, not fork: this process has already used OpenCV (sky_zone_for), and a
    # forked child can inherit one of its thread-pool locks held -- the workers
    # then hang forever (12/15: a re-scan sat 3 h at 0 segments).
    with multiprocessing.get_context("spawn").Pool(workers) as pool:
        for i, r in enumerate(pool.imap_unordered(functools.partial(scan_segment, zone=zone),
                                                   [str(p) for p in segs]), 1):
            results.append(r)
            if r.get("error"):
                errors.append(f"{os.path.basename(r['path'])}: {r['error']}")
            if i % 20 == 0:
                log(f"[sky]   {i}/{len(segs)} segments")
    dark = [r for r in results if r["dark"]]
    dets = [d for r in dark for d in r["dets"]]
    meteors = pick_meteors(link(dets))
    dark_frames = sum(r["frames"] for r in dark)
    first_dark = min((seg_start(r["path"]) for r in dark), default=None)
    last_dark = max((seg_start(r["path"]) for r in dark), default=None)

    out_dir = OUT_DIR / night.strftime("%Y%m%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    if force:                              # clips/images are rewritten under the same names
        conn.execute("DELETE FROM sky_events WHERE night=?", (key,))
    saved = 0
    for m in meteors:
        stamp = m["start"].strftime("%Y%m%d-%H%M%S")
        clip, img = out_dir / f"meteor-{stamp}.mp4", out_dir / f"meteor-{stamp}.jpg"
        notes = []
        try:
            _clip(m, clip)
        except (subprocess.CalledProcessError, OSError) as e:
            notes.append(f"clip failed: {e}")
            clip = None
        try:
            _stack_image(m, img)
        except Exception as e:
            notes.append(f"image failed: {e}")
            img = None
        conn.execute(
            "INSERT INTO sky_events (night, ts, kind, duration_s, x, y, length_px, peak, frames, "
            "clip_path, image_path, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, m["start"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], "meteor", round(m["dur"], 2),
             round(m["x"]), round(m["y"]), round(m["length"]), m["peak"], len(m["dets"]),
             str(clip) if clip else None, str(img) if img else None, "; ".join(notes) or None))
        saved += 1
    conn.execute(
        "INSERT OR REPLACE INTO sky_scans (night, scanned_at, segments, dark_segments, dark_frames, "
        "dark_from, dark_to, meteors, errors) VALUES (?,?,?,?,?,?,?,?,?)",
        (key, dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), len(segs), len(dark), dark_frames,
         first_dark.strftime("%Y-%m-%d %H:%M:%S") if first_dark else None,
         last_dark.strftime("%Y-%m-%d %H:%M:%S") if last_dark else None, saved,
         json.dumps(errors) if errors else None))
    conn.commit()
    log(f"[sky] {key}: {saved} meteors in {len(dark)} dark segments ({dark_frames} frames)"
        + (f"; {len(errors)} segment errors" if errors else ""))
    if saved:
        build_composite(db_path, night, log=log)
    return {"night": key, "meteors": saved, "dark_segments": len(dark), "errors": errors}


# --- Sharing ------------------------------------------------------------------
# The share button on /night-sky: blur the camera's privacy zone (the
# "personally identifiable" zone in cameras.json -- the mountains and the
# neighbours' houses, which would give away where this is) in every frame,
# upload the result to catbox.moe (anonymous, no account; links are direct, so
# they work in a forum's [img] tag), and remember the link so a second click
# doesn't upload it again.

CAMERA = "window"
SHARE_HOST = "https://catbox.moe/user/api.php"


def share_paths(night: dt.date) -> tuple[Path, Path]:
    d = OUT_DIR / night.strftime("%Y%m%d")
    return d / "composite-public.gif", d / "composite-share.json"


def shared(night: dt.date) -> dict | None:
    """The night's earlier upload ({url, uploaded_at}), if it's still current."""
    gif = composite_path(night)
    _, info = share_paths(night)
    if not info.is_file() or not gif.is_file():
        return None
    rec = json.loads(info.read_text())
    return rec if rec.get("source_mtime") == gif.stat().st_mtime else None   # GIF rebuilt since


def _night_middle(conn, night: dt.date) -> dt.datetime:
    """When the night's middle meteor fell (the composite's sky frame is from then)."""
    rows = [r[0] for r in conn.execute("SELECT ts FROM sky_events WHERE night=? AND kind='meteor' "
                                       "ORDER BY ts", (night.isoformat(),))]
    if not rows:
        return dt.datetime.combine(night, dt.time(23, 30))
    return dt.datetime.strptime(rows[len(rows) // 2], "%Y-%m-%d %H:%M:%S.%f")


def blur_public_gif(night: dt.date, conn, log=print) -> tuple[Path, dict]:
    """composite-public.gif: the night's GIF with the privacy zone blurred.

    The zone is moved to where the camera pointed that night (zone_align):
    zones are drawn on today's view, and the camera turns when it's touched.
    Returns (path, the alignment used)."""
    import shutil
    import tempfile
    import cv2
    from smart_home import camera as _camera
    from smart_home import vehicles as _veh
    src = composite_path(night)
    if not src.is_file():
        raise RuntimeError(f"no composite GIF for the night of {night}")
    from smart_home import zone_align as _za
    cam = next((c for c in _camera.load_config() if c.get("name") == CAMERA), None)
    if cam is None:
        raise RuntimeError(f"no camera {CAMERA!r} in cameras.json, so no privacy zone to blur")
    # raises if it can't be measured: never share with a guessed blur
    al = _za.transform_at(CAMERA, _night_middle(conn, night), conn=conn, log=log)
    cam = _za.aligned_cam(cam, al["A"])
    pts = _veh.pii_points(cam)
    if not pts:
        raise RuntimeError(f"camera {CAMERA!r} has no 'personally identifiable' zone; "
                           "refusing to share it unblurred")
    out, _ = share_paths(night)
    tmp = Path(tempfile.mkdtemp(prefix="sky-share-"))
    try:
        res = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), str(tmp / "in%04d.png")],
                             capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg could not read {src.name}: {res.stderr.strip()[-400:]}")
        frames = sorted(tmp.glob("in*.png"))
        if not frames:
            raise RuntimeError(f"no frames in {src.name}")
        mask = None
        for i, fp in enumerate(frames):
            img = cv2.imread(str(fp))
            h, w = img.shape[:2]
            if mask is None:
                # zone points are fractions of the full 2304x1296 frame; the GIF is
                # its top GIF_CROP_H rows, scaled -- so draw at full-frame aspect and crop
                full_h = round(w * 1296 / 2304)
                mask = _veh._zone_mask(pts, w, full_h)[:h]
                k = (max(w, h) // 18) | 1                  # same strength as scrub_pii_image
            blurred = cv2.GaussianBlur(img, (k, k), 0)
            img[mask > 0] = blurred[mask > 0]
            cv2.imwrite(str(tmp / f"f{i:04d}.png"), img)
        _encode_gif(tmp, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out, al


def share_composite(night: dt.date, conn, log=print, force: bool = False) -> dict:
    """Blur, upload and return {url, uploaded_at, cached, ...}. Re-uses an earlier
    upload unless `force` (e.g. after the zones or their alignment changed)."""
    import httpx
    prev = None if force else shared(night)
    if prev:
        return {**prev, "cached": True}
    public, al = blur_public_gif(night, conn, log=log)
    with open(public, "rb") as f:
        r = httpx.post(SHARE_HOST, data={"reqtype": "fileupload"},
                       files={"fileToUpload": (f"meteors-{night:%Y%m%d}.gif", f, "image/gif")},
                       timeout=120, headers={"User-Agent": "smart-home-night-sky"})
    url = r.text.strip()
    if r.status_code != 200 or not url.startswith("https://"):
        raise RuntimeError(f"catbox.moe upload failed: HTTP {r.status_code}: {url[:300]}")
    rec = {"url": url, "uploaded_at": dt.datetime.now().isoformat(timespec="seconds"),
           "source_mtime": composite_path(night).stat().st_mtime,
           "camera_angle": round(al["angle"], 2), "camera_shift": [round(al["dx"]), round(al["dy"])]}
    share_paths(night)[1].write_text(json.dumps(rec, indent=1))
    log(f"[sky] {night}: shared {public.name} -> {url}")
    return {**rec, "cached": False}
