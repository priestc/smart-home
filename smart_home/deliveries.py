"""Delivery log (/deliveries): every delivery vehicle the window camera sees, whether
it delivered here, and a clip of it pulling up, stopping and driving away.

Rows come from two watchers:
  * mail_watch.py: vehicles on the street. The mail truck stopping at our mailbox is
    a delivery; any delivery vehicle that goes by without that is "no delivery".
  * driveway_alert.py: a vehicle with a carrier's markings that pulls into the driveway
    is a delivery.

Clips are cut from the camera's recordings once the vehicle is gone, into
~/camera-recordings/deliveries/. Nothing prunes that folder (the recordings
themselves are deleted after 7 days), so clips stay until deleted on the page.
"""
from __future__ import annotations

import datetime
import re

CAMERA = "window"
CARRIERS = ("USPS", "FedEx", "UPS", "Amazon", "DHL")
FMT = "%Y-%m-%d %H:%M:%S"
MERGE_S = 90.0            # same vehicle seen again this soon, same way: one visit
DRIVEWAY_STAY_S = 900.0   # look this long for it leaving the driveway again
DRIVEWAY_CLIP_S = 180.0   # clip length after pulling in if it wasn't seen leaving
GIVE_UP_S = 86400.0       # stop retrying a clip after this long


def stamp(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch).strftime(FMT)


def _dt(s: str) -> datetime.datetime:
    return datetime.datetime.strptime(s, FMT)


def record(conn, *, started: str, ended: str, carrier: str, delivered: bool, place: str,
           direction: str | None, clip_start: str, clip_end: str | None, stopped_at: str | None = None,
           notes: str | None = None, photo: bytes | None = None, alert_id: int | None = None,
           camera: str = CAMERA) -> int:
    """Add a visit, or extend the one it continues (a truck that stood still a while
    is tracked again as it drives off). Returns the row id."""
    since = (_dt(started) - datetime.timedelta(seconds=MERGE_S)).strftime(FMT)
    prev = conn.execute(
        "SELECT * FROM deliveries WHERE camera=? AND carrier=? AND alert_id IS NULL "
        "AND direction IS ? AND ended>=? AND started<=? ORDER BY id DESC LIMIT 1",
        (camera, carrier, direction, since, ended)).fetchone() if alert_id is None else None
    if prev is not None:
        better = delivered and not prev["delivered"]
        conn.execute(
            "UPDATE deliveries SET started=?, ended=?, clip_start=?, clip_end=?, delivered=?, "
            "place=?, stopped_at=?, clip_path=NULL, clip_error=NULL WHERE id=?",
            (min(prev["started"], started), max(prev["ended"], ended),
             min(prev["clip_start"], clip_start),
             max(prev["clip_end"] or "", clip_end) if clip_end else None,
             int(prev["delivered"] or delivered), place if better else prev["place"],
             prev["stopped_at"] or stopped_at, prev["id"]))
        conn.commit()
        return prev["id"]
    cur = conn.execute(
        "INSERT INTO deliveries (started, ended, stopped_at, camera, carrier, delivered, place, "
        "direction, notes, photo, alert_id, clip_start, clip_end) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (started, ended, stopped_at, camera, carrier, int(delivered), place, direction, notes,
         photo, alert_id, clip_start, clip_end))
    conn.commit()
    return cur.lastrowid


# --- Carriers pulling into the driveway ------------------------------------------

def carrier_in(markings: str | None) -> str | None:
    """The carrier named in the driveway model's 'markings', or None. 'No FedEx or
    UPS logo' names one too, so any wording with a denial is ignored."""
    s = markings or ""
    if re.search(r"\b(no|not|without|none|unknown|cannot|can't)\b", s, re.I):
        return None
    if re.search(r"\bu\.?s\.? (mail|postal)|postal service", s, re.I):
        return "USPS"
    return next((c for c in CARRIERS if re.search(rf"\b{c}\b", s, re.I)), None)


