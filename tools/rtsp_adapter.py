#!/usr/bin/env python3
"""RTSP -> HTTP snapshot adapter (and optional recorder).

A single ffmpeg holds the one RTSP session to the camera and fans it out to
both outputs at once (a tee): a continuously-overwritten latest.jpg (1 fps),
served over HTTP so smart-home can treat the camera as an ordinary pull-snapshot
camera, and -- when REC_DIR is set -- segmented MP4 recordings. A watchdog
restarts ffmpeg if the stream drops.

Why one ffmpeg for both: this camera's RTSP server drops the control channel
under concurrent sessions. Pulling snapshots and recording as two separate
ffmpeg connections put two continuous sessions on it and triggered periodic
"CSeq N expected, 0 received" freezes. One session avoids that entirely.

Endpoints (same contract as the emulator bridge, so the 'window' camera can be
repointed here with no other change):
  GET /snapshot -> newest JPEG (image/jpeg); 500 if no frame yet
  GET /vitals   -> JSON {uptime_s, frame_age_s, ffmpeg_restarts, gaps_total, ...}
  GET /gaps     -> JSON {count, missing_s, recent:[...]} of detected footage gaps
  GET /health   -> text status

A gap watchdog watches frame freshness: whenever recorded frames skip ahead by
more than RTSP_GAP_THRESHOLD_S (a stall or an ffmpeg restart), the missing
stretch is appended to footage-gaps.jsonl in REC_DIR, so glitches in the footage
are recorded rather than lost.

Config via env:
  RTSP_URL            (required) e.g. rtsp://user:pass@192.168.1.223:554/live0
  RTSP_ADAPTER_PORT   default 8098
  RTSP_FPS            default 1
  RTSP_IO_TIMEOUT_S   ffmpeg socket I/O timeout, default 15
  RTSP_STALE_KILL_S   kill+respawn ffmpeg if no fresh frame for this long, default 8
  RTSP_STALE_SERVE_S  /snapshot returns 503 if newest frame is older, default 20
  RTSP_TERM_GRACE_S   wait for TEARDOWN before SIGKILL, default 1
  RTSP_TRANSPORT      tcp (default) or udp
  REC_DIR             if set, also record segmented MP4s into this dir
  REC_SEGMENT_S       segment length in seconds, default 300

Errors are never swallowed: ffmpeg stderr is logged and surfaced via /health and
/vitals; /snapshot returns 500 when no frame exists and 503 when the newest frame
is stale (never a stale frame dressed up as live); and a watchdog kills a wedged
ffmpeg so a half-open RTSP stream can't freeze the stream indefinitely.
"""
import os
import sys
import time
import json
import threading
import subprocess
import tempfile
import urllib.parse
import http.server
import socketserver

