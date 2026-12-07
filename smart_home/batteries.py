"""Battery replacements in the BLE temperature sensors, and how long each
battery lasts.

A battery is a physical cell; an install is a battery going into a sensor
(by address). A sensor's first battery reading is its first install, and
after that an install is detected whenever its battery level jumps up (see
detect). Which battery went in is chosen on the battery page: a new one from
a battery purchase (a receipt item), the original that came with some
sensor, or one already known (moved from another sensor). A battery moves
between sensors by being chosen for an install on another sensor; an
install ends where the next install on the same sensor begins.

The drain rate of each install (percent per day) is what benchmarks a brand.
"""
from __future__ import annotations

import datetime
import sqlite3

JUMP_PCT = 15          # an hourly average this far above the previous hour's
SCAN_DAYS = 14         # how far back each detect() looks for jumps
MIN_BENCH_DAYS = 3     # installs shorter than this aren't used in brand averages

# What a battery purchase looks like among receipt items
_PURCHASE_LIKE = ("%batter%", "%coin cell%", "%button cell%", "%CR20%", "%CR16%", "%CR24%")
_NOT_BATTERY = ("%no battery%", "%charger%", "%included%", "%charge supported%",
                "%charge chip%", "%drill%", "%detector%")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS batteries (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            receipt_item_id INTEGER REFERENCES receipt_items(id),  -- bought: which purchase
            origin_address  TEXT,      -- came with this sensor (original battery)
            created_at      TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS battery_installs (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            address      TEXT NOT NULL,
            installed_ts TEXT NOT NULL,
            how          TEXT NOT NULL,   -- 'first_reading' or 'jump'
            before_pct   REAL,            -- level just before a jump
            after_pct    REAL,            -- level just after
            battery_id   INTEGER REFERENCES batteries(id),  -- NULL: not chosen yet
            ignored      INTEGER NOT NULL DEFAULT 0,        -- not really a replacement
            UNIQUE(address, installed_ts)
        );
    """)
    conn.commit()


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _hour_avgs(conn, address: str, start: str, end: str) -> list[tuple[str, float]]:
    return conn.execute(
        "SELECT substr(ts, 1, 13) AS h, AVG(battery) FROM readings "
        "WHERE ts >= ? AND ts < ? AND address = ? AND battery IS NOT NULL "
        "GROUP BY h ORDER BY h", (start, end, address)).fetchall()


def detect(conn: sqlite3.Connection, addresses: dict[str, str]) -> list[dict]:
    """Record new installs for the sensors in addresses ({address: label}).

    A jump is an hour whose average battery level is JUMP_PCT or more above the
    previous hour with readings, and the hour after stays that high (so one
    odd reading isn't a replacement). Only complete hours are looked at.
    Returns the installs added, as dicts with address, label, installed_ts,
    before_pct and after_pct.
    """
    now = datetime.datetime.now()
    end = now.strftime("%Y-%m-%d %H:00:00")  # the current hour isn't complete
    start = (now - datetime.timedelta(days=SCAN_DAYS)).strftime("%Y-%m-%d %H:00:00")
    added = []
    for address, label in addresses.items():
        if not conn.execute("SELECT 1 FROM battery_installs WHERE address = ?", (address,)).fetchone():
            first = conn.execute(
                "SELECT ts, battery FROM readings WHERE address = ? AND battery IS NOT NULL "
                "ORDER BY ts LIMIT 1", (address,)).fetchone()
            if first:
                conn.execute(
                    "INSERT OR IGNORE INTO battery_installs (address, installed_ts, how, after_pct) "
                    "VALUES (?, ?, 'first_reading', ?)", (address, first[0], first[1]))
        hours = _hour_avgs(conn, address, start, end)
        if not hours:
            continue
        # The level before the window, for a jump in its first hour
        before = conn.execute(
            "SELECT battery FROM readings WHERE ts < ? AND address = ? AND battery IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1", (hours[0][0] + ":00:00", address)).fetchone()
        prev = before[0] if before else None
        skip_to = 0
        for i, (h, avg) in enumerate(hours):
            if i < skip_to:  # the hour after a jump: it's the new level, not another jump
                prev = avg
                continue
            nxt = hours[i + 1][1] if i + 1 < len(hours) else None
            if prev is not None and nxt is not None and avg - prev >= JUMP_PCT and nxt - prev >= JUMP_PCT:
                # The install is the first reading in that hour that's up by the jump
                row = conn.execute(
                    "SELECT ts FROM readings WHERE ts >= ? AND ts < ? AND address = ? "
                    "AND battery >= ? ORDER BY ts LIMIT 1",
                    (h + ":00:00", h + ":59:60", address, prev + JUMP_PCT)).fetchone()
                ts = row[0] if row else h + ":00:00"
                cur = conn.execute(
                    "INSERT OR IGNORE INTO battery_installs "
                    "(address, installed_ts, how, before_pct, after_pct) VALUES (?, ?, 'jump', ?, ?)",
                    (address, ts, round(prev), round(nxt)))
                if cur.rowcount:
                    added.append({"address": address, "label": label, "installed_ts": ts,
                                  "before_pct": round(prev), "after_pct": round(nxt)})
                skip_to = i + 2
            prev = avg
    conn.commit()
    return added


def _purchase_rows(conn) -> list[sqlite3.Row]:
    like = " OR ".join(["ri.description LIKE ?"] * len(_PURCHASE_LIKE))
    unlike = " AND ".join(["ri.description NOT LIKE ?"] * len(_NOT_BATTERY))
    return conn.execute(f"""
        SELECT ri.id, ri.description, ri.total_price, r.purchase_date, r.merchant
        FROM receipt_items ri JOIN receipts r ON r.id = ri.receipt_id
        WHERE ({like}) AND {unlike}
        ORDER BY (ri.description LIKE '%2032%') DESC, r.purchase_date DESC
    """, (*_PURCHASE_LIKE, *_NOT_BATTERY)).fetchall()


def _short(desc: str) -> str:
    """'Amazon Basics CR2032 3V Lithium Coin Cell Batteries, Child-Proof…' → up to the first comma."""
    return desc.split(",")[0].strip()[:70]


def summary(conn: sqlite3.Connection, labels: dict[str, str]) -> dict:
    """Everything the battery page shows: installs (newest first) with their
    battery and drain rate, the choices for a battery, and a per-brand benchmark."""
    conn.row_factory = sqlite3.Row
    purchases = {r["id"]: r for r in _purchase_rows(conn)}
    batteries = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM batteries")}
    for b in batteries.values():
        ri = b["receipt_item_id"]
        if ri is not None:
            p = purchases.get(ri) or conn.execute(
                "SELECT ri.id, ri.description, ri.total_price, r.purchase_date, r.merchant "
                "FROM receipt_items ri JOIN receipts r ON r.id = ri.receipt_id WHERE ri.id = ?", (ri,)).fetchone()
            b["brand"] = _short(p["description"]) if p else f"Receipt item {ri}"
            b["name"] = f"{b['brand']} (bought {p['purchase_date'] if p else '?'}) #{b['id']}"
        else:
            lbl = labels.get(b["origin_address"], b["origin_address"])
            b["brand"] = "Original (came with the sensor)"
            b["name"] = f"Original battery from {lbl}"

    installs = [dict(r) for r in conn.execute(
        "SELECT * FROM battery_installs WHERE ignored = 0 ORDER BY address, installed_ts")]
    for i, ins in enumerate(installs):
        nxt = installs[i + 1] if i + 1 < len(installs) and installs[i + 1]["address"] == ins["address"] else None
        ins["removed_ts"] = nxt["installed_ts"] if nxt else None
        ins["label"] = labels.get(ins["address"], ins["address"])
        end = ins["removed_ts"] or _now()
        # Level at the start (first hour) and at the end (last hour) of the install
        first = conn.execute(
            "SELECT AVG(battery) FROM readings WHERE ts >= ? AND ts < datetime(?, '+1 hour') "
            "AND address = ? AND battery IS NOT NULL", (ins["installed_ts"], ins["installed_ts"], ins["address"])).fetchone()[0]
        row = conn.execute(
            "SELECT ts FROM readings WHERE ts >= ? AND ts < ? AND address = ? AND battery IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1", (ins["installed_ts"], end, ins["address"])).fetchone()
        last_ts = row[0] if row else None
        last = conn.execute(
            "SELECT AVG(battery) FROM readings WHERE ts > datetime(?, '-1 hour') AND ts <= ? "
            "AND address = ? AND battery IS NOT NULL", (last_ts, last_ts, ins["address"])).fetchone()[0] if last_ts else None
        days = ((datetime.datetime.fromisoformat(last_ts) - datetime.datetime.fromisoformat(ins["installed_ts"]))
                .total_seconds() / 86400) if last_ts else 0
        ins["start_pct"] = round(first) if first is not None else None
        ins["end_pct"] = round(last) if last is not None else None
        ins["days"] = round(days, 1)
        ins["used_pct"] = round(first - last, 1) if first is not None and last is not None else None
        ins["pct_per_day"] = round(ins["used_pct"] / days, 3) if days >= 1 and ins["used_pct"] is not None else None
        b = batteries.get(ins["battery_id"])
        ins["battery_name"] = b["name"] if b else None
        ins["brand"] = b["brand"] if b else None

    # A battery's whereabouts: the sensor it's in now (its latest install, if that's still in place)
    for b in batteries.values():
        mine = [x for x in installs if x["battery_id"] == b["id"]]
        latest = max(mine, key=lambda x: x["installed_ts"], default=None)
        b["in_sensor"] = latest["label"] if latest and latest["removed_ts"] is None else None
        b["last_sensor"] = latest["label"] if latest else None

    used = {}
    for b in batteries.values():
        if b["receipt_item_id"] is not None:
            used[b["receipt_item_id"]] = used.get(b["receipt_item_id"], 0) + 1

    brands: dict[str, dict] = {}
    for ins in installs:
        if not ins["brand"] or ins["days"] < MIN_BENCH_DAYS or ins["used_pct"] is None:
            continue
        g = brands.setdefault(ins["brand"], {"brand": ins["brand"], "installs": 0, "days": 0.0, "used_pct": 0.0})
        g["installs"] += 1
        g["days"] += ins["days"]
        g["used_pct"] += ins["used_pct"]
    for g in brands.values():
        g["days"] = round(g["days"], 1)
        g["used_pct"] = round(g["used_pct"], 1)
        rate = g["used_pct"] / g["days"] if g["days"] else 0
        g["pct_per_day"] = round(rate, 3)
        g["projected_days"] = round(100 / rate) if rate > 0 else None

    return {
        "installs": sorted(installs, key=lambda x: x["installed_ts"], reverse=True),
        "batteries": sorted(batteries.values(), key=lambda b: b["id"]),
        "purchases": [{"receipt_item_id": p["id"], "name": _short(p["description"]),
                       "date": p["purchase_date"], "merchant": p["merchant"],
                       "used": used.get(p["id"], 0)} for p in purchases.values()],
        "sensors": [{"address": a, "label": l} for a, l in sorted(labels.items(), key=lambda x: x[1])],
        "brands": sorted(brands.values(), key=lambda g: g["pct_per_day"]),
    }


def choose(conn: sqlite3.Connection, install_id: int, choice: str) -> None:
    """Set which battery went in at an install. choice is one of
    'purchase:<receipt_item_id>' (a new battery from that purchase),
    'original:<address>' (the battery that came with that sensor),
    'battery:<id>' (a battery already known, moved here),
    'ignore' (not a replacement), or '' (not chosen yet).
    Raises ValueError for anything else."""
    ins = conn.execute("SELECT id, battery_id FROM battery_installs WHERE id = ?", (install_id,)).fetchone()
    if not ins:
        raise ValueError(f"No battery install {install_id}")
    old_battery = ins[1]
    kind, _, arg = choice.partition(":")
    ignored, battery_id = 0, None
    if choice == "":
        pass
    elif choice == "ignore":
        ignored = 1
    elif kind == "purchase":
        if not conn.execute("SELECT 1 FROM receipt_items WHERE id = ?", (arg,)).fetchone():
            raise ValueError(f"No receipt item {arg}")
        # Keep this install's own battery if it already came from that purchase
        same = conn.execute("SELECT id FROM batteries WHERE id = ? AND receipt_item_id = ?",
                            (old_battery, arg)).fetchone() if old_battery else None
        battery_id = same[0] if same else conn.execute(
            "INSERT INTO batteries (receipt_item_id, created_at) VALUES (?, ?)", (int(arg), _now())).lastrowid
    elif kind == "original":
        row = conn.execute("SELECT id FROM batteries WHERE origin_address = ?", (arg,)).fetchone()
        battery_id = row[0] if row else conn.execute(
            "INSERT INTO batteries (origin_address, created_at) VALUES (?, ?)", (arg, _now())).lastrowid
    elif kind == "battery":
        if not conn.execute("SELECT 1 FROM batteries WHERE id = ?", (arg,)).fetchone():
            raise ValueError(f"No battery {arg}")
        battery_id = int(arg)
    else:
        raise ValueError(f"Unknown choice {choice!r}")
    conn.execute("UPDATE battery_installs SET battery_id = ?, ignored = ? WHERE id = ?",
                 (battery_id, ignored, install_id))
    # A purchased battery chosen nowhere any more was a mistake: forget it
    if old_battery and old_battery != battery_id:
        conn.execute("""DELETE FROM batteries WHERE id = ? AND receipt_item_id IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM battery_installs WHERE battery_id = ?)""",
                     (old_battery, old_battery))
    conn.commit()
