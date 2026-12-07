"""Enphase solar: reads the IQ Gateway (Envoy) on the local network.

Gateway firmware 7+ only answers with an owner token (a JWT). The token comes
from Enphase's cloud: log in to Enlighten with the owner's email and password,
then ask entrez.enphaseenergy.com for a token for the gateway's serial number.
An owner token lasts a year; when the email and password are saved it's
renewed automatically a week before it runs out (or when the gateway rejects
it). Without them, a token pasted on /solar is used until it expires.

The monitor polls /production.json every minute into solar_readings, and the
microinverters every five minutes into solar_inverter_readings. The outcome of
the last poll is kept in solar_status so /solar can show a failure.

Config (~/.config/smart-home/enphase.json, mode 600):
  {"host": "envoy.local", "serial": "...", "email": "...", "password": "...",
   "token": "...", "token_expires": 1796000000}
"""
from __future__ import annotations

import base64
import datetime
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import httpx

CONFIG_PATH = Path(os.path.expanduser("~/.config/smart-home/enphase.json"))
LOGIN_URL = "https://enlighten.enphaseenergy.com/login/login.json"
TOKEN_URL = "https://entrez.enphaseenergy.com/tokens"
RENEW_BEFORE = 7 * 86400  # renew a token this long before it expires
POLL_SECONDS = 60
INVERTER_EVERY = 5  # polls between microinverter reads (they report every 5 min)
NIGHT_MINUTES = 120  # 0 W for this long after the last flicker means the sun is down


class EnphaseError(Exception):
    pass


def load_config() -> dict | None:
    if not CONFIG_PATH.exists():
        return None
    return json.loads(CONFIG_PATH.read_text())


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ── Gateway info and tokens ───────────────────────────────────────────────

def gateway_info(host: str) -> dict:
    """Serial number and firmware from the gateway's /info (needs no token)."""
    try:
        r = httpx.get(f"https://{host}/info", verify=False, timeout=10)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise EnphaseError(f"Couldn't reach the gateway at {host}: {e}") from e
    sn = re.search(r"<sn>(\w+)</sn>", r.text)
    sw = re.search(r"<software>([^<]+)</software>", r.text)
    if not sn:
        raise EnphaseError(f"{host} answered /info without a serial number; is it an Enphase gateway?")
    return {"serial": sn.group(1), "firmware": sw.group(1) if sw else None}


def token_expiry(token: str) -> int | None:
    """The exp claim of a JWT (not verified; the gateway does that)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, ValueError, TypeError):
        return None


def _enlighten_login(c: httpx.Client, email: str, password: str) -> dict:
    """Log in to Enlighten; c keeps the session cookies. Returns the login
    response (session_id, system_id)."""
    try:
        r = c.post(LOGIN_URL, data={"user[email]": email, "user[password]": password})
    except httpx.HTTPError as e:
        raise EnphaseError(f"Couldn't reach Enlighten to log in: {e}") from e
    try:
        login = r.json()
    except ValueError:
        login = {}
    if r.status_code != 200 or login.get("message") != "success" or not login.get("session_id"):
        msg = login.get("message") or f"HTTP {r.status_code}"
        raise EnphaseError(f"Enlighten login failed: {msg}")
    return login


def fetch_token(email: str, password: str, serial: str) -> str:
    """An owner token for the gateway, from Enphase's cloud."""
    with httpx.Client(timeout=30) as c:
        login = _enlighten_login(c, email, password)
        try:
            r = c.post(TOKEN_URL, json={"session_id": login["session_id"], "serial_num": serial,
                                        "username": email})
        except httpx.HTTPError as e:
            raise EnphaseError(f"Couldn't reach Enphase for a gateway token: {e}") from e
        token = r.text.strip()
        if r.status_code != 200 or token.count(".") != 2:
            raise EnphaseError(f"Enphase wouldn't issue a token for gateway {serial} "
                               f"(HTTP {r.status_code}): {token[:200]}")
        return token