RTSP_URL = os.environ.get("RTSP_URL", "")
PORT = int(os.environ.get("RTSP_ADAPTER_PORT", "8098"))
FPS = os.environ.get("RTSP_FPS", "1")
# Socket I/O timeout. Kept as a backstop ABOVE STALE_KILL_S: it only fires for a
# truly dead socket, and does so by aborting ffmpeg without an RTSP TEARDOWN. We
# want the stall watchdog (graceful SIGTERM -> TEARDOWN) to win first on this
# camera, whose RTSP server misbehaves if a session is left dangling, so this
# stays comfortably higher than STALE_KILL_S.
IO_TIMEOUT_S = float(os.environ.get("RTSP_IO_TIMEOUT_S", "15"))
# Kill+respawn ffmpeg once frames have been frozen this long. This is the single
# biggest lever on footage-gap length: a frozen stream loses footage for roughly
# this long plus the reconnect, so it is kept short (a handful of missed 1-fps
# frames is already a real stall, not jitter).
STALE_KILL_S = float(os.environ.get("RTSP_STALE_KILL_S", "8"))
STALE_SERVE_S = float(os.environ.get("RTSP_STALE_SERVE_S", "20"))
# Grace after a (re)start before the watchdog may judge staleness. latest.jpg
# keeps its old mtime across a restart, so frame_age is already large the moment
# a new ffmpeg starts; without this grace the watchdog would kill every fresh
# ffmpeg before it can connect and produce its first frame (a restart spiral).
# Comfortably longer than a normal RTSP connect + first-keyframe (a few seconds).
STARTUP_GRACE_S = float(os.environ.get("RTSP_STARTUP_GRACE_S", "18"))
# How long to wait after SIGTERM (for ffmpeg to send RTSP TEARDOWN, so the
# camera frees the session) before SIGKILL. TEARDOWN is near-instant when the
# control channel is alive; this only stretches out for a wedged one.
#
# Measured 12/12-12/13: TEARDOWN timed out on 35 of 35 kills (the control
# channel is already dead by the time frames stop), so a long grace only added
# ~5s to every footage gap, and reconnecting right after the SIGKILL caused no
# trouble. Kept short.
TERM_GRACE_S = float(os.environ.get("RTSP_TERM_GRACE_S", "1"))
# The camera's RTSP server sometimes answers ffmpeg's keepalive with CSeq 0
# ("CSeq N expected, 0 received"). After that the session never recovers: frames
# stop ~immediately. That was 22 of 35 stalls over 12/12-12/13. Rather than
# wait out STALE_KILL_S, ffmpeg is killed the moment this line appears, and
# without a TEARDOWN (the control channel it would travel on is the broken part).
FATAL_STDERR = ("expected, 0 received",)
# tcp (default) or udp. With udp the media no longer shares the TCP control
# channel, which may sidestep the CSeq desync above; try it if stalls persist.
RTSP_TRANSPORT = os.environ.get("RTSP_TRANSPORT", "tcp")
REC_DIR = os.environ.get("REC_DIR", "").strip()
REC_SEGMENT_S = os.environ.get("REC_SEGMENT_S", "300")
# A footage gap is logged when frames stop arriving for longer than this. At
# 1 fps the normal frame-to-frame delta is ~1s; a jump beyond this means the
# stream stalled or ffmpeg restarted and that stretch of footage was never
# recorded.
GAP_THRESHOLD_S = float(os.environ.get("RTSP_GAP_THRESHOLD_S", "3"))
WORKDIR = tempfile.mkdtemp(prefix="rtsp_adapter_")
LATEST = os.path.join(WORKDIR, "latest.jpg")
# Name this camera for the gap log. Defaults to the recording folder's name
# (e.g. .../camera-recordings/window -> "window"), matching the segment prefix.
CAMERA_NAME = (os.environ.get("CAMERA_NAME", "").strip()
               or (os.path.basename(REC_DIR.rstrip("/")) if REC_DIR else "camera"))
# Append-only log of detected footage gaps. Kept alongside the recordings so it
# survives adapter restarts; falls back to the workdir when not recording.
GAP_LOG = os.path.join(REC_DIR or WORKDIR, "footage-gaps.jsonl")

START_TS = time.time()
_restarts = 0
_last_stderr = ""
_ffmpeg_alive = False
_proc = None  # current ffmpeg Popen, for the stall watchdog to kill
_ff_start_ts = 0.0  # when the current ffmpeg started (for the startup grace)
# Why the last ffmpeg was killed, for the gap log's "cause". _last_stderr can't
# serve: by the time frames resume it holds the new ffmpeg's startup chatter.
_stall_reason = ""


def _kill_now(proc, reason):
    """SIGKILL ffmpeg straight away (no TEARDOWN) and note why."""
    global _stall_reason
    _stall_reason = reason
    print(f"[rtsp-adapter] {reason}; killing ffmpeg now", flush=True)
    try:
        proc.kill()
    except Exception as e:
        print(f"[rtsp-adapter] kill failed: {e}", flush=True)


