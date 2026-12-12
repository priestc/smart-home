#!/usr/bin/env python3
"""Offline evaluator for the vehicle departure/arrival detector.

Replays recorded footage through the EXACT detection logic the live watcher uses
(smart_home.vehicles._gate_decide for stage 1, .detect for stage 2) and scores
when it decides a vehicle left / returned against the hand-confirmed ground-truth
times in smart_home/vehicle_detection_truth.json.

This lets you iterate on the detector without waiting for real departures: change
a threshold or the model, re-run, see whether each labelled event is still caught
within tolerance. Detection here is deliberately offline/after-the-fact -- the
label counts as a hit when the decided time lands in [truth, truth + tolerance_s]
(detecting earlier is a premature/false trigger).

Footage per label is cut from the raw recordings in ~/camera-recordings/<camera>/
(a window of --pre seconds before to --post after the truth time), so run this on
the machine that has the recordings and can reach the service delegator (tank2),
using the smart-home venv python:

    ~/.local/share/pipx/venvs/smart-home/bin/python3 tools/eval_vehicle_detector.py

Caveat: wall-clock frame timing assumes the eval window is gap-free (true for the
departure labels). A window straddling a footage gap will mis-time frames after
the gap; prefer gap-free windows for scoring.
"""
from __future__ import annotations

import argparse
import datetime
import subprocess
import sys
import tempfile
from pathlib import Path

from smart_home import camera as _camera
from smart_home import vehicles as V


def _epoch(local_str: str) -> float:
    return datetime.datetime.strptime(local_str, "%Y-%m-%d %H:%M:%S").timestamp()


def _fmt(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _zone_for(camera: str, zone: str):
    """Return (points, pad, scene_hint, mask_points) for a camera zone, matching
    the live watcher's config, or (None, ...) if the zone polygon is missing."""
    cam = next((c for c in _camera.load_config() if c["name"] == camera), None)
    if cam is None:
        return None, None, None, None
    pts = V._zone_points(cam, zone)
    pad, hint, mask_zone, mask_points = V.DEFAULT_PAD, "", None, None
    for wv in V.load_config():
        if wv.get("camera") == camera and wv.get("zone") == zone:
            pad = wv.get("pad", V.DEFAULT_PAD)
            hint = wv.get("scene_hint", "")
            mask_zone = wv.get("mask_zone")
            mask_points = wv.get("mask_points")
            break
    else:
        for wv in V.DEFAULT_WATCH:
            if wv["camera"] == camera and wv["zone"] == zone:
                hint = wv.get("scene_hint", "")
                mask_zone = wv.get("mask_zone")
                mask_points = wv.get("mask_points")
    if mask_points is None and mask_zone:
        mask_points = V._zone_points(cam, mask_zone)
    if mask_points is None:
        mask_points = pts     # default: shape the model crop to the detection zone
    return pts, pad, hint, mask_points


def _extract_frames(clip: Path, fps: float, out_dir: Path) -> list[Path]:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(clip),
         "-vf", f"fps={fps}", "-q:v", "3", str(out_dir / "f-%05d.jpg")],
        check=True)
    return sorted(out_dir.glob("f-*.jpg"))