def renew_token(cfg: dict) -> dict:
    if not (cfg.get("email") and cfg.get("password")):
        raise EnphaseError("The gateway token has expired or was rejected. Enter your Enlighten login "
                           "(or a new token) on the Solar page.")
    token = fetch_token(cfg["email"], cfg["password"], cfg["serial"])
    cfg = {**cfg, "token": token, "token_expires": token_expiry(token)}
    save_config(cfg)
    return cfg


def _get(cfg: dict, path: str) -> tuple[object, dict]:
    """GET a gateway endpoint as JSON, renewing the token when it's near
    expiry or refused. Returns (data, cfg) — cfg changes when renewed."""
    exp = cfg.get("token_expires")
    if exp and exp - time.time() < RENEW_BEFORE and cfg.get("password"):
        cfg = renew_token(cfg)
    for attempt in (1, 2):
        try:
            r = httpx.get(f"https://{cfg['host']}{path}", verify=False, timeout=30,
                          headers={"Authorization": f"Bearer {cfg['token']}", "Accept": "application/json"})
        except httpx.HTTPError as e:
            raise EnphaseError(f"Couldn't reach the gateway at {cfg['host']}: {e}") from e
        if r.status_code == 401 and attempt == 1:
            cfg = renew_token(cfg)
            continue
        if r.status_code != 200:
            raise EnphaseError(f"Gateway {path} answered HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json(), cfg
        except ValueError as e:
            raise EnphaseError(f"Gateway {path} didn't return JSON: {r.text[:200]}") from e
    raise AssertionError("unreachable")


# ── Readings ──────────────────────────────────────────────────────────────

def parse_production(data: dict) -> dict:
    """Watts now and lifetime Wh from /production.json?details=1.

    The revenue-grade production meter (CT) is preferred over the inverters'
    own sum. Consumption and net (grid) need consumption CTs; without them
    those are None. net_w is positive when importing from the grid and
    negative when exporting."""
    def find(section: str, mtype: str | None, typ: str) -> dict | None:
        for d in data.get(section) or []:
            if d.get("type") == typ and (mtype is None or d.get("measurementType") == mtype):
                if typ != "eim" or d.get("activeCount", 1):
                    return d
        return None

    meter = find("production", "production", "eim")
    inv = find("production", None, "inverters")
    prod = meter or inv
    if prod is None:
        raise EnphaseError(f"No production figures in /production.json: {json.dumps(data)[:300]}")
    total = find("consumption", "total-consumption", "eim")
    net = find("consumption", "net-consumption", "eim")
    num = lambda d, k: float(d[k]) if d and d.get(k) is not None else None
    return {
        "production_w": num(prod, "wNow"),
        "production_wh": num(prod, "whLifetime"),
        "consumption_w": num(total, "wNow"),
        "consumption_wh": num(total, "whLifetime"),
        "net_w": num(net, "wNow"),
        "inverters_active": int(inv["activeCount"]) if inv and inv.get("activeCount") is not None else None,
    }


def poll(conn: sqlite3.Connection, cfg: dict, with_inverters: bool) -> tuple[dict, dict]:
    """Read the gateway once and store it. Returns (reading, cfg)."""
    data, cfg = _get(cfg, "/production.json?details=1")
    reading = parse_production(data)
    ts = _now()
    conn.execute(
        "INSERT INTO solar_readings (ts, production_w, consumption_w, net_w, production_wh, consumption_wh, "
        "inverters_active) VALUES (?,?,?,?,?,?,?)",
        (ts, reading["production_w"], reading["consumption_w"], reading["net_w"],
         reading["production_wh"], reading["consumption_wh"], reading["inverters_active"]),
    )
    if with_inverters:
        invs, cfg = _get(cfg, "/api/v1/production/inverters")
        for i in invs:
            rep = datetime.datetime.fromtimestamp(int(i["lastReportDate"])).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                "INSERT OR IGNORE INTO solar_inverter_readings (serial, report_ts, watts, max_watts) "
                "VALUES (?,?,?,?)",
                (str(i["serialNumber"]), rep, i.get("lastReportWatts"), i.get("maxReportWatts")),
            )
    conn.execute(
        "INSERT INTO solar_status (id, last_attempt, last_ok, last_error) VALUES (1, ?, ?, NULL) "
        "ON CONFLICT(id) DO UPDATE SET last_attempt=excluded.last_attempt, last_ok=excluded.last_ok, last_error=NULL",
        (ts, ts),
    )
    conn.commit()
    record_sun_events(conn)
    return reading, cfg


