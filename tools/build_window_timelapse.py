#!/usr/bin/env python3
"""Build a 30-second day timelapse from window-camera recording segments.

For a given local calendar day, sample one frame on an even wall-clock grid
from midnight to midnight (900 frames = 30s at 30fps) and encode them into a
small MP4 kept forever in OUT_DIR. The pruner runs this (for every complete day
that lacks a timelapse) BEFORE it deletes that day's 5-minute segments, so the
day survives as a timelapse even after the raw footage is gone.

Why a wall-clock grid: the timelapse stays time-of-day accurate even when the
stream had a gap (camera dropped, tank2 down) -- a gap simply holds the last
frame, so noon is always ~halfway through and the day reads midnight->midnight.
Frames are sampled with ffmpeg fast seek (-ss before -i), which is cheap on the
short segments, and the whole job runs at nice 19 to stay gentle on tank2.

Segments are named window-YYYYMMDD-HHMMSS.mp4, timestamped in tank2 local time
(authoritative; the camera's burned-in on-screen clock is cosmetically off and
not used here).

Usage:
  build_window_timelapse.py [--date YYYYMMDD] [--rec-dir DIR] [--out-dir DIR]
                            [--force]
  With no --date: build a timelapse for every complete day (strictly before
  today, local) that has segments but no timelapse yet.

Env fallbacks: REC_DIR, TIMELAPSE_DIR.
"""
import argparse
import datetime as dt
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

N_FRAMES = 900            # 30 s * 30 fps
FPS = 30
DAY_SECONDS = 86400
INTERVAL = DAY_SECONDS / N_FRAMES   # 96 s between sampled frames
SEG_LEN_S = 300           # nominal segment length; extraction failure => gap
SCALE_W = 1280            # downscale width for a compact timelapse

SEG_RE = re.compile(r"window-(\d{8})-(\d{6})\.mp4$")


def seg_start_epoch(path):
    """Local epoch seconds encoded in a segment's filename, or None."""
    m = SEG_RE.search(os.path.basename(path))
    if not m:
        return None
    try:
        t = dt.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return time.mktime(t.timetuple())


def day_bounds(date):
    start = time.mktime(dt.datetime(date.year, date.month, date.day).timetuple())
    return start, start + DAY_SECONDS


def segments_for_day(rec_dir, date):
    """(start_epoch, path) for segments overlapping the day, sorted by start.

    Includes one segment that started up to SEG_LEN_S before midnight, so a
    segment straddling midnight still covers the day's first grid points.
    """
    start, end = day_bounds(date)
    out = []
    for p in glob.glob(os.path.join(rec_dir, "window-*.mp4")):
        s = seg_start_epoch(p)
        if s is not None and (start - SEG_LEN_S) <= s < end:
            out.append((s, p))
    out.sort()
    return out


def covering_segment(segs, t):
    """Latest segment whose [start, start+SEG_LEN_S) contains t, else None."""
    chosen = None
    for s, p in segs:
        if s <= t:
            chosen = (s, p)
        else:
            break
    if chosen and t - chosen[0] < SEG_LEN_S:
        return chosen
    return None


def extract_frame(seg_path, offset, dst):
    """Fast-seek one frame; return True on success."""
    cmd = [
        "ffmpeg", "-nostdin", "-ss", f"{offset:.3f}", "-i", seg_path,
        "-frames:v", "1", "-vf", f"scale={SCALE_W}:-2", "-q:v", "3",
        "-y", dst, "-loglevel", "error",
    ]
    try:
        subprocess.run(cmd, check=True, timeout=30)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return os.path.exists(dst) and os.path.getsize(dst) > 0


def build_day(date, rec_dir, out_dir, force=False):
    out_path = os.path.join(out_dir, f"timelapse-{date:%Y%m%d}.mp4")
    if os.path.exists(out_path) and not force:
        print(f"timelapse {date:%Y-%m-%d}: already exists, skipping")
        return True
    segs = segments_for_day(rec_dir, date)
    if not segs:
        print(f"timelapse {date:%Y-%m-%d}: no segments, skipping")
        return True  # nothing to do is not a failure

    day_start, _ = day_bounds(date)
    tmp = tempfile.mkdtemp(prefix="timelapse_")
    try:
        frames = []          # dst paths in grid order; None where missing
        first_real = None
        for i in range(N_FRAMES):
            t = day_start + i * INTERVAL
            dst = os.path.join(tmp, f"f_{i:04d}.jpg")
            seg = covering_segment(segs, t)
            ok = seg is not None and extract_frame(seg[1], t - seg[0], dst)
            if ok:
                if first_real is None:
                    first_real = dst
                frames.append(dst)
            else:
                frames.append(None)   # gap: fill by holding below

        if first_real is None:
            print(f"timelapse {date:%Y-%m-%d}: no frames could be extracted "
                  f"from {len(segs)} segment(s)", file=sys.stderr)
            return False

        # Fill gaps: hold the previous frame; backfill a leading gap with the
        # first real frame so every grid slot has an image (exact 30 s output).
        prev = first_real
        held = 0
        for i in range(N_FRAMES):
            if frames[i] is None:
                shutil.copyfile(prev, os.path.join(tmp, f"f_{i:04d}.jpg"))
                held += 1
            else:
                prev = frames[i]

        os.makedirs(out_dir, exist_ok=True)
        tmp_out = out_path + ".tmp.mp4"
        enc = [
            "ffmpeg", "-nostdin", "-framerate", str(FPS),
            "-i", os.path.join(tmp, "f_%04d.jpg"),
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", "-y", tmp_out, "-loglevel", "error",
        ]
        subprocess.run(enc, check=True)
        os.replace(tmp_out, out_path)   # atomic publish
        size_mb = os.path.getsize(out_path) / 1e6
        print(f"timelapse {date:%Y-%m-%d}: wrote {out_path} "
              f"({size_mb:.1f} MB, {held} held frames across gaps, "
              f"{len(segs)} segments)")
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def complete_days_with_segments(rec_dir):
    today = dt.date.today()
    days = set()
    for p in glob.glob(os.path.join(rec_dir, "window-*.mp4")):
        m = SEG_RE.search(os.path.basename(p))
        if m:
            try:
                d = dt.datetime.strptime(m.group(1), "%Y%m%d").date()
            except ValueError:
                continue
            if d < today:
                days.add(d)
    return sorted(days)


def main():
    os.nice(19)  # be gentle on tank2
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYYMMDD; default = all complete days")
    ap.add_argument("--rec-dir",
                    default=os.environ.get("REC_DIR",
                                           os.path.expanduser("~/camera-recordings/window")))
    ap.add_argument("--out-dir",
                    default=os.environ.get("TIMELAPSE_DIR",
                                           os.path.expanduser("~/camera-recordings/window-timelapses")))
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.date:
        try:
            dates = [dt.datetime.strptime(args.date, "%Y%m%d").date()]
        except ValueError:
            print(f"bad --date {args.date!r}, expected YYYYMMDD", file=sys.stderr)
            return 2
    else:
        dates = complete_days_with_segments(args.rec_dir)
        if not dates:
            print("no complete days with segments yet; nothing to build")
            return 0

    ok = True
    for d in dates:
        if not build_day(d, args.rec_dir, args.out_dir, force=args.force):
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