def replay(label: dict, pre: float, post: float, fps: float,
           verbose: bool) -> dict:
    """Replay the detector over one label's footage window. Returns a result
    dict with the detected events and the scored outcome."""
    import cv2

    camera, zone, event = label["camera"], label["zone"], label["event"]
    truth = _epoch(label["truth_local"])
    name = f"{camera}/{zone}"
    log = (lambda m: print("   " + m)) if verbose else (lambda m: None)

    pts, pad, hint, mask_points = _zone_for(camera, zone)
    if not pts:
        return {"label": label, "error": f"no polygon zone {name} in cameras.json"}

    win_start = datetime.datetime.fromtimestamp(truth - pre)
    win_end = datetime.datetime.fromtimestamp(truth + post)
    with tempfile.TemporaryDirectory() as td:
        clip = Path(td) / "window.mp4"
        err = V._cut_event_clip(camera, win_start, win_end, clip, log)
        if err:
            return {"label": label, "error": err}
        frames = _extract_frames(clip, fps, Path(td))
        if not frames:
            return {"label": label, "error": "no frames extracted from window"}

        st = {"active": False, "quiet_since": None, "base": None, "prev": None,
              "last_model": 0.0, "present": None}
        mask = None
        detected = []
        model_calls = 0
        scene_log = []          # (epoch, scene) per frame, for event back-timing

        def gray_and_bytes(path: Path):
            data = path.read_bytes()
            import numpy as np
            g = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
            return g, data

        for i, fp in enumerate(frames):
            now = (truth - pre) + i / fps
            gray, jpg = gray_and_bytes(fp)
            if gray is None:
                continue
            h, w = gray.shape[:2]
            if mask is None:
                mask = V._zone_mask(pts, w, h)
            sig = V._signature(gray, mask)
            if st["base"] is None:
                st["base"] = sig
                st["prev"] = sig
            motion = V._masked_diff(sig, st["prev"], mask)
            scene = V._masked_diff(sig, st["base"], mask)
            st["prev"] = sig
            scene_log.append((now, scene))

            reason = V._gate_decide(st, sig, motion, scene, now, name, log)
            if not reason:
                continue
            st["last_model"] = now
            model_calls += 1
            res, derr = V.detect(jpg, pts, pad, hint, mask_points=mask_points)
            if derr:
                log(f"[{_fmt(now)}] model error: {derr}")
                st["base"] = sig
                continue
            present = bool(res["vehicle_present"])
            log(f"[{_fmt(now)}] {reason}: present={present} ({res.get('_model')})")
            cur = st["present"]
            if cur is None:
                st["present"] = present          # establish baseline, no event
            elif present != cur and scene <= V.SCENE_CHANGE:
                # pixel-veto: a flip needs the zone to actually look changed
                log(f"[{_fmt(now)}] model flip to "
                    f"{'present' if present else 'absent'} vetoed "
                    f"(scene={scene:.3f} ≤ {V.SCENE_CHANGE})")
            elif present != cur:
                # confirm with the next frame, mirroring vehicles._check
                conf = True
                if i + 1 < len(frames):
                    g2, j2 = gray_and_bytes(frames[i + 1])
                    r2, e2 = V.detect(j2, pts, pad, hint, mask_points=mask_points)
                    model_calls += 1
                    conf = (not e2) and r2 is not None and bool(r2["vehicle_present"]) == present
                if conf:
                    ev = "returned" if present else "left"
                    ev_now = V._backtrack_event_time(scene_log, scene, now)
                    detected.append({"time": ev_now, "event": ev,
                                     "vehicle_type": res.get("vehicle_type")})
                    st["present"] = present
                    log(f"[{_fmt(ev_now)}] -> {ev.upper()} (confirmed at "
                        f"{_fmt(now)}, back-timed to the transition)")
                else:
                    log(f"[{_fmt(now)}] flip not confirmed; ignored")
            st["base"] = sig

    # Score: the detection of the labelled event type closest to truth.
    tol = label.get("_tolerance_s", 60)
    same = [d for d in detected if d["event"] == event]
    outcome, lag, detected_at = "missed", None, None
    if same:
        best = min(same, key=lambda d: abs(d["time"] - truth))
        lag = best["time"] - truth
        detected_at = best["time"]
        if lag < 0:
            outcome = "premature"
        elif lag <= tol:
            outcome = "correct"
        else:
            outcome = "late"
    extra = [d for d in detected if not (d["event"] == event and detected_at
             and d["time"] == detected_at)]
    return {"label": label, "outcome": outcome, "lag_s": lag,
            "detected_at": detected_at, "model_calls": model_calls,
            "detected": detected, "false_events": extra}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pre", type=float, default=90.0,
                    help="seconds of footage before the truth time (default 90)")
    ap.add_argument("--post", type=float, default=90.0,
                    help="seconds of footage after the truth time (default 90)")
    ap.add_argument("--fps", type=float, default=1.0,
                    help="frame sample rate, matching the 1fps source (default 1)")
    ap.add_argument("--only", choices=["left", "returned"],
                    help="only score this event type")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="print every gate trigger and model result")
    args = ap.parse_args()

    gt = V.load_ground_truth()
    tol = gt.get("tolerance_s", 60)
    labels = [dict(l, _tolerance_s=tol) for l in gt.get("labels", [])
              if l.get("truth_local") and (not args.only or l["event"] == args.only)]
    if not labels:
        print("No scored ground-truth labels found "
              "(need truth_local set in vehicle_detection_truth.json).")
        return 1

    print(f"Evaluating {len(labels)} label(s), tolerance {tol}s, "
          f"window -{args.pre:.0f}s/+{args.post:.0f}s @ {args.fps}fps\n")
    results = []
    for lab in labels:
        print(f"● {lab['camera']}/{lab['zone']} {lab['event']} "
              f"truth={lab['truth_local']}")
        r = replay(lab, args.pre, args.post, args.fps, args.verbose)
        results.append(r)
        if r.get("error"):
            print(f"   ERROR: {r['error']}\n")
            continue
        o = r["outcome"]
        if o == "missed":
            print(f"   MISSED — detector never reported '{lab['event']}' "
                  f"in the window ({r['model_calls']} model calls)")
        else:
            lag = r["lag_s"]
            sign = "+" if lag >= 0 else ""
            print(f"   {o.upper()} — detected {_fmt(r['detected_at'])} "
                  f"({sign}{lag:.0f}s vs truth; tolerance {tol}s, "
                  f"{r['model_calls']} model calls)")
        if r.get("false_events"):
            for d in r["false_events"]:
                print(f"   + also detected {d['event']} at {_fmt(d['time'])}")
        print()

    scored = [r for r in results if not r.get("error")]
    by = {}
    for r in scored:
        by[r["outcome"]] = by.get(r["outcome"], 0) + 1
    correct = [r for r in scored if r["outcome"] == "correct"]
    print("=== summary ===")
    print(f"  {len(scored)} scored: " +
          ", ".join(f"{k}={v}" for k, v in sorted(by.items())) or "  none")
    if correct:
        mean_lag = sum(r["lag_s"] for r in correct) / len(correct)
        print(f"  mean detection lag on hits: +{mean_lag:.0f}s")
    errs = [r for r in results if r.get("error")]
    if errs:
        print(f"  {len(errs)} label(s) could not be scored (see ERROR above)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
