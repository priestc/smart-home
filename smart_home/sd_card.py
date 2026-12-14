"""SD card backup reminders for the window camera.

The camera records continuously to its own microSD card (32 GB, added 12/14)
and overwrites the oldest footage when the card is full. The card can't be read
over the network (tested 12/14: RTSP has only live streams, no playback), so
footage tank2 missed -- outages, reboots, recorder restarts -- has to be
exported by hand from the AMLINK Pro app before the card loops over it.

`smart-home sd-card` (hourly timer) reads the recorder's gap log and pushes:
  * once, when a gap of at least `min_gap_s` appears, with the date by which
    to export it;
  * again `remind_days_before` days before that date, if not marked done.
`smart-home sd-card --done all` marks the current gaps as exported.

How long the card holds is estimated from tank2's own recordings of the same
stream (bytes per day over the last few full days), assuming the card records
at the same quality; `card_gb_per_day` in the config overrides it.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

REC_DIR = Path.home() / "camera-recordings" / "window"
GAP_LOG = REC_DIR / "footage-gaps.jsonl"
CONFIG_PATH = Path.home() / ".config" / "smart-home" / "sd_card.json"
STATE_PATH = Path.home() / ".local" / "share" / "smart-home" / "sd_card_state.json"

DEFAULT_CONFIG = {
    "card_gb": 32,
    "usable_fraction": 0.93,      # file system + the camera's own reserve
    "card_gb_per_day": None,      # None = measure from tank2's recordings
    "min_gap_s": 120,             # ignore short stream hiccups
    "remind_days_before": 1.5,
    "safety_fraction": 0.8,       # export deadline = 80% of the card's span
}

FMT = "%Y-%m-%d %H:%M:%S"


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


def _load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"gaps": {}}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_PATH)


def measured_gb_per_day(days: int = 3) -> tuple[float, list[str]]:
    """Average GB recorded per full day over the last `days` complete days."""
    per_day: dict[str, int] = {}
    segs: dict[str, int] = {}
    for p in REC_DIR.glob("window-*.mp4"):
        d = p.name.split("-")[1]
        per_day[d] = per_day.get(d, 0) + p.stat().st_size
        segs[d] = segs.get(d, 0) + 1
    today = dt.date.today().strftime("%Y%m%d")
    # complete days only: ~300 five-minute segments; the first day recorded and
    # the oldest (pruned) day are partial
    full = sorted(d for d in per_day if d < today and segs[d] >= 250)[-days:]
    if not full:
        raise RuntimeError(f"no complete days of recordings in {REC_DIR} to measure from")
    return sum(per_day[d] for d in full) / len(full) / 1e9, full


def card_days(cfg: dict) -> tuple[float, float, str]:
    """(days the card holds, GB/day used, where GB/day came from)."""
    if cfg.get("card_gb_per_day"):
        rate, src = float(cfg["card_gb_per_day"]), "config"
    else:
        rate, days = measured_gb_per_day()
        src = f"measured over {', '.join(days)}"
    return cfg["card_gb"] * cfg["usable_fraction"] / rate, rate, src


def read_gaps() -> list[dict]:
    if not GAP_LOG.exists():
        raise RuntimeError(f"gap log {GAP_LOG} not found")
    out = []
    for line in GAP_LOG.read_text().splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def _fmt_dur(s: float) -> str:
    s = int(s)
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    return f"{s // 3600}h {s % 3600 // 60}m"


def _fmt_when(t: dt.datetime) -> str:
    return t.strftime("%a %b %-d, %-I:%M %p")


def pending(cfg: dict | None = None, now: dt.datetime | None = None) -> dict:
    """Gaps still on the card and not yet exported, each with its deadline."""
    cfg = cfg or load_config()
    now = now or dt.datetime.now()
    span, rate, src = card_days(cfg)
    keep = dt.timedelta(days=span)
    deadline_after = dt.timedelta(days=span * cfg["safety_fraction"])
    state = _load_state()
    out = []
    for g in read_gaps():
        if (g.get("duration_s") or 0) < cfg["min_gap_s"]:
            continue
        start = dt.datetime.strptime(g["gap_start"], FMT)
        end = dt.datetime.strptime(g["gap_end"], FMT)
        if start + keep < now:
            continue                                  # already overwritten on the card
        st = state["gaps"].get(g["gap_start"], {})
        out.append({**g, "start": start, "end": end, "deadline": start + deadline_after,
                    "overwritten_at": start + keep, "state": st})
    return {"card_days": span, "gb_per_day": rate, "rate_source": src, "gaps": out}


def check(send, now: dt.datetime | None = None, log=print) -> int:
    """Push reminders that are due. `send(title, body)` returns True on success."""
    cfg = load_config()
    now = now or dt.datetime.now()
    info = pending(cfg, now)
    state = _load_state()
    sent = 0
    for g in info["gaps"]:
        st = state["gaps"].setdefault(g["gap_start"], {})
        if st.get("done"):
            continue
        what = (f"{_fmt_dur(g['duration_s'])} missing, {_fmt_when(g['start'])} to "
                f"{g['end'].strftime('%-I:%M %p')}")
        if not st.get("notified"):
            title, body = ("Camera footage missing: export it from the SD card",
                           f"{what}. Export it in AMLINK Pro by {_fmt_when(g['deadline'])} "
                           f"(the card loops after ~{info['card_days']:.0f} days).")
            key = "notified"
        elif not st.get("reminded") and g["deadline"] - now <= dt.timedelta(days=cfg["remind_days_before"]):
            title, body = ("Reminder: export camera footage from the SD card",
                           f"{what}. The card records over it around {_fmt_when(g['overwritten_at'])}.")
            key = "reminded"
        else:
            continue
        if not send(title, body):
            raise RuntimeError(f"push failed for the gap at {g['gap_start']}: {title}")
        st[key] = now.strftime(FMT)
        sent += 1
        log(f"[sd-card] pushed: {title} -- {body}")
    _save_state(state)
    return sent


def mark_done(which: str) -> list[str]:
    """Mark a gap (its gap_start, or 'all' pending) as exported."""
    info = pending()
    state = _load_state()
    done = []
    for g in info["gaps"]:
        if which in ("all", g["gap_start"]):
            state["gaps"].setdefault(g["gap_start"], {})["done"] = dt.datetime.now().strftime(FMT)
            done.append(g["gap_start"])
    if not done:
        raise RuntimeError(f"no pending gap matches {which!r}")
    _save_state(state)
    return done
