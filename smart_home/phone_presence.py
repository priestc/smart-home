"""iPhone presence (home/away) for night-time garage auto-open.

Ported from the monitor's old presence code (removed 12/14), but it only
decides *night* arrivals now: the camera can't see a car's front in the dark,
so garage_auto opens an away car's door at night only when headlights come
past the arch AND a registered iPhone left with that car and has just come
home. It runs only while a garage car is away, so the phone isn't pinged
around the clock.

A phone is home if it answered a ping within NET_TIMEOUT or its Bluetooth name
was read within BT_TIMEOUT. Transitions go to presence_state.json and
presence_history.jsonl (the /presence page reads those).
"""
from __future__ import annotations

import datetime
import re
import subprocess
import threading
import time

from smart_home import presence as _presence

NET_TIMEOUT = 30
BT_TIMEOUT = 45
PING_EVERY = 10
BT_EVERY = 15


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


class PhonePresence:
    def __init__(self, log=print):
        self.log = log
        self.active = False
        self.net: dict[str, float] = {}
        self.bt: dict[str, float] = {}
        self.last_bt = 0.0
        self.bt_error = None
        threading.Thread(target=self._loop, name="phone-presence", daemon=True).start()

    def set_active(self, on: bool) -> None:
        if on and not self.active:
            # Assume home when tracking starts (the user is leaving now), so
            # the phone is seen to *go* away rather than starting out away.
            now = time.time()
            for name in _presence.load_iphone_devices():
                self.net[name] = self.bt[name] = now
            self.log("[presence] tracking iPhone presence (a garage car is away)")
        elif not on and self.active:
            self.log("[presence] stopped tracking iPhone presence (no garage car away)")
        self.active = on

    def _ping(self, ip: str) -> bool:
        return subprocess.run(["ping", "-c", "1", "-W", "1", ip], capture_output=True).returncode == 0

    def _bt_seen(self, devices: dict) -> None:
        r = subprocess.run(["bluetoothctl", "devices"], capture_output=True, text=True, timeout=5)
        paired = {}
        for line in r.stdout.splitlines():
            parts = line.strip().split(" ", 2)
            if len(parts) == 3 and parts[0] == "Device":
                paired[parts[2]] = parts[1]
        for name, info in devices.items():
            want = info.get("bluetooth_name") or ""
            if not want:
                continue
            mac = paired.get(want) or next((m for n, m in paired.items() if _norm(n) == _norm(want)), None) \
                or next((m for n, m in paired.items() if _norm(want) and _norm(want) in _norm(n)), None)
            if not mac:
                continue
            h = subprocess.run(["timeout", "3", "hcitool", "name", mac], capture_output=True, text=True)
            if h.returncode == 0 and h.stdout.strip():
                self.bt[name] = time.time()

    def _loop(self) -> None:
        while True:
            if not self.active:
                time.sleep(5)
                continue
            try:
                devices = _presence.load_iphone_devices()
                for name, info in devices.items():
                    if info.get("local_ip") and self._ping(info["local_ip"]):
                        self.net[name] = time.time()
                if time.time() - self.last_bt >= BT_EVERY:
                    self.last_bt = time.time()
                    try:
                        self._bt_seen(devices)
                        self.bt_error = None
                    except Exception as e:      # no adapter etc: ping still works
                        if str(e) != self.bt_error:
                            self.log(f"[presence] Bluetooth check failed (using ping only): {e}")
                        self.bt_error = str(e)
                self._update(devices)
            except Exception as e:
                self.log(f"[presence] error: {type(e).__name__}: {e}")
            time.sleep(PING_EVERY)

    def _update(self, devices: dict) -> None:
        now = time.time()
        state = _presence.load_state()
        changed = False
        for name in devices:
            net_ok = now - self.net.get(name, 0) < NET_TIMEOUT
            bt_ok = now - self.bt.get(name, 0) < BT_TIMEOUT
            new = "home" if (net_ok or bt_ok) else "away"
            entry = dict(state.get(name, {}))
            if entry.get("status") != new:
                ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.log(f"[presence] {name} is {new} (ble={'✓' if bt_ok else '✗'} "
                         f"net={'✓' if net_ok else '✗'})")
                _presence.append_history({"ts": ts, "ble_name": name, "label": name, "status": new})
                entry.update({"name": name, "status": new,
                              "last_seen": datetime.datetime.fromtimestamp(
                                  max(self.net.get(name, 0), self.bt.get(name, 0))).isoformat(),
                              "ble_last_seen": None, "net_last_seen": None})
                state[name] = entry
                changed = True
        if changed:
            _presence.save_state(state)


def left_and_back(left_after: str, min_away_s: float, back_within_s: float,
                  now: float | None = None) -> tuple[str | None, str]:
    """(phone, why): a registered phone that went away at/after `left_after`,
    stayed away at least min_away_s, and came home within the last
    back_within_s -- and is still home. Read from presence history, so it
    survives a service restart."""
    now = time.time() if now is None else now
    hist = sorted(_presence.load_history(), key=lambda e: e.get("ts", ""))
    state = _presence.load_state()
    why = "no phone left with the car"
    for name in _presence.load_iphone_devices():
        evs = [e for e in hist if (e.get("label") or e.get("ble_name")) == name and e.get("ts", "") >= left_after]
        away_t = None
        for e in evs:
            if e.get("status") == "away" and away_t is None:
                away_t = e["ts"]
            elif e.get("status") == "home" and away_t is not None:
                ta = datetime.datetime.fromisoformat(away_t).timestamp()
                th = datetime.datetime.fromisoformat(e["ts"]).timestamp()
                if th - ta < min_away_s:
                    why = f"{name} was only away {int(th - ta)}s (a Wi-Fi blip)"
                    away_t = None
                    continue
                if now - th > back_within_s:
                    why = f"{name} came home at {e['ts']}, too long ago"
                    away_t = None
                    continue
                if state.get(name, {}).get("status") != "home":
                    why = f"{name} is away again"
                    continue
                return name, f"{name} left {away_t}, home {e['ts']}"
        if away_t is not None:
            why = f"{name} still away (left {away_t})"
    return None, why