def run_ffmpeg():
    global _restarts, _last_stderr, _ffmpeg_alive, _proc, _ff_start_ts
    while True:
        cmd = [
            "ffmpeg", "-nostdin", "-rtsp_transport", RTSP_TRANSPORT,
            # socket I/O timeout: without this a half-open RTSP stream makes
            # ffmpeg block forever instead of exiting, so it never restarts.
            "-timeout", str(int(IO_TIMEOUT_S * 1_000_000)),
            "-i", RTSP_URL,
            "-loglevel", "warning",
        ]
        # Output 1: the 1-fps snapshot JPEG (decoded + re-encoded).
        cmd += [
            "-map", "0:v:0", "-an", "-r", FPS, "-q:v", "3",
            "-update", "1", "-y", LATEST,
        ]
        # Output 2 (optional): segmented recording, stream-copied so it adds no
        # decode cost and stays crash-resilient (fragmented MP4). Same single
        # RTSP session as the snapshot output above.
        if REC_DIR:
            seg = os.path.join(REC_DIR, "window-%Y%m%d-%H%M%S.mp4")
            cmd += [
                "-map", "0:v:0", "-an", "-c:v", "copy",
                "-f", "segment", "-segment_time", REC_SEGMENT_S,
                "-segment_format", "mp4",
                "-segment_format_options",
                "movflags=+frag_keyframe+empty_moov+default_base_moof",
                "-reset_timestamps", "1", "-strftime", "1",
                seg,
            ]
        print(f"[rtsp-adapter] starting ffmpeg -> {LATEST}"
              f"{' + recording ' + REC_DIR if REC_DIR else ''}", flush=True)
        try:
            proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
            _proc = proc
            _ff_start_ts = time.time()
            _ffmpeg_alive = True
            # drain stderr so it never blocks; keep the last line for diagnostics
            for raw in proc.stderr:
                line = raw.decode(errors="replace").strip()
                if line:
                    _last_stderr = line
                    print(f"[ffmpeg] {line}", flush=True)
                    if any(s in line for s in FATAL_STDERR) and proc.poll() is None:
                        _kill_now(proc, f"RTSP session desynced ({line})")
            proc.wait()
        except Exception as e:
            _last_stderr = f"spawn failed: {e}"
            print(f"[rtsp-adapter] {_last_stderr}", flush=True)
        _ffmpeg_alive = False
        _proc = None
        _restarts += 1
        # Short backoff before reconnecting. The watchdog's kill path sends an
        # RTSP TEARDOWN first, so the camera has already freed the session and a
        # quick reconnect won't trip its concurrent-session flaw; a brief pause
        # still avoids hammering when the camera is refusing connections.
        print(f"[rtsp-adapter] ffmpeg exited (restart #{_restarts}); retrying in 1s", flush=True)
        time.sleep(1)


def stall_watchdog():
    """Kill ffmpeg if it stays alive but stops producing frames.

    The -timeout flag handles most half-open sockets, but belt-and-suspenders:
    if the newest frame goes older than STALE_KILL_S while ffmpeg is still
    'alive', the decode has wedged -- kill it so run_ffmpeg() respawns.

    Two guards keep this from spiralling:
      * a STARTUP_GRACE_S window after each (re)start, because latest.jpg keeps
        its old mtime across a restart -- without the grace the watchdog would
        kill a fresh ffmpeg before it ever connects; and
      * SIGTERM first (so ffmpeg sends RTSP TEARDOWN and the camera frees the
        session) before SIGKILL, so a kill can't leak a session on the camera.
    """
    global _stall_reason
    while True:
        time.sleep(1)  # poll often so a stall is caught within ~1s of the threshold
        proc = _proc
        if proc is None or not _ffmpeg_alive:
            continue
        if time.time() - _ff_start_ts < STARTUP_GRACE_S:
            continue  # let a fresh ffmpeg connect and emit its first frame
        age = frame_age()
        if age is not None and age > STALE_KILL_S:
            print(f"[rtsp-adapter] watchdog: frame_age={age:.0f}s > {STALE_KILL_S}s; "
                  f"terminating wedged ffmpeg (graceful TEARDOWN)", flush=True)
            _stall_reason = (f"no frames for {STALE_KILL_S:.0f}s; "
                             f"ffmpeg last said: {_last_stderr or 'nothing'}")
            try:
                proc.terminate()  # SIGTERM -> ffmpeg tears the RTSP session down
                try:
                    proc.wait(timeout=TERM_GRACE_S)
                except subprocess.TimeoutExpired:
                    print("[rtsp-adapter] watchdog: TEARDOWN timed out; SIGKILL",
                          flush=True)
                    proc.kill()
            except Exception as e:
                print(f"[rtsp-adapter] watchdog kill failed: {e}", flush=True)


