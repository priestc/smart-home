"""Water softener salt: when salt was added, how often it needs adding, and a
push reminder when it's due.

Each time salt goes in the tank, a row is added to softener_salt_additions
with the day, and how many days late (or early, negative) it was by the
user's judgement — a tank found empty was late. The ideal interval between
refills is learned from the gaps between additions, each corrected by the
later one's days_late: 200 days apart but 30 late means 170 is the interval.
The estimate is the mean of the last INTERVALS_USED corrected gaps.

The monitor calls check_reminder() every hour; once the next refill is due it
sends a push at REMINDER_HOUR or later, and again every REPEAT_DAYS until salt
is added.

Salt level readings (softener_salt_levels) are inches from the top of the salt
down to the top of the brine well tube, so the number grows as salt is used.
Readings between two refills give the usage rate in inches a day; a reading
just before and just after a refill gives how many inches a bag adds.
check_level_reminder() pushes a "check the salt level" reminder once
LEVEL_CHECK_DAYS pass with no reading or refill.
"""
from __future__ import annotations
import datetime
import sqlite3

INTERVALS_USED = 3
REMINDER_HOUR = 9
REPEAT_DAYS = 7
LEVEL_CHECK_DAYS = 30
# A refill's inches are estimated from a routine reading this close to it,
# moved by the usage rate, when there's no reading taken right at the refill.
ESTIMATE_WITHIN_DAYS = 45


def _day(s: str) -> datetime.date:
    return datetime.date.fromisoformat(s[:10])


def additions(conn: sqlite3.Connection) -> list[dict]:
    """Every addition, oldest first, each with the gap since the one before
    (gap_days) and that gap corrected for lateness (ideal_days)."""
    rows = conn.execute(
        "SELECT id, day, days_late, bags, note, created_at FROM softener_salt_additions ORDER BY day, id"
    ).fetchall()
    out, prev = [], None
    for r in rows:
        a = dict(r)
        if prev:
            a['gap_days'] = (_day(a['day']) - _day(prev['day'])).days
            a['ideal_days'] = a['gap_days'] - a['days_late']
        else:
            a['gap_days'] = a['ideal_days'] = None
        out.append(a)
        prev = a
    return out


def purchases(conn: sqlite3.Connection) -> list[dict]:
    """Softener salt bought, from store receipts (the line's category)."""
    day = "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10))"
    rows = conn.execute(
        f"SELECT r.id AS receipt_id, {day} AS day, r.merchant, i.description, i.quantity, i.total_price "
        f"FROM receipt_items i JOIN receipts r ON r.id = i.receipt_id "
        f"WHERE r.status='done' AND i.category='Water Softener Salt' ORDER BY day, r.id"
    ).fetchall()
    return [dict(r) for r in rows]


def status(conn: sqlite3.Connection, today: datetime.date | None = None) -> dict:
    """The learned interval, when salt is next due and how far off that is.
    interval_days and next_due are None until there are two additions."""
    today = today or datetime.date.today()
    adds = additions(conn)
    ideals = [a['ideal_days'] for a in adds if a['ideal_days'] is not None and a['ideal_days'] > 0]
    used = ideals[-INTERVALS_USED:]
    interval = round(sum(used) / len(used)) if used else None
    last = adds[-1] if adds else None
    next_due = None
    if last and interval:
        next_due = _day(last['day']) + datetime.timedelta(days=interval)
    last_reminder = None
    if last:
        row = conn.execute(
            "SELECT MAX(sent_at) FROM softener_reminders WHERE addition_id=?", (last['id'],)
        ).fetchone()
        last_reminder = row[0]
    return {
        'additions': adds,
        'interval_days': interval,
        'n_intervals': len(used),
        'last_day': last['day'] if last else None,
        'days_since': (today - _day(last['day'])).days if last else None,
        'next_due': next_due.isoformat() if next_due else None,
        'days_until_due': (next_due - today).days if next_due else None,
        'last_reminder': last_reminder,
    }


