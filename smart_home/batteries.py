"""Battery replacements in the BLE temperature sensors, and how long each
battery lasts.

An install is a battery going into a sensor (by address). A sensor's first
battery reading is its first install, and that battery is the original that
came with it. After that, an install is detected whenever the battery level
jumps up (see detect); each one is a fresh battery, and which purchase it came
from is chosen on the battery page. An install ends where the next install on
the same sensor begins.

kind: 'original' (came with the sensor), 'new' (fresh, from receipt_item_id),
'other' (left out of the benchmarks), or NULL (not chosen yet). ignored marks
a detection that wasn't really a replacement.

The drain rate of each install (percent per day) is what benchmarks a brand.
"""
from __future__ import annotations

import datetime
import json
import sqlite3

JUMP_PCT = 15          # the level after a replacement is this far above the level before
SCAN_DAYS = 14         # how far back each detect() looks for jumps
MIN_GAP_HOURS = 6      # no two installs on one sensor closer together than this
MIN_BENCH_DAYS = 3     # installs shorter than this aren't used in brand averages
ORIGINAL = "Original (came with the sensor)"

# What a battery purchase looks like among receipt items
_PURCHASE_LIKE = ("%batter%", "%coin cell%", "%button cell%", "%CR20%", "%CR16%", "%CR24%")
_NOT_BATTERY = ("%no battery%", "%charger%", "%included%", "%charge supported%",
                "%charge chip%", "%drill%", "%detector%")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS battery_installs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            address         TEXT NOT NULL,
            installed_ts    TEXT NOT NULL,
            how             TEXT NOT NULL,   -- 'first_reading', 'jump' or 'manual'
            before_pct      REAL,            -- level just before
            after_pct       REAL,            -- level just after
            kind            TEXT,            -- 'original', 'new', 'other'; NULL: not chosen yet
            receipt_item_id INTEGER REFERENCES receipt_items(id),  -- the purchase, for 'new'
            ignored         INTEGER NOT NULL DEFAULT 0,  -- not really a replacement
            UNIQUE(address, installed_ts)
        )
    """)
    # A dead battery's on/off statistics never change once it's out: kept here
    # (see dead_stats), keyed by the install and when it ended.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS battery_dead_stats (
            install_id INTEGER PRIMARY KEY REFERENCES battery_installs(id) ON DELETE CASCADE,
            removed_ts TEXT NOT NULL,
            stats      TEXT NOT NULL   -- JSON, see dead_stats
        )
    """)
    conn.commit()


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def detect(conn: sqlite3.Connection, addresses: dict[str, str]) -> list[dict]:
    """Record new installs for the sensors in addresses ({address: label}).

    A replacement is an hour whose following hour averages JUMP_PCT or more
    above the hour before it. The hour in between is skipped because a swap
    partway through it blurs its average. Only complete hours are looked at.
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
                    "INSERT OR IGNORE INTO battery_installs (address, installed_ts, how, after_pct, kind) "
                    "VALUES (?, ?, 'first_reading', ?, 'original')", (address, first[0], first[1]))
        hours = conn.execute(
            "SELECT substr(ts, 1, 13) AS h, AVG(battery) FROM readings "
            "WHERE ts >= ? AND ts < ? AND address = ? AND battery IS NOT NULL "
            "GROUP BY h ORDER BY h", (start, end, address)).fetchall()
        for i in range(1, len(hours) - 1):
            before, (h, _), after = hours[i - 1][1], hours[i], hours[i + 1][1]
            if after - before < JUMP_PCT:
                continue
            # The install is the first reading, from this hour on, that's up by the jump
            row = conn.execute(
                "SELECT ts FROM readings WHERE ts >= ? AND ts < ? AND address = ? "
                "AND battery >= ? ORDER BY ts LIMIT 1",
                (h + ":00:00", hours[i + 1][0] + ":59:60", address, before + JUMP_PCT)).fetchone()
            ts = row[0] if row else h + ":00:00"
            if conn.execute(
                    "SELECT 1 FROM battery_installs WHERE address = ? "
                    "AND ABS(julianday(installed_ts) - julianday(?)) * 24 < ?",
                    (address, ts, MIN_GAP_HOURS)).fetchone():
                continue
            conn.execute(
                "INSERT INTO battery_installs (address, installed_ts, how, before_pct, after_pct) "
                "VALUES (?, ?, 'jump', ?, ?)", (address, ts, round(before), round(after)))
            added.append({"address": address, "label": label, "installed_ts": ts,
                          "before_pct": round(before), "after_pct": round(after)})
    conn.commit()
    return added


def dead_stats(conn: sqlite3.Connection, ins: dict) -> dict:
    """On/off statistics of a battery that's been replaced, from its install
    to its removal, a minute at a time (the monitor writes a row a minute):

    on_min       the sensor reported
    off_min      the sensor was silent while other sensors reported (it was offline)
    unknown_min  nothing reported at all (the monitor or the Bluetooth scanner
                 was down), so whether the sensor was on isn't known
    off_spells   how many times it went offline, and longest_off_min the longest
    last_on_ts   its last reading
    """
    cached = conn.execute("SELECT removed_ts, stats FROM battery_dead_stats WHERE install_id = ?",
                          (ins["id"],)).fetchone()
    if cached and cached[0] == ins["removed_ts"]:
        return json.loads(cached[1])
    rows = conn.execute("""
        SELECT ts, MAX(address = ? AND temp_f IS NOT NULL),
               MAX(temp_f IS NOT NULL AND COALESCE(address, '') != 'derived')
        FROM readings WHERE ts >= ? AND ts < ? GROUP BY ts ORDER BY ts
    """, (ins["address"], ins["installed_ts"], ins["removed_ts"])).fetchall()
    total = round((datetime.datetime.fromisoformat(ins["removed_ts"])
                   - datetime.datetime.fromisoformat(ins["installed_ts"])).total_seconds() / 60)
    on = off = spells = longest = run = 0
    last_on = None
    for ts, me, anyone in rows:
        if me:
            on += 1
            last_on = ts
            run = 0
        elif anyone:
            off += 1
            if run == 0:
                spells += 1
            run += 1
            longest = max(longest, run)
        # a minute nobody reported doesn't end an offline spell, nor start one
    stats = {"total_min": total, "on_min": on, "off_min": off, "unknown_min": max(0, total - on - off),
             "off_spells": spells, "longest_off_min": longest, "last_on_ts": last_on}
    conn.execute("INSERT OR REPLACE INTO battery_dead_stats (install_id, removed_ts, stats) VALUES (?, ?, ?)",
                 (ins["id"], ins["removed_ts"], json.dumps(stats)))
    conn.commit()
    return stats


def _purchases(conn) -> list[dict]:
    like = " OR ".join(["ri.description LIKE ?"] * len(_PURCHASE_LIKE))
    unlike = " AND ".join(["ri.description NOT LIKE ?"] * len(_NOT_BATTERY))
    rows = conn.execute(f"""
        SELECT ri.id, ri.description, r.purchase_date, r.merchant
        FROM receipt_items ri JOIN receipts r ON r.id = ri.receipt_id
        WHERE ({like}) AND {unlike}
        ORDER BY (ri.description LIKE '%2032%') DESC, r.purchase_date DESC
    """, (*_PURCHASE_LIKE, *_NOT_BATTERY)).fetchall()
    return [{"receipt_item_id": r[0], "name": _short(r[1]), "date": r[2], "merchant": r[3]} for r in rows]


def _short(desc: str) -> str:
    """'Amazon Basics CR2032 3V Lithium Coin Cell Batteries, Child-Proof…' → up to the first comma."""
    return desc.split(",")[0].strip()[:70]


def summary(conn: sqlite3.Connection, labels: dict[str, str]) -> dict:
    """Everything the battery page shows: installs (newest first) with their
    drain rate, the purchases a new battery can come from, and a per-brand benchmark."""
    purchases = _purchases(conn)
    names = {p["receipt_item_id"]: p["name"] for p in purchases}
    cols = ("id", "address", "installed_ts", "how", "before_pct", "after_pct", "kind", "receipt_item_id")
    installs = [dict(zip(cols, r)) for r in conn.execute(
        f"SELECT {', '.join(cols)} FROM battery_installs WHERE ignored = 0 ORDER BY address, installed_ts")]
    used: dict[int, int] = {}
    for i, ins in enumerate(installs):
        nxt = installs[i + 1] if i + 1 < len(installs) and installs[i + 1]["address"] == ins["address"] else None
        ins["removed_ts"] = nxt["installed_ts"] if nxt else None
        ins["label"] = labels.get(ins["address"], ins["address"])
        end = ins["removed_ts"] or _now()
        # Level over the first hour and the last hour of the install
        first = conn.execute(
            "SELECT AVG(battery) FROM readings WHERE ts >= ? AND ts < datetime(?, '+1 hour') "
            "AND address = ? AND battery IS NOT NULL",
            (ins["installed_ts"], ins["installed_ts"], ins["address"])).fetchone()[0]
        row = conn.execute(
            "SELECT ts FROM readings WHERE ts >= ? AND ts < ? AND address = ? AND battery IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1", (ins["installed_ts"], end, ins["address"])).fetchone()
        last_ts = row[0] if row else None
        last = conn.execute(
            "SELECT AVG(battery) FROM readings WHERE ts > datetime(?, '-1 hour') AND ts >= ? AND ts <= ? "
            "AND address = ? AND battery IS NOT NULL",
            (last_ts, ins["installed_ts"], last_ts, ins["address"])).fetchone()[0] if last_ts else None
        days = ((datetime.datetime.fromisoformat(last_ts) - datetime.datetime.fromisoformat(ins["installed_ts"]))
                .total_seconds() / 86400) if last_ts else 0
        ins["start_pct"] = round(first) if first is not None else None
        ins["end_pct"] = round(last) if last is not None else None
        ins["days"] = round(days, 1)
        ins["used_pct"] = round(first - last, 1) if first is not None and last is not None else None
        ins["pct_per_day"] = round(ins["used_pct"] / days, 3) if days >= 1 and ins["used_pct"] is not None else None
        if ins["kind"] == "original":
            ins["brand"] = ORIGINAL
        elif ins["kind"] == "new":
            ins["brand"] = names.get(ins["receipt_item_id"], f"Receipt item {ins['receipt_item_id']}")
            used[ins["receipt_item_id"]] = used.get(ins["receipt_item_id"], 0) + 1
        else:
            ins["brand"] = None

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

    dead = []
    for ins in installs:
        if not ins["removed_ts"] or ins["kind"] == "other":
            continue
        st = dead_stats(conn, ins)
        on_days = st["on_min"] / 1440
        dead.append({**{k: ins[k] for k in ("id", "label", "brand", "kind", "installed_ts", "removed_ts",
                                           "start_pct", "end_pct", "used_pct")},
                     **st,
                     "pct_per_on_day": round(ins["used_pct"] / on_days, 3) if on_days >= 1 and ins["used_pct"] is not None else None})

    for p in purchases:
        p["used"] = used.get(p["receipt_item_id"], 0)
    return {
        "installs": sorted(installs, key=lambda x: x["installed_ts"], reverse=True),
        "dead": sorted(dead, key=lambda x: x["removed_ts"], reverse=True),
        "purchases": purchases,
        "brands": sorted(brands.values(), key=lambda g: g["pct_per_day"]),
    }


def choose(conn: sqlite3.Connection, install_id: int, choice: str) -> None:
    """Set which battery went in at an install. choice is 'original',
    'new:<receipt_item_id>', 'other' (leave out of the benchmarks), 'ignore'
    (not a replacement), or '' (not chosen yet). Raises ValueError otherwise."""
    if not conn.execute("SELECT 1 FROM battery_installs WHERE id = ?", (install_id,)).fetchone():
        raise ValueError(f"No battery install {install_id}")
    kind, _, arg = choice.partition(":")
    item = None
    if choice in ("", "ignore"):
        kind = None
    elif choice in ("original", "other"):
        pass
    elif kind == "new":
        if not arg.isdigit() or not conn.execute("SELECT 1 FROM receipt_items WHERE id = ?", (arg,)).fetchone():
            raise ValueError(f"No receipt item {arg}")
        item = int(arg)
    else:
        raise ValueError(f"Unknown choice {choice!r}")
    conn.execute("UPDATE battery_installs SET kind = ?, receipt_item_id = ?, ignored = ? WHERE id = ?",
                 (kind, item, 1 if choice == "ignore" else 0, install_id))
    conn.commit()