def frame_age():
    try:
        return time.time() - os.path.getmtime(LATEST)
    except OSError:
        return None


def rec_segment_age():
    """Seconds since the newest recording segment was last written, or None."""
    if not REC_DIR:
        return None
    try:
        newest = max(
            (os.path.getmtime(os.path.join(REC_DIR, f))
             for f in os.listdir(REC_DIR) if f.endswith(".mp4")),
            default=None,
        )
    except OSError:
        return None
    return None if newest is None else time.time() - newest


_PREV_REC_END = None  # set at startup: when the previous run's recording ended


def _last_segment_end():
    """mtime of the newest recording segment = when recording last wrote."""
    try:
        segs = [os.path.join(REC_DIR, f) for f in os.listdir(REC_DIR)
                if f.startswith(CAMERA_NAME + "-") and f.endswith(".mp4")]
        return max(os.path.getmtime(p) for p in segs) if segs else None
    except OSError as e:
        print(f"[rtsp-adapter] could not read {REC_DIR} for the downtime gap: {e}", flush=True)
        return None


def _iso(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _append_gap(rec):
    try:
        with open(GAP_LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        # Surface it (never swallow): the detector keeps running, but say the
        # log write failed so the gap isn't lost silently.
        print(f"[rtsp-adapter] could not write gap log {GAP_LOG}: {e}", flush=True)


def read_gaps():
    """Every logged gap, oldest first, from the durable JSONL log."""
    out = []
    try:
        with open(GAP_LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def gap_summary(limit=50):
    """limit=0 returns every logged gap (for the gap log / statistics pages)."""
    gaps = read_gaps()
    total = round(sum(g.get("duration_s", 0) or 0 for g in gaps), 1)
    recent = list(reversed(gaps))  # newest first
    if limit:
        recent = recent[:limit]
    return {"count": len(gaps), "missing_s": total,
            "threshold_s": GAP_THRESHOLD_S, "camera": CAMERA_NAME,
            "last": recent[0] if recent else None, "recent": recent}


def gap_watchdog():
    """Log a footage gap whenever recorded frames skip ahead by > threshold.

    The snapshot JPEG (latest.jpg) is rewritten once per frame; its mtime is the
    wall-clock time of the newest frame. When the stream stalls or ffmpeg is
    restarted, that mtime stops advancing, then jumps forward when frames resume.
    A forward jump larger than the normal cadence is exactly the stretch of
    footage that was never captured -- we record [last good frame, first new
    frame] with whatever ffmpeg last said, so the cause is visible too.
    """
    global _stall_reason
    last = None
    while last is None:  # wait for the very first frame before tracking
        time.sleep(1)
        try:
            last = os.path.getmtime(LATEST)
        except OSError:
            last = None
    # Footage lost while this adapter wasn't running at all (tank2 down or
    # rebooting, service stopped/restarted): from the end of the last segment
    # written before startup to this run's first frame. The SD card in the
    # camera still has it -- see `smart-home sd-card`.
    if _PREV_REC_END and last - _PREV_REC_END > GAP_THRESHOLD_S:
        rec = {"camera": CAMERA_NAME, "gap_start": _iso(_PREV_REC_END), "gap_end": _iso(last),
               "duration_s": round(last - _PREV_REC_END, 1), "restarts": _restarts,
               "ffmpeg": "recorder not running (tank2 down, rebooting, or service restarted)"}
        _append_gap(rec)
        print(f"[rtsp-adapter] footage gap while not running: {rec['duration_s']}s "
              f"({rec['gap_start']} -> {rec['gap_end']})", flush=True)
    while True:
        time.sleep(1)
        try:
            m = os.path.getmtime(LATEST)
        except OSError:
            continue
        if m <= last:
            continue  # no new frame yet; an open gap isn't closed until one lands
        delta = m - last
        if delta > GAP_THRESHOLD_S:
            rec = {
                "camera": CAMERA_NAME,
                "gap_start": _iso(last),
                "gap_end": _iso(m),
                "duration_s": round(delta, 1),
                "restarts": _restarts,
                # A gap with no kill behind it is the camera pausing on its own
                # (Wi-Fi), not a restart.
                "ffmpeg": _stall_reason or f"stream paused, no restart ({_last_stderr})",
            }
            _stall_reason = ""
            _append_gap(rec)
            print(f"[rtsp-adapter] footage gap: {delta:.1f}s missing "
                  f"({rec['gap_start']} -> {rec['gap_end']}); "
                  f"restarts={_restarts}", flush=True)
        last = m


class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/vitals":
            age = frame_age()
            body = json.dumps({
                "uptime_s": int(time.time() - START_TS),
                "temperature_c": None, "wifi_rssi_dbm": None,
                "free_heap_kb": None, "psram_total_kb": None,
                "frame_age_s": round(age, 1) if age is not None else None,
                "ffmpeg_restarts": _restarts,
                "recording": bool(REC_DIR),
                "rec_segment_age_s": (round(seg, 1) if (seg := rec_segment_age()) is not None else None),
                "gaps_total": (gs := gap_summary(limit=1))["count"],
                "gaps_missing_s": gs["missing_s"],
            }).encode()
            self._send(200, body, "application/json")
            return
        if path == "/gaps":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                limit = int(qs.get("limit", ["50"])[0])
            except ValueError:
                self.send_error(400, "limit must be an integer (0 = all)")
                return
            self._send(200, json.dumps(gap_summary(limit=limit)).encode(), "application/json")
            return
        if path == "/health":
            age = frame_age()
            body = (f"ffmpeg_alive={_ffmpeg_alive} frame_age={age} "
                    f"recording={bool(REC_DIR)} rec_segment_age={rec_segment_age()} "
                    f"restarts={_restarts} last_stderr={_last_stderr!r}\n").encode()
            self._send(200, body, "text/plain")
            return
        if path != "/snapshot":
            self.send_error(404, "only /snapshot, /vitals, /health, /gaps are served")
            return
        try:
            with open(LATEST, "rb") as f:
                jpg = f.read()
            if not jpg:
                raise RuntimeError("latest frame is empty")
        except Exception as e:
            # Plain-text body (not send_error's HTML) so callers can show the
            # reason verbatim in the UI.
            reason = f"No frame yet from the camera stream. ffmpeg: {_last_stderr or 'starting up'}"
            self._send(500, reason.encode(), "text/plain")
            return
        age = frame_age()
        if age is not None and age > STALE_SERVE_S:
            # Never hand back a stale frame as if it were live -- surface it.
            reason = (f"Camera stream is stale: the newest frame is {age:.0f}s old "
                      f"(threshold {STALE_SERVE_S:.0f}s). The camera likely dropped "
                      f"its RTSP connection; reconnecting. ffmpeg: {_last_stderr or 'n/a'}")
            self._send(503, reason.encode(), "text/plain")
            return
        self._send(200, jpg, "image/jpeg")

    def log_message(self, *a):
        pass


class ThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    if not RTSP_URL:
        print("ERROR: set RTSP_URL env var", file=sys.stderr)
        sys.exit(2)
    if REC_DIR:
        os.makedirs(REC_DIR, exist_ok=True)
        _PREV_REC_END = _last_segment_end()
    threading.Thread(target=run_ffmpeg, daemon=True).start()
    threading.Thread(target=stall_watchdog, daemon=True).start()
    threading.Thread(target=gap_watchdog, daemon=True).start()
    with ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        print(f"rtsp-adapter serving on 0.0.0.0:{PORT} (fps={FPS}, workdir={WORKDIR})", flush=True)
        httpd.serve_forever()