def add(conn: sqlite3.Connection, day: str, days_late: int = 0, note: str | None = None,
        bags: float = 1, inches_before: float | None = None, inches_after: float | None = None) -> int:
    """Record a refill, and the salt level just before and after it if measured."""
    datetime.date.fromisoformat(day)  # ValueError on a bad date
    if not bags or float(bags) <= 0:
        raise ValueError("bags must be more than 0")
    cur = conn.execute(
        "INSERT INTO softener_salt_additions (day, days_late, bags, note, created_at) VALUES (?,?,?,?,?)",
        (day, int(days_late), float(bags), note or None, _now()),
    )
    aid = cur.lastrowid
    for phase, inches in (('before', inches_before), ('after', inches_after)):
        if inches is not None:
            add_level(conn, day, inches, addition_id=aid, phase=phase, commit=False)
    conn.commit()
    return aid


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def add_level(conn: sqlite3.Connection, day: str, inches: float, note: str | None = None,
              addition_id: int | None = None, phase: str | None = None, commit: bool = True) -> int:
    """Record a salt level: inches from the top of the salt to the top of the tube."""
    datetime.date.fromisoformat(day)
    inches = float(inches)
    if not 0 <= inches < 100:
        raise ValueError("inches must be between 0 and 100")
    if phase not in (None, 'before', 'after'):
        raise ValueError("phase must be 'before' or 'after'")
    cur = conn.execute(
        "INSERT INTO softener_salt_levels (day, inches, addition_id, phase, note, created_at) VALUES (?,?,?,?,?,?)",
        (day, inches, addition_id, phase, note or None, _now()),
    )
    if commit:
        conn.commit()
    return cur.lastrowid


def levels(conn: sqlite3.Connection, adds: list[dict] | None = None) -> list[dict]:
    """Every level reading in time order, each with `segment`: how many refills
    came before it. Readings in the same segment have no refill between them.
    A routine reading on a refill's day counts as after it."""
    adds = adds if adds is not None else additions(conn)
    index = {a['id']: i for i, a in enumerate(adds)}
    out = []
    for r in conn.execute(
        "SELECT id, day, inches, addition_id, phase, note, created_at FROM softener_salt_levels"
    ).fetchall():
        lv = dict(r)
        if lv['addition_id'] in index:
            lv['segment'] = index[lv['addition_id']] + (1 if lv['phase'] == 'after' else 0)
        else:
            lv['addition_id'] = lv['phase'] = None
            lv['segment'] = sum(1 for a in adds if a['day'] <= lv['day'])
        out.append(lv)
    out.sort(key=lambda lv: (lv['day'], lv['segment'], lv['created_at'], lv['id']))
    return out


def level_stats(conn: sqlite3.Connection, adds: list[dict] | None = None) -> dict:
    """Usage rate (inches/day) from readings between refills, and inches each
    refill added (before minus after), per bag."""
    adds = adds if adds is not None else additions(conn)
    lvs = levels(conn, adds)
    # Rate: the first and last reading of each segment, pooled over all segments
    inches = days = 0.0
    by_seg: dict[int, list[dict]] = {}
    for lv in lvs:
        by_seg.setdefault(lv['segment'], []).append(lv)
    for seg in by_seg.values():
        span = (_day(seg[-1]['day']) - _day(seg[0]['day'])).days
        if span >= 1:
            inches += seg[-1]['inches'] - seg[0]['inches']
            days += span
    rate = inches / days if days else None

    def at_refill(i: int, a: dict, phase: str) -> tuple[float | None, bool]:
        """The level just before (segment i) or after (segment i+1) refill a:
        a reading taken at the refill, else the nearest routine reading in
        that segment moved by the usage rate. Returns (inches, estimated)."""
        for lv in lvs:
            if lv['addition_id'] == a['id'] and lv['phase'] == phase:
                return lv['inches'], False
        seg = by_seg.get(i if phase == 'before' else i + 1) or []
        if not seg or rate is None:
            return None, False
        lv = seg[-1] if phase == 'before' else seg[0]
        gap = (_day(a['day']) - _day(lv['day'])).days
        if abs(gap) > ESTIMATE_WITHIN_DAYS:
            return None, False
        return lv['inches'] + rate * gap, gap != 0

    fills = []
    for i, a in enumerate(adds):
        before, eb = at_refill(i, a, 'before')
        after, ea = at_refill(i, a, 'after')
        if before is None or after is None:
            continue
        added = before - after
        fills.append({'addition_id': a['id'], 'day': a['day'], 'bags': a['bags'],
                      'before': round(before, 1), 'after': round(after, 1),
                      'inches': round(added, 1), 'inches_per_bag': round(added / a['bags'], 1),
                      'estimated': eb or ea})
    per_bag = [f['inches_per_bag'] for f in fills if f['inches'] > 0]
    return {
        'levels': lvs,
        'inches_per_day': round(rate, 4) if rate is not None else None,
        'inches_per_30_days': round(rate * 30, 1) if rate is not None else None,
        'rate_days': int(days),
        'fills': fills,
        'inches_per_bag': round(sum(per_bag) / len(per_bag), 1) if per_bag else None,
        'last_level': lvs[-1] if lvs else None,
    }


