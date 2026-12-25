"""Bluetooth speaker on this machine (the "kitchen" amp): kept connected, and
plays the driveway chimes and the freeze alarm.

Set up in ~/.config/smart-home/speaker.json; without that file it's off:
    {"mac": "50:C0:F0:C9:6D:0A", "name": "kitchen", "volume": 50,
     "quiet_start": "22:30", "quiet_end": "07:00"}
Nothing is played between quiet_start (bedtime) and quiet_end.

The speaker must already be paired and trusted (bluetoothctl). tank2 is
headless, so this user's WirePlumber needs with-logind = false
(~/.config/wireplumber/bluetooth.lua.d/51-headless.lua) and the login screen's
must not run (/etc/systemd/user/wireplumber.service.d/not-lightdm.conf), or the
speaker connects without an audio output.
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from smart_home import push as _push

_CONFIG_FILE = Path.home() / ".config" / "smart-home" / "speaker.json"
SOUND_DIR = Path(__file__).parent / "sounds"
CHECK_EVERY_S = 15
NOTIFY_AFTER_S = 600      # one push if it has been unreachable this long
_play_lock = threading.Lock()   # chimes one after another, never overlapping


def load_config() -> dict | None:
    if not _CONFIG_FILE.exists():
        return None
    cfg = json.loads(_CONFIG_FILE.read_text())
    return {"name": "speaker", "volume": 50, "quiet_start": "22:30", "quiet_end": "07:00", **cfg}


def is_quiet(cfg: dict, now: datetime.time) -> bool:
    start, end = (datetime.time.fromisoformat(cfg[k]) for k in ("quiet_start", "quiet_end"))
    return start <= now < end if start <= end else now >= start or now < end


def _run(*cmd: str, timeout: float = 10) -> str:
    # The monitor is a system service: without this, pactl/paplay can't find
    # this user's sound server.
    env = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", **os.environ}
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[-200:]}")
    return r.stdout


def find_sink(cfg: dict) -> str | None:
    """The speaker's audio output, or None if it isn't connected."""
    want = cfg["mac"].replace(":", "_").upper()
    for line in _run("pactl", "list", "short", "sinks").splitlines():
        name = line.split("\t")[1]
        if name.startswith("bluez_") and want in name.upper():
            return name
    return None


def connect(cfg: dict) -> str:
    """Connect the speaker, set its volume, and return its audio output."""
    _run("bluetoothctl", "connect", cfg["mac"], timeout=25)
    for _ in range(10):
        sink = find_sink(cfg)
        if sink:
            _run("pactl", "set-sink-volume", sink, f"{int(cfg['volume'])}%")
            return sink
        time.sleep(1)
    raise RuntimeError("connected, but no audio output appeared")


def play(sound: str, log=print) -> bool:
    """Play a chime (name without extension) and wait for it. Never raises."""
    try:
        cfg = load_config()
        if cfg is None:
            return False
        if is_quiet(cfg, datetime.datetime.now().time()):
            log(f"[speaker] quiet hours; {sound} not played on {cfg['name']}")
            return False
        with _play_lock:
            sink = find_sink(cfg)
            if sink is None:
                log(f"[speaker] {cfg['name']} not connected; {sound} not played")
                return False
            _run("paplay", f"--device={sink}", str(SOUND_DIR / f"{sound}.wav"), timeout=40)
        log(f"[speaker] played {sound} on {cfg['name']}")
        return True
    except Exception as e:                 # a speaker problem must not stop the alerts
        log(f"[speaker] couldn't play {sound}: {type(e).__name__}: {e}")
        return False


def play_async(sound: str, log=print) -> None:
    threading.Thread(target=play, args=(sound, log), name="speaker-play", daemon=True).start()


def _keep_connected(cfg: dict, log) -> None:
    down_since, last_err, notified = None, None, False
    while True:
        try:
            if find_sink(cfg) is None:
                if down_since is None:
                    down_since = time.time()
                    log(f"[speaker] {cfg['name']} not connected; connecting")
                connect(cfg)
            if down_since is not None:
                log(f"[speaker] {cfg['name']} connected after {time.time() - down_since:.0f}s")
            down_since, last_err, notified = None, None, False
        except Exception as e:             # keep trying; say so once per new reason
            down_since = down_since or time.time()
            if str(e) != last_err:
                last_err = str(e)
                log(f"[speaker] {cfg['name']}: {type(e).__name__}: {e}")
            if not notified and time.time() - down_since >= NOTIFY_AFTER_S:
                notified = True
                _push.send_notification(f"{cfg['name'].capitalize()} speaker unreachable",
                                        "Driveway chimes won't play there. Still trying to "
                                        f"reconnect. ({e})")
        time.sleep(CHECK_EVERY_S)


def start_thread(log=print) -> None:
    try:
        cfg = load_config()
    except (OSError, ValueError) as e:
        log(f"[speaker] unreadable {_CONFIG_FILE}: {e}; speaker is off")
        return
    if cfg is None:
        return
    log(f"[speaker] keeping {cfg['name']} ({cfg['mac']}) connected at {cfg['volume']}%")
    threading.Thread(target=_keep_connected, args=(cfg, log), name="speaker-keepalive",
                     daemon=True).start()