def record_sun_events(conn: sqlite3.Connection) -> int:
    """Record when the panels go dark and wake up, to track the seasons.
    'solar_on' is the first reading above 0 W after the night (the first
    flicker at dawn); 'solar_off' is the last reading above 0 W before it
    (the last flicker at dusk). The night is a stretch of 0 W readings of at
    least NIGHT_MINUTES, so a 'solar_off' is written that long after dusk.
    Scans the gateway readings since the last such event (all of them the
    first time, which backfills history). Returns the number of events added."""
    last = conn.execute(
        "SELECT ts, event_type FROM temperature_events WHERE event_type IN ('solar_off','solar_on') "
        "ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    state = last[1] if last else None
    # After an 'on', start at that reading so the day's last flicker can be found.
    op = ">" if state == "solar_off" else ">="
    rows = conn.execute(
        "SELECT ts, production_w FROM solar_readings WHERE source IS NULL AND production_w IS NOT NULL "
        f"AND ts {op} ? ORDER BY ts",
        (last[0] if last else "",),
    ).fetchall()
    night = datetime.timedelta(minutes=NIGHT_MINUTES)
    parse = lambda t: datetime.datetime.strptime(t, "%Y-%m-%d %H:%M:%S")
    added = 0
    prev = None     # the reading before
    lit = None      # the latest reading above 0 W
    for ts, w in rows:
        event = None
        if w > 0:
            if state == "solar_off" or (state is None and prev and prev[1] <= 0):
                event = (ts, "solar_on", f"{w:.0f} W")
            lit = (ts, w)
        elif state != "solar_off" and lit and parse(ts) - parse(lit[0]) >= night:
            event = (lit[0], "solar_off", f"{lit[1]:.0f} W")
        if event:
            cur = conn.execute(
                "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,NULL,?)",
                event,
            )
            added += cur.rowcount
            state = event[1]
        prev = (ts, w)
    if added:
        conn.commit()
    return added


def record_error(conn: sqlite3.Connection, err: str) -> None:
    conn.execute(
        "INSERT INTO solar_status (id, last_attempt, last_error) VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_attempt=excluded.last_attempt, last_error=excluded.last_error",
        (_now(), err),
    )
    conn.commit()


# ── Backfill from Enlighten ───────────────────────────────────────────────

def backfill(conn: sqlite3.Connection, cfg: dict, start_day: str, end_day: str) -> dict:
    """Fill the time before the first gateway reading with Enlighten's
    15-minute production (source 'enlighten'). Each interval becomes a row at
    its end time with its average power; production_wh is counted back from
    the first gateway reading's meter counter, so daily totals line up.
    Re-running replaces earlier backfilled rows."""
    if not (cfg.get("email") and cfg.get("password")):
        raise EnphaseError("Backfilling needs the Enlighten login saved on the Solar page")
    first = conn.execute(
        "SELECT ts, production_wh FROM solar_readings WHERE source IS NULL AND production_wh IS NOT NULL "
        "ORDER BY ts LIMIT 1").fetchone()
    if first is None:
        raise EnphaseError("No gateway readings yet to line the backfill up with")
    first_ts, counter = first[0], first[1]
    first_t = datetime.datetime.fromisoformat(first_ts).timestamp()

    with httpx.Client(timeout=60, follow_redirects=True) as c:
        login = _enlighten_login(c, cfg["email"], cfg["password"])
        sid = login.get("system_id")
        if not sid:
            raise EnphaseError(f"Enlighten login didn't say which system is yours: {list(login)}")
        url = f"https://enlighten.enphaseenergy.com/pv/systems/{sid}/daily_energy"
        try:
            r = c.get(url, params={"start_date": start_day, "end_date": end_day},
                      headers={"Accept": "application/json"})
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise EnphaseError(f"Couldn't read Enlighten's daily energy: {e}") from e

    intervals = []  # (end unix time, Wh)
    for day in data.get("stats") or []:
        t0, step = int(day["start_time"]), int(day.get("interval_length") or 900)
        for i, wh in enumerate(day.get("production") or []):
            end = t0 + (i + 1) * step
            if wh is not None and end <= first_t:
                intervals.append((end, float(wh), step))
    intervals.sort()

    conn.execute("DELETE FROM solar_readings WHERE source = 'enlighten'")
    after = sum(wh for _, wh, _ in intervals)  # energy between each row and the first gateway reading
    rows = []
    for end, wh, step in intervals:
        after -= wh
        ts = datetime.datetime.fromtimestamp(end).strftime("%Y-%m-%d %H:%M:%S")
        rows.append((ts, wh * 3600 / step, counter - after, "enlighten"))
    conn.executemany(
        "INSERT INTO solar_readings (ts, production_w, production_wh, source) VALUES (?,?,?,?)", rows)
    conn.commit()
    return {"system_id": sid, "n_rows": len(rows), "kwh": round(sum(wh for _, wh, _ in intervals) / 1000, 3),
            "first": rows[0][0] if rows else None, "last": rows[-1][0] if rows else None,
            "gateway_from": first_ts}


# ── Summaries for the web page ────────────────────────────────────────────

MAX_GAP_SECONDS = 600  # don't integrate power across a gap longer than this


def daily_totals(conn: sqlite3.Connection, start_day: str, end_day: str) -> list[dict]:
    """kWh per local day: produced and consumed from the meters' lifetime
    counters (so monitor downtime doesn't lose energy), and grid import and
    export by integrating net watts between readings."""
    prev = conn.execute(
        "SELECT MAX(production_wh), MAX(consumption_wh) FROM solar_readings WHERE ts < ?",
        (start_day,),
    ).fetchone()
    prev_prod, prev_cons = (prev[0], prev[1]) if prev else (None, None)
    days = conn.execute(
        "SELECT substr(ts,1,10) AS day, MIN(production_wh), MAX(production_wh), "
        "MIN(consumption_wh), MAX(consumption_wh), MAX(production_w), COUNT(*) "
        "FROM solar_readings WHERE ts >= ? AND ts < date(?, '+1 day') GROUP BY day ORDER BY day",
        (start_day, end_day),
    ).fetchall()

    def delta(lo, hi, prev_hi):
        if hi is None:
            return None
        base = prev_hi if prev_hi is not None and prev_hi <= hi else lo
        return round((hi - base) / 1000, 3)

    out = {}
    for day, plo, phi, clo, chi, peak, n in days:
        out[day] = {"day": day, "production_kwh": delta(plo, phi, prev_prod),
                    "consumption_kwh": delta(clo, chi, prev_cons),
                    "import_kwh": None, "export_kwh": None, "peak_w": peak, "n_readings": n}
        if phi is not None:
            prev_prod = phi
        if chi is not None:
            prev_cons = chi

    last_t = last_w = None
    for ts, net in conn.execute(
        "SELECT ts, net_w FROM solar_readings WHERE ts >= ? AND ts < date(?, '+1 day') AND net_w IS NOT NULL "
        "ORDER BY ts", (start_day, end_day)
    ):
        t = datetime.datetime.fromisoformat(ts)
        if last_t is not None and last_t.date() == t.date():
            dt = (t - last_t).total_seconds()
            if 0 < dt <= MAX_GAP_SECONDS:
                wh = (last_w + net) / 2 * dt / 3600
                d = out[ts[:10]]
                d["import_kwh"] = (d["import_kwh"] or 0) + max(wh, 0) / 1000
                d["export_kwh"] = (d["export_kwh"] or 0) + max(-wh, 0) / 1000
        last_t, last_w = t, net
    for d in out.values():
        for k in ("import_kwh", "export_kwh"):
            if d[k] is not None:
                d[k] = round(d[k], 3)
    return list(out.values())


# ── Cloudiness ────────────────────────────────────────────────────────────

CLOUD_WINDOW_DAYS = 45  # the clearest day within this many days sets 0% cloudy


def clear_sky_index(observer, day: datetime.date) -> float:
    """How much sun a cloudless day gets at this place and date: the sun's
    height (sine of its elevation) summed over the day in 10-minute steps.
    Lets days of different length and sun height be compared."""
    from astral.sun import elevation
    import math
    t = datetime.datetime(day.year, day.month, day.day).astimezone()
    end = t + datetime.timedelta(days=1)
    total = 0.0
    while t < end:
        total += max(0.0, math.sin(math.radians(elevation(observer, t))))
        t += datetime.timedelta(minutes=10)
    return total


def cloudiness(conn: sqlite3.Connection, observer, days: list[str], skip: set[str] = frozenset()) -> dict:
    """Estimate how cloudy each of `days` was from its energy: kWh divided by
    the clear-sky index, compared with the best such ratio within
    CLOUD_WINDOW_DAYS either side (the clearest day seen around that time of
    year = 0%). Days in `skip` (e.g. today, not over yet) are left out.
    Returns {day: {'cloudy_pct', 'kwh', 'clearest_day', 'days_compared'}}."""
    if not days:
        return {}
    win = datetime.timedelta(days=CLOUD_WINDOW_DAYS)
    lo = (datetime.date.fromisoformat(min(days)) - win).isoformat()
    hi = min(datetime.date.fromisoformat(max(days)) + win, datetime.date.today()).isoformat()
    ratio = {}
    kwh = {}
    for t in daily_totals(conn, lo, hi):
        if t["day"] in skip or not t["production_kwh"]:
            continue
        idx = clear_sky_index(observer, datetime.date.fromisoformat(t["day"]))
        if idx > 0:
            ratio[t["day"]] = t["production_kwh"] / idx
            kwh[t["day"]] = t["production_kwh"]
    out = {}
    for d in days:
        if d not in ratio:
            continue
        dd = datetime.date.fromisoformat(d)
        near = {k: v for k, v in ratio.items() if abs(datetime.date.fromisoformat(k) - dd) <= win}
        best = max(near, key=near.get)
        out[d] = {"cloudy_pct": round(max(0.0, 1 - ratio[d] / near[best]) * 100),
                  "kwh": round(kwh[d], 1), "clearest_day": best, "days_compared": len(near)}
    return out


def latest_inverters(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT r.serial, r.report_ts, r.watts, r.max_watts FROM solar_inverter_readings r "
        "JOIN (SELECT serial, MAX(report_ts) AS m FROM solar_inverter_readings GROUP BY serial) l "
        "ON l.serial = r.serial AND l.m = r.report_ts ORDER BY r.serial"
    ).fetchall()
    today = datetime.date.today().isoformat()
    peaks = dict(conn.execute(
        "SELECT serial, MAX(watts) FROM solar_inverter_readings WHERE report_ts >= ? GROUP BY serial", (today,)
    ).fetchall())
    return [{"serial": s, "report_ts": ts, "watts": w, "max_watts": mw, "peak_today_w": peaks.get(s)}
            for s, ts, w, mw in rows]
