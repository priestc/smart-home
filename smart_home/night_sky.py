"""Night sky: find meteors in the window camera's overnight recordings.

Started 12/14 after the user saw a shooting star driving home on 12/13 --
the Geminid peak. A scan of that night's footage found 64 meteors (36 checked
by eye, all real), so this is now a nightly job (`smart-home sky-scan`, run
each morning by smart-home-sky-scan.timer, before the 7-day prune).

How a meteor is told apart:
  * per frame, a *transient* is sky brighter than the max of the frames 2-3 s
    before AND after it -- stars and static lights cancel out;
  * transients are linked into tracks; a meteor is short (<= MAX_DUR s),
    streaky or fast, and bright;
  * not a meteor: anything near a long (> LONG_DUR s) track -- planes and
    satellites take minutes to cross; moments when many places light up at
    once -- headlights, the camera switching day/night mode; and twilight
    (segments whose sky isn't dark are skipped).
Each meteor gets a 10 s clip and a stacked image (the brightest value of
each pixel over the meteor's frames, so the streak shows whole).
"""
from __future__ import annotations

import datetime as dt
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
SKY_H = 560                # only the top of the 2304x1296 frame is sky
THR = 28                   # brightness above the before/after max
MIN_AREA = 3
LAG = (8, 12)              # frames compared before/after (~2-3 s at night's ~4 fps)
# Horizon (full-res x, y): sky is above it. Same camera framing as cameras.json.
HORIZON = [(0, 330), (400, 340), (600, 344), (840, 356), (1120, 380), (1400, 410),
           (1600, 470), (1720, 480), (2000, 470), (2304, 510)]
DARK_SKY_MAX = 120         # median sky gray: night-mode ~74 (high gain), twilight/day 150+
MAX_DUR = 6.0
LONG_DUR = 8.0
CLIP_PRE, CLIP_LEN = 4.0, 10.0


def _sky_mask():
    import cv2
    import numpy as np
    m = np.zeros((SKY_H // S, 2304 // S), np.uint8)
    pts = [(0, 0)] + [(x, y - 16) for x, y in HORIZON] + [(2304, 0)]
    cv2.fillPoly(m, [np.array([(x // S, y // S) for x, y in pts], np.int32)], 1)
    m[:100 // S, :700 // S] = 0     # on-screen clock
    return m


def seg_start(path) -> dt.datetime:
    d, t = re.search(r"(\d{8})-(\d{6})", str(path)).groups()
    return dt.datetime.strptime(d + t, "%Y%m%d%H%M%S")


def scan_segment(path: str) -> dict:
    """Transient blobs in one recording segment (run in a worker process)."""
    import cv2
    import numpy as np
    cv2.setNumThreads(1)           # one decoder thread per worker (12/14: 8 workers
                                   # with default threads pushed tank2's load to 114)
    t0 = seg_start(path)
    mask = _sky_mask()
    cap = cv2.VideoCapture(path, cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
    frames, ts = [], []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        g = cv2.cvtColor(f[:SKY_H], cv2.COLOR_BGR2GRAY)
        frames.append(cv2.resize(g, (2304 // S, SKY_H // S), interpolation=cv2.INTER_AREA))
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
    from multiprocessing import Pool
    from smart_home.db import open_db
    conn = open_db(db_path)
    key = night.isoformat()
    if conn.execute("SELECT 1 FROM sky_scans WHERE night=?", (key,)).fetchone() and not force:
        log(f"[sky] {key} already scanned (use --force to redo)")
        return {}
    segs = night_segments(night)
    if not segs:
        raise RuntimeError(f"no recordings for the night of {key} in {REC_DIR}")
    log(f"[sky] scanning {len(segs)} segments for the night of {key} with {workers} workers")
    results, errors = [], []
    with Pool(workers) as pool:
        for i, r in enumerate(pool.imap_unordered(scan_segment, [str(p) for p in segs]), 1):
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
    return {"night": key, "meteors": saved, "dark_segments": len(dark), "errors": errors}
