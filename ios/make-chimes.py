#!/usr/bin/env python3
"""Generate the driveway notification chimes bundled in the iOS app (macOS: uses
afconvert). Change the notes here and re-run, then reinstall the app.

    python3 ios/make-chimes.py
"""
import math
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

OUT = Path(__file__).parent / "SmartHomeNotify" / "SmartHomeNotify" / "Sounds"
RATE = 44100
# (start s, frequency Hz, ring time s)
CHIMES = {
    # two-tone doorbell, twice: someone just pulled in
    "driveway-arrived": [(0.0, 1318.5, 0.5), (0.22, 1046.5, 0.7),
                         (0.75, 1318.5, 0.5), (0.97, 1046.5, 1.0)],
    # quick rising arpeggio: now we know what it is
    "driveway-identified": [(0.0, 784.0, 0.5), (0.11, 987.8, 0.5),
                            (0.22, 1174.7, 0.5), (0.33, 1568.0, 1.1)],
    # slow, low, falling: it left
    "driveway-left": [(0.0, 784.0, 0.7), (0.3, 587.3, 0.7), (0.6, 392.0, 1.3)],
}


def render(notes) -> bytes:
    n = int(RATE * max(t + d for t, _, d in notes))
    buf = [0.0] * n
    for start, freq, dur in notes:
        i0 = int(start * RATE)
        for i in range(int(dur * RATE)):
            t = i / RATE
            env = min(1.0, t / 0.004) * math.exp(-4.5 * t / dur) * min(1.0, (dur - t) / 0.03)
            v = sum(a * math.sin(2 * math.pi * freq * k * t)
                    for k, a in ((1, 1.0), (2, 0.35), (3, 0.15)))
            if i0 + i < n:
                buf[i0 + i] += env * v
    peak = max(abs(v) for v in buf)
    return b"".join(struct.pack("<h", int(v / peak * 0.89 * 32767)) for v in buf)


OUT.mkdir(exist_ok=True)
for name, notes in CHIMES.items():
    with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
        with wave.open(tmp.name, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(render(notes))
        subprocess.run(["afconvert", "-f", "caff", "-d", "LEI16", tmp.name,
                        str(OUT / f"{name}.caf")], check=True)
    print(OUT / f"{name}.caf")
