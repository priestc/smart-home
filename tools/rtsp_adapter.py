#!/usr/bin/env python3
"""RTSP -> HTTP snapshot adapter.

Decodes an RTSP stream with ffmpeg into a continuously-overwritten latest.jpg
(1 fps) and serves it over HTTP so smart-home can treat the camera as an
ordinary pull-snapshot camera. A watchdog restarts ffmpeg if the stream drops.

Endpoints (same contract as the emulator bridge, so the 'window' camera can be
repointed here with no other change):
  GET /snapshot -> newest JPEG (image/jpeg); 500 if no frame yet
  GET /vitals   -> JSON {uptime_s, frame_age_s, ffmpeg_restarts, ...}
  GET /health   -> text status

Config via env:
  RTSP_URL            (required) e.g. rtsp://user:pass@192.168.1.223:554/live0
  RTSP_ADAPTER_PORT   default 8098
  RTSP_FPS            default 1

Errors are never swallowed: ffmpeg stderr is logged and surfaced via /health and
/vitals, and /snapshot returns 500 with the reason when no frame is available.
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
WORKDIR = tempfile.mkdtemp(prefix="rtsp_adapter_")
LATEST = os.path.join(WORKDIR, "latest.jpg")

START_TS = time.time()
_restarts = 0
_last_stderr = ""
_ffmpeg_alive = False


def run_ffmpeg():
    global _restarts, _last_stderr, _ffmpeg_alive
    while True:
        cmd = [
            "ffmpeg", "-nostdin", "-rtsp_transport", "tcp",
            "-i", RTSP_URL,
            "-an", "-vf", f"fps={FPS}", "-q:v", "3",
            "-update", "1", "-y", LATEST,
            "-loglevel", "warning",
        ]
        print(f"[rtsp-adapter] starting ffmpeg -> {LATEST}", flush=True)
        try:
            proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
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
        _restarts += 1
        print(f"[rtsp-adapter] ffmpeg exited (restart #{_restarts}); retrying in 3s", flush=True)
        time.sleep(3)


def frame_age():
    try:
        return time.time() - os.path.getmtime(LATEST)
    except OSError:
        return None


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
            }).encode()
            self._send(200, body, "application/json")
            return
        if path == "/health":
            age = frame_age()
            body = (f"ffmpeg_alive={_ffmpeg_alive} frame_age={age} "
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
            self.send_error(500, f"no frame yet: {e}; ffmpeg: {_last_stderr}")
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
    threading.Thread(target=run_ffmpeg, daemon=True).start()
    with ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        print(f"rtsp-adapter serving on 0.0.0.0:{PORT} (fps={FPS}, workdir={WORKDIR})", flush=True)
        httpd.serve_forever()