def check_reminder(conn: sqlite3.Connection, now: datetime.datetime | None = None) -> str | None:
    """Send the refill push if it's due and not sent in the last REPEAT_DAYS.
    Returns what happened (for the monitor's log), or None if nothing was due."""
    from smart_home import push as _push
    now = now or datetime.datetime.now()
    if now.hour < REMINDER_HOUR:
        return None
    st = status(conn, now.date())
    if st['days_until_due'] is None or st['days_until_due'] > 0:
        return None
    if st['last_reminder']:
        since = now - datetime.datetime.fromisoformat(st['last_reminder'])
        if since < datetime.timedelta(days=REPEAT_DAYS):
            return None
    overdue = -st['days_until_due']
    when = "today" if overdue == 0 else f"{overdue} day{'s' if overdue != 1 else ''} ago"
    body = (f"Time to add salt to the water softener (due {when}). "
            f"Last added {st['days_since']} days ago; it usually lasts about {st['interval_days']} days.")
    if not _push.send_notification(title="Water Softener Salt", body=body):
        return "reminder due but the push failed"
    conn.execute(
        "INSERT INTO softener_reminders (addition_id, sent_at) VALUES (?,?)",
        (st['additions'][-1]['id'], now.strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    return f"reminder sent ({when})"


def level_check_status(conn: sqlite3.Connection, today: datetime.date | None = None) -> dict:
    """When the salt level was last seen (a reading or a refill) and when the
    next check is due."""
    today = today or datetime.date.today()
    row = conn.execute(
        "SELECT MAX(d) FROM (SELECT MAX(day) AS d FROM softener_salt_levels "
        "UNION ALL SELECT MAX(day) FROM softener_salt_additions)"
    ).fetchone()
    last = row[0]
    if not last:
        return {'last_seen': None, 'next_check': None, 'days_until_check': None, 'last_reminder': None}
    nxt = _day(last) + datetime.timedelta(days=LEVEL_CHECK_DAYS)
    rem = conn.execute("SELECT MAX(sent_at) FROM softener_level_reminders").fetchone()[0]
    return {'last_seen': last, 'next_check': nxt.isoformat(),
            'days_until_check': (nxt - today).days, 'last_reminder': rem}


def check_level_reminder(conn: sqlite3.Connection, now: datetime.datetime | None = None) -> str | None:
    """Push "check the salt level" once LEVEL_CHECK_DAYS pass with no reading or
    refill, then every REPEAT_DAYS until one is recorded. Skipped while the
    refill reminder is due, since that one already says to look."""
    from smart_home import push as _push
    now = now or datetime.datetime.now()
    if now.hour < REMINDER_HOUR:
        return None
    chk = level_check_status(conn, now.date())
    if chk['days_until_check'] is None or chk['days_until_check'] > 0:
        return None
    refill = status(conn, now.date())
    if refill['days_until_due'] is not None and refill['days_until_due'] <= 0:
        return None
    if chk['last_reminder']:
        if now - datetime.datetime.fromisoformat(chk['last_reminder']) < datetime.timedelta(days=REPEAT_DAYS):
            return None
    days = (now.date() - _day(chk['last_seen'])).days
    body = (f"Measure from the top of the salt to the top of the brine tube and log it "
            f"(last checked {days} days ago).")
    st = level_stats(conn)
    if st['last_level'] and st['inches_per_30_days']:
        body += f" Last reading {st['last_level']['inches']:g}\"; it drops about {st['inches_per_30_days']:g}\" a month."
    if not _push.send_notification(title="Check Softener Salt", body=body):
        return "level check due but the push failed"
    conn.execute("INSERT INTO softener_level_reminders (sent_at) VALUES (?)", (now.strftime("%Y-%m-%d %H:%M:%S"),))
    conn.commit()
    return f"level check reminder sent ({days} days since last check)"