def record_arrival(conn, alert_id: int, log=print) -> int | None:
    """Log a saved driveway arrival if it's a delivery vehicle."""
    a = conn.execute("SELECT * FROM driveway_alerts WHERE id=?", (alert_id,)).fetchone()
    if a is None or a["status"] not in ("alerted", "pending") or not (carrier := carrier_in(a["markings"])):
        return None
    t = _dt(a["ts"])
    did = record(conn, started=a["ts"], ended=a["ts"], stopped_at=a["ts"], carrier=carrier,
                 delivered=True, place="Pulled into your driveway", direction=None,
                 clip_start=(t - datetime.timedelta(seconds=15)).strftime(FMT), clip_end=None,
                 notes=a["description"], photo=a["image"], alert_id=alert_id, camera=a["camera"])
    log(f"[deliveries] {carrier} pulled into the driveway at {a['ts']} (delivery {did})")
    return did


def _close_driveway_visits(conn) -> None:
    """Set the clip's end: when it drove out, or a fixed time if that wasn't seen."""
    now = datetime.datetime.now()
    for r in conn.execute("SELECT id, started, camera FROM deliveries "
                          "WHERE clip_end IS NULL AND alert_id IS NOT NULL").fetchall():
        t = _dt(r["started"])
        limit = t + datetime.timedelta(seconds=DRIVEWAY_STAY_S)
        out = conn.execute(
            "SELECT ts FROM driveway_alerts WHERE camera=? AND direction='outbound' AND ts>? "
            "AND ts<=? ORDER BY ts LIMIT 1", (r["camera"], r["started"], limit.strftime(FMT))).fetchone()
        if out:
            left, end = out["ts"], _dt(out["ts"]) + datetime.timedelta(seconds=20)
        elif now > limit:
            left, end = r["started"], t + datetime.timedelta(seconds=DRIVEWAY_CLIP_S)
        else:
            continue
        conn.execute("UPDATE deliveries SET ended=?, clip_end=? WHERE id=?",
                     (left, end.strftime(FMT), r["id"]))
    conn.commit()


# --- Clips -------------------------------------------------------------------------

def clip_dir():
    from smart_home.vehicles import REC_BASE
    return REC_BASE / "deliveries"


def save_pending_clips(conn, log=print) -> int:
    """Cut the clip of every finished visit that has none yet. A failure is kept in
    clip_error (shown on the page) and retried for a day."""
    from smart_home import vehicles as _v
    _close_driveway_visits(conn)
    now, saved = datetime.datetime.now(), 0
    for r in conn.execute("SELECT * FROM deliveries WHERE clip_path IS NULL AND clip_end IS NOT NULL "
                          "ORDER BY id").fetchall():
        start, end = _dt(r["clip_start"]), _dt(r["clip_end"])
        age = (now - end).total_seconds()
        if r["clip_error"] and age > GIVE_UP_S:
            continue
        # The recording being written can't be read yet: wait for the next one to start.
        later = any((s := _v._segment_start(p, r["camera"])) and s > end
                    for p in (_v.REC_BASE / r["camera"]).glob(f"{r['camera']}-{now:%Y%m%d}-*.mp4"))
        if not later and age < 900:
            continue
        out = clip_dir() / f"{r['camera']}-{r['carrier'].lower()}-{start:%Y%m%d-%H%M%S}-{r['id']}.mp4"
        err = _v._cut_event_clip(r["camera"], start, end, out, log)
        # Only if the visit wasn't extended while the clip was being cut.
        cur = conn.execute("UPDATE deliveries SET clip_path=?, clip_error=? WHERE id=? AND clip_end=?",
                           (None if err else str(out), err, r["id"], r["clip_end"]))
        conn.commit()
        if err:
            log(f"[deliveries] clip for delivery {r['id']} ({r['clip_start']}): {err}")
        elif cur.rowcount:
            saved += 1
            log(f"[deliveries] saved clip {out}")
    return saved
