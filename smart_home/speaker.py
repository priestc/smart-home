"""The "kitchen" speaker on this machine: kept ready, and plays the driveway
chimes and the freeze alarm.

Set up in ~/.config/smart-home/speaker.json; without that file it's off.
Nothing is played between quiet_start (bedtime) and quiet_end.

Wired, from a jack on the motherboard ("card" is set):
    {"name": "kitchen", "volume": 50, "quiet_start": "22:30", "quiet_end": "07:00",
     "card": "alsa_card.pci-0000_0a_00.4", "profile": "analog-surround-40",
     "channels": "rear-left,rear-right",
     "alsa_card": "Generic", "jack": "Line Out Surround Jack"}
tank2's cable is in the black jack, which is the *rear* pair of a surround
output: plain stereo would go to the green one. This user needs access to the
sound card without being logged in at the screen
(/etc/udev/rules.d/71-sound-chris.rules).

Bluetooth ("mac" and no "card"):
    {"mac": "50:C0:F0:C9:6D:0A", "name": "kitchen", "volume": 50}
It must already be paired and trusted (bluetoothctl). tank2 is headless, so this
user's WirePlumber needs with-logind = false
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
import wave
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


def _run(*cmd: str, timeout: float = 10, stdin: bytes | None = None) -> str:
    # The monitor is a system service: without this, pactl/paplay can't find
    # this user's sound server.
    env = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", **os.environ}
    r = subprocess.run(cmd, capture_output=True, input=stdin, timeout=timeout, env=env)
    out, err = r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {(err or out).strip()[-200:]}")
    return out


def _plugged_in(cfg: dict) -> bool:
    out = _run("amixer", "-c", cfg["alsa_card"], "cget", f"iface=CARD,name={cfg['jack']}")
    return "values=on" in out


def _set_volume(cfg: dict, sink: str) -> None:
    if "card" in cfg:
        # The card's own master isn't tied to the output's volume on a surround
        # profile, and it starts about 20 dB down: nearly silent.
        _run("amixer", "-c", cfg["alsa_card"], "set", "Master", "100%", "unmute")
    _run("pactl", "set-sink-volume", sink, f"{int(cfg['volume'])}%")


def find_sink(cfg: dict) -> str | None:
    """The speaker's audio output, or None if it isn't connected."""
    if "card" in cfg:
        want = f"{cfg['card'].replace('alsa_card', 'alsa_output', 1)}.{cfg['profile']}"
        names = [ln.split("\t")[1] for ln in _run("pactl", "list", "short", "sinks").splitlines()]
        return want if want in names and _plugged_in(cfg) else None
    want = cfg["mac"].replace(":", "_").upper()
    for line in _run("pactl", "list", "short", "sinks").splitlines():
        name = line.split("\t")[1]
        if name.startswith("bluez_") and want in name.upper():
            return name
    return None


def connect(cfg: dict) -> str:
    """Connect the speaker, set its volume, and return its audio output."""
    if "card" in cfg:
        if not _plugged_in(cfg):
            raise RuntimeError("the audio cable is unplugged from this computer")
        _run("pactl", "set-card-profile", cfg["card"], f"output:{cfg['profile']}")
    else:
        _run("bluetoothctl", "connect", cfg["mac"], timeout=25)
    for _ in range(10):
        sink = find_sink(cfg)
        if sink:
            _set_volume(cfg, sink)
            return sink
        time.sleep(1)
    raise RuntimeError("connected, but no audio output appeared")


def _play_file(cfg: dict, sink: str, path: Path) -> None:
    if "card" not in cfg:
        _run("paplay", f"--device={sink}", str(path), timeout=40)
        return
    _set_volume(cfg, sink)
    # Name the two channels the cable is on; paplay can't do that for mono files.
    with wave.open(str(path)) as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise RuntimeError(f"{path.name} isn't 16-bit mono")
        rate, mono = w.getframerate(), w.readframes(w.getnframes())
    stereo = b"".join(mono[i:i + 2] * 2 for i in range(0, len(mono), 2))
    _run("pacat", "--playback", "--raw", f"--device={sink}", f"--rate={rate}", "--format=s16le",
         "--channels=2", f"--channel-map={cfg['channels']}", timeout=40, stdin=stereo)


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
            _play_file(cfg, sink, SOUND_DIR / f"{sound}.wav")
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
    log(f"[speaker] keeping {cfg['name']} ({cfg.get('card') or cfg['mac']}) connected at {cfg['volume']}%")
    threading.Thread(target=_keep_connected, args=(cfg, log), name="speaker-keepalive",
                     daemon=True).start()
