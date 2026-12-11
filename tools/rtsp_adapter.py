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
  GET /vitals   -> JSON {uptime_s, frame_age_s, ffmpeg_restarts, ...}
  GET /health   -> text status

Config via env:
  RTSP_URL            (required) e.g. rtsp://user:pass@192.168.1.223:554/live0
  RTSP_ADAPTER_PORT   default 8098
  RTSP_FPS            default 1
  RTSP_IO_TIMEOUT_S   ffmpeg socket I/O timeout, default 15
  RTSP_STALE_KILL_S   kill+respawn ffmpeg if no fresh frame for this long, default 25
  RTSP_STALE_SERVE_S  /snapshot returns 503 if newest frame is older, default 30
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
import http.server
import socketserver

RTSP_URL = os.environ.get("RTSP_URL", "")
PORT = int(os.environ.get("RTSP_ADAPTER_PORT", "8098"))
FPS = os.environ.get("RTSP_FPS", "1")
IO_TIMEOUT_S = float(os.environ.get("RTSP_IO_TIMEOUT_S", "15"))
STALE_KILL_S = float(os.environ.get("RTSP_STALE_KILL_S", "25"))
STALE_SERVE_S = float(os.environ.get("RTSP_STALE_SERVE_S", "30"))
# Grace after a (re)start before the watchdog may judge staleness. latest.jpg
# keeps its old mtime across a restart, so frame_age is already large the moment
# a new ffmpeg starts; without this grace the watchdog would kill every fresh
# ffmpeg before it can connect and produce its first frame (a restart spiral).
STARTUP_GRACE_S = float(os.environ.get("RTSP_STARTUP_GRACE_S", "35"))
# How long to wait after SIGTERM (for ffmpeg to send RTSP TEARDOWN, so the
# camera frees the session) before SIGKILL.
TERM_GRACE_S = float(os.environ.get("RTSP_TERM_GRACE_S", "8"))
REC_DIR = os.environ.get("REC_DIR", "").strip()
REC_SEGMENT_S = os.environ.get("REC_SEGMENT_S", "300")
WORKDIR = tempfile.mkdtemp(prefix="rtsp_adapter_")
LATEST = os.path.join(WORKDIR, "latest.jpg")

START_TS = time.time()
_restarts = 0
_last_stderr = ""
_ffmpeg_alive = False
_proc = None  # current ffmpeg Popen, for the stall watchdog to kill
_ff_start_ts = 0.0  # when the current ffmpeg started (for the startup grace)


def run_ffmpeg():
    global _restarts, _last_stderr, _ffmpeg_alive, _proc, _ff_start_ts
    while True:
        cmd = [
            "ffmpeg", "-nostdin", "-rtsp_transport", "tcp",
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
            proc.wait()
        except Exception as e:
            _last_stderr = f"spawn failed: {e}"
            print(f"[rtsp-adapter] {_last_stderr}", flush=True)
        _ffmpeg_alive = False
        _proc = None
        _restarts += 1
        print(f"[rtsp-adapter] ffmpeg exited (restart #{_restarts}); retrying in 3s", flush=True)
        time.sleep(3)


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
    while True:
        time.sleep(5)
        proc = _proc
        if proc is None or not _ffmpeg_alive:
            continue
        if time.time() - _ff_start_ts < STARTUP_GRACE_S:
            continue  # let a fresh ffmpeg connect and emit its first frame
        age = frame_age()
        if age is not None and age > STALE_KILL_S:
            print(f"[rtsp-adapter] watchdog: frame_age={age:.0f}s > {STALE_KILL_S}s; "
                  f"terminating wedged ffmpeg (graceful TEARDOWN)", flush=True)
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
            }).encode()
            self._send(200, body, "application/json")
            return
        if path == "/health":
            age = frame_age()
            body = (f"ffmpeg_alive={_ffmpeg_alive} frame_age={age} "
                    f"recording={bool(REC_DIR)} rec_segment_age={rec_segment_age()} "
                    f"restarts={_restarts} last_stderr={_last_stderr!r}\n").encode()
            self._send(200, body, "text/plain")
            return
        if path != "/snapshot":
            self.send_error(404, "only /snapshot, /vitals, /health are served")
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
    threading.Thread(target=run_ffmpeg, daemon=True).start()
    threading.Thread(target=stall_watchdog, daemon=True).start()
    with ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        print(f"rtsp-adapter serving on 0.0.0.0:{PORT} (fps={FPS}, workdir={WORKDIR})", flush=True)
        httpd.serve_forever()
