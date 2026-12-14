from __future__ import annotations
import datetime
import functools
import json
import os
import re
import sqlite3
import threading
from flask import Flask, jsonify, redirect, request, Response
from flask.json.provider import DefaultJSONProvider
from flask_compress import Compress
from smart_home.db import open_db, match_product, prune_products
from smart_home.db import SHADE_PROBE_PREFIX, shade_probe_labels, write_outside_shade


# ── Timezone-aware timestamps ────────────────────────────────────────────────
# The DB stores timestamps as naive server-local strings ("2026-11-10 06:55:00").
# Browsers parse those as *their* local time, so a client in another timezone
# sees everything shifted (e.g. every sensor looks hours stale / offline).
# Every JSON response therefore rewrites naive timestamp strings to ISO 8601
# with the server's UTC offset for that instant (DST-aware), e.g.
# "2026-11-10T06:55:00-07:00". Date-only strings ("2026-11-10") are untouched.

_NAIVE_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?")


@functools.lru_cache(maxsize=65536)
def _local_ts_to_aware(s: str) -> str:
    """'YYYY-MM-DD HH:MM[:SS[.ffffff]]' in server-local time → ISO 8601 with offset."""
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return s
    # astimezone() on a naive datetime treats it as system local time,
    # picking the correct offset (MST vs MDT) for that particular instant.
    return dt.astimezone().isoformat(timespec="milliseconds" if dt.microsecond else "seconds")


def _tz_tag(obj):
    if isinstance(obj, str):
        return _local_ts_to_aware(obj) if _NAIVE_TS_RE.fullmatch(obj) else obj
    if isinstance(obj, dict):
        return {k: _tz_tag(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_tz_tag(v) for v in obj]
    return obj


class _TzJSONProvider(DefaultJSONProvider):
    def dumps(self, obj, **kwargs):
        return super().dumps(_tz_tag(obj), **kwargs)


def _arg_ts(name: str) -> str | None:
    """Read a timestamp query param and return it as a naive server-local
    'YYYY-MM-DD HH:MM:SS' string for comparing against DB values. Accepts
    timezone-aware ISO 8601 (what the dashboard sends, e.g. toISOString())
    as well as legacy naive server-local values."""
    raw = (request.args.get(name) or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return raw.replace("T", " ")
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


app = Flask(__name__)
app.json = _TzJSONProvider(app)
Compress(app)
_db_path: str = ""


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# ── Breadcrumbs ──────────────────────────────────────────────────────────────
# Every HTML page gets a breadcrumb bar injected right after <body>.  Each
# entry maps a path to (label, parent path); the trail is built by walking
# parents up to "/".  Dynamic pages (one receipt, one bill…) are resolved in
# _crumb_for() below.
_CRUMBS: dict[str, tuple[str, str | None]] = {
    "/": ("Home", None),
    "/climate": ("Climate", "/"),
    "/trends": ("Trends", "/"),
    "/devices": ("Devices", "/"),
    "/zones": ("Zones", "/"),
    "/map": ("Map", "/"),
    "/map-settings": ("Settings", "/map"),
    "/gas": ("Gas Prices", "/"),
    "/softener": ("Water Softener Salt", "/"),
    "/solar": ("Solar", "/"),
    "/presence": ("Presence", "/"),
    "/chart/temperature": ("Temperature", "/"),
    "/chart/typical-day": ("Typical Day", "/chart/temperature"),
    "/chart/humidity": ("Humidity", "/"),
    "/chart/energy": ("Energy Usage", "/"),
    "/chart/differential": ("Differentials", "/"),
    "/chart/sensors": ("Sensor Battery Life", "/"),
    "/chart/signal": ("Signal Strength", "/"),
    "/chart/db-sizes": ("Database Growth", "/"),
    "/events": ("Temperature Events", "/"),
    "/process-stats": ("Process Stats", "/"),
    "/camera": ("Cameras", "/"),
    "/camera/zones": ("Zones", "/camera"),
    "/garage": ("Garage Door", "/"),
    "/gpu": ("GPU Temperatures", "/"),
    "/rssi": ("Bluetooth Signal", "/"),
    "/water-chemistry": ("Water Chemistry", "/"),
    "/email-archive": ("Email Archive", "/"),
    "/cost-of-living": ("Cost of Living", "/"),
    "/receipts": ("Receipts", "/cost-of-living"),
    "/receipts/items": ("Products", "/receipts"),
    "/receipts/sort": ("Sort into zones", "/receipts"),
    "/receipts/photos": ("Product Photos", "/receipts/items"),
    "/receipts/new": ("Add Receipt", "/receipts"),
    "/utilities": ("Utilities", "/cost-of-living"),
    "/income": ("Income", "/cost-of-living"),
}


def _crumb_for(path: str) -> tuple[str, str | None] | None:
    """(label, parent) for a path, including dynamic detail pages."""
    if path in _CRUMBS:
        return _CRUMBS[path]
    import re as _re
    from urllib.parse import unquote
    if m := _re.fullmatch(r"/receipts/(\d+)", path):
        return (f"Receipt #{m.group(1)}", "/receipts")
    if m := _re.fullmatch(r"/receipts/products/(\d+)", path):
        return (f"Product #{m.group(1)}", "/receipts/items")
    if m := _re.fullmatch(r"/utilities/(\d+)", path):
        return (f"Bill #{m.group(1)}", "/utilities")
    if m := _re.fullmatch(r"/water-chemistry/(.+)", path):
        name = unquote(m.group(1))
        return ("Unzoned" if name == "__unzoned__" else name, "/water-chemistry")
    if path.startswith("/email-archive/"):
        return ("Message", "/email-archive")
    if _re.fullmatch(r"/zones/\d+/categories", path):
        return ("Categories", "/zones")
    return None


def _breadcrumb_html(path: str) -> str:
    import html as _html
    path = path.rstrip("/") or "/"
    trail: list[tuple[str, str]] = []
    node: str | None = path
    crumb = _crumb_for(path)
    if crumb is None:
        # Unknown page: still offer a way home.
        trail = [("Home", "/")]
        current = None
    else:
        current = crumb[0]
        node = crumb[1]
        while node is not None and len(trail) < 10:
            c = _crumb_for(node)
            if c is None:
                break
            trail.append((c[0], node))
            node = c[1]
        trail.reverse()
    sep = '<span class="_bc-sep">&rsaquo;</span>'
    parts = [f'<a href="{_html.escape(href)}">{_html.escape(label)}</a>' for label, href in trail]
    if current is not None:
        parts.append(f'<span class="_bc-cur">{_html.escape(current)}</span>')
    return (
        '<style>'
        '._bc{display:flex;flex-wrap:wrap;align-items:center;gap:.15rem .45rem;'
        'font-size:.85rem;font-weight:500;margin:0 0 1rem;padding:.45rem .8rem;'
        'background:#fff;border:1px solid #d0dce8;border-radius:8px;color:#7a90a8}'
        '._bc a{color:#2e7dd4;text-decoration:none}._bc a:hover{text-decoration:underline}'
        '._bc-cur{color:#1a2a3a;font-weight:600}._bc-sep{color:#aabbc8}'
        '</style>'
        f'<nav class="_bc" aria-label="Breadcrumb">{sep.join(parts)}</nav>'
    )


@app.after_request
def _inject_breadcrumbs(resp: Response) -> Response:
    path = request.path
    if (path == "/" or path.startswith("/api/") or resp.status_code != 200
            or resp.mimetype != "text/html" or resp.direct_passthrough):
        return resp
    body = resp.get_data(as_text=True)
    import re as _re
    m = _re.search(r"<body[^>]*>", body)
    if not m:
        return resp
    resp.set_data(body[:m.end()] + "\n  " + _breadcrumb_html(path) + body[m.end():])
    return resp


# The outside-shade-east/west probes only feed the derived "outside-shade"
# reading (the lower of the two); the site never shows them on their own.
_HIDE_PROBES = "label NOT LIKE 'outside-shade-%'"
# With ?sensors=physical (the battery page), it's the other way around: every
# real sensor, probes included, and not the derived reading, which has no battery.
_PHYSICAL_ONLY = "COALESCE(address, '') != 'derived'"


def _sensor_filter() -> str:
    # ?sensors=all (the differentials page): everything, the probes included.
    sensors = request.args.get("sensors")
    if sensors == "all":
        return "1"
    return _PHYSICAL_ONLY if sensors == "physical" else _HIDE_PROBES


@app.get("/api/current")
def current():
    """Latest reading for each sensor label, including water chemistry sensors."""
    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT label, temp_f, humidity, rssi, ts, 'reading' AS source
            FROM readings
            WHERE id IN (
                SELECT MAX(id) FROM readings WHERE temp_f IS NOT NULL AND {_sensor_filter()} GROUP BY label
            )
            UNION ALL
            SELECT label,
                   ROUND(temp_c * 9.0/5.0 + 32, 2) AS temp_f,
                   NULL AS humidity, rssi, ts, 'pool' AS source
            FROM pool_readings
            WHERE id IN (
                SELECT MAX(id) FROM pool_readings GROUP BY label
            )
            ORDER BY label
        """).fetchall()
    return jsonify([dict(r) for r in rows])


class _RelayDev:
    __slots__ = ("name", "address")


class _RelayAdv:
    __slots__ = ("local_name", "manufacturer_data", "service_data", "rssi")


def _relay_normalize_uuid(s: str) -> str:
    s = s.lower().strip()
    if len(s) == 4:   # "181a"
        return f"0000{s}-0000-1000-8000-00805f9b34fb"
    if len(s) == 8:   # "0000181a"
        return f"{s}-0000-1000-8000-00805f9b34fb"
    return s


def _ingest_buffered_batch(conn, relay_id: str, bd: dict, label_map: dict, now_utc: str) -> int:
    """Store the sensor readings from one batch a relay buffered while it
    couldn't reach the server, and log it for `smart-home relay-log`.
    Returns how many readings were inserted."""
    from smart_home.scanner import is_govee_h5074, is_pvvx_lywsd03mmc
    from smart_home.decoder import decode_advertisement, decode_pvvx_advertisement
    from smart_home.db import insert_reading

    bd_adverts = bd.get("advertisements") or []
    bd_raw_ts = bd.get("batch_ts")
    bd_ts_local = None
    if bd_raw_ts:
        try:
            bd_dt_utc = datetime.datetime.strptime(bd_raw_ts, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.timezone.utc
            )
            bd_dt_local = bd_dt_utc.astimezone().replace(second=0, microsecond=0)
            bd_ts_local = bd_dt_local.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            pass
    bd_inserted = 0
    bd_labeled: dict = {"_buffered": True}
    for adv_json in bd_adverts:
        address = (adv_json.get("address") or "").upper()
        name = adv_json.get("name") or ""
        manufacturer_data = {}
        for k, v in (adv_json.get("manufacturer_data") or {}).items():
            try:
                manufacturer_data[int(k)] = bytes.fromhex(v)
            except (ValueError, TypeError):
                pass
        service_data = {}
        for k, v in (adv_json.get("service_data") or {}).items():
            try:
                service_data[_relay_normalize_uuid(k)] = bytes.fromhex(v)
            except (ValueError, TypeError):
                pass
        rssi = adv_json.get("rssi")
        dev = _RelayDev(); dev.name = name; dev.address = address
        adv = _RelayAdv(); adv.local_name = name
        adv.manufacturer_data = manufacturer_data
        adv.service_data = service_data; adv.rssi = rssi
        reading = None
        if is_govee_h5074(dev, adv):
            reading = decode_advertisement(address, name, manufacturer_data, rssi)
        elif is_pvvx_lywsd03mmc(dev, adv):
            reading = decode_pvvx_advertisement(address, name, service_data, rssi)
        if reading is not None:
            reading.label = label_map.get(address)
            if reading.label:
                insert_reading(conn, reading, bd_ts_local)
                bd_inserted += 1
                if rssi is not None:
                    bd_labeled[reading.label] = rssi
                if bd_ts_local and reading.label.startswith(SHADE_PROBE_PREFIX):
                    write_outside_shade(conn, bd_ts_local, shade_probe_labels(label_map))
    conn.execute(
        "INSERT INTO relay_log (ts, relay_id, batch_ts, n_adverts, n_inserted, labeled_json, rev) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (now_utc, relay_id, bd_raw_ts, len(bd_adverts), bd_inserted,
         json.dumps(bd_labeled), bd.get("rev")),
    )
    return bd_inserted


@app.post("/api/ble-relay/buffered")
def ble_relay_buffered():
    """Receive batches a relay stored in flash while the server was unreachable.

    Relays send these in small chunks after a live POST succeeds: rev78+ as
    NDJSON (one batch object per line), rev77 as
    {"relay_id": ..., "rev": ..., "batches": [<batch JSON object>, ...]}.
    Only a 200 tells the relay to delete the batches, so anything that isn't
    a client error must not return 200 without storing them.
    """
    from smart_home import relay as _relay
    from smart_home import labels as _labels

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing or invalid Authorization header"}), 401
    relay_cfg = _relay.find_relay_by_token(auth[len("Bearer "):])
    if relay_cfg is None:
        return jsonify({"error": "unknown token"}), 401

    rejected = 0
    if request.mimetype == "application/x-ndjson":
        # rev78+: the relay streams a stored segment file as-is, one batch per
        # line, so it never has to hold the request body in RAM.
        batches = []
        for line in request.get_data(as_text=True).splitlines():
            if not line.strip():
                continue
            try:
                batches.append(json.loads(line))
            except ValueError:
                rejected += 1
    else:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("batches"), list):
            return jsonify({"error": "body must be NDJSON, or a JSON object with a 'batches' list"}), 400
        batches = data["batches"]

    label_map = _labels.load()
    now_utc = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    with _conn() as conn:
        for bd in batches:
            if not isinstance(bd, dict):
                rejected += 1
                continue
            inserted += _ingest_buffered_batch(conn, relay_cfg["id"], bd, label_map, now_utc)
    if rejected:
        print(f"[ble-relay] relay={relay_cfg['id']} buffered: rejected {rejected} "
              f"malformed batch(es)", flush=True)
    print(f"[ble-relay] relay={relay_cfg['id']} buffered chunk: {len(batches)} "
          f"batches, {inserted} readings, body_len={request.content_length}", flush=True)
    return jsonify({"ok": True, "batches": len(batches) + rejected,
                    "inserted": inserted, "rejected": rejected})


@app.post("/api/ble-relay")
def ble_relay():
    """Receive batched BLE advertisements from ESP32 relay devices."""
    from smart_home import relay as _relay
    from smart_home.scanner import is_govee_h5074, is_pvvx_lywsd03mmc
    from smart_home.decoder import (
        decode_advertisement, decode_pvvx_advertisement, Reading,
    )
    from smart_home import labels as _labels
    from smart_home import ble_types as _ble_types
    from smart_home.db import insert_reading

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing or invalid Authorization header"}), 401
    token = auth[len("Bearer "):]

    relay_cfg = _relay.find_relay_by_token(token)
    if relay_cfg is None:
        return jsonify({"error": "unknown token"}), 401

    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "invalid JSON body"}), 400

    advertisements = data.get("advertisements") or []
    label_map = _labels.load()

    # batch_ts is a UTC timestamp from the relay's NTP-synced clock.
    # Convert to server local time so it's consistent with datetime.now() readings.
    raw_batch_ts = data.get("batch_ts")
    batch_ts_local: str | None = None
    if raw_batch_ts:
        try:
            dt_utc = datetime.datetime.strptime(raw_batch_ts, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.timezone.utc
            )
            # Round to minute boundary to match snapshot_loop cadence; this lets
            # INSERT OR IGNORE deduplicate against main-scanner readings and only
            # fill gaps where the main scanner was offline.
            dt_local = dt_utc.astimezone().replace(second=0, microsecond=0)
            batch_ts_local = dt_local.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            pass

    # Minimal stand-ins for bleak's BLEDevice / AdvertisementData so we can
    # reuse the existing is_* detection functions without modification.
    class _Dev:
        __slots__ = ("name", "address")
    class _Adv:
        __slots__ = ("local_name", "manufacturer_data", "service_data", "rssi")

    def _normalize_uuid(s: str) -> str:
        s = s.lower().strip()
        if len(s) == 4:   # "181a"
            return f"0000{s}-0000-1000-8000-00805f9b34fb"
        if len(s) == 8:   # "0000181a"
            return f"{s}-0000-1000-8000-00805f9b34fb"
        return s

    inserted = 0
    labeled_seen: dict = {}  # {label: rssi} for all labeled devices seen this batch
    with _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO relay_checkin (relay_id, ts) "
            "VALUES (?, strftime('%Y-%m-%d %H:%M:%S','now'))",
            (relay_cfg["id"],)
        )

        for adv_json in advertisements:
            address = (adv_json.get("address") or "").upper()
            name = adv_json.get("name") or ""

            raw_mfr = adv_json.get("manufacturer_data") or {}
            manufacturer_data = {}
            for k, v in raw_mfr.items():
                try:
                    manufacturer_data[int(k)] = bytes.fromhex(v)
                except (ValueError, TypeError):
                    pass

            raw_svc = adv_json.get("service_data") or {}
            service_data = {}
            for k, v in raw_svc.items():
                try:
                    service_data[_normalize_uuid(k)] = bytes.fromhex(v)
                except (ValueError, TypeError):
                    pass

            rssi = adv_json.get("rssi")

            dev = _Dev()
            dev.name = name
            dev.address = address
            adv = _Adv()
            adv.local_name = name
            adv.manufacturer_data = manufacturer_data
            adv.service_data = service_data
            adv.rssi = rssi

            reading = None
            if is_govee_h5074(dev, adv):
                reading = decode_advertisement(address, name, manufacturer_data, rssi)
            elif is_pvvx_lywsd03mmc(dev, adv):
                reading = decode_pvvx_advertisement(address, name, service_data, rssi)

            if reading is not None:
                reading.label = label_map.get(address)
                _ble_types.record(address, reading.device_type)
                if reading.label:
                    insert_reading(conn, reading, batch_ts_local)
                    inserted += 1
                    if batch_ts_local and reading.label.startswith(SHADE_PROBE_PREFIX):
                        write_outside_shade(conn, batch_ts_local, shade_probe_labels(label_map))
                        conn.commit()
                    if rssi is not None:
                        labeled_seen[reading.label] = rssi

        # Handle BLE-YC01 reading if included in the batch.
        pool_reading = data.get("ble_yc01_reading") or {}
        _pool_reading_stored = False
        if pool_reading:
            pool_result_hex = pool_reading.get("result_hex") or ""
            pool_label = pool_reading.get("label") or ""
            pool_address = (pool_reading.get("address") or "").upper()
            pool_rssi = pool_reading.get("rssi")
            try:
                raw = bytes.fromhex(pool_result_hex)
            except ValueError:
                raw = None
            if raw:
                from smart_home import pool as _pool
                from smart_home.db import insert_pool_reading
                reading = _pool.parse_gatt_data(raw)
                if reading:
                    reading.address = pool_address
                    reading.label = pool_label
                    reading.rssi = pool_rssi
                    current_zone = _pool.get_device_zone(pool_label, pool_address)
                    insert_pool_reading(conn, reading, zone=current_zone)
                    _pool_reading_stored = True
                    if pool_rssi is not None:
                        labeled_seen[pool_label] = pool_rssi
                    # One-time measurement: check stability and complete session if stable.
                    monitors_ot = _pool.load_config()
                    monitor_ot = next((m for m in monitors_ot if m.get("label") == pool_label), None)
                    if monitor_ot and monitor_ot.get("one_time_active"):
                        ot_start_ts = monitor_ot.get("one_time_start_ts", "")
                        if _wc_check_stability(conn, pool_label, ot_start_ts):
                            _wc_complete_one_time(conn, pool_label, ot_start_ts)
                    # Auto-pause if running without a zone for 5 minutes.
                    # Trigger early by the offline threshold so the device actually
                    # goes offline at the 5-minute mark, not 80s after it.
                    if current_zone is None:
                        monitors = _pool.load_config()
                        monitor = next(
                            (m for m in monitors if m.get("label") == pool_label),
                            None,
                        )
                        offline_threshold = (monitor or {}).get("offline_threshold_s", 80)
                        effective_window = max(0, 300 - offline_threshold)
                        # Require an unzoned reading that's already effective_window seconds old.
                        # This prevents triggering on a device that just came online.
                        # Use Python datetimes to match pool_readings.ts which is stored via datetime.now().
                        import datetime as _dt
                        _now = _dt.datetime.now()
                        _cutoff_start = (_now - _dt.timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
                        _cutoff_end = (_now - _dt.timedelta(seconds=effective_window)).strftime("%Y-%m-%d %H:%M:%S")
                        has_old_unzoned = conn.execute(
                            "SELECT 1 FROM pool_readings WHERE label=? AND zone IS NULL"
                            " AND ts BETWEEN ? AND ? LIMIT 1",
                            (pool_label, _cutoff_start, _cutoff_end),
                        ).fetchone()
                        if has_old_unzoned:
                            _pool.pause_recording(pool_label, reason="auto")

        # Fire sensor_online/offline events immediately from the relay's pool state.
        # The relay detects the pool's presence in every scan, so we don't need to
        # wait for the snapshot_loop's 10-minute timer to catch state transitions.
        _relay_id = relay_cfg.get("id", "")
        if _relay_id:
            from smart_home import pool as _pool_mod
            _relay_pool = next(
                (m for m in _pool_mod.load_config() if m.get("node") == _relay_id),
                None,
            )
            if _relay_pool:
                _evt_label = _relay_pool.get("label", "")
            if _relay_pool and _evt_label:
                _last_pool_evt = conn.execute(
                    "SELECT event_type FROM temperature_events "
                    "WHERE event_type IN ('sensor_offline','sensor_online') "
                    "AND (details=? OR details LIKE ?) ORDER BY ts DESC LIMIT 1",
                    (_evt_label, f"{_evt_label} — %"),
                ).fetchone()
                _now_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                if _pool_reading_stored:
                    # Successful read — fire online if we were offline.
                    if _last_pool_evt and _last_pool_evt[0] == "sensor_offline":
                        _off_row = conn.execute(
                            "SELECT ts FROM temperature_events WHERE event_type='sensor_offline' AND details=? ORDER BY ts DESC LIMIT 1",
                            (_evt_label,),
                        ).fetchone()
                        if _off_row:
                            _off_dt = datetime.datetime.strptime(_off_row[0], "%Y-%m-%d %H:%M:%S")
                            _secs = int((datetime.datetime.now() - _off_dt).total_seconds())
                            _hrs, _rem = divmod(_secs, 3600)
                            _m = _rem // 60
                            _dur = f"{_hrs}h {_m}m" if _hrs else f"{_m}m"
                            _online_details = f"{_evt_label} — offline for {_dur}"
                        else:
                            _online_details = _evt_label
                        conn.execute(
                            "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                            (_now_ts, "sensor_online", None, _online_details),
                        )
                        from smart_home import push as _push
                        _push.send_notification(
                            title="BLE-YC01 Online",
                            body=f"{_evt_label} is back online",
                        )

                elif data.get("ble_yc01_offline") and not data.get("ble_yc01_seen") and not data.get("ble_yc01_skip"):
                    # Device not found in scan — fire offline if we were online.
                    if _last_pool_evt is None or _last_pool_evt[0] == "sensor_online":
                        conn.execute(
                            "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                            (_now_ts, "sensor_offline", None, _evt_label),
                        )
                        from smart_home import push as _push
                        _push.send_notification(
                            title="BLE-YC01 Offline",
                            body=f"{_evt_label} has stopped responding",
                        )

        # Log this relay check-in for `smart-home relay-log`
        import json as _json
        if data.get("ble_yc01_skip"):
            labeled_seen["_pool_skip"] = True
        if data.get("ble_yc01_offline"):
            labeled_seen["_pool_offline"] = True
        if data.get("ble_yc01_seen"):
            labeled_seen["_pool_seen"] = True
        if data.get("ble_yc01_status"):
            labeled_seen["_pool_status"] = data["ble_yc01_status"]
        if data.get("buffered"):
            labeled_seen["_buffered"] = True
        if isinstance(data.get("mem"), dict):   # rev76+: heap headroom for sizing the buffer
            labeled_seen["_mem"] = {**data["mem"], "buf_n": data.get("buffer_size")}
        if data.get("buf_error"):                # rev77+: flash buffer problem
            labeled_seen["_buf_error"] = str(data["buf_error"])
            print(f"[ble-relay] relay={relay_cfg['id']} buffer error: {data['buf_error']}", flush=True)
        cur = conn.execute(
            "INSERT INTO relay_log (ts, relay_id, batch_ts, n_adverts, n_inserted, presence_json, labeled_json, rev) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                relay_cfg["id"],
                raw_batch_ts,
                len(advertisements),
                inserted,
                None,
                _json.dumps(labeled_seen) if labeled_seen else None,
                data.get("rev"),
            ),
        )
        _log_row_id = cur.lastrowid
        conn.execute(
            "DELETE FROM relay_log WHERE n_adverts >= 0 AND ("
            "  (labeled_json NOT LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-10 minutes'))"
            "  OR (labeled_json LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-60 minutes'))"
            ")"
        )

        # Process buffered batches bundled into this POST.
        # Each is already a dict (Flask parsed the nested JSON via serialized() in firmware).
        now_utc = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        _bb = data.get("buffered_batches", [])
        if data.get("buffered_batches") is not None:
            print(f"[ble-relay] relay={relay_cfg['id']} buffered_batches count={len(_bb)} body_len={request.content_length}", flush=True)
        if data.get("buffer_size") is not None and data["buffer_size"] > 0:
            print(f"[ble-relay] relay={relay_cfg['id']} buffer_size={data['buffer_size']}", flush=True)
        for raw_batch in _bb:
            try:
                bd = raw_batch if isinstance(raw_batch, dict) else _json.loads(raw_batch)
            except Exception:
                continue
            _ingest_buffered_batch(conn, relay_cfg["id"], bd, label_map, now_utc)


    response: dict = {
        "ok": True,
        "inserted": inserted,
    }

    # If pair mode was requested for this relay, include it once then clear it.
    pair_label = relay_cfg.get("pair_mode")
    if pair_label:
        response["pair_mode"] = {"label": pair_label}
        relays = _relay.load_relays()
        for r in relays:
            if r.get("token") == token:
                r.pop("pair_mode", None)
                break
        _relay.save_relays(relays)

    # Tell the relay which water chemistry device (if any) it is assigned to handle.
    from smart_home import pool as _pool
    water_chemistry_devices = _pool.load_config()
    assigned = next(
        (m for m in water_chemistry_devices if m.get("node") == relay_cfg["id"]), None
    )
    if assigned and assigned.get("paused"):
        response["ble_yc01"] = {"stop": True}  # explicit stop signal; relay disconnects gracefully
    elif assigned:
        resuming = _pool.consume_cancel_shutoff_request(water_chemistry_devices, assigned.get("label", ""))
        response["ble_yc01"] = {
            "address": assigned["address"],
            "label": assigned.get("label", assigned["address"]),
            "poll_skip_cycles": max(0, assigned.get("poll_interval_s", 60) // 30 - 1),
            **({"cancel_shutoff": True} if resuming else {}),
        }
    else:
        response["ble_yc01"] = None

    # Compute stagger offset so relays share the 30-second period evenly.
    # relay_offset is the seconds into the 30-s window when this relay should fire.
    all_relays = _relay.load_relays()
    n = max(len(all_relays), 1)
    idx = next((i for i, r in enumerate(all_relays) if r.get("token") == token), 0)
    response["relay_offset"] = (idx * 30) // n

    # Log what the server is sending back to the relay.
    import json as _json
    server_cmd = {}
    if response.get("ble_yc01") and response["ble_yc01"].get("stop"):
        stop_reason = (assigned or {}).get("paused_reason", "user")
        server_cmd["ble_yc01"] = f"stop:{stop_reason}"
    elif response.get("ble_yc01") and response["ble_yc01"].get("cancel_shutoff"):
        server_cmd["ble_yc01"] = "cancel_shutoff"
    elif response.get("ble_yc01"):
        server_cmd["ble_yc01"] = "assign:" + response["ble_yc01"].get("label", "")
    if response.get("pair_mode"):
        server_cmd["pair_mode"] = response["pair_mode"].get("label", "")
    if server_cmd:
        with _conn() as conn:
            conn.execute(
                "UPDATE relay_log SET server_cmd=? WHERE id=?",
                (_json.dumps(server_cmd), _log_row_id),
            )

    return jsonify(response)


@app.post("/api/ble-relay/crash")
def ble_relay_crash():
    """Receive a crash report from an ESP32 relay."""
    from smart_home import relay as _relay

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing or invalid Authorization header"}), 401
    token = auth[len("Bearer "):]
    relay_cfg = _relay.find_relay_by_token(token)
    if relay_cfg is None:
        return jsonify({"error": "unknown token"}), 401

    import json as _json

    data = request.get_json(silent=True) or {}
    reason = data.get("reason") or "unknown"
    op = data.get("op")
    uptime_s = data.get("uptime_s")

    crash_info: dict = {"_crash": reason}
    if op:
        crash_info["_op"] = op
    if uptime_s is not None:
        crash_info["_uptime"] = uptime_s

    with _conn() as conn:
        conn.execute(
            "INSERT INTO relay_log "
            "(ts, relay_id, batch_ts, n_adverts, n_inserted, presence_json, labeled_json, rev) "
            "VALUES (strftime('%Y-%m-%d %H:%M:%S','now'), ?, NULL, -1, 0, NULL, ?, NULL)",
            (relay_cfg["id"], _json.dumps(crash_info)),
        )
        conn.execute(
            "DELETE FROM relay_log WHERE n_adverts >= 0 AND ("
            "  (labeled_json NOT LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-10 minutes'))"
            "  OR (labeled_json LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-60 minutes'))"
            ")"
        )

    return jsonify({"ok": True})


@app.get("/api/relay-startup")
def relay_startup():
    """Return the list of tracked BLE devices so the relay can filter its scan output."""
    import json as _json
    from smart_home import relay as _relay
    from smart_home import labels as _labels

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing or invalid Authorization header"}), 401
    token = auth[len("Bearer "):]
    relay_cfg = _relay.find_relay_by_token(token)
    if relay_cfg is None:
        return jsonify({"error": "unknown token"}), 401

    try:
        firmware_rev = int(request.args.get("rev", ""))
    except (ValueError, TypeError):
        firmware_rev = None

    if firmware_rev is not None:
        _relay.set_relay_firmware_rev(relay_cfg["id"], firmware_rev)

    with _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO relay_checkin (relay_id, ts) "
            "VALUES (?, strftime('%Y-%m-%d %H:%M:%S','now'))",
            (relay_cfg["id"],),
        )
        conn.execute(
            "INSERT INTO relay_log (ts, relay_id, n_adverts, n_inserted, labeled_json) "
            "VALUES (strftime('%Y-%m-%d %H:%M:%S','now'), ?, -2, 0, ?)",
            (relay_cfg["id"], _json.dumps({"_startup": True, "_rev": firmware_rev})),
        )

    label_map = _labels.load()
    return jsonify({
        "tracked_macs": list(label_map.keys()),
    })


@app.post("/api/register-push-token")
def register_push_token():
    """Register an iOS device token for push notifications."""
    data = request.get_json(silent=True) or {}
    token = data.get("token", "").strip()
    if not token:
        return jsonify({"error": "token required"}), 400
    from smart_home.push import register_token
    register_token(token)
    return jsonify({"ok": True})


@app.post("/api/router/wifi-watchdog")
def router_wifi_watchdog():
    """Events from wifi-watchdog on the router (router/wifi-watchdog): its
    Wi-Fi hung and it's restarting it ('hang'), or it works again
    ('recovered'). Recorded as events and sent as a push notification.
    Authenticated with a router token from bandwidth_monitors.json."""
    from smart_home import bandwidth as _bandwidth
    from smart_home import push as _push

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or _bandwidth.find_monitor_by_token(auth[len("Bearer "):]) is None:
        return jsonify({"error": "missing or unknown token"}), 401
    data = request.get_json(silent=True) or {}
    event, message = data.get("event"), (data.get("message") or "").strip()
    if event not in ("hang", "recovered", "test") or not message:
        return jsonify({"error": "event must be hang, recovered or test, with a message"}), 400
    try:
        ts = datetime.datetime.fromtimestamp(int(data["ts"]))
    except (KeyError, TypeError, ValueError):
        ts = datetime.datetime.now()
    if event != "test":
        with _conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,NULL,?)",
                (ts.strftime("%Y-%m-%d %H:%M:%S"), "wifi_" + event, message))
            conn.commit()
    title = {"hang": "Wi-Fi hung", "recovered": "Wi-Fi recovered", "test": "Wi-Fi watchdog"}[event]
    sent = _push.send_notification(title=title, body=message)
    return jsonify({"ok": True, "notified": bool(sent)})


@app.get("/api/presence/history")
def presence_history_api():
    """Per-device presence stats (7d / 30d) and recent away periods."""
    import datetime as _datetime
    from smart_home.presence import load_history, load_iphone_devices, load_state
    entries = load_history()
    devices = load_iphone_devices()
    state   = load_state()
    if not devices:
        return jsonify([])
    now = _datetime.datetime.now()
    by_device: dict = {}
    for e in entries:
        by_device.setdefault(e["ble_name"], []).append(e)

    def _periods(dev_entries, window_start):
        pre    = [e for e in dev_entries if e["ts"] <  window_start.isoformat()]
        in_win = [e for e in dev_entries if e["ts"] >= window_start.isoformat()]
        initial = pre[-1]["status"] if pre else "unknown"
        trans = [(window_start, initial)]
        for e in in_win:
            trans.append((_datetime.datetime.fromisoformat(e["ts"]), e["status"]))
        trans.append((now, None))
        out = []
        for i in range(len(trans) - 1):
            s, status = trans[i]
            e2 = trans[i + 1][0]
            if status and status != "unknown":
                out.append((s, e2, status))
        return out

    result = []
    for name in sorted(devices.keys()):
        s = state.get(name, {})
        info = devices[name]
        dev_entries = sorted(by_device.get(name, []), key=lambda e: e["ts"])
        windows = {}
        for days in (7, 30):
            periods = _periods(dev_entries, now - _datetime.timedelta(days=days))
            home_secs = sum((e - s).total_seconds() for s, e, st in periods if st == "home")
            away_secs = sum((e - s).total_seconds() for s, e, st in periods if st == "away")
            total = home_secs + away_secs
            windows[str(days)] = {
                "away_count": sum(1 for _, _, st in periods if st == "away"),
                "home_secs":  round(home_secs),
                "away_secs":  round(away_secs),
                "home_pct":   round(100 * home_secs / total) if total else None,
                "away_pct":   round(100 * away_secs / total) if total else None,
            }
        away_list = [
            {
                "start": s.isoformat(timespec="seconds"),
                "end":   e.isoformat(timespec="seconds"),
                "duration_secs": round((e - s).total_seconds()),
            }
            for s, e, st in _periods(dev_entries, now - _datetime.timedelta(days=90))
            if st == "away" and (e - s).total_seconds() >= 600
        ]
        result.append({
            "name":          name,
            "ble_name":      name,
            "model_name":    info.get("model_name", ""),
            "status":        s.get("status", "unknown"),
            "last_seen":     s.get("last_seen"),
            "ble_last_seen": s.get("ble_last_seen"),
            "net_last_seen": s.get("net_last_seen"),
            "windows":       windows,
            "recent_away":   list(reversed(away_list))[:25],
        })
    return jsonify(result)


@app.delete("/api/presence/history")
def presence_delete_away():
    from smart_home.presence import delete_away_period
    body = request.get_json(silent=True) or {}
    ble_name = body.get("ble_name")
    start    = body.get("start")
    end      = body.get("end")
    if not (ble_name and start and end):
        return ("Missing ble_name, start, or end", 400)
    removed = delete_away_period(ble_name, start, end)
    return jsonify({"removed": removed})


@app.post("/api/register-presence-device")
def register_presence_device():
    """Register an iPhone as a presence device (name, local_ip, bluetooth_name)."""
    from smart_home import presence as _presence
    data = request.get_json(silent=True) or {}
    name = data.get("name", "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    devices = _presence.load_iphone_devices()
    devices[name] = {
        "local_ip": data.get("local_ip", "").strip(),
        "bluetooth_name": data.get("bluetooth_name", "").strip(),
        "model_name": data.get("model_name", "").strip(),
    }
    _presence.save_iphone_devices(devices)
    return jsonify({"ok": True})


@app.get("/api/presence")
def presence():
    """Current presence status for all registered iPhone devices."""
    from smart_home.presence import load_iphone_devices, load_state
    devices = load_iphone_devices()
    state = load_state()
    result = []
    for name, info in devices.items():
        s = state.get(name, {})
        result.append({
            "name": name,
            "model_name": info.get("model_name", ""),
            "status": s.get("status", "unknown"),
            "last_seen": s.get("last_seen"),
        })
    return jsonify(sorted(result, key=lambda x: x["name"]))


@app.get("/api/history")
def history():
    """Historical readings. Query params:
      label          - filter by sensor label (optional)
      start          - ISO datetime lower bound (optional)
      end            - ISO datetime upper bound (optional)
      limit          - max rows returned (optional, no default limit)
      bucket_minutes - group readings into N-minute buckets (optional)
    """
    label = request.args.get("label")
    start = _arg_ts("start")
    end   = _arg_ts("end")
    limit_raw = request.args.get("limit")
    try:
        limit = int(limit_raw) if limit_raw is not None else None
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400
    try:
        bucket = max(1, int(request.args.get("bucket_minutes", 1)))
    except ValueError:
        return jsonify({"error": "bucket_minutes must be an integer"}), 400

    where, params = [], []
    if label:
        where.append("label = ?")
        params.append(label)
    if start:
        where.append("ts >= ?")
        params.append(start)
    if end:
        where.append("ts <= ?")
        params.append(end)

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    # Readings only (pool_readings has no derived rows or probes); a label asked
    # for by name is always returned.
    rwhere_sql = where_sql if label else " WHERE " + " AND ".join(where + [_sensor_filter()])
    limit_sql = f" LIMIT {limit}" if limit is not None else ""

    if bucket > 1:
        bucket_secs = bucket * 60
        sql = f"""
            SELECT
                strftime('%Y-%m-%d %H:%M:%S', CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs} * {bucket_secs}, 'unixepoch') AS ts,
                label,
                ROUND(AVG(temp_f), 2)   AS temp_f,
                ROUND(AVG(humidity), 2) AS humidity,
                ROUND(AVG(rssi), 0)     AS rssi,
                ROUND(AVG(battery), 0)  AS battery
            FROM readings{rwhere_sql}
            GROUP BY CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs}, label
            UNION ALL
            SELECT
                strftime('%Y-%m-%d %H:%M:%S', CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs} * {bucket_secs}, 'unixepoch') AS ts,
                label,
                ROUND(AVG(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END), 2) AS temp_f,
                NULL AS humidity,
                ROUND(AVG(rssi), 0)    AS rssi,
                ROUND(AVG(battery), 0) AS battery
            FROM pool_readings{where_sql}
            GROUP BY CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs}, label
            ORDER BY ts ASC{limit_sql}
        """
    else:
        sql = f"""
            SELECT ts, label, temp_f, humidity, rssi, battery FROM readings{rwhere_sql}
            UNION ALL
            SELECT ts, label, ROUND(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END, 2) AS temp_f, NULL AS humidity, rssi, battery FROM pool_readings{where_sql}
            ORDER BY ts ASC{limit_sql}
        """

    # params appears twice in the SQL (once per UNION branch)
    query_params = params * 2
    with _conn() as conn:
        rows = conn.execute(sql, query_params).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/history/month")
def history_month():
    """All temperature readings for a given calendar month across all years.
    Returns rows with ts normalized to year 2000 so all years overlay on the same axis.
    Query params: month (1-12), bucket_minutes (default 60).
    """
    import datetime as _dt
    month = max(1, min(12, request.args.get("month", 1, type=int)))
    bucket_minutes = max(1, request.args.get("bucket_minutes", 60, type=int))
    bucket_secs = bucket_minutes * 60
    month_str = f"{month:02d}"
    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                label,
                ROUND(AVG(temp_f), 1) AS temp_f
            FROM readings
            WHERE strftime('%m', ts) = ?
              AND temp_f IS NOT NULL AND label IS NOT NULL
              AND {_sensor_filter()}
            GROUP BY bucket, label, year
            ORDER BY bucket ASC
        """, (bucket_secs, bucket_secs, month_str)).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({"year": d["year"], "ts": ts, "label": d["label"], "temp_f": d["temp_f"]})
    return jsonify(result)


@app.get("/api/history/years")
def history_years():
    """Return distinct years present in the readings table."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT strftime('%Y', ts) AS year FROM readings WHERE temp_f IS NOT NULL ORDER BY year DESC"
        ).fetchall()
    return jsonify([r["year"] for r in rows])


@app.get("/api/history/day")
def history_day():
    """All temperature readings for a specific calendar date (YYYY-MM-DD).
    Query params: year, month (1-12), day (1-31), bucket_minutes (default 5).
    """
    year  = request.args.get("year", type=int)
    month = request.args.get("month", type=int)
    day   = request.args.get("day", type=int)
    if not (year and month and day):
        return jsonify([])
    bucket_minutes = max(1, request.args.get("bucket_minutes", 5, type=int))
    bucket_secs = bucket_minutes * 60
    date_str = f"{year:04d}-{month:02d}-{day:02d}"
    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT
                CAST(strftime('%s', ts) AS INTEGER) / ? * ? AS bucket,
                label,
                ROUND(AVG(temp_f), 1) AS temp_f
            FROM readings
            WHERE DATE(ts) = ?
              AND temp_f IS NOT NULL AND label IS NOT NULL
              AND {_sensor_filter()}
            GROUP BY bucket, label
            ORDER BY bucket ASC
        """, (bucket_secs, bucket_secs, date_str)).fetchall()
    import datetime as _dt
    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({"ts": ts, "label": d["label"], "temp_f": d["temp_f"]})
    return jsonify(result)


@app.get("/api/history/typical-day")
def history_typical_day():
    """Average all readings into a single representative day.
    Groups readings by time-of-day bucket, averaging across all days in the selected range.
    Query params:
      range_type: 'all', 'days', 'month'
      days: 7 or 30 (when range_type=days)
      month: 1-12 (when range_type=month)
      bucket_minutes: default 10
      start: only readings from this time on (optional)
      sensors: 'all' to include the outside-shade-east/west probes (optional)
    """
    import datetime as _dt
    range_type = request.args.get("range_type", "all")
    bucket_minutes = max(1, request.args.get("bucket_minutes", 10, type=int))
    bucket_secs = bucket_minutes * 60

    where_parts = ["temp_f IS NOT NULL", "label IS NOT NULL", _sensor_filter()]
    params = [bucket_secs, bucket_secs]

    if range_type == "days":
        days = max(2, request.args.get("days", 7, type=int))
        where_parts.append(f"ts >= DATE('now', '-{days} days')")
    elif range_type == "month":
        month = max(1, min(12, request.args.get("month", 1, type=int)))
        where_parts.append("strftime('%m', ts) = ?")
        params.append(f"{month:02d}")
    start = _arg_ts("start")
    if start:
        where_parts.append("ts >= ?")
        params.append(start)

    where_sql = " AND ".join(where_parts)

    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT
                (CAST(strftime('%H', ts) AS INTEGER) * 3600 +
                 CAST(strftime('%M', ts) AS INTEGER) * 60) / ? * ? AS time_bucket,
                label,
                ROUND(AVG(temp_f), 2) AS temp_f
            FROM readings
            WHERE {where_sql}
            GROUP BY time_bucket, label
            ORDER BY time_bucket ASC
        """, params).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        ts = (_dt.datetime(2000, 1, 1) + _dt.timedelta(seconds=d["time_bucket"])).strftime("%Y-%m-%d %H:%M:%S")
        result.append({"ts": ts, "label": d["label"], "temp_f": d["temp_f"]})
    return jsonify(result)


@app.get("/api/history/year")
def history_year():
    """All temperature readings across the full year, normalized to year 2000 for overlay.
    Returns rows grouped by calendar year, each with ts normalized to 2000-MM-DDTHH:MM:SS.
    Query param: bucket_minutes (default 360).
    """
    import datetime as _dt
    bucket_minutes = max(1, request.args.get("bucket_minutes", 360, type=int))
    bucket_secs = bucket_minutes * 60
    with _conn() as conn:
        rows = conn.execute("""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                label,
                ROUND(AVG(temp_f), 1) AS temp_f
            FROM readings
            WHERE temp_f IS NOT NULL AND label IS NOT NULL
              AND label NOT LIKE 'outside-shade-%'
            GROUP BY bucket, label, year
            ORDER BY bucket ASC
        """, (bucket_secs, bucket_secs)).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({"year": d["year"], "ts": ts, "label": d["label"], "temp_f": d["temp_f"]})
    return jsonify(result)


@app.get("/api/trends")
def trends():
    """Daily min/max/avg temperature per label for the past year."""
    with _conn() as conn:
        rows = conn.execute("""
            SELECT
                DATE(ts) AS date,
                label,
                ROUND(MIN(temp_f), 1) AS min_f,
                ROUND(MAX(temp_f), 1) AS max_f,
                ROUND(AVG(temp_f), 1) AS avg_f
            FROM readings
            WHERE ts >= DATE('now', '-1 year')
              AND label IS NOT NULL AND label NOT LIKE 'outside-shade-%'
            GROUP BY DATE(ts), label
            ORDER BY date ASC
        """).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/plug_history")
def plug_history():
    """Historical plug readings. Query params:
      label          - filter by plug label (optional)
      start          - ISO datetime lower bound (optional)
      end            - ISO datetime upper bound (optional)
      limit          - max rows returned (optional, no default limit)
      bucket_minutes - group readings into N-minute buckets (optional)
    """
    label = request.args.get("label")
    start = _arg_ts("start")
    end   = _arg_ts("end")
    limit_raw = request.args.get("limit")
    try:
        limit = int(limit_raw) if limit_raw is not None else None
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400
    try:
        bucket = max(1, int(request.args.get("bucket_minutes", 1)))
    except ValueError:
        return jsonify({"error": "bucket_minutes must be an integer"}), 400

    where, params = ["label IS NOT NULL"], []
    if label:
        where.append("label = ?")
        params.append(label)
    if start:
        where.append("ts >= ?")
        params.append(start)
    if end:
        where.append("ts <= ?")
        params.append(end)

    where_sql = " WHERE " + " AND ".join(where)
    limit_sql = f" LIMIT {limit}" if limit is not None else ""

    if bucket > 1:
        bucket_secs = bucket * 60
        sql = f"""
            SELECT
                strftime('%Y-%m-%d %H:%M:%S', CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs} * {bucket_secs}, 'unixepoch') AS ts,
                label,
                ROUND(AVG(COALESCE(watts_calc, watts)), 2) AS watts,
                ROUND(AVG(amps), 3)         AS amps,
                ROUND(AVG(volts), 1)        AS volts,
                ROUND(AVG(power_factor), 0) AS power_factor
            FROM plug_readings{where_sql}
            GROUP BY CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs}, label
            ORDER BY ts ASC{limit_sql}
        """
    else:
        sql = f"SELECT ts, label, COALESCE(watts_calc, watts) AS watts, amps, volts, power_factor FROM plug_readings{where_sql} ORDER BY ts ASC{limit_sql}"
    with _conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/plug_history/month")
def plug_history_month():
    """Plug readings for a calendar month across all years, ts normalized to year 2000.
    Query params: month (1-12), bucket_minutes (default 60).
    """
    import datetime as _dt
    month = max(1, min(12, request.args.get("month", 1, type=int)))
    bucket_minutes = max(1, request.args.get("bucket_minutes", 60, type=int))
    bucket_secs = bucket_minutes * 60
    month_str = f"{month:02d}"
    with _conn() as conn:
        rows = conn.execute("""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                label,
                ROUND(AVG(COALESCE(watts_calc, watts)), 2) AS watts
            FROM plug_readings
            WHERE strftime('%m', ts) = ?
              AND (watts_calc IS NOT NULL OR watts IS NOT NULL) AND label IS NOT NULL
            GROUP BY bucket, label, year
            ORDER BY bucket ASC
        """, (bucket_secs, bucket_secs, month_str)).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({"year": d["year"], "ts": ts, "label": d["label"], "watts": d["watts"]})
    return jsonify(result)


@app.get("/api/plug_history/year")
def plug_history_year():
    """All plug readings normalized to year 2000 for year-over-year overlay.
    Query params: bucket_minutes (default 360).
    """
    import datetime as _dt
    bucket_minutes = max(1, request.args.get("bucket_minutes", 360, type=int))
    bucket_secs = bucket_minutes * 60
    with _conn() as conn:
        rows = conn.execute("""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                label,
                ROUND(AVG(COALESCE(watts_calc, watts)), 2) AS watts
            FROM plug_readings
            WHERE (watts_calc IS NOT NULL OR watts IS NOT NULL) AND label IS NOT NULL
            GROUP BY bucket, label, year
            ORDER BY bucket ASC
        """, (bucket_secs, bucket_secs)).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({"year": d["year"], "ts": ts, "label": d["label"], "watts": d["watts"]})
    return jsonify(result)


@app.get("/api/plug_daily")
def plug_daily():
    """Daily energy totals from the device's own accumulator.
    Returns the MAX(today_kwh) per calendar day per label — the end-of-day
    device reading, which is more accurate than integrating sampled watts.
    Query params: start, end (ISO date), label.
    """
    label = request.args.get("label")
    start = _arg_ts("start")
    end   = _arg_ts("end")

    where, params = ["today_kwh IS NOT NULL", "label IS NOT NULL"], []
    if label:
        where.append("label = ?")
        params.append(label)
    if start:
        where.append("ts >= ?")
        params.append(start)
    if end:
        where.append("ts <= ?")
        params.append(end)

    where_sql = " WHERE " + " AND ".join(where)
    sql = f"""
        SELECT DATE(ts) AS date, label, ROUND(MAX(today_kwh), 3) AS kwh
        FROM plug_readings{where_sql}
        GROUP BY DATE(ts), label
        ORDER BY date ASC
    """
    with _conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/plug_cumulative_on")
def plug_cumulative_on():
    """Daily on-time in hours per plug, computed from watt readings vs per-device threshold.
    Query params: start, end (ISO datetime), label.
    """
    from smart_home import smart_plug as _sp
    thresholds = _sp.load_thresholds()

    label = request.args.get("label")
    start = _arg_ts("start")
    end   = _arg_ts("end")

    where, params = ["label IS NOT NULL"], []
    if label:
        where.append("label = ?")
        params.append(label)
    if start:
        where.append("ts >= ?")
        params.append(start)
    if end:
        where.append("ts <= ?")
        params.append(end)
    where_sql = " WHERE " + " AND ".join(where)

    with _conn() as conn:
        rows = conn.execute(
            f"SELECT strftime('%Y-%m-%d', ts) AS date, label, COALESCE(watts_calc, watts) AS w "
            f"FROM plug_readings{where_sql} ORDER BY ts",
            params,
        ).fetchall()

    POLL_INTERVAL_SECS = 30
    totals: dict = {}
    for row in rows:
        d, lbl, w = row["date"], row["label"], row["w"]
        if w is not None and w > thresholds.get(lbl, 0):
            key = (d, lbl)
            totals[key] = totals.get(key, 0) + POLL_INTERVAL_SECS / 3600

    result = [
        {"date": k[0], "label": k[1], "on_hours": round(v, 3)}
        for k, v in sorted(totals.items())
    ]
    return jsonify(result)


@app.get("/api/plug_on_off_stats")
def plug_on_off_stats():
    """Per-device on/off stats for an interval.
    Query params: start, end (ISO datetime), month (1-12), label.
    Returns per-device: on_hours, off_hours, avg_watts_on, avg_watts_off.
    """
    from smart_home import smart_plug as _sp
    thresholds = _sp.load_thresholds()

    label = request.args.get("label")
    start = _arg_ts("start")
    end   = _arg_ts("end")
    month = request.args.get("month", type=int)

    where, params = ["label IS NOT NULL", "(watts_calc IS NOT NULL OR watts IS NOT NULL)"], []
    if label:
        where.append("label = ?")
        params.append(label)
    if month:
        where.append("strftime('%m', ts) = ?")
        params.append(f"{month:02d}")
    if start:
        where.append("ts >= ?")
        params.append(start)
    if end:
        where.append("ts <= ?")
        params.append(end)
    where_sql = " WHERE " + " AND ".join(where)

    POLL_INTERVAL_SECS = 30
    with _conn() as conn:
        rows = conn.execute(
            f"SELECT label, COALESCE(watts_calc, watts) AS w FROM plug_readings{where_sql}",
            params,
        ).fetchall()

    stats: dict = {}
    for row in rows:
        lbl, w = row["label"], row["w"]
        if lbl not in stats:
            stats[lbl] = {"on_count": 0, "off_count": 0, "on_watts_sum": 0.0, "off_watts_sum": 0.0}
        if w > thresholds.get(lbl, 0):
            stats[lbl]["on_count"] += 1
            stats[lbl]["on_watts_sum"] += w
        else:
            stats[lbl]["off_count"] += 1
            stats[lbl]["off_watts_sum"] += w

    result = []
    for lbl, s in sorted(stats.items()):
        on_h  = s["on_count"]  * POLL_INTERVAL_SECS / 3600
        off_h = s["off_count"] * POLL_INTERVAL_SECS / 3600
        result.append({
            "label":         lbl,
            "on_hours":      round(on_h,  3),
            "off_hours":     round(off_h, 3),
            "avg_watts_on":  round(s["on_watts_sum"]  / s["on_count"],  2) if s["on_count"]  else None,
            "avg_watts_off": round(s["off_watts_sum"] / s["off_count"], 2) if s["off_count"] else None,
        })
    return jsonify(result)


@app.get("/presence")
def presence_page():
    return Response("""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Presence &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .device { background: #fff; border-radius: 12px; padding: 1.4rem 1.5rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .device-header { display: flex; align-items: center; gap: .8rem; margin-bottom: 1.2rem; }
    .dot { width: 14px; height: 14px; border-radius: 50%; flex-shrink: 0; }
    .dot.home { background: #2a9d6e; } .dot.away { background: #c0392b; } .dot.unknown { background: #aabbc8; }
    .device-name  { font-size: 1.1rem; font-weight: 700; }
    .device-model { font-size: .8rem; color: #4a6080; margin-top: .1rem; font-weight: 500; }
    .device-sub   { font-size: .78rem; color: #7a90a8; margin-top: .1rem; }
    .stats { display: flex; gap: 1rem; flex-wrap: wrap; margin-bottom: 1.2rem; }
    .stat-box { background: #f0f4f8; border-radius: 8px; padding: .7rem 1rem; min-width: 130px; }
    .stat-box .sb-label { font-size: .7rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; }
    .stat-box .sb-val   { font-size: 1.3rem; font-weight: 700; margin-top: .2rem; color: #1a2535; }
    .stat-box .sb-sub   { font-size: .75rem; color: #7a90a8; margin-top: .1rem; }
    .away-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: .6rem; }
    .away-list { display: flex; flex-direction: column; gap: .4rem; }
    .away-row { display: flex; justify-content: space-between; align-items: center; font-size: .85rem; padding: .4rem .6rem; border-radius: 6px; background: #f8f9fb; gap: 1rem; }
    .away-row .ar-time { color: #4a6080; flex: 1; }
    .away-row .ar-dur  { color: #7a90a8; font-size: .78rem; white-space: nowrap; }
    .away-row .ar-del  { background: none; border: none; cursor: pointer; color: #c0392b; font-size: 1rem; line-height: 1; padding: 0 .2rem; opacity: .5; transition: opacity .15s; flex-shrink: 0; }
    .away-row .ar-del:hover { opacity: 1; }
    .empty { color: #7a90a8; font-size: .9rem; }
    .win-tabs { display: flex; gap: .4rem; margin-bottom: .9rem; }
    .win-tab { background: #f0f4f8; color: #4a6080; border: none; border-radius: 6px; padding: .3rem .9rem; cursor: pointer; font-size: .8rem; font-weight: 600; transition: all .15s; }
    .win-tab.active { background: #2e7dd4; color: #fff; }
    .signal-badges { display: flex; gap: .6rem; flex-wrap: wrap; margin-bottom: 1.2rem; }
    .signal-badge { display: inline-flex; align-items: center; gap: .35rem; font-size: .75rem; font-weight: 600; padding: .25rem .65rem; border-radius: 20px; }
    .signal-badge .sig-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
    .signal-badge.sig-home { background: #e8f5ef; color: #1e7a50; }
    .signal-badge.sig-home .sig-dot { background: #2a9d6e; }
    .signal-badge.sig-away { background: #fdecea; color: #a93226; }
    .signal-badge.sig-away .sig-dot { background: #c0392b; }
    .signal-badge.sig-unknown { background: #f0f4f8; color: #7a90a8; }
    .signal-badge.sig-unknown .sig-dot { background: #aabbc8; }
  </style>
</head>
<body>
  <h1>Presence</h1>
  <div id="content"><p class="empty">Loading&hellip;</p></div>

<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
function fmtDur(s) {
  s = Math.round(s);
  if (s < 60)    return `${s}s`;
  if (s < 3600)  return `${Math.floor(s/60)}m`;
  const d = Math.floor(s/86400), h = Math.floor((s%86400)/3600), m = Math.floor((s%3600)/60);
  if (d)  return h ? `${d}d ${h}h` : `${d}d`;
  return m ? `${h}h ${m}m` : `${h}h`;
}
function fmtDt(iso) {
  return new Date(iso).toLocaleString(undefined, {month:'short',day:'numeric',hour:'numeric',minute:'2-digit'});
}
function timeSince(iso) {
  const s = Math.floor((Date.now() - new Date(iso)) / 1000);
  if (s < 60)    return `${s}s ago`;
  if (s < 3600)  return `${Math.floor(s/60)}m ago`;
  if (s < 86400) return `${Math.floor(s/3600)}h ${Math.floor((s%3600)/60)}m ago`;
  return `${Math.floor(s/86400)}d ago`;
}

function signalBadgesHtml(d) {
  const BLE_TIMEOUT = 15, NET_TIMEOUT = 30;
  function badge(label, lastSeenIso, timeout) {
    if (!lastSeenIso) {
      return `<span class="signal-badge sig-unknown"><span class="sig-dot"></span>${label}: Unavailable</span>`;
    }
    const age = (Date.now() - new Date(lastSeenIso)) / 1000;
    const present = age < timeout;
    const cls = present ? "sig-home" : "sig-away";
    const state = present ? "Home" : "Away";
    return `<span class="signal-badge ${cls}"><span class="sig-dot"></span>${label}: ${state} &middot; ${timeSince(lastSeenIso)}</span>`;
  }
  return `<div class="signal-badges">
    ${badge("Bluetooth", d.ble_last_seen, BLE_TIMEOUT)}
    ${badge("Network", d.net_last_seen, NET_TIMEOUT)}
  </div>`;
}

function renderDevice(d) {
  const sub = d.last_seen ? `Last seen ${timeSince(d.last_seen)}` : "Never seen";
  const tabs = [7, 30].map(n => `<button class="win-tab${n===7?' active':''}" onclick="switchWin(this,'${d.name}',${n})">${n}d</button>`).join("");

  function statsHtml(w) {
    if (!w || w.total_secs === 0) return '<p class="empty" style="margin:.5rem 0">No data for this window.</p>';
    return `<div class="stats">
      <div class="stat-box"><div class="sb-label">Away events</div><div class="sb-val">${w.away_count}</div></div>
      <div class="stat-box"><div class="sb-label">Time home</div><div class="sb-val">${fmtDur(w.home_secs)}</div><div class="sb-sub">${w.home_pct ?? '?'}%</div></div>
      <div class="stat-box"><div class="sb-label">Time away</div><div class="sb-val">${fmtDur(w.away_secs)}</div><div class="sb-sub">${w.away_pct ?? '?'}%</div></div>
    </div>`;
  }

  const awayHtml = d.recent_away.length === 0
    ? '<p class="empty">No away periods recorded.</p>'
    : '<div class="away-list">' + d.recent_away.map(a =>
        `<div class="away-row" data-start="${a.start}" data-end="${a.end}" data-ble="${d.ble_name}">
          <span class="ar-time">${fmtDt(a.start)} &rarr; ${fmtDt(a.end)}</span>
          <span class="ar-dur">${fmtDur(a.duration_secs)}</span>
          <button class="ar-del" title="Delete this away event" onclick="deleteAway(this)">&#x2715;</button>
        </div>`).join("") + "</div>";

  return `<div class="device" data-name="${d.name}" data-windows='${JSON.stringify(d.windows)}'>
    <div class="device-header">
      <div class="dot ${d.status}"></div>
      <div>
        <div class="device-name">${d.name}</div>
        ${d.model_name ? `<div class="device-model">${d.model_name}</div>` : ''}
        <div class="device-sub">${d.status} &middot; ${sub}</div>
      </div>
    </div>
    ${signalBadgesHtml(d)}
    <div class="win-tabs">${tabs}</div>
    <div class="win-stats">${statsHtml(d.windows["7"])}</div>
    <div class="away-title">Recent away periods (last 90 days)</div>
    ${awayHtml}
  </div>`;
}

function switchWin(btn, name, days) {
  const card = [...document.querySelectorAll(".device")].find(el => el.dataset.name === name);
  card.querySelectorAll(".win-tab").forEach(b => b.classList.toggle("active", b === btn));
  const w = JSON.parse(card.dataset.windows)[String(days)];
  function fmtDur(s) {
    s = Math.round(s);
    if (s < 60) return `${s}s`; if (s < 3600) return `${Math.floor(s/60)}m`;
    const d = Math.floor(s/86400), h = Math.floor((s%86400)/3600), m = Math.floor((s%3600)/60);
    if (d) return h ? `${d}d ${h}h` : `${d}d`; return m ? `${h}h ${m}m` : `${h}h`;
  }
  card.querySelector(".win-stats").innerHTML = (!w || w.total_secs === 0)
    ? '<p class="empty" style="margin:.5rem 0">No data for this window.</p>'
    : `<div class="stats">
        <div class="stat-box"><div class="sb-label">Away events</div><div class="sb-val">${w.away_count}</div></div>
        <div class="stat-box"><div class="sb-label">Time home</div><div class="sb-val">${fmtDur(w.home_secs)}</div><div class="sb-sub">${w.home_pct ?? '?'}%</div></div>
        <div class="stat-box"><div class="sb-label">Time away</div><div class="sb-val">${fmtDur(w.away_secs)}</div><div class="sb-sub">${w.away_pct ?? '?'}%</div></div>
      </div>`;
}

async function deleteAway(btn) {
  const row = btn.closest(".away-row");
  const { start, end, ble } = row.dataset;
  btn.disabled = true;
  btn.textContent = "…";
  const r = await fetch("/api/presence/history", {
    method: "DELETE",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ble_name: ble, start, end}),
  });
  if (r.ok) {
    row.style.transition = "opacity .2s";
    row.style.opacity = "0";
    setTimeout(() => row.remove(), 200);
  } else {
    btn.disabled = false;
    btn.textContent = "\u2715";
    alert("Delete failed: " + await r.text());
  }
}

async function load() {
  const data = await fetchJSON("/api/presence/history");
  const el = document.getElementById("content");
  if (!data.length) { el.innerHTML = '<p class="empty">No presence devices registered.</p>'; return; }
  el.innerHTML = data.map(renderDevice).join("");
}
load();
</script>
</body>
</html>""", mimetype="text/html")


@app.get("/api/minmax-tod")
def minmax_tod():
    """For each day and label, the time-of-day (decimal hour) when the daily
    min and max temperature occurred."""
    with _conn() as conn:
        rows = conn.execute("""
            SELECT
                DATE(ts) AS date,
                label,
                ROUND(CAST(strftime('%H', MIN(CASE WHEN temp_f = day_min THEN ts END)) AS REAL)
                    + CAST(strftime('%M', MIN(CASE WHEN temp_f = day_min THEN ts END)) AS REAL) / 60.0, 2) AS min_hour,
                ROUND(CAST(strftime('%H', MIN(CASE WHEN temp_f = day_max THEN ts END)) AS REAL)
                    + CAST(strftime('%M', MIN(CASE WHEN temp_f = day_max THEN ts END)) AS REAL) / 60.0, 2) AS max_hour
            FROM (
                SELECT ts, label, temp_f,
                    MIN(temp_f) OVER (PARTITION BY DATE(ts), label) AS day_min,
                    MAX(temp_f) OVER (PARTITION BY DATE(ts), label) AS day_max
                FROM readings
                WHERE temp_f IS NOT NULL AND label IS NOT NULL
                  AND label NOT LIKE 'outside-shade-%'
                  AND ts >= DATE('now', '-1 year')
            )
            GROUP BY DATE(ts), label
            ORDER BY date ASC
        """).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/trends")
def trends_page():
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Trends — Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .toolbar { margin-bottom: 1.5rem; }
    .toggle-btn {
      background: #fff; color: #4a6080; border: 1px solid #d0dce8;
      border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem;
      font-weight: 500; transition: all .15s;
    }
    .toggle-btn:hover { background: #f0f4f8; border-color: #aabbc8; }
    .toggle-btn.active { background: #9b4dca; color: #fff; border-color: #9b4dca; }
    .chart-wrap {
      background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem;
      margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05);
    }
    .chart-wrap h2 { font-size: 1rem; font-weight: 700; color: #1a2535; margin-bottom: 1rem; }
    .empty { color: #7a90a8; font-size: .9rem; padding: .5rem 0; }
  </style>
</head>
<body>
  <h1>Temperature Trends</h1>
  <div class="toolbar">
    <button class="toggle-btn" id="maBtn" onclick="toggleMA()">5-day moving average</button>
  </div>
  <div id="charts"></div>

  <h1 style="margin-top:2rem;margin-bottom:1rem">Daily Min/Max Hour</h1>
  <p style="font-size:.85rem;color:#7a90a8;margin-bottom:1.5rem">Time of day when the daily minimum and maximum temperature was recorded.</p>
  <div id="tod-charts"></div>

<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = {
  max: "#e07820",
  avg: "#2e7dd4",
  min: "#2a9d6e",
  ma:  "#9b4dca",
};

const toDate = s => new Date(s + "T12:00:00");

let showMA = false;
const charts = [];     // {chart, rows} for each sensor (min/max/avg)
const todCharts = [];  // {chart, rows} for each sensor (time-of-day)

function movingAvg(rows, field, window) {
  return rows.map((r, i) => {
    const slice = rows.slice(Math.max(0, i - window + 1), i + 1);
    const avg = slice.reduce((s, d) => s + d[field], 0) / slice.length;
    return { x: toDate(r.date), y: Math.round(avg * 10) / 10 };
  });
}

function buildDatasets(rows, ma) {
  if (ma) {
    return [
      { label: "Max (5d avg)", data: movingAvg(rows, "max_f", 5), borderColor: COLORS.max, backgroundColor: "transparent", borderWidth: 2, borderDash: [5, 3], pointRadius: 0, tension: 0 },
      { label: "Avg (5d avg)", data: movingAvg(rows, "avg_f", 5), borderColor: COLORS.avg, backgroundColor: "transparent", borderWidth: 2, borderDash: [5, 3], pointRadius: 0, tension: 0 },
      { label: "Min (5d avg)", data: movingAvg(rows, "min_f", 5), borderColor: COLORS.min, backgroundColor: "transparent", borderWidth: 2, borderDash: [5, 3], pointRadius: 0, tension: 0 },
    ];
  }
  return [
    { label: "Max", data: rows.map(r => ({ x: toDate(r.date), y: r.max_f })), borderColor: COLORS.max, backgroundColor: "transparent", borderWidth: 1.5, pointRadius: 0, tension: 0 },
    { label: "Avg", data: rows.map(r => ({ x: toDate(r.date), y: r.avg_f })), borderColor: COLORS.avg, backgroundColor: "transparent", borderWidth: 1.5, pointRadius: 0, tension: 0 },
    { label: "Min", data: rows.map(r => ({ x: toDate(r.date), y: r.min_f })), borderColor: COLORS.min, backgroundColor: "transparent", borderWidth: 1.5, pointRadius: 0, tension: 0 },
  ];
}

function buildTODDatasets(rows, ma) {
  if (ma) {
    return [
      { label: "Time of daily max (5d avg)", data: movingAvg(rows, "max_hour", 5), borderColor: "#e07820", backgroundColor: "transparent", borderWidth: 2, borderDash: [5, 3], pointRadius: 0, tension: 0 },
      { label: "Time of daily min (5d avg)", data: movingAvg(rows, "min_hour", 5), borderColor: "#2e7dd4", backgroundColor: "transparent", borderWidth: 2, borderDash: [5, 3], pointRadius: 0, tension: 0 },
    ];
  }
  return [
    { label: "Time of daily max", data: rows.map(r => ({ x: toDate(r.date), y: r.max_hour })), borderColor: "#e07820", backgroundColor: "transparent", borderWidth: 1.5, pointRadius: 0, tension: 0 },
    { label: "Time of daily min", data: rows.map(r => ({ x: toDate(r.date), y: r.min_hour })), borderColor: "#2e7dd4", backgroundColor: "transparent", borderWidth: 1.5, pointRadius: 0, tension: 0 },
  ];
}

function toggleMA() {
  showMA = !showMA;
  document.getElementById("maBtn").classList.toggle("active", showMA);
  for (const { chart, rows } of charts) {
    chart.data.datasets = buildDatasets(rows, showMA);
    chart.update();
  }
  for (const { chart, rows } of todCharts) {
    chart.data.datasets = buildTODDatasets(rows, showMA);
    chart.update();
  }
}

function makeChart(ctx, label) {
  return new Chart(ctx, {
    type: "line",
    data: { datasets: [] },
    options: {
      animation: false,
      parsing: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { labels: { color: "#4a6080" } },
        title: { display: false }
      },
      scales: {
        x: {
          type: "time",
          time: { unit: "month", tooltipFormat: "MMM d, yyyy" },
          ticks: { color: "#7a90a8", maxTicksLimit: 12 },
          grid:  { color: "#e8eef4" }
        },
        y: {
          ticks: { color: "#7a90a8", callback: v => (+v).toFixed(1) + "°F" },
          grid:  { color: "#e8eef4" }
        }
      }
    }
  });
}

async function load() {
  const data = await fetchJSON("/api/trends");
  const container = document.getElementById("charts");

  // group by label
  const byLabel = {};
  for (const row of data) {
    (byLabel[row.label] ??= []).push(row);
  }

  if (Object.keys(byLabel).length === 0) {
    container.innerHTML = '<p class="empty">No trend data yet. Data will appear after at least one full day of readings.</p>';
    return;
  }

  // find overall date range across all labels for consistent x-axis
  const allDates = data.map(r => toDate(r.date));
  const xMin = new Date(Math.min(...allDates));
  const xMax = new Date(Math.max(...allDates));

  for (const label of Object.keys(byLabel).sort()) {
    const rows = byLabel[label];

    const wrap = document.createElement("div");
    wrap.className = "chart-wrap";
    wrap.innerHTML = `<h2>${label.charAt(0).toUpperCase() + label.slice(1)}</h2><canvas></canvas>`;
    container.appendChild(wrap);

    const chart = makeChart(wrap.querySelector("canvas").getContext("2d"), label);
    chart.options.scales.x.min = xMin;
    chart.options.scales.x.max = xMax;
    charts.push({ chart, rows });

    chart.data.datasets = buildDatasets(rows, showMA);
    chart.update();
  }
}

function fmtHour(v) {
  const h = Math.floor(v), m = Math.round((v - h) * 60);
  const ampm = h >= 12 ? 'PM' : 'AM';
  const h12 = h % 12 || 12;
  return `${h12}:${String(m).padStart(2,'0')} ${ampm}`;
}

function makeTODChart(ctx) {
  return new Chart(ctx, {
    type: "line",
    data: { datasets: [] },
    options: {
      animation: false,
      parsing: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { labels: { color: "#4a6080" } },
        tooltip: { callbacks: { label: ctx => `${ctx.dataset.label}: ${fmtHour(ctx.parsed.y)}` } }
      },
      scales: {
        x: {
          type: "time",
          time: { unit: "month", tooltipFormat: "MMM d, yyyy" },
          ticks: { color: "#7a90a8", maxTicksLimit: 12 },
          grid:  { color: "#e8eef4" }
        },
        y: {
          min: 0, max: 24,
          ticks: {
            stepSize: 6,
            color: "#7a90a8",
            callback: v => fmtHour(v)
          },
          grid: { color: ctx => ctx.tick.value === 12 ? "#c8d8e8" : "#e8eef4" }
        }
      }
    }
  });
}

async function loadTOD() {
  const data = await fetchJSON("/api/minmax-tod");
  const container = document.getElementById("tod-charts");

  const byLabel = {};
  for (const row of data) {
    (byLabel[row.label] ??= []).push(row);
  }

  if (Object.keys(byLabel).length === 0) {
    container.innerHTML = '<p class="empty">No data yet.</p>';
    return;
  }

  const allDates = data.map(r => toDate(r.date));
  const xMin = new Date(Math.min(...allDates));
  const xMax = new Date(Math.max(...allDates));

  for (const label of Object.keys(byLabel).sort()) {
    const rows = byLabel[label];

    const wrap = document.createElement("div");
    wrap.className = "chart-wrap";
    wrap.innerHTML = `<h2>${label.charAt(0).toUpperCase() + label.slice(1)}</h2><canvas></canvas>`;
    container.appendChild(wrap);

    const chart = makeTODChart(wrap.querySelector("canvas").getContext("2d"));
    chart.options.scales.x.min = xMin;
    chart.options.scales.x.max = xMax;
    todCharts.push({ chart, rows });
    chart.data.datasets = buildTODDatasets(rows, showMA);
    chart.update();
  }
}

load();
loadTOD();
</script>
</body>
</html>"""
    return Response(html, mimetype="text/html")


_CHART_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CHART_TITLE &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .range-btns { margin-bottom: 1.5rem; display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
  </style>
</head>
<body>
  <h1>CHART_TITLE</h1>
  <div class="range-btns">
    <button onclick="setRange(0.125)">3h</button>
    <button onclick="setRange(1)" class="active">24h</button>
    <button onclick="setRange(3)">3d</button>
    <button onclick="setRange(7)">7d</button>
    <button onclick="setRange(30)">30d</button>
  </div>
  CHART_CANVAS
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b"];
const colorMap = {};
function labelColor(lbl) { return colorMap[lbl] ?? COLORS[0]; }
let rangeDays = 1;
function localISO(d) {
  // Absolute instant (UTC, "Z"); the server converts it to its own local time.
  return d.toISOString();
}
async function loadColors() {
  const data = await fetchJSON("/api/current");
  data.map(s => s.label).filter(Boolean).sort()
    .forEach((lbl, i) => { colorMap[lbl] = COLORS[i % COLORS.length]; });
}
function setRange(days) {
  rangeDays = days;
  document.querySelectorAll(".range-btns button").forEach((b,i) => {
    b.classList.toggle("active", [0.125,1,3,7,30][i] === days);
  });
  loadChart();
}
CHART_JS
loadColors().then(loadChart);
setInterval(() => loadColors().then(loadChart), 30000);
</script>
</body>
</html>"""


def _chart_page(title, canvas, js):
    return Response(
        _CHART_PAGE
            .replace("CHART_TITLE", title)
            .replace("CHART_CANVAS", canvas)
            .replace("CHART_JS", js),
        mimetype="text/html",
    )


_HISTORY_FETCH = """\
  const start = localISO(new Date(Date.now() - rangeDays * 86400000));
  const bucket = ({0.125:1,1:2,3:10,7:20,30:60})[rangeDays] || 1;
  const data = await fetchJSON(`/api/history?start=${start}&bucket_minutes=${bucket}`);
  const xMin = new Date(Date.now() - rangeDays * 86400000), xMax = new Date();
  const timeUnit = rangeDays >= 3 ? "day" : "hour";"""

_AXIS_UPDATE = """\
  chart.options.scales.x.min = xMin;
  chart.options.scales.x.max = xMax;
  chart.options.scales.x.time.unit = timeUnit;
  chart.update();"""


_DIFF_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Differentials &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .range-btns button:disabled { opacity: 0.3; cursor: default; pointer-events: none; }
    .res-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; }
    .res-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .res-row select { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
  </style>
</head>
<body>
  <h1>Differentials</h1>
  <div class="res-row">
    <label for="res">Resolution</label>
    <select id="res" onchange="resolution=this.value; loadChart()">
      <option value="low">Low</option>
      <option value="medium">Medium</option>
      <option value="max">Max</option>
    </select>
  </div>
  <div class="btn-group">
    <div class="range-btns" id="sensor-btns">
      <button onclick="setSensorMode('diff', this)" id="btn-diff" class="active">Inside/outside difference</button>
      <button onclick="setSensorMode('east-west', this)" id="btn-east-west" class="active">East/west shade difference</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Most Recent</div>
    <div class="range-btns" id="recent-btns">
      <button id="btn-prev" onclick="shiftView(-1)">&#8592;</button>
      <button onclick="setRange(0.125)" data-days="0.125">3h</button>
      <button onclick="setRange(1)" data-days="1" class="active">24h</button>
      <button onclick="setRange(3)" data-days="3">3d</button>
      <button onclick="setRange(7)" data-days="7">7d</button>
      <button onclick="setRange(30)" data-days="30">30d</button>
      <button id="btn-next" onclick="shiftView(1)" disabled>&#8594;</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">By Month</div>
    <div class="range-btns" id="month-btns">
      <button onclick="setAllMonths()">All Months</button>
      <button onclick="setMonth(1)">Jan</button>
      <button onclick="setMonth(2)">Feb</button>
      <button onclick="setMonth(3)">Mar</button>
      <button onclick="setMonth(4)">Apr</button>
      <button onclick="setMonth(5)">May</button>
      <button onclick="setMonth(6)">Jun</button>
      <button onclick="setMonth(7)">Jul</button>
      <button onclick="setMonth(8)">Aug</button>
      <button onclick="setMonth(9)">Sep</button>
      <button onclick="setMonth(10)">Oct</button>
      <button onclick="setMonth(11)">Nov</button>
      <button onclick="setMonth(12)">Dec</button>
    </div>
  </div>
  <div class="chart-wrap" id="wrap-diff"><h2>Inside/outside difference (&deg;F)</h2><canvas id="chart-diff" height="120"></canvas></div>
  <div class="chart-wrap" id="wrap-east-west"><h2>East/west shade difference (&deg;F) &mdash; east probe minus west probe</h2><canvas id="chart-east-west" height="120"></canvas></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400","#8e44ad","#27ae60","#2980b9","#e74c3c","#f39c12"];
const colorMap = {};
function labelColor(lbl) { return colorMap[lbl] ?? COLORS[0]; }
let mode = "recent", rangeDays = 1, activeMonth = null, offsetMs = 0;
const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
const isLocal = /^192\\.168\\./.test(location.hostname);
let resolution = isLocal ? "max" : isMobile ? "low" : "medium";
document.getElementById("res").value = resolution;
const BUCKETS = {
  recent: {
    low:    {0.125:10, 1:30,  3:60,  7:120, 30:360},
    medium: {0.125:3,  1:10,  3:20,  7:30,  30:60 },
    max:    {0.125:1,  1:2,   3:5,   7:10,  30:20 },
  },
  month:  { low: 240, medium: 60, max: 10 },
  year:   { low: 1440, medium: 360, max: 60 },
};
function getBucket() {
  if (mode === "recent") return BUCKETS.recent[resolution][rangeDays] || 60;
  return BUCKETS[mode][resolution];
}
const activeModes = new Set(['diff', 'east-west']);
function setSensorMode(mode, btn) {
  if (activeModes.has(mode)) {
    activeModes.delete(mode);
    btn.classList.remove('active');
  } else {
    activeModes.add(mode);
    btn.classList.add('active');
  }
  loadChart();
}
function isIndoorLabel(l) {
  const lo = l.toLowerCase();
  return lo.startsWith('indoor-') || lo.startsWith('inside-');
}
function normLabel(l) { return l.toLowerCase().replace(/[_\\s]/g,'-'); }
// Red wherever the differential is above zero, blue wherever it is below.
// Where the line crosses zero between two readings, a point is interpolated on
// the zero line and added to both series, so each colour runs right up to the
// crossing with no gap and no overlap. Missing readings (y null) break both lines.
function splitDiff(allPts) {
  const warmer = [], cooler = [];
  let prev = null;
  for (const p of allPts) {
    if (p.y == null) {
      warmer.push({ x: p.x, y: null });
      cooler.push({ x: p.x, y: null });
      prev = null;
      continue;
    }
    if (prev && ((prev.y > 0 && p.y < 0) || (prev.y < 0 && p.y > 0))) {
      const f = prev.y / (prev.y - p.y);
      const x = new Date(+prev.x + f * (p.x - prev.x));
      const ref = (prev.ref != null && p.ref != null) ? prev.ref + f * (p.ref - prev.ref) : null;
      warmer.push({ x, y: 0, _parity: true, _parityTemp: ref });
      cooler.push({ x, y: 0, _parityHidden: true });
    }
    warmer.push({ x: p.x, y: p.y >= 0 ? p.y : null });
    cooler.push({ x: p.x, y: p.y <= 0 ? p.y : null });
    prev = p;
  }
  return { warmer, cooler };
}
// Average reading per timestamp across the given labels.
function avgByTs(rows, labels) {
  const acc = {};
  rows.filter(r => labels.includes(r.label) && r.temp_f != null)
    .forEach(r => { (acc[r.ts] ??= []).push(r.temp_f); });
  const out = {};
  for (const [ts, vals] of Object.entries(acc)) out[ts] = vals.reduce((a,b)=>a+b,0) / vals.length;
  return out;
}
// (average of posLabels) minus (average of negLabels) at every timestamp;
// ref is the negLabels value, reported as the parity temperature at a crossing.
function diffPoints(rows, posLabels, negLabels) {
  const a = avgByTs(rows, posLabels), b = avgByTs(rows, negLabels);
  const allTs = new Set([...Object.keys(a), ...Object.keys(b)]);
  return [...allTs]
    .map(ts => ({ x: new Date(ts), y: (a[ts] != null && b[ts] != null) ? a[ts] - b[ts] : null, ref: b[ts] }))
    .sort((p, q) => p.x - q.x);
}
function buildDiffDatasets(data, isMonth, posLabels, negLabels, warmLabel, coolLabel) {
  const datasets = [];
  const groups = isMonth
    ? [...new Set(data.map(r => r.year).filter(Boolean))].sort().map(y => [` ${y}`, data.filter(r => r.year === y)])
    : [['', data]];
  groups.forEach(([suffix, rows], gi) => {
    const dash = gi > 0 ? [4,3] : [];
    const { warmer, cooler } = splitDiff(diffPoints(rows, posLabels, negLabels));
    datasets.push({ label: warmLabel + suffix, backgroundColor: 'transparent',
      data: warmer, borderColor: '#e74c3c', borderWidth: 1.5, pointRadius: 0, tension: 0, borderDash: dash });
    datasets.push({ label: coolLabel + suffix, backgroundColor: 'transparent',
      data: cooler, borderColor: '#2980b9', borderWidth: 1.5, pointRadius: 0, tension: 0, borderDash: dash });
  });
  return datasets;
}
function insideOutsideDatasets(data, isMonth) {
  const allLabels = [...new Set(data.map(r => r.label).filter(Boolean))];
  const shadeLbl = allLabels.find(l => normLabel(l) === 'outside-shade');
  const indoorLabels = allLabels.filter(isIndoorLabel);
  if (!shadeLbl || !indoorLabels.length) return [];
  return buildDiffDatasets(data, isMonth, indoorLabels, [shadeLbl], 'Degrees warmer inside', 'Degrees cooler inside');
}
function eastWestDatasets(data, isMonth) {
  const allLabels = [...new Set(data.map(r => r.label).filter(Boolean))];
  const eastLbl = allLabels.find(l => normLabel(l) === 'outside-shade-east');
  const westLbl = allLabels.find(l => normLabel(l) === 'outside-shade-west');
  if (!eastLbl || !westLbl) return [];
  return buildDiffDatasets(data, isMonth, [eastLbl], [westLbl], 'Degrees warmer on east side', 'Degrees warmer on west side');
}
function localISO(d) {
  // Absolute instant (UTC, "Z"); the server converts it to its own local time.
  return d.toISOString();
}
async function loadColors() {
  const data = await fetchJSON("/api/current");
  data.map(s => s.label).filter(Boolean).sort()
    .forEach((lbl, i) => { colorMap[lbl] = COLORS[i % COLORS.length]; });
}
function shiftView(dir) {
  offsetMs += dir * rangeDays * 86400000;
  if (offsetMs > 0) offsetMs = 0;
  loadChart();
}
function setRange(days) {
  mode = "recent"; rangeDays = days; offsetMs = 0;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b =>
    b.classList.toggle("active", parseFloat(b.dataset.days) === days));
  document.querySelectorAll("#month-btns button").forEach(b => b.classList.remove("active"));
  loadChart();
}
function setAllMonths() {
  mode = "year";
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) =>
    b.classList.toggle("active", i === 0));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  loadChart();
}
function setMonth(m) {
  mode = "month"; activeMonth = m;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) =>
    b.classList.toggle("active", i === m));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  loadChart();
}
Chart.Interaction.modes.nearestXPerDataset = function(chart, e, options, useFinalPosition) {
  const pos = Chart.helpers.getRelativePosition(e, chart);
  const items = [];
  chart.data.datasets.forEach((_, datasetIndex) => {
    if (!chart.isDatasetVisible(datasetIndex)) return;
    const meta = chart.getDatasetMeta(datasetIndex);
    let nearest = null, nearestDist = Infinity;
    meta.data.forEach((element, index) => {
      const { x } = element.getProps(['x'], useFinalPosition);
      const dist = Math.abs(x - pos.x);
      if (dist < nearestDist) { nearestDist = dist; nearest = { element, datasetIndex, index }; }
    });
    if (nearest) items.push(nearest);
  });
  return items;
};
function makeChart(canvasId) {
  return new Chart(document.getElementById(canvasId), {
  type: "line", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "nearestXPerDataset", intersect: false },
    plugins: {
      legend: { labels: { color: "#4a6080" } },
      tooltip: {
        enabled: false,
        external: function({ chart, tooltip }) {
          const ttId = chart.canvas.id + '-tt';
          let el = document.getElementById(ttId);
          if (!el) {
            el = document.createElement('div');
            el.id = ttId;
            el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
            chart.canvas.parentNode.style.position = 'relative';
            chart.canvas.parentNode.appendChild(el);
          }
          if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
          const title = (tooltip.title || [])[0] || '';
          let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
          for (const item of (tooltip.dataPoints || [])) {
            const raw = item.raw;
            if (!raw || raw._parityHidden) continue;
            if (raw._parity) {
              const temp = raw._parityTemp != null ? raw._parityTemp.toFixed(1) + '\\u00b0F' : '';
              const lbl = '\\u2696\\ufe0f Parity' + (temp ? ': ' + temp : '');
              html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:#b06ed0;border:1px solid #b06ed0;flex-shrink:0;"></span><span style="color:#b06ed0;font-weight:bold;">' + lbl + '</span></div>';
              continue;
            }
            if (raw.y == null) continue;
            const color = item.dataset.borderColor || '#ccc';
            const lbl = (item.dataset.label || '') + ': ' + Math.abs(raw.y).toFixed(1) + '\\u00b0F';
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:' + color + ';border:1px solid ' + color + ';flex-shrink:0;"></span><span>' + lbl + '</span></div>';
          }
          el.innerHTML = html;
          el.style.display = 'block';
          const pw = chart.canvas.parentNode.offsetWidth;
          const tw = el.offsetWidth || 160;
          el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
          el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
        }
      }
    },
    scales: {
      x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" }, ticks: { color: "#7a90a8", maxTicksLimit: 25 }, grid: { color: "#e8eef4" } },
      y: { ticks: { color: "#7a90a8", callback: v => (+v).toFixed(1) + "\\u00b0F" }, grid: { color: ctx => ctx.tick.value === 0 ? "#aabbc8" : "#e8eef4" } }
    }
  }
});
}
const charts = { diff: makeChart("chart-diff"), "east-west": makeChart("chart-east-west") };
function setXAxis(xMin, xMax, unit, stepSize) {
  for (const c of Object.values(charts)) {
    c.options.scales.x.min = xMin;
    c.options.scales.x.max = xMax;
    c.options.scales.x.time.unit = unit;
    if (stepSize != null) c.options.scales.x.ticks.stepSize = stepSize;
  }
}
async function loadChart() {
  for (const m of Object.keys(charts))
    document.getElementById('wrap-' + m).style.display = activeModes.has(m) ? '' : 'none';
  let data, isMonth;
  // sensors=all includes the outside-shade-east/west probes, which the other
  // pages hide; the east/west chart is built from them.
  if (mode === "recent") {
    const xMax = new Date(Date.now() + offsetMs);
    const xMin = new Date(xMax - rangeDays * 86400000);
    const params = `start=${localISO(xMin)}&end=${localISO(xMax)}&bucket_minutes=${getBucket()}&sensors=all`;
    data = await fetchJSON(`/api/history?${params}`);
    isMonth = false;
    if (rangeDays === 0.125) setXAxis(xMin, xMax, "minute", 30);
    else if (rangeDays === 1) setXAxis(xMin, xMax, "hour", 1);
    else setXAxis(xMin, xMax, "day", 1);
    const peek = await fetchJSON(`/api/history?end=${localISO(xMin)}&limit=1&bucket_minutes=${getBucket()}`);
    document.getElementById('btn-prev').disabled = peek.length === 0;
    document.getElementById('btn-next').disabled = offsetMs >= 0;
  } else if (mode === "month") {
    data = await fetchJSON(`/api/history/month?month=${activeMonth}&bucket_minutes=${getBucket()}&sensors=all`);
    isMonth = true;
    setXAxis(new Date(2000, activeMonth - 1, 1), new Date(2000, activeMonth, 0, 23, 59, 59), "day");
  } else {
    data = await fetchJSON(`/api/history/year?bucket_minutes=${getBucket()}&sensors=all`);
    isMonth = true;
    setXAxis(new Date(2000, 0, 1), new Date(2000, 11, 31, 23, 59, 59), "month");
  }
  charts.diff.data.datasets = activeModes.has('diff') ? insideOutsideDatasets(data, isMonth) : [];
  charts['east-west'].data.datasets = activeModes.has('east-west') ? eastWestDatasets(data, isMonth) : [];
  for (const c of Object.values(charts)) c.update();
}
loadColors().then(loadChart);
setInterval(() => loadColors().then(loadChart), 30000);
</script>
</body>
</html>"""

_TEMP_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Temperature &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .range-btns button:disabled { opacity: 0.3; cursor: default; pointer-events: none; }
    .res-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; }
    .res-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .res-row select { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
    #resp-size { font-size: .72rem; color: #4a6080; }
    .day-row { display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; }
    .day-row select, .day-row input[type=number] { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
    .day-row input[type=number] { width: 5rem; }
    .day-row button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .day-row button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .day-row button.active { background: #e07820; color: #fff; border-color: #e07820; }
  </style>
</head>
<body>
  <h1>Temperature</h1>
  <div class="nav"><a href="/chart/typical-day">Typical Day &rarr;</a></div>
  <div class="res-row">
    <label for="res">Resolution</label>
    <select id="res" onchange="resolution=this.value; loadChart()">
      <option value="low">Low</option>
      <option value="medium">Medium</option>
      <option value="max">Max</option>
    </select>
    <span id="resp-size"></span>
  </div>
  <div class="btn-group">
    <div class="range-btns" id="sensor-btns">
      <button onclick="setSensorMode('outside-shade', this)" id="btn-outside-shade" class="active">Outside (shade)</button>
      <button onclick="setSensorMode('indoor-avg', this)" id="btn-indoor-avg" class="active">Indoor average</button>
      <button onclick="setSensorMode('solar', this)" id="btn-solar" class="active" title="Shade the chart by how hard the sun is hitting the solar panels">&#9728; Solar</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Most Recent</div>
    <div class="range-btns" id="recent-btns">
      <button id="btn-prev" onclick="shiftView(-1)">&#8592;</button>
      <button onclick="setRange(0.125)" data-days="0.125">3h</button>
      <button onclick="setRange(1)" data-days="1" class="active">24h</button>
      <button onclick="setRange(3)" data-days="3">3d</button>
      <button onclick="setRange(7)" data-days="7">7d</button>
      <button onclick="setRange(30)" data-days="30">30d</button>
      <button id="btn-next" onclick="shiftView(1)" disabled>&#8594;</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">By Month</div>
    <div class="range-btns" id="month-btns">
      <button onclick="setAllMonths()">All Months</button>
      <button onclick="setMonth(1)">Jan</button>
      <button onclick="setMonth(2)">Feb</button>
      <button onclick="setMonth(3)">Mar</button>
      <button onclick="setMonth(4)">Apr</button>
      <button onclick="setMonth(5)">May</button>
      <button onclick="setMonth(6)">Jun</button>
      <button onclick="setMonth(7)">Jul</button>
      <button onclick="setMonth(8)">Aug</button>
      <button onclick="setMonth(9)">Sep</button>
      <button onclick="setMonth(10)">Oct</button>
      <button onclick="setMonth(11)">Nov</button>
      <button onclick="setMonth(12)">Dec</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">By Day</div>
    <div class="day-row">
      <select id="day-month">
        <option value="1">January</option><option value="2">February</option>
        <option value="3">March</option><option value="4">April</option>
        <option value="5">May</option><option value="6">June</option>
        <option value="7">July</option><option value="8">August</option>
        <option value="9">September</option><option value="10">October</option>
        <option value="11">November</option><option value="12">December</option>
      </select>
      <input type="number" id="day-day" min="1" max="31" placeholder="Day" style="width:5rem">
      <select id="day-year"><option value="">Year</option></select>
      <button id="day-go-btn" onclick="applyDay()">Go</button>
    </div>
  </div>
  <div class="chart-wrap"><h2>Temperature (&deg;F)</h2><canvas id="chart" height="120"></canvas>
    <div id="solar-key" style="display:none;align-items:center;gap:.5rem;font-size:.75rem;color:#4a6080;margin-top:.6rem">
      <span style="font-weight:600;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em">Solar intensity</span>
      <span>0%</span><span style="display:inline-block;width:9rem;height:.7rem;border-radius:3px;border:1px solid #e3eaf1;background:linear-gradient(to right, rgba(242,166,0,0), rgba(242,166,0,.45))"></span>
      <span id="solar-key-max"></span><span id="solar-key-note" style="color:#7a90a8"></span>
    </div></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400","#8e44ad","#27ae60","#2980b9","#e74c3c","#f39c12"];
const colorMap = {};
function labelColor(lbl) { return colorMap[lbl] ?? COLORS[0]; }
const SENSOR_COLORS = { 'outside-sun': '#e07820', 'outside-shade': '#2e7dd4', 'indoor-avg': '#2a9d6e', 'solar': '#f2a600' };
function modeColor(m) { return SENSOR_COLORS[m] ?? colorMap[m] ?? COLORS[0]; }
function hexToRgb(hex) { return [parseInt(hex.slice(1,3),16),parseInt(hex.slice(3,5),16),parseInt(hex.slice(5,7),16)]; }
function applyBtnColor(btn, color, active) {
  const [r,g,b] = hexToRgb(color);
  if (active) {
    btn.style.background = color; btn.style.borderColor = color; btn.style.color = '#fff';
  } else {
    btn.style.background = `rgba(${r},${g},${b},0.06)`;
    btn.style.borderColor = `rgba(${r},${g},${b},0.2)`;
    btn.style.color = '#7a90a8';
  }
}
let mode = "recent", rangeDays = 1, activeMonth = null, activeDay = null, offsetMs = 0;
const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
const isLocal = /^192\\.168\\./.test(location.hostname) || /\\.local$/.test(location.hostname);
let resolution = isLocal ? "max" : isMobile ? "low" : "medium";
document.getElementById("res").value = resolution;
const BUCKETS = {
  recent: {
    low:    {0.125:10, 1:30,  3:60,  7:120, 30:360},
    medium: {0.125:3,  1:10,  3:20,  7:30,  30:60 },
    max:    {0.125:1,  1:2,   3:5,   7:10,  30:20 },
  },
  month:  { low: 240, medium: 60, max: 10 },
  year:   { low: 1440, medium: 360, max: 60 },
  day:    { low: 30, medium: 10, max: 2 },
};
function getBucket() {
  if (mode === "recent") return BUCKETS.recent[resolution][rangeDays] || 60;
  return BUCKETS[mode][resolution];
}
// Sensor view mode: which of the 4 buttons are active (multi-select)
const activeModes = new Set(['outside-shade', 'indoor-avg', 'solar']);
const poolLabels = new Set();
function setSensorMode(mode, btn) {
  if (activeModes.has(mode)) {
    activeModes.delete(mode);
    btn.classList.remove('active');
  } else {
    activeModes.add(mode);
    btn.classList.add('active');
  }
  applyBtnColor(btn, modeColor(mode), activeModes.has(mode));
  loadChart();
}

// Returns true if a label belongs to an indoor/inside sensor
function isIndoorLabel(l) {
  const lo = l.toLowerCase();
  return lo.startsWith('indoor-') || lo.startsWith('inside-');
}

// Split allPts into warmer/cooler datasets using crossing events as boundaries.
// Points are assigned to a side by chronological segment (not by individual sign),
// so a bucket that briefly averages to the wrong sign near a crossing still
// connects cleanly to the y=0 crossing point — no gap.
function splitDiff(allPts, crossings) {
  const crossTimes = crossings
    .map(ev => new Date(ev.ts.replace(' ', 'T')))
    .sort((a, b) => a - b);

  if (!crossTimes.length) {
    // No crossing events — simple sign-based split
    return {
      warmer: allPts.map(p => ({ x: p.x, y: p.y > 0 ? p.y : null })),
      cooler:  allPts.map(p => ({ x: p.x, y: p.y < 0 ? p.y : null })),
    };
  }

  // Insert crossing points (y=0) into the sequence and re-sort
  const pts = [...allPts];
  for (const ev of crossings) {
    const t = new Date(ev.ts.replace(' ', 'T'));
    pts.push({ x: t, y: 0, _crossing: true, _parityTemp: ev.value });
  }
  pts.sort((a, b) => a.x - b.x);

  // Determine which side comes first: look at the average of data before
  // the first crossing to decide if the initial segment is warmer or cooler.
  const beforeFirst = allPts.filter(p => p.x < crossTimes[0]);
  const initialAvg = beforeFirst.length
    ? beforeFirst.reduce((s, p) => s + p.y, 0) / beforeFirst.length
    : 0;
  const startsWarmer = initialAvg >= 0;

  const warmer = [], cooler = [];
  for (const p of pts) {
    if (p._crossing) {
      // Only mark the warmer entry as parity so the tooltip shows once, not twice
      warmer.push({ x: p.x, y: 0, _parity: true, _parityTemp: p._parityTemp });
      cooler.push({ x: p.x, y: 0, _parityHidden: true });
      continue;
    }
    // Number of crossings at or before this point determines which side we're on
    const nCrossed = crossTimes.filter(t => t <= p.x).length;
    const isWarmerSide = startsWarmer ? nCrossed % 2 === 0 : nCrossed % 2 !== 0;
    warmer.push({ x: p.x, y: isWarmerSide ? p.y : null });
    cooler.push({ x: p.x, y: isWarmerSide ? null : p.y });
  }
  return { warmer, cooler };
}

// Build datasets from raw API data according to active sensor modes.
// All lines use tension:0 (straight point-to-point) with no smoothing applied.
function buildSensorDatasets(data, events, isMonth) {
  const allLabels = [...new Set(data.map(r => r.label).filter(Boolean))];
  const indoorLabels = allLabels.filter(isIndoorLabel);
  const datasets = [];

  function makePoints(rows, labelKey, tsKey) {
    const byKey = {};
    for (const row of rows) {
      const k = isMonth ? `${row[labelKey]} ${row.year}` : row[labelKey];
      (byKey[k] ??= []).push({ x: new Date(row[tsKey]), y: row.temp_f });
    }
    return byKey;
  }

  // Outside (east)
  if (activeModes.has('outside-sun')) {
    const lbl = allLabels.find(l => l.toLowerCase().replace(/[_\s]/g,'-') === 'outside-shade-east');
    if (lbl) {
      const pts = makePoints(data.filter(r => r.label === lbl), 'label', 'ts');
      Object.entries(pts).forEach(([key, points]) => {
        datasets.push({ label: isMonth ? `Outside (east) ${key.split(' ').pop()}` : 'Outside (east)',
          data: points, borderColor: '#e07820', backgroundColor: 'transparent',
          borderWidth: 1.5, pointRadius: 0, tension: 0 });
      });
    }
  }

  // Outside (shade)
  if (activeModes.has('outside-shade')) {
    const lbl = allLabels.find(l => l.toLowerCase().replace(/[_\s]/g,'-') === 'outside-shade');
    if (lbl) {
      const pts = makePoints(data.filter(r => r.label === lbl), 'label', 'ts');
      Object.entries(pts).forEach(([key, points]) => {
        datasets.push({ label: isMonth ? `Outside (shade) ${key.split(' ').pop()}` : 'Outside (shade)',
          data: points, borderColor: '#2e7dd4', backgroundColor: 'transparent',
          borderWidth: 1.5, pointRadius: 0, tension: 0 });
      });
    }
  }

  // Indoor average — raw mean per timestamp, no smoothing, tension:0
  if (activeModes.has('indoor-avg') && indoorLabels.length > 0) {
    if (isMonth) {
      const years = [...new Set(data.map(r => r.year).filter(Boolean))].sort();
      years.forEach(year => {
        const yearRows = data.filter(r => r.year === year && indoorLabels.includes(r.label));
        const tsMap = {};
        for (const row of yearRows) (tsMap[row.ts] ??= []).push(row.temp_f);
        const pts = Object.entries(tsMap)
          .map(([ts, vals]) => ({ x: new Date(ts), y: vals.reduce((a,b)=>a+b,0)/vals.length }))
          .sort((a,b) => a.x - b.x);
        datasets.push({ label: `Indoor average ${year}`, data: pts,
          borderColor: '#2a9d6e', backgroundColor: 'transparent',
          borderWidth: 2, pointRadius: 0, tension: 0 });
      });
    } else {
      const tsMap = {};
      for (const row of data) {
        if (!indoorLabels.includes(row.label) || row.temp_f == null) continue;
        (tsMap[row.ts] ??= []).push(row.temp_f);
      }
      const pts = Object.entries(tsMap)
        .map(([ts, vals]) => ({ x: new Date(ts), y: vals.reduce((a,b)=>a+b,0)/vals.length }))
        .sort((a,b) => a.x - b.x);
      datasets.push({ label: 'Indoor average', data: pts,
        borderColor: '#2a9d6e', backgroundColor: 'transparent',
        borderWidth: 2, pointRadius: 0, tension: 0 });
    }
  }

  // Individual rooms — one line per toggled indoor-* sensor
  indoorLabels.sort().forEach(lbl => {
    if (!activeModes.has(lbl)) return;
    const color = labelColor(lbl);
    if (isMonth) {
      const years = [...new Set(data.map(r => r.year).filter(Boolean))].sort();
      years.forEach((year, yi) => {
        const rows = data.filter(r => r.label === lbl && r.year === year);
        const pts = rows.map(r => ({ x: new Date(r.ts), y: r.temp_f })).sort((a,b)=>a.x-b.x);
        datasets.push({ label: `${lbl} ${year}`, data: pts,
          borderColor: color, backgroundColor: 'transparent',
          borderWidth: 1.5, pointRadius: 0, tension: 0,
          borderDash: yi > 0 ? [4,3] : [] });
      });
    } else {
      const pts = data.filter(r => r.label === lbl)
        .map(r => ({ x: new Date(r.ts), y: r.temp_f })).sort((a,b)=>a.x-b.x);
      datasets.push({ label: lbl, data: pts,
        borderColor: color, backgroundColor: 'transparent',
        borderWidth: 1.5, pointRadius: 0, tension: 0 });
    }
  });

  // Pool sensors — one line per toggled pool sensor
  [...poolLabels].sort().forEach(lbl => {
    if (!activeModes.has(lbl)) return;
    const color = labelColor(lbl);
    if (isMonth) {
      const years = [...new Set(data.map(r => r.year).filter(Boolean))].sort();
      years.forEach((year, yi) => {
        const rows = data.filter(r => r.label === lbl && r.year === year && r.temp_f != null);
        const pts = rows.map(r => ({ x: new Date(r.ts), y: r.temp_f })).sort((a,b)=>a.x-b.x);
        datasets.push({ label: `${lbl} ${year}`, data: pts,
          borderColor: color, backgroundColor: 'transparent',
          borderWidth: 1.5, pointRadius: 0, tension: 0,
          borderDash: yi > 0 ? [4,3] : [] });
      });
    } else {
      const pts = data.filter(r => r.label === lbl && r.temp_f != null)
        .map(r => ({ x: new Date(r.ts), y: r.temp_f })).sort((a,b)=>a.x-b.x);
      datasets.push({ label: lbl, data: pts,
        borderColor: color, backgroundColor: 'transparent',
        borderWidth: 1.5, pointRadius: 0, tension: 0 });
    }
  });

  // Inside/outside difference — split into warmer (positive) and cooler (negative)
  if (activeModes.has('diff')) {
    const shadeLbl = allLabels.find(l => l.toLowerCase().replace(/[_\s]/g,'-') === 'outside-shade');
    if (shadeLbl && indoorLabels.length > 0) {
      if (isMonth) {
        const years = [...new Set(data.map(r => r.year).filter(Boolean))].sort();
        years.forEach((year, yi) => {
          const shadeMap = {};
          data.filter(r => r.label === shadeLbl && r.year === year).forEach(r => { shadeMap[r.ts] = r.temp_f; });
          const indoorMap = {};
          data.filter(r => indoorLabels.includes(r.label) && r.year === year && r.temp_f != null)
            .forEach(r => { (indoorMap[r.ts] ??= []).push(r.temp_f); });
          const allPts = Object.entries(indoorMap)
            .filter(([ts]) => shadeMap[ts] != null)
            .map(([ts, vals]) => ({ x: new Date(ts), y: vals.reduce((a,b)=>a+b,0)/vals.length - shadeMap[ts] }))
            .sort((a,b) => a.x - b.x);
          const dash = yi > 0 ? [4,3] : [];
          const { warmer, cooler } = splitDiff(allPts, []);
          datasets.push({ label: `Degrees warmer inside ${year}`, backgroundColor: 'transparent',
            data: warmer, borderColor: '#e74c3c', borderWidth: 1.5, pointRadius: 0, tension: 0, borderDash: dash });
          datasets.push({ label: `Degrees cooler inside ${year}`, backgroundColor: 'transparent',
            data: cooler, borderColor: '#2980b9', borderWidth: 1.5, pointRadius: 0, tension: 0, borderDash: dash });
        });
      } else {
        const shadeMap = {};
        data.filter(r => r.label === shadeLbl).forEach(r => { shadeMap[r.ts] = r.temp_f; });
        const indoorMap = {};
        data.filter(r => indoorLabels.includes(r.label) && r.temp_f != null)
          .forEach(r => { (indoorMap[r.ts] ??= []).push(r.temp_f); });
        const allTs = new Set([...Object.keys(indoorMap), ...Object.keys(shadeMap)]);
        const allPts = [...allTs]
          .map(ts => { const sv = shadeMap[ts], iv = indoorMap[ts]; return { x: new Date(ts), y: (sv != null && iv) ? iv.reduce((a,b)=>a+b,0)/iv.length - sv : null }; })
          .sort((a,b) => a.x - b.x);
        const ioCrossings = events.filter(e => e.event_type === 'inside_outside_parity');
        const { warmer, cooler } = splitDiff(allPts, ioCrossings);
        datasets.push({ label: 'Degrees warmer inside', backgroundColor: 'transparent',
          data: warmer, borderColor: '#e74c3c', borderWidth: 1.5, pointRadius: 0, tension: 0 });
        datasets.push({ label: 'Degrees cooler inside', backgroundColor: 'transparent',
          data: cooler, borderColor: '#2980b9', borderWidth: 1.5, pointRadius: 0, tension: 0 });
      }
    }
  }

  // East-probe differential — outside-shade-east minus the derived outside-shade (the morning sun on the east probe)
  if (activeModes.has('sun-shade-diff')) {
    const shadeLbl = allLabels.find(l => l.toLowerCase().replace(/[_\s]/g,'-') === 'outside-shade');
    const sunLbl   = allLabels.find(l => l.toLowerCase().replace(/[_\s]/g,'-') === 'outside-shade-east');
    if (shadeLbl && sunLbl) {
      if (isMonth) {
        const years = [...new Set(data.map(r => r.year).filter(Boolean))].sort();
        years.forEach((year, yi) => {
          const shadeMap = {}, sunMap = {};
          data.filter(r => r.label === shadeLbl && r.year === year).forEach(r => { shadeMap[r.ts] = r.temp_f; });
          data.filter(r => r.label === sunLbl   && r.year === year).forEach(r => { sunMap[r.ts]   = r.temp_f; });
          const allPts = Object.keys(sunMap)
            .filter(ts => shadeMap[ts] != null)
            .map(ts => ({ x: new Date(ts), y: sunMap[ts] - shadeMap[ts] }))
            .sort((a,b) => a.x - b.x);
          const dash = yi > 0 ? [4,3] : [];
          const { warmer, cooler } = splitDiff(allPts, []);
          datasets.push({ label: `Degrees warmer in sun ${year}`, backgroundColor: 'transparent',
            data: warmer, borderColor: '#e74c3c', borderWidth: 1.5, pointRadius: 0, tension: 0, borderDash: dash });
          datasets.push({ label: `Degrees cooler in sun ${year}`, backgroundColor: 'transparent',
            data: cooler, borderColor: '#2980b9', borderWidth: 1.5, pointRadius: 0, tension: 0, borderDash: dash });
        });
      } else {
        const shadeMap = {}, sunMap = {};
        data.filter(r => r.label === shadeLbl).forEach(r => { shadeMap[r.ts] = r.temp_f; });
        data.filter(r => r.label === sunLbl  ).forEach(r => { sunMap[r.ts]   = r.temp_f; });
        const allTs = new Set([...Object.keys(sunMap), ...Object.keys(shadeMap)]);
        const allPts = [...allTs]
          .map(ts => ({ x: new Date(ts), y: (sunMap[ts] != null && shadeMap[ts] != null) ? sunMap[ts] - shadeMap[ts] : null }))
          .sort((a,b) => a.x - b.x);
        const ssCrossings = events.filter(e => e.event_type === 'sun_shade_parity');
        const { warmer, cooler } = splitDiff(allPts, ssCrossings);
        datasets.push({ label: 'Degrees warmer in sun', backgroundColor: 'transparent',
          data: warmer, borderColor: '#e74c3c', borderWidth: 1.5, pointRadius: 0, tension: 0 });
        datasets.push({ label: 'Degrees cooler in sun', backgroundColor: 'transparent',
          data: cooler, borderColor: '#2980b9', borderWidth: 1.5, pointRadius: 0, tension: 0 });
      }
    }
  }

  return datasets;
}

function localISO(d) {
  // Absolute instant (UTC, "Z"); the server converts it to its own local time.
  return d.toISOString();
}
async function loadColors() {
  const data = await fetchJSON("/api/current");
  const reservedColors = new Set(Object.values(SENSOR_COLORS));
  const roomColors = COLORS.filter(c => !reservedColors.has(c));
  data.map(s => s.label).filter(Boolean).sort()
    .forEach((lbl, i) => { colorMap[lbl] = roomColors[i % roomColors.length]; });
  const indoorLabels = data.map(s => s.label).filter(l => l && isIndoorLabel(l)).sort();
  const newPoolLabels = data.filter(s => s.source === 'pool' && s.label).map(s => s.label).sort();
  newPoolLabels.forEach(l => poolLabels.add(l));
  const sensorBtns = document.getElementById('sensor-btns');

  // Indoor room buttons
  const existingRoomBtns = [...sensorBtns.querySelectorAll('button[data-room]')];
  const existing = existingRoomBtns.map(b => b.dataset.room);
  if (JSON.stringify(existing) !== JSON.stringify(indoorLabels)) {
    existingRoomBtns.forEach(b => b.remove());
    indoorLabels.forEach(lbl => {
      const btn = document.createElement('button');
      btn.dataset.room = lbl;
      btn.textContent = lbl.replace(/^in(door|side)-/i, '').replace(/-/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
      btn.onclick = () => setSensorMode(lbl, btn);
      if (activeModes.has(lbl)) btn.classList.add('active');
      const diffBtn = document.getElementById('btn-diff');
      sensorBtns.insertBefore(btn, diffBtn);
      applyBtnColor(btn, modeColor(lbl), activeModes.has(lbl));
    });
  } else {
    existingRoomBtns.forEach(b => applyBtnColor(b, modeColor(b.dataset.room), activeModes.has(b.dataset.room)));
  }

  // Pool sensor buttons
  const existingPoolBtns = [...sensorBtns.querySelectorAll('button[data-pool]')];
  const existingPool = existingPoolBtns.map(b => b.dataset.pool);
  if (JSON.stringify(existingPool) !== JSON.stringify(newPoolLabels)) {
    existingPoolBtns.forEach(b => b.remove());
    newPoolLabels.forEach(lbl => {
      const btn = document.createElement('button');
      btn.dataset.pool = lbl;
      btn.textContent = lbl;
      btn.onclick = () => setSensorMode(lbl, btn);
      if (activeModes.has(lbl)) btn.classList.add('active');
      sensorBtns.appendChild(btn);
      applyBtnColor(btn, modeColor(lbl), activeModes.has(lbl));
    });
  } else {
    existingPoolBtns.forEach(b => applyBtnColor(b, modeColor(b.dataset.pool), activeModes.has(b.dataset.pool)));
  }

  // Apply colors to static sensor buttons
  [['btn-outside-shade','outside-shade'],['btn-indoor-avg','indoor-avg'],['btn-solar','solar']].forEach(([id,m]) => {
    const btn = document.getElementById(id);
    if (btn) applyBtnColor(btn, modeColor(m), activeModes.has(m));
  });
}
function shiftView(dir) {
  offsetMs += dir * rangeDays * 86400000;
  if (offsetMs > 0) offsetMs = 0;
  loadChart();
}
function clearDayActive() { document.getElementById('day-go-btn').classList.remove('active'); }
function setRange(days) {
  mode = "recent"; rangeDays = days; offsetMs = 0;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b =>
    b.classList.toggle("active", parseFloat(b.dataset.days) === days));
  document.querySelectorAll("#month-btns button").forEach(b => b.classList.remove("active"));
  clearDayActive();
  loadChart();
}
function setAllMonths() {
  mode = "year";
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) =>
    b.classList.toggle("active", i === 0));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  clearDayActive();
  loadChart();
}
function setMonth(m) {
  mode = "month"; activeMonth = m;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) =>
    b.classList.toggle("active", i === m));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  clearDayActive();
  loadChart();
}
function applyDay() {
  const m = parseInt(document.getElementById('day-month').value);
  const d = parseInt(document.getElementById('day-day').value);
  const y = parseInt(document.getElementById('day-year').value);
  if (!m || !d || !y || d < 1 || d > 31) return;
  mode = "day"; activeDay = {year: y, month: m, day: d};
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach(b => b.classList.remove("active"));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  document.getElementById('day-go-btn').classList.add('active');
  loadChart();
}

// Custom interaction mode: find the nearest point by x-pixel for each dataset
// independently, so tooltip stays synchronized on time-series with unequal lengths.
Chart.Interaction.modes.nearestXPerDataset = function(chart, e, options, useFinalPosition) {
  const pos = Chart.helpers.getRelativePosition(e, chart);
  const items = [];
  chart.data.datasets.forEach((_, datasetIndex) => {
    if (!chart.isDatasetVisible(datasetIndex)) return;
    const meta = chart.getDatasetMeta(datasetIndex);
    let nearest = null, nearestDist = Infinity;
    meta.data.forEach((element, index) => {
      const { x } = element.getProps(['x'], useFinalPosition);
      const dist = Math.abs(x - pos.x);
      if (dist < nearestDist) { nearestDist = dist; nearest = { element, datasetIndex, index }; }
    });
    if (nearest) items.push(nearest);
  });
  return items;
};

// Solar intensity: each bucket of solar production is a column shaded behind
// the temperature lines, darker the closer it is to the highest ever recorded.
let solar = null;  // {points: [{t, w}], max_w, bucket_ms} or null when hidden
const SOLAR_ALPHA = 0.45;
function solarAt(t) {
  if (!solar || !solar.points.length) return null;
  let best = null;
  for (const p of solar.points) {
    if (p.t <= t && t - p.t < Math.max(solar.bucket_ms, 15 * 60000)) best = p;
    if (p.t > t) break;
  }
  return best;
}
const solarBands = {
  id: 'solarBands',
  beforeDatasetsDraw(chart) {
    if (!solar || !solar.max_w) return;
    const { ctx, chartArea: a, scales: { x } } = chart;
    const pts = solar.points;
    ctx.save();
    ctx.beginPath(); ctx.rect(a.left, a.top, a.right - a.left, a.bottom - a.top); ctx.clip();
    for (let i = 0; i < pts.length; i++) {
      if (!(pts[i].w > 0)) continue;
      const next = pts[i + 1] && pts[i + 1].t - pts[i].t <= Math.max(2 * solar.bucket_ms, 20 * 60000)
        ? pts[i + 1].t : pts[i].t + solar.bucket_ms;
      // whole pixels, so neighbouring columns meet without overlapping (no darker seams)
      const x0 = Math.round(x.getPixelForValue(pts[i].t)), x1 = Math.round(x.getPixelForValue(next));
      if (x1 < a.left || x0 > a.right || x1 <= x0) continue;
      ctx.fillStyle = `rgba(242,166,0,${(SOLAR_ALPHA * Math.min(1, pts[i].w / solar.max_w)).toFixed(3)})`;
      ctx.fillRect(x0, a.top, x1 - x0, a.bottom - a.top);
    }
    ctx.restore();
  },
};
function renderSolarKey(note) {
  const key = document.getElementById('solar-key');
  key.style.display = solar || note ? 'flex' : 'none';
  document.getElementById('solar-key-max').textContent = solar && solar.max_w ? '100% (highest recorded)' : '';
  document.getElementById('solar-key-note').textContent = note || '';
}
async function loadSolar(xMin, xMax) {
  if (!activeModes.has('solar')) { solar = null; renderSolarKey(''); return 0; }
  try {
    const r = await fetchJSONBytes(`/api/solar/intensity?start=${localISO(xMin)}&end=${localISO(xMax)}&bucket_minutes=${Math.max(getBucket(), 5)}`);
    solar = { points: r.data.points.map(p => ({ t: +new Date(p.ts), w: p.w })), max_w: r.data.max_w, bucket_ms: r.data.bucket_minutes * 60000 };
    renderSolarKey(solar.points.length ? '' : '· no solar readings in this range (recording began Nov 30, 2026)');
    return r.bytes;
  } catch (e) {
    solar = null;
    renderSolarKey('· couldn’t load solar data: ' + e.message);
    return 0;
  }
}

const chart = new Chart(document.getElementById("chart"), {
  type: "line", data: { datasets: [] }, plugins: [solarBands],
  options: {
    animation: false, parsing: false,
    interaction: { mode: "nearestXPerDataset", intersect: false },
    plugins: {
      legend: { labels: { color: "#4a6080" } },
      tooltip: {
        enabled: false,
        external: function({ chart, tooltip }) {
          let el = document.getElementById('chartjs-tt');
          if (!el) {
            el = document.createElement('div');
            el.id = 'chartjs-tt';
            el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
            chart.canvas.parentNode.style.position = 'relative';
            chart.canvas.parentNode.appendChild(el);
          }
          if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
          const title = (tooltip.title || [])[0] || '';
          let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
          for (const item of (tooltip.dataPoints || [])) {
            const raw = item.raw;
            if (!raw || raw._parityHidden) continue;
            if (raw._parity) {
              const temp = raw._parityTemp != null ? raw._parityTemp.toFixed(1) + '\\u00b0F' : '';
              const lbl = '\\u2696\\ufe0f Parity' + (temp ? ': ' + temp : '');
              html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:#b06ed0;border:1px solid #b06ed0;flex-shrink:0;"></span><span style="color:#b06ed0;font-weight:bold;">' + lbl + '</span></div>';
              continue;
            }
            if (raw.y == null) continue;
            const color = item.dataset.borderColor || '#ccc';
            const lbl = (item.dataset.label || '') + ': ' + Math.abs(raw.y).toFixed(1) + '\\u00b0F';
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:' + color + ';border:1px solid ' + color + ';flex-shrink:0;"></span><span>' + lbl + '</span></div>';
          }
          const sp = solar && tooltip.dataPoints && tooltip.dataPoints.length ? solarAt(tooltip.dataPoints[0].parsed.x) : null;
          if (sp) {
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:#f2a600;border:1px solid #f2a600;flex-shrink:0;"></span><span>Sunlight: ' + Math.round(100 * sp.w / solar.max_w) + '% of peak</span></div>';
          }
          el.innerHTML = html;
          el.style.display = 'block';
          const pw = chart.canvas.parentNode.offsetWidth;
          const tw = el.offsetWidth || 160;
          el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
          el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
        }
      }
    },
    scales: {
      x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" }, ticks: { color: "#7a90a8", maxTicksLimit: 25 }, grid: { color: "#e8eef4" } },
      y: { ticks: { color: "#7a90a8", callback: v => (+v).toFixed(1) + "\\u00b0F" }, grid: { color: "#e8eef4" } }
    }
  }
});

function fmtBytes(n) {
  return n >= 1048576 ? (n/1048576).toFixed(1) + ' MB'
       : n >= 1024    ? (n/1024).toFixed(1) + ' KB'
       :                n + ' B';
}
async function fetchJSONBytes(url) {
  try {
    const r = await fetch(url);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const cl = r.headers.get('content-length');
    const text = await r.text();
    const bytes = cl !== null ? parseInt(cl) : new TextEncoder().encode(text).length;
    const data = JSON.parse(text);
    clearNetworkError();
    return { data, bytes };
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
async function loadChart() {
  let totalBytes = 0;
  if (mode === "recent") {
    const xMax = new Date(Date.now() + offsetMs);
    const xMin = new Date(xMax - rangeDays * 86400000);
    const params = `start=${localISO(xMin)}&end=${localISO(xMax)}&bucket_minutes=${getBucket()}`;
    const [hist, evts] = await Promise.all([
      fetchJSONBytes(`/api/history?${params}`),
      fetchJSONBytes(`/api/events?start=${localISO(xMin)}&end=${localISO(xMax)}&limit=200`),
    ]);
    totalBytes = hist.bytes + evts.bytes + await loadSolar(xMin, xMax);
    chart.data.datasets = buildSensorDatasets(hist.data, evts.data, false);
    chart.options.scales.x.min = xMin;
    chart.options.scales.x.max = xMax;
    if (rangeDays === 0.125) {
      chart.options.scales.x.time.unit = "minute";
      chart.options.scales.x.ticks.stepSize = 30;
    } else if (rangeDays === 1) {
      chart.options.scales.x.time.unit = "hour";
      chart.options.scales.x.ticks.stepSize = 1;
    } else {
      chart.options.scales.x.time.unit = "day";
      chart.options.scales.x.ticks.stepSize = 1;
    }
    const peek = await fetchJSON(`/api/history?end=${localISO(xMin)}&limit=1&bucket_minutes=${getBucket()}`);
    document.getElementById('btn-prev').disabled = peek.length === 0;
    document.getElementById('btn-next').disabled = offsetMs >= 0;
  } else if (mode === "month") {
    solar = null; renderSolarKey(activeModes.has('solar') ? '· shown for recent ranges and single days, not month overlays' : '');
    const { data, bytes } = await fetchJSONBytes(`/api/history/month?month=${activeMonth}&bucket_minutes=${getBucket()}`);
    totalBytes = bytes;
    chart.data.datasets = buildSensorDatasets(data, [], true);
    const xMin = new Date(2000, activeMonth - 1, 1);
    const xMax = new Date(2000, activeMonth, 0, 23, 59, 59);
    chart.options.scales.x.min = xMin;
    chart.options.scales.x.max = xMax;
    chart.options.scales.x.time.unit = "day";
  } else if (mode === "day" && activeDay) {
    const { year, month, day } = activeDay;
    const xMin = new Date(year, month - 1, day, 0, 0, 0);
    const xMax = new Date(year, month - 1, day, 23, 59, 59);
    const [hist, evts] = await Promise.all([
      fetchJSONBytes(`/api/history?start=${localISO(xMin)}&end=${localISO(xMax)}&bucket_minutes=${getBucket()}`),
      fetchJSONBytes(`/api/events?start=${localISO(xMin)}&end=${localISO(xMax)}&limit=200`),
    ]);
    totalBytes = hist.bytes + evts.bytes + await loadSolar(xMin, xMax);
    chart.data.datasets = buildSensorDatasets(hist.data, evts.data, false);
    chart.options.scales.x.min = xMin;
    chart.options.scales.x.max = xMax;
    chart.options.scales.x.time.unit = "hour";
    chart.options.scales.x.ticks.stepSize = 1;
  } else {
    solar = null; renderSolarKey(activeModes.has('solar') ? '· shown for recent ranges and single days, not month overlays' : '');
    const { data, bytes } = await fetchJSONBytes(`/api/history/year?bucket_minutes=${getBucket()}`);
    totalBytes = bytes;
    chart.data.datasets = buildSensorDatasets(data, [], true);
    chart.options.scales.x.min = new Date(2000, 0, 1);
    chart.options.scales.x.max = new Date(2000, 11, 31, 23, 59, 59);
    chart.options.scales.x.time.unit = "month";
  }
  document.getElementById('resp-size').textContent = fmtBytes(totalBytes);
  chart.update();
}
async function populateYears() {
  const years = await fetchJSON("/api/history/years");
  const sel = document.getElementById('day-year');
  const now = new Date();
  // Pre-fill controls with today if not already set
  if (!document.getElementById('day-day').value) {
    document.getElementById('day-month').value = now.getMonth() + 1;
    document.getElementById('day-day').value = now.getDate();
  }
  const cur = sel.value || String(now.getFullYear());
  sel.innerHTML = years.map(y => `<option value="${y}"${String(y) === cur ? ' selected' : ''}>${y}</option>`).join('');
}
loadColors().then(() => { populateYears(); loadChart(); });
setInterval(() => { if (mode !== "day") loadColors().then(loadChart); }, 30000);
</script>
</body>
</html>"""


@app.get("/chart/temperature")
def chart_temperature():
    return Response(_TEMP_PAGE, mimetype="text/html")


_TYPICAL_DAY_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Typical Temperature Day &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .res-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; }
    .res-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .res-row select { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
    #resp-size { font-size: .72rem; color: #4a6080; }
  </style>
</head>
<body>
  <h1>Typical Temperature Day</h1>
  <div class="res-row">
    <label for="res">Resolution</label>
    <select id="res" onchange="resolution=this.value; loadChart()">
      <option value="low">Low</option>
      <option value="medium">Medium</option>
      <option value="max">Max</option>
    </select>
    <span id="resp-size"></span>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Sensors</div>
    <div class="range-btns" id="sensor-btns">
      <button onclick="toggleSensor('outside-shade', this)" id="btn-outside-shade">Outside (shade)</button>
      <button onclick="toggleSensor('indoor-avg', this)" id="btn-indoor-avg">Indoor average</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Range</div>
    <div class="range-btns" id="range-btns">
      <button onclick="setRange('days', 7, this)">Last 7 Days</button>
      <button onclick="setRange('days', 30, this)">Last 30 Days</button>
      <button onclick="setRange('all', null, this)" id="btn-all-time">All Time</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">By Month</div>
    <div class="range-btns" id="month-btns">
      <button onclick="setRange('month', 1, this)">Jan</button>
      <button onclick="setRange('month', 2, this)">Feb</button>
      <button onclick="setRange('month', 3, this)">Mar</button>
      <button onclick="setRange('month', 4, this)">Apr</button>
      <button onclick="setRange('month', 5, this)">May</button>
      <button onclick="setRange('month', 6, this)">Jun</button>
      <button onclick="setRange('month', 7, this)">Jul</button>
      <button onclick="setRange('month', 8, this)">Aug</button>
      <button onclick="setRange('month', 9, this)">Sep</button>
      <button onclick="setRange('month', 10, this)">Oct</button>
      <button onclick="setRange('month', 11, this)">Nov</button>
      <button onclick="setRange('month', 12, this)">Dec</button>
    </div>
  </div>
  <div class="chart-wrap"><h2 id="chart-title">Typical Day &mdash; All Time</h2><canvas id="chart" height="120"></canvas></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url) {
  try {
    const r = await fetch(url);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
async function fetchJSONBytes(url) {
  try {
    const r = await fetch(url);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const cl = r.headers.get('content-length');
    const text = await r.text();
    const bytes = cl !== null ? parseInt(cl) : new TextEncoder().encode(text).length;
    const data = JSON.parse(text);
    clearNetworkError();
    return { data, bytes };
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400","#8e44ad","#27ae60","#2980b9","#e74c3c","#f39c12"];
const colorMap = {};
function labelColor(lbl) { return colorMap[lbl] ?? COLORS[0]; }
const SENSOR_COLORS = { 'outside-sun': '#e07820', 'outside-shade': '#2e7dd4', 'indoor-avg': '#2a9d6e' };
function modeColor(m) { return SENSOR_COLORS[m] ?? colorMap[m] ?? COLORS[0]; }
function hexToRgb(hex) { return [parseInt(hex.slice(1,3),16),parseInt(hex.slice(3,5),16),parseInt(hex.slice(5,7),16)]; }
function applyBtnColor(btn, color, active) {
  const [r,g,b] = hexToRgb(color);
  if (active) {
    btn.style.background = color; btn.style.borderColor = color; btn.style.color = '#fff';
  } else {
    btn.style.background = `rgba(${r},${g},${b},0.06)`;
    btn.style.borderColor = `rgba(${r},${g},${b},0.2)`;
    btn.style.color = '#7a90a8';
  }
}
const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
const isLocal = /^192\\.168\\./.test(location.hostname) || /\\.local$/.test(location.hostname);
let resolution = isLocal ? "max" : isMobile ? "low" : "medium";
document.getElementById("res").value = resolution;
const BUCKETS = { low: 30, medium: 10, max: 5 };
function getBucket() { return BUCKETS[resolution]; }

const activeModes = new Set(['outside-shade', 'indoor-avg']);
function toggleSensor(key, btn) {
  if (activeModes.has(key)) { activeModes.delete(key); } else { activeModes.add(key); }
  applyBtnColor(btn, modeColor(key), activeModes.has(key));
  loadChart();
}

function isIndoorLabel(l) {
  const lo = l.toLowerCase();
  return lo.startsWith('indoor-') || lo.startsWith('inside-');
}

let currentRange = { type: 'all', value: null };
const MONTH_NAMES = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

function setRange(type, value, clickedBtn) {
  currentRange = { type, value };
  document.querySelectorAll('#range-btns button, #month-btns button').forEach(b => b.classList.remove('active'));
  clickedBtn.classList.add('active');
  const label = type === 'month' ? MONTH_NAMES[value - 1] : (type === 'days' ? `Last ${value} Days` : 'All Time');
  document.getElementById('chart-title').textContent = 'Typical Day \\u2014 ' + label;
  loadChart();
}

function buildTypicalDatasets(data) {
  const allLabels = [...new Set(data.map(r => r.label).filter(Boolean))];
  const indoorLabels = allLabels.filter(isIndoorLabel);
  const datasets = [];
  function toDate(ts) { return new Date(ts.replace(' ', 'T')); }

  if (activeModes.has('outside-sun')) {
    const lbl = allLabels.find(l => l.toLowerCase().replace(/[_\\s]/g,'-') === 'outside-shade-east');
    if (lbl) {
      const pts = data.filter(r => r.label === lbl).map(r => ({ x: toDate(r.ts), y: r.temp_f })).sort((a,b)=>a.x-b.x);
      datasets.push({ label: 'Outside (east)', data: pts, borderColor: '#e07820',
        backgroundColor: 'transparent', borderWidth: 2, pointRadius: 0, tension: 0 });
    }
  }

  if (activeModes.has('outside-shade')) {
    const lbl = allLabels.find(l => l.toLowerCase().replace(/[_\\s]/g,'-') === 'outside-shade');
    if (lbl) {
      const pts = data.filter(r => r.label === lbl).map(r => ({ x: toDate(r.ts), y: r.temp_f })).sort((a,b)=>a.x-b.x);
      datasets.push({ label: 'Outside (shade)', data: pts, borderColor: '#2e7dd4',
        backgroundColor: 'transparent', borderWidth: 2, pointRadius: 0, tension: 0 });
    }
  }

  if (activeModes.has('indoor-avg') && indoorLabels.length > 0) {
    const tsMap = {};
    for (const row of data) {
      if (!indoorLabels.includes(row.label) || row.temp_f == null) continue;
      (tsMap[row.ts] ??= []).push(row.temp_f);
    }
    const pts = Object.entries(tsMap)
      .map(([ts, vals]) => ({ x: toDate(ts), y: vals.reduce((a,b)=>a+b,0)/vals.length }))
      .sort((a,b) => a.x - b.x);
    datasets.push({ label: 'Indoor average', data: pts, borderColor: '#2a9d6e',
      backgroundColor: 'transparent', borderWidth: 2, pointRadius: 0, tension: 0 });
  }

  indoorLabels.sort().forEach(lbl => {
    if (!activeModes.has(lbl)) return;
    const color = labelColor(lbl);
    const pts = data.filter(r => r.label === lbl).map(r => ({ x: toDate(r.ts), y: r.temp_f })).sort((a,b)=>a.x-b.x);
    datasets.push({ label: lbl, data: pts, borderColor: color,
      backgroundColor: 'transparent', borderWidth: 1.5, pointRadius: 0, tension: 0 });
  });

  return datasets;
}

Chart.Interaction.modes.nearestXPerDataset = function(chart, e, options, useFinalPosition) {
  const pos = Chart.helpers.getRelativePosition(e, chart);
  const items = [];
  chart.data.datasets.forEach((_, datasetIndex) => {
    if (!chart.isDatasetVisible(datasetIndex)) return;
    const meta = chart.getDatasetMeta(datasetIndex);
    let nearest = null, nearestDist = Infinity;
    meta.data.forEach((element, index) => {
      const { x } = element.getProps(['x'], useFinalPosition);
      const dist = Math.abs(x - pos.x);
      if (dist < nearestDist) { nearestDist = dist; nearest = { element, datasetIndex, index }; }
    });
    if (nearest) items.push(nearest);
  });
  return items;
};

const chart = new Chart(document.getElementById("chart"), {
  type: "line", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "nearestXPerDataset", intersect: false },
    plugins: {
      legend: { labels: { color: "#4a6080" } },
      tooltip: {
        enabled: false,
        external: function({ chart, tooltip }) {
          let el = document.getElementById('chartjs-tt');
          if (!el) {
            el = document.createElement('div');
            el.id = 'chartjs-tt';
            el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
            chart.canvas.parentNode.style.position = 'relative';
            chart.canvas.parentNode.appendChild(el);
          }
          if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
          const title = (tooltip.title || [])[0] || '';
          let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
          for (const item of (tooltip.dataPoints || [])) {
            const raw = item.raw;
            if (!raw || raw.y == null) continue;
            const color = item.dataset.borderColor || '#ccc';
            const lbl = (item.dataset.label || '') + ': ' + raw.y.toFixed(1) + '\\u00b0F';
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:' + color + ';border:1px solid ' + color + ';flex-shrink:0;"></span><span>' + lbl + '</span></div>';
          }
          el.innerHTML = html;
          el.style.display = 'block';
          const pw = chart.canvas.parentNode.offsetWidth;
          const tw = el.offsetWidth || 160;
          el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
          el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
        }
      }
    },
    scales: {
      x: { type: "time",
           time: { unit: "hour", stepSize: 2, tooltipFormat: "h:mm a", displayFormats: { hour: "h a" } },
           ticks: { color: "#7a90a8", maxTicksLimit: 13 },
           grid: { color: "#e8eef4" },
           min: new Date(2000, 0, 1, 0, 0, 0),
           max: new Date(2000, 0, 1, 23, 59, 59) },
      y: { ticks: { color: "#7a90a8", callback: v => (+v).toFixed(1) + "\\u00b0F" }, grid: { color: "#e8eef4" } }
    }
  }
});

function fmtBytes(n) {
  return n >= 1048576 ? (n/1048576).toFixed(1) + ' MB'
       : n >= 1024    ? (n/1024).toFixed(1) + ' KB'
       :                n + ' B';
}

async function loadChart() {
  let url = `/api/history/typical-day?bucket_minutes=${getBucket()}`;
  if (currentRange.type === 'days') url += `&range_type=days&days=${currentRange.value}`;
  else if (currentRange.type === 'month') url += `&range_type=month&month=${currentRange.value}`;
  else url += '&range_type=all';
  const { data, bytes } = await fetchJSONBytes(url);
  chart.data.datasets = buildTypicalDatasets(data);
  document.getElementById('resp-size').textContent = fmtBytes(bytes);
  chart.update();
}

async function loadColors() {
  const data = await fetchJSON("/api/current");
  const reservedColors = new Set(Object.values(SENSOR_COLORS));
  const roomColors = COLORS.filter(c => !reservedColors.has(c));
  data.map(s => s.label).filter(Boolean).sort()
    .forEach((lbl, i) => { colorMap[lbl] = roomColors[i % roomColors.length]; });
  const indoorLabels = data.map(s => s.label).filter(l => l && isIndoorLabel(l)).sort();
  const sensorBtns = document.getElementById('sensor-btns');
  const existingRoomBtns = [...sensorBtns.querySelectorAll('button[data-room]')];
  const existing = existingRoomBtns.map(b => b.dataset.room);
  if (JSON.stringify(existing) !== JSON.stringify(indoorLabels)) {
    existingRoomBtns.forEach(b => b.remove());
    indoorLabels.forEach(lbl => {
      const btn = document.createElement('button');
      btn.dataset.room = lbl;
      btn.textContent = lbl.replace(/^in(door|side)-/i, '').split('-').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
      btn.onclick = () => toggleSensor(lbl, btn);
      if (activeModes.has(lbl)) btn.classList.add('active');
      sensorBtns.appendChild(btn);
      applyBtnColor(btn, modeColor(lbl), activeModes.has(lbl));
    });
  } else {
    existingRoomBtns.forEach(b => applyBtnColor(b, modeColor(b.dataset.room), activeModes.has(b.dataset.room)));
  }
  [['btn-outside-shade','outside-shade'],['btn-indoor-avg','indoor-avg']].forEach(([id,m]) => {
    const btn = document.getElementById(id);
    if (btn) applyBtnColor(btn, modeColor(m), activeModes.has(m));
  });
}

document.getElementById('btn-all-time').classList.add('active');
loadColors().then(loadChart);
setInterval(() => loadColors().then(loadChart), 30000);
</script>
</body>
</html>"""


@app.get("/chart/typical-day")
def chart_typical_day():
    return Response(_TYPICAL_DAY_PAGE, mimetype="text/html")


@app.get("/chart/humidity")
def chart_humidity():
    return _chart_page(
        "Humidity",
        '<div class="chart-wrap"><h2>Humidity (%)</h2><canvas id="chart" height="120"></canvas></div>',
        """
const chart = new Chart(document.getElementById("chart"), {
  type: "line", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "index", intersect: false },
    plugins: { legend: { labels: { color: "#4a6080" } } },
    scales: {
      x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" }, ticks: { color: "#7a90a8", maxTicksLimit: 8 }, grid: { color: "#e8eef4" } },
      y: { ticks: { color: "#7a90a8", callback: v => v + "%" }, grid: { color: "#e8eef4" } }
    }
  }
});
async function loadChart() {
""" + _HISTORY_FETCH + """
  const byLabel = {};
  for (const row of data) (byLabel[row.label] ??= []).push({ x: new Date(row.ts), y: row.humidity });
  for (const pts of Object.values(byLabel)) pts.sort((a,b) => a.x - b.x);
  chart.data.datasets = Object.keys(byLabel).sort().map(lbl => ({
    label: lbl, data: byLabel[lbl], borderColor: labelColor(lbl),
    backgroundColor: "transparent", borderWidth: 1.5, pointRadius: 0, tension: 0,
  }));
""" + _AXIS_UPDATE + """
}""",
    )


_ENERGY_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Energy Usage &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .range-btns button:disabled { opacity: 0.3; cursor: default; pointer-events: none; }
    .res-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; }
    .res-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .res-row select { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
    .cost-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; flex-wrap: wrap; }
    .cost-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .cost-row input[type=number] { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; width: 110px; }
    .cost-row button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; font-size: .85rem; font-weight: 500; cursor: pointer; transition: all .15s; }
    .cost-row button:disabled { opacity: 0.4; cursor: default; pointer-events: none; }
    .cost-row button.active { background: #2e7dd4; color: #fff; border-color: #2e7dd4; }
    .stats-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); overflow-x: auto; }
    .stats-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .stats-table { border-collapse: collapse; width: 100%; font-size: .85rem; }
    .stats-table th { color: #7a90a8; font-weight: 600; font-size: .72rem; text-transform: uppercase; letter-spacing: .06em; border-bottom: 2px solid #e8eef4; padding: .4rem .7rem; text-align: left; white-space: nowrap; }
    .stats-table td { padding: .45rem .7rem; border-bottom: 1px solid #f0f4f8; color: #1a2535; white-space: nowrap; }
    .stats-table tr:last-child td { border-bottom: none; }
    .stats-table td.device-cell { font-weight: 600; }
    .stats-table td.on-cell { color: #2a9d6e; }
    .stats-table td.off-cell { color: #7a90a8; }
  </style>
</head>
<body>
  <h1>Energy Usage</h1>
  <div class="res-row">
    <label for="res">Resolution</label>
    <select id="res" onchange="resolution=this.value; loadChart()">
      <option value="low">Low</option>
      <option value="medium">Medium</option>
      <option value="max">Max</option>
    </select>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Devices</div>
    <div class="range-btns" id="device-btns"></div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Most Recent</div>
    <div class="range-btns" id="recent-btns">
      <button id="btn-prev" onclick="shiftView(-1)">&#8592;</button>
      <button onclick="setRange(0.125)" data-days="0.125">3h</button>
      <button onclick="setRange(1)" data-days="1" class="active">24h</button>
      <button onclick="setRange(3)" data-days="3">3d</button>
      <button onclick="setRange(7)" data-days="7">7d</button>
      <button onclick="setRange(30)" data-days="30">30d</button>
      <button id="btn-next" onclick="shiftView(1)" disabled>&#8594;</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">By Month</div>
    <div class="range-btns" id="month-btns">
      <button onclick="setAllMonths()">All Months</button>
      <button onclick="setMonth(1)">Jan</button>
      <button onclick="setMonth(2)">Feb</button>
      <button onclick="setMonth(3)">Mar</button>
      <button onclick="setMonth(4)">Apr</button>
      <button onclick="setMonth(5)">May</button>
      <button onclick="setMonth(6)">Jun</button>
      <button onclick="setMonth(7)">Jul</button>
      <button onclick="setMonth(8)">Aug</button>
      <button onclick="setMonth(9)">Sep</button>
      <button onclick="setMonth(10)">Oct</button>
      <button onclick="setMonth(11)">Nov</button>
      <button onclick="setMonth(12)">Dec</button>
    </div>
  </div>
  <div class="chart-wrap"><h2>Power (W)</h2><canvas id="chart-watts" height="120"></canvas></div>
  <div id="stats-wrap" class="stats-wrap" style="display:none;">
    <h2>Interval Summary</h2>
    <table class="stats-table" id="stats-table">
      <thead><tr id="stats-thead"></tr></thead>
      <tbody id="stats-tbody"></tbody>
    </table>
  </div>
  <div class="cost-row">
    <label for="cost-rate">Electricity cost ($/kWh)</label>
    <input type="number" id="cost-rate" min="0" step="0.001" placeholder="e.g. 0.12" oninput="onCostChange()">
    <button id="cost-toggle" onclick="toggleCostMode()" disabled>Show $</button>
  </div>
  <div class="chart-wrap"><h2 id="daily-chart-title">Daily Energy (kWh) &mdash; device accumulator</h2><canvas id="chart-daily" height="80"></canvas></div>
  <div class="chart-wrap"><h2>Daily On-Time (hours)</h2><canvas id="chart-ontime" height="80"></canvas></div>
  <div class="chart-wrap"><h2>Billed Energy per Month (kWh) &mdash; electric bills</h2>
    <div id="billed-msg" style="font-size:.85rem;color:#7a90a8;"></div>
    <canvas id="chart-billed" height="80"></canvas></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400","#8e44ad","#27ae60","#2980b9","#e74c3c","#f39c12"];
const colorMap = {};
const hiddenDevices = new Set();
let mode = "recent", rangeDays = 1, activeMonth = null, offsetMs = 0;
let showCost = false, lastDailyRaw = [], lastStatsRaw = [], dailyXMin = null, dailyXMax = null, dailyXUnit = "day";
const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
const isLocal = /^192\\.168\\./.test(location.hostname) || /\\.local$/.test(location.hostname);
let resolution = isLocal ? "max" : isMobile ? "low" : "medium";
document.getElementById("res").value = resolution;
const BUCKETS = {
  recent: {
    low:    {0.125:10, 1:30,  3:60,  7:120, 30:360},
    medium: {0.125:3,  1:10,  3:20,  7:30,  30:60 },
    max:    {0.125:1,  1:2,   3:5,   7:10,  30:20 },
  },
  month:  { low: 240, medium: 60, max: 10 },
  year:   { low: 1440, medium: 360, max: 60 },
};
function getBucket() {
  if (mode === "recent") return BUCKETS.recent[resolution][rangeDays] || 60;
  return BUCKETS[mode][resolution];
}
function localISO(d) {
  // Absolute instant (UTC, "Z"); the server converts it to its own local time.
  return d.toISOString();
}
function hexToRgb(hex) { return [parseInt(hex.slice(1,3),16), parseInt(hex.slice(3,5),16), parseInt(hex.slice(5,7),16)]; }
function applyBtnColor(btn, color, active) {
  const [r,g,b] = hexToRgb(color);
  if (active) {
    btn.style.background = color; btn.style.borderColor = color; btn.style.color = '#fff';
  } else {
    btn.style.background = `rgba(${r},${g},${b},0.06)`;
    btn.style.borderColor = `rgba(${r},${g},${b},0.2)`;
    btn.style.color = '#7a90a8';
  }
}
function toggleDevice(device, btn) {
  if (hiddenDevices.has(device)) { hiddenDevices.delete(device); }
  else { hiddenDevices.add(device); }
  const active = !hiddenDevices.has(device);
  applyBtnColor(btn, colorMap[device] || COLORS[0], active);
  for (const ch of [wattsChart, dailyChart, onTimeChart]) {
    ch.data.datasets.forEach((ds, i) => ch.setDatasetVisibility(i, !hiddenDevices.has(ds.device)));
    ch.update();
  }
}
function updateDeviceButtons(devices) {
  const container = document.getElementById('device-btns');
  for (const dev of devices) {
    let btn = document.getElementById('dev-btn-' + dev);
    if (!btn) {
      btn = document.createElement('button');
      btn.id = 'dev-btn-' + dev;
      btn.textContent = dev;
      btn.onclick = () => toggleDevice(dev, btn);
      container.appendChild(btn);
    }
    applyBtnColor(btn, colorMap[dev] || COLORS[0], !hiddenDevices.has(dev));
  }
}
function shiftView(dir) {
  offsetMs += dir * rangeDays * 86400000;
  if (offsetMs > 0) offsetMs = 0;
  loadChart();
}
function setRange(days) {
  mode = "recent"; rangeDays = days; offsetMs = 0;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b =>
    b.classList.toggle("active", parseFloat(b.dataset.days) === days));
  document.querySelectorAll("#month-btns button").forEach(b => b.classList.remove("active"));
  loadChart();
}
function setAllMonths() {
  mode = "year";
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) => b.classList.toggle("active", i === 0));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  loadChart();
}
function setMonth(m) {
  mode = "month"; activeMonth = m;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) => b.classList.toggle("active", i === m));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  loadChart();
}
const wattsChart = new Chart(document.getElementById("chart-watts"), {
  type: "line", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: {
        enabled: false,
        external: function({ chart, tooltip }) {
          let el = document.getElementById('chartjs-tt');
          if (!el) {
            el = document.createElement('div');
            el.id = 'chartjs-tt';
            el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
            chart.canvas.parentNode.style.position = 'relative';
            chart.canvas.parentNode.appendChild(el);
          }
          if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
          const title = (tooltip.title || [])[0] || '';
          let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
          for (const item of (tooltip.dataPoints || [])) {
            if (item.raw == null || item.raw.y == null) continue;
            const color = item.dataset.borderColor || '#ccc';
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:' + color + ';border:1px solid ' + color + ';flex-shrink:0;"></span><span>' + (item.dataset.label || '') + ': ' + item.raw.y.toFixed(1) + ' W</span></div>';
          }
          el.innerHTML = html;
          el.style.display = 'block';
          const pw = chart.canvas.parentNode.offsetWidth;
          const tw = el.offsetWidth || 160;
          el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
          el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
        }
      }
    },
    scales: {
      x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" }, ticks: { color: "#7a90a8", maxTicksLimit: 8 }, grid: { color: "#e8eef4" } },
      y: { min: 0, ticks: { color: "#7a90a8", callback: v => v + " W" }, grid: { color: "#e8eef4" } }
    }
  }
});
const dailyChart = new Chart(document.getElementById("chart-daily"), {
  type: "bar", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: {
        enabled: false,
        external: function({ chart, tooltip }) {
          let el = document.getElementById('chartjs-tt-daily');
          if (!el) {
            el = document.createElement('div');
            el.id = 'chartjs-tt-daily';
            el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
            chart.canvas.parentNode.style.position = 'relative';
            chart.canvas.parentNode.appendChild(el);
          }
          if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
          const title = (tooltip.title || [])[0] || '';
          let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
          for (const item of (tooltip.dataPoints || [])) {
            if (item.raw == null || item.raw.y == null) continue;
            const color = item.dataset.backgroundColor || '#ccc';
            const rate = parseFloat(document.getElementById('cost-rate').value) || 0;
            const useCost = showCost && rate > 0;
            const valStr = useCost ? '$' + item.raw.y.toFixed(2) : item.raw.y.toFixed(3) + ' kWh';
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:' + color + ';flex-shrink:0;"></span><span>' + (item.dataset.label || '') + ': ' + valStr + '</span></div>';
          }
          el.innerHTML = html;
          el.style.display = 'block';
          const pw = chart.canvas.parentNode.offsetWidth;
          const tw = el.offsetWidth || 160;
          el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
          el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
        }
      }
    },
    scales: {
      x: { type: "time", time: { unit: "day", tooltipFormat: "MMM d, yyyy" }, ticks: { color: "#7a90a8", maxTicksLimit: 14 }, grid: { color: "#e8eef4" } },
      y: { min: 0, ticks: { color: "#7a90a8", callback: v => v + " kWh" }, grid: { color: "#e8eef4" } }
    }
  }
});
const onTimeChart = new Chart(document.getElementById("chart-ontime"), {
  type: "bar", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: {
        enabled: false,
        external: function({ chart, tooltip }) {
          let el = document.getElementById('chartjs-tt-ontime');
          if (!el) {
            el = document.createElement('div');
            el.id = 'chartjs-tt-ontime';
            el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
            chart.canvas.parentNode.style.position = 'relative';
            chart.canvas.parentNode.appendChild(el);
          }
          if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
          const title = (tooltip.title || [])[0] || '';
          let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
          for (const item of (tooltip.dataPoints || [])) {
            if (item.raw == null || item.raw.y == null) continue;
            const color = item.dataset.backgroundColor || '#ccc';
            const h = Math.floor(item.raw.y);
            const m = Math.round((item.raw.y - h) * 60);
            const valStr = h > 0 ? `${h}h ${m}m` : `${m}m`;
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:' + color + ';flex-shrink:0;"></span><span>' + (item.dataset.label || '') + ': ' + valStr + '</span></div>';
          }
          el.innerHTML = html;
          el.style.display = 'block';
          const pw = chart.canvas.parentNode.offsetWidth;
          const tw = el.offsetWidth || 160;
          el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
          el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
        }
      }
    },
    scales: {
      x: { type: "time", time: { unit: "day", tooltipFormat: "MMM d, yyyy" }, ticks: { color: "#7a90a8", maxTicksLimit: 14 }, grid: { color: "#e8eef4" } },
      y: { min: 0, max: 24, ticks: { color: "#7a90a8", callback: v => v + "h" }, grid: { color: "#e8eef4" } }
    }
  }
});
function buildDatasets(data) {
  const byKey = {};
  const yearMode = mode !== "recent";
  for (const row of data) {
    if (row.label == null) continue;
    const key = yearMode && row.year ? row.label + " (" + row.year + ")" : row.label;
    if (!byKey[key]) byKey[key] = { device: row.label, points: [] };
    byKey[key].points.push({ x: new Date(row.ts), y: row.watts });
  }
  const keys = Object.keys(byKey).sort();
  const devices = [...new Set(keys.map(k => byKey[k].device))].sort();
  devices.forEach((dev, i) => { colorMap[dev] = COLORS[i % COLORS.length]; });
  updateDeviceButtons(devices);
  return keys.map(k => ({
    label: k, device: byKey[k].device, data: byKey[k].points,
    borderColor: colorMap[byKey[k].device], backgroundColor: "transparent",
    borderWidth: 1.5, pointRadius: 0, tension: 0,
  }));
}
function buildDailyDatasets(daily, costRate) {
  const byDevice = {};
  for (const row of daily) {
    if (row.label == null) continue;
    const y = costRate ? row.kwh * costRate : row.kwh;
    (byDevice[row.label] ??= []).push({ x: new Date(row.date), y });
  }
  return Object.keys(byDevice).sort().map(dev => ({
    label: dev, device: dev, data: byDevice[dev],
    backgroundColor: colorMap[dev] || COLORS[0],
    borderWidth: 0,
  }));
}
function onCostChange() {
  const val = parseFloat(document.getElementById('cost-rate').value);
  const btn = document.getElementById('cost-toggle');
  const valid = val > 0;
  btn.disabled = !valid;
  if (!valid && showCost) { showCost = false; btn.textContent = 'Show $'; btn.classList.remove('active'); }
  if (lastDailyRaw.length) renderDailyChart();
  renderStatsTable();
}
function toggleCostMode() {
  showCost = !showCost;
  const btn = document.getElementById('cost-toggle');
  btn.textContent = showCost ? 'Show kWh' : 'Show $';
  btn.classList.toggle('active', showCost);
  renderDailyChart();
  renderStatsTable();
}
function renderDailyChart() {
  const rate = parseFloat(document.getElementById('cost-rate').value) || 0;
  const useCost = showCost && rate > 0;
  document.getElementById('daily-chart-title').textContent =
    (useCost ? 'Daily Cost ($)' : 'Daily Energy (kWh)') + ' — device accumulator';
  dailyChart.data.datasets = buildDailyDatasets(lastDailyRaw, useCost ? rate : null);
  dailyChart.data.datasets.forEach((ds, i) =>
    dailyChart.setDatasetVisibility(i, !hiddenDevices.has(ds.device)));
  dailyChart.options.scales.x.min = dailyXMin;
  dailyChart.options.scales.x.max = dailyXMax;
  dailyChart.options.scales.x.time.unit = dailyXUnit;
  dailyChart.options.scales.y.ticks.callback = useCost ? v => '$' + v.toFixed(2) : v => v + ' kWh';
  dailyChart.update();
}
let lastOnTimeRaw = [];
function buildOnTimeDatasets(ontime) {
  const byDevice = {};
  for (const row of ontime) {
    if (row.label == null) continue;
    (byDevice[row.label] ??= []).push({ x: new Date(row.date), y: row.on_hours });
  }
  return Object.keys(byDevice).sort().map(dev => ({
    label: dev, device: dev, data: byDevice[dev],
    backgroundColor: colorMap[dev] || COLORS[0],
    borderWidth: 0,
  }));
}
function renderOnTimeChart(xMin, xMax, xUnit) {
  onTimeChart.data.datasets = buildOnTimeDatasets(lastOnTimeRaw);
  onTimeChart.data.datasets.forEach((ds, i) =>
    onTimeChart.setDatasetVisibility(i, !hiddenDevices.has(ds.device)));
  onTimeChart.options.scales.x.min = xMin;
  onTimeChart.options.scales.x.max = xMax;
  onTimeChart.options.scales.x.time.unit = xUnit || "day";
  onTimeChart.update();
}
function fmtHours(h) {
  if (h == null) return '—';
  const hrs = Math.floor(h), mins = Math.round((h - hrs) * 60);
  return hrs > 0 ? `${hrs}h ${mins}m` : `${mins}m`;
}
function renderStatsTable() {
  const wrap = document.getElementById('stats-wrap');
  if (!lastStatsRaw.length) { wrap.style.display = 'none'; return; }
  const rate = parseFloat(document.getElementById('cost-rate').value) || 0;
  const showRate = rate > 0;
  const thead = document.getElementById('stats-thead');
  const tbody = document.getElementById('stats-tbody');
  const costCols = showRate ? '<th>Cost/hr (on)</th><th>Cost/hr (off)</th><th>Total Cost</th>' : '';
  thead.innerHTML = `<th>Device</th><th>On Time</th><th>Off Time</th><th>Avg W (on)</th><th>Avg W (off)</th>${costCols}`;
  tbody.innerHTML = '';
  for (const row of lastStatsRaw) {
    const costOnStr  = showRate && row.avg_watts_on  != null ? '$' + (row.avg_watts_on  / 1000 * rate).toFixed(4) : '';
    const costOffStr = showRate && row.avg_watts_off != null ? '$' + (row.avg_watts_off / 1000 * rate).toFixed(4) : '';
    const totalCost = showRate
      ? ((row.on_hours  != null && row.avg_watts_on  != null ? row.on_hours  * row.avg_watts_on  : 0)
       + (row.off_hours != null && row.avg_watts_off != null ? row.off_hours * row.avg_watts_off : 0))
        / 1000 * rate
      : null;
    const totalCostStr = totalCost != null ? '$' + totalCost.toFixed(2) : '—';
    const costCells = showRate ? `<td class="on-cell">${costOnStr || '—'}</td><td class="off-cell">${costOffStr || '—'}</td><td><strong>${totalCostStr}</strong></td>` : '';
    const dot = colorMap[row.label] ? `<span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${colorMap[row.label]};margin-right:5px;vertical-align:middle;"></span>` : '';
    tbody.innerHTML += `<tr>
      <td class="device-cell">${dot}${row.label}</td>
      <td class="on-cell">${fmtHours(row.on_hours)}</td>
      <td class="off-cell">${fmtHours(row.off_hours)}</td>
      <td class="on-cell">${row.avg_watts_on != null ? row.avg_watts_on.toFixed(1) + ' W' : '—'}</td>
      <td class="off-cell">${row.avg_watts_off != null ? row.avg_watts_off.toFixed(1) + ' W' : '—'}</td>
      ${costCells}
    </tr>`;
  }
  wrap.style.display = '';
}
async function loadChart() {
  let data, xMin, xMax, timeUnit, statsParams;
  if (mode === "recent") {
    xMax = new Date(Date.now() + offsetMs);
    xMin = new Date(xMax - rangeDays * 86400000);
    const params = `start=${localISO(xMin)}&end=${localISO(xMax)}&bucket_minutes=${getBucket()}`;
    [data] = await Promise.all([
      fetchJSON(`/api/plug_history?${params}`),
    ]);
    timeUnit = rangeDays >= 3 ? "day" : "hour";
    const peek = await fetchJSON(`/api/plug_history?end=${localISO(xMin)}&limit=1`);
    document.getElementById('btn-prev').disabled = peek.length === 0;
    document.getElementById('btn-next').disabled = offsetMs >= 0;
    statsParams = `start=${localISO(xMin)}&end=${localISO(xMax)}`;
  } else if (mode === "month") {
    data = await fetchJSON(`/api/plug_history/month?month=${activeMonth}&bucket_minutes=${getBucket()}`);
    xMin = new Date(2000, activeMonth - 1, 1);
    xMax = new Date(2000, activeMonth, 0, 23, 59, 59);
    timeUnit = "day";
    statsParams = `month=${activeMonth}`;
  } else {
    data = await fetchJSON(`/api/plug_history/year?bucket_minutes=${getBucket()}`);
    xMin = new Date(2000, 0, 1);
    xMax = new Date(2000, 11, 31, 23, 59, 59);
    timeUnit = "month";
    statsParams = '';
  }
  wattsChart.data.datasets = buildDatasets(data);
  wattsChart.data.datasets.forEach((ds, i) =>
    wattsChart.setDatasetVisibility(i, !hiddenDevices.has(ds.device)));
  wattsChart.options.scales.x.min = xMin;
  wattsChart.options.scales.x.max = xMax;
  wattsChart.options.scales.x.time.unit = timeUnit;
  wattsChart.update();

  const dailyStart = mode === "recent" ? localISO(new Date(Date.now() + offsetMs - Math.max(rangeDays, 7) * 86400000)) : null;
  const dailyEnd   = mode === "recent" ? localISO(new Date(Date.now() + offsetMs)) : null;
  const dailyParams = [dailyStart && `start=${dailyStart}`, dailyEnd && `end=${dailyEnd}`].filter(Boolean).join("&");
  const [daily, ontime, stats] = await Promise.all([
    fetchJSON(`/api/plug_daily${dailyParams ? "?" + dailyParams : ""}`),
    fetchJSON(`/api/plug_cumulative_on${dailyParams ? "?" + dailyParams : ""}`),
    fetchJSON(`/api/plug_on_off_stats${statsParams ? "?" + statsParams : ""}`),
  ]);
  lastDailyRaw = daily;
  lastOnTimeRaw = ontime;
  lastStatsRaw = stats;
  dailyXMin = mode === "recent" ? new Date(Date.now() + offsetMs - Math.max(rangeDays, 7) * 86400000) : xMin;
  dailyXMax = mode === "recent" ? new Date(Date.now() + offsetMs) : xMax;
  dailyXUnit = mode === "year" ? "month" : "day";
  renderDailyChart();
  renderOnTimeChart(dailyXMin, dailyXMax, dailyXUnit);
  renderStatsTable();
}
fetchJSON('/api/energy-cost').then(d => {
  if (d.rate != null) {
    document.getElementById('cost-rate').value = d.rate;
    onCostChange();
  }
}).catch(() => {});
loadChart();
setInterval(loadChart, 30000);

// One bar per electric bill, in the month most of its service period fell in
let billedChart = null;
async function loadBilled() {
  const msg = document.getElementById('billed-msg');
  let bills;
  try {
    bills = (await fetchJSON('/api/energy/billed')).bills;
  } catch (e) {
    msg.innerHTML = '<span style="color:#b00">Could not load electric bills: ' + e.message + '</span>';
    return;
  }
  msg.textContent = bills.length ? '' : 'No electric bills with kWh usage yet.';
  const fmtDay = d => new Date(d + 'T00:00').toLocaleDateString(undefined, {month: 'short', day: 'numeric', year: 'numeric'});
  const data = {
    labels: bills.map(b => new Date(b.month + '-01T00:00').toLocaleDateString(undefined, {month: 'short', year: 'numeric'})),
    datasets: [{label: 'Billed', data: bills.map(b => b.kwh), backgroundColor: '#e0a800', borderRadius: 3}],
  };
  if (billedChart) { billedChart.data = data; billedChart.update(); return; }
  billedChart = new Chart(document.getElementById('chart-billed'), {
    type: 'bar', data,
    options: {
      animation: false,
      onClick: (ev, els) => { if (els.length) location.href = '/utilities/' + bills[els[0].index].id; },
      onHover: (ev, els) => { ev.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: {
          title: items => {
            const b = bills[items[0].dataIndex];
            return b.period_start ? fmtDay(b.period_start) + ' to ' + fmtDay(b.period_end) : 'Billed ' + fmtDay(b.billing_date);
          },
          label: item => item.raw.toLocaleString() + ' kWh',
          afterLabel: item => {
            const b = bills[item.dataIndex];
            return b.amount == null ? '' : '$' + b.amount.toFixed(2) + ' (' + (100 * b.amount / b.kwh).toFixed(1) + ' cents/kWh)';
          },
        } },
      },
      scales: {
        x: { ticks: { color: '#7a90a8' }, grid: { display: false } },
        y: { min: 0, ticks: { color: '#7a90a8', callback: v => v + ' kWh' }, grid: { color: '#e8eef4' } },
      },
    },
  });
}
loadBilled();
</script>
</body>
</html>"""


@app.get("/api/energy/billed")
def api_energy_billed():
    """kWh on each electric bill, oldest first. month (YYYY-MM) is the month
    the middle of its service period falls in (the period comes from the
    bill's PDF; without one, the month it was billed)."""
    bills = []
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, purchase_date, total, usage_amount, raw_json FROM receipts "
            "WHERE kind='bill' AND status='done' AND utility='Electricity' AND usage_amount IS NOT NULL "
            "AND lower(usage_unit)='kwh' ORDER BY purchase_date").fetchall()
    for r in rows:
        try:
            pdf = (json.loads(r['raw_json'] or '{}') or {}).get('pdf') or {}
        except json.JSONDecodeError:
            pdf = {}
        start, end = pdf.get('period_start'), pdf.get('period_end')
        if start and end:
            a, b = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
            month = (a + (b - a) / 2).strftime('%Y-%m')
        else:
            month = (r['purchase_date'] or '')[:7]
        bills.append({'id': r['id'], 'billing_date': pdf.get('billing_date') or r['purchase_date'],
                      'period_start': start, 'period_end': end, 'month': month,
                      'kwh': r['usage_amount'], 'amount': r['total']})
    bills.sort(key=lambda b: (b['month'], b['billing_date'] or ''))
    return jsonify({'bills': bills})


@app.get("/api/energy-cost")
def get_energy_cost():
    from smart_home import smart_plug as _sp
    rate = _sp.load_energy_cost()
    return jsonify({"rate": rate})


@app.get("/chart/energy")
def chart_energy():
    return Response(_ENERGY_PAGE, mimetype="text/html")


@app.get("/chart/differential")
def chart_differential():
    return Response(_DIFF_PAGE, mimetype="text/html")


_SENSORS_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sensor Battery Life &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .range-btns button:disabled { opacity: 0.3; cursor: default; pointer-events: none; }
    .res-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; }
    .res-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .res-row select { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
    table.bt { width: 100%; border-collapse: collapse; font-size: .85rem; }
    table.bt th { text-align: left; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; padding: .4rem .5rem; border-bottom: 1px solid #e0e8f0; }
    table.bt td { padding: .45rem .5rem; border-bottom: 1px solid #f0f4f8; vertical-align: middle; }
    table.bt td.num, table.bt th.num { text-align: right; font-variant-numeric: tabular-nums; }
    table.bt select { max-width: 30rem; width: 100%; border: 1px solid #d0dce8; border-radius: 6px; padding: .25rem .4rem; font-size: .82rem; background: #fff; color: #1a2535; }
    table.bt select.unset { border-color: #e07820; background: #fff6ee; }
    .note { font-size: .78rem; color: #7a90a8; margin-top: .6rem; }
  </style>
</head>
<body>
  <h1>Sensor Battery Life</h1>
  <div class="res-row">
    <label for="res">Resolution</label>
    <select id="res" onchange="resolution=this.value; loadChart()">
      <option value="low">Low</option>
      <option value="medium">Medium</option>
      <option value="max">Max</option>
    </select>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Battery</div>
    <div class="range-btns" id="battery-btns"></div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Timeframe</div>
    <div class="range-btns" id="range-btns">
      <button onclick="setRange(7)" data-days="7">7d</button>
      <button onclick="setRange(30)" data-days="30">30d</button>
      <button onclick="setRange(90)" data-days="90">90d</button>
      <button onclick="setRange(365)" data-days="365">1y</button>
      <button onclick="setRange(0)" data-days="0" class="active">All</button>
    </div>
  </div>
  <div class="chart-wrap"><h2>Battery (%)</h2><canvas id="chart-battery" height="80"></canvas></div>
  <div class="chart-wrap">
    <h2>Battery replacements</h2>
    <table class="bt">
      <thead><tr><th>Sensor</th><th>Installed</th><th>Level</th><th>Battery</th><th class="num">In service</th><th class="num">Used</th><th class="num">Drain</th></tr></thead>
      <tbody id="installs"><tr><td colspan="7">Loading&hellip;</td></tr></tbody>
    </table>
    <div class="note">A replacement is found when a sensor's battery level jumps up; a sensor's first reading is its first battery. Each replacement is a fresh battery: choose the purchase it came from. Installs marked Other are left out of the brand benchmarks.</div>
  </div>
  <div class="chart-wrap">
    <h2>Dead batteries</h2>
    <table class="bt">
      <thead><tr><th>Sensor</th><th>Battery</th><th>In service</th><th class="num">Lifetime</th><th class="num">On time to death</th><th class="num">Offline</th><th class="num">Not recorded</th><th class="num">Offline spells</th><th class="num">Level</th><th class="num">Drain per on-day</th></tr></thead>
      <tbody id="dead"><tr><td colspan="10">Loading&hellip;</td></tr></tbody>
    </table>
    <div class="note">A battery is dead once it's replaced. On: the sensor was reporting. Offline: it was silent while the other sensors reported. Not recorded: nothing was being logged (the monitor or Bluetooth was down), so it isn't known whether the sensor was on.</div>
  </div>
  <div class="chart-wrap">
    <h2>Battery brands</h2>
    <table class="bt">
      <thead><tr><th>Brand</th><th class="num">Installs</th><th class="num">Days in service</th><th class="num">Used</th><th class="num">Drain</th><th class="num">Projected life</th></tr></thead>
      <tbody id="brands"><tr><td colspan="6">Loading&hellip;</td></tr></tbody>
    </table>
    <div class="note">Drain is percent of battery level per day across every install of that brand at least 3 days long; projected life is how long 100% would last at that rate.</div>
  </div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400","#8e44ad","#27ae60","#2980b9","#e74c3c","#f39c12"];
const colorMap = {};
// One continuous timeline ending now: battery drains over months and never
// "rolls around" like temperature, so there's no month-of-year overlay here.
let rangeDays = 0;  // 0 = the whole history
const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
const isLocal = /^192\\.168\\./.test(location.hostname);
let resolution = isLocal ? "max" : isMobile ? "low" : "medium";
document.getElementById("res").value = resolution;
// bucket minutes per timeframe (0 = all)
const BUCKETS = {
  low:    {7:120, 30:360, 90:720, 365:1440, 0:1440},
  medium: {7:60,  30:120, 90:360, 365:720,  0:720 },
  max:    {7:20,  30:60,  90:120, 365:360,  0:360 },
};
function getBucket() { return BUCKETS[resolution][rangeDays]; }

const activeBattery = new Set();

function toggleBattery(lbl, btn) {
  if (activeBattery.has(lbl)) { activeBattery.delete(lbl); btn.classList.remove('active'); }
  else { activeBattery.add(lbl); btn.classList.add('active'); }
  loadChart();
}

function setRange(days) {
  rangeDays = days;
  document.querySelectorAll("#range-btns button").forEach(b =>
    b.classList.toggle("active", parseFloat(b.dataset.days) === days));
  loadChart();
}

function makeTooltip(valueFormatter) {
  return {
    enabled: false,
    external: function({ chart, tooltip }) {
      const id = 'tt-' + chart.canvas.id;
      let el = document.getElementById(id);
      if (!el) {
        el = document.createElement('div');
        el.id = id;
        el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
        chart.canvas.parentNode.style.position = 'relative';
        chart.canvas.parentNode.appendChild(el);
      }
      if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
      const title = (tooltip.title || [])[0] || '';
      let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
      for (const item of (tooltip.dataPoints || [])) {
        if (item.raw == null || item.raw.y == null) continue;
        const color = item.dataset.borderColor || '#ccc';
        html += '<div style="display:flex;align-items:center;gap:5px;">' +
          '<span style="display:inline-block;width:10px;height:10px;background:' + color + ';border:1px solid ' + color + ';flex-shrink:0;"></span>' +
          '<span>' + (item.dataset.label || '') + ': ' + valueFormatter(item.raw.y) + '</span></div>';
      }
      el.innerHTML = html;
      el.style.display = 'block';
      const pw = chart.canvas.parentNode.offsetWidth;
      const tw = el.offsetWidth || 160;
      el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
      el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
    }
  };
}

Chart.Interaction.modes.nearestXPerDataset = function(chart, e, options, useFinalPosition) {
  const pos = Chart.helpers.getRelativePosition(e, chart);
  const items = [];
  chart.data.datasets.forEach((_, di) => {
    if (!chart.isDatasetVisible(di)) return;
    const meta = chart.getDatasetMeta(di);
    let nearest = null, nearestDist = Infinity;
    meta.data.forEach((el, idx) => {
      const dist = Math.abs(el.getProps(['x'], useFinalPosition).x - pos.x);
      if (dist < nearestDist) { nearestDist = dist; nearest = { element: el, datasetIndex: di, index: idx }; }
    });
    if (nearest) items.push(nearest);
  });
  return items;
};

const batteryChart = new Chart(document.getElementById("chart-battery"), {
  type: "line", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "nearestXPerDataset", intersect: false },
    plugins: { legend: { labels: { color: "#4a6080" } }, tooltip: makeTooltip(v => (+v).toFixed(0) + "%") },
    scales: {
      x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" }, ticks: { color: "#7a90a8", maxTicksLimit: 25 }, grid: { color: "#e8eef4" } },
      y: { min: 0, max: 100, ticks: { color: "#7a90a8", callback: v => v + "%" }, grid: { color: "#e8eef4" } }
    }
  }
});


function localISO(d) {
  // Absolute instant (UTC, "Z"); the server converts it to its own local time.
  return d.toISOString();
}

async function loadSensors() {
  const data = await fetchJSON("/api/current?sensors=physical");
  const labels = data.map(s => s.label).filter(Boolean).sort();
  labels.forEach((lbl, i) => { colorMap[lbl] = COLORS[i % COLORS.length]; });

  const btnsEl = document.getElementById('battery-btns');
  const existing = [...btnsEl.querySelectorAll('button')].map(b => b.dataset.label);
  if (JSON.stringify(existing) !== JSON.stringify(labels)) {
    btnsEl.innerHTML = '';
    labels.forEach(lbl => {
      activeBattery.add(lbl);
      const btn = document.createElement('button');
      btn.dataset.label = lbl;
      btn.textContent = lbl;
      btn.className = 'active';
      btn.onclick = () => toggleBattery(lbl, btn);
      btnsEl.appendChild(btn);
    });
  }
}

async function loadChart() {
  const xMax = new Date();
  const xMin = rangeDays ? new Date(xMax - rangeDays * 86400000) : null;
  const params = (xMin ? `start=${localISO(xMin)}&` : "") + `bucket_minutes=${getBucket()}&sensors=physical`;
  const data = await fetchJSON(`/api/history?${params}`);
  const x = batteryChart.options.scales.x;
  x.min = xMin ?? undefined;  // All: start where the data starts
  x.max = xMax;
  const spanDays = rangeDays || (data.length ? (xMax - new Date(data[0].ts)) / 86400000 : 1);
  x.time.unit = spanDays <= 7 ? "day" : spanDays <= 90 ? "week" : "month";

  const allLabels = [...new Set(data.map(r => r.label).filter(Boolean))].sort();
  batteryChart.data.datasets = allLabels
    .filter(lbl => activeBattery.has(lbl))
    .map(lbl => ({
      label: lbl,
      data: data.filter(r => r.label === lbl)
                .map(r => ({ x: new Date(r.ts).getTime(), y: r.battery ?? null }))  // numbers: with parsing off, the time scale needs them to find its own range
                .sort((a, b) => a.x - b.x),
      borderColor: colorMap[lbl] || COLORS[0], backgroundColor: 'transparent',
      borderWidth: 1.5, pointRadius: 0, tension: 0,
    }))
    .filter(ds => ds.data.some(p => p.y != null));
  // A triangle where each battery went in
  const marks = (batteryInfo?.installs || [])
    .filter(ins => ins.how !== 'first_reading' && activeBattery.has(ins.label))
    .map(ins => ({ x: new Date(ins.installed_ts.replace(' ', 'T')).getTime(), y: ins.after_pct }))
    .filter(p => !xMin || p.x >= xMin.getTime());
  if (marks.length) batteryChart.data.datasets.push({
    label: 'Battery replaced', type: 'scatter', data: marks, pointStyle: 'triangle',
    pointRadius: 7, borderColor: '#1a2535', backgroundColor: '#1a2535', showLine: false,
  });
  batteryChart.update();
}

// ── Battery replacements ─────────────────────────────────────────────────────
let batteryInfo = null;
function esc(v) {
  return String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtTs(ts) {
  return new Date(ts.replace(' ', 'T')).toLocaleString([], {month:'short', day:'numeric', year:'numeric', hour:'numeric', minute:'2-digit'});
}
function batteryOptions(ins, info) {
  const cur = ins.kind === 'new' ? `new:${ins.receipt_item_id}` : (ins.kind || '');
  const opt = (v, text) => `<option value="${esc(v)}"${v === cur ? ' selected' : ''}>${esc(text)}</option>`;
  let h = opt('', 'Choose which battery went in…') + opt('original', 'Original (came with the sensor)');
  if (info.purchases.length) {
    h += '<optgroup label="A new battery from">' + info.purchases.map(p =>
      opt(`new:${p.receipt_item_id}`, `${p.name} (${p.merchant || '?'}, ${p.date || '?'}) — ${p.used} used so far`)).join('') + '</optgroup>';
  }
  return h + opt('other', 'Other (leave out of the benchmarks)') + opt('ignore', 'Not a battery replacement');
}
function renderBatteries(info) {
  const rows = info.installs.map(ins => {
    const level = ins.how === 'first_reading' ? `first reading ${ins.after_pct ?? '?'}%` : `${ins.before_pct}% → ${ins.after_pct}%`;
    const until = ins.removed_ts ? `until ${fmtTs(ins.removed_ts)}` : 'in place';
    return `<tr>
      <td>${esc(ins.label)}</td>
      <td title="${esc(until)}">${esc(fmtTs(ins.installed_ts))}</td>
      <td>${esc(level)}</td>
      <td><select class="${ins.kind ? '' : 'unset'}" onchange="chooseBattery(${ins.id}, this.value)">${batteryOptions(ins, info)}</select></td>
      <td class="num">${ins.days} d${ins.removed_ts ? '' : ' so far'}</td>
      <td class="num">${ins.used_pct == null ? '—' : ins.start_pct + '% → ' + ins.end_pct + '%'}</td>
      <td class="num">${ins.pct_per_day == null ? '—' : ins.pct_per_day.toFixed(2) + '%/day'}</td>
    </tr>`;
  });
  document.getElementById('installs').innerHTML = rows.join('') || '<tr><td colspan="7">No batteries found yet.</td></tr>';
  document.getElementById('brands').innerHTML = info.brands.map(g => `<tr>
      <td>${esc(g.brand)}</td><td class="num">${g.installs}</td><td class="num">${g.days}</td>
      <td class="num">${g.used_pct}%</td><td class="num">${g.pct_per_day.toFixed(2)}%/day</td>
      <td class="num">${g.projected_days == null ? '—' : g.projected_days + ' days (' + (g.projected_days / 365).toFixed(1) + ' yr)'}</td>
    </tr>`).join('') || '<tr><td colspan="6">Choose the batteries above to see brands here.</td></tr>';
}
function fmtDur(min) {
  const d = Math.floor(min / 1440), h = Math.floor((min % 1440) / 60), m = min % 60;
  return d ? `${d} d ${h} h` : h ? `${h} h ${m} m` : `${m} m`;
}
function durPct(min, total) {
  return `${fmtDur(min)}<br><span style="color:#7a90a8;font-size:.75rem">${total ? (100 * min / total).toFixed(1) : 0}%</span>`;
}
function renderDead(info) {
  document.getElementById('dead').innerHTML = info.dead.map(d => `<tr>
      <td>${esc(d.label)}</td>
      <td>${esc(d.brand || '')}</td>
      <td>${esc(fmtTs(d.installed_ts))} →<br>${esc(fmtTs(d.removed_ts))}</td>
      <td class="num">${fmtDur(d.total_min)}</td>
      <td class="num"><b>${durPct(d.on_min, d.total_min)}</b></td>
      <td class="num">${durPct(d.off_min, d.total_min)}</td>
      <td class="num">${durPct(d.unknown_min, d.total_min)}</td>
      <td class="num">${d.off_spells}<br><span style="color:#7a90a8;font-size:.75rem">longest ${fmtDur(d.longest_off_min)}</span></td>
      <td class="num">${d.start_pct ?? '?'}% → ${d.end_pct ?? '?'}%</td>
      <td class="num">${d.pct_per_on_day == null ? '—' : d.pct_per_on_day.toFixed(2) + '%/day'}</td>
    </tr>`).join('') || '<tr><td colspan="10">No battery has died yet.</td></tr>';
}
async function loadBatteries() {
  try {
    batteryInfo = await fetchJSON('/api/batteries');
  } catch (e) {
    document.getElementById('installs').innerHTML = `<tr><td colspan="7" style="color:#b00">Couldn't load battery replacements: ${esc(e.message)}</td></tr>`;
    return;
  }
  renderBatteries(batteryInfo);
  renderDead(batteryInfo);
}
async function chooseBattery(id, choice) {
  try {
    await fetchJSON(`/api/batteries/install/${id}`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({choice})});
  } catch (e) { /* shown in the error banner */ }
  await loadBatteries();
  loadChart();
}

Promise.all([loadSensors(), loadBatteries()]).then(loadChart);
setInterval(() => loadSensors().then(loadChart), 30000);
</script>
</body>
</html>"""


@app.get("/chart/sensors")
def chart_sensors():
    return Response(_SENSORS_PAGE, mimetype="text/html")


@app.get("/api/batteries")
def api_batteries():
    """Battery installs in the sensors, the batteries that can be chosen for
    them, and the per-brand drain benchmark (see batteries.summary)."""
    from smart_home import batteries as _batteries
    from smart_home import labels as _labels
    with _conn() as conn:
        return jsonify(_batteries.summary(conn, {a: l for a, l in _labels.load().items() if l}))


@app.post("/api/batteries/install/<int:install_id>")
def api_battery_install(install_id):
    """Set which battery went in at an install: body {"choice": ...}, see batteries.choose."""
    from smart_home import batteries as _batteries
    choice = (request.get_json(silent=True) or {}).get("choice")
    if choice is None:
        return jsonify({"error": "choice is required"}), 400
    with _conn() as conn:
        try:
            _batteries.choose(conn, install_id, choice)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})


_SIGNAL_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Signal Strength &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .range-btns button:disabled { opacity: 0.3; cursor: default; pointer-events: none; }
    .res-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; }
    .res-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .res-row select { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
  </style>
</head>
<body>
  <h1>Signal Strength</h1>
  <div class="res-row">
    <label for="res">Resolution</label>
    <select id="res" onchange="resolution=this.value; loadChart()">
      <option value="low">Low</option>
      <option value="medium">Medium</option>
      <option value="max">Max</option>
    </select>
  </div>
  <div class="btn-group">
    <div class="range-btns" id="sensor-btns"></div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">Most Recent</div>
    <div class="range-btns" id="recent-btns">
      <button id="btn-prev" onclick="shiftView(-1)">&#8592;</button>
      <button onclick="setRange(0.125)" data-days="0.125">3h</button>
      <button onclick="setRange(1)" data-days="1" class="active">24h</button>
      <button onclick="setRange(3)" data-days="3">3d</button>
      <button onclick="setRange(7)" data-days="7">7d</button>
      <button onclick="setRange(30)" data-days="30">30d</button>
      <button id="btn-next" onclick="shiftView(1)" disabled>&#8594;</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">By Month</div>
    <div class="range-btns" id="month-btns">
      <button onclick="setAllMonths()">All Months</button>
      <button onclick="setMonth(1)">Jan</button>
      <button onclick="setMonth(2)">Feb</button>
      <button onclick="setMonth(3)">Mar</button>
      <button onclick="setMonth(4)">Apr</button>
      <button onclick="setMonth(5)">May</button>
      <button onclick="setMonth(6)">Jun</button>
      <button onclick="setMonth(7)">Jul</button>
      <button onclick="setMonth(8)">Aug</button>
      <button onclick="setMonth(9)">Sep</button>
      <button onclick="setMonth(10)">Oct</button>
      <button onclick="setMonth(11)">Nov</button>
      <button onclick="setMonth(12)">Dec</button>
    </div>
  </div>
  <div class="btn-group" style="margin-top:8px">
    <label style="display:flex;align-items:center;gap:6px;cursor:pointer;font-size:0.9em;color:#4a6080">
      <input type="checkbox" id="chk-mavg" onchange="loadChart()">
      3 hour moving average
    </label>
  </div>
  <div class="chart-wrap"><h2>RSSI (dBm) <small style="font-size:0.55em;color:#7a90a8;font-weight:normal">higher is better</small></h2><canvas id="chart" height="120"></canvas></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400","#8e44ad","#27ae60","#2980b9","#e74c3c","#f39c12"];
const colorMap = {};
let mode = "recent", rangeDays = 1, activeMonth = null, offsetMs = 0;
const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
const isLocal = /^192\\.168\\./.test(location.hostname);
let resolution = isLocal ? "max" : isMobile ? "low" : "medium";
document.getElementById("res").value = resolution;
const BUCKETS = {
  recent: {
    low:    {0.125:10, 1:30,  3:60,  7:120, 30:360},
    medium: {0.125:3,  1:10,  3:20,  7:30,  30:60 },
    max:    {0.125:1,  1:2,   3:5,   7:10,  30:20 },
  },
  month:  { low: 240, medium: 60, max: 10 },
  year:   { low: 1440, medium: 360, max: 60 },
};
function getBucket() {
  if (mode === "recent") return BUCKETS.recent[resolution][rangeDays] || 60;
  return BUCKETS[mode][resolution];
}
const activeLabels = new Set();
function toggleLabel(lbl, btn) {
  if (activeLabels.has(lbl)) { activeLabels.delete(lbl); btn.classList.remove('active'); }
  else { activeLabels.add(lbl); btn.classList.add('active'); }
  loadChart();
}
function shiftView(dir) {
  offsetMs += dir * rangeDays * 86400000;
  if (offsetMs > 0) offsetMs = 0;
  loadChart();
}
function setRange(days) {
  mode = "recent"; rangeDays = days; offsetMs = 0;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b =>
    b.classList.toggle("active", parseFloat(b.dataset.days) === days));
  document.querySelectorAll("#month-btns button").forEach(b => b.classList.remove("active"));
  loadChart();
}
function setAllMonths() {
  mode = "year";
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) => b.classList.toggle("active", i === 0));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  loadChart();
}
function setMonth(m) {
  mode = "month"; activeMonth = m;
  document.querySelectorAll("#recent-btns button[data-days]").forEach(b => b.classList.remove("active"));
  document.querySelectorAll("#month-btns button").forEach((b,i) => b.classList.toggle("active", i === m));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  loadChart();
}
Chart.Interaction.modes.nearestXPerDataset = function(chart, e, options, useFinalPosition) {
  const pos = Chart.helpers.getRelativePosition(e, chart);
  const items = [];
  chart.data.datasets.forEach((_, di) => {
    if (!chart.isDatasetVisible(di)) return;
    const meta = chart.getDatasetMeta(di);
    let nearest = null, nearestDist = Infinity;
    meta.data.forEach((el, idx) => {
      const dist = Math.abs(el.getProps(['x'], useFinalPosition).x - pos.x);
      if (dist < nearestDist) { nearestDist = dist; nearest = { element: el, datasetIndex: di, index: idx }; }
    });
    if (nearest) items.push(nearest);
  });
  return items;
};
const chart = new Chart(document.getElementById("chart"), {
  type: "line", data: { datasets: [] },
  options: {
    animation: false, parsing: false,
    interaction: { mode: "nearestXPerDataset", intersect: false },
    plugins: {
      legend: { labels: { color: "#4a6080" } },
      tooltip: {
        enabled: false,
        external: function({ chart, tooltip }) {
          let el = document.getElementById('chartjs-tt');
          if (!el) {
            el = document.createElement('div');
            el.id = 'chartjs-tt';
            el.style.cssText = 'position:absolute;pointer-events:none;background:rgba(0,0,0,.75);color:#fff;border-radius:6px;padding:6px 10px;font-size:12px;font-family:system-ui,sans-serif;white-space:nowrap;z-index:10;';
            chart.canvas.parentNode.style.position = 'relative';
            chart.canvas.parentNode.appendChild(el);
          }
          if (tooltip.opacity === 0) { el.style.display = 'none'; return; }
          const title = (tooltip.title || [])[0] || '';
          let html = title ? '<div style="font-weight:600;margin-bottom:3px;">' + title + '</div>' : '';
          for (const item of (tooltip.dataPoints || [])) {
            if (item.raw == null || item.raw.y == null) continue;
            const color = item.dataset.borderColor || '#ccc';
            html += '<div style="display:flex;align-items:center;gap:5px;"><span style="display:inline-block;width:10px;height:10px;background:' + color + ';border:1px solid ' + color + ';flex-shrink:0;"></span><span>' + (item.dataset.label || '') + ': ' + (+item.raw.y).toFixed(0) + ' dBm</span></div>';
          }
          el.innerHTML = html;
          el.style.display = 'block';
          const pw = chart.canvas.parentNode.offsetWidth;
          const tw = el.offsetWidth || 160;
          el.style.left = (tooltip.caretX + tw + 14 > pw ? tooltip.caretX - tw - 4 : tooltip.caretX + 14) + 'px';
          el.style.top = Math.max(0, tooltip.caretY - 20) + 'px';
        }
      }
    },
    scales: {
      x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" }, ticks: { color: "#7a90a8", maxTicksLimit: 25 }, grid: { color: "#e8eef4" } },
      y: { ticks: { color: "#7a90a8", callback: v => v + " dBm" }, grid: { color: "#e8eef4" } }
    }
  }
});
function localISO(d) {
  // Absolute instant (UTC, "Z"); the server converts it to its own local time.
  return d.toISOString();
}
async function loadSensors() {
  const data = await fetchJSON("/api/current");
  const labels = data.map(s => s.label).filter(Boolean).sort();
  labels.forEach((lbl, i) => { colorMap[lbl] = COLORS[i % COLORS.length]; });
  const btnsEl = document.getElementById('sensor-btns');
  const existing = [...btnsEl.querySelectorAll('button')].map(b => b.dataset.label);
  if (JSON.stringify(existing) !== JSON.stringify(labels)) {
    btnsEl.innerHTML = '';
    labels.forEach(lbl => {
      activeLabels.add(lbl);
      const btn = document.createElement('button');
      btn.dataset.label = lbl;
      btn.textContent = lbl;
      btn.className = 'active';
      btn.onclick = () => toggleLabel(lbl, btn);
      btnsEl.appendChild(btn);
    });
  }
}
function movingAvg(pts, windowMs) {
  // For each point, average all points within windowMs/2 on either side
  return pts.map((p, i) => {
    if (p.y == null) return { x: p.x, y: null };
    const half = windowMs / 2;
    const tMs = p.x.getTime();
    let sum = 0, cnt = 0;
    for (let j = i; j >= 0 && tMs - pts[j].x.getTime() <= half; j--) {
      if (pts[j].y != null) { sum += pts[j].y; cnt++; }
    }
    for (let j = i + 1; j < pts.length && pts[j].x.getTime() - tMs <= half; j++) {
      if (pts[j].y != null) { sum += pts[j].y; cnt++; }
    }
    return { x: p.x, y: cnt ? sum / cnt : null };
  });
}
async function loadChart() {
  let data;
  if (mode === "recent") {
    const xMax = new Date(Date.now() + offsetMs);
    const xMin = new Date(xMax - rangeDays * 86400000);
    const params = `start=${localISO(xMin)}&end=${localISO(xMax)}&bucket_minutes=${getBucket()}`;
    data = await fetchJSON(`/api/history?${params}`);
    chart.options.scales.x.min = xMin;
    chart.options.scales.x.max = xMax;
    chart.options.scales.x.time.unit = rangeDays === 0.125 ? "minute" : rangeDays === 1 ? "hour" : "day";
    chart.options.scales.x.ticks.stepSize = rangeDays === 0.125 ? 30 : 1;
    const peek = await fetchJSON(`/api/history?end=${localISO(xMin)}&limit=1&bucket_minutes=${getBucket()}`);
    document.getElementById('btn-prev').disabled = peek.length === 0;
    document.getElementById('btn-next').disabled = offsetMs >= 0;
  } else if (mode === "month") {
    data = await fetchJSON(`/api/history/month?month=${activeMonth}&bucket_minutes=${getBucket()}`);
    const xMin = new Date(2000, activeMonth - 1, 1), xMax = new Date(2000, activeMonth, 0, 23, 59, 59);
    chart.options.scales.x.min = xMin;
    chart.options.scales.x.max = xMax;
    chart.options.scales.x.time.unit = "day";
  } else {
    data = await fetchJSON(`/api/history/year?bucket_minutes=${getBucket()}`);
    chart.options.scales.x.min = new Date(2000, 0, 1);
    chart.options.scales.x.max = new Date(2000, 11, 31, 23, 59, 59);
    chart.options.scales.x.time.unit = "month";
  }
  const useMavg = document.getElementById('chk-mavg').checked;
  const MAVG_MS = 3 * 60 * 60 * 1000; // 3 hours in ms
  const allLabels = [...new Set(data.map(r => r.label).filter(Boolean))].sort();
  chart.data.datasets = allLabels
    .filter(lbl => activeLabels.has(lbl))
    .map(lbl => {
      const color = colorMap[lbl] || COLORS[0];
      let pts = data
        .filter(r => r.label === lbl)
        .map(r => ({ x: new Date(r.ts), y: r.rssi ?? null }))
        .sort((a, b) => a.x - b.x);
      if (useMavg) pts = movingAvg(pts, MAVG_MS);
      return { label: lbl, data: pts, borderColor: color, backgroundColor: 'transparent', borderWidth: 1.5, pointRadius: 0, tension: 0 };
    });
  chart.update();
}
loadSensors().then(loadChart);
setInterval(() => loadSensors().then(loadChart), 30000);
</script>
</body>
</html>"""


@app.get("/chart/signal")
def chart_signal():
    return Response(_SIGNAL_PAGE, mimetype="text/html")


@app.get("/api/events")
def events_api():
    """Recent temperature parity events."""
    limit = min(int(request.args.get("limit", 50)), 200)
    start = _arg_ts("start")
    end   = _arg_ts("end")
    event_type = request.args.get("event_type", "").strip() or None
    with _conn() as conn:
        query = "SELECT id, ts, event_type, value, details FROM temperature_events"
        params: list = []
        clauses: list[str] = []
        if start:
            clauses.append("ts >= ?")
            params.append(start)
        if end:
            clauses.append("ts <= ?")
            params.append(end)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(query, params).fetchall()
    events = [{"id": r[0], "ts": r[1], "event_type": r[2], "value": r[3], "details": r[4]} for r in rows]
    return jsonify(events)


@app.get("/events")
def events_page():
    EVENT_LABELS = {
        "sun_shade_parity": "Sun / Shade Parity",
        "inside_outside_parity": "Inside / Outside Parity",
        "sensor_offline": "Sensor Offline",
        "sensor_online": "Sensor Online",
        "battery_low": "Battery Low",
        "battery_replaced": "Battery Replaced",
        "solar_off": "Solar Power Off",
        "solar_on": "Solar Power On",
        "wifi_hang": "Wi-Fi Hung",
        "wifi_recovered": "Wi-Fi Recovered",
    }
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Temperature Events &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .back { font-size: .85rem; font-weight: 500; color: #2e7dd4; text-decoration: none; margin-left: .6rem; }
    table { width: 100%; border-collapse: collapse; background: #fff; border-radius: 12px; overflow: hidden; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    th { background: #f7fafc; font-size: .72rem; font-weight: 600; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; padding: .6rem 1rem; text-align: left; border-bottom: 1px solid #e8eef4; }
    td { padding: .7rem 1rem; font-size: .88rem; border-bottom: 1px solid #f0f4f8; vertical-align: top; }
    tr:last-child td { border-bottom: none; }
    .badge { display: inline-block; padding: .2rem .55rem; border-radius: 20px; font-size: .72rem; font-weight: 600; letter-spacing: .03em; }
    .badge-sun  { background: #fff3e0; color: #d4760a; }
    .badge-io   { background: #e8f4fd; color: #1a6db5; }
    .badge-off  { background: #fde8e8; color: #c0392b; }
    .badge-on   { background: #e8fdf0; color: #1a7a4a; }
    .badge-bat  { background: #fff8e1; color: #b8860b; }
    .badge-dark { background: #e6e9f0; color: #3d4a63; }
    .val  { font-weight: 700; color: #e07820; }
    .det  { color: #7a90a8; font-size: .8rem; margin-top: .15rem; }
    .empty { text-align: center; color: #aabbc8; padding: 3rem 1rem; font-size: .9rem; }
  </style>
</head>
<body>
  <h1>Temperature Events</h1>
  <table>
    <thead><tr><th>Time</th><th>Event</th><th>Temperature</th><th>Details</th></tr></thead>
    <tbody id="tbody"><tr><td colspan="4" class="empty">Loading&hellip;</td></tr></tbody>
  </table>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const EVENT_LABELS = """ + str(EVENT_LABELS).replace("'", '"') + """;
async function load() {
  const data = await fetchJSON("/api/events?limit=100");
  const tbody = document.getElementById("tbody");
  if (!data.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="empty">No events recorded yet.</td></tr>';
    return;
  }
  tbody.innerHTML = data.map(e => {
    const label = EVENT_LABELS[e.event_type] || e.event_type;
    const badgeClass = e.event_type === "sun_shade_parity" ? "badge-sun" : e.event_type === "sensor_offline" ? "badge-off" : e.event_type === "sensor_online" ? "badge-on" : e.event_type === "battery_low" ? "badge-bat" : e.event_type === "battery_replaced" ? "badge-on" : e.event_type === "solar_on" ? "badge-sun" : e.event_type === "solar_off" ? "badge-dark" : e.event_type === "wifi_hang" ? "badge-off" : e.event_type === "wifi_recovered" ? "badge-on" : "badge-io";
    const ts = e.ts.replace(" ", "T");
    const timeStr = new Date(ts).toLocaleString();
    const val = e.value != null ? `${e.value.toFixed(1)}&deg;F` : "&mdash;";
    return `<tr>
      <td>${timeStr}</td>
      <td><span class="badge ${badgeClass}">${label}</span></td>
      <td class="val">${val}</td>
      <td><div class="det">${e.details || ""}</div></td>
    </tr>`;
  }).join("");
}
load();
</script>
</body>
</html>"""
    return Response(html, mimetype="text/html")


@app.get("/api/devices")
def api_devices():
    from smart_home import labels as _labels
    from smart_home import smart_plug as _plug
    from smart_home import camera as _camera
    from smart_home import garage as _garage
    from smart_home import presence as _presence
    from smart_home import pool as _pool

    from smart_home import ble_types as _ble_types
    label_map = _labels.load()
    type_map = _ble_types.load()
    ble = [
        {"address": addr, "label": lbl, "model": type_map.get(addr, "")}
        for addr, lbl in sorted(label_map.items(), key=lambda x: x[1])
    ]

    plugs = [
        {"id": p["name"], "name": p["name"], "model": p.get("type", ""), "address": p.get("ip", "")}
        for p in _plug.load_config()
    ]

    def _camera_ip(c):
        url = c.get("url", "")
        return url.replace("https://", "").replace("http://", "").split("/")[0]

    cameras = [
        {"id": c["name"], "name": c["name"], "model": c.get("model", ""), "address": _camera_ip(c)}
        for c in _camera.load_config()
    ]

    garages = [
        {"id": g["name"], "name": g["name"], "model": g.get("model", ""), "address": g.get("ip", "")}
        for g in _garage.load_config()
    ]

    presence_devs = [
        {"id": name, "name": name, "model": "", "address": info.get("local_ip", "")}
        for name, info in _presence.load_iphone_devices().items()
    ]

    water_chemistry_devices = [
        {"id": m["label"], "label": m["label"], "model": "BLE-YC01", "address": m.get("address", "")}
        for m in _pool.load_config()
    ]

    return jsonify({
        "ble_sensors": ble,
        "smart_plugs": plugs,
        "cameras": cameras,
        "garages": garages,
        "presence": presence_devs,
        "water_chemistry": water_chemistry_devices,
    })


@app.post("/api/devices/rename")
def api_devices_rename():
    from smart_home import labels as _labels
    from smart_home import smart_plug as _plug
    from smart_home import camera as _camera
    from smart_home import garage as _garage
    from smart_home import presence as _presence
    from smart_home import pool as _pool

    body = request.get_json(force=True)
    device_type = body.get("type")
    device_id   = body.get("id")
    new_name    = (body.get("new_name") or "").strip()

    if not device_type or not device_id or not new_name:
        return jsonify({"error": "type, id, and new_name are required"}), 400

    if device_type == "ble_sensor":
        label_map = _labels.load()
        if device_id not in label_map:
            return jsonify({"error": "device not found"}), 404
        label_map[device_id] = new_name
        _labels.save(label_map)

    elif device_type == "smart_plug":
        plugs = _plug.load_config()
        match = next((p for p in plugs if p["name"] == device_id), None)
        if match is None:
            return jsonify({"error": "device not found"}), 404
        match["name"] = new_name
        _plug.save_config(plugs)

    elif device_type == "camera":
        cameras = _camera.load_config()
        match = next((c for c in cameras if c["name"] == device_id), None)
        if match is None:
            return jsonify({"error": "device not found"}), 404
        match["name"] = new_name
        _camera.save_config(cameras)

    elif device_type == "garage":
        garages = _garage.load_config()
        match = next((g for g in garages if g["name"] == device_id), None)
        if match is None:
            return jsonify({"error": "device not found"}), 404
        match["name"] = new_name
        _garage.save_config(garages)

    elif device_type == "presence":
        devices = _presence.load_iphone_devices()
        if device_id not in devices:
            return jsonify({"error": "device not found"}), 404
        devices[new_name] = devices.pop(device_id)
        _presence.save_iphone_devices(devices)

    elif device_type == "water_chemistry":
        monitors = _pool.load_config()
        match = next((m for m in monitors if m["label"] == device_id), None)
        if match is None:
            return jsonify({"error": "device not found"}), 404
        old_label = match["label"]
        match["label"] = new_name
        _pool.save_config(monitors)
        with _conn() as conn:
            conn.execute(
                "UPDATE pool_readings SET label=? WHERE label=?",
                (new_name, old_label),
            )
            conn.commit()

    else:
        return jsonify({"error": f"unknown device type: {device_type}"}), 400

    return jsonify({"ok": True})


@app.get("/")
def index():
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .cards { display: flex; gap: 1rem; margin-bottom: 2rem; flex-wrap: wrap; }
    .card { background: #fff; border-radius: 12px; padding: 1.1rem 1.5rem; min-width: 190px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .card .label { font-size: 0.75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .card .temp  { font-size: 2.4rem; font-weight: 700; color: #e07820; margin: .2rem 0 .1rem; line-height: 1; }
    .card .hum   { font-size: 1rem; color: #2e7dd4; font-weight: 500; }
    .card .ts    { font-size: 0.72rem; color: #aabbc8; margin-top: .5rem; }
    .card.offline { opacity: .65; }
    .card.offline .temp { font-size: 1.4rem; color: #aabbc8; }
    .gas-card { text-decoration: none; color: inherit; display: block; }
    .gas-card .gas-price { font-size: 2.4rem; font-weight: 700; margin: .2rem 0 .1rem; line-height: 1; font-variant-numeric: tabular-nums; }
    .gas-card .gas-cmp { font-size: .9rem; font-weight: 600; }
    .disk-card { min-width: 280px; }
    .disk-card .disk { margin-top: .6rem; }
    .disk-card .disk-head { display: flex; justify-content: space-between; gap: 1rem; font-size: .85rem; font-weight: 600; }
    .disk-card .disk-pct { font-variant-numeric: tabular-nums; }
    .disk-card .disk-bar { height: 10px; background: #e3eaf1; border-radius: 5px; overflow: hidden; margin: .3rem 0 .2rem; }
    .disk-card .disk-fill { height: 100%; border-radius: 5px; }
    .disk-card .disk-sub { font-size: .72rem; color: #7a90a8; font-variant-numeric: tabular-nums; }
    .sun-time { font-size: 2.4rem; font-weight: 700; margin: .2rem 0 .1rem; line-height: 1; font-variant-numeric: tabular-nums; }
    .section-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .75rem; }
    .events-list { display: flex; flex-direction: column; gap: .4rem; margin-bottom: 2rem; }
    .ev-row { background: #fff; border-radius: 10px; padding: .65rem 1.1rem; box-shadow: 0 1px 4px rgba(0,0,0,.08); display: flex; align-items: center; gap: .75rem; }
    .ev-badge { display: inline-block; padding: .18rem .5rem; border-radius: 20px; font-size: .7rem; font-weight: 700; letter-spacing: .03em; white-space: nowrap; }
    .ev-badge.b-off  { background: #fde8e8; color: #c0392b; }
    .ev-badge.b-on   { background: #e8fdf0; color: #1a7a4a; }
    .ev-badge.b-bat  { background: #fff8e1; color: #b8860b; }
    .ev-badge.b-sun  { background: #fff3e0; color: #d4760a; }
    .ev-badge.b-io   { background: #e8f4fd; color: #1a6db5; }
    .ev-badge.b-dark { background: #e6e9f0; color: #3d4a63; }
    .ev-detail { font-size: .85rem; color: #1a2535; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .ev-time   { font-size: .75rem; color: #aabbc8; white-space: nowrap; margin-left: auto; }
    .garage-cards { display: flex; gap: 1rem; margin-bottom: 2rem; flex-wrap: wrap; }
    .garage-card { background: #fff; border-radius: 12px; padding: 1.1rem 1.5rem; min-width: 160px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); text-decoration: none; color: inherit; display: block; }
    .garage-card .label { font-size: 0.75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .garage-card .gstate { font-size: 1.6rem; font-weight: 800; margin: .25rem 0 .1rem; line-height: 1; }
    .garage-card .gstate.closed { color: #2a9d6e; }
    .garage-card .gstate.open   { color: #c0392b; }
    .garage-card .gstate.unknown { color: #aabbc8; }
    .garage-card .gtimer { font-size: 0.75rem; color: #c0392b; font-weight: 600; margin-top: .2rem; min-height: 1em; }
    .pool-cards { display: flex; gap: 1rem; margin-bottom: 2rem; flex-wrap: wrap; }
    .pool-card { background: #fff; border-radius: 12px; padding: 1.1rem 1.5rem; min-width: 200px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); text-decoration: none; color: inherit; display: block; }
    .pool-card .pc-label { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .35rem; }
    .pool-card .pc-status { font-size: .8rem; font-weight: 700; display: flex; align-items: center; gap: .45rem; margin-bottom: .3rem; }
    .pool-card .pc-status.online  { color: #2a9d6e; }
    .pool-card .pc-status.offline { color: #c0392b; }
    .pool-card .pc-metrics { font-size: .92rem; color: #1a2535; font-weight: 600; }
    .pool-card .pc-ts { font-size: .72rem; color: #aabbc8; margin-top: .3rem; }
    .chart-links { display: flex; gap: 1rem; flex-wrap: wrap; margin-bottom: 2rem; }
    .chart-link { display: flex; align-items: center; justify-content: space-between; gap: 1.5rem; background: #fff; border-radius: 12px; padding: 1rem 1.5rem; min-width: 220px; text-decoration: none; color: #1a2535; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); transition: box-shadow .15s, transform .15s; }
    .chart-link:hover { box-shadow: 0 2px 8px rgba(0,0,0,.12), 0 6px 18px rgba(0,0,0,.08); transform: translateY(-1px); }
    .chart-link .cl-title { font-size: .9rem; font-weight: 600; }
    .chart-link .cl-arrow { color: #aabbc8; font-size: 1.1rem; }
    /* A widget waiting for its data: drawn from its last render (or a stand-in)
       with the text hidden behind grey bars, so the page doesn't shift when the
       data comes in. See setWidget(). */
    .skeleton { animation: skel-pulse 1.2s ease-in-out infinite; pointer-events: none; }
    .skeleton :is(.label, .temp, .hum, .ts, .gas-price, .gas-cmp, .sun-time, .gstate, .gtimer, .disk-head span,
                  .disk-sub, .pc-label, .pc-status, .pc-metrics, .pc-ts, .ev-badge, .ev-detail, .ev-time) {
      color: transparent !important; background: #e3eaf1; border-radius: 4px; width: fit-content; max-width: 100%; }
    .skeleton .disk-fill { background: #d0dae4 !important; }
    @keyframes skel-pulse { 50% { opacity: .55; } }
    #pool-cards:empty { display: none; }
    #error-bar { display:none; background:#fde8e8; color:#c0392b; border-radius:8px; padding:.6rem 1rem; margin-bottom:1rem; font-size:.85rem; font-weight:500; }
  </style>
</head>
<body>
  <div id="error-bar"></div>
  <div id="ble-bar" style="display:none;background:#fde8e8;color:#c0392b;border-radius:8px;padding:.6rem 1rem;margin-bottom:1rem;font-size:.85rem;font-weight:500"></div>
  <h1>Smart Home &nbsp;<a href="/climate" style="font-size:.85rem;font-weight:500;color:#2e7dd4;text-decoration:none;">Climate &rarr;</a>&nbsp;<a href="/trends" style="font-size:.85rem;font-weight:500;color:#2e7dd4;text-decoration:none;">Trends &rarr;</a>&nbsp;<a href="/devices" style="font-size:.85rem;font-weight:500;color:#7a90a8;text-decoration:none;">Devices &#9881;</a>&nbsp;<a href="/zones" style="font-size:.85rem;font-weight:500;color:#7a90a8;text-decoration:none;">Zones</a>&nbsp;<a href="/map" style="font-size:.85rem;font-weight:500;color:#7a90a8;text-decoration:none;">Map</a>&nbsp;<a href="/gas" style="font-size:.85rem;font-weight:500;color:#7a90a8;text-decoration:none;">Gas</a>&nbsp;<a href="/softener" style="font-size:.85rem;font-weight:500;color:#7a90a8;text-decoration:none;">Salt</a>&nbsp;<a href="/solar" style="font-size:.85rem;font-weight:500;color:#7a90a8;text-decoration:none;">Solar</a></h1>

  <div style="display:flex;gap:1rem;flex-wrap:wrap;margin-bottom:2rem">
    <div class="cards" id="cards" style="margin-bottom:0;flex-wrap:wrap;display:flex;gap:1rem"></div>
    <div id="sun-widget"></div>
    <div class="garage-cards" id="garage-cards" style="margin-bottom:0"></div>
    <div id="gas-widget"></div>
    <div id="salt-widget"></div>
    <div id="solar-widget"></div>
    <div id="disk-widget"></div>
  </div>
  <div class="pool-cards"    id="pool-cards"></div>
<script>
// Draw every widget as a placeholder before the first paint (see setWidget).
const WIDGET_KEY = 'home-widget:';
const N_DRIVES = __N_DRIVES__;
const WIDGET_STANDINS = {
  cards: [1, 2, 3].map(() => `<div class="card"><div class="label">Sensor name</div><div class="temp">00.0&deg;F</div>
    <div class="hum">00.0% RH</div><div class="ts">1/1/2026, 12:00:00 PM</div></div>`).join(''),
  'sun-widget': `<div class="card"><div class="label">Until Sunset</div><div class="sun-time">0:00:00</div><div class="ts">Sunset at 0:00 PM</div></div>`,
  'garage-cards': `<a class="garage-card"><div class="label">Garage</div><div class="gstate">CLOSED</div><div class="gtimer">Closed 0h 00m 00s</div></a>`,
  'gas-widget': `<a class="card gas-card"><div class="label">Gas &middot; Regular avg</div><div class="gas-price">$0.00</div>
    <div class="gas-cmp">&#9660; $0.00 vs 30-day avg $0.00</div><div class="ts">Cheapest $0.00 &middot; Station name</div></a>`,
  'salt-widget': `<a class="card gas-card"><div class="label">Softener Salt</div><div class="gas-price">00 days</div>
    <div class="ts">Due Jan 1, 2026</div></a>`,
  'solar-widget': `<a class="card gas-card"><div class="label">Solar</div><div class="gas-price">0.00 kW</div>
    <div class="ts">00.0 kWh today</div></a>`,
  'disk-widget': `<div class="card disk-card"><div class="label">Storage</div>` + Array.from({length: N_DRIVES}, () =>
    `<div class="disk"><div class="disk-head"><span>Drive name</span><span class="disk-pct">00%</span></div>
     <div class="disk-bar"><div class="disk-fill" style="width:50%"></div></div><div class="disk-sub">000 GB free of 0.00 TB</div></div>`).join('') + `</div>`,
};
for (const id of ['cards', 'sun-widget', 'garage-cards', 'gas-widget', 'salt-widget', 'solar-widget', 'disk-widget', 'pool-cards']) {
  let html = null;
  try { html = localStorage.getItem(WIDGET_KEY + id); } catch (e) {}
  if (html == null) html = WIDGET_STANDINS[id] || '';
  const el = document.getElementById(id);
  el.innerHTML = html;
  if (html) el.classList.add('skeleton');
}
</script>

  <div class="section-title">Charts</div>
  <div class="chart-links">
    <a href="/climate"           class="chart-link"><span class="cl-title">Climate</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/chart/temperature" class="chart-link"><span class="cl-title">Temperature</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/chart/humidity"    class="chart-link"><span class="cl-title">Humidity</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/chart/energy"      class="chart-link"><span class="cl-title">Energy Usage</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/chart/differential" class="chart-link"><span class="cl-title">Differentials</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/chart/sensors"     class="chart-link"><span class="cl-title">Sensor Battery Life</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/chart/signal"      class="chart-link"><span class="cl-title">Signal Strength</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/events"            class="chart-link"><span class="cl-title">Temperature Events</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/process-stats"     class="chart-link"><span class="cl-title">Process Stats</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/chart/db-sizes"   class="chart-link"><span class="cl-title">Database Growth</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/camera"            class="chart-link"><span class="cl-title">Cameras</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/garage"            class="chart-link"><span class="cl-title">Garage Door</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/cost-of-living"    class="chart-link"><span class="cl-title">Cost of Living</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/email-archive"     class="chart-link"><span class="cl-title">Email Archive</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/solar"             class="chart-link"><span class="cl-title">Solar</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/gpu"               class="chart-link"><span class="cl-title">GPU Temperatures</span><span class="cl-arrow">&#8594;</span></a>
    <a href="/water-chemistry"   class="chart-link" id="pool-link" style="display:none"><span class="cl-title">Water Chemistry</span><span class="cl-arrow">&#8594;</span></a>
    <script>try { if (localStorage.getItem('home-widget:pool-link') === '1') document.getElementById('pool-link').style.display = ''; } catch (e) {}</script>
    <a href="/rssi"              class="chart-link"><span class="cl-title">Bluetooth Signal</span><span class="cl-arrow">&#8594;</span></a>
  </div>

  <div id="events-wrap" style="display:none">
    <div class="section-title">Events &nbsp;<a href="/events" style="font-size:.75rem;font-weight:500;color:#2e7dd4;text-decoration:none;">View all &rarr;</a></div>
    <div class="events-list" id="events-list"></div>
  </div>
<script>
try {
  const html = localStorage.getItem('home-widget:events-list');
  if (html) {
    document.getElementById('events-list').innerHTML = html;
    document.getElementById('events-list').classList.add('skeleton');
    document.getElementById('events-wrap').style.display = '';
  }
} catch (e) {}
</script>

<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
// Put a widget's content in place of its placeholder, and remember it so the
// next page load can draw the placeholder in the same shape. save=false for
// redraws that only change text (the sun countdown).
function setWidget(id, html, save = true) {
  const el = document.getElementById(id);
  el.innerHTML = html;
  el.classList.remove('skeleton');
  if (save) try { localStorage.setItem(WIDGET_KEY + id, html); } catch (e) {}
}
// A widget whose data couldn't be loaded: an error card instead of a placeholder
function widgetError(id, title, msg) {
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  setWidget(id, `<div class="card"><div class="label">${esc(title)}</div>
    <div class="ts" style="font-size:.85rem;color:#c0392b">&#9888; Couldn’t load: ${esc(msg)}</div></div>`, false);
}
const _errors = new Set();
function showError(section) {
  if (_errors.has(section)) return;
  _errors.add(section);
  const bar = document.getElementById("error-bar");
  bar.style.display = "";
  bar.textContent = "Failed to load: " + [..._errors].join(", ") + ". Check network connection.";
}
async function loadBleStatus() {
  const bar = document.getElementById("ble-bar");
  try {
    const s = await fetchJSON("/api/ble-status");
    bar.style.display = s.ok === false ? "" : "none";
    if (s.ok === false) bar.textContent = `\u26a0 Bluetooth isn\u2019t working since ${s.ts}, so no sensor readings are coming in. `
      + `The monitor retries every minute. (${s.error})`;
  } catch (e) {
    showError("Bluetooth status");
  }
}
async function loadCurrent() {
  try {
    const data = await fetchJSON("/api/current");
    const now = Date.now();
    const OFFLINE_MS = 10 * 60 * 1000;
    const sensors = data.filter(s => s.source === 'reading');
    setWidget("cards", sensors.map(s => {
      const isOnline = (now - new Date(s.ts).getTime()) < OFFLINE_MS;
      const tsStr = `<div class="ts">${new Date(s.ts).toLocaleString()}</div>`;
      if (isOnline) {
        const humStr = s.humidity != null ? `<div class="hum">${s.humidity.toFixed(1)}% RH</div>` : '';
        return `<div class="card"><div class="label">${s.label || s.address}</div><div class="temp">${s.temp_f.toFixed(1)}&deg;F</div>${humStr}${tsStr}</div>`;
      } else {
        return `<div class="card offline"><div class="label">${s.label || s.address}</div><div class="temp">Offline</div>${tsStr}</div>`;
      }
    }).join(""));
  } catch(e) { showError("sensors"); widgetError("cards", "Sensors", e.message); }
}
function timeSince(date) {
  const s = Math.floor((Date.now() - date) / 1000);
  if (s < 60)    return `${s}s ago`;
  if (s < 3600)  return `${Math.floor(s/60)}m ago`;
  if (s < 86400) return `${Math.floor(s/3600)}h ${Math.floor((s%3600)/60)}m ago`;
  return `${Math.floor(s/86400)}d ago`;
}
const EV_LABELS = {
  sensor_offline:        ["Sensor Offline",          "b-off"],
  sensor_online:         ["Sensor Online",           "b-on"],
  battery_low:           ["Battery Low",             "b-bat"],
  battery_replaced:      ["Battery Replaced",        "b-on"],
  sun_shade_parity:      ["Sun / Shade Parity",      "b-sun"],
  inside_outside_parity: ["Inside / Outside Parity", "b-io"],
  solar_off:             ["Solar Power Off",         "b-dark"],
  solar_on:              ["Solar Power On",          "b-sun"],
  wifi_hang:             ["Wi-Fi Hung",              "b-off"],
  wifi_recovered:        ["Wi-Fi Recovered",         "b-on"],
};
async function loadEvents() {
  try {
    const data = await fetchJSON("/api/events?limit=15");
    const wrap = document.getElementById("events-wrap");
    if (!data.length) { wrap.style.display = "none"; setWidget("events-list", ""); return; }
    wrap.style.display = "";
    setWidget("events-list", data.map(e => {
      const [label, cls] = EV_LABELS[e.event_type] || [e.event_type, "b-io"];
      const timeStr = new Date(e.ts.replace(" ", "T")).toLocaleString();
      const detail = e.details || (e.value != null ? `${e.value.toFixed(1)}°F` : "");
      return `<div class="ev-row">
        <span class="ev-badge ${cls}">${label}</span>
        <span class="ev-detail">${detail}</span>
        <span class="ev-time">${timeStr}</span>
      </div>`;
    }).join(""));
  } catch(e) {
    showError("events");  // the error bar says so; don't leave old events looking current
    setWidget("events-list", "", false);
    document.getElementById("events-wrap").style.display = "none";
  }
}
const garageOpenSince = {};    // name -> ms timestamp when last opened
const garageClosedSince = {};  // name -> ms timestamp when last closed
function fmtDur(ms) {
  const s = Math.floor(ms / 1000);
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), sc = s % 60;
  if (d > 0) return `${d}d ${h}h ${m}m ${sc}s`;
  if (h > 0) return `${h}h ${m}m ${sc}s`;
  if (m > 0) return `${m}m ${sc}s`;
  return `${sc}s`;
}
function tickGarageTimers() {
  const now = Date.now();
  for (const [name, since] of Object.entries(garageOpenSince)) {
    const el = document.getElementById(`gtimer-${name}`);
    if (el) el.textContent = "Open " + fmtDur(now - since);
  }
  for (const [name, since] of Object.entries(garageClosedSince)) {
    const el = document.getElementById(`gtimer-${name}`);
    if (el) el.textContent = "Closed " + fmtDur(now - since);
  }
}
setInterval(tickGarageTimers, 1000);
async function loadGarage() {
  let garages;
  try {
    garages = await fetchJSON("/api/garage");
  } catch (e) {
    showError("garage");
    widgetError("garage-cards", "Garage", e.message);
    return;
  }
  if (!garages.length) { setWidget("garage-cards", ""); return; }
  const results = await Promise.all(garages.map(g =>
    fetchJSON(`/api/garage/${encodeURIComponent(g.name)}/status`)
      .then(s => ({ name: g.name, ...s })).catch(() => ({ name: g.name, ok: false }))
  ));
  setWidget("garage-cards", results.map(d => {
    let stateClass = "unknown", stateText = "?";
    if (d.ok) {
      if (d.door_closed === true)  { stateClass = "closed"; stateText = "CLOSED"; }
      else if (d.door_closed === false) { stateClass = "open"; stateText = "OPEN"; }
    } else { stateText = "⚠"; }
    if (d.door_closed === false) {
      delete garageClosedSince[d.name];
      if (d.last_opened) garageOpenSince[d.name] = new Date(d.last_opened.replace(" ", "T")).getTime();
      else if (!garageOpenSince[d.name]) garageOpenSince[d.name] = Date.now();
    } else if (d.door_closed === true) {
      delete garageOpenSince[d.name];
      if (d.last_closed) garageClosedSince[d.name] = new Date(d.last_closed.replace(" ", "T")).getTime();
      else if (!garageClosedSince[d.name]) garageClosedSince[d.name] = Date.now();
    } else {
      delete garageOpenSince[d.name];
      delete garageClosedSince[d.name];
    }
    return `<a href="/garage" class="garage-card">
      <div class="label">${d.name}</div>
      <div class="gstate ${stateClass}">${stateText}</div>
      <div class="gtimer" id="gtimer-${d.name}"></div>
    </a>`;
  }).join(""));
  tickGarageTimers();
}
async function loadPool() {
  try {
    const rows = await fetchJSON('/api/pool/current');
    const link = document.getElementById('pool-link');
    try { localStorage.setItem(WIDGET_KEY + 'pool-link', rows.length ? '1' : '0'); } catch (e) {}
    link.style.display = rows.length ? '' : 'none';
    if (!rows.length) { setWidget('pool-cards', ''); return; }
    setWidget('pool-cards', rows.map(r => {
      const offline = r.offline;
      const statusClass = offline ? 'offline' : 'online';
      const statusDot   = offline ? '●' : '●';
      const statusText  = offline ? 'Offline' : 'Online';
      const metrics = offline ? '' :
        [r.temp_f != null ? r.temp_f.toFixed(1) + '°F' : null,
         r.ph     != null ? 'pH ' + r.ph.toFixed(2) : null]
        .filter(Boolean).join('  ');
      const tsText = offline
        ? 'Last reading ' + timeSince(new Date(r.ts.replace(' ', 'T')))
        : r.ts.slice(11, 16);
      return `<a href="/water-chemistry" class="pool-card">
        <div class="pc-label">${r.label}</div>
        <div class="pc-status ${statusClass}">${statusDot} ${statusText}</div>
        ${metrics ? `<div class="pc-metrics">${metrics}</div>` : ''}
        <div class="pc-ts">${tsText}</div>
      </a>`;
    }).join(''));
  } catch(e) { setWidget('pool-cards', ''); /* pool not configured — skip */ }
}
let _sunData = null;
function tickSunWidget() {
  if (!_sunData) return;
  const el = document.getElementById('sun-widget');
  if (!el) return;
  const now = Date.now();
  // Build a flat sorted list of all solar events; no date-string matching needed.
  const events = [];
  for (const row of _sunData) {
    events.push({ type: 'sunrise', ts: new Date(row.sunrise).getTime() });
    events.push({ type: 'sunset',  ts: new Date(row.sunset).getTime() });
  }
  events.sort((a, b) => a.ts - b.ts);
  const prev = [...events].reverse().find(e => e.ts <= now);
  const next = events.find(e => e.ts > now);
  if (!prev || !next) return;
  const fmtEvt = ts => new Date(ts).toLocaleTimeString([], {hour:'numeric', minute:'2-digit'});
  const mid = (prev.ts + next.ts) / 2;
  let label, ms, isDay, nextEventStr;
  if (prev.type === 'sunrise' && next.type === 'sunset') {
    isDay = true;
    nextEventStr = `Sunset at ${fmtEvt(next.ts)}`;
    if (now < mid) { label = 'Since Sunrise'; ms = now - prev.ts; }
    else           { label = 'Until Sunset';  ms = next.ts - now; }
  } else {
    isDay = false;
    nextEventStr = `Sunrise at ${fmtEvt(next.ts)}`;
    if (now < mid) { label = 'Since Sunset';  ms = now - prev.ts; }
    else           { label = 'Until Sunrise'; ms = next.ts - now; }
  }
  const totalSecs = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(totalSecs / 3600);
  const m = Math.floor((totalSecs % 3600) / 60);
  const s = totalSecs % 60;
  const timeStr = `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`;
  const color = isDay ? '#e07820' : '#5b7fa6';
  // Saved for the placeholder only on the first draw, not every second
  setWidget('sun-widget', `<div class="card"><div class="label">${label}</div><div class="sun-time" style="color:${color}">${timeStr}</div><div class="ts">${nextEventStr}</div></div>`,
            el.classList.contains('skeleton') || !el.innerHTML);
}
async function loadSunTimes() {
  try {
    _sunData = await fetchJSON('/api/sun-times');
    tickSunWidget();
    setInterval(tickSunWidget, 1000);
  } catch(e) { setWidget('sun-widget', ''); /* property not configured — skip sun widget */ }
}
async function loadGas() {
  const el = document.getElementById('gas-widget');
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let r, data;
  try {
    r = await fetch('/api/gas/summary?fuel=REGULAR_UNLEADED');
    data = await r.json();
  } catch (e) {
    showError('gas prices');
    widgetError('gas-widget', 'Gas Prices', e.message);
    return;
  }
  if (!r.ok) {
    // 404 = gas area or prices not set up yet; anything else is a real failure
    setWidget('gas-widget', `<a class="card gas-card" href="/gas"><div class="label">Gas Prices</div>
      <div class="ts" style="font-size:.85rem;color:${r.status === 404 ? '#7a90a8' : '#c0392b'}">${esc(data.error || 'HTTP ' + r.status)}</div></a>`);
    return;
  }
  const color = data.trend === 'cheaper' ? '#2a9d6e' : data.trend === 'pricier' ? '#c0392b' : '#7a90a8';
  const arrow = data.trend === 'cheaper' ? '&#9660;' : data.trend === 'pricier' ? '&#9650;' : '&#9644;';
  const days = data.avg_30d_days < 30 ? ` (${data.avg_30d_days}d so far)` : '';
  const warn = data.last_run_error ? `<div class="ts" style="color:#c0392b">&#9888; ${esc(data.last_run_error)}</div>` : '';
  setWidget('gas-widget', `<a class="card gas-card" href="/gas" title="Average ${data.fuel_label} price across ${data.n_stations} stations in your gas area">
    <div class="label">Gas &middot; ${data.fuel_label} avg</div>
    <div class="gas-price" style="color:${color}">$${data.current_avg.toFixed(2)}</div>
    <div class="gas-cmp" style="color:${color}">${arrow} $${Math.abs(data.diff).toFixed(2)} vs 30-day avg $${data.avg_30d.toFixed(2)}${days}</div>
    <div class="ts">Cheapest $${data.current_min.toFixed(2)} &middot; ${esc(data.cheapest_name)}</div>${warn}</a>`);
}
async function loadSalt() {
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let st;
  try {
    const r = await fetch('/api/softener');
    st = await r.json();
    if (!r.ok) throw new Error(st.error || 'HTTP ' + r.status);
  } catch (e) {
    showError('softener salt');
    widgetError('salt-widget', 'Softener Salt', e.message);
    return;
  }
  let big, color = '#7a90a8', sub;
  if (st.days_until_due == null) {
    big = st.last_day ? 'Learning' : 'Not set up';
    sub = st.last_day ? `Added ${st.days_since} days ago` : 'Record a refill';
  } else {
    const d = st.days_until_due;
    color = d <= 0 ? '#c0392b' : d <= 14 ? '#d4760a' : '#2a9d6e';
    big = d < 0 ? `${-d}d overdue` : d === 0 ? 'Due today' : `${d} days`;
    sub = `Due ${new Date(st.next_due + 'T12:00:00').toLocaleDateString(undefined, {month: 'short', day: 'numeric', year: 'numeric'})} &middot; lasts ~${st.interval_days} days`;
  }
  setWidget('salt-widget', `<a class="card gas-card" href="/softener"><div class="label">Softener Salt</div>
    <div class="gas-price" style="color:${color}">${esc(big)}</div><div class="ts">${sub}</div></a>`);
}
async function loadSolar() {
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let st;
  try {
    const r = await fetch('/api/solar/status');
    st = await r.json();
    if (!r.ok) throw new Error(st.error || 'HTTP ' + r.status);
  } catch (e) {
    showError('solar');
    widgetError('solar-widget', 'Solar', e.message);
    return;
  }
  if (!st.configured) {
    setWidget('solar-widget', `<a class="card gas-card" href="/solar"><div class="label">Solar</div>
      <div class="gas-price" style="color:#7a90a8">Not set up</div><div class="ts">Connect the Enphase gateway</div></a>`);
    return;
  }
  const kw = w => w == null ? '&mdash;' : (w / 1000).toFixed(2) + ' kW';
  const l = st.latest, t = st.today;
  const stale = !l || (Date.now() - new Date(l.ts)) > 10 * 60 * 1000;
  const warn = st.last_error ? `<div class="ts" style="color:#c0392b">&#9888; ${esc(st.last_error)}</div>`
             : stale ? `<div class="ts" style="color:#d4760a">&#9888; No reading for over 10 minutes</div>` : '';
  const sub = t && t.production_kwh != null ? `${t.production_kwh.toFixed(1)} kWh today` : 'No readings today';
  const use = l && l.consumption_w != null ? ` &middot; using ${kw(l.consumption_w)}` : '';
  setWidget('solar-widget', `<a class="card gas-card" href="/solar"><div class="label">Solar</div>
    <div class="gas-price">${l ? kw(l.production_w) : '&mdash;'}</div><div class="ts">${sub}${use}</div>${warn}</a>`);
}
async function loadDisks() {
  const el = document.getElementById('disk-widget');
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmtAge = t => {
    const m = Math.round((Date.now() / 1000 - t) / 60);
    return m < 1 ? 'just now' : m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)} hr ago` : `${Math.round(m / 1440)} days ago`;
  };
  const fmtBytes = b => b >= 1e12 ? (b / 1e12).toFixed(b >= 1e13 ? 1 : 2) + ' TB' : Math.round(b / 1e9) + ' GB';
  let r, data;
  try {
    r = await fetch('/api/disks');
    data = await r.json();
  } catch (e) {
    showError('drive space');
    widgetError('disk-widget', 'Storage', e.message);
    return;
  }
  if (!r.ok) {
    setWidget('disk-widget', `<div class="card disk-card"><div class="label">Storage</div>
      <div class="ts" style="font-size:.85rem;color:#c0392b">${esc(data.error || 'HTTP ' + r.status)}</div></div>`, false);
    return;
  }
  const rows = data.drives.map(d => {
    if (d.error) {
      return `<div class="disk"><div class="disk-head"><span>${esc(d.label)}</span></div>
        <div class="disk-sub" style="color:#c0392b">&#9888; ${esc(d.error)}</div></div>`;
    }
    // Percent of the space actually usable, as df reports it (ext4 reserves ~5% for root)
    const pct = d.used / (d.used + d.free) * 100;
    const color = pct >= 90 ? '#c0392b' : pct >= 75 ? '#e07820' : '#2a9d6e';
    return `<div class="disk" title="${esc(d.mount)}">
      <div class="disk-head"><span>${esc(d.label)}</span><span class="disk-pct" style="color:${color}">${Math.round(pct)}%</span></div>
      <div class="disk-bar"><div class="disk-fill" style="width:${pct.toFixed(1)}%;background:${color}"></div></div>
      <div class="disk-sub">${fmtBytes(d.free)} free of ${fmtBytes(d.total)}${d.stale ? ` &middot; <span title="${esc(d.stale_reason)}">as of ${fmtAge(d.as_of)}</span>` : ''}</div></div>`;
  }).join('');
  setWidget('disk-widget', `<div class="card disk-card"><div class="label">Storage</div>${rows}${await backupRow(esc, fmtAge)}</div>`);
}
// One line under the drives: the nightly backup to the RAID, red if it failed or is stale
async function backupRow(esc, fmtAge) {
  let r, b;
  try {
    r = await fetch('/api/backup-status');
    b = await r.json();
  } catch (e) {
    return `<div class="disk"><div class="disk-sub" style="color:#c0392b">&#9888; Backups: ${esc(e.message)}</div></div>`;
  }
  if (!r.ok) {
    return `<div class="disk"><div class="disk-sub" style="color:#c0392b">&#9888; Backups: ${esc(b.error || 'HTTP ' + r.status)}</div></div>`;
  }
  const when = b.newest_ts ? `last ${fmtAge(b.newest_ts)} &middot; ${b.count} kept` : 'none yet';
  if (b.problem) {
    return `<div class="disk" title="${esc(b.dest)}"><div class="disk-head"><span>Backups</span></div>
      <div class="disk-sub" style="color:#c0392b">&#9888; ${esc(b.problem)}${b.newest_ts ? ' &middot; ' + when : ''}</div></div>`;
  }
  return `<div class="disk" title="${esc(b.dest)}"><div class="disk-head"><span>Backups</span><span class="disk-pct" style="color:#2a9d6e">&#10003;</span></div>
    <div class="disk-sub">${when}</div></div>`;
}
loadCurrent();
loadDisks();
setInterval(loadDisks, 60000);
loadBleStatus();
setInterval(loadBleStatus, 60000);
loadEvents();
loadGarage();
loadPool();
loadSunTimes();
loadGas();
setInterval(loadGas, 15 * 60 * 1000);
loadSalt();
setInterval(loadSalt, 60 * 60 * 1000);
loadSolar();
setInterval(loadSolar, 60 * 1000);
setInterval(loadCurrent, 30000);
setInterval(loadEvents, 60000);
setInterval(loadGarage, 15000);
setInterval(loadPool, 60000);
</script>
</body>
</html>"""
    html = html.replace("__N_DRIVES__", str(len(_LOCAL_DRIVES) + len(_REMOTE_DRIVES)))
    return Response(html, mimetype="text/html")


# Sub-dashboards: one page per area of the house, each pulling together every
# reading that belongs to it. Their HTML lives in smart_home/dashboards/.
_DASHBOARD_DIR = __import__("pathlib").Path(__file__).parent / "dashboards"


@app.get("/climate")
def climate_page():
    return Response((_DASHBOARD_DIR / "climate.html").read_text(encoding="utf-8"), mimetype="text/html")


@app.get("/devices")
def devices_page():
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Device Settings</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .back { font-size: .85rem; font-weight: 500; color: #2e7dd4; text-decoration: none; margin-left: .75rem; }
    .section { background: #fff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.5rem; overflow: hidden; }
    .section-header { font-size: .75rem; font-weight: 700; text-transform: uppercase; letter-spacing: .07em; color: #7a90a8; padding: .75rem 1.25rem; background: #f8fafc; border-bottom: 1px solid #e8edf3; }
    .device-row { display: flex; align-items: center; gap: 1rem; padding: .75rem 1.25rem; border-bottom: 1px solid #f0f4f8; flex-wrap: wrap; }
    .wc-controls { width: 100%; display: flex; align-items: center; gap: .75rem; flex-wrap: wrap; padding-top: .4rem; }
    .wc-ctrl-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .wc-select { font-size: .85rem; padding: .3rem .6rem; border: 1px solid #d0dce8; border-radius: 8px; background: #fff; color: #1a2535; cursor: pointer; }
    .wc-msg { font-size: .78rem; }
    .wc-msg.ok  { color: #2a9d6e; }
    .wc-msg.err { color: #c0392b; }
    .device-row:last-child { border-bottom: none; }
    .device-name { flex: 1; font-size: .95rem; font-weight: 600; color: #1a2535; }
    .device-sub  { font-size: .78rem; color: #7a90a8; font-weight: 400; margin-top: .1rem; }
    .edit-btn { font-size: .8rem; color: #2e7dd4; background: none; border: none; cursor: pointer; padding: .3rem .6rem; border-radius: 6px; font-weight: 600; }
    .edit-btn:hover { background: #e8f1fb; }
    .edit-form { display: none; flex: 1; align-items: center; gap: .5rem; }
    .edit-input { flex: 1; font-size: .9rem; padding: .35rem .65rem; border: 1.5px solid #2e7dd4; border-radius: 7px; color: #1a2535; outline: none; }
    .save-btn   { font-size: .8rem; font-weight: 700; background: #2e7dd4; color: #fff; border: none; border-radius: 7px; padding: .35rem .75rem; cursor: pointer; }
    .save-btn:hover { background: #2469b8; }
    .cancel-btn { font-size: .8rem; color: #7a90a8; background: none; border: none; cursor: pointer; padding: .35rem .5rem; border-radius: 7px; }
    .cancel-btn:hover { background: #f0f4f8; }
    .empty { padding: 1rem 1.25rem; font-size: .88rem; color: #aabbc8; }
    #error-bar { display:none; background:#fde8e8; color:#c0392b; border-radius:8px; padding:.6rem 1rem; margin-bottom:1rem; font-size:.85rem; font-weight:500; }
  </style>
</head>
<body>
  <div id="error-bar"></div>
  <h1>Device Settings</h1>
  <div id="sections"></div>
<script>
async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

const TYPE_LABELS = {
  ble_sensors:   "BLE Temperature Sensors",
  smart_plugs:   "Smart Plugs",
  cameras:       "Cameras",
  garages:       "Garage Doors",
  presence:      "Presence Devices (iPhones)",
  water_chemistry: "Water Chemistry",
};

function deviceId(type, d) {
  if (type === "ble_sensors")   return d.address;
  if (type === "water_chemistry") return d.id;
  return d.id;
}

function deviceLabel(type, d) {
  if (type === "ble_sensors")   return d.label || d.address;
  if (type === "water_chemistry") return d.label;
  return d.name;
}

function deviceSub(type, d) {
  return [d.model, d.address].filter(Boolean).join(" · ");
}

function apiType(type) {
  if (type === "ble_sensors")   return "ble_sensor";
  if (type === "smart_plugs")   return "smart_plug";
  if (type === "water_chemistry") return "water_chemistry";
  return type.replace(/s$/, "");
}

function showError(msg) {
  const bar = document.getElementById("error-bar");
  bar.style.display = "";
  bar.textContent = msg;
}

async function renameDevice(type, id, newName, row) {
  try {
    const r = await fetch("/api/devices/rename", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({type: apiType(type), id, new_name: newName}),
    });
    const data = await r.json();
    if (!r.ok) { showError(data.error || "Rename failed"); return false; }
    return true;
  } catch(e) { showError("Network error: " + e.message); return false; }
}

function buildRow(type, d) {
  const id    = deviceId(type, d);
  const label = deviceLabel(type, d);
  const sub   = deviceSub(type, d);

  const row = document.createElement("div");
  row.className = "device-row";
  row.dataset.currentLabel = label;

  const nameEl = document.createElement("div");
  nameEl.className = "device-name";
  nameEl.textContent = label;
  if (sub) {
    const subEl = document.createElement("div");
    subEl.className = "device-sub";
    subEl.textContent = sub;
    nameEl.appendChild(subEl);
  }

  const editBtn = document.createElement("button");
  editBtn.className = "edit-btn";
  editBtn.textContent = "Rename";
  editBtn.onclick = () => startEdit(row, type, id);

  const form = document.createElement("div");
  form.className = "edit-form";
  form.style.display = "none";

  const inp = document.createElement("input");
  inp.className = "edit-input";
  inp.type = "text";

  const saveBtn = document.createElement("button");
  saveBtn.className = "save-btn";
  saveBtn.textContent = "Save";
  saveBtn.onclick = () => saveEdit(row, type, id);

  const cancelBtn = document.createElement("button");
  cancelBtn.className = "cancel-btn";
  cancelBtn.textContent = "Cancel";
  cancelBtn.onclick = () => cancelEdit(row);

  form.append(inp, saveBtn, cancelBtn);
  row.append(nameEl, editBtn, form);

  if (type === "water_chemistry") {
    const controls = document.createElement("div");
    controls.className = "wc-controls";
    controls.dataset.label = id;
    controls.innerHTML = `
      <span class="wc-ctrl-label">Connection node</span>
      <select class="wc-select wc-node-sel" onchange="setWcNode(this)">
        <option value="">Loading…</option>
      </select>
      <span class="wc-ctrl-label" style="margin-left:.5rem">Poll rate</span>
      <select class="wc-select wc-poll-sel" onchange="setWcPollRate(this)">
        <option value="30">30 seconds</option>
        <option value="60">60 seconds</option>
      </select>
      <span class="wc-ctrl-label" style="margin-left:.5rem">Offline after</span>
      <select class="wc-select wc-offline-sel" onchange="setWcOfflineThreshold(this)">
        <option value="60">60 seconds</option>
        <option value="80">80 seconds</option>
        <option value="120">2 minutes</option>
        <option value="300">5 minutes</option>
        <option value="600">10 minutes</option>
      </select>
      <span class="wc-ctrl-label" style="margin-left:.5rem">Zone</span>
      <select class="wc-select wc-zone-sel" onchange="setWcZone(this)">
        <option value="">Loading…</option>
      </select>
      <span class="wc-msg"></span>`;
    row.appendChild(controls);
  }

  return row;
}

function startEdit(row, type, id) {
  const currentLabel = row.dataset.currentLabel;
  row.querySelector(".device-name").style.display = "none";
  row.querySelector(".edit-btn").style.display = "none";
  const form = row.querySelector(".edit-form");
  form.style.display = "flex";
  const inp = row.querySelector(".edit-input");
  inp.value = currentLabel;
  inp.focus();
  inp.select();
  inp.onkeydown = e => {
    if (e.key === "Enter") saveEdit(row, type, id);
    if (e.key === "Escape") cancelEdit(row);
  };
}

function cancelEdit(row) {
  row.querySelector(".device-name").style.display = "";
  row.querySelector(".edit-btn").style.display = "";
  row.querySelector(".edit-form").style.display = "none";
}

async function saveEdit(row, type, id) {
  const inp = row.querySelector(".edit-input");
  const newName = inp.value.trim();
  if (!newName) { inp.focus(); return; }
  inp.disabled = true;
  const ok = await renameDevice(type, id, newName, row);
  inp.disabled = false;
  if (!ok) return;
  row.dataset.currentLabel = newName;
  const nameEl = row.querySelector(".device-name");
  const sub = nameEl.querySelector(".device-sub");
  nameEl.textContent = newName;
  if (sub) nameEl.appendChild(sub);
  row.querySelector(".device-name").style.display = "";
  row.querySelector(".edit-btn").style.display = "";
  row.querySelector(".edit-form").style.display = "none";
}

async function loadWaterChemistrySettings() {
  try {
    const [nodeData, zones] = await Promise.all([
      fetchJSON('/api/pool/node'),
      fetchJSON('/api/water-chemistry/zones'),
    ]);
    const zoneOptions = '<option value="">-- No zone --</option>'
      + zones.map(z => `<option value="${z.name}">${z.name}</option>`).join('');
    for (const [label, info] of Object.entries(nodeData)) {
      const controls = document.querySelector(`.wc-controls[data-label="${CSS.escape(label)}"]`);
      if (!controls) continue;
      const nodeSel = controls.querySelector('.wc-node-sel');
      nodeSel.innerHTML = info.relay_options.map(opt => {
        const name = opt.id === 'server' ? 'Server (tank2)' : opt.id;
        const selected = opt.id === info.node ? ' selected' : '';
        return `<option value="${opt.id}"${selected}>${name}</option>`;
      }).join('');
      const pollSel = controls.querySelector('.wc-poll-sel');
      const interval = info.poll_interval_s ?? 60;
      for (const opt of pollSel.options) {
        if (parseInt(opt.value) === interval) { opt.selected = true; break; }
      }
      const offlineSel = controls.querySelector('.wc-offline-sel');
      const threshold = info.offline_threshold_s ?? 80;
      let matched = false;
      for (const opt of offlineSel.options) {
        if (parseInt(opt.value) === threshold) { opt.selected = true; matched = true; break; }
      }
      if (!matched) {
        const custom = new Option(`${threshold} seconds`, threshold, true, true);
        offlineSel.insertBefore(custom, offlineSel.firstChild);
      }
      const zoneSel = controls.querySelector('.wc-zone-sel');
      zoneSel.innerHTML = zoneOptions;
      zoneSel.value = info.current_zone || '';
    }
  } catch(e) { showError('Failed to load water chemistry settings: ' + e.message); }
}

async function setWcNode(sel) {
  const controls = sel.closest('.wc-controls');
  const label = controls.dataset.label;
  const node = sel.value;
  const msg = controls.querySelector('.wc-msg');
  msg.className = 'wc-msg'; msg.textContent = 'Saving…';
  try {
    const r = await fetch('/api/pool/node', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({label, node}),
    });
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
    msg.className = 'wc-msg ok';
    msg.textContent = node === 'server'
      ? 'Server will handle on next restart'
      : `Relay '${node}' will activate on its next check-in (~18s)`;
    setTimeout(() => { msg.textContent = ''; }, 5000);
  } catch(e) {
    msg.className = 'wc-msg err'; msg.textContent = 'Error: ' + e.message;
    showError('Failed to set node: ' + e.message);
  }
}

async function setWcPollRate(sel) {
  const controls = sel.closest('.wc-controls');
  const label = controls.dataset.label;
  const interval_s = parseInt(sel.value);
  const msg = controls.querySelector('.wc-msg');
  msg.className = 'wc-msg'; msg.textContent = 'Saving…';
  try {
    const r = await fetch('/api/pool/poll-rate', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({label, interval_s}),
    });
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
    msg.className = 'wc-msg ok';
    msg.textContent = 'Poll rate saved — relay will apply on next check-in';
    setTimeout(() => { msg.textContent = ''; }, 5000);
  } catch(e) {
    msg.className = 'wc-msg err'; msg.textContent = 'Error: ' + e.message;
    showError('Failed to set poll rate: ' + e.message);
  }
}

async function setWcOfflineThreshold(sel) {
  const controls = sel.closest('.wc-controls');
  const label = controls.dataset.label;
  const threshold_s = parseInt(sel.value);
  const msg = controls.querySelector('.wc-msg');
  msg.className = 'wc-msg'; msg.textContent = 'Saving…';
  try {
    const r = await fetch('/api/pool/offline-threshold', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({label, threshold_s}),
    });
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
    msg.className = 'wc-msg ok';
    msg.textContent = 'Offline threshold saved';
    setTimeout(() => { msg.textContent = ''; }, 4000);
  } catch(e) {
    msg.className = 'wc-msg err'; msg.textContent = 'Error: ' + e.message;
    showError('Failed to set offline threshold: ' + e.message);
  }
}

async function setWcZone(sel) {
  const controls = sel.closest('.wc-controls');
  const label = controls.dataset.label;
  const zone = sel.value || null;
  const msg = controls.querySelector('.wc-msg');
  msg.className = 'wc-msg'; msg.textContent = 'Saving…';
  try {
    const r = await fetch('/api/water-chemistry/move', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({label, zone}),
    });
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
    msg.className = 'wc-msg ok'; msg.textContent = 'Zone saved';
    setTimeout(() => { msg.textContent = ''; }, 3000);
  } catch(e) {
    msg.className = 'wc-msg err'; msg.textContent = 'Error: ' + e.message;
    showError('Failed to set zone: ' + e.message);
  }
}


async function load() {
  let data;
  try {
    const r = await fetch("/api/devices");
    if (!r.ok) throw new Error("HTTP " + r.status);
    data = await r.json();
  } catch(e) { showError("Failed to load devices: " + e.message); return; }

  const container = document.getElementById("sections");
  for (const [type, devices] of Object.entries(data)) {
    const section = document.createElement("div");
    section.className = "section";
    const header = document.createElement("div");
    header.className = "section-header";
    header.textContent = TYPE_LABELS[type] || type;
    section.appendChild(header);
    if (!devices.length) {
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = "No devices configured";
      section.appendChild(empty);
    } else {
      devices.forEach(d => section.appendChild(buildRow(type, d)));
    }
    container.appendChild(section);
  }
  if (data.water_chemistry && data.water_chemistry.length) {
    loadWaterChemistrySettings();
  }
}
load();
</script>
</body>
</html>"""
    return Response(html, mimetype="text/html")


@app.get("/api/process-stats")
def api_process_stats():
    days = float(request.args.get("days", 1))
    start = _arg_ts("start")
    end = _arg_ts("end")
    with _conn() as conn:
        if start and end:
            main_rows = conn.execute(
                "SELECT ts, cpu_percent, mem_mb FROM process_stats WHERE ts >= ? AND ts <= ? ORDER BY ts",
                (start, end),
            ).fetchall()
            cam_rows = conn.execute(
                "SELECT ts, camera, cpu_percent, mem_mb FROM camera_process_stats WHERE ts >= ? AND ts <= ? ORDER BY ts",
                (start, end),
            ).fetchall()
        else:
            cutoff = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            main_rows = conn.execute(
                "SELECT ts, cpu_percent, mem_mb FROM process_stats WHERE ts >= ? ORDER BY ts",
                (cutoff,),
            ).fetchall()
            cam_rows = conn.execute(
                "SELECT ts, camera, cpu_percent, mem_mb FROM camera_process_stats WHERE ts >= ? ORDER BY ts",
                (cutoff,),
            ).fetchall()
    cameras: dict = {}
    for r in cam_rows:
        cameras.setdefault(r[1], []).append({"ts": r[0], "cpu": r[2], "mem": r[3]})
    return jsonify({
        "main": [{"ts": r[0], "cpu": r[1], "mem": r[2]} for r in main_rows],
        "cameras": cameras,
    })


_PROCESS_STATS_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Process Stats &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
  </style>
</head>
<body>
  <h1>Process Stats</h1>
  <div class="btn-group">
    <div class="btn-group-label">Most Recent</div>
    <div class="range-btns">
      <button onclick="setRange(0.25)" data-days="0.25">6h</button>
      <button onclick="setRange(1)"    data-days="1" class="active">24h</button>
      <button onclick="setRange(7)"    data-days="7">7d</button>
      <button onclick="setRange(30)"   data-days="30">30d</button>
    </div>
  </div>
  <div class="chart-wrap"><h2>CPU %</h2><canvas id="cpu-chart" height="80"></canvas></div>
  <div class="chart-wrap"><h2>Memory (MB)</h2><canvas id="mem-chart" height="80"></canvas></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const CAM_COLORS = ["#2db37a", "#9b59b6", "#e74c3c", "#1abc9c", "#f39c12"];
let rangeDays = 1;

function makeChart(id, mainLabel, mainColor, yLabel) {
  return new Chart(document.getElementById(id), {
    type: "line",
    data: { datasets: [{ label: mainLabel, data: [], borderColor: mainColor,
                         backgroundColor: mainColor + "22", borderWidth: 1.5,
                         pointRadius: 0, tension: 0, fill: true }] },
    options: {
      animation: false, parsing: false,
      interaction: { mode: "index", intersect: false },
      plugins: { legend: { display: true, labels: { color: "#4a6080", font: { size: 11 } } },
        tooltip: { callbacks: { label: ctx => ` ${ctx.dataset.label}: ${ctx.raw.y != null ? ctx.raw.y.toFixed(1) : "—"} ${yLabel}` } } },
      scales: {
        x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" },
             ticks: { color: "#7a90a8", maxTicksLimit: 20 }, grid: { color: "#e8eef4" } },
        y: { min: 0, ticks: { color: "#7a90a8", callback: v => v + " " + yLabel }, grid: { color: "#e8eef4" } }
      }
    }
  });
}

const cpuChart = makeChart("cpu-chart", "Main process", "#e07820", "%");
const memChart = makeChart("mem-chart", "Main process", "#2e7dd4", "MB");

function syncCamDatasets(chart, cameras, colorBase) {
  const camNames = Object.keys(cameras);
  // Remove stale camera datasets (keep index 0 = main)
  chart.data.datasets.splice(1);
  camNames.forEach((name, i) => {
    const color = CAM_COLORS[i % CAM_COLORS.length];
    chart.data.datasets.push({
      label: `cam: ${name}`, data: [],
      borderColor: color, backgroundColor: color + "22",
      borderWidth: 1.5, pointRadius: 0, tension: 0, fill: false,
    });
  });
  return camNames;
}

function setRange(days) {
  rangeDays = days;
  document.querySelectorAll(".range-btns button[data-days]").forEach(b =>
    b.classList.toggle("active", parseFloat(b.dataset.days) === days));
  load();
}

async function load() {
  const data = await fetchJSON(`/api/process-stats?days=${rangeDays}`);
  const now = new Date();
  const xMin = new Date(now - rangeDays * 86400000);
  [cpuChart, memChart].forEach(c => { c.options.scales.x.min = xMin; c.options.scales.x.max = now;
    c.options.scales.x.time.unit = rangeDays <= 1 ? "hour" : "day"; });
  cpuChart.data.datasets[0].data = data.main.map(r => ({ x: new Date(r.ts), y: r.cpu }));
  memChart.data.datasets[0].data = data.main.map(r => ({ x: new Date(r.ts), y: r.mem }));
  const camNames = syncCamDatasets(cpuChart, data.cameras || {});
  syncCamDatasets(memChart, data.cameras || {});
  camNames.forEach((name, i) => {
    const rows = data.cameras[name] || [];
    cpuChart.data.datasets[i + 1].data = rows.map(r => ({ x: new Date(r.ts), y: r.cpu }));
    memChart.data.datasets[i + 1].data = rows.map(r => ({ x: new Date(r.ts), y: r.mem }));
  });
  cpuChart.update();
  memChart.update();
}

load();
setInterval(load, 60000);
</script>
</body>
</html>"""


@app.get("/process-stats")
def process_stats_page():
    return Response(_PROCESS_STATS_PAGE, mimetype="text/html")


@app.get("/api/db-sizes")
def api_db_sizes():
    days = float(request.args.get("days", 7))
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as conn:
        rows = conn.execute(
            "SELECT ts, name, bytes FROM db_size_readings WHERE ts >= ? ORDER BY ts",
            (cutoff,),
        ).fetchall()
    result = {}
    for ts, name, size in rows:
        result.setdefault(name, []).append({"ts": ts, "bytes": size})
    return jsonify(result)


@app.get("/api/db-sizes/stats")
def api_db_sizes_stats():
    with _conn() as conn:
        rows = conn.execute("""
            SELECT DISTINCT name,
              FIRST_VALUE(ts)    OVER (PARTITION BY name ORDER BY ts ASC)  AS first_ts,
              FIRST_VALUE(bytes) OVER (PARTITION BY name ORDER BY ts ASC)  AS first_bytes,
              FIRST_VALUE(ts)    OVER (PARTITION BY name ORDER BY ts DESC) AS last_ts,
              FIRST_VALUE(bytes) OVER (PARTITION BY name ORDER BY ts DESC) AS last_bytes
            FROM db_size_readings
        """).fetchall()
    result = {}
    for name, first_ts, first_bytes, last_ts, last_bytes in rows:
        result[name] = {
            "first_ts": first_ts, "first_bytes": first_bytes,
            "last_ts": last_ts, "last_bytes": last_bytes,
        }
    return jsonify(result)


_DB_SIZE_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Database Growth &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.4rem 1.4rem 1rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .chart-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .proj-wrap { background: #fff; border-radius: 12px; padding: 1.4rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); overflow-x: auto; }
    .proj-wrap h2 { font-size: 0.85rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: 1rem; }
    .proj-table { width: 100%; border-collapse: collapse; font-size: .875rem; }
    .proj-table th { text-align: left; color: #7a90a8; font-weight: 600; font-size: .75rem; text-transform: uppercase; letter-spacing: .05em; padding: .4rem .75rem; border-bottom: 1px solid #e8eef4; white-space: nowrap; }
    .proj-table td { padding: .55rem .75rem; border-bottom: 1px solid #f0f4f8; color: #1a2535; white-space: nowrap; }
    .proj-table tr:last-child td { border-bottom: none; }
    .proj-table td.name { font-weight: 600; font-family: monospace; font-size: .82rem; }
    .proj-table td.num { text-align: right; }
    .proj-table th.num { text-align: right; }
    .proj-note { font-size: .75rem; color: #7a90a8; margin-top: .75rem; }
  </style>
</head>
<body>
  <h1>Database Growth</h1>
  <div class="btn-group">
    <div class="btn-group-label">Time Range</div>
    <div class="range-btns">
      <button onclick="setRange(1)"   data-days="1">24h</button>
      <button onclick="setRange(7)"   data-days="7" class="active">7d</button>
      <button onclick="setRange(30)"  data-days="30">30d</button>
      <button onclick="setRange(90)"  data-days="90">90d</button>
      <button onclick="setRange(365)" data-days="365">1yr</button>
    </div>
  </div>
  <div class="chart-wrap"><h2>Database Sizes</h2><canvas id="db-chart" height="80"></canvas></div>
  <div class="proj-wrap">
    <h2>Growth Projections</h2>
    <table class="proj-table">
      <thead>
        <tr>
          <th>Database</th>
          <th class="num">Current Size</th>
          <th class="num">MB / hour</th>
          <th class="num">MB / day</th>
          <th class="num">MB / month</th>
          <th class="num">MB / year</th>
          <th class="num">Size at End of Year</th>
        </tr>
      </thead>
      <tbody id="proj-tbody"><tr><td colspan="7" style="color:#7a90a8;padding:.75rem">Loading&hellip;</td></tr></tbody>
    </table>
    <div class="proj-note" id="proj-note"></div>
  </div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}

function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined) return '\\u2014';
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  if (bytes < 1024 * 1024 * 1024) return (bytes / 1024 / 1024).toFixed(1) + ' MB';
  return (bytes / 1024 / 1024 / 1024).toFixed(2) + ' GB';
}

function fmtMB(mb) {
  if (mb === null || !isFinite(mb) || mb < 0) return '\\u2014';
  if (mb < 0.001) return '< 0.001';
  if (mb < 1) return mb.toFixed(3);
  if (mb < 1000) return mb.toFixed(2);
  return mb.toFixed(0);
}

const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400"];
let rangeDays = 7;
let chart = null;

function setRange(days) {
  rangeDays = days;
  document.querySelectorAll('.range-btns button[data-days]').forEach(b =>
    b.classList.toggle('active', parseFloat(b.dataset.days) === days));
  load();
}

function makeChart(names) {
  if (chart) chart.destroy();
  chart = new Chart(document.getElementById('db-chart'), {
    type: 'line',
    data: {
      datasets: names.map((name, i) => ({
        label: name,
        data: [],
        borderColor: COLORS[i % COLORS.length],
        backgroundColor: COLORS[i % COLORS.length] + '18',
        borderWidth: 1.5,
        pointRadius: 0,
        tension: 0,
        fill: false,
      }))
    },
    options: {
      animation: false,
      parsing: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { display: true, position: 'top',
          labels: { color: '#1a2535', usePointStyle: true, pointStyleWidth: 10 } },
        tooltip: {
          callbacks: {
            label: ctx => ` ${ctx.dataset.label}: ${fmtBytes(ctx.raw.y)}`
          }
        }
      },
      scales: {
        x: {
          type: 'time',
          time: { tooltipFormat: 'MMM d, h:mm a' },
          ticks: { color: '#7a90a8', maxTicksLimit: 20 },
          grid: { color: '#e8eef4' }
        },
        y: {
          min: 0,
          ticks: { color: '#7a90a8', callback: v => fmtBytes(v) },
          grid: { color: '#e8eef4' }
        }
      }
    }
  });
  return chart;
}

async function load() {
  const data = await fetchJSON(`/api/db-sizes?days=${rangeDays}`);
  const names = Object.keys(data).sort();
  if (!chart || chart.data.datasets.length !== names.length ||
      chart.data.datasets.some((ds, i) => ds.label !== names[i])) {
    makeChart(names);
  }
  const now = new Date();
  const xMin = new Date(now - rangeDays * 86400000);
  chart.options.scales.x.min = xMin;
  chart.options.scales.x.max = now;
  chart.options.scales.x.time.unit = rangeDays <= 1 ? 'hour' : rangeDays <= 14 ? 'day' : 'week';
  names.forEach((name, i) => {
    chart.data.datasets[i].data = (data[name] || []).map(r => ({ x: new Date(r.ts), y: r.bytes }));
  });
  chart.update();
}

async function loadStats() {
  const stats = await fetchJSON('/api/db-sizes/stats');
  const names = Object.keys(stats).sort();
  const now = new Date();
  const endOfYear = new Date(now.getFullYear(), 11, 31, 23, 59, 59);
  const secsToEOY = (endOfYear - now) / 1000;
  const MB = 1024 * 1024;

  let earliestDate = null;
  const rows = names.map(name => {
    const s = stats[name];
    const firstDate = new Date(s.first_ts);
    const lastDate  = new Date(s.last_ts);
    if (!earliestDate || firstDate < earliestDate) earliestDate = firstDate;

    const elapsedSecs = (lastDate - firstDate) / 1000;
    const growthBytes = s.last_bytes - s.first_bytes;

    if (elapsedSecs < 60 || growthBytes <= 0) {
      return `<tr>
        <td class="name">${name}</td>
        <td class="num">${fmtBytes(s.last_bytes)}</td>
        <td class="num" colspan="5" style="color:#7a90a8">not enough data yet</td>
      </tr>`;
    }

    const bps       = growthBytes / elapsedSecs;
    const mbPerHour = bps * 3600 / MB;
    const mbPerDay  = bps * 86400 / MB;
    const mbPerMonth = bps * 86400 * 30.44 / MB;
    const mbPerYear  = bps * 86400 * 365.25 / MB;
    const projBytes  = s.last_bytes + bps * secsToEOY;

    return `<tr>
      <td class="name">${name}</td>
      <td class="num">${fmtBytes(s.last_bytes)}</td>
      <td class="num">${fmtMB(mbPerHour)}</td>
      <td class="num">${fmtMB(mbPerDay)}</td>
      <td class="num">${fmtMB(mbPerMonth)}</td>
      <td class="num">${fmtMB(mbPerYear)}</td>
      <td class="num"><strong>${fmtBytes(projBytes)}</strong></td>
    </tr>`;
  });

  document.getElementById('proj-tbody').innerHTML = rows.join('') || '<tr><td colspan="7" style="color:#7a90a8;padding:.75rem">No data yet.</td></tr>';

  if (earliestDate) {
    const daysTracked = ((now - earliestDate) / 86400000).toFixed(1);
    document.getElementById('proj-note').textContent =
      `Rates calculated from ${earliestDate.toLocaleDateString(undefined, {month:'short',day:'numeric',year:'numeric'})} to now (${daysTracked} days of data). End-of-year projection is ${endOfYear.toLocaleDateString(undefined,{month:'short',day:'numeric',year:'numeric'})}.`;
  }
}

load();
loadStats();
setInterval(load, 300000);
setInterval(loadStats, 300000);
</script>
</body>
</html>"""


@app.get("/chart/db-sizes")
def chart_db_sizes():
    return Response(_DB_SIZE_PAGE, mimetype="text/html")


# ---------------------------------------------------------------------------
# Camera motion zones
# ---------------------------------------------------------------------------

@app.get("/api/camera/snapshot/<name>")
def api_camera_snapshot(name):
    from smart_home import camera as _camera
    cameras = _camera.load_config()
    cam = next((c for c in cameras if c["name"] == name), None)
    if cam is None:
        return ("Camera not found", 404)
    jpeg, err = _camera.get_snapshot_jpeg(cam["url"], cam.get("snapshot_path", "/snapshot"))
    if jpeg is None:
        # Pass the source's reason through verbatim so the UI can show why the
        # feed is unavailable (text/plain so the browser fetch reads it cleanly).
        return Response(err or "The camera source returned no frame.",
                        status=502, mimetype="text/plain")
    return Response(jpeg, mimetype="image/jpeg")


@app.post("/api/camera/flip/<name>")
def api_camera_flip(name):
    import httpx
    from smart_home import camera as _camera
    cameras = _camera.load_config()
    cam = next((c for c in cameras if c["name"] == name), None)
    if cam is None:
        return ("Camera not found", 404)
    flipped = not cam.get("flipped", False)
    cam["flipped"] = flipped
    _camera.save_config(cameras)
    val = 1 if flipped else 0
    base = cam["url"].rstrip("/")
    try:
        httpx.get(f"{base}/control?var=vflip&val={val}", timeout=3)
        httpx.get(f"{base}/control?var=hmirror&val={val}", timeout=3)
    except Exception:
        pass
    return jsonify({"flipped": flipped})


@app.get("/api/camera/zones/<name>")
def api_camera_zones_get(name):
    from smart_home import camera as _camera
    cameras = _camera.load_config()
    cam = next((c for c in cameras if c["name"] == name), None)
    if cam is None:
        return jsonify([])
    return jsonify(cam.get("zones", []))


@app.post("/api/camera/zones/<name>")
def api_camera_zones_set(name):
    from smart_home import camera as _camera
    zones = request.get_json(silent=True)
    if not isinstance(zones, list):
        return ("Expected JSON array", 400)
    cameras = _camera.load_config()
    cam = next((c for c in cameras if c["name"] == name), None)
    if cam is None:
        return ("Camera not found", 404)
    cam["zones"] = zones
    _camera.save_config(cameras)
    return jsonify({"ok": True})


@app.get("/api/cameras")
def api_cameras():
    from smart_home import camera as _camera
    cameras = _camera.load_config()
    return jsonify([{"name": c["name"], "zones": c.get("zones", []), "flipped": c.get("flipped", False), "url": c.get("url", "")} for c in cameras])


@app.get("/api/camera/model-runs/<name>")
def api_camera_model_runs(name):
    """Recent vision-model runs for this camera, from the vehicle watcher."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT ts, zone, reason, status, present, vehicle_type, model, "
            "duration_ms, detail FROM vehicle_model_runs WHERE camera=? "
            "ORDER BY ts DESC LIMIT 20",
            (name,),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/camera/events/<name>")
def api_camera_events(name):
    """Detected vehicle leave/return events for this camera — the curatable test
    set. Each carries its detected time, any user-corrected true time, and
    whether its ±2min clip has been saved."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, ts, corrected_ts, zone, event, vehicle_type, notes, "
            "COALESCE(inaccurate, 0) AS inaccurate, "
            "(clip_path IS NOT NULL) AS has_clip FROM vehicle_events "
            "WHERE camera=? ORDER BY ts DESC LIMIT 100",
            (name,),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


_EVENT_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
_RECORDINGS_BASE = os.path.join(os.path.expanduser("~"), "camera-recordings")


@app.post("/api/camera/events/<int:event_id>/correct")
def api_camera_event_correct(event_id):
    """Manually edit the true event time. Empty ts clears the correction."""
    import datetime as _dt
    body = request.get_json(silent=True) or {}
    ts = (body.get("ts") or "").strip()
    if ts:
        if not _EVENT_TS_RE.match(ts):
            return jsonify({"error": "ts must be 'YYYY-MM-DD HH:MM:SS' (local time)"}), 400
        try:
            _dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return jsonify({"error": "ts is not a valid date/time"}), 400
    with _conn() as conn:
        cur = conn.execute("UPDATE vehicle_events SET corrected_ts=? WHERE id=?",
                           (ts or None, event_id))
        conn.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such event"}), 404
    return jsonify({"ok": True, "corrected_ts": ts or None})


@app.delete("/api/camera/events/<int:event_id>")
def api_camera_event_delete(event_id):
    """Delete a false detection: the event row and its saved clip."""
    import os as _os
    with _conn() as conn:
        row = conn.execute("SELECT clip_path FROM vehicle_events WHERE id=?",
                           (event_id,)).fetchone()
        if row is None:
            return jsonify({"error": "no such event"}), 404
        conn.execute("DELETE FROM vehicle_events WHERE id=?", (event_id,))
        conn.commit()
    clip = row["clip_path"]
    clip_removed = False
    if clip and _os.path.abspath(clip).startswith(_RECORDINGS_BASE + _os.sep) \
            and _os.path.isfile(clip):
        try:
            _os.remove(clip)
            clip_removed = True
        except OSError as e:
            return jsonify({"ok": True, "clip_removed": False,
                            "warning": f"event deleted but clip remove failed: {e}"})
    return jsonify({"ok": True, "clip_removed": clip_removed})


@app.get("/api/camera/events/<int:event_id>/clip")
def api_camera_event_clip(event_id):
    """Serve an event's saved ±2min clip (range requests supported)."""
    import os as _os
    from flask import send_file
    with _conn() as conn:
        row = conn.execute("SELECT clip_path FROM vehicle_events WHERE id=?",
                           (event_id,)).fetchone()
    if row is None or not row["clip_path"]:
        return ("No clip saved for this event yet.", 404)
    clip = row["clip_path"]
    if not _os.path.abspath(clip).startswith(_RECORDINGS_BASE + _os.sep) \
            or not _os.path.isfile(clip):
        return ("Clip file is missing.", 404)
    return send_file(clip, mimetype="video/mp4", conditional=True)


@app.get("/api/driveway-alerts")
def api_driveway_alerts():
    """Recent driveway-alert episodes (smart_home/driveway_alert.py): every
    vehicle crossing of the alert zone and what was decided about it."""
    limit = min(int(request.args.get("limit", 50)), 500)
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, ts, decided_at, camera, zone, direction, dy, peak_motion, status, "
            "vehicle_type, color, make_model, markings, description, model, notified, "
            "detail, focus_x, focus_y, (image IS NOT NULL) AS has_image FROM driveway_alerts "
            "ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/driveway-alerts/<int:alert_id>/image.jpg")
def api_driveway_alert_image(alert_id):
    """The photo for an alert (the app's background uses it as-is).

    ?zoom=N (1-6) returns a crop N times tighter, centered on the vehicle
    (focus_x/focus_y) -- the notification attachment uses this so the vehicle
    fills a small screen like the Apple Watch."""
    with _conn() as conn:
        row = conn.execute("SELECT image, focus_x, focus_y FROM driveway_alerts WHERE id=?",
                           (alert_id,)).fetchone()
    if row is None or row["image"] is None:
        return ("No image for this alert.", 404)
    data = row["image"]
    try:
        zoom = float(request.args.get("zoom", 1))
    except ValueError:
        return ("zoom must be a number", 400)
    zoom = max(1.0, min(6.0, zoom))
    if zoom > 1:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return ("Stored alert image could not be decoded.", 500)
        h, w = img.shape[:2]
        cw, ch = int(w / zoom), int(h / zoom)
        cx = (row["focus_x"] if row["focus_x"] is not None else 0.5) * w
        cy = (row["focus_y"] if row["focus_y"] is not None else 0.5) * h
        x0 = int(min(max(0, cx - cw / 2), w - cw))
        y0 = int(min(max(0, cy - ch / 2), h - ch))
        ok, buf = cv2.imencode(".jpg", img[y0:y0 + ch, x0:x0 + cw],
                               [cv2.IMWRITE_JPEG_QUALITY, 92])
        if not ok:
            return ("Could not encode the zoomed image.", 500)
        data = buf.tobytes()
    return Response(data, mimetype="image/jpeg",
                    headers={"Cache-Control": "max-age=86400"})


@app.delete("/api/driveway-alerts/<int:alert_id>")
def api_driveway_alert_delete(alert_id):
    with _conn() as conn:
        cur = conn.execute("DELETE FROM driveway_alerts WHERE id=?", (alert_id,))
        conn.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such alert"}), 404
    return jsonify({"ok": True})


def _fetch_footage_gaps(name, limit):
    """(data, None) with the RTSP adapter's gap log, or (None, error response).

    limit=0 asks for every logged gap. data is {"supported": False} for a camera
    the adapter doesn't serve (e.g. a native ESP32 cam), which has no gap log.
    """
    import httpx
    from smart_home import camera as _camera
    cameras = _camera.load_config()
    cam = next((c for c in cameras if c["name"] == name), None)
    if cam is None:
        return None, ("Camera not found", 404)
    base = cam["url"].rstrip("/")
    try:
        r = httpx.get(f"{base}/gaps", params={"limit": limit}, timeout=6)
    except Exception as e:
        # Never swallow: tell the UI why the gap log couldn't be read.
        return None, (jsonify({"error": f"Could not reach the camera adapter at {base}: {e}"}), 502)
    if r.status_code == 404:
        return {"supported": False, "recent": []}, None
    if r.status_code != 200:
        return None, (jsonify({"error": f"Camera adapter returned HTTP {r.status_code} for the gap log."}), 502)
    try:
        return r.json(), None
    except ValueError as e:
        return None, (jsonify({"error": f"Camera adapter sent an unreadable gap log: {e}"}), 502)


@app.get("/api/camera/footage-gaps/<name>")
def api_camera_footage_gaps(name):
    """Detected gaps in this camera's recorded footage, from the RTSP adapter.
    ?limit=N returns the newest N (default 50); limit=0 returns them all."""
    limit = request.args.get("limit", 50, type=int)
    data, err = _fetch_footage_gaps(name, limit)
    return err if err else jsonify(data)


def _footage_gap_stats(gaps, now):
    """Total missing footage per day, month and year.

    A gap that spans midnight (or a month/year boundary) is split so each period
    is charged only the part that fell inside it. pct is missing time as a share
    of the period, counting only the part of the period that has elapsed.
    """
    from datetime import datetime as _dt, timedelta as _td
    fmt = "%Y-%m-%d %H:%M:%S"
    buckets = {"day": {}, "month": {}, "year": {}}

    def bucket(kind, key):
        return buckets[kind].setdefault(key, {"period": key, "count": 0,
                                              "missing_s": 0.0, "longest_s": 0.0})

    first = None
    for g in gaps:
        try:
            start = _dt.strptime(g["gap_start"], fmt)
            end = _dt.strptime(g["gap_end"], fmt)
        except (KeyError, TypeError, ValueError):
            continue  # malformed log line; the log page still lists it raw
        dur = float(g.get("duration_s") or (end - start).total_seconds())
        first = start if first is None or start < first else first
        # Counted (and its longest-gap length) in the period it started in.
        for kind, key in (("day", start.strftime("%Y-%m-%d")),
                          ("month", start.strftime("%Y-%m")),
                          ("year", start.strftime("%Y"))):
            b = bucket(kind, key)
            b["count"] += 1
            b["longest_s"] = max(b["longest_s"], dur)
        # Missing time is split at each midnight it crosses, scaled so the parts
        # add up to the logged (sub-second) duration, not the whole-second span.
        span = (end - start).total_seconds()
        if span <= 0:
            end, span = start + _td(seconds=1), 1.0
        t = start
        while t < end:
            nxt = min(end, _dt(t.year, t.month, t.day) + _td(days=1))
            secs = (nxt - t).total_seconds() * dur / span
            for kind, key in (("day", t.strftime("%Y-%m-%d")),
                              ("month", t.strftime("%Y-%m")),
                              ("year", t.strftime("%Y"))):
                bucket(kind, key)["missing_s"] += secs
            t = nxt

    def period_bounds(kind, key):
        if kind == "day":
            s = _dt.strptime(key, "%Y-%m-%d")
            return s, s + _td(days=1)
        if kind == "month":
            s = _dt.strptime(key, "%Y-%m")
            return s, (_dt(s.year + 1, 1, 1) if s.month == 12 else _dt(s.year, s.month + 1, 1))
        s = _dt(int(key), 1, 1)
        return s, _dt(s.year + 1, 1, 1)

    # Periods with no gaps since logging began are shown too (as 0), so a clean
    # day reads as clean rather than as missing from the table.
    if first is not None:
        d = _dt(first.year, first.month, first.day)
        while d <= now:
            bucket("day", d.strftime("%Y-%m-%d"))
            bucket("month", d.strftime("%Y-%m"))
            bucket("year", d.strftime("%Y"))
            d += _td(days=1)

    out = {}
    for kind, rows in buckets.items():
        lst = []
        for key in sorted(rows, reverse=True):
            b = rows[key]
            s, e = period_bounds(kind, key)
            elapsed = (min(e, now) - s).total_seconds()
            b["missing_s"] = round(b["missing_s"], 1)
            b["pct"] = round(100 * b["missing_s"] / elapsed, 3) if elapsed > 0 else None
            b["in_progress"] = s <= now < e
            lst.append(b)
        out[kind] = lst
    out["since"] = first.strftime(fmt) if first else None
    return out


@app.get("/api/camera/footage-gaps/<name>/stats")
def api_camera_footage_gap_stats(name):
    from datetime import datetime as _dt
    data, err = _fetch_footage_gaps(name, 0)
    if err:
        return err
    if data.get("supported") is False:
        return jsonify({"supported": False})
    stats = _footage_gap_stats(data.get("recent") or [], _dt.now())
    stats.update({"count": data.get("count"), "missing_s": data.get("missing_s"),
                  "threshold_s": data.get("threshold_s")})
    return jsonify(stats)


@app.get("/api/camera/vitals/<name>")
def api_camera_vitals(name):
    days = request.args.get("days", 1, type=float)
    with _conn() as conn:
        rows = conn.execute(
            "SELECT ts, temp_c, wifi_rssi, free_heap_kb, uptime_s, psram_total_kb, frame_age_s, ffmpeg_restarts FROM camera_vitals WHERE camera=? AND ts >= datetime('now', 'localtime', ?) ORDER BY ts ASC",
            (name, f"-{days} days"),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


_CAMERA_VIEW_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Cameras &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.2rem; display: flex; gap: 1.2rem; align-items: center; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .cam-tabs { display: flex; gap: .4rem; margin-bottom: 1rem; flex-wrap: wrap; }
    .cam-tab { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px;
               padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .cam-tab:hover { background: #f0f4f8; }
    .cam-tab.active { background: #e07820; color: #fff; border-color: #e07820; }
    .panel { background: #fff; border-radius: 12px; padding: 1.2rem;
             box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.2rem; }
    .feed-wrap { position: relative; }
    .feed-wrap img { display: block; max-width: 100%; border-radius: 6px; }
    #feed-error { display: none; min-height: 320px; border-radius: 6px;
                  background: #0f141b; color: #cbd5e1; flex-direction: column;
                  align-items: center; justify-content: center; text-align: center;
                  padding: 1.6rem; gap: .55rem; }
    #feed-error .fe-title { font-size: 1.02rem; font-weight: 600; color: #f0a84a; }
    #feed-error .fe-detail { font-size: .82rem; color: #9fb0c3; max-width: 46rem;
                  word-break: break-word; line-height: 1.4;
                  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    #feed-error .fe-time { font-size: .72rem; color: #64788f; }
    .feed-actions { margin-top: .8rem; display: flex; gap: .8rem; align-items: center; }
    .btn { padding: .38rem 1.1rem; border-radius: 6px; border: 1px solid #d0dce8; background: #fff;
           color: #4a6080; font-size: .85rem; font-weight: 500; cursor: pointer; transition: all .15s;
           text-decoration: none; display: inline-block; }
    .btn:hover { background: #f0f4f8; }
    .btn.primary { background: #2e7dd4; color: #fff; border-color: #2e7dd4; }
    .btn.primary:hover { background: #2568b8; }
    .live-dot { width: 8px; height: 8px; border-radius: 50%; background: #c0392b;
                display: inline-block; margin-right: .4rem; animation: blink 1.2s infinite; }
    @keyframes blink { 0%,100%{opacity:1} 50%{opacity:.3} }
    .section-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase;
                     letter-spacing: .07em; font-weight: 600; margin-bottom: .8rem; }
    table { width: 100%; border-collapse: collapse; font-size: .85rem; }
    th { text-align: left; color: #7a90a8; font-size: .72rem; text-transform: uppercase;
         letter-spacing: .06em; font-weight: 600; padding: .4rem .6rem; border-bottom: 1px solid #e8eef4; }
    td { padding: .5rem .6rem; border-bottom: 1px solid #f0f4f8; color: #4a6080; }
    td:first-child { color: #1a2535; }
    tr:last-child td { border-bottom: none; }
    tr.has-image { cursor: pointer; }
    tr.has-image:hover td { background: #f5f8fc; }
    .empty { color: #7a90a8; font-size: .85rem; }
    #no-cameras { color: #7a90a8; font-size: .9rem; }
    .img-icon { font-size: .7rem; color: #2e7dd4; margin-left: .3rem; }
    .gap-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
                 gap: 1.2rem; align-items: start; }
    .gap-stats h3 { font-size: .8rem; font-weight: 600; color: #1a2535; margin-bottom: .3rem; }
    .gap-stats td.num, .gap-stats th.num { text-align: right; font-variant-numeric: tabular-nums; }
    .gap-stats tr.clean td { color: #9fb0c3; }
    .gap-stats .more { margin-top: .4rem; font-size: .78rem; color: #2e7dd4; cursor: pointer;
                       background: none; border: none; padding: 0; }
    /* Modal */
    #modal-overlay { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.7);
                     z-index: 1000; align-items: center; justify-content: center; }
    #modal-overlay.open { display: flex; }
    #modal-box { background: #fff; border-radius: 12px; padding: 1rem; max-width: 90vw;
                 max-height: 90vh; overflow: auto; box-shadow: 0 8px 32px rgba(0,0,0,.3); }
    #modal-box img { display: block; max-width: 100%; border-radius: 6px; }
    #modal-meta { font-size: .8rem; color: #7a90a8; margin-bottom: .6rem; }
    #modal-close { float: right; cursor: pointer; font-size: 1.2rem; color: #7a90a8;
                   line-height: 1; margin-left: 1rem; }
    #modal-close:hover { color: #1a2535; }
  </style>
</head>
<body>
  <div id="modal-overlay" onclick="closeModal(event)">
    <div id="modal-box">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:.6rem">
        <div id="modal-meta"></div>
        <span id="modal-close" onclick="closeModal()">&times;</span>
      </div>
      <img id="modal-img" src="" alt="Motion screenshot">
    </div>
  </div>
  <h1>Cameras</h1>
  <div class="nav">
    <a href="/camera/zones" id="zones-link" style="display:none">Edit Zones &rarr;</a>
  </div>
  <div class="cam-tabs" id="cam-tabs"></div>
  <div id="no-cameras" style="display:none">
    No cameras configured. Run <code>smart-home configure-camera</code> on the server.
  </div>
  <div id="main" style="display:none">
    <div class="panel">
      <div class="feed-wrap">
        <img id="feed" src="" alt="Camera feed">
        <div id="feed-error">
          <div class="fe-title">No video from this camera</div>
          <div class="fe-detail"></div>
          <div class="fe-time"></div>
        </div>
      </div>
      <div class="feed-actions">
        <span><span class="live-dot"></span>Live</span>
        <button class="btn" onclick="toggleLive()">Pause</button>
        <button class="btn" id="flip-btn" onclick="flipCam()">Flip 180°</button>
        <a class="btn" id="settings-link" href="#" target="_blank" rel="noopener">Camera Settings &rarr;</a>
      </div>
    </div>
    <div class="panel">
      <div class="section-title">Vehicle Model Runs</div>
      <div id="modelruns-wrap"><p class="empty">Loading&hellip;</p></div>
    </div>
    <div class="panel" id="events-panel" style="display:none">
      <div class="section-title">Vehicle Events
        <span style="text-transform:none;letter-spacing:0;font-weight:400;color:#9fb0c3">&mdash; departures &amp; arrivals, kept as test footage (&plusmn;2&nbsp;min clips)</span>
      </div>
      <div id="vehicle-events-wrap"><p class="empty">Loading&hellip;</p></div>
    </div>
    <div class="panel" id="driveway-panel" style="display:none">
      <div class="section-title">Driveway Alerts
        <span style="text-transform:none;letter-spacing:0;font-weight:400;color:#9fb0c3">&mdash; every vehicle crossing of the alert zone and what was decided</span>
      </div>
      <div id="driveway-wrap"><p class="empty">Loading&hellip;</p></div>
    </div>
    <div class="panel" id="gaps-panel" style="display:none">
      <div class="section-title" style="display:flex;justify-content:space-between;align-items:center">
        <span>Footage Gaps</span>
        <a id="gaps-log-link" href="#" style="text-transform:none;letter-spacing:0;font-weight:500;color:#2e7dd4;text-decoration:none">Full gap log &rarr;</a>
      </div>
      <div id="gaps-summary" style="margin-bottom:.8rem;font-size:.9rem"></div>
      <div id="gaps-wrap" class="gap-stats"><p class="empty">Loading&hellip;</p></div>
    </div>
    <div class="panel" id="vitals-panel" style="display:none">
      <div class="section-title" style="display:flex;justify-content:space-between;align-items:center;margin-bottom:.8rem">
        <span>Camera Vitals</span>
        <span id="vitals-range-btns" style="display:flex;gap:.4rem">
          <button onclick="loadVitals(0.125)" data-days="0.125" style="background:#fff;border:1px solid #d0dce8;border-radius:5px;padding:.2rem .6rem;cursor:pointer;font-size:.75rem;color:#4a6080">3h</button>
          <button onclick="loadVitals(1)" data-days="1" style="background:#2e7dd4;border:1px solid #2e7dd4;border-radius:5px;padding:.2rem .6rem;cursor:pointer;font-size:.75rem;color:#fff">24h</button>
          <button onclick="loadVitals(7)" data-days="7" style="background:#fff;border:1px solid #d0dce8;border-radius:5px;padding:.2rem .6rem;cursor:pointer;font-size:.75rem;color:#4a6080">7d</button>
        </span>
      </div>
      <div id="vrow-temp">
        <div style="font-size:.72rem;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em;font-weight:600;margin-bottom:.3rem">Temperature (&deg;C)</div>
        <canvas id="chart-temp" height="80"></canvas>
      </div>
      <div id="vrow-rssi">
        <div style="font-size:.72rem;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em;font-weight:600;margin:.9rem 0 .3rem">WiFi Signal (dBm)</div>
        <canvas id="chart-rssi" height="80"></canvas>
      </div>
      <div id="vrow-heap">
        <div style="font-size:.72rem;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em;font-weight:600;margin:.9rem 0 .3rem">Free Heap (KB)</div>
        <canvas id="chart-heap" height="80"></canvas>
      </div>
      <div id="vrow-uptime">
        <div style="font-size:.72rem;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em;font-weight:600;margin:.9rem 0 .3rem">Uptime (seconds)</div>
        <canvas id="chart-uptime" height="80"></canvas>
      </div>
      <div id="vrow-psram">
        <div style="font-size:.72rem;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em;font-weight:600;margin:.9rem 0 .3rem">PSRAM Total (KB)</div>
        <canvas id="chart-psram" height="80"></canvas>
      </div>
      <div id="vrow-frameage">
        <div style="font-size:.72rem;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em;font-weight:600;margin:.9rem 0 .3rem">Frame Age (s) &mdash; stream freshness</div>
        <canvas id="chart-frameage" height="80"></canvas>
      </div>
      <div id="vrow-restarts">
        <div style="font-size:.72rem;color:#7a90a8;text-transform:uppercase;letter-spacing:.06em;font-weight:600;margin:.9rem 0 .3rem">ffmpeg Restarts (cumulative)</div>
        <canvas id="chart-restarts" height="80"></canvas>
      </div>
    </div>
  </div>

<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
let cameras = [], activeCam = null, liveInterval = null, live = true;

function fmtDt(ts) {
  return new Date(ts).toLocaleString(undefined, {month:'short',day:'numeric',hour:'numeric',minute:'2-digit',second:'2-digit'});
}

function toggleLive() {
  live = !live;
  document.querySelector(".feed-actions button").textContent = live ? "Pause" : "Resume";
  if (live) startLive(); else { clearInterval(liveInterval); liveInterval = null; }
}

function startLive() {
  clearInterval(liveInterval);
  refreshFrame();
  liveInterval = setInterval(refreshFrame, 2000);
}

let feedObjectUrl = null;
async function refreshFrame() {
  if (!activeCam) return;
  const img = document.getElementById("feed");
  try {
    const resp = await fetch(
      `/api/camera/snapshot/${encodeURIComponent(activeCam)}?t=${Date.now()}`,
      { cache: "no-store" });
    if (!resp.ok) {
      let detail = "";
      try { detail = (await resp.text()).trim(); } catch (e) {}
      showFeedError(detail || `The camera source returned HTTP ${resp.status}.`);
      return;
    }
    const blob = await resp.blob();
    if (feedObjectUrl) URL.revokeObjectURL(feedObjectUrl);
    feedObjectUrl = URL.createObjectURL(blob);
    img.src = feedObjectUrl;
    img.style.display = "";
    document.getElementById("feed-error").style.display = "none";
  } catch (e) {
    showFeedError("Can't reach the smart-home server to load the feed: " + e.message);
  }
}

function showFeedError(detail) {
  document.getElementById("feed").style.display = "none";
  const box = document.getElementById("feed-error");
  // textContent, not innerHTML: the detail may include raw ffmpeg output.
  box.querySelector(".fe-detail").textContent = detail;
  box.querySelector(".fe-time").textContent =
    "retrying every 2s · last checked " + new Date().toLocaleTimeString();
  box.style.display = "flex";
}

async function flipCam() {
  if (!activeCam) return;
  const data = await fetchJSON(`/api/camera/flip/${encodeURIComponent(activeCam)}`, { method: "POST" });
  document.getElementById("flip-btn").textContent = data.flipped ? "Unflip" : "Flip 180°";
  refreshFrame();
}

async function loadModelRuns() {
  if (!activeCam) return;
  const data = await fetchJSON(`/api/camera/model-runs/${encodeURIComponent(activeCam)}`);
  const wrap = document.getElementById("modelruns-wrap");
  if (!data || !data.length) {
    wrap.innerHTML = '<p class="empty">No model runs yet. The watcher calls the model only when the scene changes.</p>';
    return;
  }
  const colors = { present: "#1f9d55", absent: "#7a90a8", error: "#c0392b" };
  const tbody = document.createElement("tbody");
  data.forEach(r => {
    let result, state;
    if (r.status !== "ok") { state = "error"; result = "error"; }
    else if (r.present) { state = "present"; result = "vehicle" + (r.vehicle_type ? " (" + r.vehicle_type + ")" : ""); }
    else { state = "absent"; result = "empty"; }
    const dur = r.duration_ms != null ? " · " + (r.duration_ms / 1000).toFixed(1) + "s" : "";
    const tr = document.createElement("tr");
    tr.title = r.detail || "";
    tr.innerHTML = `
      <td>${fmtDt(r.ts)}</td>
      <td>${r.zone || ""} — ${r.reason || ""}</td>
      <td style="color:${colors[state]};font-weight:600">${result}</td>
      <td style="color:#7a90a8;font-size:.8rem">${r.model || ""}${dur}</td>`;
    tbody.appendChild(tr);
  });
  wrap.innerHTML = "";
  const table = document.createElement("table");
  table.innerHTML = "<thead><tr><th>Time</th><th>Trigger</th><th>Result</th><th>Model</th></tr></thead>";
  table.appendChild(tbody);
  wrap.appendChild(table);
}

function fmtDur(s) {
  if (s == null) return "";
  if (s < 60) return (s < 10 ? s.toFixed(1) : Math.round(s)) + "s";
  const m = Math.floor(s / 60), r = Math.round(s % 60);
  return m + "m" + (r ? " " + r + "s" : "");
}

// Longer form than fmtDur, for totals that can run to hours.
function fmtTotal(s) {
  if (!s) return "0s";
  if (s < 3600) return fmtDur(s);
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return h + "h" + (m ? " " + m + "m" : "");
}

const GAP_ROWS_SHOWN = { day: 14, month: 12, year: 10 };
const gapExpanded = {};

function gapPeriodLabel(kind, key) {
  if (kind === "day") {
    const [y, m, d] = key.split("-").map(Number);
    return new Date(y, m - 1, d).toLocaleDateString(undefined, {weekday:'short', month:'short', day:'numeric', year:'numeric'});
  }
  if (kind === "month") {
    const [y, m] = key.split("-").map(Number);
    return new Date(y, m - 1, 1).toLocaleDateString(undefined, {month:'long', year:'numeric'});
  }
  return key;
}

function gapStatsTable(kind, title, rows) {
  const box = document.createElement("div");
  const h = document.createElement("h3");
  h.textContent = title;
  box.appendChild(h);
  if (!rows.length) {
    box.insertAdjacentHTML("beforeend", '<p class="empty">No data yet.</p>');
    return box;
  }
  const limit = gapExpanded[kind] ? rows.length : GAP_ROWS_SHOWN[kind];
  const table = document.createElement("table");
  table.innerHTML = '<thead><tr><th>' + {day:'Day', month:'Month', year:'Year'}[kind]
    + '</th><th class="num">Gaps</th><th class="num">Missing</th><th class="num">% missing</th>'
    + '<th class="num">Longest</th></tr></thead>';
  const tbody = document.createElement("tbody");
  rows.slice(0, limit).forEach(r => {
    const tr = document.createElement("tr");
    if (!r.count && !r.missing_s) tr.className = "clean";
    const pct = r.pct == null ? "" : (r.pct < 0.01 && r.pct > 0 ? "<0.01%" : r.pct.toFixed(2) + "%");
    tr.innerHTML = `
      <td>${gapPeriodLabel(kind, r.period)}${r.in_progress ? ' <span style="color:#9fb0c3;font-size:.75rem">(so far)</span>' : ''}</td>
      <td class="num">${r.count}</td>
      <td class="num" style="${r.missing_s ? 'color:#c0392b;font-weight:600' : ''}">${fmtTotal(r.missing_s)}</td>
      <td class="num">${pct}</td>
      <td class="num">${r.longest_s ? fmtDur(r.longest_s) : '&mdash;'}</td>`;
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  box.appendChild(table);
  if (rows.length > GAP_ROWS_SHOWN[kind]) {
    const more = document.createElement("button");
    more.className = "more";
    more.textContent = gapExpanded[kind] ? "Show fewer" : `Show all ${rows.length}`;
    more.onclick = () => { gapExpanded[kind] = !gapExpanded[kind]; loadFootageGaps(); };
    box.appendChild(more);
  }
  return box;
}

async function loadFootageGaps() {
  if (!activeCam) return;
  const panel = document.getElementById("gaps-panel");
  const summary = document.getElementById("gaps-summary");
  const wrap = document.getElementById("gaps-wrap");
  document.getElementById("gaps-log-link").href = `/camera/footage-gaps?cam=${encodeURIComponent(activeCam)}`;
  let data;
  try {
    data = await fetchJSON(`/api/camera/footage-gaps/${encodeURIComponent(activeCam)}/stats`);
  } catch (e) {
    // fetchJSON raised the banner; also say so in the panel instead of "Loading…".
    panel.style.display = "";
    wrap.innerHTML = "";
    const p = document.createElement("p");
    p.className = "empty";
    p.style.color = "#c0392b";
    p.textContent = "Could not load footage-gap statistics: " + e.message;
    wrap.appendChild(p);
    return;
  }
  if (data && data.supported === false) { panel.style.display = "none"; return; }
  panel.style.display = "";
  const count = data.count || 0;
  const thr = data.threshold_s;
  const since = data.since ? ' since ' + fmtDt(data.since.replace(' ', 'T')) : '';
  if (!count) {
    summary.innerHTML = '<span style="color:#1f9d55;font-weight:700">&#9679; Smooth</span>'
      + ' &mdash; no footage gaps recorded' + (thr ? ' (over ' + thr + 's)' : '') + '.';
  } else {
    summary.innerHTML = '<span style="color:#c0392b;font-weight:700">&#9679; '
      + count + ' gap' + (count === 1 ? '' : 's') + '</span> &mdash; '
      + fmtTotal(data.missing_s) + ' of footage missing' + since
      + (thr ? ' (gaps over ' + thr + 's)' : '') + '.';
  }
  wrap.innerHTML = "";
  wrap.appendChild(gapStatsTable("day", "Per day", data.day || []));
  wrap.appendChild(gapStatsTable("month", "Per month", data.month || []));
  wrap.appendChild(gapStatsTable("year", "Per year", data.year || []));
}

async function loadDrivewayAlerts() {
  const panel = document.getElementById("driveway-panel");
  const wrap = document.getElementById("driveway-wrap");
  let data;
  try { data = await fetchJSON(`/api/driveway-alerts?limit=30`); }
  catch (e) {
    panel.style.display = "";
    wrap.innerHTML = "";
    const p = document.createElement("p");
    p.className = "empty"; p.style.color = "#c0392b";
    p.textContent = "Could not load driveway alerts: " + e.message;
    wrap.appendChild(p);
    return;
  }
  data = data.filter(a => a.camera === activeCam);
  panel.style.display = "";
  if (!data.length) {
    wrap.innerHTML = '<p class="empty">No vehicles have crossed the alert zone yet.</p>';
    return;
  }
  const colors = { alerted: "#1f9d55", pending: "#d68910", own_vehicle: "#7f8c8d",
                   outbound: "#7f8c8d", no_vehicle: "#7f8c8d" };
  const tbl = document.createElement("table");
  tbl.className = "events-table";
  tbl.style.width = "100%";
  const tbody = document.createElement("tbody");
  data.forEach(a => {
    const tr = document.createElement("tr");
    const tdImg = document.createElement("td");
    tdImg.style.width = "170px";
    if (a.has_image) {
      const link = document.createElement("a");
      link.href = `/api/driveway-alerts/${a.id}/image.jpg`; link.target = "_blank";
      const img = document.createElement("img");
      img.src = link.href; img.loading = "lazy";
      img.style.cssText = "width:160px;border-radius:4px;display:block";
      link.appendChild(img); tdImg.appendChild(link);
    }
    const tdInfo = document.createElement("td");
    tdInfo.style.verticalAlign = "top";
    const head = document.createElement("div");
    const badge = document.createElement("span");
    badge.textContent = a.status.replace("_", " ") + (a.notified ? " · pushed" : "");
    badge.style.cssText = `background:${colors[a.status] || "#c0392b"};color:#fff;border-radius:4px;padding:.05rem .45rem;font-size:.75rem;margin-right:.5rem`;
    head.appendChild(badge);
    head.appendChild(document.createTextNode(`${fmtDt(a.ts.replace(' ', 'T'))} · ${a.direction}`));
    tdInfo.appendChild(head);
    const what = [a.color, a.make_model, a.vehicle_type].filter(Boolean).join(" ");
    if (what) {
      const d = document.createElement("div");
      d.style.cssText = "font-weight:600;margin-top:.3rem";
      d.textContent = what + (a.markings ? ` (${a.markings})` : "");
      tdInfo.appendChild(d);
    }
    for (const [txt, css] of [[a.description, "margin-top:.2rem"],
                              [a.detail, "margin-top:.2rem;color:#9fb0c3;font-size:.8rem"]]) {
      if (!txt) continue;
      const d = document.createElement("div");
      d.style.cssText = css; d.textContent = txt;
      tdInfo.appendChild(d);
    }
    tr.appendChild(tdImg); tr.appendChild(tdInfo);
    tbody.appendChild(tr);
  });
  tbl.appendChild(tbody);
  wrap.innerHTML = "";
  wrap.appendChild(tbl);
}

async function loadVehicleEvents(opts) {
  if (!activeCam) return;
  // The 30s auto-refresh re-renders this table, which would tear down a clip the
  // user is watching (wrap.innerHTML below). Skip the auto-refresh while a clip is
  // open and hasn't finished, so it plays to the end. Manual refreshes (after an
  // edit/delete) pass no opts and always update.
  if (opts && opts.auto) {
    const openVid = document.querySelector('tr[data-cliprow] video');
    if (openVid && !openVid.ended) return;
  }
  let data;
  try { data = await fetchJSON(`/api/camera/events/${encodeURIComponent(activeCam)}`); }
  catch (e) { return; }
  const panel = document.getElementById("events-panel");
  const wrap = document.getElementById("vehicle-events-wrap");
  panel.style.display = "";
  if (!data || !data.length) {
    wrap.innerHTML = '<p class="empty">No vehicle events detected yet. Departures and arrivals will appear here, each with a saved ±2min clip.</p>';
    return;
  }
  const colors = { left: "#c0392b", returned: "#1f9d55", mail_delivery: "#2e7dd4" };
  const mkbtn = (label, extra) => {
    const b = document.createElement("button");
    b.className = "btn";
    b.style.cssText = "padding:.22rem .6rem;font-size:.78rem;" + (extra || "");
    b.textContent = label;
    return b;
  };
  const tbody = document.createElement("tbody");
  data.forEach(ev => {
    const tr = document.createElement("tr");
    const tdDet = document.createElement("td");
    tdDet.appendChild(document.createTextNode(fmtDt(ev.ts.replace(' ', 'T'))));
    if (ev.corrected_ts) {
      const c = document.createElement("div");
      c.style.cssText = "font-size:.72rem;color:#1f9d55;font-weight:600";
      c.textContent = "✓ corrected: " + fmtDt(ev.corrected_ts.replace(' ', 'T'));
      tdDet.appendChild(c);
    }
    tr.appendChild(tdDet);
    const tdEv = document.createElement("td");
    tdEv.style.cssText = "color:" + (colors[ev.event] || "#4a6080") + ";font-weight:600";
    tdEv.textContent = ev.event;
    if (ev.inaccurate) {
      const badge = document.createElement("span");
      badge.textContent = "estimated";
      badge.title = "Imprecise time (e.g. across a footage gap) — never used as a test fixture";
      badge.style.cssText = "margin-left:.4rem;font-size:.66rem;font-weight:600;color:#9a6a00;" +
        "background:#fdf0d5;border:1px solid #f0d8a0;border-radius:4px;padding:.05rem .3rem;vertical-align:middle";
      tdEv.appendChild(badge);
    }
    tr.appendChild(tdEv);
    const tdType = document.createElement("td");
    tdType.style.cssText = "color:#7a90a8;font-size:.8rem";
    tdType.textContent = ev.vehicle_type || "";
    tr.appendChild(tdType);
    const tdClip = document.createElement("td");
    if (ev.has_clip) {
      const b = mkbtn("▶ view");
      b.onclick = () => toggleEventClip(ev.id, tr);
      tdClip.appendChild(b);
    } else {
      tdClip.innerHTML = '<span style="color:#b0bcc9;font-size:.76rem">pending</span>';
    }
    tr.appendChild(tdClip);
    const tdCorr = document.createElement("td");
    const be = mkbtn("Edit time");
    be.onclick = () => editEventTime(ev);
    tdCorr.appendChild(be);
    tr.appendChild(tdCorr);
    const tdDel = document.createElement("td");
    const bd = mkbtn("Delete", "color:#c0392b;border-color:#e3b0ab");
    bd.title = "Delete this false detection and its clip";
    bd.onclick = () => deleteEvent(ev);
    tdDel.appendChild(bd);
    tr.appendChild(tdDel);
    tbody.appendChild(tr);
  });
  wrap.innerHTML = "";
  const table = document.createElement("table");
  table.innerHTML = "<thead><tr><th>Detected</th><th>Event</th><th>Type</th><th>Clip</th><th>True time</th><th></th></tr></thead>";
  table.appendChild(tbody);
  wrap.appendChild(table);
}

function toggleEventClip(id, tr) {
  const existing = document.querySelector('tr[data-cliprow="' + id + '"]');
  document.querySelectorAll('tr[data-cliprow]').forEach(r => r.remove());
  if (existing) return;  // it was open; now closed
  const vr = document.createElement("tr");
  vr.dataset.cliprow = String(id);
  const td = document.createElement("td");
  td.colSpan = 6;
  const v = document.createElement("video");
  v.controls = true;
  v.style.cssText = "max-width:100%;max-height:60vh;border-radius:6px;margin:.3rem 0";
  v.src = `/api/camera/events/${id}/clip`;
  v.onerror = () => { td.innerHTML = '<span class="empty">Could not load this clip.</span>'; };
  td.appendChild(v);
  vr.appendChild(td);
  tr.after(vr);
  v.play().catch(() => {});
}

async function editEventTime(ev) {
  const cur = ev.corrected_ts || ev.ts;
  const val = prompt(
    "Correct the true " + ev.event + " time (YYYY-MM-DD HH:MM:SS, local). " +
    "Leave blank to clear the correction:", cur);
  if (val === null) return;
  try {
    const r = await fetch(`/api/camera/events/${ev.id}/correct`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ts: val.trim() }) });
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      showNetworkError(e.error || ("HTTP " + r.status)); return;
    }
    clearNetworkError();
    loadVehicleEvents();
  } catch (e) { showNetworkError(e.message); }
}

async function deleteEvent(ev) {
  if (!confirm(`Delete this "${ev.event}" detection at ${ev.ts}?\nThis removes the event and its saved clip permanently.`)) return;
  try {
    const r = await fetch(`/api/camera/events/${ev.id}`, { method: "DELETE" });
    const res = await r.json().catch(() => ({}));
    if (!r.ok) { showNetworkError(res.error || ("HTTP " + r.status)); return; }
    if (res.warning) showNetworkError(res.warning); else clearNetworkError();
    loadVehicleEvents();
  } catch (e) { showNetworkError(e.message); }
}

function closeModal(evt) {
  if (evt && evt.target !== document.getElementById("modal-overlay") &&
      evt.target !== document.getElementById("modal-close")) return;
  document.getElementById("modal-overlay").classList.remove("open");
  document.getElementById("modal-img").src = "";
}

const vitalsCharts = {};
let vitalsRangeDays = 1;

function fmtUptime(s) {
  if (s == null) return "";
  if (s < 120)        return s + "s";
  if (s < 7200)       return Math.round(s / 60) + "m";
  if (s < 172800)     return (s / 3600).toFixed(1) + "h";
  return (s / 86400).toFixed(1) + "d";
}

function makeVitalsChart(id, color, yTickCb) {
  const yTicks = yTickCb ? { color: "#7a90a8", callback: yTickCb } : { color: "#7a90a8" };
  const yTooltip = yTickCb ? {
    plugins: { legend: { display: false }, tooltip: { callbacks: { label: ctx => fmtUptime(ctx.parsed.y) } } }
  } : { plugins: { legend: { display: false } } };
  return new Chart(document.getElementById(id), {
    type: "line",
    data: { datasets: [{ data: [], borderColor: color, backgroundColor: "transparent",
                         borderWidth: 1.5, pointRadius: 0, tension: 0 }] },
    options: {
      ...yTooltip,
      scales: {
        x: { type: "time", time: { tooltipFormat: "MMM d, h:mm a" },
             grid: { color: "#f0f4f8" }, ticks: { color: "#7a90a8", maxTicksLimit: 8 } },
        y: { grid: { color: "#f0f4f8" }, ticks: yTicks },
      },
    },
  });
}

async function loadVitals(days) {
  if (!activeCam) return;
  if (days !== undefined) {
    vitalsRangeDays = days;
    document.querySelectorAll("#vitals-range-btns button").forEach(b => {
      const active = parseFloat(b.dataset.days) === days;
      b.style.background = active ? "#2e7dd4" : "#fff";
      b.style.color = active ? "#fff" : "#4a6080";
      b.style.borderColor = active ? "#2e7dd4" : "#d0dce8";
    });
  }
  const data = await fetchJSON(`/api/camera/vitals/${encodeURIComponent(activeCam)}?days=${vitalsRangeDays}`);
  const panel = document.getElementById("vitals-panel");
  if (!data.length) { panel.style.display = "none"; return; }
  panel.style.display = "";
  // Only show charts for metrics this camera actually reports. ESP32 cams report
  // all of them; the RTSP/ffmpeg adapter (e.g. the Amcrest 'window' cam) reports
  // only uptime, so its temp/RSSI/heap/PSRAM graphs are hidden instead of blank.
  const vfields = { temp: "temp_c", rssi: "wifi_rssi", heap: "free_heap_kb",
                    uptime: "uptime_s", psram: "psram_total_kb",
                    frameage: "frame_age_s", restarts: "ffmpeg_restarts" };
  let anyVital = false;
  for (const k in vfields) {
    const has = data.some(r => r[vfields[k]] != null);
    const row = document.getElementById("vrow-" + k);
    if (row) row.style.display = has ? "" : "none";
    if (has) anyVital = true;
  }
  if (!anyVital) { panel.style.display = "none"; return; }
  if (!vitalsCharts.temp) {
    vitalsCharts.temp   = makeVitalsChart("chart-temp",   "#e07820");
    vitalsCharts.rssi   = makeVitalsChart("chart-rssi",   "#2e7dd4");
    vitalsCharts.heap   = makeVitalsChart("chart-heap",   "#2a9d6e");
    vitalsCharts.uptime = makeVitalsChart("chart-uptime", "#9b4dca", fmtUptime);
    vitalsCharts.psram  = makeVitalsChart("chart-psram",  "#c0392b");
    vitalsCharts.frameage = makeVitalsChart("chart-frameage", "#2a9d6e");
    vitalsCharts.restarts = makeVitalsChart("chart-restarts", "#e07820");
  }
  const now = new Date();
  const minTime = new Date(now - vitalsRangeDays * 86400000);
  vitalsCharts.temp.data.datasets[0].data   = data.map(r => ({ x: new Date(r.ts.replace(' ', 'T')), y: r.temp_c }));
  vitalsCharts.rssi.data.datasets[0].data   = data.map(r => ({ x: new Date(r.ts.replace(' ', 'T')), y: r.wifi_rssi }));
  vitalsCharts.heap.data.datasets[0].data   = data.map(r => ({ x: new Date(r.ts.replace(' ', 'T')), y: r.free_heap_kb }));
  vitalsCharts.uptime.data.datasets[0].data = data.map(r => ({ x: new Date(r.ts.replace(' ', 'T')), y: r.uptime_s }));
  vitalsCharts.psram.data.datasets[0].data  = data.map(r => ({ x: new Date(r.ts.replace(' ', 'T')), y: r.psram_total_kb }));
  vitalsCharts.frameage.data.datasets[0].data = data.map(r => ({ x: new Date(r.ts.replace(' ', 'T')), y: r.frame_age_s }));
  vitalsCharts.restarts.data.datasets[0].data = data.map(r => ({ x: new Date(r.ts.replace(' ', 'T')), y: r.ffmpeg_restarts }));
  Object.values(vitalsCharts).forEach(c => {
    c.options.scales.x.min = minTime;
    c.options.scales.x.max = now;
    c.update();
  });
}

function switchCam(name) {
  activeCam = name;
  document.querySelectorAll(".cam-tab").forEach(b =>
    b.classList.toggle("active", b.dataset.cam === name));
  document.getElementById("zones-link").href = `/camera/zones?cam=${encodeURIComponent(name)}`;
  document.getElementById("main").style.display = "";
  live = true;
  document.querySelector(".feed-actions button").textContent = "Pause";
  const cam = cameras.find(c => c.name === name);
  document.getElementById("flip-btn").textContent = cam && cam.flipped ? "Unflip" : "Flip 180°";
  document.getElementById("settings-link").href = cam && cam.url ? cam.url + "/" : "#";
  startLive();
  loadModelRuns();
  loadVehicleEvents();
  loadVitals();
  loadFootageGaps();
  setInterval(loadModelRuns, 30000);
  setInterval(() => loadVehicleEvents({ auto: true }), 30000);
  loadDrivewayAlerts();
  setInterval(loadDrivewayAlerts, 30000);
  setInterval(loadVitals, 60000);
  setInterval(loadFootageGaps, 60000);
}

async function init() {
  const data = await fetchJSON("/api/cameras");
  cameras = data;
  if (!cameras.length) {
    document.getElementById("no-cameras").style.display = "";
    return;
  }
  document.getElementById("zones-link").style.display = "";
  const tabs = document.getElementById("cam-tabs");
  cameras.forEach(c => {
    const btn = document.createElement("button");
    btn.className = "cam-tab";
    btn.dataset.cam = c.name;
    btn.textContent = c.name;
    btn.onclick = () => switchCam(c.name);
    tabs.appendChild(btn);
  });
  switchCam(cameras[0].name);
}

document.addEventListener("keydown", e => {
  if (e.key === "Escape") closeModal();
});

init();
</script>
</body>
</html>"""


_CAMERA_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Camera Zones &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.2rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .cam-tabs { display: flex; gap: .4rem; margin-bottom: 1rem; flex-wrap: wrap; }
    .cam-tab { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px;
               padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .cam-tab:hover { background: #f0f4f8; }
    .cam-tab.active { background: #e07820; color: #fff; border-color: #e07820; }
    .editor { background: #fff; border-radius: 12px; padding: 1.2rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1rem; }
    .canvas-wrap { position: relative; display: inline-block; max-width: 100%; }
    canvas { display: block; max-width: 100%; cursor: crosshair; border-radius: 6px; }
    .controls { margin-top: 1rem; display: flex; gap: .6rem; flex-wrap: wrap; align-items: center; }
    .btn { padding: .38rem 1.1rem; border-radius: 6px; border: 1px solid #d0dce8; background: #fff;
           color: #4a6080; font-size: .85rem; font-weight: 500; cursor: pointer; transition: all .15s; }
    .btn:hover { background: #f0f4f8; border-color: #aabbc8; }
    .btn.primary { background: #2e7dd4; color: #fff; border-color: #2e7dd4; }
    .btn.primary:hover { background: #2568b8; }
    .btn.danger { background: #c0392b; color: #fff; border-color: #c0392b; }
    .btn.danger:hover { background: #a93226; }
    .zones-list { margin-top: 1.2rem; }
    .zone-row { display: flex; align-items: center; gap: .6rem; padding: .5rem .8rem;
                background: #f8fafc; border-radius: 8px; margin-bottom: .4rem; font-size: .85rem; }
    .zone-color { width: 14px; height: 14px; border-radius: 3px; flex-shrink: 0; }
    .zone-name { flex: 1; font-weight: 600; }
    .zone-sens { color: #7a90a8; font-size: .78rem; }
    .sens-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-right: .3rem; }
    .hint { font-size: .78rem; color: #7a90a8; margin-top: .5rem; }
    #status { font-size: .85rem; color: #2a9d6e; margin-top: .5rem; min-height: 1.2em; }
  </style>
</head>
<body>
  <h1>Camera Zones</h1>
  <div class="cam-tabs" id="cam-tabs"></div>
  <div id="no-cameras" style="display:none;color:#7a90a8;font-size:.9rem;">
    No cameras configured. Run <code>smart-home configure-camera</code> on the server.
  </div>
  <div class="editor" id="editor" style="display:none">
    <div class="canvas-wrap">
      <canvas id="canvas"></canvas>
    </div>
    <p class="hint" id="hint">Click the frame to place polygon points; click near the first point to close. Select a zone, then: drag a corner handle to move it, double-click a corner to delete it, or click an edge to add one. Escape cancels drawing. Remember to Save Zones.</p>
    <div class="controls">
      <button class="btn" onclick="refreshFrame()">&#8635; Refresh Frame</button>
      <button class="btn" id="btn-cancel" onclick="cancelDraw()" style="display:none">Cancel</button>
      <button class="btn danger" id="btn-delete" onclick="deleteSelected()" disabled>Delete Zone</button>
      <span class="sens-label">Sensitivity</span>
      <input id="sens" type="range" min="1" max="30" value="5" style="width:100px">
      <span id="sens-val" style="font-size:.82rem;color:#4a6080">5%</span>
      <button class="btn primary" onclick="saveZones()">Save Zones</button>
    </div>
    <div id="status"></div>
    <div class="zones-list" id="zones-list"></div>
  </div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const COLORS = ["#e07820","#2e7dd4","#2a9d6e","#9b4dca","#c0392b","#16a085","#d35400","#8e44ad"];
let cameras = [], activeCam = null;
let zones = [], selectedIdx = -1;
// Polygon drawing state
let drawing = false, currentPoly = [], mousePos = null;
const CLOSE_RADIUS = 0.02; // normalized distance to snap-close
let draggingVertex = null;  // {zi, pi} while dragging an existing vertex
let suppressClick = false;  // skip the click event that trails a vertex drag
const VERTEX_GRAB = 0.02;   // normalized radius to grab a vertex handle
const EDGE_HIT = 0.015;     // normalized distance to an edge to add a vertex

const canvas = document.getElementById("canvas");
const ctx = canvas.getContext("2d");
const img = new Image();

img.onload = () => {
  canvas.width  = img.naturalWidth;
  canvas.height = img.naturalHeight;
  redraw();
};

document.getElementById("sens").oninput = function() {
  document.getElementById("sens-val").textContent = this.value + "%";
  if (selectedIdx >= 0) {
    zones[selectedIdx].sensitivity = parseFloat(this.value) / 100;
  }
};

function clientToCanvas(e) {
  const r = canvas.getBoundingClientRect();
  return [
    (e.clientX - r.left) / r.width,
    (e.clientY - r.top)  / r.height,
  ];
}

function dist(ax, ay, bx, by) {
  return Math.sqrt((ax - bx) ** 2 + (ay - by) ** 2);
}

function pointInPolygon(px, py, points) {
  let inside = false;
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    const [xi, yi] = points[i], [xj, yj] = points[j];
    if ((yi > py) !== (yj > py) && px < (xj - xi) * (py - yi) / (yj - yi) + xi)
      inside = !inside;
  }
  return inside;
}

// Nearest grabbable vertex to (px,py): the selected zone wins, then topmost.
function findVertexAt(px, py) {
  const order = [];
  if (selectedIdx >= 0) order.push(selectedIdx);
  for (let i = zones.length - 1; i >= 0; i--) if (i !== selectedIdx) order.push(i);
  for (const zi of order) {
    const pts = (zones[zi] && zones[zi].points) || [];
    for (let pi = 0; pi < pts.length; pi++) {
      if (dist(px, py, pts[pi][0], pts[pi][1]) < VERTEX_GRAB) return { zi, pi };
    }
  }
  return null;
}

// Distance from point (px,py) to segment (ax,ay)-(bx,by), normalized coords.
function distToSeg(px, py, ax, ay, bx, by) {
  const dx = bx - ax, dy = by - ay;
  const l2 = dx * dx + dy * dy;
  if (l2 === 0) return dist(px, py, ax, ay);
  let t = ((px - ax) * dx + (py - ay) * dy) / l2;
  t = Math.max(0, Math.min(1, t));
  return dist(px, py, ax + t * dx, ay + t * dy);
}

// If (px,py) is near an edge of zone zi, return the index at which to insert a
// new vertex (after the edge's start point), else null.
function findEdgeAt(px, py, zi) {
  const pts = (zones[zi] && zones[zi].points) || [];
  if (pts.length < 2) return null;
  let best = null, bestD = EDGE_HIT;
  for (let i = 0; i < pts.length; i++) {
    const a = pts[i], b = pts[(i + 1) % pts.length];
    const d = distToSeg(px, py, a[0], a[1], b[0], b[1]);
    if (d < bestD) { bestD = d; best = i + 1; }
  }
  return best;
}

// Grab a vertex (if any) on mousedown so it can be dragged. Selecting its zone
// here, and suppressing the trailing click, keeps this from also starting or
// re-selecting a polygon.
canvas.addEventListener("mousedown", e => {
  if (drawing) return;
  const [px, py] = clientToCanvas(e);
  const hit = findVertexAt(px, py);
  if (hit) {
    draggingVertex = hit;
    if (selectedIdx !== hit.zi) selectZone(hit.zi);
    e.preventDefault();
  }
});

// Double-click a vertex to delete it (a zone must keep at least 3 points).
canvas.addEventListener("dblclick", e => {
  if (drawing) return;
  const [px, py] = clientToCanvas(e);
  const hit = findVertexAt(px, py);
  if (!hit) return;
  e.preventDefault();
  const z = zones[hit.zi];
  if (z.points.length <= 3) {
    setStatus("A zone needs at least 3 corners — can't delete this one.", true);
    return;
  }
  z.points.splice(hit.pi, 1);
  if (selectedIdx !== hit.zi) selectZone(hit.zi);
  renderZoneList();
  redraw();
});

canvas.addEventListener("mousemove", e => {
  mousePos = clientToCanvas(e);
  if (draggingVertex) {
    const z = zones[draggingVertex.zi];
    z.points[draggingVertex.pi] = [
      Math.min(1, Math.max(0, mousePos[0])),
      Math.min(1, Math.max(0, mousePos[1])),
    ];
    redraw();
    return;
  }
  if (drawing) { redraw(); return; }
  // Hover affordance: show a move cursor over a grabbable handle.
  canvas.style.cursor = findVertexAt(mousePos[0], mousePos[1]) ? "move" : "crosshair";
});

// mouseup on window so releasing outside the canvas still ends the drag.
window.addEventListener("mouseup", () => {
  if (draggingVertex) {
    draggingVertex = null;
    suppressClick = true;   // the click that follows must not add/select
    renderZoneList();
    redraw();
  }
});

canvas.addEventListener("mouseleave", () => { mousePos = null; });

canvas.addEventListener("click", e => {
  if (suppressClick) { suppressClick = false; return; }
  const [px, py] = clientToCanvas(e);

  if (drawing) {
    // Close polygon if near first point and have >= 3 points
    if (currentPoly.length >= 3 && dist(px, py, currentPoly[0][0], currentPoly[0][1]) < CLOSE_RADIUS) {
      finishPolygon();
      return;
    }
    currentPoly.push([px, py]);
    redraw();
    return;
  }

  // Edge-add: with a zone selected, click on one of its edges to insert a new
  // vertex there. (A click exactly on a vertex is intercepted by mousedown for
  // dragging and suppressed, so this only fires on an edge, not a corner.)
  if (selectedIdx >= 0) {
    const ins = findEdgeAt(px, py, selectedIdx);
    if (ins !== null) {
      zones[selectedIdx].points.splice(ins, 0, [px, py]);
      renderZoneList();
      redraw();
      return;
    }
  }

  // Check if clicking an existing zone
  for (let i = zones.length - 1; i >= 0; i--) {
    if (pointInPolygon(px, py, zones[i].points)) {
      selectZone(i);
      return;
    }
  }

  // Start new polygon
  drawing = true;
  currentPoly = [[px, py]];
  selectedIdx = -1;
  document.getElementById("btn-delete").disabled = true;
  document.getElementById("btn-cancel").style.display = "";
  document.getElementById("hint").textContent = "Keep clicking to add points. Click near the first point (shown in white) to close the polygon.";
  redraw();
});

document.addEventListener("keydown", e => {
  if (e.key === "Escape") cancelDraw();
  if ((e.key === "Enter" || e.key === "Return") && drawing && currentPoly.length >= 3) finishPolygon();
});

function cancelDraw() {
  drawing = false;
  currentPoly = [];
  document.getElementById("btn-cancel").style.display = "none";
  document.getElementById("hint").textContent = "Click the frame to place polygon points; click near the first point to close. Select a zone, then: drag a corner handle to move it, double-click a corner to delete it, or click an edge to add one. Escape cancels drawing. Remember to Save Zones.";
  redraw();
}

function finishPolygon() {
  const name = prompt("Zone name:", `zone-${zones.length + 1}`);
  if (!name) { cancelDraw(); return; }
  const sens = parseFloat(document.getElementById("sens").value) / 100;
  zones.push({ name, points: currentPoly.slice(), sensitivity: sens });
  selectedIdx = zones.length - 1;
  document.getElementById("btn-delete").disabled = false;
  drawing = false;
  currentPoly = [];
  document.getElementById("btn-cancel").style.display = "none";
  document.getElementById("hint").textContent = "Click the frame to place polygon points; click near the first point to close. Select a zone, then: drag a corner handle to move it, double-click a corner to delete it, or click an edge to add one. Escape cancels drawing. Remember to Save Zones.";
  renderZoneList();
  redraw();
}

function redraw() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(img, 0, 0);
  const cw = canvas.width, ch = canvas.height;
  const lw = Math.max(1.5, cw / canvas.getBoundingClientRect().width * 1.5);

  // Draw completed zones
  zones.forEach((z, i) => {
    if (!z.points || z.points.length < 2) return;
    const color = COLORS[i % COLORS.length];
    const sel = i === selectedIdx;
    ctx.beginPath();
    ctx.moveTo(z.points[0][0] * cw, z.points[0][1] * ch);
    for (let k = 1; k < z.points.length; k++)
      ctx.lineTo(z.points[k][0] * cw, z.points[k][1] * ch);
    ctx.closePath();
    ctx.fillStyle = color + (sel ? "55" : "33");
    ctx.fill();
    ctx.strokeStyle = color;
    ctx.lineWidth = sel ? lw * 2 : lw;
    ctx.setLineDash([]);
    ctx.stroke();
    // Vertex dots. For the selected zone they are larger with a white ring so
    // they read as draggable handles.
    z.points.forEach(([px, py]) => {
      ctx.beginPath();
      ctx.arc(px * cw, py * ch, sel ? lw * 3 : lw * 1.5, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      if (sel) {
        ctx.strokeStyle = "#fff";
        ctx.lineWidth = lw;
        ctx.stroke();
      }
    });
    // Label
    const cx = z.points.reduce((s, p) => s + p[0], 0) / z.points.length;
    const cy = z.points.reduce((s, p) => s + p[1], 0) / z.points.length;
    ctx.fillStyle = "#fff";
    ctx.font = `bold ${Math.max(12, lw * 5)}px system-ui`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(z.name, cx * cw, cy * ch);
    ctx.textAlign = "left";
    ctx.textBaseline = "alphabetic";
  });

  // Draw in-progress polygon
  if (drawing && currentPoly.length > 0) {
    const color = COLORS[zones.length % COLORS.length];
    ctx.strokeStyle = color;
    ctx.lineWidth = lw;
    ctx.setLineDash([6 * lw, 3 * lw]);
    ctx.beginPath();
    ctx.moveTo(currentPoly[0][0] * cw, currentPoly[0][1] * ch);
    for (let k = 1; k < currentPoly.length; k++)
      ctx.lineTo(currentPoly[k][0] * cw, currentPoly[k][1] * ch);
    if (mousePos) ctx.lineTo(mousePos[0] * cw, mousePos[1] * ch);
    ctx.stroke();
    ctx.setLineDash([]);
    // Vertex dots; first one is white to show close target
    currentPoly.forEach(([px, py], k) => {
      ctx.beginPath();
      ctx.arc(px * cw, py * ch, lw * 2.5, 0, Math.PI * 2);
      ctx.fillStyle = k === 0 ? "#fff" : color;
      ctx.fill();
      ctx.strokeStyle = color;
      ctx.lineWidth = lw;
      ctx.stroke();
    });
    // Snap indicator
    if (mousePos && currentPoly.length >= 3 &&
        dist(mousePos[0], mousePos[1], currentPoly[0][0], currentPoly[0][1]) < CLOSE_RADIUS) {
      ctx.beginPath();
      ctx.arc(currentPoly[0][0] * cw, currentPoly[0][1] * ch, lw * 5, 0, Math.PI * 2);
      ctx.strokeStyle = "#fff";
      ctx.lineWidth = lw * 1.5;
      ctx.stroke();
    }
  }
}

function renderZoneList() {
  document.getElementById("zones-list").innerHTML = zones.map((z, i) => `
    <div class="zone-row" onclick="selectZone(${i})" style="cursor:pointer;outline:${i===selectedIdx?'2px solid '+COLORS[i%COLORS.length]:'none'}">
      <span class="zone-color" style="background:${COLORS[i % COLORS.length]}"></span>
      <span class="zone-name">${z.name}</span>
      <span class="zone-sens">sensitivity: ${Math.round((z.sensitivity||0.05)*100)}%  &middot;  ${(z.points||[]).length} points</span>
    </div>`).join("");
}

function selectZone(i) {
  if (drawing) return;
  selectedIdx = i;
  document.getElementById("btn-delete").disabled = false;
  document.getElementById("sens").value = Math.round((zones[i].sensitivity || 0.05) * 100);
  document.getElementById("sens-val").textContent = Math.round((zones[i].sensitivity || 0.05) * 100) + "%";
  renderZoneList();
  redraw();
}

function deleteSelected() {
  if (selectedIdx < 0) return;
  zones.splice(selectedIdx, 1);
  selectedIdx = -1;
  document.getElementById("btn-delete").disabled = true;
  renderZoneList();
  redraw();
}

function setStatus(msg, isError) {
  const st = document.getElementById("status");
  st.style.color = isError ? "#c0392b" : "#2a9d6e";
  st.textContent = msg;
  clearTimeout(st._t);
  st._t = setTimeout(() => { st.textContent = ""; }, 3000);
}

async function refreshFrame() {
  img.src = `/api/camera/snapshot/${encodeURIComponent(activeCam)}?t=${Date.now()}`;
}

async function loadZones() {
  const data = await fetchJSON(`/api/camera/zones/${encodeURIComponent(activeCam)}`);
  zones = data;
  renderZoneList();
  redraw();
}

async function saveZones() {
  const r = await fetch(`/api/camera/zones/${encodeURIComponent(activeCam)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(zones),
  });
  const st = document.getElementById("status");
  if (r.ok) {
    st.textContent = "✓ Zones saved.";
    setTimeout(() => st.textContent = "", 3000);
  } else {
    st.style.color = "#c0392b";
    st.textContent = "Error saving zones.";
  }
}

function switchCam(name) {
  activeCam = name;
  document.querySelectorAll(".cam-tab").forEach(b => b.classList.toggle("active", b.dataset.cam === name));
  document.getElementById("editor").style.display = "";
  zones = []; selectedIdx = -1; drawing = false; currentPoly = [];
  document.getElementById("btn-delete").disabled = true;
  document.getElementById("btn-cancel").style.display = "none";
  refreshFrame();
  loadZones();
}

async function init() {
  const data = await fetchJSON("/api/cameras");
  cameras = data;
  const tabs = document.getElementById("cam-tabs");
  if (!cameras.length) {
    document.getElementById("no-cameras").style.display = "";
    return;
  }
  tabs.innerHTML = cameras.map(c =>
    `<button class="cam-tab" data-cam="${c.name}" onclick="switchCam('${c.name}')">${c.name}</button>`
  ).join("");
  switchCam(cameras[0].name);
}

init();
</script>
</body>
</html>"""


@app.get("/camera")
def camera_page():
    return Response(_CAMERA_VIEW_PAGE, mimetype="text/html")


@app.get("/camera/zones")
def camera_zones_page():
    return Response(_CAMERA_PAGE, mimetype="text/html")


_FOOTAGE_GAP_LOG_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Footage Gap Log &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.2rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .cam-tabs { display: flex; gap: .4rem; margin-bottom: 1rem; flex-wrap: wrap; }
    .cam-tab { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px;
               padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; }
    .cam-tab.active { background: #e07820; color: #fff; border-color: #e07820; }
    .panel { background: #fff; border-radius: 12px; padding: 1.2rem;
             box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    #summary { margin-bottom: .8rem; font-size: .9rem; color: #4a6080; }
    table { width: 100%; border-collapse: collapse; font-size: .85rem; }
    th { text-align: left; color: #7a90a8; font-size: .72rem; text-transform: uppercase;
         letter-spacing: .06em; font-weight: 600; padding: .4rem .6rem; border-bottom: 1px solid #e8eef4; }
    td { padding: .5rem .6rem; border-bottom: 1px solid #f0f4f8; color: #4a6080; vertical-align: top; }
    td:first-child { color: #1a2535; white-space: nowrap; }
    td.dur { color: #c0392b; font-weight: 600; white-space: nowrap; text-align: right; }
    td.cause { color: #7a90a8; font-size: .8rem; word-break: break-word;
               font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    tr.day td { background: #f5f8fc; color: #1a2535; font-weight: 600; font-size: .78rem; }
    .empty { color: #7a90a8; font-size: .85rem; }
    .error { color: #c0392b; font-size: .9rem; }
  </style>
</head>
<body>
  <h1>Footage Gap Log</h1>
  <div class="nav"><a href="/camera">&larr; Cameras</a></div>
  <div class="cam-tabs" id="cam-tabs"></div>
  <div class="panel">
    <div id="summary"></div>
    <div id="wrap"><p class="empty">Loading&hellip;</p></div>
  </div>
<script>
function fail(msg) {
  const wrap = document.getElementById("wrap");
  wrap.innerHTML = "";
  const p = document.createElement("p");
  p.className = "error";
  p.textContent = "\\u26a0 " + msg;
  wrap.appendChild(p);
}
async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) {
    let detail = r.status + " " + r.statusText;
    try { const j = await r.json(); if (j.error) detail = j.error; } catch (e) {}
    throw new Error(detail);
  }
  return r.json();
}
function fmtDur(s) {
  if (s == null) return "";
  if (s < 60) return (s < 10 ? s.toFixed(1) : Math.round(s)) + "s";
  const m = Math.floor(s / 60), r = Math.round(s % 60);
  return m + "m" + (r ? " " + r + "s" : "");
}
function fmtTime(ts) {
  return new Date(ts.replace(" ", "T")).toLocaleTimeString(undefined, {hour:'numeric', minute:'2-digit', second:'2-digit'});
}
function fmtDay(ts) {
  return new Date(ts.slice(0, 10) + "T00:00").toLocaleDateString(undefined, {weekday:'long', month:'long', day:'numeric', year:'numeric'});
}

let activeCam = null;

async function load() {
  history.replaceState(null, "", "?cam=" + encodeURIComponent(activeCam));
  document.querySelectorAll(".cam-tab").forEach(b => b.classList.toggle("active", b.dataset.cam === activeCam));
  document.getElementById("summary").textContent = "";
  document.getElementById("wrap").innerHTML = '<p class="empty">Loading&hellip;</p>';
  let data;
  try { data = await fetchJSON(`/api/camera/footage-gaps/${encodeURIComponent(activeCam)}?limit=0`); }
  catch (e) { fail("Could not load the gap log: " + e.message); return; }
  if (data.supported === false) { fail("This camera has no footage-gap log (it isn't served by the RTSP adapter)."); return; }
  const gaps = data.recent || [];
  const thr = data.threshold_s;
  document.getElementById("summary").textContent = gaps.length
    ? `${gaps.length} gap${gaps.length === 1 ? "" : "s"}, ${fmtDur(data.missing_s)} missing in total` + (thr ? ` (gaps over ${thr}s are logged)` : "") + ". Newest first."
    : "No footage gaps logged" + (thr ? ` (over ${thr}s)` : "") + ".";
  const wrap = document.getElementById("wrap");
  wrap.innerHTML = "";
  if (!gaps.length) return;
  const table = document.createElement("table");
  table.innerHTML = "<thead><tr><th>Start</th><th>End</th><th style='text-align:right'>Missing</th><th>Cause</th></tr></thead>";
  const tbody = document.createElement("tbody");
  let day = null;
  gaps.forEach(g => {
    const start = g.gap_start || "";
    if (start.slice(0, 10) !== day) {
      day = start.slice(0, 10);
      const dayTotal = gaps.filter(x => (x.gap_start || "").slice(0, 10) === day)
                           .reduce((a, x) => a + (x.duration_s || 0), 0);
      const hr = document.createElement("tr");
      hr.className = "day";
      hr.innerHTML = `<td colspan="4"></td>`;
      hr.firstChild.textContent = (day ? fmtDay(start) : "Unknown date") + " \\u2014 " + fmtDur(dayTotal) + " missing";
      tbody.appendChild(hr);
    }
    const tr = document.createElement("tr");
    tr.innerHTML = `<td></td><td></td><td class="dur"></td><td class="cause"></td>`;
    tr.children[0].textContent = start ? fmtTime(start) : "?";
    tr.children[1].textContent = g.gap_end ? fmtTime(g.gap_end) : "?";
    tr.children[2].textContent = fmtDur(g.duration_s);
    // textContent, not innerHTML: the cause is raw ffmpeg output.
    tr.children[3].textContent = g.ffmpeg || "stream stalled";
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
}

async function init() {
  let cams;
  try { cams = await fetchJSON("/api/cameras"); }
  catch (e) { fail("Could not load the camera list: " + e.message); return; }
  if (!cams.length) { fail("No cameras configured."); return; }
  const want = new URLSearchParams(location.search).get("cam");
  activeCam = cams.some(c => c.name === want) ? want : cams[0].name;
  const tabs = document.getElementById("cam-tabs");
  cams.forEach(c => {
    const b = document.createElement("button");
    b.className = "cam-tab";
    b.dataset.cam = c.name;
    b.textContent = c.name;
    b.onclick = () => { activeCam = c.name; load(); };
    tabs.appendChild(b);
  });
  load();
}
init();
</script>
</body>
</html>"""


@app.get("/camera/footage-gaps")
def camera_footage_gap_log_page():
    return Response(_FOOTAGE_GAP_LOG_PAGE, mimetype="text/html")
# Garage door
# ---------------------------------------------------------------------------

@app.get("/api/garage")
def api_garage_list():
    from smart_home import garage as _garage
    return jsonify(_garage.load_config())


@app.get("/api/garage/<name>/status")
def api_garage_status(name):
    from smart_home import garage as _garage
    garages = _garage.load_config()
    g = next((x for x in garages if x["name"] == name), None)
    if g is None:
        return ("Not found", 404)
    try:
        status = _garage.get_status(g["ip"])
        with _conn() as conn:
            row_open = conn.execute(
                "SELECT ts FROM garage_events WHERE name=? AND state='open' ORDER BY ts DESC LIMIT 1",
                (name,),
            ).fetchone()
            row_closed = conn.execute(
                "SELECT ts FROM garage_events WHERE name=? AND state='closed' ORDER BY ts DESC LIMIT 1",
                (name,),
            ).fetchone()
        return jsonify({
            "ok": True,
            "output": status.get("output", False),
            "door_closed": status.get("door_closed"),
            "last_opened": row_open["ts"] if row_open else None,
            "last_closed": row_closed["ts"] if row_closed else None,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.get("/api/garage/<name>/events")
def api_garage_events(name):
    import datetime
    limit = min(int(request.args.get("limit", 200)), 1000)
    with _conn() as conn:
        # Fetch one extra row so the oldest visible event has a duration too
        rows = conn.execute(
            "SELECT ts, state FROM garage_events WHERE name=? ORDER BY ts DESC LIMIT ?",
            (name, limit + 1),
        ).fetchall()
    if not rows:
        return jsonify([])

    def fmt_duration(seconds):
        seconds = int(seconds)
        d, rem = divmod(seconds, 86400)
        h, rem = divmod(rem, 3600)
        m, s   = divmod(rem, 60)
        parts = []
        if d: parts.append(f"{d}d")
        if h: parts.append(f"{h}h")
        if m: parts.append(f"{m}m")
        parts.append(f"{s}s")
        return " ".join(parts)

    result = []
    for i, r in enumerate(rows[:-1]):
        prev = rows[i + 1]
        t_current = datetime.datetime.fromisoformat(r["ts"])
        t_prev    = datetime.datetime.fromisoformat(prev["ts"])
        delta     = (t_current - t_prev).total_seconds()
        prev_state = "open" if r["state"] == "closed" else "closed"
        duration = f"{prev_state} for {fmt_duration(delta)}"
        result.append({"ts": r["ts"], "state": r["state"], "duration": duration})
    # oldest visible row has no prior event in this window
    if len(rows) <= limit:
        result.append({"ts": rows[-1]["ts"], "state": rows[-1]["state"], "duration": ""})
    return jsonify(result)


@app.post("/api/garage/<name>/auto")
def api_garage_auto(name):
    from smart_home import garage as _garage
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("auto", False))
    _garage.set_auto(name, enabled)
    return jsonify({"ok": True})


@app.post("/api/garage/<name>/presence-device")
def api_garage_set_presence_device(name):
    from smart_home import garage as _garage
    data = request.get_json(silent=True) or {}
    ble_name = data.get("ble_name") or None
    _garage.set_presence_device(name, ble_name)
    return jsonify({"ok": True})


@app.post("/api/garage/<name>/trigger")
def api_garage_trigger(name):
    from smart_home import garage as _garage
    garages = _garage.load_config()
    g = next((x for x in garages if x["name"] == name), None)
    if g is None:
        return ("Not found", 404)
    try:
        _garage.trigger(g["ip"], g.get("pulse_seconds", 0.5))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


_GARAGE_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Garage &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .doors { display: flex; gap: 1.2rem; flex-wrap: wrap; }
    .door-card { background: #fff; border-radius: 16px; padding: 1.8rem 2rem;
                 box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05);
                 display: flex; flex-direction: column; align-items: center; gap: 1rem;
                 min-width: 220px; transition: box-shadow .2s; }
    .door-name { font-size: 1rem; font-weight: 700; color: #1a2535; text-transform: uppercase;
                 letter-spacing: .06em; }
    .door-state { font-size: 1.4rem; font-weight: 800; letter-spacing: .04em; padding: .3rem .9rem;
                  border-radius: 8px; }
    .door-state.closed { color: #1a7a4a; background: #e8fdf0; }
    .door-state.open   { color: #c0392b; background: #fde8e8; }
    .door-state.unknown { color: #7a90a8; background: #f0f4f8; }
    .trigger-btn { background: #e07820; color: #fff; border: none; border-radius: 10px;
                   padding: .75rem 2rem; font-size: 1rem; font-weight: 700; cursor: pointer;
                   letter-spacing: .02em; transition: background .15s, transform .1s;
                   width: 100%; }
    .trigger-btn:hover { background: #c86a18; }
    .trigger-btn:active { transform: scale(.97); }
    .trigger-btn:disabled { background: #aabbc8; cursor: default; }
    .last-triggered { font-size: .75rem; color: #aabbc8; text-align: center; min-height: 1em; }
    .open-timer { font-size: .85rem; font-weight: 600; color: #c0392b; min-height: 1.2em; }
    .auto-label { display: flex; align-items: center; gap: .5rem; font-size: .8rem; color: #4a6080;
                  cursor: pointer; user-select: none; flex-wrap: wrap; }
    .auto-label input[type=checkbox] { width: 1rem; height: 1rem; cursor: pointer; accent-color: #2e7dd4; flex-shrink: 0; }
    .auto-label select { font-size: .8rem; color: #1a2535; border: 1px solid #d0dce8; border-radius: 6px; padding: .15rem .4rem; background: #f7fafc; cursor: pointer; }
    #no-garages { color: #7a90a8; font-size: .9rem; }
    .history { margin-top: 2rem; }
    .history h2 { font-size: 1rem; font-weight: 700; color: #1a2535; margin-bottom: .8rem;
                  letter-spacing: -.01em; }
    .history-table { width: 100%; border-collapse: collapse; font-size: .85rem; white-space: nowrap; }
    .history-table th { text-align: left; color: #7a90a8; font-weight: 600; padding: .3rem .6rem;
                        border-bottom: 1px solid #e0e8f0; }
    .history-table td { padding: .35rem .6rem; border-bottom: 1px solid #f0f4f8; color: #1a2535; }
    .history-table tr:last-child td { border-bottom: none; }
    .state-open   { color: #c0392b; font-weight: 700; }
    .state-closed { color: #1a7a4a; font-weight: 700; }
  </style>
</head>
<body>
  <h1>Garage Door</h1>
  <div id="no-garages" style="display:none">
    No garage doors configured. Run <code>smart-home configure-garage</code> on the server.
  </div>
  <div class="doors" id="doors"></div>
  <div class="history" id="history" style="display:none">
    <h2>Event History</h2>
    <table class="history-table">
      <thead><tr><th>Door</th><th>State</th><th>Time</th><th>Duration</th></tr></thead>
      <tbody id="history-body"></tbody>
    </table>
  </div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 Network error: ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}
const openSince = {};  // name -> Date when door first seen open

function fmtDuration(ms) {
  const s = Math.floor(ms / 1000);
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60), sc = s % 60;
  if (d > 0) return `${d}d ${h}h ${m}m ${sc}s`;
  if (h > 0) return `${h}h ${m}m ${sc}s`;
  if (m > 0) return `${m}m ${sc}s`;
  return `${sc}s`;
}

const closedSince = {};
function tickTimers() {
  const now = Date.now();
  for (const [name, since] of Object.entries(openSince)) {
    const el = document.getElementById(`timer-${name}`);
    if (el) el.textContent = "Open for " + fmtDuration(now - since);
  }
  for (const [name, since] of Object.entries(closedSince)) {
    const el = document.getElementById(`timer-${name}`);
    if (el) el.textContent = "Closed for " + fmtDuration(now - since);
  }
}
setInterval(tickTimers, 1000);

async function setAuto(name, enabled) {
  await fetch(`/api/garage/${encodeURIComponent(name)}/auto`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({auto: enabled}),
  });
}

async function setPresenceDevice(name, ble_name) {
  await fetch(`/api/garage/${encodeURIComponent(name)}/presence-device`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ble_name: ble_name || null}),
  });
}

async function trigger(name, btn, lastEl) {
  btn.disabled = true;
  btn.textContent = "Triggering…";
  try {
    const r = await fetch(`/api/garage/${encodeURIComponent(name)}/trigger`, { method: "POST" });
    const data = await r.json();
    if (data.ok) {
      lastEl.textContent = "Triggered at " + new Date().toLocaleTimeString();
      setTimeout(() => refreshStatus(name), 3000);
    } else {
      alert("Error: " + (data.error || "unknown"));
    }
  } catch(e) {
    alert("Network error: " + e);
  }
  btn.disabled = false;
  refreshStatus(name);
}

function applyStatus(name, data) {
  const stateEl = document.getElementById(`state-${name}`);
  const timerEl = document.getElementById(`timer-${name}`);
  const btnEl   = document.getElementById(`btn-${name}`);
  if (!data.ok) {
    stateEl.textContent = "⚠️ unreachable";
    stateEl.className = "door-state unknown";
    timerEl.textContent = "";
    delete openSince[name];
    return;
  }
  if (data.door_closed === true) {
    stateEl.textContent = "CLOSED";
    stateEl.className = "door-state closed";
    if (btnEl && !btnEl.disabled) btnEl.textContent = "Click to open";
    delete openSince[name];
    if (data.last_closed) {
      closedSince[name] = new Date(data.last_closed.replace(" ", "T")).getTime();
    } else if (!closedSince[name]) {
      closedSince[name] = Date.now();
    }
  } else if (data.door_closed === false) {
    stateEl.textContent = "OPEN";
    stateEl.className = "door-state open";
    if (btnEl && !btnEl.disabled) btnEl.textContent = "Click to close";
    delete closedSince[name];
    if (data.last_opened) {
      // Server timestamp is local time ("YYYY-MM-DD HH:MM:SS"); parse as local
      openSince[name] = new Date(data.last_opened.replace(" ", "T")).getTime();
    } else if (!openSince[name]) {
      openSince[name] = Date.now();
    }
  } else {
    stateEl.textContent = "UNKNOWN";
    stateEl.className = "door-state unknown";
    if (btnEl && !btnEl.disabled) btnEl.textContent = "Trigger";
    timerEl.textContent = "";
    delete openSince[name];
    delete closedSince[name];
  }
}

async function refreshStatus(name) {
  const data = await fetchJSON(`/api/garage/${encodeURIComponent(name)}/status`);
  applyStatus(name, data);
}

async function loadHistory(garages) {
  const allEvents = [];
  for (const g of garages) {
    const evts = await fetchJSON(`/api/garage/${encodeURIComponent(g.name)}/events`);
    for (const e of evts) allEvents.push({name: g.name, ...e});
  }
  allEvents.sort((a, b) => b.ts.localeCompare(a.ts));
  if (!allEvents.length) return;
  document.getElementById("history").style.display = "";
  document.getElementById("history-body").innerHTML = allEvents.map(e => `
    <tr>
      <td>${e.name}</td>
      <td class="state-${e.state}">${e.state === 'open' ? 'OPENED' : 'CLOSED'}</td>
      <td>${e.ts}</td>
      <td style="color:#7a90a8">${e.duration || ""}</td>
    </tr>`).join("");
}

async function load() {
  const [garages, presenceDevices] = await Promise.all([
    fetchJSON("/api/garage"),
    fetchJSON("/api/presence"),
  ]);
  const el = document.getElementById("doors");
  if (!garages.length) {
    document.getElementById("no-garages").style.display = "";
    return;
  }
  const deviceOptions = [
    `<option value="">any device</option>`,
    ...presenceDevices.map(d =>
      `<option value="${d.ble_name}">${d.name}</option>`
    ),
  ].join("");
  el.innerHTML = garages.map(g => `
    <div class="door-card">
      <div class="door-name">${g.name}</div>
      <div class="door-state unknown" id="state-${g.name}">…</div>
      <div class="open-timer" id="timer-${g.name}"></div>
      <button class="trigger-btn" id="btn-${g.name}"
        onclick="trigger('${g.name}', this, document.getElementById('last-${g.name}'))">…</button>
      <div class="last-triggered" id="last-${g.name}"></div>
      <label class="auto-label">
        <input type="checkbox" id="auto-${g.name}"
          onchange="setAuto('${g.name}', this.checked)">
        Automatically open/close when
        <select id="presence-${g.name}"
          onchange="setPresenceDevice('${g.name}', this.value)">${deviceOptions}</select>
        is detected to arrive/depart
      </label>
    </div>`).join("");

  for (const g of garages) {
    const autoEl = document.getElementById(`auto-${g.name}`);
    if (autoEl) autoEl.checked = !!g.auto;
    const presEl = document.getElementById(`presence-${g.name}`);
    if (presEl) presEl.value = g.presence_device || "";
    refreshStatus(g.name);
  }
  loadHistory(garages);
}

load();
setInterval(() => fetchJSON("/api/garage").then(gs => gs.forEach(g => refreshStatus(g.name))), 10000);
</script>
</body>
</html>"""


@app.get("/garage")
def garage_page():
    return Response(_GARAGE_PAGE, mimetype="text/html")


# Water chemistry
# ---------------------------------------------------------------------------

@app.get("/api/pool/events")
def api_pool_events():
    """Recent offline/online events for water chemistry devices."""
    with _conn() as conn:
        rows = conn.execute("""
            SELECT id, ts, event_type, value, details
            FROM temperature_events
            WHERE (event_type = 'sensor_offline' OR event_type = 'sensor_online')
              AND details IN (
                  SELECT DISTINCT label FROM pool_readings
              )
            ORDER BY ts DESC
            LIMIT 50
        """).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/pool/current")
def api_pool_current():
    """Latest reading for each water chemistry device."""
    with _conn() as conn:
        rows = conn.execute("""
            SELECT label, address, temp_c, ph, ec, tds, orp, chlorine, battery, rssi, ts
            FROM pool_readings
            WHERE id IN (
                SELECT MAX(id) FROM pool_readings GROUP BY label
            )
            ORDER BY label
        """).fetchall()
    now = datetime.datetime.now()
    result = []
    for r in rows:
        d = dict(r)
        d["temp_f"] = round(d["temp_c"] * 9 / 5 + 32, 1) if d["temp_c"] is not None else None
        try:
            age = (now - datetime.datetime.strptime(d["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds()
            d["offline"] = age > 80
        except (ValueError, TypeError):
            d["offline"] = True
        result.append(d)
    return jsonify(result)


@app.get("/api/pool/history")
def api_pool_history():
    """Pool readings history. Query params: label, start, end, limit, bucket_minutes."""
    label = request.args.get("label")
    start = _arg_ts("start")
    end   = _arg_ts("end")
    try:
        limit = min(int(request.args.get("limit", 2000)), 100000)
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400
    try:
        bucket = max(1, int(request.args.get("bucket_minutes", 1)))
    except ValueError:
        return jsonify({"error": "bucket_minutes must be an integer"}), 400

    where, params = [], []
    if label:
        where.append("label = ?")
        params.append(label)
    if start:
        where.append("ts >= ?")
        params.append(start)
    if end:
        where.append("ts <= ?")
        params.append(end)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    if bucket > 1:
        bucket_secs = bucket * 60
        params.append(limit)
        sql = f"""
            SELECT
                strftime('%Y-%m-%d %H:%M:%S',
                    CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs} * {bucket_secs},
                    'unixepoch') AS ts,
                label,
                ROUND(AVG(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END), 2) AS temp_f,
                ROUND(AVG(ph), 2)       AS ph,
                ROUND(AVG(ec), 0)       AS ec,
                ROUND(AVG(tds), 0)      AS tds,
                ROUND(AVG(orp), 0)      AS orp,
                ROUND(AVG(chlorine), 2) AS chlorine,
                ROUND(AVG(battery), 0)  AS battery
            FROM pool_readings{where_sql}
            GROUP BY CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs}, label
            ORDER BY ts ASC LIMIT ?
        """
        with _conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return jsonify([dict(r) for r in rows])
    else:
        params.append(limit)
        with _conn() as conn:
            rows = conn.execute(
                f"SELECT ts, label, temp_c, ph, ec, tds, orp, chlorine, battery "
                f"FROM pool_readings{where_sql} ORDER BY ts DESC LIMIT ?",
                params,
            ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["temp_f"] = round(d["temp_c"] * 9 / 5 + 32, 1) if d["temp_c"] is not None else None
            result.append(d)
        return jsonify(list(reversed(result)))


@app.get("/api/pool/history/years")
def api_pool_history_years():
    """Distinct years present in pool_readings."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT strftime('%Y', ts) AS year FROM pool_readings ORDER BY year DESC"
        ).fetchall()
    return jsonify([r["year"] for r in rows])


@app.get("/api/pool/history/month")
def api_pool_history_month():
    """Pool readings for a given calendar month across all years, ts normalised to year 2000.
    Query params: label, month (1-12), bucket_minutes (default 60).
    """
    import datetime as _dt
    label  = request.args.get("label")
    month  = max(1, min(12, request.args.get("month", 1, type=int)))
    bucket_minutes = max(1, request.args.get("bucket_minutes", 60, type=int))
    bucket_secs    = bucket_minutes * 60
    month_str = f"{month:02d}"

    where_extra = "AND label = ?" if label else ""
    params = [bucket_secs, bucket_secs, month_str]
    if label:
        params.append(label)

    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                label,
                ROUND(AVG(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END), 2) AS temp_f,
                ROUND(AVG(ph), 2)       AS ph,
                ROUND(AVG(ec), 0)       AS ec,
                ROUND(AVG(tds), 0)      AS tds,
                ROUND(AVG(orp), 0)      AS orp,
                ROUND(AVG(chlorine), 2) AS chlorine,
                ROUND(AVG(battery), 0)  AS battery
            FROM pool_readings
            WHERE strftime('%m', ts) = ? {where_extra}
            GROUP BY bucket, label, year
            ORDER BY bucket ASC
        """, params).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({
            "year": d["year"], "ts": ts, "label": d["label"],
            "temp_f": d["temp_f"], "ph": d["ph"], "ec": d["ec"],
            "tds": d["tds"], "orp": d["orp"], "chlorine": d["chlorine"], "battery": d["battery"],
        })
    return jsonify(result)


@app.get("/api/pool/history/year")
def api_pool_history_year():
    """Pool readings across all months, ts normalised to year 2000 for overlay.
    Query params: label, bucket_minutes (default 360).
    """
    import datetime as _dt
    label  = request.args.get("label")
    bucket_minutes = max(1, request.args.get("bucket_minutes", 360, type=int))
    bucket_secs    = bucket_minutes * 60

    where_extra = "AND label = ?" if label else ""
    params = [bucket_secs, bucket_secs]
    if label:
        params.append(label)

    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                label,
                ROUND(AVG(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END), 2) AS temp_f,
                ROUND(AVG(ph), 2)       AS ph,
                ROUND(AVG(ec), 0)       AS ec,
                ROUND(AVG(tds), 0)      AS tds,
                ROUND(AVG(orp), 0)      AS orp,
                ROUND(AVG(chlorine), 2) AS chlorine,
                ROUND(AVG(battery), 0)  AS battery
            FROM pool_readings
            WHERE 1=1 {where_extra}
            GROUP BY bucket, label, year
            ORDER BY bucket ASC
        """, params).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({
            "year": d["year"], "ts": ts, "label": d["label"],
            "temp_f": d["temp_f"], "ph": d["ph"], "ec": d["ec"],
            "tds": d["tds"], "orp": d["orp"], "chlorine": d["chlorine"], "battery": d["battery"],
        })
    return jsonify(result)


@app.get("/api/pool/recent")
def api_pool_recent():
    """Most recent pool readings for a zone, newest first."""
    zone = request.args.get("zone", "").strip()
    try:
        limit = min(int(request.args.get("limit", 50)), 500)
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400
    if not zone:
        return jsonify({"error": "zone required"}), 400
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT ts, temp_c, ph, ec, tds, orp, chlorine, battery
            FROM pool_readings
            WHERE zone = ?
            ORDER BY ts DESC
            LIMIT ?
            """,
            (zone, limit),
        ).fetchall()
    def to_f(c): return round(c * 9 / 5 + 32, 1) if c is not None else None
    return jsonify([{
        "ts": r["ts"],
        "temp_f": to_f(r["temp_c"]),
        "ph": r["ph"],
        "ec": r["ec"],
        "tds": r["tds"],
        "orp": r["orp"],
        "chlorine": r["chlorine"],
        "battery": r["battery"],
    } for r in rows])


@app.get("/api/pool/node")
def api_pool_node_get():
    """Return node assignment and available options for each water chemistry device."""
    from smart_home import pool as _pool
    monitors = _pool.load_config()
    with _conn() as conn:
        relay_ids = [r[0] for r in conn.execute(
            "SELECT relay_id FROM relay_checkin ORDER BY ts DESC"
        ).fetchall()]
    options = [{"id": "server"}] + [{"id": rid} for rid in relay_ids]
    result = {}
    for m in monitors:
        lbl = m.get("label") or m.get("address", "")
        result[lbl] = {
            "node": m.get("node", "server"),
            "poll_interval_s": m.get("poll_interval_s", 60),
            "offline_threshold_s": m.get("offline_threshold_s", 80),
            "relay_options": options,
            "current_zone": m.get("current_zone"),
        }
    return jsonify(result)


@app.post("/api/pool/node")
def api_pool_node_set():
    """Set the node for a water chemistry device."""
    from smart_home import pool as _pool
    from smart_home import relay as _relay
    data = request.get_json(silent=True) or {}
    label = data.get("label")
    node = data.get("node")
    if not label or not node:
        return jsonify({"error": "label and node required"}), 400
    valid = {"server"} | {r["id"] for r in _relay.load_relays()}
    if node not in valid:
        return jsonify({"error": f"unknown node: {node}"}), 400
    if not _pool.set_node(label, node):
        return jsonify({"error": f"BLE-YC01 device '{label}' not found"}), 404
    return jsonify({"ok": True, "label": label, "node": node})


@app.post("/api/pool/poll-rate")
def api_pool_poll_rate_set():
    """Set the poll interval for a water chemistry device."""
    from smart_home import pool as _pool
    data = request.get_json(silent=True) or {}
    label = data.get("label")
    interval_s = data.get("interval_s")
    valid = {30, 60}
    if not label or interval_s not in valid:
        return jsonify({"error": "label and valid interval_s (30/60) required"}), 400
    if not _pool.set_poll_interval(label, interval_s):
        return jsonify({"error": f"BLE-YC01 device '{label}' not found"}), 404
    return jsonify({"ok": True, "label": label, "interval_s": interval_s})


@app.post("/api/pool/offline-threshold")
def api_pool_offline_threshold_set():
    """Set the offline threshold for a water chemistry device."""
    from smart_home import pool as _pool
    data = request.get_json(silent=True) or {}
    label = data.get("label")
    threshold_s = data.get("threshold_s")
    if not label or not isinstance(threshold_s, int) or threshold_s < 10:
        return jsonify({"error": "label and threshold_s (integer >= 10) required"}), 400
    if not _pool.set_offline_threshold(label, threshold_s):
        return jsonify({"error": f"BLE-YC01 device '{label}' not found"}), 404
    return jsonify({"ok": True, "label": label, "threshold_s": threshold_s})


def _wc_check_stability(conn, label: str, start_ts: str) -> bool:
    """True if the last 3 readings since start_ts are all within stable thresholds.
    pH ±0.05, ORP ±20 mV, TDS ±10 ppm required; chlorine ±0.2 mg/L if available.
    """
    rows = conn.execute(
        "SELECT ph, orp, tds, chlorine FROM pool_readings WHERE label=? AND ts >= ? ORDER BY ts DESC LIMIT 3",
        (label, start_ts),
    ).fetchall()
    if len(rows) < 3:
        return False
    phs = [r["ph"] for r in rows if r["ph"] is not None]
    orps = [r["orp"] for r in rows if r["orp"] is not None]
    tdss = [r["tds"] for r in rows if r["tds"] is not None]
    cls = [r["chlorine"] for r in rows if r["chlorine"] is not None]
    if len(phs) < 3 or len(orps) < 3 or len(tdss) < 3:
        return False
    stable = (max(phs) - min(phs) <= 0.05 and max(orps) - min(orps) <= 20
              and max(tdss) - min(tdss) <= 10)
    if len(cls) >= 3:
        stable = stable and (max(cls) - min(cls) <= 0.2)
    return stable


def _wc_complete_one_time(conn, label: str, start_ts: str) -> None:
    """Finalize a one-time session: keep only the last reading, clear state, trigger shutoff."""
    from smart_home import pool as _pool
    last_row = conn.execute(
        "SELECT id FROM pool_readings WHERE label=? AND ts >= ? ORDER BY ts DESC LIMIT 1",
        (label, start_ts),
    ).fetchone()
    if last_row:
        conn.execute(
            "DELETE FROM pool_readings WHERE label=? AND ts >= ? AND id != ?",
            (label, start_ts, last_row["id"]),
        )
        conn.commit()
    _pool.clear_one_time(label)
    _pool.pause_recording(label, reason="auto")


@app.post("/api/pool/relay-reading")
def api_pool_relay_reading():
    """Receive a pool reading POSTed directly by a relay in persistent water-chemistry mode."""
    from smart_home import relay as _relay
    from smart_home import pool as _pool
    from smart_home.db import insert_pool_reading

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing or invalid Authorization header"}), 401
    token = auth[len("Bearer "):]
    relay_cfg = _relay.find_relay_by_token(token)
    if relay_cfg is None:
        return jsonify({"error": "unknown token"}), 401

    data = request.get_json(silent=True) or {}
    address = (data.get("address") or "").upper()
    label = data.get("label") or ""
    result_hex = data.get("result_hex") or ""
    rssi = data.get("rssi")

    # Relay is reporting that the water chemistry device is offline (no reading available).
    if data.get("offline"):
        import json as _json
        with _conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO relay_checkin (relay_id, ts) "
                "VALUES (?, strftime('%Y-%m-%d %H:%M:%S','now'))",
                (relay_cfg["id"],),
            )
            conn.execute(
                "INSERT INTO relay_log "
                "(ts, relay_id, batch_ts, n_adverts, n_inserted, presence_json, labeled_json, rev) "
                "VALUES (strftime('%Y-%m-%d %H:%M:%S','now'), ?, NULL, 0, 0, NULL, NULL, NULL)",
                (relay_cfg["id"],),
            )
            conn.execute(
                "DELETE FROM relay_log WHERE n_adverts >= 0 AND ("
                "  (labeled_json NOT LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-10 minutes'))"
                "  OR (labeled_json LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-60 minutes'))"
                ")"
            )
        monitors = _pool.load_config()
        assigned = next(
            (m for m in monitors if m.get("node") == relay_cfg["id"]), None
        )
        return jsonify({
            "ok": True,
            "ble_yc01": {
                "address": assigned["address"],
                "label": assigned.get("label", assigned["address"]),
            } if assigned else None,
        })

    if not result_hex:
        return jsonify({"error": "result_hex required"}), 400

    try:
        raw = bytes.fromhex(result_hex)
    except ValueError:
        return jsonify({"error": "invalid result_hex"}), 400

    import json as _json
    reading = _pool.parse_gatt_data(raw)
    if reading:
        reading.address = address
        reading.label = label
        reading.rssi = rssi
        monitors_now = _pool.load_config()
        monitor_now = next((m for m in monitors_now if m.get("label") == label), None)
        one_time_active = monitor_now and monitor_now.get("one_time_active")
        one_time_start_ts = (monitor_now or {}).get("one_time_start_ts", "")
        current_zone = _pool.get_device_zone(label)
        with _conn() as conn:
            insert_pool_reading(conn, reading, zone=current_zone)
            if one_time_active and _wc_check_stability(conn, label, one_time_start_ts):
                _wc_complete_one_time(conn, label, one_time_start_ts)
            conn.execute(
                "INSERT OR REPLACE INTO relay_checkin (relay_id, ts) "
                "VALUES (?, strftime('%Y-%m-%d %H:%M:%S','now'))",
                (relay_cfg["id"],),
            )
            labeled_json = _json.dumps({label: rssi}) if rssi is not None else None
            conn.execute(
                "INSERT INTO relay_log "
                "(ts, relay_id, batch_ts, n_adverts, n_inserted, presence_json, labeled_json, rev) "
                "VALUES (strftime('%Y-%m-%d %H:%M:%S','now'), ?, NULL, 0, 1, NULL, ?, NULL)",
                (relay_cfg["id"], labeled_json),
            )
            conn.execute(
                "DELETE FROM relay_log WHERE n_adverts >= 0 AND ("
                "  (labeled_json NOT LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-10 minutes'))"
                "  OR (labeled_json LIKE '%\"_buffered\": true%' AND datetime(ts) < datetime('now', '-60 minutes'))"
                ")"
            )
            # Auto-pause if device has been running without a zone for 5 minutes.
            # Require an unzoned reading that's already effective_window seconds old
            # to prevent triggering immediately when the device first comes online.
            if current_zone is None:
                monitors_cfg = _pool.load_config()
                monitor_cfg = next((m for m in monitors_cfg if m.get("label") == label), None)
                offline_threshold = (monitor_cfg or {}).get("offline_threshold_s", 80)
                effective_window = max(0, 300 - offline_threshold)
                import datetime as _dt
                _now = _dt.datetime.now()
                _cutoff_start = (_now - _dt.timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
                _cutoff_end = (_now - _dt.timedelta(seconds=effective_window)).strftime("%Y-%m-%d %H:%M:%S")
                has_old_unzoned = conn.execute(
                    "SELECT 1 FROM pool_readings WHERE label=? AND zone IS NULL"
                    " AND ts BETWEEN ? AND ? LIMIT 1",
                    (label, _cutoff_start, _cutoff_end),
                ).fetchone()
                if has_old_unzoned:
                    _pool.pause_recording(label, reason="auto")

    # Return current BLE-YC01 assignment so the relay knows if it should stop.
    monitors = _pool.load_config()
    assigned = next(
        (m for m in monitors if m.get("node") == relay_cfg["id"]), None
    )
    if assigned and assigned.get("paused"):
        ble_yc01_resp = {"stop": True}  # explicit stop signal; relay disconnects gracefully
    elif assigned:
        resuming = _pool.consume_cancel_shutoff_request(monitors, assigned.get("label", ""))
        ble_yc01_resp = {
            "address": assigned["address"],
            "label": assigned.get("label", assigned["address"]),
            "poll_skip_cycles": max(0, assigned.get("poll_interval_s", 60) // 30 - 1),
            **({"cancel_shutoff": True} if resuming else {}),
        }
    else:
        ble_yc01_resp = None

    # Log the server command alongside the reading entry.
    if ble_yc01_resp and ble_yc01_resp.get("stop"):
        import json as _json
        stop_reason = (assigned or {}).get("paused_reason", "user")
        with _conn() as conn:
            conn.execute(
                "UPDATE relay_log SET server_cmd=? WHERE relay_id=? ORDER BY id DESC LIMIT 1",
                (_json.dumps({"ble_yc01": f"stop:{stop_reason}"}), relay_cfg["id"]),
            )

    return jsonify({"ok": True, "ble_yc01": ble_yc01_resp})


@app.get("/api/water-chemistry/zones")
def api_wc_zones_get():
    """List all zones (water chemistry, and where products go), with
    n_products: how many products are sorted into each."""
    with _conn() as conn:
        rows = conn.execute("SELECT z.id, z.name, z.mode, z.zone_type, z.builtin, "
                            "datetime(z.created_at, 'localtime') AS created_at, "
                            "(SELECT COUNT(*) FROM products p WHERE p.zone = z.name) AS n_products, "
                            "(SELECT COUNT(*) FROM categories c WHERE c.zone = z.name) AS n_categories "
                            "FROM wc_zones z ORDER BY z.builtin DESC, z.id ASC").fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/water-chemistry/zones")
def api_wc_zones_create():
    """Create a new water chemistry zone."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    zone_type = (data.get("zone_type") or "").strip() or None
    valid_types = {"running_water", "pooling_water", "indoor_room", "outdoor_shade", "outdoor_sun", "unclassified",
                   "grocery"}
    if zone_type and zone_type not in valid_types:
        return jsonify({"error": f"invalid zone_type '{zone_type}'"}), 400
    if not name:
        return jsonify({"error": "name required"}), 400
    if name.lower() == "none":
        return jsonify({"error": '"none" is reserved (it means a product has no zone)'}), 400
    try:
        with _conn() as conn:
            conn.execute("INSERT INTO wc_zones (name, zone_type) VALUES (?, ?)", (name, zone_type))
            conn.commit()
            row = conn.execute("SELECT id, name, mode, zone_type, datetime(created_at, 'localtime') AS created_at FROM wc_zones WHERE name=?", (name,)).fetchone()
        return jsonify(dict(row)), 201
    except Exception as e:
        if "UNIQUE" in str(e):
            return jsonify({"error": f"zone '{name}' already exists"}), 409
        return jsonify({"error": str(e)}), 500


@app.patch("/api/water-chemistry/zones/<int:zone_id>")
def api_wc_zones_update(zone_id):
    """Update name and/or zone_type for a zone. Cascades name change to pool_readings
    and to the products sorted into it."""
    data = request.get_json(silent=True) or {}
    new_name = (data.get("name") or "").strip() or None
    if new_name and new_name.lower() == "none":
        return jsonify({"error": '"none" is reserved (it means a product has no zone)'}), 400
    zone_type = data.get("zone_type", "__unset__")
    valid_types = {"running_water", "pooling_water", "indoor_room", "outdoor_shade", "outdoor_sun", "unclassified",
                   "grocery", None}
    if zone_type != "__unset__" and zone_type not in valid_types:
        return jsonify({"error": f"invalid zone_type '{zone_type}'"}), 400
    with _conn() as conn:
        row = conn.execute("SELECT id, name, mode, zone_type, builtin FROM wc_zones WHERE id=?", (zone_id,)).fetchone()
        if row is None:
            return jsonify({"error": "zone not found"}), 404
        old_name = row["name"]
        if row["builtin"] and ((new_name and new_name != old_name) or zone_type != "__unset__"):
            return jsonify({"error": f"{old_name} is built in and can't be renamed or retyped"}), 400
        updates, params = [], []
        if new_name and new_name != old_name:
            updates.append("name=?"); params.append(new_name)
        if zone_type != "__unset__":
            updates.append("zone_type=?"); params.append(zone_type)
        if updates:
            params.append(zone_id)
            try:
                conn.execute(f"UPDATE wc_zones SET {', '.join(updates)} WHERE id=?", params)
            except Exception as e:
                if "UNIQUE" in str(e):
                    return jsonify({"error": f"zone '{new_name}' already exists"}), 409
                return jsonify({"error": str(e)}), 500
            if new_name and new_name != old_name:
                conn.execute("UPDATE pool_readings SET zone=? WHERE zone=?", (new_name, old_name))
                # Products sorted into it, and its categories, follow the new name
                conn.execute("UPDATE products SET zone=? WHERE zone=?", (new_name, old_name))
                conn.execute("UPDATE categories SET zone=? WHERE zone=?", (new_name, old_name))
            conn.commit()
        row = conn.execute("SELECT id, name, mode, zone_type, datetime(created_at, 'localtime') AS created_at FROM wc_zones WHERE id=?", (zone_id,)).fetchone()
    return jsonify(dict(row))


@app.delete("/api/water-chemistry/zones/<int:zone_id>")
def api_wc_zones_delete(zone_id):
    """Delete a water chemistry zone by ID. ?purge=true also deletes all readings for that zone."""
    purge = request.args.get("purge") == "true"
    with _conn() as conn:
        row = conn.execute("SELECT name, builtin FROM wc_zones WHERE id=?", (zone_id,)).fetchone()
        if row is None:
            return jsonify({"error": "zone not found"}), 404
        zone_name = row["name"]
        if row["builtin"]:
            return jsonify({"error": f"{zone_name} is built in and can't be deleted"}), 400
        conn.execute("DELETE FROM wc_zones WHERE id=?", (zone_id,))
        # Products sorted into it go back to be sorted again; its categories go
        unsorted = conn.execute("UPDATE products SET zone=NULL, category_id=NULL WHERE zone=?", (zone_name,)).rowcount
        conn.execute("DELETE FROM categories WHERE zone=?", (zone_name,))
        if purge:
            conn.execute("DELETE FROM pool_readings WHERE zone=?", (zone_name,))
        conn.commit()
    return jsonify({"ok": True, "id": zone_id, "purged": purge, "products_unsorted": unsorted})


@app.get("/api/water-chemistry/zone-list")
def api_wc_zone_list():
    """Zones typed running_water or pooling_water that have at least one reading."""
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT name, zone_type FROM wc_zones
            WHERE zone_type IN ('running_water', 'pooling_water')
            ORDER BY name
            """
        ).fetchall()
        has_unzoned = conn.execute(
            "SELECT 1 FROM pool_readings WHERE zone IS NULL LIMIT 1"
        ).fetchone() is not None
        online_rows = conn.execute(
            """
            SELECT DISTINCT zone FROM pool_readings
            WHERE zone IS NOT NULL
              AND ts >= datetime('now', '-80 seconds')
            """
        ).fetchall()
        online_zones = {r[0] for r in online_rows}
    from smart_home import pool as _pool
    monitors = _pool.load_config()
    active = next((m for m in monitors if m.get("one_time_active")), None)
    recording = None
    if active:
        start_ts = active.get("one_time_start_ts", "")
        with _conn() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM pool_readings WHERE label=? AND ts >= ?",
                (active["label"], start_ts),
            ).fetchone()[0]
            stable = _wc_check_stability(conn, active["label"], start_ts)
        recording = {
            "zone": active.get("one_time_zone"),
            "label": active["label"],
            "reading_count": count,
            "stable": stable,
        }
    return jsonify({
        "zones": [{"name": r["name"], "zone_type": r["zone_type"]} for r in rows],
        "has_unzoned": has_unzoned,
        "online_zones": list(online_zones),
        "recording": recording,
    })


@app.post("/api/water-chemistry/stop")
def api_wc_stop():
    """Pause recording: relay keeps getting null for ble_yc01 until resumed."""
    from smart_home import pool as _pool
    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()
    if not label:
        return jsonify({"error": "label required"}), 400
    if not _pool.pause_recording(label):
        return jsonify({"error": f"device '{label}' not found"}), 404
    _pool.set_device_zone(label, None)
    return jsonify({"ok": True})


@app.post("/api/water-chemistry/resume")
def api_wc_resume():
    """Resume recording: clears the paused flag so the relay reconnects."""
    from smart_home import pool as _pool
    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()
    if not label:
        return jsonify({"error": "label required"}), 400
    if not _pool.resume_recording(label):
        return jsonify({"error": f"device '{label}' not found"}), 404
    return jsonify({"ok": True})


@app.post("/api/water-chemistry/zones/<int:zone_id>/mode")
def api_wc_zone_set_mode(zone_id):
    """Set the measurement mode for a zone."""
    data = request.get_json(silent=True) or {}
    mode = data.get("mode", "").strip()
    if mode not in ("continuous", "one_time"):
        return jsonify({"error": "mode must be 'continuous' or 'one_time'"}), 400
    with _conn() as conn:
        row = conn.execute("SELECT id FROM wc_zones WHERE id=?", (zone_id,)).fetchone()
        if row is None:
            return jsonify({"error": "zone not found"}), 404
        conn.execute("UPDATE wc_zones SET mode=? WHERE id=?", (mode, zone_id))
        conn.commit()
    return jsonify({"ok": True, "id": zone_id, "mode": mode})


@app.post("/api/water-chemistry/zones/<path:zone_name>/record")
def api_wc_zone_record(zone_name):
    """Start recording for a zone.
    running_water → one-time mode (auto-stops when stable).
    pooling_water → continuous mode (assigns zone, resumes if paused).
    """
    from smart_home import pool as _pool
    import datetime as _dt

    with _conn() as conn:
        row = conn.execute("SELECT zone_type FROM wc_zones WHERE name=?", (zone_name,)).fetchone()
    if not row:
        return jsonify({"error": "zone not found"}), 404
    zone_type = row["zone_type"]
    if zone_type not in ("running_water", "pooling_water"):
        return jsonify({"error": "recording only supported for running_water and pooling_water zones"}), 400

    monitors = _pool.load_config()
    if not monitors:
        return jsonify({"error": "no BLE-YC01 devices configured"}), 404

    # Cancel any active one-time session first
    for m in monitors:
        if m.get("one_time_active"):
            _pool.clear_one_time(m["label"])

    label = monitors[0]["label"]

    if zone_type == "running_water":
        start_ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not _pool.start_one_time(label, zone_name, start_ts):
            return jsonify({"error": "device not found"}), 404
        return jsonify({"ok": True, "label": label, "zone": zone_name, "mode": "one_time", "start_ts": start_ts})
    else:
        # Continuous: just assign zone and resume if paused
        if not _pool.set_device_zone(label, zone_name):
            return jsonify({"error": "device not found"}), 404
        monitor = next((m for m in _pool.load_config() if m.get("label") == label), None)
        if monitor and monitor.get("paused"):
            _pool.request_cancel_shutoff(label)
        return jsonify({"ok": True, "label": label, "zone": zone_name, "mode": "continuous"})


@app.post("/api/water-chemistry/record/cancel")
def api_wc_record_cancel():
    """Cancel the active one-time measurement session."""
    from smart_home import pool as _pool
    monitors = _pool.load_config()
    active = next((m for m in monitors if m.get("one_time_active")), None)
    if not active:
        return jsonify({"error": "no active recording session"}), 404
    label = active["label"]
    _pool.clear_one_time(label)
    return jsonify({"ok": True, "label": label})


@app.get("/api/water-chemistry/record/status")
def api_wc_record_status():
    """Current one-time recording session state."""
    from smart_home import pool as _pool
    monitors = _pool.load_config()
    active = next((m for m in monitors if m.get("one_time_active")), None)
    if not active:
        return jsonify({"active": False})
    label = active["label"]
    start_ts = active.get("one_time_start_ts", "")
    zone = active.get("one_time_zone", "")
    with _conn() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM pool_readings WHERE label=? AND ts >= ?",
            (label, start_ts),
        ).fetchone()[0]
        stable = _wc_check_stability(conn, label, start_ts)
    return jsonify({
        "active": True,
        "label": label,
        "zone": zone,
        "start_ts": start_ts,
        "reading_count": count,
        "stable": stable,
    })


@app.post("/api/water-chemistry/move")
def api_wc_move():
    """Assign a device to a zone (or clear zone assignment)."""
    from smart_home import pool as _pool
    data = request.get_json(silent=True) or {}
    label = data.get("label")
    zone_name = data.get("zone")  # None/null to clear
    if not label:
        return jsonify({"error": "label required"}), 400
    if not _pool.set_device_zone(label, zone_name):
        return jsonify({"error": f"device '{label}' not found"}), 404
    # If a zone was just assigned and the device was paused, send explicit cancel-stop signal
    if zone_name:
        monitors = _pool.load_config()
        monitor = next((m for m in monitors if m.get("label") == label), None)
        if monitor and monitor.get("paused"):
            _pool.request_cancel_shutoff(label)
    return jsonify({"ok": True, "label": label, "zone": zone_name})


@app.get("/api/water-chemistry/current")
def api_wc_current():
    """Latest reading for each water chemistry device, with current zone from config."""
    from smart_home import pool as _pool
    DEFAULT_OFFLINE_THRESHOLD = 80
    now = datetime.datetime.now()
    monitors = _pool.load_config()

    with _conn() as conn:
        rows = conn.execute("""
            SELECT label, address, temp_c, ph, ec, tds, orp, chlorine, battery, rssi, ts
            FROM pool_readings
            WHERE id IN (
                SELECT MAX(id) FROM pool_readings GROUP BY address
            )
            ORDER BY label
        """).fetchall()

        result = []
        for r in rows:
            d = dict(r)
            d["temp_f"] = round(d["temp_c"] * 9 / 5 + 32, 1) if d["temp_c"] is not None else None
            addr_upper = (d["address"] or "").upper()

            # Look up monitor config entry for this device
            monitor = next(
                (m for m in monitors
                 if m.get("label") == d["label"] or (addr_upper and m.get("address", "").upper() == addr_upper)),
                None
            )
            offline_threshold = (monitor or {}).get("offline_threshold_s", DEFAULT_OFFLINE_THRESHOLD)

            try:
                last_ts = datetime.datetime.strptime(d["ts"], "%Y-%m-%d %H:%M:%S")
                age = (now - last_ts).total_seconds()
                d["offline"] = age > offline_threshold
            except (ValueError, TypeError):
                d["offline"] = True
                last_ts = None

            # Find start of current streak (online or offline) by walking back through readings
            streak_start = d["ts"]
            if last_ts and d["address"]:
                recent = conn.execute(
                    "SELECT ts FROM pool_readings WHERE address = ? ORDER BY ts DESC LIMIT 500",
                    (d["address"],)
                ).fetchall()
                prev = last_ts
                for rec in recent[1:]:
                    ts = datetime.datetime.strptime(rec["ts"], "%Y-%m-%d %H:%M:%S")
                    gap = (prev - ts).total_seconds()
                    if d["offline"]:
                        if gap <= offline_threshold:
                            break
                    else:
                        if gap > offline_threshold:
                            break
                    streak_start = rec["ts"]
                    prev = ts
            d["streak_start"] = streak_start

            d["current_zone"] = monitor.get("current_zone") if monitor else None
            paused = bool(monitor.get("paused")) if monitor else False
            # Auto-clear paused once the device is confirmed offline so it reconnects automatically
            if paused and d["offline"] and monitor:
                _pool.resume_recording(monitor["label"])
                paused = False
            d["paused"] = paused
            d["one_time_active"] = bool(monitor.get("one_time_active")) if monitor else False
            d["one_time_zone"] = monitor.get("one_time_zone") if monitor else None
            result.append(d)
    return jsonify(result)


@app.get("/api/water-chemistry/history")
def api_wc_history():
    """Water chemistry history. Params: zone, label, start, end, limit, bucket_minutes.
    zone='__unzoned__' filters to rows where zone IS NULL."""
    zone_filter = request.args.get("zone")
    label = request.args.get("label")
    start = _arg_ts("start")
    end   = _arg_ts("end")
    try:
        bucket = max(1, int(request.args.get("bucket_minutes", 1)))
    except ValueError:
        return jsonify({"error": "bucket_minutes must be an integer"}), 400

    where, params = [], []
    if zone_filter == "__unzoned__":
        where.append("zone IS NULL")
    elif zone_filter is not None:
        where.append("zone = ?")
        params.append(zone_filter)
    if label:
        where.append("label = ?")
        params.append(label)
    if start:
        where.append("ts >= ?")
        params.append(start)
    if end:
        where.append("ts <= ?")
        params.append(end)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    if bucket > 1:
        bucket_secs = bucket * 60
        sql = f"""
            SELECT
                strftime('%Y-%m-%d %H:%M:%S',
                    CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs} * {bucket_secs},
                    'unixepoch') AS ts,
                zone, label,
                ROUND(AVG(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END), 2) AS temp_f,
                ROUND(AVG(ph), 2)       AS ph,
                ROUND(AVG(ec), 0)       AS ec,
                ROUND(AVG(tds), 0)      AS tds,
                ROUND(AVG(orp), 0)      AS orp,
                ROUND(AVG(chlorine), 2) AS chlorine,
                ROUND(AVG(battery), 0)  AS battery
            FROM pool_readings{where_sql}
            GROUP BY CAST(strftime('%s', ts) AS INTEGER) / {bucket_secs}, zone, label
            ORDER BY ts ASC
        """
        with _conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return jsonify([dict(r) for r in rows])
    else:
        with _conn() as conn:
            rows = conn.execute(
                f"SELECT ts, zone, label, temp_c, ph, ec, tds, orp, chlorine, battery "
                f"FROM pool_readings{where_sql} ORDER BY ts ASC",
                params,
            ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["temp_f"] = round(d["temp_c"] * 9 / 5 + 32, 1) if d["temp_c"] is not None else None
            result.append(d)
        return jsonify(result)


@app.get("/api/water-chemistry/history/month")
def api_wc_history_month():
    """Water chemistry readings for a given calendar month across all years, ts normalised to year 2000."""
    import datetime as _dt
    zone_filter = request.args.get("zone")
    label  = request.args.get("label")
    month  = max(1, min(12, request.args.get("month", 1, type=int)))
    bucket_minutes = max(1, request.args.get("bucket_minutes", 60, type=int))
    bucket_secs    = bucket_minutes * 60
    month_str = f"{month:02d}"

    where_extra_parts = [f"strftime('%m', ts) = ?"]
    params = [bucket_secs, bucket_secs, month_str]
    if zone_filter == "__unzoned__":
        where_extra_parts.append("zone IS NULL")
    elif zone_filter is not None:
        where_extra_parts.append("zone = ?")
        params.append(zone_filter)
    if label:
        where_extra_parts.append("label = ?")
        params.append(label)
    where_extra = "AND " + " AND ".join(where_extra_parts[1:]) if len(where_extra_parts) > 1 else ""

    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                zone, label,
                ROUND(AVG(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END), 2) AS temp_f,
                ROUND(AVG(ph), 2)       AS ph,
                ROUND(AVG(ec), 0)       AS ec,
                ROUND(AVG(tds), 0)      AS tds,
                ROUND(AVG(orp), 0)      AS orp,
                ROUND(AVG(chlorine), 2) AS chlorine,
                ROUND(AVG(battery), 0)  AS battery
            FROM pool_readings
            WHERE strftime('%m', ts) = ? {where_extra}
            GROUP BY bucket, zone, label, year
            ORDER BY bucket ASC
        """, params).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({
            "year": d["year"], "ts": ts, "zone": d["zone"], "label": d["label"],
            "temp_f": d["temp_f"], "ph": d["ph"], "ec": d["ec"],
            "tds": d["tds"], "orp": d["orp"], "chlorine": d["chlorine"], "battery": d["battery"],
        })
    return jsonify(result)


@app.get("/api/water-chemistry/history/year")
def api_wc_history_year():
    """Water chemistry readings across all months, ts normalised to year 2000 for overlay."""
    import datetime as _dt
    zone_filter = request.args.get("zone")
    label  = request.args.get("label")
    bucket_minutes = max(1, request.args.get("bucket_minutes", 360, type=int))
    bucket_secs    = bucket_minutes * 60

    where_parts = []
    params = [bucket_secs, bucket_secs]
    if zone_filter == "__unzoned__":
        where_parts.append("zone IS NULL")
    elif zone_filter is not None:
        where_parts.append("zone = ?")
        params.append(zone_filter)
    if label:
        where_parts.append("label = ?")
        params.append(label)
    where_extra = ("AND " + " AND ".join(where_parts)) if where_parts else ""

    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT
                strftime('%Y', ts) AS year,
                CAST(strftime('%s', '2000' || substr(ts, 5)) AS INTEGER) / ? * ? AS bucket,
                zone, label,
                ROUND(AVG(CASE WHEN temp_c IS NOT NULL THEN temp_c * 9.0/5.0 + 32 END), 2) AS temp_f,
                ROUND(AVG(ph), 2)       AS ph,
                ROUND(AVG(ec), 0)       AS ec,
                ROUND(AVG(tds), 0)      AS tds,
                ROUND(AVG(orp), 0)      AS orp,
                ROUND(AVG(chlorine), 2) AS chlorine,
                ROUND(AVG(battery), 0)  AS battery
            FROM pool_readings
            WHERE 1=1 {where_extra}
            GROUP BY bucket, zone, label, year
            ORDER BY bucket ASC
        """, params).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        ts = _dt.datetime.utcfromtimestamp(d["bucket"]).strftime("%Y-%m-%d %H:%M:%S")
        result.append({
            "year": d["year"], "ts": ts, "zone": d["zone"], "label": d["label"],
            "temp_f": d["temp_f"], "ph": d["ph"], "ec": d["ec"],
            "tds": d["tds"], "orp": d["orp"], "chlorine": d["chlorine"], "battery": d["battery"],
        })
    return jsonify(result)


_ZONES_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Zones</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .back { font-size: .85rem; font-weight: 500; color: #2e7dd4; text-decoration: none; margin-left: .75rem; }
    #error-bar { display:none; background:#fde8e8; color:#c0392b; border-radius:8px; padding:.6rem 1rem; margin-bottom:1rem; font-size:.85rem; font-weight:500; }
    .card { background: #fff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.5rem; overflow: hidden; }
    .card-header { font-size: .75rem; font-weight: 700; text-transform: uppercase; letter-spacing: .07em; color: #7a90a8; padding: .75rem 1.25rem; background: #f8fafc; border-bottom: 1px solid #e8edf3; }
    .zone-row { display: flex; align-items: center; gap: .75rem; padding: .75rem 1.25rem; border-bottom: 1px solid #f0f4f8; }
    .zone-row:last-child { border-bottom: none; }
    .zone-dot { width: 12px; height: 12px; border-radius: 50%; flex-shrink: 0; }
    .zone-name { flex: 1; font-size: .95rem; font-weight: 600; color: #1a2535; }
    .zone-type-badge { font-size: .72rem; font-weight: 600; color: #5a6e84; background: #eef2f7; border-radius: 6px; padding: .15rem .5rem; white-space: nowrap; }
    .add-type-sel { font-size: .88rem; padding: .4rem .6rem; border: 1.5px solid #d0dce8; border-radius: 8px; background: #fff; color: #1a2535; cursor: pointer; }
    .add-type-sel:focus { border-color: #2e7dd4; outline: none; }
    .edit-btn { font-size: .8rem; color: #2e7dd4; background: none; border: none; cursor: pointer; padding: .3rem .6rem; border-radius: 6px; font-weight: 600; }
    .edit-btn:hover { background: #e8f1fb; }
    .del-btn { font-size: .8rem; color: #c0392b; background: none; border: none; cursor: pointer; padding: .3rem .6rem; border-radius: 6px; font-weight: 600; }
    .del-btn:hover { background: #fde8e8; }
    .empty { padding: 1rem 1.25rem; font-size: .88rem; color: #aabbc8; }
    .add-row { display: flex; gap: .6rem; align-items: center; padding: .75rem 1.25rem; border-top: 1px solid #f0f4f8; }
    .add-input { flex: 1; font-size: .9rem; padding: .4rem .75rem; border: 1.5px solid #d0dce8; border-radius: 8px; color: #1a2535; outline: none; background: #fff; max-width: 280px; }
    .add-input:focus { border-color: #2e7dd4; }
    .add-btn { font-size: .85rem; font-weight: 700; background: #2e7dd4; color: #fff; border: none; border-radius: 8px; padding: .4rem .9rem; cursor: pointer; }
    .add-btn:hover { background: #2569b5; }
  </style>
</head>
<body>
  <div id="error-bar"></div>
  <h1>Zones</h1>
  <p style="font-size:.85rem;color:#5a6e84;margin:-.9rem 0 1.2rem;max-width:46rem">Places in and around the house: where water readings
    are taken, and where products go (sorted on <a href="/receipts/sort" style="color:#2e7dd4">Sort into zones</a>; every zone except
    running-water ones). Renaming a zone renames it on its products too.</p>
  <div class="card">
    <div class="card-header">All Zones</div>
    <div id="zone-list"></div>
    <div class="add-row">
      <input class="add-input" id="add-input" type="text" placeholder="New zone name&hellip;"
             onkeydown="if(event.key==='Enter')addZone()">
      <select class="add-type-sel" id="add-type">
        <option value="">— Select type —</option>
        <option value="running_water">Running Water</option>
        <option value="pooling_water">Pooling Water</option>
        <option value="indoor_room">Indoor Room</option>
        <option value="outdoor_shade">Outdoor Shade</option>
        <option value="outdoor_sun">Outdoor Sun</option>
        <option value="unclassified">Unclassified</option>
      </select>
      <button class="add-btn" onclick="addZone()">Add Zone</button>
    </div>
  </div>
<script>
const ZONE_COLORS = ['#2e7dd4','#e07820','#2a9d6e','#7b4fb5','#c0392b','#16a085','#d35400'];
const ZONE_TYPE_LABELS = {
  running_water:  'Running Water',
  pooling_water:  'Pooling Water',
  indoor_room:    'Indoor Room',
  outdoor_shade:  'Outdoor Shade',
  outdoor_sun:    'Outdoor Sun',
  unclassified:   'Unclassified',
  grocery:        'Groceries',
};

function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }

function showError(msg) {
  const bar = document.getElementById('error-bar');
  bar.style.display = '';
  bar.textContent = msg;
}

async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

let zones = [];

function renderZones() {
  const el = document.getElementById('zone-list');
  if (!zones.length) {
    el.innerHTML = '<div class="empty">No zones yet. Add one below.</div>';
    return;
  }
  el.innerHTML = zones.map((z, i) => {
    const typeBadge = z.zone_type
      ? `<span class="zone-type-badge">${esc(ZONE_TYPE_LABELS[z.zone_type] || z.zone_type)}</span>`
      : '';
    return `
    <div class="zone-row">
      <div class="zone-dot" style="background:${ZONE_COLORS[i % ZONE_COLORS.length]}"></div>
      <span class="zone-name">${esc(z.name)}</span>
      ${typeBadge}
      ${z.n_products ? `<a class="zone-type-badge" style="text-decoration:none;color:#2e7dd4" href="/receipts/items?q=${encodeURIComponent(z.name)}">${z.n_products} product${z.n_products === 1 ? '' : 's'}</a>` : ''}
      ${z.zone_type !== 'running_water' ? `<a class="edit-btn" style="text-decoration:none" href="/zones/${z.id}/categories">Categories${z.n_categories ? ' (' + z.n_categories + ')' : ''}</a>` : ''}
      ${z.builtin ? '<span class="zone-type-badge">Built in</span>' : `
      <button class="edit-btn" onclick="openEditZone(${z.id})">Edit</button>
      <button class="del-btn" onclick="confirmDelete(${z.id},'${z.name.replace(/'/g,"\\\\'")}')">Delete</button>`}
    </div>`;
  }).join('');
}

async function addZone() {
  const inp  = document.getElementById('add-input');
  const typeSel = document.getElementById('add-type');
  const name = inp.value.trim();
  if (!name) { inp.focus(); return; }
  const zone_type = typeSel.value || null;
  try {
    const r = await fetch('/api/water-chemistry/zones', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({name, zone_type}),
    });
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
    zones.push(body);
    inp.value = '';
    typeSel.value = '';
    renderZones();
  } catch(e) { showError('Failed to add zone: ' + e.message); }
}

function confirmDelete(id, name) {
  const zn = zones.find(z => z.id === id);
  const nProducts = zn ? zn.n_products : 0;
  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:999;display:flex;align-items:center;justify-content:center;';
  const box = document.createElement('div');
  box.style.cssText = 'background:#fff;border-radius:14px;padding:1.5rem 1.75rem;max-width:360px;width:92%;box-shadow:0 8px 32px rgba(0,0,0,.18);';
  box.innerHTML = `
    <div style="font-size:1rem;font-weight:700;color:#1a2535;margin-bottom:.4rem">Delete zone &#8220;${esc(name)}&#8221;?</div>
    ${nProducts ? `<div style="font-size:.85rem;color:#8a4b00;margin-bottom:.6rem">Its ${nProducts} product${nProducts === 1 ? '' : 's'} will go back to being unsorted.</div>` : ''}
    <div style="font-size:.85rem;color:#5a6e84;margin-bottom:1.25rem">What should happen to historical readings tagged with this zone?</div>
    <div style="display:flex;flex-direction:column;gap:.55rem">
      <button id="dz-keep"   style="text-align:left;padding:.6rem .9rem;border-radius:9px;border:1.5px solid #d0dce8;background:#fff;cursor:pointer;font-size:.88rem;font-weight:600;color:#1a2535">Keep historical data &mdash; <span style="font-weight:400;color:#5a6e84">readings stay, zone label removed</span></button>
      <button id="dz-purge"  style="text-align:left;padding:.6rem .9rem;border-radius:9px;border:1.5px solid #fba8a8;background:#fff5f5;cursor:pointer;font-size:.88rem;font-weight:600;color:#c0392b">Delete historical data &mdash; <span style="font-weight:400">permanently remove all readings for this zone</span></button>
      <button id="dz-cancel" style="padding:.5rem .9rem;border-radius:9px;border:1.5px solid #d0dce8;background:#f8fafc;cursor:pointer;font-size:.85rem;color:#7a90a8;margin-top:.2rem">Cancel</button>
    </div>`;
  overlay.appendChild(box);
  document.body.appendChild(overlay);
  const close = () => document.body.removeChild(overlay);
  overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
  box.querySelector('#dz-cancel').onclick = close;
  box.querySelector('#dz-keep').onclick  = () => { close(); doDeleteZone(id, name, false); };
  box.querySelector('#dz-purge').onclick = () => { close(); doDeleteZone(id, name, true);  };
}

async function doDeleteZone(id, name, purge) {
  try {
    const url = '/api/water-chemistry/zones/' + id + (purge ? '?purge=true' : '');
    const r = await fetch(url, {method: 'DELETE'});
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
    zones = zones.filter(z => z.id !== id);
    renderZones();
  } catch(e) { showError('Failed to delete zone: ' + e.message); }
}

function openEditZone(id) {
  const z = zones.find(z => z.id === id);
  if (!z) return;

  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:999;display:flex;align-items:center;justify-content:center;';
  const typeOptions = [
    ['', '— Select type —'],
    ['running_water', 'Running Water'],
    ['pooling_water', 'Pooling Water'],
    ['indoor_room', 'Indoor Room'],
    ['outdoor_shade', 'Outdoor Shade'],
    ['outdoor_sun', 'Outdoor Sun'],
    ['unclassified', 'Unclassified'],
  ].map(([v, l]) => `<option value="${v}"${z.zone_type === v ? ' selected' : ''}>${l}</option>`).join('');

  const box = document.createElement('div');
  box.style.cssText = 'background:#fff;border-radius:14px;padding:1.5rem 1.75rem;max-width:380px;width:92%;box-shadow:0 8px 32px rgba(0,0,0,.18);';
  box.innerHTML = `
    <div style="font-size:1rem;font-weight:700;color:#1a2535;margin-bottom:1rem">Edit Zone</div>
    <div style="display:flex;flex-direction:column;gap:.75rem">
      <div>
        <label style="font-size:.75rem;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:#7a90a8;display:block;margin-bottom:.3rem">Name</label>
        <input id="ez-name" type="text" value="${esc(z.name)}"
          style="width:100%;font-size:.95rem;padding:.4rem .75rem;border:1.5px solid #d0dce8;border-radius:8px;color:#1a2535;outline:none;box-sizing:border-box;">
      </div>
      <div>
        <label style="font-size:.75rem;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:#7a90a8;display:block;margin-bottom:.3rem">Type</label>
        <select id="ez-type" style="width:100%;font-size:.9rem;padding:.4rem .6rem;border:1.5px solid #d0dce8;border-radius:8px;background:#fff;color:#1a2535;cursor:pointer;box-sizing:border-box;">${typeOptions}</select>
      </div>
      <div id="ez-err" style="font-size:.82rem;color:#c0392b;display:none"></div>
      <div style="display:flex;gap:.6rem;margin-top:.25rem">
        <button id="ez-save" style="flex:1;font-size:.88rem;font-weight:700;background:#2e7dd4;color:#fff;border:none;border-radius:8px;padding:.5rem .9rem;cursor:pointer;">Save</button>
        <button id="ez-cancel" style="font-size:.88rem;color:#7a90a8;background:none;border:1.5px solid #d0dce8;border-radius:8px;padding:.5rem .9rem;cursor:pointer;">Cancel</button>
      </div>
    </div>`;
  overlay.appendChild(box);
  document.body.appendChild(overlay);

  const close = () => document.body.removeChild(overlay);
  overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
  box.querySelector('#ez-cancel').onclick = close;

  const nameInp = box.querySelector('#ez-name');
  nameInp.focus(); nameInp.select();
  nameInp.onkeydown = e => { if (e.key === 'Enter') doSave(); if (e.key === 'Escape') close(); };

  async function doSave() {
    const name = nameInp.value.trim();
    const zone_type = box.querySelector('#ez-type').value || null;
    const errEl = box.querySelector('#ez-err');
    if (!name) { nameInp.focus(); return; }
    const saveBtn = box.querySelector('#ez-save');
    saveBtn.disabled = true; saveBtn.textContent = 'Saving…';
    try {
      const r = await fetch(`/api/water-chemistry/zones/${id}`, {
        method: 'PATCH', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name, zone_type}),
      });
      const body = await r.json();
      if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
      const idx = zones.findIndex(z => z.id === id);
      if (idx !== -1) zones[idx] = body;
      renderZones();
      close();
    } catch(e) {
      errEl.textContent = e.message; errEl.style.display = '';
      saveBtn.disabled = false; saveBtn.textContent = 'Save';
    }
  }
  box.querySelector('#ez-save').onclick = doSave;
}

async function load() {
  try {
    zones = await fetchJSON('/api/water-chemistry/zones');
    renderZones();
  } catch(e) { showError('Failed to load zones: ' + e.message); }
}

load();
</script>
</body>
</html>"""


_WATER_CHEM_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Water Chemistry</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .back { font-size: .85rem; font-weight: 500; color: #2e7dd4; text-decoration: none; margin-left: .75rem; }
    .cards { display: flex; gap: 1rem; flex-wrap: wrap; margin-bottom: 2rem; }
    .card { background: #fff; border-radius: 12px; padding: 1.2rem 1.5rem; min-width: 180px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .card .metric-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .2rem; }
    .card .metric-value { font-size: 2rem; font-weight: 700; line-height: 1; }
    .card .metric-unit  { font-size: .85rem; color: #7a90a8; margin-left: .2rem; }
    .temp  { color: #e07820; }
    .ph    { color: #2e7dd4; }
    .orp   { color: #7b4fb5; }
    .cl    { color: #2a9d6e; }
    .ec    { color: #c0662b; }
    .tds   { color: #1a6db5; }
    .bat   { color: #7a90a8; }
    .section { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .75rem; }
    #error-bar { display:none; background:#fde8e8; color:#c0392b; border-radius:8px; padding:.6rem 1rem; margin-bottom:1rem; font-size:.85rem; font-weight:500; }
    .no-data { color: #aabbc8; font-style: italic; padding: 1rem; }
    .device-card { background:#fff; border-radius:12px; padding:1.2rem 1.5rem; margin-bottom:.75rem; box-shadow:0 1px 4px rgba(0,0,0,.08); }
    .device-header { display:flex; align-items:center; gap:1rem; flex-wrap:wrap; margin-bottom:.75rem; }
    .device-name { font-size:1rem; font-weight:700; color:#1a2535; }
    .device-status { font-size:.78rem; font-weight:600; padding:.2rem .6rem; border-radius:20px; }
    .device-status.online { background:#eafaf1; color:#2a9d6e; }
    .device-status.offline { background:#fde8e8; color:#c0392b; }
    .zone-list { display:flex; gap:1rem; flex-wrap:wrap; margin-top:.75rem; }
    .zone-card {
      display:block; text-decoration:none; background:#fff; border-radius:12px;
      padding:1.1rem 1.5rem; min-width:180px;
      box-shadow:0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05);
      border-left:4px solid var(--zc,#aabbc8);
      transition:box-shadow .15s, transform .1s;
    }
    .zone-card:hover { box-shadow:0 3px 10px rgba(0,0,0,.13); transform:translateY(-1px); }
    .zone-card.recording { border-left-color:#2a9d6e; cursor:default; }
    .zone-card .zc-name { font-size:1rem; font-weight:700; color:#1a2535; margin-bottom:.3rem; }
    .zone-card .zc-arrow { font-size:.85rem; color:#7a90a8; }
    .zone-card .zc-footer { display:flex; align-items:center; justify-content:space-between; margin-top:.5rem; }
    .zone-card .zc-header { display:flex; align-items:center; gap:.5rem; }
    .zc-online { font-size:.7rem; font-weight:600; padding:.15rem .45rem; border-radius:20px; background:#eafaf1; color:#2a9d6e; }
    .zc-recording-badge { font-size:.7rem; font-weight:600; padding:.15rem .45rem; border-radius:20px; background:#eafaf1; color:#2a9d6e; }
    .zc-status { font-size:.78rem; color:#5a6e84; margin-top:.35rem; }
    .zc-stable { font-size:.78rem; color:#2a9d6e; font-weight:600; margin-top:.35rem; }
    .stop-btn { font-size:.75rem; font-weight:600; padding:.25rem .7rem; border-radius:6px; border:1px solid #e0c0c0; background:#fff5f5; color:#c0392b; cursor:pointer; margin-left:auto; }
    .stop-btn:hover { background:#fde8e8; }
    .stop-btn:disabled { opacity:.5; cursor:default; }
    .record-btn { font-size:.75rem; font-weight:600; padding:.25rem .7rem; border-radius:6px; border:1px solid #c0d8f0; background:#f0f6fd; color:#2e7dd4; cursor:pointer; }
    .record-btn:hover { background:#ddeeff; }
    .record-btn:disabled { opacity:.5; cursor:default; }
    .cancel-btn { font-size:.72rem; font-weight:600; padding:.2rem .55rem; border-radius:6px; border:1px solid #d0dce8; background:#f5f8fa; color:#7a90a8; cursor:pointer; }
    .cancel-btn:hover { background:#e8edf3; }
  </style>
</head>
<body>
  <div id="error-bar"></div>
  <h1>Water Chemistry</h1>

  <div class="section" style="margin-bottom:.75rem">Devices</div>
  <div id="devices-wrap"><span class="no-data">Loading&hellip;</span></div>

  <div style="margin-top:2rem">
    <div class="section" style="margin-bottom:.75rem">Zones</div>
    <div class="zone-list" id="zone-list"><span class="no-data">Loading&hellip;</span></div>
  </div>

<script>
const ZONE_COLORS = ['#2e7dd4','#e07820','#2a9d6e','#7b4fb5','#c0392b','#16a085','#d35400'];
const UNZONED_COLOR = '#aabbc8';

function showError(msg) {
  const el = document.getElementById('error-bar');
  el.textContent = '⚠ ' + msg;
  el.style.display = 'block';
}
async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
function ago(ts) {
  const secs = Math.floor((Date.now() - new Date(ts.replace(' ','T')).getTime()) / 1000);
  if (secs < 0)     return 'just now';
  if (secs < 60)    return secs + 's ago';
  if (secs < 3600)  return Math.floor(secs/60) + 'm ago';
  if (secs < 86400) return Math.floor(secs/3600) + 'h ' + Math.floor((secs%3600)/60) + 'm ago';
  return Math.floor(secs/86400) + 'd ago';
}
function dur(ts) {
  const secs = Math.floor((Date.now() - new Date(ts.replace(' ','T')).getTime()) / 1000);
  if (secs < 60)    return secs + 's';
  if (secs < 3600)  return Math.floor(secs/60) + 'm';
  if (secs < 86400) return Math.floor(secs/3600) + 'h ' + Math.floor((secs%3600)/60) + 'm';
  return Math.floor(secs/86400) + 'd ' + Math.floor((secs%86400)/3600) + 'h';
}
function phColor(ph) {
  if (ph < 7.0 || ph > 7.8) return '#c0392b';
  if (ph >= 7.2 && ph <= 7.6) return '#2a9d6e';
  return '#e07820';
}
function orpColor(orp) {
  if (orp >= 650 && orp <= 750) return '#2a9d6e';
  if (orp < 400 || orp > 900)  return '#c0392b';
  return '#e07820';
}
function clColor(cl) {
  if (cl >= 1.0 && cl <= 3.0) return '#2a9d6e';
  if (cl < 0.5  || cl > 5.0)  return '#c0392b';
  return '#e07820';
}

let _zoneData = null;
let _currentData = null;

function renderZoneList() {
  if (!_zoneData) return;
  const {zones, has_unzoned, online_zones, recording} = _zoneData;

  // Hide Record buttons while a pooling_water zone is being continuously recorded
  const poolingNames = new Set(zones.filter(z => z.zone_type === 'pooling_water').map(z => z.name));
  const isPoolRecording = (_currentData || []).some(
    d => !d.offline && !d.paused && d.current_zone && poolingNames.has(d.current_zone)
  );
  const hideRecordButtons = isPoolRecording || !!recording;
  const container = document.getElementById('zone-list');
  const onlineSet = new Set(online_zones || []);

  const cards = zones.map((z, i) => {
    const name = z.name;
    const color = ZONE_COLORS[i % ZONE_COLORS.length];
    const isRunning = z.zone_type === 'running_water';
    const isPooling = z.zone_type === 'pooling_water';
    const isRecordingThis = recording && recording.zone === name;

    if (isRecordingThis) {
      const count = recording.reading_count;
      const stable = recording.stable;
      const statusLine = stable
        ? '<div class="zc-stable">&#10003; Stable — saving&hellip;</div>'
        : count === 0
          ? '<div class="zc-status">Waiting for device&hellip;</div>'
          : `<div class="zc-status">Measuring&hellip; (${count} reading${count===1?'':'s'})</div>`;
      return `<div class="zone-card recording" style="--zc:#2a9d6e">
        <div class="zc-header">
          <div class="zc-name">${esc(name)}</div>
          <span class="zc-recording-badge">&#9679; Recording</span>
          <button class="cancel-btn" onclick="cancelRecording()" style="margin-left:auto">Cancel</button>
        </div>
        ${statusLine}
      </div>`;
    }

    const badge = onlineSet.has(name) ? '<span class="zc-online">&#9679; Online</span>' : '';
    if (isRunning || isPooling) {
      const recordBtn = hideRecordButtons ? '' :
        `<button class="record-btn" data-zone="${esc(name)}" onclick="startRecording(this)">Record</button>`;
      return `<div class="zone-card" style="--zc:${color}">
        <div class="zc-header"><div class="zc-name">${esc(name)}</div>${badge}</div>
        <div class="zc-footer">
          <a href="/water-chemistry/${encodeURIComponent(name)}" style="font-size:.85rem;color:#7a90a8;text-decoration:none">View chart &rarr;</a>
          ${recordBtn}
        </div>
      </div>`;
    }

    return `<a class="zone-card" href="/water-chemistry/${encodeURIComponent(name)}" style="--zc:${color}">
      <div class="zc-header"><div class="zc-name">${esc(name)}</div>${badge}</div>
      <div class="zc-arrow">View chart &rarr;</div>
    </a>`;
  });

  if (has_unzoned) {
    cards.push(`<a class="zone-card" href="/water-chemistry/__unzoned__" style="--zc:${UNZONED_COLOR}">
      <div class="zc-header"><div class="zc-name" style="color:#7a90a8">Unzoned</div></div>
      <div class="zc-arrow">View chart &rarr;</div>
    </a>`);
  }
  container.innerHTML = cards.length ? cards.join('') : '<span class="no-data">No readings yet.</span>';
}

async function loadZoneList() {
  try {
    _zoneData = await fetchJSON('/api/water-chemistry/zone-list');
    renderZoneList();
  } catch(e) { showError('Failed to load zones: ' + e.message); }
}

async function startRecording(btn) {
  const zoneName = btn.dataset.zone;
  btn.disabled = true;
  btn.textContent = 'Starting…';
  try {
    const r = await fetch('/api/water-chemistry/zones/' + encodeURIComponent(zoneName) + '/record', {
      method: 'POST',
    });
    const body = await r.json();
    if (!r.ok) { showError(body.error || 'Failed to start recording'); btn.disabled = false; btn.textContent = 'Record'; return; }
    await loadZoneList();
  } catch(e) { showError('Failed to start recording: ' + e.message); btn.disabled = false; btn.textContent = 'Record'; }
}

async function cancelRecording() {
  try {
    const r = await fetch('/api/water-chemistry/record/cancel', {method: 'POST'});
    const body = await r.json();
    if (!r.ok) { showError(body.error || 'Cancel failed'); return; }
    await loadZoneList();
  } catch(e) { showError('Cancel failed: ' + e.message); }
}

async function stopRecording(btn, label) {
  if (!confirm(`Stop recording for ${label}? The device will go offline.`)) return;
  btn.disabled = true;
  btn.textContent = 'Stopping…';
  try {
    const r = await fetch('/api/water-chemistry/stop', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({label}),
    });
    const data = await r.json();
    if (!r.ok) { showError(data.error || 'Stop failed'); btn.disabled = false; btn.textContent = 'Stop Recording'; return; }
    await loadCurrent();
  } catch(e) { showError('Stop failed: ' + e.message); btn.disabled = false; btn.textContent = 'Stop Recording'; }
}

async function resumeRecording(btn, label) {
  btn.disabled = true;
  btn.textContent = 'Resuming…';
  try {
    const r = await fetch('/api/water-chemistry/resume', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({label}),
    });
    const data = await r.json();
    if (!r.ok) { showError(data.error || 'Resume failed'); btn.disabled = false; btn.textContent = 'Resume'; return; }
    await loadCurrent();
  } catch(e) { showError('Resume failed: ' + e.message); btn.disabled = false; btn.textContent = 'Resume'; }
}

async function loadCurrent() {
  try {
    const rows = await fetchJSON('/api/water-chemistry/current');
    _currentData = rows;
    renderZoneList();
    const wrap = document.getElementById('devices-wrap');
    if (!rows.length) { wrap.innerHTML = '<span class="no-data">No devices yet.</span>'; return; }
    wrap.innerHTML = rows.map(r => `
      <div class="device-card">
        <div class="device-header">
          <span class="device-name">BLE-YC01</span>
          <span class="device-status ${r.offline ? 'offline' : 'online'}">${r.offline ? '&#9679; Offline' : '&#9679; Online'}</span>
          <span style="font-size:.75rem;color:#aabbc8">for ${dur(r.streak_start)}</span>
          <span style="font-size:.78rem;color:${r.current_zone ? '#7a90a8' : '#aabbc8'}">&rarr; ${r.current_zone ? esc(r.current_zone) : 'No zone'}</span>
          ${r.paused
            ? `<button class="stop-btn" style="color:#7a90a8;border-color:#c8d5e0;background:#f5f8fa" onclick="resumeRecording(this,'${esc(r.label)}')">Resume</button>`
            : (!r.offline ? `<button class="stop-btn" onclick="stopRecording(this,'${esc(r.label)}')">Stop Recording</button>` : '')}
        </div>
        <div class="cards" style="margin-bottom:0;gap:.75rem">
          <div class="card"><div class="metric-label">Temperature</div><div class="metric-value temp">${r.temp_f != null ? r.temp_f.toFixed(1) : '—'}<span class="metric-unit">°F</span></div></div>
          <div class="card"><div class="metric-label">pH</div><div class="metric-value" style="color:${phColor(r.ph)}">${r.ph != null ? r.ph.toFixed(2) : '—'}</div></div>
          <div class="card"><div class="metric-label">ORP</div><div class="metric-value" style="color:${orpColor(r.orp)}">${r.orp != null ? r.orp : '—'}<span class="metric-unit">mV</span></div></div>
          <div class="card"><div class="metric-label">Free Cl</div><div class="metric-value" style="color:${clColor(r.chlorine)}">${r.chlorine != null ? r.chlorine.toFixed(1) : '—'}<span class="metric-unit">mg/L</span></div></div>
          <div class="card"><div class="metric-label">EC</div><div class="metric-value ec">${r.ec != null ? r.ec : '—'}<span class="metric-unit">µS/cm</span></div></div>
          <div class="card"><div class="metric-label">TDS</div><div class="metric-value tds">${r.tds != null ? r.tds : '—'}<span class="metric-unit">ppm</span></div></div>
          <div class="card"><div class="metric-label">Battery</div><div class="metric-value bat">${r.battery != null ? r.battery : '—'}<span class="metric-unit">%</span></div></div>
        </div>
      </div>
    `).join('');
  } catch(e) { showError('Failed to load current readings: ' + e.message); }
}

loadCurrent();
loadZoneList();
setInterval(loadCurrent, 30000);
setInterval(() => {
  if (_zoneData && _zoneData.recording) loadZoneList();
}, 15000);
</script>
</body>
</html>"""


_RUNNING_WATER_ZONE_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__ZONE_TITLE__ — Water Chemistry</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .back { font-size: .85rem; font-weight: 500; color: #2e7dd4; text-decoration: none; margin-left: .75rem; }
    .zone-type-label { font-size: .8rem; color: #7a90a8; margin-bottom: 1.5rem; }
    #error-bar { display:none; background:#fde8e8; color:#c0392b; border-radius:8px; padding:.6rem 1rem; margin-bottom:1rem; font-size:.85rem; font-weight:500; }
    .card { background: #fff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); overflow: hidden; }
    .card-header { font-size: .75rem; font-weight: 700; text-transform: uppercase; letter-spacing: .07em; color: #7a90a8; padding: .75rem 1.25rem; background: #f8fafc; border-bottom: 1px solid #e8edf3; display: flex; justify-content: space-between; align-items: center; }
    .card-header .refresh-note { font-size: .7rem; color: #aabbc8; font-weight: 400; text-transform: none; letter-spacing: 0; }
    table { width: 100%; border-collapse: collapse; font-size: .88rem; }
    th { font-size: .72rem; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; color: #7a90a8; padding: .55rem 1rem; text-align: right; border-bottom: 1px solid #e8edf3; white-space: nowrap; }
    th:first-child { text-align: left; }
    td { padding: .6rem 1rem; border-bottom: 1px solid #f0f4f8; text-align: right; color: #1a2535; white-space: nowrap; }
    td:first-child { text-align: left; color: #5a6e84; font-size: .82rem; }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: #f8fafc; }
    .no-data { padding: 1.5rem 1.25rem; color: #aabbc8; font-size: .88rem; }
    .val-ph { color: #2e7dd4; font-weight: 600; }
    .val-orp { color: #7b4fb5; font-weight: 600; }
    .val-cl { color: #2a9d6e; font-weight: 600; }
    .val-temp { color: #e07820; font-weight: 600; }
    .val-ec { color: #c0662b; font-weight: 600; }
    .val-tds { color: #1a6db5; font-weight: 600; }
  </style>
</head>
<body>
  <div id="error-bar"></div>
  <h1>__ZONE_TITLE__ <span id="status-badge"></span></h1>
  <p class="zone-type-label">Running Water</p>
  <div class="card">
    <div class="card-header">
      Recent Readings
      <span class="refresh-note" id="refresh-note">Updating every 30s</span>
    </div>
    <div id="table-wrap">
      <div class="no-data">Loading&hellip;</div>
    </div>
  </div>
<script>
const ZONE = __ZONE_JSON__;

function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }

function showError(msg) {
  const el = document.getElementById('error-bar');
  el.textContent = msg; el.style.display = '';
}

async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

function fmt(v, dec=2) { return v != null ? Number(v).toFixed(dec) : '—'; }

function tsLabel(ts) {
  const d = new Date(ts.replace(' ', 'T'));
  const now = new Date();
  const diffMs = now - d;
  const diffMin = Math.floor(diffMs / 60000);
  const time = d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  const date = d.toLocaleDateString([], {month: 'short', day: 'numeric'});
  const ago = diffMin < 1 ? 'just now' : diffMin < 60 ? diffMin + 'm ago' : date;
  return `<span title="${esc(ts)}">${time} <span style="color:#aabbc8;font-size:.75rem">${ago}</span></span>`;
}

async function load() {
  try {
    const [rows, devices] = await Promise.all([
      (await fetch('/api/pool/recent?zone=' + encodeURIComponent(ZONE) + '&limit=50')).json(),
      fetchJSON('/api/water-chemistry/current'),
    ]);
    const monitored = devices.some(d => d.current_zone === ZONE && !d.offline);
    const badge = document.getElementById('status-badge');
    badge.innerHTML = monitored
      ? '<span style="color:#2a9d6e;font-size:.8rem;font-weight:600;margin-left:.5rem">&#9679; Online</span>'
      : '<span style="color:#aabbc8;font-size:.8rem;font-weight:600;margin-left:.5rem">&#9679; Offline</span>';
    const wrap = document.getElementById('table-wrap');
    if (!Array.isArray(rows) || !rows.length) {
      wrap.innerHTML = '<div class="no-data">No readings yet for this zone.</div>';
      return;
    }
    wrap.innerHTML = `<table>
      <thead><tr>
        <th>Time</th>
        <th>Temp</th>
        <th>pH</th>
        <th>ORP</th>
        <th>Free Cl</th>
        <th>EC</th>
        <th>TDS</th>
        <th>Batt</th>
      </tr></thead>
      <tbody>${rows.map(r => `<tr>
        <td>${tsLabel(r.ts)}</td>
        <td class="val-temp">${fmt(r.temp_f, 1)}<span style="color:#aabbc8;font-size:.78rem"> °F</span></td>
        <td class="val-ph">${fmt(r.ph)}</td>
        <td class="val-orp">${fmt(r.orp, 0)}<span style="color:#aabbc8;font-size:.78rem"> mV</span></td>
        <td class="val-cl">${fmt(r.chlorine)}<span style="color:#aabbc8;font-size:.78rem"> mg/L</span></td>
        <td class="val-ec">${fmt(r.ec, 0)}<span style="color:#aabbc8;font-size:.78rem"> µS</span></td>
        <td class="val-tds">${fmt(r.tds, 0)}<span style="color:#aabbc8;font-size:.78rem"> ppm</span></td>
        <td>${fmt(r.battery, 0)}<span style="color:#aabbc8;font-size:.78rem"> %</span></td>
      </tr>`).join('')}</tbody>
    </table>`;
  } catch(e) { showError('Failed to load readings: ' + e.message); }
}

load();
setInterval(load, 30000);
</script>
</body>
</html>"""


_WATER_CHEM_ZONE_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__ZONE_TITLE__ — Water Chemistry</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .back { font-size: .85rem; font-weight: 500; color: #2e7dd4; text-decoration: none; margin-left: .75rem; }
    #error-bar { display:none; background:#fde8e8; color:#c0392b; border-radius:8px; padding:.6rem 1rem; margin-bottom:1rem; font-size:.85rem; font-weight:500; }
    .metric-btns { display: flex; gap: .5rem; flex-wrap: wrap; margin-bottom: 1rem; }
    .metric-btn {
      font-size: .8rem; font-weight: 600; padding: .4rem .9rem; border-radius: 20px;
      border: 2px solid transparent; cursor: pointer; background: #fff;
      color: #7a90a8; transition: all .15s;
      box-shadow: 0 1px 3px rgba(0,0,0,.08);
    }
    .metric-btn:hover { background: #f0f4f8; }
    .metric-btn.active { color: #fff; border-color: transparent; }
    .metric-btn[data-metric="temp_f"].active  { background: #e07820; }
    .metric-btn[data-metric="ph"].active      { background: #2e7dd4; }
    .metric-btn[data-metric="orp"].active     { background: #7b4fb5; }
    .metric-btn[data-metric="chlorine"].active{ background: #2a9d6e; }
    .metric-btn[data-metric="ec"].active      { background: #c0662b; }
    .metric-btn[data-metric="tds"].active     { background: #1a6db5; }
    .metric-btn[data-metric="battery"].active { background: #7a90a8; }
    .metric-desc { font-size: .82rem; color: #5a6e84; background: #f0f4f8; border-left: 3px solid #d0dce8; border-radius: 0 6px 6px 0; padding: .5rem .85rem; margin-bottom: .75rem; display: none; }
    .chart-wrap { background: #fff; border-radius: 12px; padding: 1.25rem 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08); margin-bottom: 2rem; }
    .btn-group { margin-bottom: 1.2rem; }
    .btn-group-label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .4rem; }
    .range-btns { display: flex; gap: .4rem; flex-wrap: wrap; }
    .range-btns button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; transition: all .15s; }
    .range-btns button:hover { background: #f0f4f8; border-color: #aabbc8; }
    .range-btns button.active { background: #2e7dd4; color: #fff; border-color: #2e7dd4; }
    .range-btns button:disabled { opacity: .3; cursor: default; pointer-events: none; }
    .res-row { display: flex; align-items: center; gap: .6rem; margin-bottom: 1.2rem; }
    .res-row label { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; }
    .res-row select { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .3rem .7rem; font-size: .85rem; font-weight: 500; cursor: pointer; }
    #resp-size { font-size: .72rem; color: #4a6080; }
    .readings-card { background: #fff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); overflow: hidden; margin-top: 1.5rem; }
    .readings-card-header { font-size: .75rem; font-weight: 700; text-transform: uppercase; letter-spacing: .07em; color: #7a90a8; padding: .75rem 1.25rem; background: #f8fafc; border-bottom: 1px solid #e8edf3; }
    table { width: 100%; border-collapse: collapse; font-size: .88rem; }
    th { font-size: .72rem; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; color: #7a90a8; padding: .55rem 1rem; text-align: right; border-bottom: 1px solid #e8edf3; white-space: nowrap; }
    th:first-child { text-align: left; }
    td { padding: .6rem 1rem; border-bottom: 1px solid #f0f4f8; text-align: right; color: #1a2535; white-space: nowrap; }
    td:first-child { text-align: left; color: #5a6e84; font-size: .82rem; }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: #f8fafc; }
    .no-data { padding: 1.5rem 1.25rem; color: #aabbc8; font-size: .88rem; }
    .val-ph { color: #2e7dd4; font-weight: 600; }
    .val-orp { color: #7b4fb5; font-weight: 600; }
    .val-cl { color: #2a9d6e; font-weight: 600; }
    .val-temp { color: #e07820; font-weight: 600; }
    .val-ec { color: #c0662b; font-weight: 600; }
    .val-tds { color: #1a6db5; font-weight: 600; }
  </style>
</head>
<body>
  <div id="error-bar"></div>
  <h1>__ZONE_TITLE__ <span id="status-badge"></span></h1>

  <div class="res-row">
    <label for="res">Resolution</label>
    <select id="res" onchange="resolution=this.value; invalidateHistoryCache(); loadHistoryForChart()">
      <option value="low">Low</option>
      <option value="medium">Medium</option>
      <option value="max">Max</option>
    </select>
    <span id="resp-size"></span>
  </div>
  <div class="btn-group" id="recent-group">
    <div class="btn-group-label">Most Recent</div>
    <div class="range-btns" id="recent-btns">
      <button id="btn-prev" onclick="shiftView(-1)">&#8592;</button>
      <button onclick="setRange(1)" data-days="1" class="active">24h</button>
      <button onclick="setRange(3)" data-days="3">3d</button>
      <button onclick="setRange(7)" data-days="7">7d</button>
      <button onclick="setRange(30)" data-days="30">30d</button>
      <button id="btn-next" onclick="shiftView(1)" disabled>&#8594;</button>
    </div>
  </div>
  <div class="btn-group">
    <div class="btn-group-label">By Month</div>
    <div class="range-btns" id="month-btns">
      <button onclick="setAllMonths()">All Months</button>
      <button onclick="setMonth(1)">Jan</button>
      <button onclick="setMonth(2)">Feb</button>
      <button onclick="setMonth(3)">Mar</button>
      <button onclick="setMonth(4)">Apr</button>
      <button onclick="setMonth(5)">May</button>
      <button onclick="setMonth(6)">Jun</button>
      <button onclick="setMonth(7)">Jul</button>
      <button onclick="setMonth(8)">Aug</button>
      <button onclick="setMonth(9)">Sep</button>
      <button onclick="setMonth(10)">Oct</button>
      <button onclick="setMonth(11)">Nov</button>
      <button onclick="setMonth(12)">Dec</button>
    </div>
  </div>

  <div class="metric-btns" id="metric-btns">
    <button class="metric-btn active" data-metric="temp_f"  data-label="Temperature" data-unit="°F"    data-desc="Water temperature.">Temperature</button>
    <button class="metric-btn"        data-metric="ph"       data-label="pH"          data-unit=""           data-desc="Acidity/alkalinity of the water. Ideal range: 7.2–7.6. Outside 7.0–7.8 indicates a problem.">pH</button>
    <button class="metric-btn"        data-metric="orp"      data-label="ORP"         data-unit="mV"         data-desc="Oxidation-Reduction Potential — how effective the sanitizer is at killing bacteria. Higher = more sanitizing power. Ideal: 650–750 mV.">ORP</button>
    <button class="metric-btn"        data-metric="chlorine" data-label="Free Cl"     data-unit="mg/L"       data-desc="Free Chlorine — the active chlorine available to sanitize the water. Ideal: 1–3 mg/L.">Free Cl</button>
    <button class="metric-btn"        data-metric="ec"       data-label="EC"          data-unit="µS/cm" data-desc="Electrical Conductivity — measures dissolved minerals and salts.">EC</button>
    <button class="metric-btn"        data-metric="tds"      data-label="TDS"         data-unit="ppm"        data-desc="Total Dissolved Solids — the sum of all dissolved substances in parts per million.">TDS</button>
    <button class="metric-btn"        data-metric="battery"  data-label="Battery"     data-unit="%"          data-desc="Battery level of the BLE-YC01 sensor.">Battery</button>
  </div>

  <div id="metric-desc" class="metric-desc"></div>

  <div class="chart-wrap">
    <canvas id="pool-chart"></canvas>
  </div>

  <div class="readings-card">
    <div class="readings-card-header">Recent Readings</div>
    <div id="readings-table-wrap">
      <div class="no-data">Loading&hellip;</div>
    </div>
  </div>

<script>
const ZONE = __ZONE_JSON__;
const ZONE_COLOR = __ZONE_COLOR_JSON__;
const YEAR_PALETTE = ['#2e7dd4','#e07820','#2a9d6e','#7b4fb5','#c0392b','#16a085','#d35400'];

let historyCache = {};
let poolChart = null;
let chartXMin = null, chartXMax = null, chartXUnit = 'hour';
let mode = 'recent', rangeDays = 1, activeMonth = null, offsetMs = 0;

const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
const isLocal  = /^192\\.168\\./.test(location.hostname) || /\\.local$/.test(location.hostname);
let resolution = isLocal ? 'max' : isMobile ? 'low' : 'medium';
document.getElementById('res').value = resolution;

const BUCKETS = {
  recent: {
    low:    {1: 30,  3: 60,  7: 120, 30: 360},
    medium: {1: 5,   3: 20,  7: 30,  30: 60},
    max:    {1: 1,   3: 5,   7: 10,  30: 20},
  },
  month:  { low: 240, medium: 60, max: 10 },
  year:   { low: 1440, medium: 360, max: 60 },
};
function getBucket() {
  if (mode === 'recent') return BUCKETS.recent[resolution][rangeDays] ?? 60;
  return BUCKETS[mode][resolution];
}

function showError(msg) {
  const el = document.getElementById('error-bar');
  el.textContent = '⚠ ' + msg;
  el.style.display = 'block';
}
async function fetchJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
function localISO(d) {
  // Absolute instant (UTC, "Z"); the server converts it to its own local time.
  return d.toISOString();
}

function setRange(days) {
  mode = 'recent'; rangeDays = days; offsetMs = 0;
  document.querySelectorAll('#recent-btns button[data-days]').forEach(b =>
    b.classList.toggle('active', parseFloat(b.dataset.days) === days));
  document.querySelectorAll('#month-btns button').forEach(b => b.classList.remove('active'));
  invalidateHistoryCache();
  loadHistoryForChart();
}
function shiftView(dir) {
  offsetMs += dir * rangeDays * 86400000;
  if (offsetMs > 0) offsetMs = 0;
  invalidateHistoryCache();
  loadHistoryForChart();
}
function setAllMonths() {
  mode = 'year';
  document.querySelectorAll('#recent-btns button[data-days]').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('#month-btns button').forEach((b,i) => b.classList.toggle('active', i === 0));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  invalidateHistoryCache();
  loadHistoryForChart();
}
function setMonth(m) {
  mode = 'month'; activeMonth = m;
  document.querySelectorAll('#recent-btns button[data-days]').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('#month-btns button').forEach((b,i) => b.classList.toggle('active', i === m));
  document.getElementById('btn-prev').disabled = true;
  document.getElementById('btn-next').disabled = true;
  invalidateHistoryCache();
  loadHistoryForChart();
}
function invalidateHistoryCache() { historyCache = {}; }

function buildTimePoints(rows, metric) {
  const GAP_MS = 15 * 60 * 1000;
  const points = [];
  for (let i = 0; i < rows.length; i++) {
    const r = rows[i];
    if (i > 0) {
      const prev = new Date(rows[i-1].ts.replace(' ','T')).getTime();
      const curr = new Date(r.ts.replace(' ','T')).getTime();
      if (curr - prev > GAP_MS) points.push({ x: new Date(prev + (curr-prev)/2), y: null });
    }
    if (r[metric] != null) points.push({ x: new Date(r.ts.replace(' ','T')), y: r[metric] });
  }
  return points;
}

function buildDatasets() {
  const btn    = document.querySelector('.metric-btn.active');
  const metric = btn?.dataset.metric || 'temp_f';
  const unit   = btn?.dataset.unit   || '';
  const isGrouped = mode === 'month' || mode === 'year';
  const rows   = historyCache[ZONE] || [];
  if (!rows.length) return [];

  if (isGrouped) {
    const byYear = {};
    for (const r of rows) (byYear[r.year] ??= []).push({ x: new Date(r.ts.replace(' ','T')), y: r[metric] });
    return Object.keys(byYear).sort().map((year, yi) => {
      const c = yi === 0 ? ZONE_COLOR : YEAR_PALETTE[(1 + yi) % YEAR_PALETTE.length];
      return {
        label: year,
        data: byYear[year],
        borderColor: c, backgroundColor: 'transparent',
        borderWidth: yi === 0 ? 2 : 1.5, borderDash: yi > 0 ? [4,3] : [],
        pointRadius: 0, tension: 0, spanGaps: false,
      };
    });
  }
  const points = buildTimePoints(rows, metric);
  return [{
    label: (ZONE === '__unzoned__' ? 'Unzoned' : ZONE) + (unit ? ` (${unit})` : ''),
    data: points,
    borderColor: ZONE_COLOR, backgroundColor: ZONE_COLOR + '22',
    borderWidth: 2, pointRadius: 2, pointHoverRadius: 4,
    fill: true, tension: 0, spanGaps: false,
  }];
}

function renderChart() {
  const btn  = document.querySelector('.metric-btn.active');
  const unit = btn?.dataset.unit || '';
  const datasets = buildDatasets();

  if (!poolChart) {
    const ctx = document.getElementById('pool-chart').getContext('2d');
    poolChart = new Chart(ctx, {
      type: 'line',
      data: { datasets },
      options: {
        animation: false, parsing: false, responsive: true,
        interaction: { mode: 'index', intersect: false },
        scales: {
          x: {
            type: 'time',
            time: { tooltipFormat: 'MMM d, h:mm a', unit: chartXUnit },
            min: chartXMin, max: chartXMax,
            grid: { color: '#f0f4f8' },
            ticks: { color: '#7a90a8', maxTicksLimit: 10 },
          },
          y: {
            grid: { color: '#f0f4f8' },
            ticks: { color: '#7a90a8' },
            title: { display: !!unit, text: unit, color: '#7a90a8', font: { size: 11 } },
          },
        },
        plugins: {
          legend: { labels: { color: '#4a6080', boxWidth: 12 } },
          tooltip: {
            callbacks: {
              label: ctx => {
                const u = document.querySelector('.metric-btn.active')?.dataset.unit || '';
                return (ctx.dataset.label || '') + ': ' + ctx.parsed.y + (u ? ' ' + u : '');
              }
            }
          }
        }
      }
    });
  } else {
    poolChart.data.datasets = datasets;
    poolChart.options.scales.x.min  = chartXMin;
    poolChart.options.scales.x.max  = chartXMax;
    poolChart.options.scales.x.time.unit = chartXUnit;
    poolChart.options.scales.y.title.display = !!unit;
    poolChart.options.scales.y.title.text    = unit;
    poolChart.update();
  }
}

function updateDesc(btn) {
  const el = document.getElementById('metric-desc');
  const desc = btn ? btn.dataset.desc : '';
  if (desc) { el.textContent = desc; el.style.display = 'block'; }
  else { el.style.display = 'none'; }
}

document.getElementById('metric-btns').addEventListener('click', e => {
  const btn = e.target.closest('.metric-btn');
  if (!btn) return;
  document.querySelectorAll('.metric-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  updateDesc(btn);
  renderChart();
});
updateDesc(document.querySelector('.metric-btn.active'));

async function fetchZoneHistory() {
  const base = '/api/water-chemistry/history';
  const zp = '&zone=' + encodeURIComponent(ZONE);
  if (mode === 'recent') {
    const xMax = new Date(Date.now() + offsetMs);
    const xMin = new Date(xMax.getTime() - rangeDays * 86400000);
    return await fetchJSON(base + '?bucket_minutes=' + getBucket()
      + '&start=' + encodeURIComponent(localISO(xMin))
      + '&end='   + encodeURIComponent(localISO(xMax)) + zp);
  } else if (mode === 'month') {
    return await fetchJSON('/api/water-chemistry/history/month?month=' + activeMonth
      + '&bucket_minutes=' + getBucket() + zp);
  } else {
    return await fetchJSON('/api/water-chemistry/history/year?bucket_minutes=' + getBucket() + zp);
  }
}

async function loadHistoryForChart() {
  try {
    if (mode === 'recent') {
      const xMax = new Date(Date.now() + offsetMs);
      const xMin = new Date(xMax.getTime() - rangeDays * 86400000);
      chartXMin = xMin; chartXMax = xMax;
      chartXUnit = rangeDays <= 1 ? 'hour' : 'day';
    } else if (mode === 'month') {
      chartXMin = new Date(2000, activeMonth - 1, 1);
      chartXMax = new Date(2000, activeMonth, 0, 23, 59, 59);
      chartXUnit = 'day';
    } else {
      chartXMin = new Date(2000, 0, 1);
      chartXMax = new Date(2000, 11, 31, 23, 59, 59);
      chartXUnit = 'month';
    }

    if (!historyCache[ZONE]) {
      historyCache[ZONE] = await fetchZoneHistory();
    }
    const totalPts = historyCache[ZONE].length;
    renderChart();
    document.getElementById('resp-size').textContent = totalPts + ' pts';

    if (mode === 'recent') {
      const peek = await fetchJSON('/api/water-chemistry/history?end=' + encodeURIComponent(localISO(chartXMin))
        + '&limit=1&zone=' + encodeURIComponent(ZONE));
      document.getElementById('btn-prev').disabled = peek.length === 0;
      document.getElementById('btn-next').disabled = offsetMs >= 0;
    }
  } catch(e) { showError('Failed to load history: ' + e.message); }
}

const MONTH_NAMES = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

async function init() {
  try {
    const devices = await fetchJSON('/api/water-chemistry/current');
    const monitored = devices.some(d => d.current_zone === ZONE && !d.offline);
    const badge = document.getElementById('status-badge');
    if (monitored) {
      badge.innerHTML = '<span style="color:#2a9d6e;font-size:.8rem;font-weight:600;margin-left:.5rem">&#9679; Online</span>';
    } else {
      badge.innerHTML = '<span style="color:#aabbc8;font-size:.8rem;font-weight:600;margin-left:.5rem">&#9679; Offline</span>';
      document.getElementById('recent-group').style.display = 'none';
      const m = new Date().getMonth() + 1;
      mode = 'month';
      activeMonth = m;
      document.querySelectorAll('#month-btns button').forEach(b => {
        b.classList.toggle('active', b.textContent === MONTH_NAMES[m - 1]);
      });
    }
  } catch(e) { /* keep defaults on error */ }
  loadHistoryForChart();
}

init();

function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function fmt(v, dec=2) { return v != null ? Number(v).toFixed(dec) : '—'; }
function tsLabel(ts) {
  const d = new Date(ts.replace(' ', 'T'));
  const now = new Date();
  const diffMin = Math.floor((now - d) / 60000);
  const time = d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  const date = d.toLocaleDateString([], {month: 'short', day: 'numeric'});
  const ago = diffMin < 1 ? 'just now' : diffMin < 60 ? diffMin + 'm ago' : date;
  return `<span title="${esc(ts)}">${time} <span style="color:#aabbc8;font-size:.75rem">${ago}</span></span>`;
}

async function loadRecentReadings() {
  try {
    const rows = await fetchJSON('/api/pool/recent?zone=' + encodeURIComponent(ZONE) + '&limit=10');
    const wrap = document.getElementById('readings-table-wrap');
    if (!Array.isArray(rows) || !rows.length) {
      wrap.innerHTML = '<div class="no-data">No readings yet for this zone.</div>';
      return;
    }
    wrap.innerHTML = `<table>
      <thead><tr>
        <th>Time</th>
        <th>Temp</th>
        <th>pH</th>
        <th>ORP</th>
        <th>Free Cl</th>
        <th>EC</th>
        <th>TDS</th>
        <th>Batt</th>
      </tr></thead>
      <tbody>${rows.map(r => `<tr>
        <td>${tsLabel(r.ts)}</td>
        <td class="val-temp">${fmt(r.temp_f, 1)}<span style="color:#aabbc8;font-size:.78rem"> °F</span></td>
        <td class="val-ph">${fmt(r.ph)}</td>
        <td class="val-orp">${fmt(r.orp, 0)}<span style="color:#aabbc8;font-size:.78rem"> mV</span></td>
        <td class="val-cl">${fmt(r.chlorine)}<span style="color:#aabbc8;font-size:.78rem"> mg/L</span></td>
        <td class="val-ec">${fmt(r.ec, 0)}<span style="color:#aabbc8;font-size:.78rem"> µS</span></td>
        <td class="val-tds">${fmt(r.tds, 0)}<span style="color:#aabbc8;font-size:.78rem"> ppm</span></td>
        <td>${fmt(r.battery, 0)}<span style="color:#aabbc8;font-size:.78rem"> %</span></td>
      </tr>`).join('')}</tbody>
    </table>`;
  } catch(e) { showError('Failed to load readings: ' + e.message); }
}

loadRecentReadings();
setInterval(loadRecentReadings, 30000);
</script>
</body>
</html>"""


_ZONE_CATEGORIES_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Categories &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    a { color: #2e7dd4; text-decoration: none; } a:hover { text-decoration: underline; }
    h1 { font-size: 1.4rem; font-weight: 700; letter-spacing: -.02em; margin-bottom: .3rem; }
    .intro { color: #5a6e84; font-size: .85rem; margin-bottom: 1.1rem; max-width: 46rem; }
    .card { background: #fff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); max-width: 760px; overflow: hidden; }
    .row { display: flex; align-items: center; gap: .5rem; padding: .45rem 1rem; border-bottom: 1px solid #f0f4f8; min-height: 2.4rem; }
    .row:last-child { border-bottom: none; }
    .name { flex: 1; font-size: .93rem; }
    .top > .name { font-weight: 600; }
    .count { font-size: .75rem; color: #5a6e84; background: #eef2f7; border-radius: 6px; padding: .1rem .45rem; }
    .lock { font-size: .72rem; color: #9aaabb; }
    .row button { font-size: .78rem; color: #2e7dd4; background: none; border: none; cursor: pointer; padding: .2rem .45rem; border-radius: 6px; }
    .row button:hover { background: #e8f1fb; }
    .row button.del { color: #c0392b; }
    .row button.del.armed { background: #c0392b; color: #fff; }
    input[type=text] { font-size: .9rem; padding: .35rem .55rem; border: 1.5px solid #d0dce8; border-radius: 7px; }
    .add { display: flex; gap: .5rem; padding: .8rem 1rem; background: #f8fafc; border-top: 1px solid #e8edf3; }
    .add button { background: #2e7dd4; color: #fff; border: none; border-radius: 7px; padding: .35rem .9rem; cursor: pointer; }
    .err { color: #c0392b; } .muted { color: #7a90a8; }
    #status { margin: .6rem 0; font-size: .85rem; min-height: 1.2em; }
  </style>
</head>
<body>
  <a href="/zones">&larr; Zones</a>
  <h1 id="title">Categories</h1>
  <p class="intro">A tree of categories inside this zone. Put a product in one from its page, a receipt, or
    <a href="/receipts/sort">Sort into zones</a>. Deleting a category moves its sub-categories and products up to its parent.</p>
  <div id="status"></div>
  <div class="card">
    <div id="tree"><div class="row muted">Loading&hellip;</div></div>
    <div class="add"><input type="text" id="new-top" placeholder="New top-level category" maxlength="60">
      <button id="add-top">Add</button></div>
  </div>
<script>
const ZID = +location.pathname.split('/')[2];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
let zone = null, cats = [];

function status(text, err) {
  const el = document.getElementById('status');
  el.className = err ? 'err' : 'muted'; el.textContent = text || '';
}

async function api(url, method, body) {
  const r = await fetch(url, method ? {method, headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : undefined} : undefined);
  const d = await r.json().catch(() => null);
  if (!r.ok) throw new Error((d && d.error) || `HTTP ${r.status}`);
  return d;
}

function render() {
  const el = document.getElementById('tree');
  if (!cats.length) { el.innerHTML = '<div class="row muted">No categories yet. Add one below.</div>'; return; }
  el.innerHTML = cats.map(c => `<div class="row ${c.depth ? '' : 'top'}" data-id="${c.id}" style="padding-left:${1 + c.depth * 1.5}rem">
      <span class="name">${esc(c.name)}</span>
      ${c.n_products ? `<span class="count">${c.n_products}</span>` : ''}
      ${c.builtin ? '<span class="lock" title="Built in: can’t be renamed or deleted">built in</span>' : ''}
      <button data-act="sub">+ Sub-category</button>
      ${c.builtin ? '' : '<button data-act="rename">Rename</button><button data-act="del" class="del">Delete</button>'}
    </div>`).join('');
}

async function load() {
  try {
    const zones = await api('/api/water-chemistry/zones');
    zone = zones.find(z => z.id === ZID);
    if (!zone) throw new Error('No such zone');
    document.title = `${zone.name} categories — Smart Home`;
    document.getElementById('title').textContent = `Categories in ${zone.name}`;
    cats = (await api(`/api/categories?zone=${encodeURIComponent(zone.name)}`)).categories;
    render();
  } catch (e) {
    document.getElementById('tree').innerHTML = `<div class="row err">Could not load: ${esc(e.message)}</div>`;
  }
}

async function create(parentId, name) {
  if (!name.trim()) return;
  try {
    await api('/api/categories', 'POST', {zone: zone.name, parent_id: parentId, name});
    status(`Added ${name.trim()}`);
    await load();
  } catch (e) { status(`Couldn't add it: ${e.message}`, true); }
}

// An input in place of a row's name; Enter saves, Escape cancels
function inlineInput(row, placeholder, value, onSave) {
  const box = document.createElement('input');
  box.type = 'text'; box.maxLength = 60; box.placeholder = placeholder; box.value = value || '';
  const holder = document.createElement('div');
  holder.className = 'row'; holder.style.paddingLeft = row.style.paddingLeft; holder.appendChild(box);
  return {box, holder, wire() {
    box.focus();
    box.addEventListener('keydown', e => {
      if (e.key === 'Enter') onSave(box.value);
      if (e.key === 'Escape') render();
    });
  }};
}

document.getElementById('tree').addEventListener('click', async e => {
  const btn = e.target.closest('button'); if (!btn) return;
  const row = btn.closest('.row'), id = +row.dataset.id, c = cats.find(x => x.id === id);
  if (btn.dataset.act === 'sub') {
    const pad = `${1 + (c.depth + 1) * 1.5}rem`;
    const inp = inlineInput(row, `New category under ${c.name} (Enter to add)`, '', v => create(id, v));
    inp.holder.style.paddingLeft = pad;
    row.after(inp.holder); inp.wire();
  } else if (btn.dataset.act === 'rename') {
    const inp = inlineInput(row, 'Name', c.name, async v => {
      try { await api(`/api/categories/${id}`, 'PATCH', {name: v}); status(`Renamed to ${v.trim()}`); await load(); }
      catch (err) { status(`Couldn't rename it: ${err.message}`, true); }
    });
    row.replaceWith(inp.holder); inp.wire();
  } else if (btn.dataset.act === 'del') {
    if (!btn.classList.contains('armed')) {
      btn.classList.add('armed'); btn.textContent = 'Click again to delete';
      setTimeout(() => { btn.classList.remove('armed'); btn.textContent = 'Delete'; }, 4000);
      return;
    }
    try {
      const r = await api(`/api/categories/${id}`, 'DELETE');
      status(`Deleted ${c.name}${r.products_moved ? `; ${r.products_moved} product(s) moved up` : ''}`);
      await load();
    } catch (err) { status(`Couldn't delete it: ${err.message}`, true); }
  }
});
document.getElementById('add-top').addEventListener('click', () => {
  const box = document.getElementById('new-top'); create(null, box.value).then(() => { box.value = ''; });
});
document.getElementById('new-top').addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('add-top').click(); });
load();
</script>
</body>
</html>
"""


@app.get("/zones/<int:zone_id>/categories")
def zone_categories_page(zone_id):
    """Edit the tree of categories inside one zone (categories.py)."""
    return Response(_ZONE_CATEGORIES_PAGE, mimetype="text/html")


@app.get("/zones")
def zones_page():
    return Response(_ZONES_PAGE, mimetype="text/html")


@app.get("/water-chemistry")
def water_chemistry_page():
    return Response(_WATER_CHEM_PAGE, mimetype="text/html")


@app.get("/water-chemistry/<path:zone_name>")
def water_chemistry_zone_page(zone_name):
    import json as _json
    ZONE_COLORS = ['#2e7dd4', '#e07820', '#2a9d6e', '#7b4fb5', '#c0392b', '#16a085', '#d35400']
    UNZONED_COLOR = '#aabbc8'
    if zone_name == '__unzoned__':
        title = 'Unzoned'
        color = UNZONED_COLOR
        zone_type = None
    else:
        with _conn() as conn:
            rows = conn.execute("SELECT name, zone_type FROM wc_zones ORDER BY id ASC").fetchall()
        zone_row = next((r for r in rows if r["name"] == zone_name), None)
        names = [r[0] for r in rows]
        idx = names.index(zone_name) if zone_name in names else 0
        title = zone_name
        color = ZONE_COLORS[idx % len(ZONE_COLORS)]
        zone_type = zone_row["zone_type"] if zone_row else None
    if zone_type == 'running_water':
        html = (_RUNNING_WATER_ZONE_PAGE_TEMPLATE
                .replace('__ZONE_TITLE__', title)
                .replace('__ZONE_JSON__', _json.dumps(zone_name)))
    else:
        html = (_WATER_CHEM_ZONE_PAGE_TEMPLATE
                .replace('__ZONE_TITLE__', title)
                .replace('__ZONE_JSON__', _json.dumps(zone_name))
                .replace('__ZONE_COLOR_JSON__', _json.dumps(color)))
    return Response(html, mimetype="text/html")


@app.get("/pool")
def pool_page_redirect():
    from flask import redirect
    return redirect("/water-chemistry", code=301)


@app.get("/api/rssi")
def api_rssi():
    """Latest RSSI for every BLE device (sensors + presence devices)."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT label, address, rssi, ts FROM ble_rssi ORDER BY label"
        ).fetchall()
    return jsonify([dict(r) for r in rows])


_RSSI_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Bluetooth Signal &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; color: #1a2535; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.5rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .card { background: #fff; border-radius: 12px; padding: 1.8rem 2rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); max-width: 480px; }
    .select-row { display: flex; align-items: center; gap: .8rem; margin-bottom: 2rem; }
    .select-row label { font-size: .8rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; white-space: nowrap; }
    select { background: #fff; color: #1a2535; border: 1px solid #d0dce8; border-radius: 8px; padding: .45rem .9rem; font-size: .95rem; font-weight: 500; cursor: pointer; flex: 1; }
    .rssi-display { text-align: center; padding: 2rem 0 1.5rem; }
    .rssi-value { font-size: 6rem; font-weight: 800; letter-spacing: -.04em; line-height: 1; transition: color .3s; }
    .rssi-unit { font-size: 1.5rem; font-weight: 500; color: #7a90a8; margin-top: .3rem; }
    .rssi-label { font-size: .8rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-top: 1.2rem; }
    .rssi-ts { font-size: .8rem; color: #aabbcc; margin-top: .4rem; }
    .signal-bar { display: flex; justify-content: center; gap: .35rem; margin-top: 1.5rem; }
    .signal-bar .seg { width: 24px; border-radius: 3px 3px 0 0; background: #e0e8f0; }
    .legend { display: flex; justify-content: center; gap: 1.2rem; margin-top: 1.2rem; font-size: .75rem; color: #7a90a8; }
    .legend span { display: flex; align-items: center; gap: .3rem; }
    .legend span::before { content: ''; display: inline-block; width: 10px; height: 10px; border-radius: 2px; }
    .legend .good::before { background: #2a9d6e; }
    .legend .fair::before { background: #e07820; }
    .legend .poor::before { background: #c0392b; }
    #error-bar { display: none; background: #c0392b; color: #fff; padding: .6rem 1rem; border-radius: 8px; margin-bottom: 1rem; font-size: .88rem; }
    .no-device { text-align: center; color: #aabbcc; padding: 2rem 0; font-size: 1rem; }
  </style>
</head>
<body>
  <h1>Bluetooth Signal</h1>
  <div id="error-bar"></div>
  <div class="card">
    <div class="select-row">
      <label for="device-select">Device</label>
      <select id="device-select">
        <option value="">-- select a device --</option>
      </select>
    </div>
    <div id="rssi-display" class="rssi-display">
      <div class="no-device">Select a device above</div>
    </div>
    <div class="legend">
      <span class="good">Good (&gt;&nbsp;&minus;60&nbsp;dBm)</span>
      <span class="fair">Fair (&minus;60 to &minus;80)</span>
      <span class="poor">Poor (&lt;&nbsp;&minus;80&nbsp;dBm)</span>
    </div>
  </div>
<script>
const sel = document.getElementById('device-select');
const display = document.getElementById('rssi-display');
const errorBar = document.getElementById('error-bar');
let latestData = {};
let intervalId = null;

function showError(msg) {
  errorBar.textContent = msg;
  errorBar.style.display = 'block';
}
function clearError() {
  errorBar.style.display = 'none';
}

function rssiColor(v) {
  if (v > -60) return '#2a9d6e';
  if (v > -80) return '#e07820';
  return '#c0392b';
}

function signalBars(v) {
  const heights = [14, 22, 32, 44, 58];
  let filled;
  if (v > -55) filled = 5;
  else if (v > -65) filled = 4;
  else if (v > -75) filled = 3;
  else if (v > -85) filled = 2;
  else filled = 1;
  const color = rssiColor(v);
  return heights.map((h, i) => {
    const active = i < filled;
    return `<div class="seg" style="height:${h}px;background:${active ? color : '#e0e8f0'};opacity:${active ? 1 : 0.4};"></div>`;
  }).join('');
}

function renderDisplay(label) {
  const d = latestData[label];
  if (!d || d.rssi == null) {
    display.innerHTML = '<div class="no-device">No RSSI data for this device</div>';
    return;
  }
  const color = rssiColor(d.rssi);
  const ts = d.ts ? new Date(d.ts.replace(' ', 'T')).toLocaleTimeString() : '';
  display.innerHTML = `
    <div class="rssi-value" style="color:${color}">${d.rssi}</div>
    <div class="rssi-unit">dBm</div>
    <div class="signal-bar">${signalBars(d.rssi)}</div>
    <div class="rssi-label">${label}</div>
    <div class="rssi-ts">Last updated ${ts}</div>
  `;
}

async function loadRssi() {
  try {
    const r = await fetch('/api/rssi');
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearError();
    latestData = {};
    data.forEach(d => { latestData[d.label] = d; });

    const labels = data.map(d => d.label).sort();
    const current = sel.value;
    const existing = [...sel.options].slice(1).map(o => o.value);
    if (JSON.stringify(existing) !== JSON.stringify(labels)) {
      while (sel.options.length > 1) sel.remove(1);
      labels.forEach(lbl => {
        const opt = document.createElement('option');
        opt.value = lbl;
        opt.textContent = lbl;
        sel.appendChild(opt);
      });
      if (current && labels.includes(current)) sel.value = current;
    }

    const chosen = sel.value;
    if (chosen) renderDisplay(chosen);
  } catch(e) {
    showError('Failed to load RSSI data: ' + e.message);
  }
}

sel.addEventListener('change', () => {
  const chosen = sel.value;
  if (chosen) renderDisplay(chosen);
  else display.innerHTML = '<div class="no-device">Select a device above</div>';
});

loadRssi();
setInterval(loadRssi, 3000);
</script>
</body>
</html>"""


@app.get("/rssi")
def rssi_page():
    return Response(_RSSI_PAGE, mimetype="text/html")


@app.get("/api/map-config")
def api_map_config():
    with _conn() as conn:
        key_row = conn.execute("SELECT value FROM settings WHERE key='google_maps_api_key'").fetchone()
        poly_row = conn.execute(
            "SELECT polygon_json, center_lat, center_lon FROM property_polygon ORDER BY id DESC LIMIT 1"
        ).fetchone()
    import json as _json
    return jsonify({
        'api_key': key_row['value'] if key_row else None,
        'polygon': _json.loads(poly_row['polygon_json']) if poly_row and poly_row['polygon_json'] else None,
        'center_lat': poly_row['center_lat'] if poly_row else None,
        'center_lon': poly_row['center_lon'] if poly_row else None,
    })


@app.post("/api/map-config")
def api_map_config_save():
    import json as _json
    data = request.get_json(silent=True) or {}
    with _conn() as conn:
        if 'api_key' in data:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('google_maps_api_key', ?)",
                (data['api_key'],),
            )
        if 'polygon' in data and data['polygon'] is not None:
            conn.execute("DELETE FROM property_polygon")
            conn.execute(
                "INSERT INTO property_polygon (polygon_json, center_lat, center_lon) VALUES (?, ?, ?)",
                (_json.dumps(data['polygon']), data.get('center_lat'), data.get('center_lon')),
            )
        conn.commit()
    return jsonify({'ok': True})


@app.get("/api/sun-times")
def api_sun_times():
    with _conn() as conn:
        row = conn.execute(
            "SELECT center_lat, center_lon FROM property_polygon ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row or row['center_lat'] is None:
        return jsonify({'error': 'No property polygon saved'}), 400
    try:
        from astral import LocationInfo
        from astral.sun import sun
        location = LocationInfo(latitude=row['center_lat'], longitude=row['center_lon'])
        today = datetime.date.today()
        result = []
        for i in range(-3, 8):
            d = today + datetime.timedelta(days=i)
            s = sun(location.observer, date=d)
            result.append({
                'date': d.isoformat(),
                'sunrise': s['sunrise'].isoformat(),
                'sunset': s['sunset'].isoformat(),
            })
        return jsonify(result)
    except ImportError:
        return jsonify({'error': 'astral library not installed; run: pip install astral'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


_MAP_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Map — Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; max-width: 920px; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .card { background: #fff; border-radius: 12px; padding: 1.25rem 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.5rem; }
    .section-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .75rem; }
    #map { height: 520px; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1rem; display: none; }
    #map-placeholder { height: 520px; border-radius: 12px; background: #e8eef4; display: flex; align-items: center; justify-content: center; color: #7a90a8; font-size: .95rem; margin-bottom: 1rem; text-align: center; padding: 1.5rem; }
    .controls { display: none; gap: .75rem; margin-bottom: 1.5rem; flex-wrap: wrap; align-items: center; }
    .btn { padding: .5rem 1.1rem; border-radius: 8px; font-size: .88rem; font-weight: 600; border: none; cursor: pointer; transition: background .15s; }
    .btn-primary { background: #2e7dd4; color: #fff; }
    .btn-primary:hover:not(:disabled) { background: #2568b8; }
    .btn-primary:disabled { background: #aabbc8; cursor: default; }
    .btn-secondary { background: #f0f4f8; color: #1a2535; border: 1px solid #dde4ec; }
    .btn-secondary:hover { background: #e4eaf2; }
    .key-row { display: flex; gap: .75rem; align-items: center; flex-wrap: wrap; }
    .key-input { flex: 1; min-width: 260px; padding: .5rem .85rem; border-radius: 8px; border: 1px solid #dde4ec; font-size: .88rem; color: #1a2535; background: #fff; outline: none; font-family: monospace; }
    .key-input:focus { border-color: #2e7dd4; box-shadow: 0 0 0 3px rgba(46,125,212,.15); }
    .sun-table { width: 100%; border-collapse: collapse; font-size: .9rem; }
    .sun-table th { text-align: left; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; padding: .4rem .75rem; border-bottom: 1px solid #edf0f4; }
    .sun-table td { padding: .55rem .75rem; border-bottom: 1px solid #f2f4f7; }
    .sun-table tr.today td { background: #fef9ee; font-weight: 600; }
    .sun-table tr.past td { color: #aabbc8; }
    .today-tag { font-size: .7rem; color: #2e7dd4; font-weight: 700; margin-left: .4rem; }
    .saved-badge { font-size: .75rem; font-weight: 600; color: #2a9d6e; background: #e8fdf0; padding: .2rem .55rem; border-radius: 20px; }
    .status-msg { font-size: .85rem; color: #7a90a8; font-style: italic; }
    .measure-result { display: none; font-size: .88rem; font-weight: 600; color: #7a3800; background: #fff3e0; border: 1px solid #f0a855; border-radius: 8px; padding: .45rem .9rem; }
    .meas-units-select { padding: .45rem .7rem; border-radius: 8px; border: 1px solid #dde4ec; font-size: .85rem; color: #1a2535; background: #fff; cursor: pointer; display: none; }
    #_net_err { display: none; position: fixed; top: 1rem; left: 50%; transform: translateX(-50%); background: #fde8e8; color: #c0392b; border-radius: 8px; padding: .6rem 1.2rem; font-size: .85rem; font-weight: 500; z-index: 9999; box-shadow: 0 2px 8px rgba(0,0,0,.15); white-space: nowrap; }
  </style>
</head>
<body>
  <div id="_net_err"></div>
  <h1>Map &nbsp;<a href="/map-settings" style="font-size:.85rem;font-weight:500;color:#7a90a8;text-decoration:none;">Settings &#9881;</a></h1>

  <div id="map-placeholder">Loading map…</div>
  <div id="map"></div>

  <div class="controls" id="map-controls">
    <button class="btn btn-secondary" id="measure-dist-btn" onclick="startMeasureDistance()">Measure Distance</button>
    <button class="btn btn-secondary" id="measure-area-btn" onclick="startMeasureArea()">Measure Area</button>
    <button class="btn btn-secondary" id="cancel-measure-btn" onclick="cancelMeasure()" style="display:none">Cancel Measure</button>
    <select id="meas-units" class="meas-units-select" onchange="onUnitsChange()">
      <option value="us">US (ft / ac)</option>
      <option value="metric">Metric (m / ha)</option>
    </select>
    <span id="measure-result" class="measure-result"></span>
  </div>

  <div class="card" id="sun-card" style="display:none">
    <div class="section-title">Sunrise &amp; Sunset</div>
    <div id="sun-content"><div class="status-msg">Loading…</div></div>
  </div>

<script>
let map, savedPolygon;
let measMode = null, measVertices = [], measPolyline = null, measPolygon = null, measListener = null, measMarkers = [];
let _cursorStyleEl = null;

function setMapCursor(cursor) {
  if (!_cursorStyleEl) {
    _cursorStyleEl = document.createElement('style');
    document.head.appendChild(_cursorStyleEl);
  }
  _cursorStyleEl.textContent = cursor ? '#map, #map * { cursor: ' + cursor + ' !important; }' : '';
}

function showNetworkError(msg) {
  const el = document.getElementById('_net_err');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 6000);
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.style.display = 'none';
}

async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}

async function init() {
  let config;
  try { config = await fetchJSON('/api/map-config'); } catch(e) { return; }

  if (config.api_key) {
    document.getElementById('map-placeholder').style.display = 'none';
    document.getElementById('map').style.display = 'block';

    try {
      await loadMapsAPI(config.api_key);
      await Promise.all([
        google.maps.importLibrary('geometry'),
        google.maps.importLibrary('marker'),
      ]);
    } catch(e) {
      document.getElementById('map').style.display = 'none';
      document.getElementById('map-placeholder').innerHTML = 'Failed to load Google Maps. <a href="/map-settings">Check your API key</a>.';
      document.getElementById('map-placeholder').style.display = 'flex';
      return;
    }

    initMap();
    document.getElementById('map-controls').style.display = 'flex';

    if (config.polygon && config.polygon.length > 0) {
      drawSavedPolygon(config.polygon);
      loadSunTimes();
    }
  } else {
    document.getElementById('map-placeholder').innerHTML = 'No API key configured. <a href="/map-settings" style="color:#2e7dd4">Go to Map Settings</a> to set one up.';
  }
}

function loadMapsAPI(apiKey) {
  return new Promise((resolve, reject) => {
    if (window.google && window.google.maps) { resolve(); return; }
    window._mapsLoaded = resolve;
    const s = document.createElement('script');
    s.src = 'https://maps.googleapis.com/maps/api/js?key=' + encodeURIComponent(apiKey) + '&libraries=geometry&loading=async&callback=_mapsLoaded';
    s.async = true;
    s.defer = true;
    s.onerror = () => reject(new Error('Script load error — check your API key'));
    document.head.appendChild(s);
  });
}

function initMap() {
  map = new google.maps.Map(document.getElementById('map'), {
    center: { lat: 37.0902, lng: -95.7129 },
    zoom: 4,
    mapTypeId: 'satellite',
    tilt: 0,
    clickableIcons: false,
    mapId: 'DEMO_MAP_ID',
  });
}

function drawSavedPolygon(coords) {
  if (savedPolygon) savedPolygon.setMap(null);
  const path = coords.map(c => ({ lat: c[0], lng: c[1] }));
  savedPolygon = new google.maps.Polygon({
    paths: path,
    fillOpacity: 0,
    strokeColor: '#2e7dd4',
    strokeWeight: 3.5,
    editable: false,
    clickable: false,
    map,
  });
  const bounds = new google.maps.LatLngBounds();
  path.forEach(p => bounds.extend(p));
  map.fitBounds(bounds, { padding: 60 });
}

async function loadSunTimes() {
  document.getElementById('sun-card').style.display = '';
  document.getElementById('sun-content').innerHTML = '<div class="status-msg">Loading…</div>';
  try {
    const data = await fetchJSON('/api/sun-times');
    renderSunTimes(data);
  } catch(e) {
    document.getElementById('sun-content').innerHTML = '<div class="status-msg">Could not load sun times.</div>';
  }
}

function addMeasureMarker(latLng) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('width', '22');
  svg.setAttribute('height', '22');
  svg.setAttribute('viewBox', '0 0 22 22');
  svg.style.display = 'block';
  svg.style.cursor = 'grab';
  svg.style.transform = 'translateY(50%)';
  svg.innerHTML =
    '<line x1="11" y1="1" x2="11" y2="21" stroke="#e05c2a" stroke-width="2"/>' +
    '<line x1="1" y1="11" x2="21" y2="11" stroke="#e05c2a" stroke-width="2"/>' +
    '<circle cx="11" cy="11" r="3.5" fill="#e05c2a" stroke="white" stroke-width="1.5"/>';
  const idx = measMarkers.length;
  const marker = new google.maps.marker.AdvancedMarkerElement({
    position: latLng,
    map: map,
    content: svg,
    gmpDraggable: true,
  });
  marker.addListener('drag', (e) => {
    if (!e.latLng) return;
    measVertices[idx] = e.latLng;
    updateMeasureDisplay();
  });
  marker.addListener('dragend', (e) => {
    if (!e.latLng) return;
    measVertices[idx] = e.latLng;
    updateMeasureDisplay();
  });
  measMarkers.push(marker);
}

function clearMeasure() {
  if (measPolyline)  { measPolyline.setMap(null);  measPolyline = null; }
  if (measPolygon)   { measPolygon.setMap(null);   measPolygon = null; }
  if (measListener)  { google.maps.event.removeListener(measListener); measListener = null; }
  measMarkers.forEach(m => { m.map = null; });
  measMarkers = [];
  measVertices = [];
  measMode = null;
  if (map) map.setOptions({ draggableCursor: '' });
  setMapCursor('');
  document.getElementById('measure-dist-btn').style.display = '';
  document.getElementById('measure-area-btn').style.display = '';
  document.getElementById('cancel-measure-btn').style.display = 'none';
  document.getElementById('meas-units').style.display = 'none';
  const res = document.getElementById('measure-result');
  res.style.display = 'none';
  res.textContent = '';
}

function startMeasureDistance() {
  clearMeasure();
  measMode = 'distance';
  map.setOptions({ draggableCursor: 'crosshair' });
  setMapCursor('crosshair');
  document.getElementById('measure-dist-btn').style.display = 'none';
  document.getElementById('measure-area-btn').style.display = 'none';
  document.getElementById('cancel-measure-btn').style.display = '';
  document.getElementById('meas-units').style.display = '';
  const res = document.getElementById('measure-result');
  res.textContent = 'Click on the map to start measuring distance';
  res.style.display = 'inline';
  measListener = map.addListener('click', (e) => {
    if (!e.latLng) return;
    measVertices.push(e.latLng);
    addMeasureMarker(e.latLng);
    updateMeasureDisplay();
  });
}

function startMeasureArea() {
  clearMeasure();
  measMode = 'area';
  map.setOptions({ draggableCursor: 'crosshair' });
  setMapCursor('crosshair');
  document.getElementById('measure-dist-btn').style.display = 'none';
  document.getElementById('measure-area-btn').style.display = 'none';
  document.getElementById('cancel-measure-btn').style.display = '';
  document.getElementById('meas-units').style.display = '';
  const res = document.getElementById('measure-result');
  res.textContent = 'Click on the map to start measuring area (need 3+ points)';
  res.style.display = 'inline';
  measListener = map.addListener('click', (e) => {
    if (!e.latLng) return;
    measVertices.push(e.latLng);
    addMeasureMarker(e.latLng);
    updateMeasureDisplay();
  });
}

function cancelMeasure() { clearMeasure(); }

function updateMeasureDisplay() {
  const res = document.getElementById('measure-result');
  try {
    if (measMode === 'distance') {
      if (measPolyline) measPolyline.setMap(null);
      measPolyline = new google.maps.Polyline({
        path: measVertices,
        strokeColor: '#e05c2a',
        strokeWeight: 2.5,
        map: map,
      });
      if (measVertices.length >= 2) {
        let totalMeters = 0;
        for (let i = 1; i < measVertices.length; i++) {
          totalMeters += google.maps.geometry.spherical.computeDistanceBetween(measVertices[i-1], measVertices[i]);
        }
        res.textContent = 'Distance: ' + fmtDistance(totalMeters);
      } else {
        res.textContent = 'Point placed — click more to measure distance';
      }
    } else if (measMode === 'area') {
      if (measPolygon) measPolygon.setMap(null);
      if (measPolyline) { measPolyline.setMap(null); measPolyline = null; }
      if (measVertices.length >= 3) {
        measPolygon = new google.maps.Polygon({
          paths: measVertices,
          fillColor: '#e05c2a',
          fillOpacity: 0.2,
          strokeColor: '#e05c2a',
          strokeWeight: 2.5,
          map: map,
        });
        const sqMeters = google.maps.geometry.spherical.computeArea(measVertices);
        res.textContent = 'Area: ' + fmtArea(sqMeters);
      } else {
        measPolyline = new google.maps.Polyline({
          path: measVertices,
          strokeColor: '#e05c2a',
          strokeWeight: 2.5,
          map: map,
        });
        res.textContent = measVertices.length + ' point(s) — need 3+ for area';
      }
    }
  } catch(err) {
    res.textContent = 'Error: ' + err.message;
    res.style.display = 'inline';
  }
}

function fmtDistance(meters) {
  const units = document.getElementById('meas-units').value;
  if (units === 'metric') {
    if (meters < 1000) return meters.toFixed(1) + ' m';
    return (meters / 1000).toFixed(3) + ' km (' + Math.round(meters).toLocaleString() + ' m)';
  }
  const feet = meters * 3.28084;
  if (feet < 5280) return Math.round(feet).toLocaleString() + ' ft';
  const miles = feet / 5280;
  return miles.toFixed(2) + ' mi (' + Math.round(feet).toLocaleString() + ' ft)';
}

function fmtArea(sqMeters) {
  const units = document.getElementById('meas-units').value;
  if (units === 'metric') {
    if (sqMeters < 10000) return Math.round(sqMeters).toLocaleString() + ' m²';
    const ha = sqMeters / 10000;
    return ha.toFixed(2) + ' ha (' + Math.round(sqMeters).toLocaleString() + ' m²)';
  }
  const sqFt = sqMeters * 10.7639;
  const acres = sqFt / 43560;
  if (acres < 1) return Math.round(sqFt).toLocaleString() + ' sq ft (' + acres.toFixed(3) + ' ac)';
  return acres.toFixed(2) + ' ac (' + Math.round(sqFt).toLocaleString() + ' sq ft)';
}

function onUnitsChange() {
  if (measMode && measVertices.length > 0) updateMeasureDisplay();
}

function fmtTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

function fmtDate(isoDate) {
  return new Date(isoDate + 'T12:00:00').toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
}

function renderSunTimes(rows) {
  if (!rows || !rows.length) {
    document.getElementById('sun-content').innerHTML = '<div class="status-msg">No data.</div>';
    return;
  }
  const today = new Date().toISOString().slice(0, 10);
  let html = `<table class="sun-table">
    <thead><tr><th>Date</th><th>Sunrise</th><th>Sunset</th><th>Daylight</th></tr></thead>
    <tbody>`;
  for (const row of rows) {
    const isPast   = row.date < today;
    const isToday  = row.date === today;
    const cls      = isToday ? 'today' : isPast ? 'past' : '';
    const sunrise  = new Date(row.sunrise);
    const sunset   = new Date(row.sunset);
    const mins     = Math.round((sunset - sunrise) / 60000);
    const daylight = `${Math.floor(mins / 60)}h ${mins % 60}m`;
    const todayTag = isToday ? '<span class="today-tag">TODAY</span>' : '';
    html += `<tr class="${cls}">
      <td>${fmtDate(row.date)}${todayTag}</td>
      <td>${fmtTime(row.sunrise)}</td>
      <td>${fmtTime(row.sunset)}</td>
      <td>${daylight}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  document.getElementById('sun-content').innerHTML = html;
}

init();
</script>
</body>
</html>"""


@app.get("/map")
def map_page():
    return Response(_MAP_PAGE, mimetype="text/html")


_MAP_SETTINGS_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Map Settings — Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; max-width: 920px; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1.5rem; color: #1a2535; letter-spacing: -.02em; }
    .card { background: #fff; border-radius: 12px; padding: 1.25rem 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.5rem; }
    .section-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .75rem; }
    #map { height: 520px; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1rem; display: none; }
    #map-placeholder { height: 520px; border-radius: 12px; background: #e8eef4; display: flex; align-items: center; justify-content: center; color: #7a90a8; font-size: .95rem; margin-bottom: 1rem; text-align: center; padding: 1.5rem; }
    .controls { display: none; gap: .75rem; margin-bottom: 1.5rem; flex-wrap: wrap; align-items: center; }
    .btn { padding: .5rem 1.1rem; border-radius: 8px; font-size: .88rem; font-weight: 600; border: none; cursor: pointer; transition: background .15s; }
    .btn-primary { background: #2e7dd4; color: #fff; }
    .btn-primary:hover:not(:disabled) { background: #2568b8; }
    .btn-primary:disabled { background: #aabbc8; cursor: default; }
    .btn-secondary { background: #f0f4f8; color: #1a2535; border: 1px solid #dde4ec; }
    .btn-secondary:hover { background: #e4eaf2; }
    .key-row { display: flex; gap: .75rem; align-items: center; flex-wrap: wrap; }
    .key-input { flex: 1; min-width: 260px; padding: .5rem .85rem; border-radius: 8px; border: 1px solid #dde4ec; font-size: .88rem; color: #1a2535; background: #fff; outline: none; font-family: monospace; }
    .key-input:focus { border-color: #2e7dd4; box-shadow: 0 0 0 3px rgba(46,125,212,.15); }
    .saved-badge { font-size: .75rem; font-weight: 600; color: #2a9d6e; background: #e8fdf0; padding: .2rem .55rem; border-radius: 20px; }
    #_net_err { display: none; position: fixed; top: 1rem; left: 50%; transform: translateX(-50%); background: #fde8e8; color: #c0392b; border-radius: 8px; padding: .6rem 1.2rem; font-size: .85rem; font-weight: 500; z-index: 9999; box-shadow: 0 2px 8px rgba(0,0,0,.15); white-space: nowrap; }
  </style>
</head>
<body>
  <div id="_net_err"></div>
  <h1>Map Settings</h1>

  <div class="card">
    <div class="section-title">Google Maps API Key</div>
    <div class="key-row">
      <input type="text" id="api-key-input" class="key-input" placeholder="AIza…" autocomplete="off" spellcheck="false">
      <button class="btn btn-primary" onclick="saveApiKey()">Save Key</button>
    </div>
  </div>

  <div id="map-placeholder">Enter your Google Maps API key above to load the map</div>
  <div id="map"></div>

  <div class="controls" id="map-controls">
    <button class="btn btn-secondary" id="draw-btn" onclick="startDrawing()">Draw Property Boundary</button>
    <button class="btn btn-primary" id="finish-btn" onclick="finishDrawing()" disabled style="display:none">Finish Drawing</button>
    <button class="btn btn-secondary" id="cancel-draw-btn" onclick="cancelDrawing()" style="display:none">Cancel</button>
    <button class="btn btn-primary" id="save-polygon-btn" onclick="savePolygon()" disabled>Save Polygon</button>
    <button class="btn btn-secondary" id="clear-btn" onclick="clearPolygon()" style="display:none">Clear</button>
    <span id="polygon-status"></span>
  </div>

<script>
let map, savedPolygon, pendingPolygon;
let drawVertices = [], drawPolyline = null, clickListener = null;

function showNetworkError(msg) {
  const el = document.getElementById('_net_err');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 6000);
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.style.display = 'none';
}

async function fetchJSON(url, opts) {
  try {
    const r = await fetch(url, opts);
    if (!r.ok) throw new Error(`HTTP ${r.status} ${r.statusText}`);
    const data = await r.json();
    clearNetworkError();
    return data;
  } catch(e) {
    showNetworkError(e.message);
    throw e;
  }
}

async function init() {
  let config;
  try { config = await fetchJSON('/api/map-config'); } catch(e) { return; }

  if (config.api_key) {
    document.getElementById('api-key-input').value = config.api_key;
    document.getElementById('map-placeholder').style.display = 'none';
    document.getElementById('map').style.display = 'block';

    try {
      await loadMapsAPI(config.api_key);
    } catch(e) {
      document.getElementById('map').style.display = 'none';
      document.getElementById('map-placeholder').textContent = 'Failed to load Google Maps. Check that your API key has the Maps JavaScript API enabled.';
      document.getElementById('map-placeholder').style.display = 'flex';
      return;
    }

    initMap();
    document.getElementById('map-controls').style.display = 'flex';

    if (config.polygon && config.polygon.length > 0) {
      drawSavedPolygon(config.polygon);
      document.getElementById('clear-btn').style.display = '';
      document.getElementById('polygon-status').innerHTML = '<span class="saved-badge">Polygon saved</span>';
    }
  }
}

function loadMapsAPI(apiKey) {
  return new Promise((resolve, reject) => {
    if (window.google && window.google.maps) { resolve(); return; }
    window._mapsLoaded = resolve;
    const s = document.createElement('script');
    s.src = 'https://maps.googleapis.com/maps/api/js?key=' + encodeURIComponent(apiKey) + '&loading=async&callback=_mapsLoaded';
    s.async = true;
    s.defer = true;
    s.onerror = () => reject(new Error('Script load error — check your API key'));
    document.head.appendChild(s);
  });
}

function initMap() {
  map = new google.maps.Map(document.getElementById('map'), {
    center: { lat: 37.0902, lng: -95.7129 },
    zoom: 4,
    mapTypeId: 'satellite',
    tilt: 0,
  });
}

function drawSavedPolygon(coords) {
  if (savedPolygon) savedPolygon.setMap(null);
  const path = coords.map(c => ({ lat: c[0], lng: c[1] }));
  savedPolygon = new google.maps.Polygon({
    paths: path,
    fillColor: '#2e7dd4',
    fillOpacity: 0.25,
    strokeColor: '#2e7dd4',
    strokeWeight: 2,
    editable: false,
    map,
  });
  const bounds = new google.maps.LatLngBounds();
  path.forEach(p => bounds.extend(p));
  map.fitBounds(bounds, { padding: 60 });
}

function startDrawing() {
  if (pendingPolygon) { pendingPolygon.setMap(null); pendingPolygon = null; }
  if (drawPolyline)   { drawPolyline.setMap(null);   drawPolyline = null; }
  drawVertices = [];
  if (clickListener) google.maps.event.removeListener(clickListener);

  map.setOptions({ draggableCursor: 'crosshair' });

  clickListener = map.addListener('click', (e) => {
    drawVertices.push(e.latLng);
    if (drawPolyline) drawPolyline.setMap(null);
    drawPolyline = new google.maps.Polyline({
      path: drawVertices.length > 2 ? [...drawVertices, drawVertices[0]] : drawVertices,
      strokeColor: '#2e7dd4',
      strokeWeight: 2,
      map,
    });
    document.getElementById('finish-btn').disabled = drawVertices.length < 3;
  });

  document.getElementById('draw-btn').style.display = 'none';
  document.getElementById('finish-btn').style.display = '';
  document.getElementById('finish-btn').disabled = true;
  document.getElementById('cancel-draw-btn').style.display = '';
  document.getElementById('save-polygon-btn').disabled = true;
}

function finishDrawing() {
  if (drawVertices.length < 3) return;
  google.maps.event.removeListener(clickListener);
  clickListener = null;
  if (drawPolyline) { drawPolyline.setMap(null); drawPolyline = null; }
  map.setOptions({ draggableCursor: '' });

  pendingPolygon = new google.maps.Polygon({
    paths: drawVertices,
    fillColor: '#2e7dd4',
    fillOpacity: 0.25,
    strokeColor: '#2e7dd4',
    strokeWeight: 2,
    editable: true,
    map,
  });
  drawVertices = [];

  document.getElementById('draw-btn').style.display = '';
  document.getElementById('draw-btn').textContent = 'Redraw';
  document.getElementById('finish-btn').style.display = 'none';
  document.getElementById('cancel-draw-btn').style.display = 'none';
  document.getElementById('save-polygon-btn').disabled = false;
}

function cancelDrawing() {
  if (clickListener) { google.maps.event.removeListener(clickListener); clickListener = null; }
  if (drawPolyline)  { drawPolyline.setMap(null); drawPolyline = null; }
  drawVertices = [];
  map.setOptions({ draggableCursor: '' });

  document.getElementById('draw-btn').style.display = '';
  document.getElementById('finish-btn').style.display = 'none';
  document.getElementById('cancel-draw-btn').style.display = 'none';
}

function clearPolygon() {
  if (savedPolygon)   { savedPolygon.setMap(null);   savedPolygon = null; }
  if (pendingPolygon) { pendingPolygon.setMap(null); pendingPolygon = null; }
  if (drawPolyline)   { drawPolyline.setMap(null);   drawPolyline = null; }
  if (clickListener)  { google.maps.event.removeListener(clickListener); clickListener = null; }
  drawVertices = [];
  map.setOptions({ draggableCursor: '' });

  document.getElementById('save-polygon-btn').disabled = true;
  document.getElementById('clear-btn').style.display = 'none';
  document.getElementById('draw-btn').style.display = '';
  document.getElementById('draw-btn').textContent = 'Draw Property Boundary';
  document.getElementById('finish-btn').style.display = 'none';
  document.getElementById('cancel-draw-btn').style.display = 'none';
  document.getElementById('polygon-status').innerHTML = '';
}

function computeCentroid(coords) {
  const lat = coords.reduce((s, c) => s + c[0], 0) / coords.length;
  const lon = coords.reduce((s, c) => s + c[1], 0) / coords.length;
  return [lat, lon];
}

async function savePolygon() {
  if (!pendingPolygon) return;
  const path = pendingPolygon.getPath().getArray();
  const coords = path.map(p => [p.lat(), p.lng()]);
  const [center_lat, center_lon] = computeCentroid(coords);
  const btn = document.getElementById('save-polygon-btn');
  btn.disabled = true;
  btn.textContent = 'Saving…';
  try {
    await fetchJSON('/api/map-config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ polygon: coords, center_lat, center_lon }),
    });
    if (savedPolygon) savedPolygon.setMap(null);
    pendingPolygon.setMap(null);
    pendingPolygon = null;
    drawSavedPolygon(coords);
    document.getElementById('clear-btn').style.display = '';
    document.getElementById('draw-btn').textContent = 'Redraw';
    document.getElementById('polygon-status').innerHTML = '<span class="saved-badge">Polygon saved</span>';
  } catch(e) {
    // error already shown via fetchJSON
  } finally {
    btn.disabled = false;
    btn.textContent = 'Save Polygon';
  }
}

async function saveApiKey() {
  const key = document.getElementById('api-key-input').value.trim();
  if (!key) return;
  try {
    await fetchJSON('/api/map-config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ api_key: key }),
    });
    await init();
  } catch(e) {
    // error already shown via fetchJSON
  }
}

init();
</script>
</body>
</html>"""


@app.get("/map-settings")
def map_settings_page():
    return Response(_MAP_SETTINGS_PAGE, mimetype="text/html")


# ── Gas prices ──────────────────────────────────────────────────────────────

def _gas_fuel_arg() -> str:
    from smart_home import gas as _gas
    fuel = request.args.get('fuel', 'REGULAR_UNLEADED')
    return fuel if fuel in _gas.FUEL_TYPES else 'REGULAR_UNLEADED'


def _gas_in_area(area: dict | None, lat: float, lon: float) -> bool:
    from smart_home import gas as _gas
    return area is not None and _gas.haversine_m(area['lat'], area['lon'], lat, lon) <= area['radius_m']


@app.get("/api/gas/config")
def api_gas_config():
    from smart_home import gas as _gas
    with _conn() as conn:
        home = conn.execute(
            "SELECT center_lat, center_lon FROM property_polygon ORDER BY id DESC LIMIT 1"
        ).fetchone()
        runs = conn.execute(
            "SELECT ts, fetch_date, ok, n_requests, n_stations, n_prices, error "
            "FROM gas_fetch_runs ORDER BY id DESC LIMIT 1"
        ).fetchall()
        last_ok = conn.execute(
            "SELECT ts, n_stations, n_prices FROM gas_fetch_runs WHERE ok=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return jsonify({
            'api_key': _gas.get_api_key(conn),
            'has_server_key': _gas.get_server_api_key(conn) is not None,
            'area': _gas.get_area(conn),
            'home': {'lat': home['center_lat'], 'lon': home['center_lon']} if home and home['center_lat'] is not None else None,
            'fuel_types': list(_gas.FUEL_TYPES),
            'running': _gas.is_fetch_running(),
            'budget': _gas.budget_status(conn),
            'last_run': dict(runs[0]) if runs else None,
            'last_success': dict(last_ok) if last_ok else None,
        })


@app.post("/api/gas/area")
def api_gas_area_save():
    from smart_home import gas as _gas
    data = request.get_json(silent=True) or {}
    try:
        lat, lon, radius_m = float(data['lat']), float(data['lon']), float(data['radius_m'])
    except (KeyError, TypeError, ValueError):
        return jsonify({'error': 'lat, lon and radius_m are required numbers'}), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify({'error': 'lat/lon out of range'}), 400
    if not (200 <= radius_m <= 80_000):
        return jsonify({'error': 'radius must be between 200 m and 80 km'}), 400
    with _conn() as conn:
        area = _gas.set_area(conn, lat, lon, radius_m)
    return jsonify({'ok': True, 'area': area})


@app.post("/api/gas/server-key")
def api_gas_server_key_save():
    from smart_home import gas as _gas
    data = request.get_json(silent=True) or {}
    key = (data.get('api_key') or '').strip()
    if not key:
        return jsonify({'error': 'api_key is required'}), 400
    with _conn() as conn:
        _gas.set_server_api_key(conn, key)
    return jsonify({'ok': True})


@app.post("/api/gas/fetch")
def api_gas_fetch():
    import threading
    from smart_home import gas as _gas
    if _gas.is_fetch_running():
        return jsonify({'error': 'A gas price fetch is already running'}), 409
    db_path = _db_path

    def _bg():
        try:
            _gas.run_fetch(db_path)
        except Exception as e:
            # Also recorded in gas_fetch_runs and shown on the page via /api/gas/config
            print(f"Gas price fetch failed: {e}", flush=True)

    threading.Thread(target=_bg, daemon=True).start()
    return jsonify({'ok': True, 'started': True}), 202


@app.get("/api/gas/stations")
def api_gas_stations():
    """Latest price per station inside the gas area, with the previous fetch's price."""
    from smart_home import gas as _gas
    fuel = _gas_fuel_arg()
    with _conn() as conn:
        area = _gas.get_area(conn)
        rows = conn.execute("""
            WITH latest AS (
                SELECT place_id, MAX(fetch_date) AS d FROM gas_prices
                WHERE fuel_type = ? GROUP BY place_id
            )
            SELECT s.place_id, s.name, s.address, s.city, s.lat, s.lon, s.last_seen,
                   p.price, p.price_updated, p.fetch_date,
                   (SELECT p2.price FROM gas_prices p2
                     WHERE p2.place_id = s.place_id AND p2.fuel_type = ? AND p2.fetch_date < p.fetch_date
                     ORDER BY p2.fetch_date DESC LIMIT 1) AS prev_price
            FROM latest
            JOIN gas_prices p ON p.place_id = latest.place_id AND p.fuel_type = ? AND p.fetch_date = latest.d
            JOIN gas_stations s ON s.place_id = latest.place_id
            WHERE latest.d >= date('now', 'localtime', '-7 days')
            ORDER BY p.price
        """, (fuel, fuel, fuel)).fetchall()
    out = []
    for r in rows:
        if not _gas_in_area(area, r['lat'], r['lon']):
            continue
        d = dict(r)
        d['distance_m'] = round(_gas.haversine_m(area['lat'], area['lon'], r['lat'], r['lon']))
        out.append(d)
    return jsonify({'fuel': fuel, 'stations': out})


@app.get("/api/gas/station/<place_id>/history")
def api_gas_station_history(place_id):
    with _conn() as conn:
        st = conn.execute("SELECT * FROM gas_stations WHERE place_id=?", (place_id,)).fetchone()
        if not st:
            return jsonify({'error': 'Unknown station'}), 404
        rows = conn.execute(
            "SELECT fetch_date, fuel_type, price, price_updated FROM gas_prices "
            "WHERE place_id=? ORDER BY fetch_date", (place_id,)
        ).fetchall()
    history: dict[str, list] = {}
    for r in rows:
        history.setdefault(r['fuel_type'], []).append(
            {'date': r['fetch_date'], 'price': r['price'], 'price_updated': r['price_updated']})
    return jsonify({'station': dict(st), 'history': history})


def _gas_area_daily(conn, fuel: str, days: int) -> list[dict]:
    """Per-day min / average / max price across stations currently inside the gas area."""
    from smart_home import gas as _gas
    area = _gas.get_area(conn)
    rows = conn.execute("""
        SELECT p.fetch_date, p.price, s.name, s.lat, s.lon FROM gas_prices p
        JOIN gas_stations s ON s.place_id = p.place_id
        WHERE p.fuel_type = ? AND p.fetch_date >= date('now', 'localtime', ?)
        ORDER BY p.fetch_date
    """, (fuel, f'-{days} days')).fetchall()
    by_day: dict[str, list] = {}
    for r in rows:
        if _gas_in_area(area, r['lat'], r['lon']):
            by_day.setdefault(r['fetch_date'], []).append((r['price'], r['name']))
    out = []
    for d, v in by_day.items():
        prices = [p for p, _ in v]
        cheapest = min(v)
        out.append({'date': d, 'min': min(prices), 'avg': round(sum(prices) / len(prices), 3),
                    'max': max(prices), 'n': len(prices), 'cheapest_name': cheapest[1]})
    return out


@app.get("/api/gas/area-history")
def api_gas_area_history():
    fuel = _gas_fuel_arg()
    days = min(max(request.args.get('days', 365, type=int), 1), 3650)
    with _conn() as conn:
        daily = _gas_area_daily(conn, fuel, days)
    return jsonify({'fuel': fuel, 'days': [{k: d[k] for k in ('date', 'min', 'avg', 'max', 'n')} for d in daily]})


@app.get("/api/gas/summary")
def api_gas_summary():
    """Latest area-average price vs. the 30-day rolling average of daily area averages.

    Used by the dashboard card and the iOS widget.
    """
    from smart_home import gas as _gas
    fuel = _gas_fuel_arg()
    with _conn() as conn:
        area = _gas.get_area(conn)
        last_run = conn.execute(
            "SELECT ts, ok, error FROM gas_fetch_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        daily = _gas_area_daily(conn, fuel, 40)
    if not area:
        return jsonify({'error': 'No gas area drawn yet'}), 404
    if not daily:
        return jsonify({'error': 'No gas prices fetched yet'}), 404
    latest = daily[-1]
    cutoff = (datetime.date.fromisoformat(latest['date']) - datetime.timedelta(days=29)).isoformat()
    window = [d['avg'] for d in daily if d['date'] >= cutoff]
    avg_30d = round(sum(window) / len(window), 3)
    diff = round(latest['avg'] - avg_30d, 3)
    return jsonify({
        'fuel': fuel,
        'fuel_label': {'REGULAR_UNLEADED': 'Regular', 'MIDGRADE': 'Midgrade',
                       'PREMIUM': 'Premium', 'DIESEL': 'Diesel'}[fuel],
        'date': latest['date'],
        'current_avg': latest['avg'],
        'current_min': latest['min'],
        'cheapest_name': latest['cheapest_name'],
        'n_stations': latest['n'],
        'avg_30d': avg_30d,
        'avg_30d_days': len(window),
        'diff': diff,
        'trend': 'cheaper' if diff <= -0.005 else 'pricier' if diff >= 0.005 else 'same',
        'last_run_error': last_run['error'] if last_run and last_run['error'] else None,
    })


_GPU_VENDORS = {'0x1002': 'AMD', '0x10de': 'NVIDIA', '0x8086': 'Intel'}


def _gpu_model_name(dev: str) -> str:
    """Marketing name from pci.ids, e.g. 'AMD RX 5700 XT RAW II'.

    Prefers the board (subsystem) name since the chip name covers several cards
    ('Navi 10 [Radeon RX 5600 OEM/5600 XT / 5700/5700 XT]').
    """
    def _id(name):
        with open(f'{dev}/{name}') as f:
            return f.read().strip()

    vendor, device = _id('vendor'), _id('device')
    sub = f"{_id('subsystem_vendor')[2:]} {_id('subsystem_device')[2:]}"
    prefix = _GPU_VENDORS.get(vendor, vendor)
    chip = sub_name = None
    for path in ('/usr/share/hwdata/pci.ids', '/usr/share/misc/pci.ids'):
        try:
            f = open(path, encoding='utf-8', errors='replace')
        except FileNotFoundError:
            continue
        with f:
            in_vendor = in_device = False
            for line in f:
                if not line.strip() or line.startswith('#'):
                    continue
                if not line.startswith('\t'):
                    if in_vendor:
                        break
                    in_vendor = line.startswith(vendor[2:] + ' ')
                elif in_vendor and not line.startswith('\t\t'):
                    if in_device:
                        break
                    in_device = line[1:].startswith(device[2:] + ' ')
                    if in_device:
                        chip = line[1:].split(' ', 1)[1].strip()
                elif in_device and line[2:].startswith(sub + ' '):
                    sub_name = line[2:].split('  ', 1)[1].strip()
                    break
        break
    if sub_name:
        return f'{prefix} {sub_name}'
    if chip:
        # 'Navi 10 [Radeon RX 5700]' -> 'AMD Radeon RX 5700'
        return f"{prefix} {chip.split('[', 1)[1].rstrip(']') if '[' in chip else chip}"
    return f'{prefix} GPU {device}'


@app.get("/api/gpu")
def api_gpu():
    """Live GPU temperatures, fan, power and load read from the amdgpu hwmon sysfs interface.

    A runtime-suspended GPU is reported as idle: amdgpu answers every hwmon read with
    EBUSY while powered down rather than waking the card.
    """
    import glob
    import os

    def _read(path, scale=1):
        try:
            with open(path) as f:
                return int(f.read().strip()) / scale
        except FileNotFoundError:
            return None

    def _pm_status(dev):
        try:
            with open(f'{dev}/power/runtime_status') as f:
                return f.read().strip()
        except FileNotFoundError:
            return None

    gpus = []
    for card in sorted(glob.glob('/sys/class/drm/card[0-9]*/device')):
        if '-' in os.path.basename(os.path.dirname(card)):
            continue  # connector entries like card1-DP-1 point at the same device
        hwmons = glob.glob(f'{card}/hwmon/hwmon*')
        if not hwmons:
            continue
        hw = hwmons[0]
        info = {'card': os.path.basename(os.path.dirname(card)), 'name': _gpu_model_name(card)}
        if _pm_status(card) in ('suspended', 'suspending'):
            gpus.append({**info, 'suspended': True})
            continue
        try:
            temps = []
            for inp in sorted(glob.glob(f'{hw}/temp*_input')):
                base = inp[:-len('_input')]
                label_path = f'{base}_label'
                label = open(label_path).read().strip() if os.path.exists(label_path) else os.path.basename(base)
                temps.append({'label': label, 'c': _read(inp, 1000), 'crit_c': _read(f'{base}_crit', 1000)})
            power = _read(f'{hw}/power1_average', 1e6)
            if power is None:
                power = _read(f'{hw}/power1_input', 1e6)
            gpus.append({
                **info,
                'suspended': False,
                'temps': temps,
                'fan_rpm': _read(f'{hw}/fan1_input'),
                'fan_max_rpm': _read(f'{hw}/fan1_max'),
                'power_w': power,
                'power_cap_w': _read(f'{hw}/power1_cap', 1e6),
                'busy_pct': _read(f'{card}/gpu_busy_percent'),
            })
        except OSError as e:
            pm = _pm_status(card)
            if pm in ('suspended', 'suspending'):
                gpus.append({**info, 'suspended': True})  # powered down mid-read
                continue
            return jsonify({'error': f"{info['name']} sensors unreadable: {e.strerror} (runtime PM: {pm or 'unknown'})"}), 503
    if not gpus:
        return jsonify({'error': 'No GPU with hwmon sensors found'}), 404
    return jsonify({'gpus': gpus})


# Drives on this server shown in the dashboard Storage widget, as (label, mount point).
_LOCAL_DRIVES = [("tank2 SSD", "/"), ("tank2 RAID", "/mnt/md0")]
# Drives on other machines, read over SSH as (label, ssh destination, df target).
# /System/Volumes/Data's Available is the free space of the whole APFS container, so
# used = total - free covers the system volume, snapshots and the rest.
_REMOTE_DRIVES = [
    ("Mac mini", "chrispriest@macmini.lan", "/System/Volumes/Data"),
    ("Framework laptop", "chris@framework-laptop.lan", "/"),
]
_REMOTE_DISK_CACHE_S = 60
_remote_disk_cache: dict[str, tuple[float, dict]] = {}
# Last successful reading per remote machine, kept on disk so a laptop that's asleep or
# away still shows its most recent numbers (with their age) across server restarts.
_REMOTE_DISK_LAST_GOOD = "~/.local/share/smart-home/remote_disks.json"
_remote_disk_lock = threading.Lock()


def _load_remote_last_good() -> dict:
    import json
    import os
    try:
        with open(os.path.expanduser(_REMOTE_DISK_LAST_GOOD)) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _save_remote_last_good(dest: str, reading: dict) -> None:
    import json
    import os
    path = os.path.expanduser(_REMOTE_DISK_LAST_GOOD)
    with _remote_disk_lock:
        data = _load_remote_last_good()
        data[dest] = reading
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            json.dump(data, f)
        os.replace(path + ".tmp", path)


def _remote_disk(label: str, dest: str, path: str) -> dict:
    import subprocess
    import time
    cached = _remote_disk_cache.get(dest)
    if cached and time.monotonic() - cached[0] < _REMOTE_DISK_CACHE_S:
        return cached[1]
    try:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", dest, "df", "-k", path],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else f"ssh exited {p.returncode}")
        if not p.stdout.strip():
            raise RuntimeError("df printed nothing")
        fields = p.stdout.strip().splitlines()[-1].split()
        total, free = int(fields[1]) * 1024, int(fields[3]) * 1024
        result = {"label": label, "mount": dest, "total": total, "used": total - free, "free": free,
                  "as_of": time.time()}
        _save_remote_last_good(dest, result)
    except (subprocess.TimeoutExpired, RuntimeError, IndexError, ValueError) as e:
        last = _load_remote_last_good().get(dest)
        if last:
            # Unreachable (asleep, off the network): show the last reading, marked stale
            result = {**last, "label": label, "stale": True, "stale_reason": str(e)}
        else:
            result = {"label": label, "mount": dest, "error": f"Can't read over SSH: {e}"}
    _remote_disk_cache[dest] = (time.monotonic(), result)
    return result


@app.get("/api/disks")
def api_disks():
    """Used/free space for this server's drives and for other machines' drives read over SSH."""
    import os
    import shutil

    from concurrent.futures import ThreadPoolExecutor

    # In parallel, so one sleeping machine's SSH timeout doesn't also delay the others
    with ThreadPoolExecutor(max_workers=len(_REMOTE_DRIVES)) as pool:
        drives = list(pool.map(lambda d: _remote_disk(*d), _REMOTE_DRIVES))
    for label, mount in _LOCAL_DRIVES:
        # An unmounted array leaves an empty directory on the root drive, which would
        # otherwise silently report the root drive's numbers.
        if mount != "/" and not os.path.ismount(mount):
            drives.append({"label": label, "mount": mount, "error": f"{mount} is not mounted"})
            continue
        try:
            u = shutil.disk_usage(mount)
        except OSError as e:
            drives.append({"label": label, "mount": mount, "error": f"{mount}: {e.strerror}"})
            continue
        drives.append({"label": label, "mount": mount, "total": u.total, "used": u.used, "free": u.free})
    return jsonify({"drives": drives})


@app.get("/api/backup-status")
def api_backup_status():
    """The nightly backup's last outcome and the backups on /mnt/md0 (smart_home/backup.py)."""
    from smart_home import backup as _backup
    try:
        return jsonify(_backup.summary())
    except OSError as e:
        return jsonify({"error": f"Can't read backups: {e}"}), 500


_GAS_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Gas Prices — Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; max-width: 1100px; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1rem; color: #1a2535; letter-spacing: -.02em; }
    h1 a { font-size: .85rem; font-weight: 500; color: #2e7dd4; text-decoration: none; }
    .card { background: #fff; border-radius: 12px; padding: 1.25rem 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.5rem; }
    .section-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .75rem; }
    #map { height: 560px; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1rem; display: none; }
    #map-placeholder { height: 560px; border-radius: 12px; background: #e8eef4; display: flex; align-items: center; justify-content: center; color: #7a90a8; font-size: .95rem; margin-bottom: 1rem; text-align: center; padding: 1.5rem; }
    #map-placeholder a { color: #2e7dd4; }
    .toolbar { display: flex; gap: .6rem; margin-bottom: 1rem; flex-wrap: wrap; align-items: center; }
    .btn { padding: .5rem 1.1rem; border-radius: 8px; font-size: .88rem; font-weight: 600; border: none; cursor: pointer; transition: background .15s; }
    .btn-primary { background: #2e7dd4; color: #fff; }
    .btn-primary:hover:not(:disabled) { background: #2568b8; }
    .btn-primary:disabled, .btn-secondary:disabled { opacity: .5; cursor: default; }
    .btn-secondary { background: #fff; color: #1a2535; border: 1px solid #dde4ec; }
    .btn-secondary:hover:not(:disabled) { background: #e4eaf2; }
    select { padding: .45rem .7rem; border-radius: 8px; border: 1px solid #dde4ec; font-size: .88rem; background: #fff; color: #1a2535; }
    .status { font-size: .85rem; color: #7a90a8; }
    .status.err { color: #c0392b; font-weight: 600; }
    .hint { font-size: .85rem; color: #7a3800; background: #fff3e0; border: 1px solid #f0a855; border-radius: 8px; padding: .45rem .9rem; display: none; }
    .stats { display: flex; gap: 2rem; flex-wrap: wrap; margin-bottom: 1rem; }
    .stat .v { font-size: 1.6rem; font-weight: 700; }
    .stat .l { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; }
    table { width: 100%; border-collapse: collapse; font-size: .9rem; }
    th { text-align: left; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; padding: .4rem .6rem; border-bottom: 1px solid #edf0f4; }
    td { padding: .5rem .6rem; border-bottom: 1px solid #f2f4f7; }
    tr.st-row { cursor: pointer; }
    tr.st-row:hover td { background: #f6f9fc; }
    tr.st-row.sel td { background: #eaf3fd; }
    .price { font-weight: 700; font-variant-numeric: tabular-nums; }
    .up { color: #c0392b; } .down { color: #2a9d6e; } .muted { color: #aabbc8; }
    .pin { padding: 2px 6px; border-radius: 6px; font: 700 12px system-ui, sans-serif; color: #fff; box-shadow: 0 1px 3px rgba(0,0,0,.35); border: 1px solid rgba(255,255,255,.7); white-space: nowrap; }
    .pin.sel { outline: 3px solid #1a2535; }
    .home-pin { font-size: 22px; filter: drop-shadow(0 1px 2px rgba(0,0,0,.4)); }
    #_net_err { display: none; position: fixed; top: 1rem; left: 50%; transform: translateX(-50%); background: #fde8e8; color: #c0392b; border-radius: 8px; padding: .6rem 1.2rem; font-size: .85rem; font-weight: 500; z-index: 9999; box-shadow: 0 2px 8px rgba(0,0,0,.15); max-width: 90vw; }
    .chart-wrap { position: relative; height: 260px; }
    .empty { color: #7a90a8; font-style: italic; font-size: .9rem; }
  </style>
</head>
<body>
  <div id="_net_err"></div>
  <h1>Gas Prices &nbsp;<a href="/map" style="color:#7a90a8">Map</a>&nbsp;<a href="#" style="color:#7a90a8" onclick="toggleKeyCard(); return false">Server Key &#9881;</a></h1>

  <div class="card" id="key-card" style="display:none">
    <div class="section-title">Places API Server Key</div>
    <div class="status" style="margin-bottom:.75rem">Daily price fetches run on the server, which sends no HTTP referrer, so a website-restricted Maps key is rejected.
      Create a separate key in Google Cloud Console restricted to <b>Places API (New)</b> (and optionally to this server's public IP), and paste it here.
      <span id="key-state"></span></div>
    <div style="display:flex;gap:.6rem;flex-wrap:wrap">
      <input type="password" id="server-key" placeholder="AIza…" autocomplete="off" spellcheck="false"
        style="flex:1;min-width:260px;padding:.5rem .85rem;border-radius:8px;border:1px solid #dde4ec;font-family:monospace;font-size:.88rem">
      <button class="btn btn-primary" onclick="saveServerKey()">Save Key</button>
    </div>
  </div>

  <div class="toolbar">
    <select id="fuel" onchange="onFuelChange()"></select>
    <button class="btn btn-secondary" id="draw-btn" onclick="startDraw()" disabled>Draw Gas Area</button>
    <button class="btn btn-secondary" id="edit-btn" onclick="startEdit()" style="display:none">Edit Area</button>
    <button class="btn btn-primary" id="save-btn" onclick="saveArea()" style="display:none">Save Area</button>
    <button class="btn btn-secondary" id="cancel-btn" onclick="cancelEdit()" style="display:none">Cancel</button>
    <button class="btn btn-secondary" id="fetch-btn" onclick="fetchNow()" disabled>Fetch Prices Now</button>
    <span class="hint" id="hint"></span>
    <span class="status" id="status"></span>
  </div>

  <div id="map-placeholder">Loading map…</div>
  <div id="map"></div>

  <div class="card">
    <div class="section-title">Area Prices</div>
    <div class="stats" id="stats"></div>
    <div class="chart-wrap"><canvas id="area-chart"></canvas></div>
    <div class="empty" id="area-empty" style="display:none">No price history yet — prices are fetched once a day.</div>
  </div>

  <div class="card" id="station-card" style="display:none">
    <div class="section-title" id="station-title"></div>
    <div class="status" id="station-addr" style="margin-bottom:.75rem"></div>
    <div class="chart-wrap"><canvas id="station-chart"></canvas></div>
  </div>

  <div class="card">
    <div class="section-title">Stations in Area</div>
    <div id="stations"><div class="empty">Loading…</div></div>
  </div>

<script>
const FUEL_LABELS = { REGULAR_UNLEADED: 'Regular', MIDGRADE: 'Midgrade', PREMIUM: 'Premium', DIESEL: 'Diesel' };
const FUEL_COLORS = { REGULAR_UNLEADED: '#2e7dd4', MIDGRADE: '#8e5bd4', PREMIUM: '#d4802e', DIESEL: '#2a9d6e' };
const MI = 1609.344;

let config = null, map = null, areaCircle = null, homeMarker = null;
let stations = [], markers = {}, selectedId = null;
let mode = null;            // null | 'draw-center' | 'draw-radius' | 'edit'
let drawListeners = [], previousArea = null;
let areaChart = null, stationChart = null, pollTimer = null;

function showNetworkError(msg) {
  const el = document.getElementById('_net_err');
  el.textContent = msg;
  el.style.display = 'block';
}
function clearNetworkError() {
  document.getElementById('_net_err').style.display = 'none';
}
async function fetchJSON(url, opts) {
  let r;
  try {
    r = await fetch(url, opts);
  } catch (e) {
    showNetworkError('Network error: ' + e.message);
    throw e;
  }
  let data = null;
  try { data = await r.json(); } catch (e) { /* non-JSON body handled below */ }
  if (!r.ok) {
    const msg = (data && data.error) ? data.error : `HTTP ${r.status} ${r.statusText}`;
    showNetworkError(msg);
    throw new Error(msg);
  }
  clearNetworkError();
  return data;
}

function fuel() { return document.getElementById('fuel').value; }
function fmtPrice(p) { return p == null ? '—' : '$' + p.toFixed(2); }
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function ago(iso) {
  if (!iso) return '—';
  const h = (Date.now() - new Date(iso).getTime()) / 3.6e6;
  if (h < 1) return 'just now';
  if (h < 48) return Math.round(h) + 'h ago';
  return Math.round(h / 24) + 'd ago';
}
function priceColor(p, lo, hi) {
  // green (cheap) -> amber -> red (expensive)
  const t = hi > lo ? (p - lo) / (hi - lo) : 0;
  const hue = 130 - 130 * t;
  return `hsl(${hue}, 65%, 40%)`;
}

// ── Status / config ────────────────────────────────────────────────────────

function renderStatus() {
  const el = document.getElementById('status');
  const lr = config.last_run;
  el.className = 'status';
  if (config.running) {
    el.textContent = 'Fetching prices…';
  } else if (!config.area) {
    el.textContent = 'Draw your gas area to start tracking prices.';
  } else if (lr && !lr.ok) {
    el.className = 'status err';
    el.textContent = `Last fetch failed (${lr.ts}): ${lr.error}`;
  } else if (lr && lr.error) {
    el.className = 'status err';
    el.textContent = `Fetched ${lr.ts} · ${lr.n_stations} stations — ${lr.error}`;
  } else if (config.last_success) {
    const s = config.last_success;
    el.textContent = `Last fetched ${s.ts} · ${s.n_stations} stations`;
  } else {
    el.textContent = 'No prices fetched yet.';
  }
  const b = config.budget;
  el.textContent += ` · ${b.month_used} / ${b.month_cap} API requests this month (est. $${b.est_cost_usd.toFixed(2)}, cap $${b.cost_cap_usd.toFixed(0)})`;
  document.getElementById('fetch-btn').disabled = !config.area || config.running || !!mode || b.run_allowance <= 0;
  document.getElementById('fetch-btn').title = b.run_allowance <= 0 ? "No API requests left in today's allowance" : '';
}

async function refreshConfig() {
  config = await fetchJSON('/api/gas/config');
  renderStatus();
  return config;
}

// ── Map ────────────────────────────────────────────────────────────────────

function loadMapsAPI(apiKey) {
  return new Promise((resolve, reject) => {
    if (window.google && window.google.maps) { resolve(); return; }
    window._mapsLoaded = resolve;
    const s = document.createElement('script');
    s.src = 'https://maps.googleapis.com/maps/api/js?key=' + encodeURIComponent(apiKey) + '&libraries=geometry,marker&loading=async&callback=_mapsLoaded';
    s.async = true;
    s.onerror = () => reject(new Error('Script load error — check your API key'));
    document.head.appendChild(s);
  });
}

function areaCenter() {
  if (config.area) return { lat: config.area.lat, lng: config.area.lon };
  if (config.home) return { lat: config.home.lat, lng: config.home.lon };
  return { lat: 37.0902, lng: -95.7129 };
}

function initMap() {
  map = new google.maps.Map(document.getElementById('map'), {
    center: areaCenter(),
    zoom: config.area || config.home ? 11 : 4,
    clickableIcons: false,
    mapId: 'DEMO_MAP_ID',
    streetViewControl: false,
  });
  if (config.home) {
    const el = document.createElement('div');
    el.className = 'home-pin';
    el.textContent = '🏠';
    homeMarker = new google.maps.marker.AdvancedMarkerElement({
      map, position: { lat: config.home.lat, lng: config.home.lon }, content: el, title: 'Home', zIndex: 1000,
    });
  }
  if (config.area) {
    drawAreaCircle(config.area);
    map.fitBounds(areaCircle.getBounds());
  }
}

function drawAreaCircle(area) {
  if (areaCircle) areaCircle.setMap(null);
  areaCircle = new google.maps.Circle({
    map,
    center: { lat: area.lat, lng: area.lon },
    radius: area.radius_m,
    strokeColor: '#2e7dd4', strokeWeight: 2, strokeOpacity: .9,
    fillColor: '#2e7dd4', fillOpacity: .06,
    clickable: false,
  });
  areaCircle.addListener('radius_changed', updateHint);
}

function renderMarkers() {
  Object.values(markers).forEach(m => m.map = null);
  markers = {};
  if (!map || !stations.length) return;
  const prices = stations.map(s => s.price);
  const lo = Math.min(...prices), hi = Math.max(...prices);
  stations.forEach((s, i) => {
    const el = document.createElement('div');
    el.className = 'pin' + (s.place_id === selectedId ? ' sel' : '');
    el.style.background = priceColor(s.price, lo, hi);
    el.textContent = s.price.toFixed(2);
    const m = new google.maps.marker.AdvancedMarkerElement({
      map, position: { lat: s.lat, lng: s.lon }, content: el,
      title: `${s.name} — ${fmtPrice(s.price)}`,
      zIndex: stations.length - i,   // cheapest on top
    });
    m.addListener('click', () => selectStation(s.place_id, false));
    markers[s.place_id] = m;
  });
}

// ── Drawing the gas area ───────────────────────────────────────────────────

function setMode(m) {
  mode = m;
  const editing = !!m;
  document.getElementById('draw-btn').style.display = editing ? 'none' : '';
  document.getElementById('edit-btn').style.display = !editing && config.area ? '' : 'none';
  document.getElementById('save-btn').style.display = m === 'edit' ? '' : 'none';
  document.getElementById('cancel-btn').style.display = editing ? '' : 'none';
  document.getElementById('draw-btn').textContent = config.area ? 'Redraw Area' : 'Draw Gas Area';
  map.setOptions({ draggableCursor: (m === 'draw-center' || m === 'draw-radius') ? 'crosshair' : null });
  Object.values(markers).forEach(mk => mk.map = editing ? null : map);
  renderStatus();
  updateHint();
}

function updateHint() {
  const el = document.getElementById('hint');
  let txt = '';
  if (mode === 'draw-center') txt = 'Click the center of your gas area.';
  else if (mode === 'draw-radius') txt = `Move to size the circle, click to finish · ${(areaCircle.getRadius() / MI).toFixed(1)} mi`;
  else if (mode === 'edit') txt = `Drag the center or edge to adjust · radius ${(areaCircle.getRadius() / MI).toFixed(1)} mi`;
  el.textContent = txt;
  el.style.display = txt ? 'inline-block' : 'none';
}

function clearDrawListeners() {
  drawListeners.forEach(l => google.maps.event.removeListener(l));
  drawListeners = [];
}

function startDraw() {
  previousArea = config.area;
  if (areaCircle) { areaCircle.setMap(null); areaCircle = null; }
  setMode('draw-center');
  drawListeners.push(map.addListener('click', e => {
    if (mode === 'draw-center') {
      drawAreaCircle({ lat: e.latLng.lat(), lon: e.latLng.lng(), radius_m: 100 });
      setMode('draw-radius');
    } else if (mode === 'draw-radius') {
      clearDrawListeners();
      areaCircle.setOptions({ editable: true, draggable: true, clickable: true });
      setMode('edit');
    }
  }));
  drawListeners.push(map.addListener('mousemove', e => {
    if (mode !== 'draw-radius') return;
    areaCircle.setRadius(Math.max(200, google.maps.geometry.spherical.computeDistanceBetween(areaCircle.getCenter(), e.latLng)));
  }));
}

function startEdit() {
  previousArea = config.area;
  areaCircle.setOptions({ editable: true, draggable: true, clickable: true });
  setMode('edit');
}

function cancelEdit() {
  clearDrawListeners();
  if (areaCircle) { areaCircle.setMap(null); areaCircle = null; }
  if (previousArea) drawAreaCircle(previousArea);
  setMode(null);
}

async function saveArea() {
  const c = areaCircle.getCenter();
  const body = { lat: c.lat(), lon: c.lng(), radius_m: Math.round(areaCircle.getRadius()) };
  const btn = document.getElementById('save-btn');
  btn.disabled = true;
  try {
    const res = await fetchJSON('/api/gas/area', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    config.area = res.area;
    areaCircle.setOptions({ editable: false, draggable: false, clickable: false });
    setMode(null);
    await Promise.all([refreshConfig(), loadData()]);
    if (!config.last_success) {
      document.getElementById('status').textContent = 'Area saved. Click "Fetch Prices Now" to get today\'s prices.';
    }
  } catch (e) {
    // error banner already shown; stay in edit mode so the user can retry
  } finally {
    btn.disabled = false;
  }
}

// ── Server key ─────────────────────────────────────────────────────────────

function toggleKeyCard(show) {
  const el = document.getElementById('key-card');
  el.style.display = (show ?? el.style.display === 'none') ? '' : 'none';
  document.getElementById('key-state').textContent = config.has_server_key ? 'A server key is saved; saving replaces it.' : 'No server key saved yet.';
}

async function saveServerKey() {
  const input = document.getElementById('server-key');
  const key = input.value.trim();
  if (!key) { showNetworkError('Enter a key first'); return; }
  try {
    await fetchJSON('/api/gas/server-key', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ api_key: key }),
    });
  } catch (e) { return; }
  input.value = '';
  await refreshConfig();
  toggleKeyCard(false);
  document.getElementById('status').textContent = 'Server key saved. Click "Fetch Prices Now" to try it.';
}

// ── Fetch now ──────────────────────────────────────────────────────────────

async function fetchNow() {
  try {
    await fetchJSON('/api/gas/fetch', { method: 'POST' });
  } catch (e) { return; }
  config.running = true;
  renderStatus();
  pollUntilDone();
}

function pollUntilDone() {
  clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    try { await refreshConfig(); } catch (e) { return; }
    if (!config.running) {
      clearInterval(pollTimer);
      if (config.last_run && !config.last_run.ok) showNetworkError('Gas price fetch failed: ' + config.last_run.error);
      loadData();
    }
  }, 2000);
}

// ── Data ───────────────────────────────────────────────────────────────────

function onFuelChange() {
  loadData();
  if (selectedId) selectStation(selectedId, false);
}

async function loadData() {
  await Promise.all([loadStations(), loadAreaHistory()]);
}

async function loadStations() {
  let data;
  try { data = await fetchJSON('/api/gas/stations?fuel=' + fuel()); }
  catch (e) {
    document.getElementById('stations').innerHTML = `<div class="status err">Failed to load stations: ${esc(e.message)}</div>`;
    return;
  }
  stations = data.stations;
  if (!mode) renderMarkers();
  renderTable();
  renderStats();
}

function renderStats() {
  const el = document.getElementById('stats');
  if (!stations.length) { el.innerHTML = ''; return; }
  const prices = stations.map(s => s.price);
  const avg = prices.reduce((a, b) => a + b, 0) / prices.length;
  const cheapest = stations[0];
  el.innerHTML = `
    <div class="stat"><div class="v down">${fmtPrice(cheapest.price)}</div><div class="l">Cheapest · ${esc(cheapest.name)}</div></div>
    <div class="stat"><div class="v">${fmtPrice(avg)}</div><div class="l">Average</div></div>
    <div class="stat"><div class="v up">${fmtPrice(Math.max(...prices))}</div><div class="l">Highest</div></div>
    <div class="stat"><div class="v">${stations.length}</div><div class="l">Stations</div></div>`;
}

function renderTable() {
  const el = document.getElementById('stations');
  if (!config.area) { el.innerHTML = '<div class="empty">Draw a gas area on the map first.</div>'; return; }
  if (!stations.length) { el.innerHTML = `<div class="empty">No ${FUEL_LABELS[fuel()]} prices for stations in this area yet.</div>`; return; }
  const rows = stations.map(s => {
    let chg = '<span class="muted">—</span>';
    if (s.prev_price != null) {
      const d = s.price - s.prev_price;
      chg = Math.abs(d) < 0.005 ? '<span class="muted">0.00</span>'
          : `<span class="${d > 0 ? 'up' : 'down'}">${d > 0 ? '▲' : '▼'} ${Math.abs(d).toFixed(2)}</span>`;
    }
    return `<tr class="st-row${s.place_id === selectedId ? ' sel' : ''}" onclick="selectStation('${esc(s.place_id)}', true)">
      <td>${esc(s.name)}</td><td>${esc(s.city || '')}</td>
      <td class="price">${fmtPrice(s.price)}</td><td>${chg}</td>
      <td>${(s.distance_m / MI).toFixed(1)} mi</td><td class="muted">${ago(s.price_updated)}</td></tr>`;
  }).join('');
  el.innerHTML = `<table><thead><tr><th>Station</th><th>City</th><th>${FUEL_LABELS[fuel()]}</th><th>vs prev day</th><th>From center</th><th>Reported</th></tr></thead><tbody>${rows}</tbody></table>`;
}

async function loadAreaHistory() {
  let data;
  try { data = await fetchJSON('/api/gas/area-history?fuel=' + fuel()); } catch (e) { return; }
  const empty = data.days.length === 0;
  document.getElementById('area-empty').style.display = empty ? '' : 'none';
  document.querySelector('#area-chart').parentElement.style.display = empty ? 'none' : '';
  if (areaChart) areaChart.destroy();
  if (empty) return;
  const pts = k => data.days.map(d => ({ x: d.date, y: d[k] }));
  areaChart = new Chart(document.getElementById('area-chart'), {
    type: 'line',
    data: { datasets: [
      { label: 'Max', data: pts('max'), borderColor: '#e07a6a', backgroundColor: 'rgba(224,122,106,.08)', fill: '+2', pointRadius: 2, tension: .2 },
      { label: 'Average', data: pts('avg'), borderColor: '#2e7dd4', pointRadius: 2, tension: .2, borderWidth: 2.5 },
      { label: 'Min', data: pts('min'), borderColor: '#2a9d6e', pointRadius: 2, tension: .2 },
    ]},
    options: chartOptions(),
  });
}

function chartOptions() {
  return {
    responsive: true, maintainAspectRatio: false,
    interaction: { mode: 'index', intersect: false },
    scales: {
      x: { type: 'time', time: { unit: 'day', tooltipFormat: 'MMM d, yyyy' }, grid: { display: false } },
      y: { ticks: { callback: v => '$' + v.toFixed(2) } },
    },
    plugins: { tooltip: { callbacks: { label: c => `${c.dataset.label}: $${c.parsed.y.toFixed(3)}` } } },
  };
}

async function selectStation(placeId, pan) {
  selectedId = placeId;
  const s = stations.find(x => x.place_id === placeId);
  if (pan && s && map) map.panTo({ lat: s.lat, lng: s.lon });
  renderTable();
  Object.entries(markers).forEach(([id, m]) => m.content.classList.toggle('sel', id === placeId));
  let data;
  try { data = await fetchJSON('/api/gas/station/' + encodeURIComponent(placeId) + '/history'); } catch (e) { return; }
  const card = document.getElementById('station-card');
  card.style.display = '';
  document.getElementById('station-title').textContent = data.station.name;
  document.getElementById('station-addr').textContent = data.station.address || '';
  if (stationChart) stationChart.destroy();
  const datasets = Object.entries(data.history).map(([ft, pts]) => ({
    label: FUEL_LABELS[ft] || ft,
    data: pts.map(p => ({ x: p.date, y: p.price })),
    borderColor: FUEL_COLORS[ft] || '#7a90a8',
    borderWidth: ft === fuel() ? 3 : 1.5,
    pointRadius: 2, stepped: true,
  }));
  stationChart = new Chart(document.getElementById('station-chart'), { type: 'line', data: { datasets }, options: chartOptions() });
}

// ── Init ───────────────────────────────────────────────────────────────────

async function init() {
  try { await refreshConfig(); } catch (e) { document.getElementById('map-placeholder').textContent = 'Failed to load gas config.'; return; }

  const sel = document.getElementById('fuel');
  config.fuel_types.forEach(ft => {
    const o = document.createElement('option');
    o.value = ft; o.textContent = FUEL_LABELS[ft] || ft;
    sel.appendChild(o);
  });

  loadData();
  if (!config.has_server_key) toggleKeyCard(true);

  if (!config.api_key) {
    document.getElementById('map-placeholder').innerHTML = 'No Google Maps API key configured. <a href="/map-settings">Go to Map Settings</a> to set one up.';
    return;
  }
  try {
    await loadMapsAPI(config.api_key);
    await Promise.all([google.maps.importLibrary('geometry'), google.maps.importLibrary('marker')]);
  } catch (e) {
    document.getElementById('map-placeholder').innerHTML = 'Failed to load Google Maps: ' + esc(e.message) + '. <a href="/map-settings">Check your API key</a>.';
    return;
  }
  document.getElementById('map-placeholder').style.display = 'none';
  document.getElementById('map').style.display = 'block';
  initMap();
  document.getElementById('draw-btn').disabled = false;
  setMode(null);
  renderMarkers();
  if (config.running) pollUntilDone();
}

init();
</script>
</body>
</html>
"""


@app.get("/gas")
def gas_page():
    return Response(_GAS_PAGE, mimetype="text/html")


@app.get("/api/softener")
def api_softener():
    """Salt additions, the learned refill interval, when salt is next due,
    salt level readings with the usage rate and inches per bag, when the next
    level check is due, and softener salt bought (from receipts)."""
    from smart_home import softener as _softener
    with _conn() as conn:
        st = _softener.status(conn)
        st['level'] = _softener.level_stats(conn, st['additions'])
        st['level_check'] = _softener.level_check_status(conn)
        st['purchases'] = _softener.purchases(conn)
    return jsonify(st)


def _softener_day(body) -> str:
    day = str(body.get('day') or datetime.date.today().isoformat())
    if datetime.date.fromisoformat(day) > datetime.date.today():
        raise ValueError('That day is in the future')
    return day


def _opt_inches(v):
    return None if v in (None, '') else float(v)


@app.post("/api/softener/additions")
def api_softener_add():
    """Record salt added: {day: 'YYYY-MM-DD', days_late: int (negative = early),
    bags, inches_before, inches_after (salt top to tube top, optional), note}."""
    from smart_home import softener as _softener
    body = request.get_json(silent=True) or {}
    try:
        day = _softener_day(body)
        days_late = int(body.get('days_late') or 0)
        bags = float(body.get('bags') or 1)
        before, after = _opt_inches(body.get('inches_before')), _opt_inches(body.get('inches_after'))
        with _conn() as conn:
            aid = _softener.add(conn, day, days_late, (body.get('note') or '').strip(),
                                bags=bags, inches_before=before, inches_after=after)
    except (TypeError, ValueError) as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'id': aid})


@app.delete("/api/softener/additions/<int:aid>")
def api_softener_delete(aid: int):
    with _conn() as conn:
        n = conn.execute("DELETE FROM softener_salt_additions WHERE id=?", (aid,)).rowcount
        conn.execute("DELETE FROM softener_reminders WHERE addition_id=?", (aid,))
        conn.execute("DELETE FROM softener_salt_levels WHERE addition_id=?", (aid,))
        conn.commit()
    if not n:
        return jsonify({'error': 'No such addition'}), 404
    return jsonify({'ok': True})


@app.post("/api/softener/levels")
def api_softener_level_add():
    """Record a salt level check: {day, inches (salt top to tube top), note}."""
    from smart_home import softener as _softener
    body = request.get_json(silent=True) or {}
    try:
        day = _softener_day(body)
        if body.get('inches') in (None, ''):
            raise ValueError('Enter the inches from the top of the salt to the top of the tube')
        with _conn() as conn:
            lid = _softener.add_level(conn, day, float(body['inches']), (body.get('note') or '').strip())
    except (TypeError, ValueError) as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'id': lid})


@app.delete("/api/softener/levels/<int:lid>")
def api_softener_level_delete(lid: int):
    with _conn() as conn:
        n = conn.execute("DELETE FROM softener_salt_levels WHERE id=?", (lid,)).rowcount
        conn.commit()
    if not n:
        return jsonify({'error': 'No such reading'}), 404
    return jsonify({'ok': True})


@app.get("/softener")
def softener_page():
    return Response(_SOFTENER_PAGE, mimetype="text/html")


_SOFTENER_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Water Softener Salt — Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; max-width: 900px; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1rem; letter-spacing: -.02em; }
    .card { background: #fff; border-radius: 12px; padding: 1.25rem 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.5rem; }
    .section-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .75rem; }
    .big { font-size: 2.2rem; font-weight: 700; line-height: 1.1; font-variant-numeric: tabular-nums; }
    .sub { font-size: .9rem; color: #4a5d72; margin-top: .4rem; }
    .muted { font-size: .8rem; color: #7a90a8; margin-top: .6rem; }
    .ok { color: #2a9d6e; } .soon { color: #d4760a; } .due { color: #c0392b; } .unknown { color: #7a90a8; }
    form { display: flex; flex-wrap: wrap; gap: .75rem 1rem; align-items: flex-end; }
    label { display: flex; flex-direction: column; gap: .3rem; font-size: .8rem; color: #4a5d72; font-weight: 600; }
    input, select { padding: .45rem .6rem; border-radius: 8px; border: 1px solid #dde4ec; font-size: .9rem; background: #fff; color: #1a2535; font-family: inherit; }
    input[type=number] { width: 5.5rem; }
    .btn { padding: .5rem 1.1rem; border-radius: 8px; font-size: .88rem; font-weight: 600; border: none; cursor: pointer; background: #2e7dd4; color: #fff; }
    .btn:disabled { opacity: .5; cursor: default; }
    .btn-del { background: none; border: 1px solid #dde4ec; color: #7a90a8; padding: .2rem .6rem; font-size: .78rem; border-radius: 6px; cursor: pointer; }
    .btn-del.confirm { background: #c0392b; color: #fff; border-color: #c0392b; }
    table { width: 100%; border-collapse: collapse; font-size: .88rem; }
    th { text-align: left; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; padding: .4rem .5rem; border-bottom: 1px solid #e3eaf1; }
    td { padding: .5rem; border-bottom: 1px solid #f0f4f8; font-variant-numeric: tabular-nums; }
    td.num, th.num { text-align: right; }
    #error-bar { display: none; background: #fde8e8; color: #c0392b; border-radius: 8px; padding: .6rem 1rem; margin-bottom: 1rem; font-size: .85rem; font-weight: 500; }
    #form-msg { font-size: .85rem; }
  </style>
</head>
<body>
  <h1>Water Softener Salt</h1>
  <div id="error-bar"></div>

  <div class="card" id="status-card"><div class="section-title">Next refill</div><div class="big unknown">Loading&hellip;</div></div>

  <div class="card" id="level-card"><div class="section-title">Salt level</div><div class="big unknown">Loading&hellip;</div></div>

  <div class="card">
    <div class="section-title">I checked the level</div>
    <form id="level-form">
      <label>Day <input type="date" id="l-day" required></label>
      <label>Salt top to tube top <span style="display:flex;align-items:center;gap:.3rem"><input type="number" id="l-inches" min="0" max="99" step="0.25" required> in</span></label>
      <label style="flex:1;min-width:12rem">Note <input type="text" id="l-note" placeholder="optional"></label>
      <button class="btn" id="l-submit" type="submit">Save</button>
      <span id="level-msg"></span>
    </form>
    <div class="muted">Measure from the top edge of the brine well tube down to the top of the salt. The number gets bigger as salt is used. A reminder to check comes 30 days after the last reading or refill.</div>
  </div>

  <div class="card">
    <div class="section-title">I added salt</div>
    <form id="add-form">
      <label>Day <input type="date" id="f-day" required></label>
      <label>Timing
        <select id="f-timing">
          <option value="ontime">About right</option>
          <option value="late">Too late (tank was low/empty)</option>
          <option value="early">Too early (plenty left)</option>
        </select>
      </label>
      <label id="f-days-wrap" style="display:none">By how many days <input type="number" id="f-days" min="1" value="30"></label>
      <label>40 lb bags <input type="number" id="f-bags" min="0.25" step="0.25" value="1"></label>
      <label>Level before <span style="display:flex;align-items:center;gap:.3rem"><input type="number" id="f-before" min="0" max="99" step="0.25" placeholder="opt."> in</span></label>
      <label>Level after <span style="display:flex;align-items:center;gap:.3rem"><input type="number" id="f-after" min="0" max="99" step="0.25" placeholder="opt."> in</span></label>
      <label style="flex:1;min-width:12rem">Note <input type="text" id="f-note" placeholder="optional"></label>
      <button class="btn" id="f-submit" type="submit">Save</button>
      <span id="form-msg"></span>
    </form>
    <div class="muted">Levels are inches from the tube top down to the salt, measured just before and just after pouring; they show how many inches a bag adds. “Too late” corrects the learned interval: if two refills were 200 days apart but the second was a month late, the tank lasts about 170 days.</div>
  </div>

  <div class="card">
    <div class="section-title">History</div>
    <div id="history"></div>
  </div>

  <div class="card">
    <div class="section-title">Level readings</div>
    <div id="levels"></div>
  </div>

  <div class="card">
    <div class="section-title">Salt bought (from receipts)</div>
    <div id="purchases"></div>
  </div>

<script>
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtDay = d => new Date(d + 'T12:00:00').toLocaleDateString(undefined, {month: 'short', day: 'numeric', year: 'numeric'});
const todayStr = () => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`; };
function showError(msg) { const b = document.getElementById('error-bar'); b.textContent = msg; b.style.display = msg ? '' : 'none'; }

async function api(url, opts) {
  const r = await fetch(url, opts);
  let data = null;
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
  return data;
}

function renderStatus(st) {
  const el = document.getElementById('status-card');
  let big, cls, sub = '';
  if (!st.last_day) {
    big = 'No refills yet'; cls = 'unknown';
    sub = 'Record when you add salt below. After two refills it learns how long the tank lasts.';
  } else if (st.interval_days == null) {
    big = 'Learning'; cls = 'unknown';
    sub = `Last added ${fmtDay(st.last_day)} (${st.days_since} days ago). One more refill and it can estimate when the next is due.`;
  } else {
    const d = st.days_until_due;
    cls = d <= 0 ? 'due' : d <= 14 ? 'soon' : 'ok';
    big = d < 0 ? `Overdue by ${-d} day${d === -1 ? '' : 's'}` : d === 0 ? 'Due today' : `Due in ${d} day${d === 1 ? '' : 's'}`;
    sub = `${fmtDay(st.next_due)} &middot; last added ${fmtDay(st.last_day)} (${st.days_since} days ago) &middot; ` +
          `the tank lasts about <b>${st.interval_days} days</b> (from ${st.n_intervals} refill${st.n_intervals === 1 ? '' : 's'})`;
  }
  const rem = st.last_reminder ? `<div class="muted">Reminder sent ${esc(st.last_reminder)}</div>`
            : '<div class="muted">A push reminder is sent the morning it’s due, then weekly until salt is added.</div>';
  el.innerHTML = `<div class="section-title">Next refill</div><div class="big ${cls}">${big}</div><div class="sub">${sub}</div>${rem}`;
}

const inch = v => `${Number(v).toFixed(2).replace(/\.?0+$/, '')}&Prime;`;

function renderLevel(lv, chk) {
  const el = document.getElementById('level-card');
  let big, cls = 'unknown', sub = '';
  if (!lv.last_level) {
    big = 'No readings yet';
    sub = 'Measure from the top of the brine well tube down to the salt and record it below.';
  } else {
    const l = lv.last_level;
    big = `${inch(l.inches)} below the tube top`; cls = '';
    sub = `Measured ${fmtDay(l.day)}`;
    if (lv.inches_per_30_days != null)
      sub += ` &middot; salt drops about <b>${inch(lv.inches_per_30_days)} a month</b> (${(lv.inches_per_day).toFixed(3)}&Prime;/day over ${lv.rate_days} days)`;
    else
      sub += ' &middot; two readings at least a day apart, with no refill between, give the usage rate';
  }
  const bag = lv.inches_per_bag != null
    ? `<div class="sub">A 40 lb bag adds about <b>${inch(lv.inches_per_bag)}</b> (from ${lv.fills.filter(f => f.inches > 0).length} refill${lv.fills.length === 1 ? '' : 's'})</div>`
    : '<div class="muted">Record the level just before and after a refill to learn how many inches a bag adds.</div>';
  let check = '';
  if (chk.next_check) {
    const d = chk.days_until_check;
    const c = d <= 0 ? 'due' : d <= 5 ? 'soon' : 'ok';
    check = `<div class="sub">Next check: <span class="${c}">${d < 0 ? `overdue by ${-d} day${d === -1 ? '' : 's'}` : d === 0 ? 'today' : `in ${d} day${d === 1 ? '' : 's'}`}</span> (${fmtDay(chk.next_check)})</div>`;
  }
  el.innerHTML = `<div class="section-title">Salt level</div><div class="big ${cls}">${big}</div><div class="sub">${sub}</div>${bag}${check}`;
}

function renderLevels(lvs, adds) {
  const el = document.getElementById('levels');
  if (!lvs.length) { el.innerHTML = '<div class="muted">No readings yet.</div>'; return; }
  const rows = lvs.slice().reverse();
  el.innerHTML = `<table><thead><tr><th>Day</th><th class="num">Salt top to tube top</th><th class="num">Change</th><th>When</th><th>Note</th><th></th></tr></thead><tbody>` +
    rows.map((l, i) => {
      const prev = rows[i + 1];
      const ch = prev && prev.segment === l.segment ? l.inches - prev.inches : null;
      const when = l.phase === 'before' ? 'just before refill' : l.phase === 'after' ? 'just after refill' : 'check';
      return `<tr><td>${fmtDay(l.day)}</td><td class="num">${inch(l.inches)}</td>
        <td class="num">${ch == null ? '&mdash;' : (ch >= 0 ? '+' : '&minus;') + inch(Math.abs(ch))}</td>
        <td>${when}</td><td>${esc(l.note)}</td>
        <td class="num"><button class="btn-del" data-level="${l.id}">Delete</button></td></tr>`;
    }).join('') + '</tbody></table>';
}

function renderHistory(adds) {
  const el = document.getElementById('history');
  if (!adds.length) { el.innerHTML = '<div class="muted">Nothing recorded yet.</div>'; return; }
  const timing = n => n > 0 ? `<span class="due">${n} days late</span>` : n < 0 ? `<span class="soon">${-n} days early</span>` : 'on time';
  el.innerHTML = `<table><thead><tr><th>Day</th><th class="num">Since previous</th><th>Timing</th><th class="num">Bags</th><th class="num">Ideal interval</th><th>Note</th><th></th></tr></thead><tbody>` +
    adds.slice().reverse().map(a => `<tr><td>${fmtDay(a.day)}</td>
      <td class="num">${a.gap_days == null ? '&mdash;' : a.gap_days + ' days'}</td>
      <td>${timing(a.days_late)}</td>
      <td class="num">${a.bags}</td>
      <td class="num">${a.ideal_days == null ? '&mdash;' : a.ideal_days + ' days'}</td>
      <td>${esc(a.note)}</td>
      <td class="num"><button class="btn-del" data-id="${a.id}">Delete</button></td></tr>`).join('') + '</tbody></table>';
}

function renderPurchases(ps) {
  const el = document.getElementById('purchases');
  if (!ps.length) { el.innerHTML = '<div class="muted">No receipts with softener salt.</div>'; return; }
  el.innerHTML = `<table><thead><tr><th>Day</th><th>Store</th><th>Item</th><th class="num">Qty</th><th class="num">Price</th></tr></thead><tbody>` +
    ps.slice().reverse().map(p => `<tr><td><a href="/receipts/${p.receipt_id}">${fmtDay(p.day)}</a></td><td>${esc(p.merchant)}</td>
      <td>${esc(p.description)}</td><td class="num">${p.quantity ?? ''}</td><td class="num">$${Number(p.total_price).toFixed(2)}</td></tr>`).join('') + '</tbody></table>';
}

async function load() {
  try {
    const st = await api('/api/softener');
    showError('');
    renderStatus(st); renderHistory(st.additions); renderPurchases(st.purchases);
    renderLevel(st.level, st.level_check); renderLevels(st.level.levels, st.additions);
  } catch (e) {
    showError('Couldn’t load softener data: ' + e.message);
    document.getElementById('status-card').innerHTML = `<div class="section-title">Next refill</div><div class="big due">Error</div><div class="sub">${esc(e.message)}</div>`;
    document.getElementById('level-card').innerHTML = `<div class="section-title">Salt level</div><div class="big due">Error</div><div class="sub">${esc(e.message)}</div>`;
  }
}

document.getElementById('f-day').value = todayStr();
document.getElementById('f-day').max = todayStr();
document.getElementById('l-day').value = todayStr();
document.getElementById('l-day').max = todayStr();
document.getElementById('level-form').addEventListener('submit', async e => {
  e.preventDefault();
  const btn = document.getElementById('l-submit'), msg = document.getElementById('level-msg');
  btn.disabled = true; msg.textContent = ''; msg.className = '';
  try {
    await api('/api/softener/levels', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({day: document.getElementById('l-day').value, inches: document.getElementById('l-inches').value,
                            note: document.getElementById('l-note').value})});
    msg.textContent = 'Saved'; msg.className = 'ok';
    document.getElementById('l-inches').value = ''; document.getElementById('l-note').value = '';
    await load();
  } catch (err) {
    msg.textContent = 'Couldn’t save: ' + err.message; msg.className = 'due';
  } finally { btn.disabled = false; }
});
document.getElementById('levels').addEventListener('click', async e => {
  const b = e.target.closest('.btn-del');
  if (!b) return;
  if (!b.classList.contains('confirm')) { b.classList.add('confirm'); b.textContent = 'Confirm'; return; }
  b.disabled = true;
  try { await api(`/api/softener/levels/${b.dataset.level}`, {method: 'DELETE'}); await load(); }
  catch (err) { showError('Couldn’t delete: ' + err.message); b.disabled = false; }
});
document.getElementById('f-timing').addEventListener('change', e => {
  document.getElementById('f-days-wrap').style.display = e.target.value === 'ontime' ? 'none' : '';
});
document.getElementById('add-form').addEventListener('submit', async e => {
  e.preventDefault();
  const btn = document.getElementById('f-submit'), msg = document.getElementById('form-msg');
  const timing = document.getElementById('f-timing').value;
  const n = parseInt(document.getElementById('f-days').value, 10) || 0;
  const days_late = timing === 'late' ? n : timing === 'early' ? -n : 0;
  btn.disabled = true; msg.textContent = ''; msg.className = '';
  try {
    await api('/api/softener/additions', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({day: document.getElementById('f-day').value, days_late, note: document.getElementById('f-note').value,
        bags: document.getElementById('f-bags').value, inches_before: document.getElementById('f-before').value,
        inches_after: document.getElementById('f-after').value})});
    msg.textContent = 'Saved'; msg.className = 'ok';
    for (const id of ['f-note', 'f-before', 'f-after']) document.getElementById(id).value = '';
    document.getElementById('f-bags').value = '1';
    document.getElementById('f-timing').value = 'ontime';
    document.getElementById('f-days-wrap').style.display = 'none';
    await load();
  } catch (err) {
    msg.textContent = 'Couldn’t save: ' + err.message; msg.className = 'due';
  } finally { btn.disabled = false; }
});
document.getElementById('history').addEventListener('click', async e => {
  const b = e.target.closest('.btn-del');
  if (!b) return;
  if (!b.classList.contains('confirm')) { b.classList.add('confirm'); b.textContent = 'Confirm'; return; }
  b.disabled = true;
  try { await api(`/api/softener/additions/${b.dataset.id}`, {method: 'DELETE'}); await load(); }
  catch (err) { showError('Couldn’t delete: ' + err.message); b.disabled = false; }
});
load();
</script>
</body>
</html>
"""


@app.get("/api/solar/status")
def api_solar_status():
    """Whether the Enphase gateway is set up, the outcome of the last poll,
    the latest reading and today's totals."""
    from smart_home import enphase as _enphase
    cfg = _enphase.load_config()
    if not cfg:
        return jsonify({'configured': False, 'default_host': 'envoy.local'})
    with _conn() as conn:
        status = conn.execute(
            "SELECT last_attempt, last_ok, last_error, gap_error FROM solar_status WHERE id=1").fetchone()
        gaps = _enphase.find_gaps(conn)
        latest = conn.execute(
            "SELECT ts, production_w, consumption_w, net_w, inverters_active FROM solar_readings "
            "ORDER BY ts DESC LIMIT 1").fetchone()
        today = datetime.date.today().isoformat()
        totals = _enphase.daily_totals(conn, today, today)
        first = conn.execute("SELECT MIN(ts) FROM solar_readings").fetchone()[0]
    return jsonify({
        'configured': True,
        'host': cfg.get('host'), 'serial': cfg.get('serial'), 'email': cfg.get('email'),
        'auto_renew': bool(cfg.get('password')),
        'token_expires': cfg.get('token_expires'),
        **(dict(status) if status else {'last_attempt': None, 'last_ok': None, 'last_error': None,
                                        'gap_error': None}),
        'unfilled_gaps': [{'start': g['start'], 'end': g['end']} for g in gaps],
        'latest': dict(latest) if latest else None,
        'today': totals[0] if totals else None,
        'first_reading': first,
    })


@app.post("/api/solar/setup")
def api_solar_setup():
    """Connect to the gateway: {host, email, password} (the token is fetched
    from Enphase and renewed automatically) or {host, token}. The gateway is
    read once to check it works before anything is saved."""
    from smart_home import enphase as _enphase
    body = request.get_json(silent=True) or {}
    host = (body.get('host') or 'envoy.local').strip()
    email, password = (body.get('email') or '').strip(), body.get('password') or ''
    token = (body.get('token') or '').strip()
    old = _enphase.load_config() or {}
    if not token and email and not password and old.get('email') == email:
        password = old.get('password') or ''  # re-saving with the stored login
    if not token and not (email and password):
        return jsonify({'error': 'Enter your Enlighten email and password, or paste a token'}), 400
    try:
        info = _enphase.gateway_info(host)
        if not token:
            token = _enphase.fetch_token(email, password, info['serial'])
        cfg = {'host': host, 'serial': info['serial'], 'firmware': info['firmware'],
               'email': email or None, 'password': password or None,
               'token': token, 'token_expires': _enphase.token_expiry(token)}
        # Test with the new token only (no renewal), then save cfg as entered — login included
        data, _ = _enphase._get({**cfg, 'password': None}, "/production.json?details=1")
        reading = _enphase.parse_production(data)
    except _enphase.EnphaseError as e:
        return jsonify({'error': str(e)}), 400
    _enphase.save_config(cfg)
    return jsonify({'ok': True, 'serial': cfg['serial'], 'reading': reading})


@app.get("/api/solar/day")
def api_solar_day():
    """Every reading on one local day (?date=YYYY-MM-DD, default today)."""
    day = request.args.get('date') or datetime.date.today().isoformat()
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    with _conn() as conn:
        rows = conn.execute(
            "SELECT ts, production_w, consumption_w, net_w, source FROM solar_readings "
            "WHERE ts >= ? AND ts < date(?, '+1 day') ORDER BY ts", (day, day)).fetchall()
    return jsonify({'date': day, 'readings': [dict(r) for r in rows]})


@app.get("/api/solar/daily")
def api_solar_daily():
    """kWh per day for the last ?days= days (default 30)."""
    from smart_home import enphase as _enphase
    try:
        days = max(1, min(int(request.args.get('days', 30)), 3660))
    except ValueError:
        return jsonify({'error': 'days must be a number'}), 400
    end = datetime.date.today()
    start = end - datetime.timedelta(days=days - 1)
    with _conn() as conn:
        totals = _enphase.daily_totals(conn, start.isoformat(), end.isoformat())
    return jsonify({'start': start.isoformat(), 'end': end.isoformat(), 'days': totals})


@app.get("/api/solar/intensity")
def api_solar_intensity():
    """Average solar production per bucket between ?start= and ?end=
    (?bucket_minutes=, default 10), and the highest production ever recorded
    (max_w), for shading the temperature chart by sun intensity."""
    start, end = _arg_ts('start'), _arg_ts('end')
    if not start or not end:
        return jsonify({'error': 'start and end are required'}), 400
    try:
        bucket = max(1, int(request.args.get('bucket_minutes', 10))) * 60
    except ValueError:
        return jsonify({'error': 'bucket_minutes must be a number'}), 400
    with _conn() as conn:
        rows = conn.execute(
            # strftime('%s') reads the naive local ts as if UTC and 'unixepoch' turns
            # it back the same way, so the bucket stays in local time
            "SELECT datetime((CAST(strftime('%s', ts) AS INTEGER) / ?) * ?, 'unixepoch') AS b, "
            "AVG(production_w) FROM solar_readings WHERE ts >= ? AND ts <= ? AND production_w IS NOT NULL "
            "GROUP BY b ORDER BY b", (bucket, bucket, start, end)).fetchall()
        max_w = conn.execute("SELECT MAX(production_w) FROM solar_readings").fetchone()[0]
    return jsonify({'bucket_minutes': bucket // 60, 'max_w': max_w,
                    'points': [{'ts': b, 'w': round(w, 1)} for b, w in rows]})


@app.get("/api/solar/sun")
def api_solar_sun():
    """Each day's first flicker of production (dawn, 'solar_on') and last
    flicker (dusk, 'solar_off') as local times, for the last ?days= days
    (default 365)."""
    try:
        days = max(1, min(int(request.args.get('days', 365)), 3660))
    except ValueError:
        return jsonify({'error': 'days must be a number'}), 400
    start = (datetime.date.today() - datetime.timedelta(days=days - 1)).isoformat()
    with _conn() as conn:
        rows = conn.execute(
            "SELECT ts, event_type, details FROM temperature_events "
            "WHERE event_type IN ('solar_on','solar_off') AND ts >= ? ORDER BY ts", (start,)).fetchall()
    by_day: dict[str, dict] = {}
    for ts, typ, details in rows:
        d = by_day.setdefault(ts[:10], {'day': ts[:10], 'first': None, 'last': None})
        d['first' if typ == 'solar_on' else 'last'] = ts[11:19]
    # Sunrise and sunset at the house (the saved property's center), for comparison
    sun_error = None
    if by_day:
        with _conn() as conn:
            loc = conn.execute(
                "SELECT center_lat, center_lon FROM property_polygon ORDER BY id DESC LIMIT 1").fetchone()
        if not loc or loc['center_lat'] is None:
            sun_error = 'No home location saved (draw the property on /map) — sunrise and sunset can’t be shown'
        else:
            try:
                from astral import Observer
                from astral.sun import sun
                obs = Observer(latitude=loc['center_lat'], longitude=loc['center_lon'])
                d = datetime.date.fromisoformat(min(by_day))
                while d <= datetime.date.today():
                    k = d.isoformat()
                    st = sun(obs, date=d)  # UTC; astimezone() gives local time with that day's DST
                    row = by_day.setdefault(k, {'day': k, 'first': None, 'last': None})
                    row['sunrise'] = st['sunrise'].astimezone().strftime('%H:%M:%S')
                    row['sunset'] = st['sunset'].astimezone().strftime('%H:%M:%S')
                    d += datetime.timedelta(days=1)
            except Exception as e:
                sun_error = f'Couldn’t work out sunrise and sunset: {e}'
            else:
                # Cloudiness from each finished day's energy (today counts once dusk is recorded)
                from smart_home import enphase as _enphase
                today = datetime.date.today().isoformat()
                skip = set() if by_day.get(today, {}).get('last') else {today}
                try:
                    with _conn() as conn:
                        clouds = _enphase.cloudiness(conn, obs, list(by_day), skip)
                except Exception as e:
                    sun_error = f'Couldn’t work out cloudiness: {e}'
                else:
                    for k, c in clouds.items():
                        by_day[k].update(c)
    return jsonify({'start': start, 'days': sorted(by_day.values(), key=lambda r: r['day']),
                    'sun_error': sun_error})


def _home_observer():
    """The astral Observer at the house (the saved property's center), or
    None when no property has been drawn on /map."""
    with _conn() as conn:
        loc = conn.execute(
            "SELECT center_lat, center_lon FROM property_polygon ORDER BY id DESC LIMIT 1").fetchone()
    if not loc or loc['center_lat'] is None:
        return None
    from astral import Observer
    return Observer(latitude=loc['center_lat'], longitude=loc['center_lon'])


@app.get("/api/solar/grades")
def api_solar_grades():
    """A letter grade for each day's sunshine over the last ?days= days
    (default 30), or just ?date=YYYY-MM-DD; see enphase.day_grades."""
    from smart_home import enphase as _enphase
    if request.args.get('date'):
        try:
            days = [datetime.date.fromisoformat(request.args['date']).isoformat()]
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
    else:
        try:
            n = max(1, min(int(request.args.get('days', 30)), 3660))
        except ValueError:
            return jsonify({'error': 'days must be a number'}), 400
        today = datetime.date.today()
        days = [(today - datetime.timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]
    obs = _home_observer()
    if obs is None:
        return jsonify({'error': 'No home location saved (draw the property on /map) — days can’t be graded'}), 409
    with _conn() as conn:
        grades = _enphase.day_grades(conn, obs, days)
    return jsonify({'grades': grades})


@app.get("/api/solar/inverters")
def api_solar_inverters():
    """Each microinverter's latest report and today's peak."""
    from smart_home import enphase as _enphase
    with _conn() as conn:
        return jsonify({'inverters': _enphase.latest_inverters(conn)})


@app.get("/solar")
def solar_page():
    return Response(_SOLAR_PAGE, mimetype="text/html")


_SOLAR_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Solar — Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns@3"></script>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    :root { --prod: #f47230; --cons: #257de0; --grid: #00b894; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; max-width: 1100px; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 1rem; letter-spacing: -.02em; }
    .card { background: #fff; border-radius: 12px; padding: 1.25rem 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); margin-bottom: 1.5rem; }
    .section-title { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .07em; font-weight: 600; margin-bottom: .75rem; display: flex; align-items: center; gap: .75rem; flex-wrap: wrap; }
    .tiles { display: flex; flex-wrap: wrap; gap: 1rem; margin-bottom: 1.5rem; }
    .tile { background: #fff; border-radius: 12px; padding: 1rem 1.25rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); min-width: 10rem; flex: 1; }
    .tile .lbl { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; display: flex; align-items: center; gap: .4rem; }
    .tile .val { font-size: 1.8rem; font-weight: 700; font-variant-numeric: tabular-nums; margin-top: .2rem; }
    .tile .sub { font-size: .8rem; color: #4a5d72; margin-top: .2rem; }
    .swatch { display: inline-block; width: .7rem; height: .7rem; border-radius: 3px; }
    .muted { font-size: .8rem; color: #7a90a8; margin-top: .6rem; }
    .chart-box { position: relative; height: 340px; }
    form { display: flex; flex-wrap: wrap; gap: .75rem 1rem; align-items: flex-end; }
    label { display: flex; flex-direction: column; gap: .3rem; font-size: .8rem; color: #4a5d72; font-weight: 600; }
    input { padding: .45rem .6rem; border-radius: 8px; border: 1px solid #dde4ec; font-size: .9rem; background: #fff; color: #1a2535; font-family: inherit; }
    .btn { padding: .5rem 1.1rem; border-radius: 8px; font-size: .88rem; font-weight: 600; border: none; cursor: pointer; background: #2e7dd4; color: #fff; }
    .btn:disabled { opacity: .5; cursor: default; }
    .btn-sm { padding: .25rem .65rem; border-radius: 6px; font-size: .8rem; border: 1px solid #dde4ec; background: #fff; color: #1a2535; cursor: pointer; text-transform: none; letter-spacing: 0; font-weight: 500; }
    .btn-sm:disabled { opacity: .4; cursor: default; }
    .seg button.on { background: #1a2535; color: #fff; border-color: #1a2535; }
    table { width: 100%; border-collapse: collapse; font-size: .85rem; }
    th { text-align: left; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; padding: .4rem .5rem; border-bottom: 1px solid #e3eaf1; }
    td { padding: .45rem .5rem; border-bottom: 1px solid #f0f4f8; font-variant-numeric: tabular-nums; }
    td.num, th.num { text-align: right; }
    .ok { color: #2a9d6e; } .warn { color: #d4760a; } .bad { color: #c0392b; }
    #error-bar { display: none; background: #fde8e8; color: #c0392b; border-radius: 8px; padding: .6rem 1rem; margin-bottom: 1rem; font-size: .85rem; font-weight: 500; }
    .panels { display: grid; grid-template-columns: repeat(auto-fill, minmax(7.5rem, 1fr)); gap: .5rem; }
    .panel { border: 1px solid #e3eaf1; border-radius: 8px; padding: .5rem .6rem; font-size: .75rem; color: #4a5d72; }
    .panel .w { font-size: 1.1rem; font-weight: 700; color: #1a2535; font-variant-numeric: tabular-nums; }
    .panel .bar { height: 4px; background: #f0f4f8; border-radius: 2px; margin-top: .35rem; overflow: hidden; }
    .panel .bar div { height: 100%; background: var(--prod); border-radius: 2px; }
    details summary { cursor: pointer; font-size: .8rem; color: #2e7dd4; margin-top: .75rem; }
    .grade { display: inline-flex; align-items: center; justify-content: center; min-width: 2.2em; padding: .05em .3em; border-radius: 8px; color: #fff; font-weight: 800; font-variant-numeric: tabular-nums; }
    .g-A { background: #2a9d6e; } .g-B { background: #6aa84f; } .g-C { background: #d4a20a; } .g-D { background: #e07b24; } .g-F { background: #c0392b; }
    .day-grade { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; margin-top: .9rem; }
    .day-grade .big { font-size: 1.6rem; }
    .hour-chips { display: flex; flex-wrap: wrap; gap: .3rem; }
    .hour-chips > span { display: flex; flex-direction: column; align-items: center; font-size: .68rem; color: #7a90a8; gap: .15rem; }
    .hour-chips .grade { font-size: .78rem; border-radius: 5px; min-width: 2.1em; }
  </style>
</head>
<body>
  <h1>Solar</h1>
  <div id="error-bar"></div>

  <div id="setup-card" class="card" style="display:none">
    <div class="section-title">Connect the Enphase gateway</div>
    <form id="setup-form">
      <label>Gateway address <input id="s-host" value="envoy.local" required></label>
      <label>Enlighten email <input id="s-email" type="email" autocomplete="username"></label>
      <label>Enlighten password <input id="s-password" type="password" autocomplete="current-password"></label>
      <button class="btn" id="s-submit" type="submit">Connect</button>
      <span id="setup-msg"></span>
    </form>
    <details><summary>Or paste a token instead</summary>
      <form id="token-form" style="margin-top:.6rem">
        <label style="flex:1;min-width:20rem">Owner token (from entrez.enphaseenergy.com) <input id="t-token"></label>
        <button class="btn" type="submit">Connect</button>
      </form>
    </details>
    <div class="muted">The gateway only answers with an owner token from Enphase. With your Enlighten login the token is fetched now and renewed automatically each year; the login is kept on the server in <code>~/.config/smart-home/enphase.json</code> (readable only by you). A pasted token works until it expires (a year), then needs replacing.</div>
  </div>

  <div id="main" style="display:none">
    <div class="tiles" id="tiles"></div>

    <div class="card">
      <div class="section-title">
        <span>Power</span>
        <button class="btn-sm" id="day-prev">&larr;</button>
        <input type="date" id="day-pick" style="padding:.2rem .4rem;font-size:.8rem">
        <button class="btn-sm" id="day-next">&rarr;</button>
        <button class="btn-sm" id="day-today">Today</button>
      </div>
      <div class="chart-box"><canvas id="day-chart"></canvas></div>
      <div class="day-grade" id="day-grade"></div>
      <div class="muted" id="day-note"></div>
    </div>

    <div class="card">
      <div class="section-title">
        <span>Energy per day</span>
        <span class="seg"><button class="btn-sm on" data-days="30">30 days</button> <button class="btn-sm" data-days="90">90 days</button> <button class="btn-sm" data-days="365">Year</button></span>
      </div>
      <div class="chart-box" style="height:280px"><canvas id="daily-chart"></canvas></div>
      <details><summary>Table</summary><div id="daily-table" style="margin-top:.6rem"></div></details>
    </div>

    <div class="card">
      <div class="section-title">
        <span>First and last light</span>
        <span class="seg" id="sun-seg"><button class="btn-sm" data-days="90">90 days</button> <button class="btn-sm on" data-days="365">Year</button> <button class="btn-sm" data-days="3660">All</button></span>
      </div>
      <div class="chart-box" style="height:440px"><canvas id="sun-chart"></canvas></div>
      <div class="muted" id="sun-note">The first and last minute each day that the panels produce anything at all.</div>
    </div>

    <div class="card">
      <div class="section-title">Panels <span id="panels-sub" style="text-transform:none;letter-spacing:0;font-weight:400"></span></div>
      <div id="panels"></div>
    </div>

    <div class="card">
      <div class="section-title">Gateway</div>
      <div id="gateway"></div>
      <details><summary>Change login or token</summary><div id="setup-slot"></div></details>
    </div>
  </div>

<script>
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const C = { prod: css('--prod'), cons: css('--cons'), grid: css('--grid') };
const kw = w => w == null ? '—' : (w / 1000).toFixed(2) + ' kW';
const kwh = v => v == null ? '—' : v.toFixed(1) + ' kWh';
const ymd = d => `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
const fmtDay = d => new Date(d + 'T12:00:00').toLocaleDateString(undefined, {weekday: 'short', month: 'short', day: 'numeric'});
const ago = ts => { const m = Math.round((Date.now() - new Date(ts)) / 60000); return m < 1 ? 'just now' : m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m/60)} hr ago` : `${Math.round(m/1440)} days ago`; };
const errors = new Map();
function setError(key, msg) {
  if (msg) errors.set(key, msg); else errors.delete(key);
  const b = document.getElementById('error-bar');
  b.textContent = [...errors.values()].join(' · ');
  b.style.display = errors.size ? '' : 'none';
}
async function api(url, opts) {
  const r = await fetch(url, opts);
  let data = null;
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
  return data;
}

let status = null;
let hasCons = false;
let day = ymd(new Date());
let dailyDays = 30;
let sunDays = 365;
let dayChart = null, dailyChart = null, sunChart = null;
let grades = {};  // day -> grade, for the days on the daily chart (always including today)

Chart.defaults.font.family = 'system-ui, sans-serif';
Chart.defaults.color = '#4a5d72';
const gridColor = '#eef2f6';

function tile(label, val, sub, color) {
  const sw = color ? `<span class="swatch" style="background:${color}"></span>` : '';
  return `<div class="tile"><div class="lbl">${sw}${label}</div><div class="val">${val}</div><div class="sub">${sub || ''}</div></div>`;
}

function renderTiles(st) {
  const l = st.latest, t = st.today || {};
  hasCons = !!(l && l.consumption_w != null);
  let html = tile('Producing', l ? kw(l.production_w) : '—', `${kwh(t.production_kwh)} today` + (t.peak_w ? ` · peak ${kw(t.peak_w)}` : ''), C.prod);
  if (hasCons) {
    html += tile('Using', kw(l.consumption_w), `${kwh(t.consumption_kwh)} today`, C.cons);
    const n = l.net_w;
    const gridVal = n == null ? '—' : n < 0 ? `${kw(-n)}` : kw(n);
    const gridLbl = n == null ? 'Grid' : n < 0 ? 'Exporting' : 'Importing';
    html += tile(gridLbl, gridVal, `${kwh(t.export_kwh)} out · ${kwh(t.import_kwh)} in today`, C.grid);
    if (t.consumption_kwh) {
      const self = t.production_kwh != null && t.export_kwh != null ? Math.max(0, t.production_kwh - t.export_kwh) : null;
      if (self != null) html += tile('Solar share today', Math.round(100 * self / t.consumption_kwh) + '%', 'of what the house used came from the panels');
    }
  }
  html += '<div class="tile" id="grade-tile"></div>';
  document.getElementById('tiles').innerHTML = html;
  renderGradeTile();
}

const gradeBadge = (g, cls) => `<span class="grade g-${g[0]} ${cls || ''}">${g}</span>`;
const pct = r => Math.round(100 * r) + '%';
const untilLbl = u => { const h = +u.slice(0, 2); return h === 0 || h === 24 ? '12a' : h === 12 ? '12p' : h > 12 ? (h - 12) + 'p' : h + 'a'; };
const dawnText = dn => {
  const rel = m => m === 0 ? 'at sunrise' : `${Math.abs(Math.round(m))} min ${m > 0 ? 'after' : 'before'} sunrise`;
  return `Panels woke ${rel(dn.offset_min)}; usually ${rel(dn.usual_offset_min)} this month`;
};
function renderGradeTile() {
  const el = document.getElementById('grade-tile');
  if (!el) return;
  const g = grades[ymd(new Date())];
  const last = g && g.hours.length ? g.hours[g.hours.length - 1] : null;
  el.innerHTML = `<div class="lbl">Today’s grade</div><div class="val">${g ? gradeBadge(g.grade) : '—'}</div>
    <div class="sub">${!g ? 'Graded once the panels wake up' : last ? `as of ${untilLbl(last.until)}: ${pct(last.ratio)} of the month’s best so far` : 'from dawn so far'}</div>`;
}

function renderDayGrade(g) {
  const el = document.getElementById('day-grade');
  if (!g) { el.innerHTML = '<span class="muted" style="margin:0">No grade for this day (it needs readings, and other days of the month to compare with).</span>'; return; }
  const chips = [];
  if (g.dawn) chips.push(`<span title="${esc(dawnText(g.dawn))}">${gradeBadge(g.dawn.grade)}dawn</span>`);
  for (const h of g.hours)
    chips.push(`<span title="By ${untilLbl(h.until)}: ${h.kwh.toFixed(1)} kWh — ${pct(h.ratio)} of the month’s best by then (${h.best_kwh.toFixed(1)} kWh on ${fmtDay(h.best_day)})">${gradeBadge(h.grade)}${untilLbl(h.until)}</span>`);
  const last = g.hours.length ? g.hours[g.hours.length - 1] : null;
  el.innerHTML = `<span style="font-size:.8rem;color:#4a5d72;font-weight:600">Grade</span>${gradeBadge(g.grade, 'big')}
    <div class="hour-chips">${chips.join('')}</div>
    <div class="muted" style="flex-basis:100%;margin:0">${[g.dawn ? dawnText(g.dawn) : 'No dawn time recorded',
      last ? `${pct(last.ratio)} of the best energy of ${g.compared} other day${g.compared === 1 ? '' : 's'} this month by ${untilLbl(last.until)}, allowing for the sun’s height` : ''].filter(Boolean).join(' · ')}.
      The grade starts from dawn, then is re-marked each hour on the energy so far; the dawn counts for less as the hours add up.</div>`;
}

function renderGateway(st) {
  const exp = st.token_expires ? new Date(st.token_expires * 1000) : null;
  const days = exp ? Math.round((exp - Date.now()) / 86400000) : null;
  const renew = st.auto_renew ? `renewed automatically with ${esc(st.email)}` : '<span class="warn">pasted token, not renewed automatically</span>';
  const poll = st.last_error ? `<span class="bad">&#9888; Last poll failed ${ago(st.last_attempt)}: ${esc(st.last_error)}</span>`
             : st.last_ok ? `<span class="ok">Last read ${ago(st.last_ok)}</span>` : '<span class="warn">Not polled yet — the monitor reads it every minute</span>';
  const span = g => `${new Date(g.start).toLocaleString()} – ${new Date(g.end).toLocaleString()}`;
  const gaps = st.gap_error ? `<span class="bad">&#9888; Filling from Enlighten failed: ${esc(st.gap_error)}</span>`
             : st.unfilled_gaps.length ? `<span class="warn">${st.unfilled_gaps.map(span).join('<br>')}<br>`
               + `missing readings, to be filled from Enlighten once it has them (checked every half hour)</span>`
             : !st.auto_renew ? 'Missing readings can’t be filled from Enlighten without the login saved'
             : '<span class="ok">None in the last few days</span>';
  document.getElementById('gateway').innerHTML = `<table><tbody>
    <tr><td>Address</td><td>${esc(st.host)}</td></tr>
    <tr><td>Serial</td><td>${esc(st.serial)}</td></tr>
    <tr><td>Status</td><td>${poll}</td></tr>
    <tr><td>Token</td><td>${exp ? `expires ${exp.toLocaleDateString()} (${days} days)` : 'unknown expiry'} · ${renew}</td></tr>
    <tr><td>Recording since</td><td>${st.first_reading ? new Date(st.first_reading).toLocaleString() : '—'}</td></tr>
    <tr><td>Gaps</td><td>${gaps}</td></tr>
  </tbody></table>`;
  if (st.last_error) setError('poll', 'Solar poll failed: ' + st.last_error); else setError('poll', null);
  setError('gaps', st.gap_error ? 'Filling gaps in the readings from Enlighten failed: ' + st.gap_error : null);
}

async function loadStatus() {
  try {
    status = await api('/api/solar/status');
    setError('status', null);
  } catch (e) { setError('status', 'Couldn’t load solar status: ' + e.message); return false; }
  if (!status.configured) {
    document.getElementById('setup-card').style.display = '';
    document.getElementById('main').style.display = 'none';
    return false;
  }
  document.getElementById('setup-card').style.display = 'none';
  document.getElementById('main').style.display = '';
  renderTiles(status); renderGateway(status);
  return true;
}

const tooltipKw = { callbacks: { label: c => `${c.dataset.label}: ${c.parsed.y == null ? '—' : c.parsed.y.toFixed(2) + ' kW'}` } };

async function loadDay() {
  document.getElementById('day-pick').value = day;
  document.getElementById('day-next').disabled = day >= ymd(new Date());
  let data;
  try { data = await api('/api/solar/day?date=' + day); setError('day', null); }
  catch (e) { setError('day', 'Couldn’t load the day’s readings: ' + e.message); return; }
  try { const gr = await api('/api/solar/grades?date=' + day); renderDayGrade(gr.grades[day]); setError('day-grade', null); }
  catch (e) { document.getElementById('day-grade').innerHTML = ''; setError('day-grade', 'Couldn’t grade the day: ' + e.message); }
  const rs = data.readings;
  const pts = k => rs.map(r => ({x: new Date(r.ts), y: r[k] == null ? null : r[k] / 1000}));
  const cons = rs.some(r => r.consumption_w != null), net = rs.some(r => r.net_w != null);
  const ds = [{label: 'Solar production', data: pts('production_w'), borderColor: C.prod, backgroundColor: C.prod + '33', fill: 'origin'}];
  if (cons) ds.push({label: 'House usage', data: pts('consumption_w'), borderColor: C.cons, backgroundColor: C.cons});
  if (net) ds.push({label: 'Grid (+ import / − export)', data: pts('net_w'), borderColor: C.grid, backgroundColor: C.grid, borderDash: [5, 3]});
  for (const d of ds) Object.assign(d, {borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, tension: 0.2, spanGaps: 20 * 60 * 1000});
  const start = new Date(day + 'T00:00:00'), end = new Date(start); end.setDate(end.getDate() + 1);
  const nCloud = rs.filter(r => r.source === 'enlighten').length, nGw = rs.length - nCloud;
  document.getElementById('day-note').textContent = !rs.length ? 'No readings this day.'
    : [nGw ? `${nGw} readings from the gateway, one a minute` : '', nCloud ? `${nCloud} 15-minute averages from Enlighten (where the gateway’s readings are missing)` : ''].filter(Boolean).join(' · ') + '.';
  if (dayChart) dayChart.destroy();
  dayChart = new Chart(document.getElementById('day-chart'), {
    type: 'line', data: {datasets: ds},
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: {mode: 'index', intersect: false},
      plugins: {legend: {display: ds.length > 1, position: 'top', align: 'start', labels: {boxWidth: 12, boxHeight: 12}}, tooltip: tooltipKw},
      scales: {
        x: {type: 'time', min: start, max: end, time: {unit: 'hour', displayFormats: {hour: 'ha'}, tooltipFormat: 'h:mm a'}, grid: {color: gridColor}},
        y: {title: {display: true, text: 'kW'}, grid: {color: gridColor}},
      },
    },
  });
}

async function loadDaily() {
  document.querySelectorAll('.seg:not(#sun-seg) button').forEach(b => b.classList.toggle('on', +b.dataset.days === dailyDays));
  let data;
  try { data = await api('/api/solar/daily?days=' + dailyDays); setError('daily', null); }
  catch (e) { setError('daily', 'Couldn’t load daily totals: ' + e.message); return; }
  try { grades = (await api('/api/solar/grades?days=' + dailyDays)).grades; setError('grades', null); }
  catch (e) { grades = {}; setError('grades', 'Couldn’t grade the days: ' + e.message); }
  renderGradeTile();
  const byDay = Object.fromEntries(data.days.map(d => [d.day, d]));
  // every day in range, so days with no readings show as gaps
  const days = [];
  for (let d = new Date(data.start + 'T12:00:00'); ymd(d) <= data.end; d.setDate(d.getDate() + 1)) days.push(ymd(d));
  const first = data.days.length ? data.days[0].day : data.end;
  const shown = days.filter(d => d >= first);
  const val = (d, k) => byDay[d] ? byDay[d][k] : null;
  const cons = data.days.some(d => d.consumption_kwh != null);
  const ds = [{label: 'Produced', data: shown.map(d => val(d, 'production_kwh')), backgroundColor: C.prod}];
  if (cons) ds.push({label: 'Used', data: shown.map(d => val(d, 'consumption_kwh')), backgroundColor: C.cons});
  for (const d of ds) Object.assign(d, {borderRadius: {topLeft: 4, topRight: 4}, borderSkipped: 'bottom', maxBarThickness: 28, borderColor: '#fff', borderWidth: {left: 1, right: 1}});
  if (dailyChart) dailyChart.destroy();
  dailyChart = new Chart(document.getElementById('daily-chart'), {
    type: 'bar', data: {labels: shown.map(fmtDay), datasets: ds},
    plugins: [{id: 'grades', afterDatasetsDraw(chart) {  // each day's grade above its bar
      const ctx = chart.ctx, meta = chart.getDatasetMeta(0);
      const small = shown.length > 45;
      ctx.save(); ctx.textAlign = 'center'; ctx.textBaseline = 'bottom';
      ctx.font = `700 ${small ? 9 : 11}px system-ui, sans-serif`;
      shown.forEach((d, i) => {
        const g = grades[d], bar = meta.data[i];
        if (!g || !bar) return;
        ctx.fillStyle = {A: '#2a9d6e', B: '#6aa84f', C: '#b8890a', D: '#e07b24', F: '#c0392b'}[g.grade[0]];
        const top = Math.min(...chart.data.datasets.map((_, k) => chart.getDatasetMeta(k).data[i]?.y ?? Infinity));
        ctx.fillText(small ? g.grade[0] : g.grade, chart.getDatasetMeta(0).data[i].x + (ds.length > 1 ? (chart.getDatasetMeta(1).data[i].x - bar.x) / 2 : 0), top - 3);
      });
      ctx.restore();
    }}],
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: {mode: 'index', intersect: false},
      onClick: (e, els) => { if (els.length) { day = shown[els[0].index]; loadDay(); document.getElementById('day-chart').scrollIntoView({behavior: 'smooth', block: 'center'}); } },
      plugins: {legend: {display: ds.length > 1, position: 'top', align: 'start', labels: {boxWidth: 12, boxHeight: 12}},
                tooltip: {callbacks: {label: c => `${c.dataset.label}: ${c.parsed.y == null ? '—' : c.parsed.y.toFixed(1) + ' kWh'}`,
                                      footer: items => { const g = grades[shown[items[0].dataIndex]];
                                        return (g ? `Grade ${g.grade}\n` : '') + 'Click to see that day'; }}}},
      scales: {x: {grid: {display: false}}, y: {title: {display: true, text: 'kWh'}, grid: {color: gridColor}, beginAtZero: true, grace: '8%'}},
    },
  });
  const rows = data.days.slice().reverse();
  document.getElementById('daily-table').innerHTML = rows.length ? `<table><thead><tr><th>Day</th><th class="num">Produced</th>
    ${cons ? '<th class="num">Used</th><th class="num">Exported</th><th class="num">Imported</th>' : ''}<th class="num">Peak</th><th class="num">Grade</th></tr></thead><tbody>` +
    rows.map(d => `<tr><td>${fmtDay(d.day)}</td><td class="num">${kwh(d.production_kwh)}</td>
      ${cons ? `<td class="num">${kwh(d.consumption_kwh)}</td><td class="num">${kwh(d.export_kwh)}</td><td class="num">${kwh(d.import_kwh)}</td>` : ''}
      <td class="num">${kw(d.peak_w)}</td><td class="num">${grades[d.day] ? gradeBadge(grades[d.day].grade) : '—'}</td></tr>`).join('') + '</tbody></table>' : '<div class="muted">No readings yet.</div>';
}

const hhmm = m => { if (m == null) return '—'; const h = Math.floor(m / 60), mm = Math.round(m % 60); return new Date(2000, 0, 1, h, mm).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}); };
const toMin = t => { if (!t) return null; const [h, m, s] = t.split(':').map(Number); return h * 60 + m + s / 60; };
async function loadSun() {
  document.querySelectorAll('#sun-seg button').forEach(b => b.classList.toggle('on', +b.dataset.days === sunDays));
  let data;
  try { data = await api('/api/solar/sun?days=' + sunDays); setError('sun', null); }
  catch (e) { setError('sun', 'Couldn’t load first and last light: ' + e.message); return; }
  const pts = k => data.days.filter(d => d[k]).map(d => ({x: new Date(d.day + 'T12:00:00'), y: toMin(d[k])}));
  const first = pts('first'), last = pts('last');
  const clouds = data.days.filter(d => d.cloudy_pct != null).map(d => ({x: new Date(d.day + 'T12:00:00'), y: d.cloudy_pct}));
  const ds = [
    {type: 'bar', label: 'Cloudiness', data: clouds, yAxisID: 'yCloud', backgroundColor: '#9fb0c6', borderRadius: 3, maxBarThickness: 22, pointRadius: 0},
    {label: 'Last light (dusk)', data: last, yAxisID: 'yDusk', borderColor: '#3d4a63', backgroundColor: '#3d4a63'},
    {label: 'Sunset', data: pts('sunset'), yAxisID: 'yDusk', borderColor: '#8e9ab0', backgroundColor: '#8e9ab0', borderDash: [5, 4], pointRadius: 0},
    {label: 'First light (dawn)', data: first, yAxisID: 'yDawn', borderColor: C.prod, backgroundColor: C.prod},
    {label: 'Sunrise', data: pts('sunrise'), yAxisID: 'yDawn', borderColor: '#f4a97f', backgroundColor: '#f4a97f', borderDash: [5, 4], pointRadius: 0},
  ];
  setError('sun-times', data.sun_error);
  const isBar = d => d.type === 'bar';
  for (const d of ds) if (!isBar(d)) Object.assign(d, {pointRadius: d.pointRadius ?? (data.days.length > 120 ? 0 : 2.5), borderWidth: 2, pointHoverRadius: 4, tension: 0.2, spanGaps: false});
  const byDay = Object.fromEntries(data.days.map(d => [d.day, d]));
  if (sunChart) sunChart.destroy();
  const cmp = data.days.reduce((m, d) => Math.max(m, d.days_compared || 0), 0);
  document.getElementById('sun-note').textContent = data.days.length
    ? 'The first and last minute each day that the panels produce anything at all, against sunrise and sunset (dashed). ' +
      `Cloudiness compares each day’s energy with the clearest day within ${45} days, allowing for day length and sun height` +
      (cmp ? ` — based on ${cmp} day${cmp === 1 ? '' : 's'} so far, so it gets more accurate as clear days are recorded.` : '.')
    : 'No days recorded yet.';
  sunChart = new Chart(document.getElementById('sun-chart'), {
    type: 'line', data: {datasets: ds},
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: {mode: 'x', intersect: false},
      plugins: {legend: {position: 'top', align: 'start', labels: {boxWidth: 12, boxHeight: 12}},
                tooltip: {callbacks: {label: c => c.dataset.yAxisID === 'yCloud'
                                        ? `Cloudiness: ${c.parsed.y}% (${byDay[ymd(new Date(c.parsed.x))].kwh} kWh)`
                                        : `${c.dataset.label}: ${hhmm(c.parsed.y)}`,
                                      footer: items => { const d = byDay[ymd(new Date(items[0].parsed.x))];
                                        const a = d && toMin(d.first), b = d && toMin(d.last);
                                        return a != null && b != null ? `Producing for ${Math.floor((b - a) / 60)}h ${Math.round((b - a) % 60)}m` : ''; }}}},
      scales: {
        x: {type: 'time', time: {unit: data.days.length > 60 ? 'month' : 'day', tooltipFormat: 'EEE, MMM d'}, grid: {color: gridColor}},
        // cloudiness at the bottom, then dusk, dawn on top; each time panel scaled to its own range so the seasonal drift shows
        yCloud: {stack: 'sun', stackWeight: 1, offset: true, min: 0, max: 100, grid: {color: gridColor}, ticks: {stepSize: 50, callback: v => v + '%'}},
        yDusk: {stack: 'sun', stackWeight: 1, offset: true, grace: 5, grid: {color: gridColor}, ticks: {maxTicksLimit: 5, callback: v => hhmm(v)}},
        yDawn: {stack: 'sun', stackWeight: 1, offset: true, grace: 5, grid: {color: gridColor}, ticks: {maxTicksLimit: 5, callback: v => hhmm(v)}},
      },
    },
  });
}

async function loadPanels() {
  let data;
  try { data = await api('/api/solar/inverters'); setError('panels', null); }
  catch (e) { setError('panels', 'Couldn’t load panels: ' + e.message); return; }
  const inv = data.inverters, el = document.getElementById('panels');
  if (!inv.length) { el.innerHTML = '<div class="muted">No microinverter reports yet (they’re read every 5 minutes).</div>'; return; }
  const max = Math.max(...inv.map(i => i.max_watts || 0), 1);
  const total = inv.reduce((s, i) => s + (i.watts || 0), 0);
  const latest = inv.reduce((m, i) => i.report_ts > m ? i.report_ts : m, '');
  document.getElementById('panels-sub').textContent = `· ${inv.length} microinverters · ${total} W · reported ${ago(latest)}`;
  el.innerHTML = '<div class="panels">' + inv.map(i => `<div class="panel" title="Serial ${esc(i.serial)} · reported ${new Date(i.report_ts).toLocaleString()} · max ever ${i.max_watts} W">
    <div class="w">${i.watts ?? '—'} W</div><div>…${esc(String(i.serial).slice(-4))} · peak today ${i.peak_today_w ?? '—'} W</div>
    <div class="bar"><div style="width:${Math.max(0, Math.min(100, 100 * (i.watts || 0) / max))}%"></div></div></div>`).join('') + '</div>';
}

async function submitSetup(body, msgEl, btn) {
  if (btn) btn.disabled = true;
  msgEl.textContent = 'Connecting…'; msgEl.className = '';
  try {
    const r = await api('/api/solar/setup', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    msgEl.textContent = `Connected to gateway ${r.serial}: producing ${kw(r.reading.production_w)}. Readings start within a minute.`; msgEl.className = 'ok';
    document.getElementById('s-password').value = '';
    await refresh();
  } catch (e) {
    msgEl.textContent = 'Couldn’t connect: ' + e.message; msgEl.className = 'bad';
  } finally { if (btn) btn.disabled = false; }
}
document.getElementById('setup-form').addEventListener('submit', e => {
  e.preventDefault();
  submitSetup({host: document.getElementById('s-host').value, email: document.getElementById('s-email').value,
               password: document.getElementById('s-password').value}, document.getElementById('setup-msg'), document.getElementById('s-submit'));
});
document.getElementById('token-form').addEventListener('submit', e => {
  e.preventDefault();
  submitSetup({host: document.getElementById('s-host').value, token: document.getElementById('t-token').value}, document.getElementById('setup-msg'));
});

document.getElementById('day-prev').onclick = () => { const d = new Date(day + 'T12:00:00'); d.setDate(d.getDate() - 1); day = ymd(d); loadDay(); };
document.getElementById('day-next').onclick = () => { const d = new Date(day + 'T12:00:00'); d.setDate(d.getDate() + 1); day = ymd(d); loadDay(); };
document.getElementById('day-today').onclick = () => { day = ymd(new Date()); loadDay(); };
document.getElementById('day-pick').onchange = e => { if (e.target.value) { day = e.target.value; loadDay(); } };
document.querySelectorAll('.seg:not(#sun-seg) button').forEach(b => b.onclick = () => { dailyDays = +b.dataset.days; loadDaily(); });
document.querySelectorAll('#sun-seg button').forEach(b => b.onclick = () => { sunDays = +b.dataset.days; loadSun(); });

let movedSetup = false;
async function refresh() {
  const ok = await loadStatus();
  if (!ok) return;
  if (!movedSetup) {  // the setup form lives under "Change login or token" once connected
    const card = document.getElementById('setup-card');
    document.getElementById('setup-slot').append(...[...card.children].filter(c => !c.classList.contains('section-title')));
    if (status.email) document.getElementById('s-email').value = status.email;
    document.getElementById('s-host').value = status.host;
    movedSetup = true;
  }
  const today = ymd(new Date());
  await Promise.all([day === today ? loadDay() : null, loadDaily(), loadPanels()]);
}
refresh().then(loadSun);
setInterval(refresh, 60 * 1000);
</script>
</body>
</html>
"""


# A receipt entered by hand on the web page has no photo (image_path '').
# kind is 'receipt' or 'bill' (a utility bill, shown on /utilities).
# A bill read from an email has no photo either; source is 'email' and
# email_id is the Gmail message. period_months is how many months it covers.
# An Amazon order read from the email archive (amazon.py) has source 'amazon'
# and email_id the archived message.
_RECEIPT_COLS = ("id, uploaded_at, status, error, processed_at, merchant, purchase_date, "
                 "subtotal, tax, total, notes, image_path = '' AND email_id IS NULL AS manual, "
                 "kind, utility, usage_amount, usage_unit, source, email_id, period_months, unit_price, lease_fee, reconnect_fee, "
                 "COALESCE(pdf_path, '') != '' AS has_pdf, pdf_error")


def _receipt_json(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    from smart_home import receipts as _receipts, gmail as _gmail, amazon as _amazon
    r = dict(row)
    # A 'processing' row with no live worker was interrupted (e.g. by a server restart)
    if r['source'] == 'amazon':
        running = _amazon.is_rereading(r['email_id'])
    else:
        running = _gmail.is_rereading(r['email_id']) if r['email_id'] else _receipts.is_running(r['id'])
    if r['status'] == 'processing' and not running:
        r['status'] = 'error'
        r['error'] = 'Processing was interrupted; tap Retry'
    n, items_sum = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(total_price), 0) FROM receipt_items WHERE receipt_id=?", (r['id'],)
    ).fetchone()
    r['n_items'] = n
    # How far items + tax are from the printed total; non-zero means a line
    # was probably misread and the receipt needs a look.
    r['mismatch'] = None
    # A bill is just an amount: there are no items to add up
    if r['status'] == 'done' and r['total'] is not None and r['kind'] != 'bill':
        diff = round(items_sum + (r['tax'] or 0) - r['total'], 2)
        r['mismatch'] = diff if abs(diff) >= 0.01 else None
    return r


@app.get("/api/receipts/config")
def api_receipts_config():
    from smart_home import receipts as _receipts
    return jsonify({
        'model': f'service delegator task {_receipts.AI_TASK}',
        'categories': _receipts.CATEGORIES,
        'tax_category': _receipts.TAX_CATEGORY,
        'zones': _zone_names(),
        'no_zone': _receipts.NO_ZONE,
        'utilities': _receipts.UTILITIES,
        'subcategories': _subcategories(),
    })


def _subcategories() -> list[dict]:
    with _conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, category, name FROM subcategories ORDER BY category, name COLLATE NOCASE")]


@app.post("/api/subcategories")
def api_subcategory_add():
    """Make a sub-category: body {category, name}. An existing one with the
    same name (ignoring case) in that category is returned instead."""
    from smart_home import receipts as _receipts
    data = request.get_json(silent=True) or {}
    category, name = data.get('category'), ' '.join((data.get('name') or '').split())
    if category not in _receipts.CATEGORIES:
        return jsonify({'error': f'category must be one of: {", ".join(_receipts.CATEGORIES)}'}), 400
    if not name:
        return jsonify({'error': 'Give the sub-category a name'}), 400
    if len(name) > 60:
        return jsonify({'error': 'Sub-category names are at most 60 characters'}), 400
    name = name[0].upper() + name[1:]
    with _conn() as conn:
        row = conn.execute("SELECT id FROM subcategories WHERE category=? AND name=?", (category, name)).fetchone()
        if row:
            sid, created = row['id'], False
        else:
            sid = conn.execute("INSERT INTO subcategories (category, name, created_at) VALUES (?,?,?)",
                               (category, name, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))).lastrowid
            created = True
    return jsonify({'ok': True, 'subcategory': {'id': sid, 'category': category, 'name': name},
                    'subcategories': _subcategories()}), 201 if created else 200


@app.post("/api/receipts")
def api_receipts_upload():
    """Body is the raw image bytes, with Content-Type set to the image type."""
    from smart_home import receipts as _receipts
    image = request.get_data()
    if not image:
        return jsonify({'error': 'No image in request body'}), 400
    if len(image) > 20 * 1024 * 1024:
        return jsonify({'error': 'Image is larger than 20 MB'}), 413
    media_type = (request.content_type or '').split(';')[0].strip().lower()
    try:
        rid = _receipts.save_upload(_db_path, image, media_type)
    except _receipts.ReceiptError as e:
        return jsonify({'error': str(e)}), 400
    _receipts.process_in_background(_db_path, rid)
    return jsonify({'ok': True, 'id': rid}), 202


@app.get("/api/receipts")
def api_receipts_list():
    """?kind=receipt or ?kind=bill limits the list to one kind. A photo that
    hasn't been read yet (or failed) is listed as a receipt."""
    limit = min(int(request.args.get('limit', 200)), 1000)
    kind = request.args.get('kind')
    if kind not in (None, 'receipt', 'bill'):
        return jsonify({'error': 'kind must be receipt or bill'}), 400
    with _conn() as conn:
        rows = conn.execute(
            f"SELECT {_RECEIPT_COLS} FROM receipts {'WHERE kind=?' if kind else ''} "
            "ORDER BY COALESCE(purchase_date, substr(uploaded_at, 1, 10)) DESC, id DESC LIMIT ?",
            (kind, limit) if kind else (limit,),
        ).fetchall()
        return jsonify({'receipts': [_receipt_json(conn, r) for r in rows]})


@app.get("/api/receipts/amazon")
def api_receipts_amazon():
    from smart_home import amazon as _amazon
    with _conn() as conn:
        return jsonify(_amazon.status(conn))


@app.post("/api/receipts/amazon/scan")
def api_receipts_amazon_scan():
    """Start reading new Amazon order emails now (also done after each archive
    sync). Each is read by the model, so it runs in the background; the
    result shows in GET /api/receipts/amazon."""
    from smart_home import amazon as _amazon
    if not _amazon.scan_in_background(_db_path):
        return jsonify({'error': 'Already checking Amazon emails'}), 409
    return jsonify({'ok': True, 'started': True}), 202


@app.post("/api/receipts/amazon/export")
def api_receipts_amazon_export():
    """Body is Amazon's "Your Orders" data export (the .zip, or a .csv from
    it); ?filename= its name. Fills in the items of the Amazon receipts in the
    background; the result shows in GET /api/receipts/amazon."""
    from smart_home import amazon as _amazon
    data = request.get_data()
    if not data:
        return jsonify({'error': 'No file in the request'}), 400
    if len(data) > _amazon.EXPORT_MAX_BYTES:
        return jsonify({'error': f'The file is larger than {_amazon.EXPORT_MAX_BYTES // (1024 * 1024)} MB'}), 413
    if not _amazon.import_export_in_background(_db_path, data, request.args.get('filename', '')):
        return jsonify({'error': 'An Amazon export is already being imported'}), 409
    return jsonify({'ok': True, 'started': True}), 202


# The Chrome extension (chrome_extension/) posts orders it read on amazon.com
@app.post("/api/receipts/amazon/order")
def api_receipts_amazon_order():
    """Body: {order_id, order_date, items: [{name, asin, quantity, unit_price}],
    subtotal, total_before_tax, tax, total, url}. Fills in (or makes) the
    order's receipt; see amazon.apply_page_order."""
    from smart_home import amazon as _amazon
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Send the order as JSON'}), 400
    try:
        return jsonify({'ok': True, **_amazon.apply_page_order(_db_path, data)})
    except _amazon.AmazonError as e:
        return jsonify({'error': str(e)}), 422


@app.post("/api/receipts/amazon/order-error")
def api_receipts_amazon_order_error():
    """Body: {order_id, url, error, html}: a page the extension couldn't read.
    It's saved on tank2 so the reader can be fixed, and listed on /receipts."""
    from smart_home import amazon as _amazon
    data = request.get_json(silent=True) or {}
    path = _amazon.save_unreadable_page(_db_path, str(data.get('order_id') or ''), str(data.get('url') or ''),
                                        str(data.get('error') or 'Unknown error'), str(data.get('html') or ''))
    return jsonify({'ok': True, 'saved': path})


@app.post("/api/receipts/amazon/order-states")
def api_receipts_amazon_order_states():
    """Body: {order_ids: [...]}. Which already have their real items; the
    extension's Sync only opens the others."""
    from smart_home import amazon as _amazon
    ids = (request.get_json(silent=True) or {}).get('order_ids')
    if not isinstance(ids, list):
        return jsonify({'error': 'order_ids must be a list'}), 400
    with _conn() as conn:
        return jsonify({'states': _amazon.order_states(conn, [str(i) for i in ids[:500]])})


@app.get("/api/categories")
def api_categories():
    """Categories below the zones (categories.py), in tree order, each with
    its path, depth and n_products. ?zone= limits it to one zone."""
    from smart_home import categories as _categories
    with _conn() as conn:
        return jsonify({'categories': _categories.all_categories(conn, request.args.get('zone') or None)})


@app.post("/api/categories")
def api_category_create():
    """Body: {zone, parent_id (null for the top of the zone), name}."""
    from smart_home import categories as _categories
    data = request.get_json(silent=True) or {}
    pid = data.get('parent_id')
    if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool)):
        return jsonify({'error': 'parent_id must be a number or null'}), 400
    with _conn() as conn:
        try:
            cid = _categories.create(conn, str(data.get('zone') or ''), pid, str(data.get('name') or ''))
        except _categories.CategoryError as e:
            return jsonify({'error': str(e)}), 400
        return jsonify({'ok': True, 'id': cid}), 201


@app.patch("/api/categories/<int:cid>")
def api_category_update(cid):
    """Body: {name} and/or {parent_id} (null moves it to the top of its zone)."""
    from smart_home import categories as _categories
    data = request.get_json(silent=True) or {}
    pid = data.get('parent_id', ...)
    if pid is not ... and pid is not None and (not isinstance(pid, int) or isinstance(pid, bool)):
        return jsonify({'error': 'parent_id must be a number or null'}), 400
    with _conn() as conn:
        try:
            _categories.update(conn, cid, data.get('name'), pid)
        except _categories.CategoryError as e:
            return jsonify({'error': str(e)}), 400
    return jsonify({'ok': True})


@app.delete("/api/categories/<int:cid>")
def api_category_delete(cid):
    """Its sub-categories and products move up to its parent."""
    from smart_home import categories as _categories
    with _conn() as conn:
        try:
            return jsonify({'ok': True, **_categories.delete(conn, cid)})
        except _categories.CategoryError as e:
            return jsonify({'error': str(e)}), 400


@app.get("/api/receipts/amazon/categories-needed")
def api_receipts_amazon_categories_needed():
    """ASINs of products without Amazon's category path yet (the extension's
    Sync reads it from each product's page)."""
    from smart_home import amazon as _amazon
    with _conn() as conn:
        return jsonify({'asins': _amazon.asins_needing_category(conn)})


@app.post("/api/receipts/amazon/category")
def api_receipts_amazon_category():
    """Body: {asin, path: ["Home & Kitchen", ...]} or {asin, error} when the
    product's page had none."""
    from smart_home import amazon as _amazon
    data = request.get_json(silent=True) or {}
    path = data.get('path')
    if path is not None and not isinstance(path, list):
        return jsonify({'error': 'path must be a list'}), 400
    with _conn() as conn:
        try:
            return jsonify({'ok': True, **_amazon.set_category(conn, data.get('asin'), path, data.get('error'))})
        except _amazon.AmazonError as e:
            return jsonify({'error': str(e)}), 404


@app.get("/api/receipts/<int:rid>")
def api_receipt_detail(rid):
    with _conn() as conn:
        row = conn.execute(f"SELECT {_RECEIPT_COLS} FROM receipts WHERE id=?", (rid,)).fetchone()
        if row is None:
            return jsonify({'error': 'Receipt not found'}), 404
        r = _receipt_json(conn, row)
        if r['email_id'] and r['source'] != 'amazon':
            em = conn.execute("SELECT sender, subject, received_at, body_text FROM email_bills WHERE message_id=?",
                              (r['email_id'],)).fetchone()
            r['email'] = dict(em) if em else None
        # default_quantity/default_unit come from the receipt-item's product and
        # apply when the line has no quantity of its own. product_lines is how
        # many receipt-items (on any receipt) point to that product.
        r['items'] = [dict(i) for i in conn.execute(
            "SELECT i.id, i.description, i.quantity, i.unit, i.total_price, i.category, i.raw_text, i.item_code, "
            "i.name_key, i.product_id, p.name AS product_name, p.quantity AS default_quantity, p.zone, "
            "p.amazon_category, p.category_id, "
            "p.unit AS default_unit, p.subcategory_id, "
            "(SELECT COUNT(*) FROM receipt_items i2 WHERE i2.product_id = i.product_id) AS product_lines, "
            "(SELECT MAX(ph.id) FROM product_photos ph WHERE ph.product_id = i.product_id AND COALESCE(ph.kind, 'front') = 'front') AS photo_id "
            "FROM receipt_items i LEFT JOIN products p ON p.id = i.product_id "
            "WHERE i.receipt_id=? ORDER BY i.position", (rid,)
        ).fetchall()]
        paths = _category_paths(conn)
        r['items'] = [_with_category(_with_amazon_category(i), paths) for i in r['items']]
        # Products on this receipt still without a picture, in receipt order: the
        # app asks for a photo of each one (labelled as printed) right after a scan.
        # Savings/coupon lines (not a positive price) aren't products to photograph.
        needs, seen = [], set()
        if r['status'] == 'done' and r['kind'] == 'receipt':
            for i in r['items']:
                if (i['product_id'] is not None and i['photo_id'] is None and i['product_id'] not in seen
                        and (i['total_price'] or 0) > 0):
                    seen.add(i['product_id'])
                    needs.append({'product_id': i['product_id'], 'raw_text': i['raw_text'] or i['description'],
                                  'description': i['description']})
        r['needs_photos'] = needs
        return jsonify(r)


@app.get("/api/receipts/<int:rid>/image")
def api_receipt_image(rid):
    with _conn() as conn:
        row = conn.execute("SELECT image_path, media_type FROM receipts WHERE id=?", (rid,)).fetchone()
    if row is None:
        return jsonify({'error': 'Receipt not found'}), 404
    if not row['image_path']:
        return jsonify({'error': 'This receipt was entered by hand and has no photo'}), 404
    try:
        with open(row['image_path'], 'rb') as f:
            return Response(f.read(), mimetype=row['media_type'])
    except OSError as e:
        return jsonify({'error': f'Image file missing: {e}'}), 500


@app.get("/api/receipts/<int:rid>/pdf")
def api_receipt_pdf(rid):
    """A bill's PDF, fetched through its email's link (see epe_bill.py)."""
    with _conn() as conn:
        row = conn.execute("SELECT pdf_path FROM receipts WHERE id=?", (rid,)).fetchone()
    if row is None:
        return jsonify({'error': 'Receipt not found'}), 404
    if not row['pdf_path']:
        return jsonify({'error': 'This bill has no PDF'}), 404
    try:
        with open(row['pdf_path'], 'rb') as f:
            return Response(f.read(), mimetype='application/pdf',
                            headers={'Content-Disposition': f'inline; filename="bill-{rid}.pdf"'})
    except OSError as e:
        return jsonify({'error': f'PDF file missing: {e}'}), 500


@app.post("/api/receipts/<int:rid>/retry")
def api_receipt_retry(rid):
    from smart_home import receipts as _receipts
    from smart_home import gmail as _gmail, amazon as _amazon
    with _conn() as conn:
        row = conn.execute("SELECT image_path, email_id, source FROM receipts WHERE id=?", (rid,)).fetchone()
        if row is None:
            return jsonify({'error': 'Receipt not found'}), 404
        if row['source'] == 'amazon':
            if _amazon.is_rereading(row['email_id']):
                return jsonify({'error': 'This email is already being read'}), 409
            conn.execute("UPDATE receipts SET status='processing' WHERE source='amazon' AND email_id=?",
                         (row['email_id'],))
            conn.commit()
            _amazon.reread_in_background(_db_path, row['email_id'])
            return jsonify({'ok': True, 'started': True}), 202
        if row['email_id']:
            conn.execute("UPDATE email_bills SET status='processing', processed_at=? WHERE message_id=?",
                         (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row['email_id']))
            conn.execute("UPDATE receipts SET status='processing' WHERE id=?", (rid,))
            conn.commit()
            _gmail.reread_in_background(_db_path, row['email_id'])
            return jsonify({'ok': True, 'started': True}), 202
        if not row['image_path']:
            return jsonify({'error': 'This receipt was entered by hand; there is no photo to read'}), 409
    if _receipts.is_running(rid):
        return jsonify({'error': 'This receipt is already being processed'}), 409
    _receipts.process_in_background(_db_path, rid)
    return jsonify({'ok': True, 'started': True}), 202


@app.delete("/api/receipts/<int:rid>")
def api_receipt_delete(rid):
    import os
    with _conn() as conn:
        row = conn.execute("SELECT image_path, pdf_path FROM receipts WHERE id=?", (rid,)).fetchone()
        if row is None:
            return jsonify({'error': 'Receipt not found'}), 404
        conn.execute("DELETE FROM receipt_items WHERE receipt_id=?", (rid,))
        conn.execute("DELETE FROM receipts WHERE id=?", (rid,))
        prune_products(conn)
        # The email stays seen, so the next Gmail check doesn't bring it back
        conn.execute("UPDATE email_bills SET status='skipped', reason='Bill deleted by hand', receipt_id=NULL "
                     "WHERE receipt_id=?", (rid,))
    for path in (row['image_path'], row['pdf_path']):
        if not path:
            continue
        try:
            os.remove(path)
        except FileNotFoundError:
            pass  # already gone; the DB rows were the important part
    return jsonify({'ok': True})


def _quantity_fields(data: dict) -> tuple[dict, str | None]:
    """quantity + unit from a request body; both null clears it. Returns (fields, error)."""
    from smart_home import receipts as _receipts
    q, unit = data.get('quantity'), data.get('unit')
    if q in (None, ''):
        return {'quantity': None, 'unit': None}, None
    try:
        q = float(q)
    except (TypeError, ValueError):
        return {}, 'quantity must be a number'
    if q <= 0:
        return {}, 'quantity must be more than zero'
    if unit not in _receipts.UNITS:
        return {}, f'unit must be one of: {", ".join(_receipts.UNITS)}'
    return {'quantity': q, 'unit': unit}, None


def _receipt_item_fields(data: dict, partial: bool) -> tuple[dict, str | None]:
    """Validate item fields from a request body. Returns (fields, error)."""
    from smart_home import receipts as _receipts
    out = {}
    if 'description' in data or not partial:
        desc = (data.get('description') or '').strip()
        if not desc:
            return {}, 'description is required'
        out['description'] = desc
    if 'total_price' in data or not partial:
        try:
            out['total_price'] = round(float(data.get('total_price')), 2)
        except (TypeError, ValueError):
            return {}, 'total_price must be a number'
    if 'quantity' in data or 'unit' in data:
        qty, err = _quantity_fields(data)
        if err:
            return {}, err
        out.update(qty)
    if 'category' in data or not partial:
        category = data.get('category', 'Other' if not partial else None)
        if category not in _receipts.CATEGORIES:
            return {}, f'category must be one of: {", ".join(_receipts.CATEGORIES)}'
        out['category'] = category
    return out, None


def _period_months_field(v) -> tuple[int | None, str | None]:
    """How many months a bill covers, from a request body. 1 or blank is stored as NULL."""
    if v in (None, ''):
        return None, None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None, 'period_months must be a whole number of months'
    if not 1 <= n <= 24:
        return None, 'period_months must be between 1 and 24'
    return (None if n == 1 else n), None


def _bill_money_fields(data: dict) -> tuple[dict, str | None]:
    """unit_price (e.g. a propane bill's price per gallon), lease_fee (an
    annual tank lease), reconnect_fee (a tank reconnection) and tax from a
    bill form; blank clears them."""
    out = {}
    for k, label in (('unit_price', 'Price per unit'), ('lease_fee', 'Lease fee'),
                     ('reconnect_fee', 'Reconnection fee'), ('tax', 'Tax')):
        if k not in data:
            continue
        v = data[k]
        if v in (None, ''):
            out[k] = None
            continue
        try:
            v = float(str(v).replace('$', '').replace(',', ''))
        except (TypeError, ValueError):
            return {}, f'{label} must be a number'
        if v < 0:
            return {}, f'{label} can\'t be negative'
        out[k] = v if k == 'unit_price' else round(v, 2)
    return out, None


@app.patch("/api/receipts/<int:rid>")
def api_receipt_update(rid):
    """Correct the receipt header: merchant, purchase_date, subtotal, tax, total,
    and kind ('receipt' or 'bill'). A bill also has utility and usage_amount +
    usage_unit. Items stay with the receipt when it's switched to a bill
    (they're hidden), so switching back restores them."""
    from smart_home import receipts as _receipts
    data = request.get_json(silent=True) or {}
    fields = {}
    if 'kind' in data:
        if data['kind'] not in ('receipt', 'bill'):
            return jsonify({'error': 'kind must be receipt or bill'}), 400
        fields['kind'] = data['kind']
        if data['kind'] == 'receipt':
            fields.update(utility=None, usage_amount=None, usage_unit=None, unit_price=None, lease_fee=None,
                          reconnect_fee=None)
        elif not data.get('utility'):
            fields['utility'] = 'Other'
    if data.get('utility') is not None:
        if data['utility'] not in _receipts.UTILITIES:
            return jsonify({'error': f'utility must be one of: {", ".join(_receipts.UTILITIES)}'}), 400
        fields['utility'] = data['utility']
    if 'usage_amount' in data or 'usage_unit' in data:
        amount, unit = data.get('usage_amount'), (data.get('usage_unit') or '').strip()
        if amount in (None, ''):
            fields.update(usage_amount=None, usage_unit=None)
        else:
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                return jsonify({'error': 'usage_amount must be a number'}), 400
            if not unit:
                return jsonify({'error': 'Give a unit for the usage, e.g. gal or kWh'}), 400
            fields.update(usage_amount=amount, usage_unit=unit)
    money_fields, err = _bill_money_fields({k: v for k, v in data.items() if k != 'tax'})
    if err:
        return jsonify({'error': err}), 400
    fields.update(money_fields)
    if 'merchant' in data:
        fields['merchant'] = (data['merchant'] or '').strip() or None
    if 'purchase_date' in data:
        d = data['purchase_date']
        if d:
            try:
                datetime.date.fromisoformat(d)
            except (TypeError, ValueError):
                return jsonify({'error': 'purchase_date must be YYYY-MM-DD'}), 400
        fields['purchase_date'] = d or None
    if 'period_months' in data:
        n, err = _period_months_field(data['period_months'])
        if err:
            return jsonify({'error': err}), 400
        fields['period_months'] = n
    for k in ('subtotal', 'tax', 'total'):
        if k in data:
            v = data[k]
            try:
                fields[k] = None if v in (None, '') else round(float(v), 2)
            except (TypeError, ValueError):
                return jsonify({'error': f'{k} must be a number'}), 400
    if not fields:
        return jsonify({'error': 'Nothing to update'}), 400
    with _conn() as conn:
        status = conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()
        if status is None:
            return jsonify({'error': 'Receipt not found'}), 404
        if status['status'] == 'processing':
            return jsonify({'error': 'Wait for the receipt to finish processing before editing'}), 409
        sets = ', '.join(f'{k}=?' for k in fields)
        conn.execute(f"UPDATE receipts SET {sets} WHERE id=?", (*fields.values(), rid))
    return jsonify({'ok': True})


@app.post("/api/receipts/<int:rid>/items")
def api_receipt_item_add(rid):
    fields, err = _receipt_item_fields(request.get_json(silent=True) or {}, partial=False)
    if err:
        return jsonify({'error': err}), 400
    with _conn() as conn:
        row = conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()
        if row is None:
            return jsonify({'error': 'Receipt not found'}), 404
        if row['status'] != 'done':
            return jsonify({'error': 'Items can only be added to a receipt that has been read'}), 409
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM receipt_items WHERE receipt_id=?", (rid,)
        ).fetchone()[0]
        # A hand-added line has no printed text, so it's matched by name
        pid = match_product(conn, None, fields['description'])
        name = conn.execute("SELECT name FROM products WHERE id=?", (pid,)).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO receipt_items (receipt_id, position, description, quantity, unit, total_price, category, "
            "product_id) VALUES (?,?,?,?,?,?,?,?)",
            (rid, pos, name, fields.get('quantity'), fields.get('unit'),
             fields['total_price'], fields['category'], pid),
        )
    return jsonify({'ok': True, 'id': cur.lastrowid, 'product_id': pid}), 201


@app.patch("/api/receipts/items/<int:item_id>")
def api_receipt_item_update(item_id):
    """A receipt-item's description is its product's name, so changing it
    renames the product on every receipt (`renamed` says how many lines)."""
    fields, err = _receipt_item_fields(request.get_json(silent=True) or {}, partial=True)
    if err:
        return jsonify({'error': err}), 400
    if not fields:
        return jsonify({'error': 'Nothing to update'}), 400
    with _conn() as conn:
        row = conn.execute("SELECT product_id, description FROM receipt_items WHERE id=?", (item_id,)).fetchone()
        if row is None:
            return jsonify({'error': 'Item not found'}), 404
        renamed = 0
        desc = fields.pop('description', None)
        if desc is not None and desc != row['description']:
            if row['product_id'] is None:
                fields['description'] = desc
            else:
                renamed = _rename_product(conn, row['product_id'], desc)
        if fields:
            sets = ', '.join(f'{k}=?' for k in fields)
            conn.execute(f"UPDATE receipt_items SET {sets} WHERE id=?", (*fields.values(), item_id))
    return jsonify({'ok': True, 'renamed': renamed})


def _rename_product(conn: sqlite3.Connection, pid: int, name: str) -> int:
    """Rename a product and every receipt-item pointing to it. Returns how many lines."""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE products SET name=?, updated_at=? WHERE id=?", (name, now, pid))
    return conn.execute("UPDATE receipt_items SET description=? WHERE product_id=?", (name, pid)).rowcount


@app.post("/api/receipts/items/<int:item_id>/product")
def api_receipt_item_set_product(item_id):
    """Change which product a receipt-item describes. Body: {product_id} for
    an existing product, or {new: true, name} to make a new one. A line with
    printed text moves together with every other receipt-item printed the same
    way (they're the same product), and future receipts follow. A product left
    with nothing pointing to it is deleted."""
    data = request.get_json(silent=True) or {}
    with _conn() as conn:
        item = conn.execute("SELECT name_key, product_id FROM receipt_items WHERE id=?", (item_id,)).fetchone()
        if item is None:
            return jsonify({'error': 'Item not found'}), 404
        if data.get('new'):
            name = (data.get('name') or '').strip()
            if not name:
                return jsonify({'error': 'Give the new product a name'}), 400
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            pid = conn.execute("INSERT INTO products (name, created_at, updated_at) VALUES (?,?,?)",
                               (name, now, now)).lastrowid
        else:
            pid = data.get('product_id')
            if not isinstance(pid, int):
                return jsonify({'error': 'product_id (a number) or new is required'}), 400
            if conn.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone() is None:
                return jsonify({'error': 'Product not found'}), 404
        name = conn.execute("SELECT name FROM products WHERE id=?", (pid,)).fetchone()[0]
        if item['name_key']:
            conn.execute("INSERT OR REPLACE INTO product_keys (name_key, product_id) VALUES (?,?)",
                         (item['name_key'], pid))
            moved = conn.execute("UPDATE receipt_items SET product_id=?, description=? WHERE name_key=?",
                                 (pid, name, item['name_key'])).rowcount
        else:
            moved = conn.execute("UPDATE receipt_items SET product_id=?, description=? WHERE id=?",
                                 (pid, name, item_id)).rowcount
        old = item['product_id']
        # A product merged away entirely takes its photos (and nutrition facts)
        # along, except its pictures (front photos) when the product it merged
        # into already has one: those are left without a product (to reassign
        # on the Product Photos page) rather than covering that picture.
        if old is not None and old != pid and not conn.execute(
                "SELECT 1 FROM receipt_items WHERE product_id=? UNION SELECT 1 FROM product_keys WHERE product_id=?",
                (old, old)).fetchone():
            front = "COALESCE(kind, 'front') = 'front'"
            if conn.execute(f"SELECT 1 FROM product_photos WHERE product_id=? AND {front}", (pid,)).fetchone():
                conn.execute("UPDATE product_photos SET product_id=NULL, match_source=NULL, status='unmatched' "
                             f"WHERE product_id=? AND {front}", (old,))
            conn.execute("UPDATE product_photos SET product_id=? WHERE product_id=?", (pid, old))
            conn.execute("UPDATE OR IGNORE product_nutrition SET product_id=? WHERE product_id=?", (pid, old))
            conn.execute("DELETE FROM product_nutrition WHERE product_id=?", (old,))
            conn.execute("UPDATE OR IGNORE product_labels SET product_id=? WHERE product_id=?", (pid, old))
            conn.execute("DELETE FROM product_labels WHERE product_id=?", (old,))
        prune_products(conn)
    return jsonify({'ok': True, 'product_id': pid, 'moved': moved})


@app.get("/api/products")
def api_products():
    """Every product, with the stores and printed lines that point to it.
    category is the one most of its receipt lines are in."""
    day = "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10))"
    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT p.id, p.name, p.quantity, p.unit, p.count AS package_count, p.storage, p.subcategory_id, p.zone, p.amazon_category, p.category_id, COUNT(i.id) AS times_bought, MAX({day}) AS last_bought,
                   (SELECT i4.category FROM receipt_items i4 WHERE i4.product_id = p.id
                    GROUP BY i4.category ORDER BY COUNT(*) DESC, MAX(i4.id) DESC LIMIT 1) AS category,
                   (SELECT MAX(ph.id) FROM product_photos ph WHERE ph.product_id = p.id AND COALESCE(ph.kind, 'front') = 'front') AS photo_id,
                   (SELECT COUNT(*) FROM product_photos ph WHERE ph.product_id = p.id) AS n_photos,
                   EXISTS (SELECT 1 FROM product_nutrition n WHERE n.product_id = p.id) AS has_nutrition,
                   (SELECT ROUND(i2.total_price / CASE WHEN i2.unit = 'ea' AND i2.quantity > 0 THEN i2.quantity ELSE 1 END, 2) FROM receipt_items i2 WHERE i2.product_id = p.id
                    ORDER BY i2.id DESC LIMIT 1) AS last_price,
                   GROUP_CONCAT(DISTINCT r.merchant) AS merchants,
                   (SELECT GROUP_CONCAT(t, ' | ') FROM (SELECT DISTINCT TRIM(COALESCE(i3.raw_text, '') || ' ' ||
                        COALESCE(i3.item_code, '')) AS t FROM receipt_items i3
                        WHERE i3.product_id = p.id AND (i3.raw_text IS NOT NULL OR i3.item_code IS NOT NULL))) AS printed
            FROM products p
            LEFT JOIN receipt_items i ON i.product_id = p.id
            LEFT JOIN receipts r ON r.id = i.receipt_id
            GROUP BY p.id
            ORDER BY p.name COLLATE NOCASE
        """).fetchall()
        paths = _category_paths(conn)
    return jsonify({'products': [_with_category(_with_amazon_category(dict(r)), paths) for r in rows]})


def _category_paths(conn) -> dict[int, list[str]]:
    from smart_home import categories as _categories
    return {c['id']: c['path'] for c in _categories.all_categories(conn)}


def _with_category(p: dict, paths: dict[int, list[str]]) -> dict:
    """category_path: the names from the top of the zone down to the product's category."""
    p['category_path'] = paths.get(p.get('category_id')) or []
    return p


def _zone_names() -> list[str]:
    """Zones products can be sorted into (the /zones zones, but not running water)."""
    from smart_home import receipts as _receipts
    with _conn() as conn:
        return _receipts.zones(conn)


def _with_amazon_category(p: dict) -> dict:
    """amazon_category (stored as JSON) as a list, plus the sub-category taken from it."""
    from smart_home import receipts as _receipts
    try:
        path = json.loads(p.get('amazon_category') or 'null')
    except json.JSONDecodeError:
        path = None
    p['amazon_category'] = path
    p['amazon_subcategory'] = _receipts.amazon_subcategory(path)
    return p


@app.patch("/api/products/<int:pid>")
def api_product_update(pid):
    """Update a product: `name` (renames every receipt-item pointing to it)
    and/or `quantity` + `unit` (null clears it), the amount in one purchase,
    and/or `count` (items per package) and/or `storage`, and/or `label_type`
    ('fixed' or 'variable', see db.py), and/or `brand`,
    `size_text`, `upc`, `other_text` (empty clears them),
    and/or `subcategory_id` (null clears it), and/or `category_id` (a
    category, which also sets the zone; null clears it), and/or `zone` (a zone's name,
    "none" for no zone, null for not sorted yet)."""
    data = request.get_json(silent=True) or {}
    fields = {}
    if 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'A product needs a name'}), 400
        fields['name'] = name
    if 'quantity' in data or 'unit' in data:
        qty, err = _quantity_fields(data)
        if err:
            return jsonify({'error': err}), 400
        fields.update(qty)
    if 'count' in data:
        c = data['count']
        if c in (None, ''):
            fields['count'] = None
        else:
            try:
                f = float(c)
            except (TypeError, ValueError):
                return jsonify({'error': 'Items per package must be a whole number'}), 400
            if f != int(f) or f <= 0:
                return jsonify({'error': 'Items per package must be a whole number more than zero'}), 400
            fields['count'] = int(f)
    if 'storage' in data:
        from smart_home import product_photos as _photos
        st = data['storage'] or None
        if st is not None and st not in _photos.STORAGE:
            return jsonify({'error': f'storage must be one of: {", ".join(_photos.STORAGE)}'}), 400
        fields['storage'] = st
    if 'label_type' in data:
        if data['label_type'] not in ('fixed', 'variable', None):
            return jsonify({'error': 'label_type must be "fixed", "variable" or null'}), 400
        fields['label_type'] = data['label_type']
    for k in ('brand', 'size_text', 'upc', 'other_text'):
        if k in data:
            # '' (not null) so a cleared value isn't filled back in from the photo's reading
            v = str(data[k] or '').strip()
            if k == 'upc' and v and not v.isdigit():
                return jsonify({'error': 'UPC must be digits only'}), 400
            fields[k] = v
    if 'subcategory_id' in data:
        sid = data['subcategory_id']
        if sid is not None and (not isinstance(sid, int) or isinstance(sid, bool)):
            return jsonify({'error': 'subcategory_id must be a number or null'}), 400
        fields['subcategory_id'] = sid
    if 'category_id' in data:
        cid = data['category_id']
        if cid is not None and (not isinstance(cid, int) or isinstance(cid, bool)):
            return jsonify({'error': 'category_id must be a number or null'}), 400
    if 'zone' in data:
        from smart_home import receipts as _receipts
        zone = data['zone']
        names = _zone_names()
        if zone is not None and zone not in names + [_receipts.NO_ZONE]:
            return jsonify({'error': f'zone must be one of: {", ".join(names)}, '
                                     f'"{_receipts.NO_ZONE}" or null'}), 400
        fields['zone'] = zone
    if not fields and 'category_id' not in data:
        return jsonify({'error': 'Nothing to update'}), 400
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone() is None:
            return jsonify({'error': 'Product not found'}), 404
        from smart_home import categories as _categories
        if 'zone' in fields:
            # A category from another zone no longer applies
            conn.execute("UPDATE products SET category_id=NULL WHERE id=? AND category_id IN "
                         "(SELECT id FROM categories WHERE zone IS NOT ?)", (pid, fields['zone']))
        if 'category_id' in data:
            try:
                _categories.set_product(conn, pid, data['category_id'])
            except _categories.CategoryError as e:
                return jsonify({'error': str(e)}), 404
        if fields.get('subcategory_id') is not None and conn.execute(
                "SELECT 1 FROM subcategories WHERE id=?", (fields['subcategory_id'],)).fetchone() is None:
            return jsonify({'error': 'Sub-category not found'}), 404
        renamed = _rename_product(conn, pid, fields.pop('name')) if 'name' in fields else 0
        if fields:
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            sets = ', '.join(f'{k}=?' for k in fields)
            conn.execute(f"UPDATE products SET {sets}, updated_at=? WHERE id=?", (*fields.values(), now, pid))
    return jsonify({'ok': True, 'renamed': renamed})


@app.delete("/api/receipts/items/<int:item_id>")
def api_receipt_item_delete(item_id):
    with _conn() as conn:
        cur = conn.execute("DELETE FROM receipt_items WHERE id=?", (item_id,))
        if cur.rowcount == 0:
            return jsonify({'error': 'Item not found'}), 404
        prune_products(conn)
    return jsonify({'ok': True})


_RECEIPTS_COMMON_CSS = """
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; letter-spacing: -.02em; }
    .nav { margin-bottom: 1.2rem; font-size: .85rem; }
    .nav a { color: #2e7dd4; text-decoration: none; margin-right: 1rem; }
    .nav a:hover { text-decoration: underline; }
    .card { background: #fff; border-radius: 12px; padding: 1.2rem 1.4rem; margin-bottom: 1.2rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .card h2 { font-size: .8rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: .9rem; }
    table { width: 100%; border-collapse: collapse; font-size: .9rem; }
    th { text-align: left; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; padding: .5rem .6rem; border-bottom: 1px solid #e8eef4; white-space: nowrap; }
    td { padding: .5rem .6rem; border-bottom: 1px solid #f0f4f8; vertical-align: middle; }
    tr:last-child td { border-bottom: none; }
    .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .muted { color: #7a90a8; font-size: .82rem; }
    .err { color: #b00; }
    .warn { background: #fff4e5; border: 1px solid #f5c27a; color: #8a4b00; border-radius: 8px; padding: .7rem 1rem; margin-bottom: 1.2rem; font-size: .9rem; }
    .btn { background: #2e7dd4; color: #fff; border: none; border-radius: 6px; padding: .4rem .9rem; cursor: pointer; font-size: .85rem; }
    .btn:disabled { background: #aabbc8; cursor: default; }
    .btn.secondary { background: #fff; color: #4a6080; border: 1px solid #d0dce8; }
    .btn.danger { background: #fff; color: #b00; border: 1px solid #e8b4b4; }
    input[type=text], input[type=number], input[type=date], select { padding: .35rem .5rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .88rem; font-family: inherit; background: #fff; }
    input.dirty, select.dirty { border-color: #e07820; }
"""

_RECEIPTS_COMMON_JS = """
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\\u26a0 ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  const r = await fetch(url, opts);
  let data = null;
  try { data = await r.json(); } catch (e) { /* non-JSON error body; reported below */ }
  if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status} ${r.statusText}`);
  return data;
}
function sendJSON(url, method, body) {
  return fetchJSON(url, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function money(v) {
  return v == null ? '\\u2014' : (v < 0 ? '-$' : '$') + Math.abs(v).toFixed(2);
}
"""

_RECEIPTS_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Receipts &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <style>__COMMON_CSS__
    .periods { display: flex; gap: .4rem; flex-wrap: wrap; margin-bottom: 1rem; }
    .periods button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; }
    .periods button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .grand { font-size: 2rem; font-weight: 700; font-variant-numeric: tabular-nums; }
    .layout { display: grid; grid-template-columns: minmax(0, 2fr) minmax(16rem, 1fr); gap: 1.2rem; align-items: start; }
    @media (max-width: 800px) { .layout { grid-template-columns: 1fr; } }
    .swatch { display: inline-block; width: .7rem; height: .7rem; border-radius: 2px; margin-right: .5rem; vertical-align: middle; }
    tr.receipt { cursor: pointer; }
    tr.receipt:hover td { background: #f7fafc; }
    .badge { font-size: .75rem; padding: .1rem .5rem; border-radius: 999px; white-space: nowrap; }
    .badge.processing { background: #e8f1fb; color: #2e7dd4; }
    .badge.error { background: #fdeaea; color: #b00; }
    .badge.mismatch { background: #fff4e5; color: #8a4b00; }
  </style>
</head>
<body>
  <h1>Receipts</h1>
  <div class="nav"><a href="/receipts/items">Products &rarr;</a><a href="/receipts/sort">Sort into zones &rarr;</a><a href="/receipts/new">+ Add receipt by hand</a>
    <a href="#" id="upload-link">+ Upload photos or screenshots</a><input type="file" id="upload" accept="image/jpeg,image/png,image/webp" multiple hidden></div>
  <div id="upload-status" class="muted" style="margin:-.4rem 0 .8rem"></div>
  <div class="periods" id="periods">
    <button data-months="1" class="active">This month</button>
    <button data-months="3">3 months</button>
    <button data-months="6">6 months</button>
    <button data-months="12">12 months</button>
    <button data-months="120">All</button>
  </div>
  <div class="layout">
    <div>
      <div class="card">
        <h2>Spending</h2>
        <div class="grand" id="grand">&hellip;</div>
        <div class="muted" id="n-receipts"></div>
        <div id="chart-wrap" style="margin-top:1rem;display:none"><canvas id="chart" height="110"></canvas></div>
      </div>
      <div class="card">
        <h2>Receipts</h2>
        <table>
          <thead><tr><th>Date</th><th>Store</th><th class="num">Items</th><th class="num">Total</th><th></th></tr></thead>
          <tbody id="receipts"><tr><td colspan="5" class="muted">Loading&hellip;</td></tr></tbody>
        </table>
      </div>
    </div>
    <div>
      <div class="card">
        <h2>By zone</h2>
        <table><tbody id="totals"></tbody></table>
        <div class="muted" id="sort-link" style="margin-top:.6rem"></div>
      </div>
      <div class="card">
        <h2>Amazon orders</h2>
        <div id="amazon-status" class="muted">Loading&hellip;</div>
        <div class="actions" style="margin-top:.6rem"><button class="btn secondary" id="amazon-scan">Check emails now</button></div>
        <p class="muted" style="margin:.9rem 0 .4rem">The newer emails don&rsquo;t list the items. For every item, request
          Amazon&rsquo;s data export (Account &rarr; Request Your Data &rarr; Your Orders) and upload the zip it sends.</p>
        <div class="actions"><button class="btn secondary" id="amazon-export-btn">Upload Amazon export</button>
          <input type="file" id="amazon-export" accept=".zip,.csv,application/zip,text/csv" hidden></div>
        <div id="amazon-export-status" class="muted" style="margin-top:.5rem"></div>
      </div>
    </div>
  </div>
<script>__COMMON_JS__
const COLORS = ['#2e7dd4','#e07820','#2db37a','#9b59b6','#e74c3c','#1abc9c','#f39c12','#34495e',
                '#d35400','#16a085','#8e44ad','#c0392b','#27ae60','#7f8c8d','#f1c40f','#2c3e50','#e84393'];
let months = 1, chart = null, pollTimer = null, categoryOrder = [];

function colorFor(cat) {
  let i = categoryOrder.indexOf(cat);
  if (i < 0) { categoryOrder.push(cat); i = categoryOrder.length - 1; }
  return COLORS[i % COLORS.length];
}

function renderSummary(s) {
  document.getElementById('grand').textContent = money(s.grand_total);
  document.getElementById('n-receipts').textContent =
    `${s.n_receipts} receipt${s.n_receipts === 1 ? '' : 's'} since ${s.start}`;
  document.getElementById('totals').innerHTML = s.totals.length ? s.totals.map(t => `<tr>
      <td><span class="swatch" style="background:${colorFor(t.category)}"></span>${esc(t.category)}</td>
      <td class="num muted">${s.grand_total > 0 ? Math.round(t.amount / s.grand_total * 100) + '%' : ''}</td>
      <td class="num">${money(t.amount)}</td></tr>`).join('')
    : '<tr><td class="muted">Nothing spent in this period.</td></tr>';

  const monthsSeen = [...new Set(s.rows.map(r => r.month))].sort();
  const wrap = document.getElementById('chart-wrap');
  if (monthsSeen.length < 2) { wrap.style.display = 'none'; return; }
  wrap.style.display = '';
  const cats = s.totals.map(t => t.category);
  const datasets = cats.map(cat => ({
    label: cat, backgroundColor: colorFor(cat),
    data: monthsSeen.map(m => (s.rows.find(r => r.month === m && r.category === cat) || {}).amount || 0),
  }));
  const labels = monthsSeen.map(m => new Date(m + '-15').toLocaleDateString(undefined, {month: 'short', year: 'numeric'}));
  if (chart) chart.destroy();
  chart = new Chart(document.getElementById('chart'), {
    type: 'bar', data: {labels, datasets},
    options: {
      animation: false,
      plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } },
                 tooltip: { callbacks: { label: ctx => ` ${ctx.dataset.label}: ${money(ctx.raw)}` } } },
      scales: { x: { stacked: true, grid: { display: false } },
                y: { stacked: true, ticks: { callback: v => '$' + v } } },
    },
  });
}

function renderReceipts(list) {
  const tbody = document.getElementById('receipts');
  if (!list.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="muted">No receipts yet. Take a photo of one in the app, or upload photos or screenshots here (you can also paste or drop them on the page).</td></tr>';
    return;
  }
  tbody.innerHTML = list.map(r => {
    let badge = '';
    if (r.status === 'processing') badge = '<span class="badge processing">Reading&hellip;</span>';
    else if (r.status === 'error') badge = `<span class="badge error" title="${esc(r.error)}">Couldn\\u2019t read</span>`;
    else if (r.mismatch != null) badge = `<span class="badge mismatch" title="Items + tax are off from the total by ${money(r.mismatch)}">Doesn\\u2019t add up</span>`;
    return `<tr class="receipt" data-id="${r.id}">
      <td>${esc(r.purchase_date || r.uploaded_at.slice(0, 10))}</td>
      <td>${esc(r.merchant || (r.status === 'done' ? 'Unknown store' : ''))}
          ${r.status === 'error' ? `<div class="muted err">${esc(r.error)}</div>` : ''}</td>
      <td class="num">${r.status === 'done' ? r.n_items : ''}</td>
      <td class="num">${r.status === 'done' ? money(r.total) : ''}</td>
      <td>${badge}</td></tr>`;
  }).join('');
}

// Upload receipt photos or screenshots (e.g. an online order page): pick
// files, paste a screenshot, or drop files on the page. Each is read like a
// photo from the app.
async function uploadFiles(files) {
  const status = document.getElementById('upload-status');
  const images = [...files].filter(f => ['image/jpeg', 'image/png', 'image/webp'].includes(f.type));
  if (!images.length) { status.className = 'err'; status.textContent = 'Only JPEG, PNG or WebP images can be read.'; return; }
  const failed = [];
  for (let i = 0; i < images.length; i++) {
    status.className = 'muted';
    status.textContent = `Uploading ${i + 1} of ${images.length}\\u2026`;
    try {
      const resp = await fetch('/api/receipts', {method: 'POST', headers: {'Content-Type': images[i].type}, body: images[i]});
      if (!resp.ok) {
        let msg = `HTTP ${resp.status}`;
        try { msg = (await resp.json()).error || msg; } catch (_) {}
        throw new Error(msg);
      }
    } catch (e) {
      failed.push(`${images[i].name || 'pasted image'}: ${e.message}`);
    }
  }
  const ok = images.length - failed.length;
  status.className = failed.length ? 'err' : 'muted';
  status.textContent = (ok ? `Uploaded ${ok}; reading ${ok === 1 ? 'it' : 'them'} now.` : '')
    + (failed.length ? ` Failed: ${failed.join('; ')}` : '');
  load();
}
document.getElementById('upload-link').addEventListener('click', e => { e.preventDefault(); document.getElementById('upload').click(); });
document.getElementById('upload').addEventListener('change', e => { uploadFiles(e.target.files); e.target.value = ''; });
document.addEventListener('paste', e => {
  if (e.target.closest && e.target.closest('input, textarea')) return;
  const files = [...(e.clipboardData?.files || [])];
  if (files.length) { e.preventDefault(); uploadFiles(files); }
});
document.addEventListener('dragover', e => e.preventDefault());
document.addEventListener('drop', e => {
  e.preventDefault();
  if (e.dataTransfer?.files?.length) uploadFiles(e.dataTransfer.files);
});

async function load() {
  clearTimeout(pollTimer);
  try {
    const [s, r, p] = await Promise.all([
      fetchJSON(`/api/receipts/summary?months=${months}`),
      fetchJSON('/api/receipts?kind=receipt'),
      fetchJSON('/api/products'),
    ]);
    clearNetworkError();
    renderSummary(s);
    const unsorted = p.products.filter(x => x.zone == null && x.times_bought > 0).length;
    document.getElementById('sort-link').innerHTML = unsorted
      ? `<a href="/receipts/sort">${unsorted} product${unsorted === 1 ? '' : 's'} not sorted into a zone yet &rarr;</a>`
      : 'Every product is sorted into a zone.';
    renderReceipts(r.receipts);
    // Refresh while a receipt is still being read so it flips to done/error by itself
    if (r.receipts.some(x => x.status === 'processing')) pollTimer = setTimeout(load, 3000);
  } catch (e) {
    showNetworkError(`Could not load receipts: ${e.message}`);
  }
}

// Amazon order confirmations are read from the email archive after each sync
let amazonTimer = null;
async function loadAmazon() {
  const el = document.getElementById('amazon-status');
  let d;
  try {
    d = await fetchJSON('/api/receipts/amazon');
  } catch (e) {
    el.innerHTML = `<span class="err">Could not load the Amazon email status: ${esc(e.message)}</span>`;
    return;
  }
  const s = d.last_scan;
  let html = `Read from Amazon\\u2019s order confirmation emails in the <a href="/email-archive">email archive</a>. `
    + `${d.n_imported} email${d.n_imported === 1 ? '' : 's'} imported`
    + (s ? `; last checked ${esc(s.ts)}.` : '; not checked yet.');
  if (s && !s.ok) html += `<div class="err">The last check failed: ${esc(s.error)}</div>`;
  if (d.errors.length) html += `<div class="err" style="margin-top:.4rem">Couldn\\u2019t read ${d.errors.length} (tried again at each check):</div><ul>`
    + d.errors.map(x => `<li><a href="/email-archive/${encodeURIComponent(x.message_id)}">${esc(x.received_at.slice(0, 10))}</a>: <span class="err">${esc(x.reason || '')}</span></li>`).join('') + '</ul>';
  if (d.scanning) html = 'Checking for new Amazon order emails\\u2026 ' + html;
  if ((d.to_correct || []).length) html += `<div class="err" style="margin-top:.6rem">${d.to_correct.length} receipt${d.to_correct.length === 1 ? ' has' : 's have'} cancelled items Amazon\\u2019s email didn\\u2019t give prices for. `
    + `Open each order on amazon.com with the Smart Home extension installed to correct it:</div><ul>`
    + d.to_correct.map(x => `<li><a href="/receipts/${x.receipt_id}">${esc(x.purchase_date || '')} ${money(x.total)}</a>`
      + x.orders.map(o => ` \\u00b7 <a href="https://www.amazon.com/your-orders/order-details?orderID=${encodeURIComponent(o)}" target="_blank">order ${esc(o)} on Amazon</a>`).join('') + '</li>').join('') + '</ul>';
  const ext = d.extension || [];
  if (ext.length) {
    const word = {filled: 'filled in', created: 'added', already: 'already had its items', error: 'couldn\\u2019t be read'};
    html += `<div style="margin-top:.6rem">From the Chrome extension:</div><ul>` + ext.slice(0, 8).map(x =>
      `<li class="${x.outcome === 'error' ? 'err' : ''}">${esc(x.ts)}: ${x.receipt_id ? `<a href="/receipts/${x.receipt_id}">` : ''}${esc(x.order_id || 'receipt ' + x.receipt_id)}${x.receipt_id ? '</a>' : ''} ${esc(word[x.outcome] || x.outcome)}${x.error ? ': ' + esc(x.error) : ''}</li>`).join('') + '</ul>';
  }
  el.innerHTML = html;
  document.getElementById('amazon-scan').disabled = d.scanning;
  renderAmazonExport(d);
  clearTimeout(amazonTimer);
  if (d.scanning || d.importing_export) amazonTimer = setTimeout(() => { loadAmazon(); load(); }, 4000);
}
function renderAmazonExport(d) {
  const el = document.getElementById('amazon-export-status');
  document.getElementById('amazon-export-btn').disabled = d.importing_export;
  if (d.importing_export) { el.className = 'muted'; el.textContent = 'Importing the export\\u2026 (the model picks each item\\u2019s category, so this can take a few minutes)'; return; }
  const x = d.last_export;
  if (!x) { el.textContent = ''; return; }
  if (!x.ok) { el.className = 'err'; el.textContent = `The export from ${x.ts} couldn\\u2019t be imported: ${x.error}`; return; }
  el.className = 'muted';
  const parts = [`${x.n_updated} receipt${x.n_updated === 1 ? '' : 's'} filled in`, `${x.n_created} added`];
  if (x.n_already) parts.push(`${x.n_already} already filled in from an earlier export (left as they are)`);
  if (x.n_old) parts.push(`${x.n_old} orders before 2025 skipped`);
  if (x.n_cancelled) parts.push(`${x.n_cancelled} cancelled items skipped`);
  let html = `Last export (${esc(x.filename || 'upload')}, ${esc(x.ts)}): ${parts.join(', ')}.`;
  if (x.errors.length) html += `<div class="err" style="margin-top:.3rem">${x.errors.length} couldn\\u2019t be filled in:</div><ul>`
    + x.errors.map(e => `<li>${e.receipt_id ? `<a href="/receipts/${e.receipt_id}">` : ''}${esc(e.orders.join(', '))}${e.receipt_id ? '</a>' : ''}: <span class="err">${esc(e.error)}</span></li>`).join('') + '</ul>';
  el.innerHTML = html;
}
document.getElementById('amazon-export-btn').addEventListener('click', () => document.getElementById('amazon-export').click());
document.getElementById('amazon-export').addEventListener('change', async e => {
  const f = e.target.files[0];
  e.target.value = '';
  if (!f) return;
  const el = document.getElementById('amazon-export-status');
  el.className = 'muted'; el.textContent = `Uploading ${f.name}\\u2026`;
  try {
    const resp = await fetch(`/api/receipts/amazon/export?filename=${encodeURIComponent(f.name)}`,
                             {method: 'POST', headers: {'Content-Type': 'application/octet-stream'}, body: f});
    if (!resp.ok) {
      let msg = resp.status === 413 ? 'the file is too big to upload. Unzip it and upload just the order history spreadsheet (the .csv with \\u201cOrderHistory\\u201d in its name).' : `HTTP ${resp.status}`;
      try { msg = (await resp.json()).error || msg; } catch (_) {}
      throw new Error(msg);
    }
  } catch (err) {
    el.className = 'err'; el.textContent = `Could not upload ${f.name}: ${err.message}`;
    return;
  }
  loadAmazon();
});
document.getElementById('amazon-scan').addEventListener('click', async () => {
  const btn = document.getElementById('amazon-scan');
  btn.disabled = true;
  try {
    await fetchJSON('/api/receipts/amazon/scan', {method: 'POST'});
  } catch (e) {
    showNetworkError(`Could not check Amazon emails: ${e.message}`);
  }
  loadAmazon();
});
loadAmazon();

document.getElementById('periods').addEventListener('click', e => {
  const b = e.target.closest('button[data-months]');
  if (!b) return;
  months = +b.dataset.months;
  document.querySelectorAll('#periods button').forEach(x => x.classList.toggle('active', x === b));
  load();
});
document.getElementById('receipts').addEventListener('click', e => {
  const tr = e.target.closest('tr.receipt');
  if (tr) location.href = `/receipts/${tr.dataset.id}`;
});
load();
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


_RECEIPT_DETAIL_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Receipt &mdash; Smart Home</title>
  <style>__COMMON_CSS__
    .layout { display: grid; grid-template-columns: minmax(0, 3fr) minmax(16rem, 2fr); gap: 1.2rem; align-items: start; }
    @media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
    .photo { position: sticky; top: 1rem; }
    .photo img { width: 100%; border-radius: 8px; display: block; cursor: zoom-in; }
    .header-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(10rem, 1fr)); gap: .8rem; margin-bottom: 1rem; }
    .header-grid label { display: block; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; margin-bottom: .25rem; }
    .header-grid input { width: 100%; }
    .actions { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }
    td input[data-f=description] { width: 100%; min-width: 14rem; }
    td input.qty { width: 4.5rem; }
    td select.unit { margin-left: .25rem; }
    .qty-cell { white-space: nowrap; }
    .unit-price { font-size: .74rem; color: #7a90a8; margin-top: .2rem; }
    td input.price { width: 6rem; text-align: right; }
    .printed { font-family: ui-monospace, Menlo, monospace; font-size: .76rem; color: #7a90a8; margin-top: .2rem; }
    .row-status { font-size: .75rem; white-space: nowrap; }
    .sub-cell select, .sub-cell input { display: block; margin-top: .3rem; font-size: .8rem; width: 100%; }
    .row-status.ok { color: #2db37a; }
    .icon-btn { background: none; border: none; color: #b0bccb; cursor: pointer; font-size: 1.1rem; padding: 0 .3rem; }
    .icon-btn:hover { color: #b00; }
    tfoot td { font-weight: 600; border-top: 1px solid #e8eef4; }
    .link-btn { background: none; border: none; color: #2e7dd4; cursor: pointer; font-size: .76rem; padding: 0; margin-top: .25rem; font-family: inherit; }
    .link-btn:hover { text-decoration: underline; }
    .shared { font-size: .74rem; color: #7a90a8; margin-left: .5rem; }
    dialog#product-dialog { border: none; border-radius: 12px; padding: 1.2rem 1.4rem; width: min(40rem, calc(100vw - 2rem));
      box-shadow: 0 8px 32px rgba(0,0,0,.25); }
    dialog#product-dialog::backdrop { background: rgba(20,30,45,.4); }
    #product-dialog h2 { font-size: 1rem; margin-bottom: .3rem; }
    #product-dialog .printed { margin-bottom: .7rem; }
    #product-search { width: 100%; margin-bottom: .6rem; }
    .product-list { max-height: 60vh; overflow-y: auto; border: 1px solid #e8eef4; border-radius: 8px; }
    .product-opt { padding: .55rem .8rem; border-bottom: 1px solid #f0f4f8; cursor: pointer; }
    .product-opt:last-child { border-bottom: none; }
    .product-opt:hover { background: #f0f6fd; }
    .product-opt.current { background: #eef7f1; cursor: default; }
    .product-opt .meta { font-size: .76rem; color: #7a90a8; margin-top: .15rem; }
    .product-opt.new { color: #2e7dd4; font-weight: 600; }
    .product-opt[data-pid] { display: flex; gap: .7rem; align-items: center; }
    .product-opt .thumb { width: 40px; height: 40px; object-fit: cover; border-radius: 6px; flex: none; background: #f0f4f8; }
    .thumb-cell { width: 52px; }
    .thumb-cell .thumb { width: 44px; height: 44px; object-fit: cover; border-radius: 6px; display: block; background: #f0f4f8; }
    .thumb-cell .no-thumb { width: 44px; height: 44px; border-radius: 6px; border: 1px dashed #d0dce8; }
      .prod-link { color: #1a2535; font-weight: 600; text-decoration: none; }
    .prod-link:hover { color: #2e7dd4; text-decoration: underline; }
  </style>
</head>
<body>
  <h1 id="title">Receipt</h1>
  <div class="nav"><a href="/receipts/items">Products</a></div>
  <div id="banners"></div>
  <div class="layout">
    <div>
      <div class="card" id="header-card">
        <h2>Receipt</h2>
        <div class="header-grid">
          <div><label for="kind" title="Change to Utility bill if this is a water, electricity, propane, internet... bill">Type</label><select id="kind"><option value="receipt">Store receipt</option><option value="bill">Utility bill</option></select></div>
          <div><label for="merchant">Store</label><input type="text" id="merchant"></div>
          <div><label for="purchase_date">Date</label><input type="date" id="purchase_date"></div>
          <div><label for="subtotal">Subtotal</label><input type="text" id="subtotal" inputmode="decimal"></div>
          <div><label for="tax">Tax</label><input type="text" id="tax" inputmode="decimal"></div>
          <div><label for="total">Total</label><input type="text" id="total" inputmode="decimal"></div>
        </div>
        <div class="actions">
          <button class="btn" id="save-header" disabled>Save</button>
          <span id="header-status" class="muted"></span>
        </div>
        <div class="muted" id="notes" style="margin-top:.8rem"></div>
      </div>
      <div class="card" id="items-card">
        <h2>Items</h2>
        <table>
          <thead><tr><th></th><th title="The product this line describes. Its name comes from a photo of the product (Product Photos page).">Product</th><th title="Amount bought on this line. Leave empty to use the product&rsquo;s default from the Products page.">Quantity</th><th class="num">Price</th><th title="Where the product goes (applies on every receipt it&rsquo;s on), and its Amazon category">Zone</th><th></th><th></th></tr></thead>
          <tbody id="items"></tbody>
          <tfoot><tr><td></td><td>Items total</td><td></td><td class="num" id="items-sum"></td><td colspan="3"></td></tr></tfoot>
        </table>
        <div class="actions" style="margin-top:.9rem">
          <button class="btn secondary" id="add-item">+ Add item</button>
          <span class="muted">Changes save when you leave a field. Enter discounts as a negative price.</span>
        </div>
      </div>
      <div class="card">
        <div class="actions" id="retry-row">
          <button class="btn secondary" id="retry">Read again</button>
          <span class="muted" id="retry-note">Re-reads the photo and replaces all items and edits.</span>
        </div>
        <div class="actions" style="margin-top:.8rem">
          <button class="btn danger" id="delete">Delete receipt</button>
        </div>
      </div>
    </div>
    <div class="card photo">
      <h2 id="photo-title">Photo</h2>
      <a id="photo-link" target="_blank"><img id="photo" alt="Receipt photo"></a>
      <div class="muted err" id="photo-error"></div>
      <div id="email-link" style="display:none"></div>
    </div>
  </div>
  <dialog id="product-dialog">
    <h2>Change product</h2>
    <div class="printed" id="product-dialog-line"></div>
    <input type="search" id="product-search" placeholder="Search products by name, store or printed text">
    <div class="product-list" id="product-list"></div>
    <div class="actions" style="margin-top:.8rem">
      <button class="btn secondary" id="product-cancel">Cancel</button>
      <span id="product-status" class="muted"></span>
    </div>
  </dialog>
<script>__COMMON_JS__
const RID = __RID__;
let receipt = null, zones = [], NO_ZONE = 'none', categories = [], pollTimer = null;
const HEADER_FIELDS = ['kind', 'merchant', 'purchase_date', 'subtotal', 'tax', 'total'];

function headerValue(k) {
  const v = receipt[k];
  if (v == null) return '';
  return ['subtotal', 'tax', 'total'].includes(k) ? v.toFixed(2) : String(v);
}

// Title, warnings and the items total: everything that changes when an item is edited
function renderStatus() {
  const r = receipt;
  document.title = `${r.merchant || 'Receipt'} \\u2014 Smart Home`;
  document.getElementById('title').textContent =
    r.status === 'processing' ? 'Reading receipt\\u2026' : (r.merchant || 'Receipt') + (r.purchase_date ? ' \\u00b7 ' + r.purchase_date : '');

  let banners = '';
  if (r.status === 'processing') banners += '<div class="warn">The photo is being read. This page will update when it\\u2019s done.</div>';
  if (r.status === 'error') banners += `<div class="warn err">Couldn\\u2019t read this receipt: ${esc(r.error)}</div>`;
  if (r.mismatch != null && r.total != null)
    banners += `<div class="warn">Items + tax come to ${money(r.total + r.mismatch)}, but the receipt total is ${money(r.total)}. A line was probably misread; check the items against the photo.</div>`;
  document.getElementById('banners').innerHTML = banners;
  if (r.items) document.getElementById('items-sum').textContent = money(r.items.reduce((a, it) => a + it.total_price, 0));
}

function render() {
  const r = receipt;
  renderStatus();
  const done = r.status === 'done';
  document.getElementById('header-card').style.display = done ? '' : 'none';
  document.getElementById('items-card').style.display = done ? '' : 'none';
  document.getElementById('retry').disabled = r.status === 'processing';
  // Receipts entered by hand have no photo to show or re-read
  document.querySelector('.card.photo').style.display = r.manual ? 'none' : '';
  document.querySelector('.layout').style.gridTemplateColumns = r.manual ? '1fr' : '';
  document.getElementById('retry-row').style.display = r.manual ? 'none' : '';
  // An Amazon order read from its confirmation email: link to the email instead of a photo
  const fromEmail = !!r.email_id;
  document.getElementById('photo-title').textContent = fromEmail ? 'Email' : 'Photo';
  document.getElementById('photo-link').style.display = fromEmail ? 'none' : '';
  document.getElementById('retry-note').textContent =
    `Re-reads the ${fromEmail ? 'email' : 'photo'} and replaces all items and edits.`;
  const link = document.getElementById('email-link');
  link.style.display = fromEmail ? '' : 'none';
  if (fromEmail) link.innerHTML = `Read from Amazon\\u2019s order confirmation. <a href="/email-archive/${encodeURIComponent(r.email_id)}">Open the email &rarr;</a>`;
  if (!r.manual && !fromEmail && !img.getAttribute('src')) img.src = document.getElementById('photo-link').href = `/api/receipts/${RID}/image`;
  if (!done) return;

  HEADER_FIELDS.forEach(k => {
    const el = document.getElementById(k);
    el.value = headerValue(k);
    el.classList.remove('dirty');
  });
  document.getElementById('save-header').disabled = true;
  document.getElementById('notes').textContent = !r.notes ? '' : r.manual ? r.notes : 'Note from the reader: ' + r.notes;

  document.getElementById('items').innerHTML = r.items.map(it => itemRow(it)).join('') ||
    '<tr><td colspan="7" class="muted">No items.</td></tr>';
}

function itemRow(it) {
  const printed = [it.raw_text, it.item_code].filter(Boolean).join(' \\u00b7 ');
  // Picture of the product this line is matched to (its most recent photo)
  const thumb = it.photo_id
    ? `<a href="/api/product-photos/${it.photo_id}/image" target="_blank"><img class="thumb" loading="lazy" src="/api/product-photos/${it.photo_id}/image" alt=""></a>`
    : `<div class="no-thumb" title="${it.product_id != null ? 'No picture of this product yet. Take one in the Products tab of the app.' : 'Not matched to a product yet'}"></div>`;
  return `<tr data-id="${it.id ?? ''}">
    <td class="thumb-cell">${thumb}</td>
    <td>${it.id == null || it.product_id == null
          ? `<input type="text" data-f="description" value="${esc(it.description)}" placeholder="Product name">`
          : `<a class="prod-link" href="/receipts/products/${it.product_id}">${esc(it.description)}</a>`}
        ${printed && printed !== it.description ? `<div class="printed">${esc(printed)}</div>` : ''}
        ${it.id != null ? `<button class="link-btn" data-change-product>Change product</button>` : ''}${it.product_lines > 1 ? `<span class="shared">on ${it.product_lines} lines</span>` : ''}</td>
    <td class="qty-cell">${qtyCell(it)}</td>
    <td class="num"><input type="text" class="price" data-f="total_price" inputmode="decimal" value="${it.id == null ? '' : it.total_price.toFixed(2)}">
        <div class="unit-price">${unitPrice(it)}</div></td>
    <td class="sub-cell"><input type="hidden" data-f="category" value="${esc(it.category || 'Other')}">${zoneCell(it)}</td>
    <td class="row-status"></td>
    <td><button class="icon-btn" title="Delete item" data-delete>&times;</button></td></tr>`;
}

// The product's zone (where it goes; shared by every line of the product)
// and the sub-category from its Amazon category. Lines that aren't a
// product (shipping, refunds) have none. The line's own category is kept,
// hidden, only to count heating fuel and softener salt as utilities.
const UTILITY_CATS = ['Heating Fuel', 'Water Softener Salt'];
function zoneCell(it) {
  const util = UTILITY_CATS.includes(it.category) ? `<div class="printed">Counted as a utility: ${esc(it.category)}</div>` : '';
  if (it.product_id == null) return util;
  const opts = zones.map(z => `<option value="${esc(z)}"${z === it.zone ? ' selected' : ''}>${esc(z)}</option>`).join('');
  const sub = it.amazon_subcategory
    ? `<div class="printed" title="${esc((it.amazon_category || []).join(' \u203a '))}">${esc(it.amazon_subcategory)}</div>` : '';
  return `<select data-zone title="Where this product goes (applies on every receipt it&rsquo;s on)">
    <option value=""${it.zone == null ? ' selected' : ''}>Not sorted</option>${opts}
    <option value="${NO_ZONE}"${it.zone === NO_ZONE ? ' selected' : ''}>No zone</option></select>${categorySelect(it)}${sub}${util}`;
}
// The product's category in its zone's tree (indented); none until it has a zone
function categorySelect(it) {
  const mine = categories.filter(c => c.zone === it.zone);
  if (!it.zone || !mine.length) return '';
  return `<select data-category title="Its category in ${esc(it.zone)} (applies on every receipt it&rsquo;s on)">
    <option value="">No category</option>${mine.map(c => `<option value="${c.id}"${c.id === it.category_id ? ' selected' : ''}>${'\\u00a0\\u00a0'.repeat(c.depth)}${esc(c.name)}</option>`).join('')}</select>`;
}
async function setCategory(tr, cid) {
  const it = (receipt.items || []).find(x => String(x.id) === tr.dataset.id);
  const status = tr.querySelector('.row-status');
  status.className = 'row-status muted'; status.textContent = 'Saving\\u2026';
  try {
    await sendJSON(`/api/products/${it.product_id}`, 'PATCH', {category_id: cid});
    status.className = 'row-status ok'; status.textContent = 'Saved';
    receipt.items.forEach(x => { if (x.product_id === it.product_id) x.category_id = cid; });
    redrawZoneCells(it.product_id);
  } catch (e) {
    status.className = 'row-status err'; status.textContent = 'Save failed';
    showNetworkError(`Could not save the category: ${e.message}`);
    redrawZoneCells(it.product_id);
  }
}
// Every line of the same product shares its zone and category
function redrawZoneCells(productId) {
  itemsEl.querySelectorAll('tr[data-id]').forEach(row => {
    const x = receipt.items.find(y => String(y.id) === row.dataset.id);
    if (!x || x.product_id !== productId) return;
    const cell = row.querySelector('td.sub-cell');
    const hidden = cell.querySelector('[data-f="category"]').outerHTML;
    cell.innerHTML = hidden + zoneCell(x);
  });
}
async function setZone(tr, zone) {
  const it = (receipt.items || []).find(x => String(x.id) === tr.dataset.id);
  const status = tr.querySelector('.row-status');
  status.className = 'row-status muted'; status.textContent = 'Saving\u2026';
  try {
    await sendJSON(`/api/products/${it.product_id}`, 'PATCH', {zone});
    status.className = 'row-status ok'; status.textContent = 'Saved';
    // A category from the old zone no longer applies
    const keep = categories.some(c => c.id === it.category_id && c.zone === zone);
    receipt.items.forEach(x => { if (x.product_id === it.product_id) { x.zone = zone; if (!keep) x.category_id = null; } });
    redrawZoneCells(it.product_id);
  } catch (e) {
    status.className = 'row-status err'; status.textContent = 'Save failed';
    showNetworkError(`Could not save the zone: ${e.message}`);
    tr.querySelector('[data-zone]').value = it.zone || '';
  }
}

const UNITS = ['ea', 'oz', 'lb', 'gal'];
function fmtQty(q, unit) {
  return `${+q.toFixed(3)} ${unit || 'ea'}`;
}
// The line's price per unit, only from what the receipt printed for it
// (quantity and unit): per gallon (fuel), per lb or oz as weighed, or each.
// Product net weights and counts don't belong on this page: it's for checking
// the receipt was read right.
function unitPrice(it) {
  const q = it.quantity, unit = it.unit;
  if (q == null || it.id == null || (unit === 'ea' && q === 1)) return '';
  // Fuel is priced per gallon to a tenth of a cent, as pumps show it
  if (unit === 'gal') return `$${(it.total_price / q).toFixed(3)}/gal`;
  return unit === 'ea' ? `${money(it.total_price / q)} each` : `${money(it.total_price / q)}/${unit}`;
}
// The amount printed on the receipt for this line (e.g. "1.43 @ 5.12" is
// 1.43 lb, "2 @ 3.97" is 2 ea); blank when it printed none
function qtyCell(it) {
  return `<input type="text" class="qty" data-f="quantity" inputmode="decimal" value="${it.quantity ?? ''}"
      title="The amount printed on the receipt for this line, if any (a weight like 1.43 lb, or a count like 2 @ 3.97)"
    ><select class="unit" data-f="unit">${UNITS.map(u => `<option value="${u}"${u === (it.unit || 'ea') ? ' selected' : ''}>${u}</option>`).join('')}</select>`;
}

function parseAmount(s) {
  const t = String(s).replace(/[$,\\s]/g, '');
  return t === '' ? null : (isNaN(+t) ? NaN : +t);
}

// After an item edit, refetch for the new total/mismatch without redrawing the
// rows, so focus stays where the user is typing.
async function refreshStatus() {
  try {
    receipt = await fetchJSON(`/api/receipts/${RID}`);
    clearNetworkError();
    renderStatus();
  } catch (e) {
    showNetworkError(`Could not refresh receipt: ${e.message}`);
  }
}

async function load() {
  clearTimeout(pollTimer);
  try {
    receipt = await fetchJSON(`/api/receipts/${RID}`);
    clearNetworkError();
    // A photo that turned out to be a utility bill (e.g. just finished reading)
    if (receipt.kind === 'bill') { location.replace(`/utilities/${RID}`); return; }
    render();
    if (receipt.status === 'processing') pollTimer = setTimeout(load, 3000);
  } catch (e) {
    showNetworkError(`Could not load receipt: ${e.message}`);
  }
}

// Header: Save button enables once any field differs from what's stored
document.getElementById('header-card').addEventListener('input', () => {
  let dirty = false;
  HEADER_FIELDS.forEach(k => {
    const el = document.getElementById(k);
    const d = el.value.trim() !== String(headerValue(k));
    el.classList.toggle('dirty', d);
    dirty = dirty || d;
  });
  document.getElementById('save-header').disabled = !dirty;
});
document.getElementById('save-header').addEventListener('click', async () => {
  const status = document.getElementById('header-status');
  const val = id => document.getElementById(id).value;
  const body = {merchant: val('merchant'), purchase_date: val('purchase_date') || null, kind: val('kind')};
  for (const k of ['subtotal', 'tax', 'total']) {
    const v = parseAmount(document.getElementById(k).value);
    if (Number.isNaN(v)) { status.className = 'err'; status.textContent = `${k[0].toUpperCase() + k.slice(1)} isn\\u2019t a valid amount.`; return; }
    body[k] = v;
  }
  status.className = 'muted'; status.textContent = 'Saving\\u2026';
  try {
    await sendJSON(`/api/receipts/${RID}`, 'PATCH', body);
    // A utility bill has its own page
    if (body.kind === 'bill') { location.href = `/utilities/${RID}`; return; }
    status.textContent = 'Saved';
    await load();
  } catch (e) {
    status.className = 'err'; status.textContent = 'Save failed: ' + e.message;
  }
});

// Items: each row saves itself when a field changes
async function saveRow(tr) {
  const status = tr.querySelector('.row-status');
  const get = f => tr.querySelector(`[data-f="${f}"]`).value;
  const price = parseAmount(get('total_price'));
  const qty = parseAmount(get('quantity'));
  const body = {total_price: price, quantity: qty, unit: qty == null ? null : get('unit'), category: get('category')};
  // Only a new line has a name box: product names are set from a photo of the product
  const nameBox = tr.querySelector('[data-f="description"]');
  if (nameBox) body.description = nameBox.value;
  if (!tr.dataset.id && (!(body.description || '').trim() || price == null)) {
    status.className = 'row-status muted'; status.textContent = 'Not saved yet'; return;
  }
  if (nameBox && !body.description.trim()) { status.className = 'row-status err'; status.textContent = 'Needs a description'; return; }
  if (price == null || Number.isNaN(price)) { status.className = 'row-status err'; status.textContent = 'Needs a price'; return; }
  if (Number.isNaN(qty) || (qty != null && qty <= 0)) { status.className = 'row-status err'; status.textContent = 'Bad quantity'; return; }
  status.className = 'row-status muted'; status.textContent = 'Saving\\u2026';
  try {
    let res;
    if (tr.dataset.id) {
      res = await sendJSON(`/api/receipts/items/${tr.dataset.id}`, 'PATCH', body);
    } else {
      res = await sendJSON(`/api/receipts/${RID}/items`, 'POST', body);
      tr.dataset.id = res.id;
      // A new line was matched to (or made into) a product: redraw to show it
      await load();
      return;
    }
    status.className = 'row-status ok'; status.textContent = res.renamed > 1 ? `Renamed on ${res.renamed} lines` : 'Saved';
    await refreshStatus();
    // Other lines on this receipt may share the renamed product
    if (res.renamed > 1) itemsEl.querySelectorAll('tr[data-id]').forEach(row => {
      const it = (receipt.items || []).find(x => String(x.id) === row.dataset.id);
      const input = row.querySelector('[data-f="description"]');
      if (it && row !== tr && input) input.value = it.description;
    });
    const saved = (receipt.items || []).find(x => String(x.id) === tr.dataset.id);
    if (saved) {
      tr.querySelector('td.num .unit-price').textContent = unitPrice(saved);
      // Redraw the amount box unless it's being typed in
      const cell = tr.querySelector('.qty-cell');
      if (!cell.contains(document.activeElement)) cell.innerHTML = qtyCell(saved);
    }
  } catch (e) {
    status.className = 'row-status err'; status.textContent = 'Save failed';
    showNetworkError(`Could not save item: ${e.message}`);
  }
}
const itemsEl = document.getElementById('items');
itemsEl.addEventListener('change', e => {
  const tr = e.target.closest('tr');
  if (e.target.matches('[data-zone]')) { setZone(tr, e.target.value || null); return; }
  if (e.target.matches('[data-category]')) { setCategory(tr, e.target.value ? +e.target.value : null); return; }
  if (!e.target.dataset.f) return;
  saveRow(tr);
});
itemsEl.addEventListener('keydown', e => {
  if (e.key === 'Enter' && e.target.dataset.f) e.target.blur();
});
itemsEl.addEventListener('click', async e => {
  if (e.target.matches('[data-change-product]')) { openProductDialog(e.target.closest('tr').dataset.id); return; }
  if (!e.target.matches('[data-delete]')) return;
  const tr = e.target.closest('tr');
  if (!tr.dataset.id) { tr.remove(); return; }
  try {
    await fetchJSON(`/api/receipts/items/${tr.dataset.id}`, {method: 'DELETE'});
    tr.remove();
    await refreshStatus();
  } catch (e2) {
    showNetworkError(`Could not delete item: ${e2.message}`);
  }
});
// "Change product": pick any existing product for a line, or make a new one
const dialog = document.getElementById('product-dialog');
let products = null, dialogItem = null;
function renderProducts() {
  const typed = document.getElementById('product-search').value.trim();
  const q = typed.toLowerCase();
  const shown = products.filter(p => !q || [p.name, p.merchants, p.printed]
    .some(v => v && String(v).toLowerCase().includes(q)));
  document.getElementById('product-list').innerHTML =
    `<div class="product-opt new" data-new>+ New product named \u201c${esc(typed || dialogItem.description)}\u201d</div>` +
    shown.map(p => {
      const current = p.id === dialogItem.product_id;
      const meta = [p.merchants, p.times_bought ? `bought ${p.times_bought}\u00d7` : '',
                    p.quantity != null ? fmtQty(p.quantity, p.unit) : '', p.last_price != null ? `last ${money(p.last_price)}` : '']
        .filter(Boolean).join(' \u00b7 ');
      return `<div class="product-opt${current ? ' current' : ''}" data-pid="${p.id}">
        ${p.photo_id ? `<img class="thumb" loading="lazy" src="/api/product-photos/${p.photo_id}/image" alt="">` : ''}
        <div><div>${esc(p.name)}${current ? ' <span class="muted">(current)</span>' : ''}</div>
        <div class="meta">${esc(meta)}</div>
        ${p.printed ? `<div class="meta printed">${esc(p.printed)}</div>` : ''}</div></div>`;
    }).join('');
}
async function openProductDialog(itemId) {
  dialogItem = receipt.items.find(x => String(x.id) === String(itemId));
  if (!dialogItem) { showNetworkError('That line isn\u2019t loaded yet; reload the page.'); return; }
  const printed = [dialogItem.raw_text, dialogItem.item_code].filter(Boolean).join(' \u00b7 ');
  document.getElementById('product-dialog-line').textContent =
    (printed ? `Printed as ${printed}. ` : '') + `Currently: ${dialogItem.product_name || dialogItem.description}.` +
    (dialogItem.name_key ? ' Every line printed this way moves too, including on future receipts.' : '');
  document.getElementById('product-search').value = '';
  document.getElementById('product-status').textContent = '';
  document.getElementById('product-list').innerHTML = '<div class="product-opt muted">Loading\u2026</div>';
  dialog.showModal();
  document.getElementById('product-search').focus();
  try {
    products = (await fetchJSON('/api/products')).products;
    renderProducts();
  } catch (e) {
    document.getElementById('product-list').innerHTML = `<div class="product-opt err">Could not load products: ${esc(e.message)}</div>`;
  }
}
document.getElementById('product-search').addEventListener('input', () => { if (products) renderProducts(); });
document.getElementById('product-cancel').addEventListener('click', () => dialog.close());
document.getElementById('product-list').addEventListener('click', async e => {
  const opt = e.target.closest('.product-opt[data-pid], .product-opt[data-new]');
  if (!opt || opt.classList.contains('current')) return;
  const body = opt.hasAttribute('data-new')
    ? {new: true, name: document.getElementById('product-search').value.trim() || dialogItem.description}
    : {product_id: +opt.dataset.pid};
  const status = document.getElementById('product-status');
  status.className = 'muted'; status.textContent = 'Saving\u2026';
  try {
    await sendJSON(`/api/receipts/items/${dialogItem.id}/product`, 'POST', body);
    dialog.close();
    await load();
  } catch (e2) {
    status.className = 'err'; status.textContent = 'Could not change product: ' + e2.message;
  }
});

document.getElementById('add-item').addEventListener('click', () => {
  if (itemsEl.querySelector('td[colspan]')) itemsEl.innerHTML = '';
  itemsEl.insertAdjacentHTML('beforeend', itemRow({id: null, description: '', quantity: null, total_price: 0, category: 'Other'}));
  itemsEl.lastElementChild.querySelector('input').focus();
});

document.getElementById('retry').addEventListener('click', async () => {
  if (!confirm('Read the photo again? This replaces all items, including your edits.')) return;
  try {
    await fetchJSON(`/api/receipts/${RID}/retry`, {method: 'POST'});
    await load();
  } catch (e) {
    showNetworkError(`Could not start reading: ${e.message}`);
  }
});
document.getElementById('delete').addEventListener('click', async () => {
  if (!confirm('Delete this receipt and its photo?')) return;
  try {
    await fetchJSON(`/api/receipts/${RID}`, {method: 'DELETE'});
    location.href = receipt && receipt.kind === 'bill' ? '/utilities' : '/receipts';
  } catch (e) {
    showNetworkError(`Could not delete receipt: ${e.message}`);
  }
});

const img = document.getElementById('photo');
img.onerror = () => { document.getElementById('photo-error').textContent = 'Could not load the photo.'; };

fetchJSON('/api/receipts/config')
  .then(c => { zones = c.zones; NO_ZONE = c.no_zone; })
  .then(() => fetchJSON('/api/categories')).then(c => { categories = c.categories; })
  .catch(e => showNetworkError(`Could not load categories: ${e.message}`))
  .finally(load);
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


_RECEIPT_NEW_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Add Receipt &mdash; Smart Home</title>
  <style>__COMMON_CSS__
    .layout { display: grid; grid-template-columns: minmax(0, 3fr) minmax(18rem, 2fr); gap: 1.2rem; align-items: start; }
    @media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
    .fields { display: grid; grid-template-columns: repeat(auto-fill, minmax(12rem, 1fr)); gap: .8rem; }
    .fields label { display: block; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; margin-bottom: .25rem; }
    .fields select, .fields input { width: 100%; }
    #search { width: 100%; margin-bottom: .6rem; }
    .picker { max-height: 32rem; overflow-y: auto; border: 1px solid #e8eef4; border-radius: 8px; }
    .pick { display: flex; justify-content: space-between; gap: .8rem; align-items: center; padding: .55rem .8rem; border-bottom: 1px solid #f0f4f8; cursor: pointer; }
    .pick:last-child { border-bottom: none; }
    .pick:hover { background: #f0f6fd; }
    .pick .printed { font-family: ui-monospace, Menlo, monospace; font-size: .76rem; color: #7a90a8; }
    .pick .add { color: #2e7dd4; font-size: 1.2rem; font-weight: 600; }
    td input.desc { width: 100%; min-width: 12rem; }
    td input.qty { width: 4.5rem; }
    td input.price { width: 6rem; text-align: right; }
    .icon-btn { background: none; border: none; color: #b0bccb; cursor: pointer; font-size: 1.1rem; padding: 0 .3rem; }
    .icon-btn:hover { color: #b00; }
    tfoot td { font-weight: 600; border-top: 1px solid #e8eef4; }
    .printed { font-family: ui-monospace, Menlo, monospace; font-size: .76rem; color: #7a90a8; margin-top: .2rem; }
  </style>
</head>
<body>
  <h1>Add Receipt by Hand</h1>
  <div class="nav"><a href="/receipts/items">Products</a></div>
  <p class="muted" style="margin-bottom:1rem">For a purchase that didn&rsquo;t come with a receipt. Pick the store, then add
  items you&rsquo;ve bought there before. Prices start at what you paid last time.</p>
  <div class="layout">
    <div>
      <div class="card">
        <h2>Receipt</h2>
        <div class="fields">
          <div><label for="store">Store</label><select id="store"><option value="">Loading&hellip;</option></select></div>
          <div><label for="date">Date</label><input type="date" id="date"></div>
          <div><label for="tax">Tax</label><input type="text" id="tax" inputmode="decimal" placeholder="0.00"></div>
        </div>
      </div>
      <div class="card">
        <h2>Items</h2>
        <table>
          <thead><tr><th>Item</th><th>Quantity</th><th class="num">Price</th><th>Category</th><th></th></tr></thead>
          <tbody id="lines"><tr><td colspan="5" class="muted">Pick a store, then click items on the right to add them.</td></tr></tbody>
          <tfoot>
            <tr><td>Subtotal</td><td></td><td class="num" id="subtotal">$0.00</td><td colspan="2"></td></tr>
            <tr><td>Total</td><td></td><td class="num" id="total">$0.00</td><td colspan="2"></td></tr>
          </tfoot>
        </table>
        <div class="actions" style="margin-top:1rem">
          <button class="btn" id="save" disabled>Save receipt</button>
          <span id="save-status" class="muted"></span>
        </div>
      </div>
    </div>
    <div class="card">
      <h2>Items bought at this store</h2>
      <input type="search" id="search" placeholder="Search by name or printed text" disabled>
      <div class="picker" id="picker"><div class="pick muted" style="cursor:default">Pick a store first.</div></div>
    </div>
  </div>
<script>__COMMON_JS__
const UNITS = ['ea', 'oz', 'lb', 'gal'];
let categories = [], known = [], lines = [], currentStore = '';

function itemName(it) { return it.name || it.description || it.raw_text; }

function renderPicker() {
  const q = document.getElementById('search').value.trim().toLowerCase();
  const shown = known.filter(it => !q || [it.name, it.description, it.raw_text, it.item_code]
    .some(v => v && String(v).toLowerCase().includes(q)));
  document.getElementById('picker').innerHTML = shown.length ? shown.map(it => `
    <div class="pick" data-key="${esc(it.name_key)}">
      <div><div>${esc(itemName(it))}</div>
        <div class="printed">${esc([it.raw_text, it.item_code].filter(Boolean).join(' \\u00b7 '))}</div></div>
      <div class="num">${money(it.last_price)} <span class="add">+</span></div>
    </div>`).join('')
    : `<div class="pick muted" style="cursor:default">${known.length ? 'No items match.' : 'No items from this store yet.'}</div>`;
}

function renderLines() {
  const tbody = document.getElementById('lines');
  if (!lines.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="muted">Click items on the right to add them.</td></tr>';
  } else {
    tbody.innerHTML = lines.map((l, i) => `<tr data-i="${i}">
      <td><input type="text" class="desc" data-f="description" value="${esc(l.description)}">
          <div class="printed">${esc([l.raw_text, l.item_code].filter(Boolean).join(' \\u00b7 '))}</div></td>
      <td style="white-space:nowrap"><input type="text" class="qty" data-f="quantity" inputmode="decimal"
            value="${l.quantity ?? ''}" placeholder="${l.default_quantity ?? ''}"
          ><select data-f="unit">${UNITS.map(u => `<option${u === l.unit ? ' selected' : ''}>${u}</option>`).join('')}</select></td>
      <td class="num"><input type="text" class="price" data-f="price" inputmode="decimal" value="${l.price}"></td>
      <td><select data-f="category">${categories.map(c => `<option${c === l.category ? ' selected' : ''}>${esc(c)}</option>`).join('')}</select></td>
      <td><button class="icon-btn" title="Remove" data-remove>&times;</button></td></tr>`).join('');
  }
  updateTotals();
}

function parseAmount(s) {
  const t = String(s).replace(/[$,\\s]/g, '');
  return t === '' ? null : (isNaN(+t) ? NaN : +t);
}

function updateTotals() {
  const sub = lines.reduce((a, l) => a + (parseAmount(l.price) || 0), 0);
  const tax = parseAmount(document.getElementById('tax').value) || 0;
  document.getElementById('subtotal').textContent = money(sub);
  document.getElementById('total').textContent = money(sub + tax);
  document.getElementById('save').disabled = !lines.length || !document.getElementById('store').value;
}

async function loadStore() {
  const storeEl = document.getElementById('store'), store = storeEl.value;
  const search = document.getElementById('search');
  if (lines.length && !confirm('Changing the store removes the items you added. Continue?')) {
    storeEl.value = currentStore;
    return;
  }
  currentStore = store;
  known = [];
  lines = [];
  renderLines();
  search.disabled = !store;
  if (!store) { document.getElementById('picker').innerHTML = '<div class="pick muted" style="cursor:default">Pick a store first.</div>'; return; }
  document.getElementById('picker').innerHTML = '<div class="pick muted" style="cursor:default">Loading\\u2026</div>';
  try {
    known = (await fetchJSON(`/api/receipts/known-items?store=${encodeURIComponent(store)}`)).items
      .filter(it => it.last_price > 0);  // savings lines aren't something to pick
    known.sort((a, b) => b.times_bought - a.times_bought || itemName(a).localeCompare(itemName(b)));
    clearNetworkError();
    renderPicker();
    search.focus();
  } catch (e) {
    showNetworkError(`Could not load items for ${store}: ${e.message}`);
  }
}

document.getElementById('store').addEventListener('change', loadStore);
document.getElementById('search').addEventListener('input', renderPicker);
document.getElementById('tax').addEventListener('input', updateTotals);
document.getElementById('picker').addEventListener('click', e => {
  const el = e.target.closest('.pick[data-key]');
  if (!el) return;
  const it = known.find(k => k.name_key === el.dataset.key);
  lines.push({name_key: it.name_key, description: itemName(it), raw_text: it.raw_text, item_code: it.item_code,
              price: it.last_price.toFixed(2), quantity: null, unit: it.unit || 'ea',
              default_quantity: it.quantity, category: it.category || 'Other'});
  renderLines();
});
const linesEl = document.getElementById('lines');
linesEl.addEventListener('input', e => {
  const tr = e.target.closest('tr[data-i]');
  if (!tr || !e.target.dataset.f) return;
  const l = lines[+tr.dataset.i], v = e.target.value;
  if (e.target.dataset.f === 'quantity') l.quantity = v.trim() === '' ? null : v;
  else l[e.target.dataset.f] = v;
  updateTotals();
});
linesEl.addEventListener('click', e => {
  if (!e.target.matches('[data-remove]')) return;
  lines.splice(+e.target.closest('tr').dataset.i, 1);
  renderLines();
});

document.getElementById('save').addEventListener('click', async () => {
  const status = document.getElementById('save-status');
  const fail = msg => { status.className = 'err'; status.textContent = msg; };
  const items = [];
  for (const [i, l] of lines.entries()) {
    const price = parseAmount(l.price), qty = l.quantity == null ? null : parseAmount(l.quantity);
    if (price == null || Number.isNaN(price)) return fail(`Item ${i + 1} needs a price.`);
    if (Number.isNaN(qty) || (qty != null && qty <= 0)) return fail(`Item ${i + 1} has a bad quantity.`);
    if (!l.description.trim()) return fail(`Item ${i + 1} needs a description.`);
    items.push({name_key: l.name_key, description: l.description, total_price: price,
                quantity: qty, unit: qty == null ? null : l.unit, category: l.category});
  }
  const tax = parseAmount(document.getElementById('tax').value);
  if (Number.isNaN(tax)) return fail('Tax isn\\u2019t a valid amount.');
  const date = document.getElementById('date').value;
  if (!date) return fail('Pick a date.');
  document.getElementById('save').disabled = true;
  status.className = 'muted'; status.textContent = 'Saving\\u2026';
  try {
    const res = await sendJSON('/api/receipts/manual', 'POST',
      {merchant: document.getElementById('store').value, purchase_date: date, tax, items});
    location.href = `/receipts/${res.id}`;
  } catch (e) {
    document.getElementById('save').disabled = false;
    fail('Save failed: ' + e.message);
  }
});

const today = new Date();
document.getElementById('date').value =
  `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`;
Promise.all([fetchJSON('/api/receipts/config'), fetchJSON('/api/receipts/stores')])
  .then(([c, s]) => {
    categories = c.categories;
    document.getElementById('store').innerHTML = '<option value="">Choose a store\\u2026</option>' +
      s.stores.map(st => `<option>${esc(st.merchant)}</option>`).join('');
    clearNetworkError();
  })
  .catch(e => showNetworkError(`Could not load stores: ${e.message}`));
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


@app.get("/receipts/new")
def receipt_new_page():
    return Response(_RECEIPT_NEW_PAGE, mimetype="text/html")


@app.get("/receipts")
def receipts_page():
    return Response(_RECEIPTS_PAGE, mimetype="text/html")


@app.get("/receipts/<int:rid>")
def receipt_detail_page(rid):
    with _conn() as conn:
        row = conn.execute("SELECT kind FROM receipts WHERE id=?", (rid,)).fetchone()
    if row is not None and row['kind'] == 'bill':
        return redirect(f"/utilities/{rid}")
    return Response(_RECEIPT_DETAIL_PAGE.replace("__RID__", str(rid)), mimetype="text/html")


@app.get("/api/receipts/stores")
def api_receipt_stores():
    """Stores that appear on read receipts, most visited first."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT merchant, COUNT(*) AS n_receipts FROM receipts "
            "WHERE status='done' AND kind='receipt' AND merchant IS NOT NULL AND merchant != '' "
            "GROUP BY merchant ORDER BY n_receipts DESC, merchant"
        ).fetchall()
    return jsonify({'stores': [dict(r) for r in rows]})


@app.post("/api/receipts/manual")
def api_receipt_manual():
    """Create a receipt by hand, for a purchase with no paper receipt.
    Body: merchant (a store already in the system), purchase_date, tax, and
    items: [{name_key, total_price, quantity, unit, category}] chosen from
    that store's known items."""
    from smart_home import receipts as _receipts
    data = request.get_json(silent=True) or {}
    merchant = (data.get('merchant') or '').strip()
    date = data.get('purchase_date')
    try:
        datetime.date.fromisoformat(date or '')
    except (TypeError, ValueError):
        return jsonify({'error': 'purchase_date must be YYYY-MM-DD'}), 400
    try:
        tax = None if data.get('tax') in (None, '') else round(float(data['tax']), 2)
    except (TypeError, ValueError):
        return jsonify({'error': 'tax must be a number'}), 400
    lines = data.get('items') or []
    if not lines:
        return jsonify({'error': 'Add at least one item'}), 400
    rows = []
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM receipts WHERE merchant=? AND status='done' AND kind='receipt' LIMIT 1",
                        (merchant,)).fetchone() is None:
            return jsonify({'error': f'{merchant!r} is not a store in the system'}), 400
        for n, line in enumerate(lines, 1):
            key = line.get('name_key')
            known = conn.execute(
                "SELECT raw_text, item_code, description, category FROM receipt_items "
                "WHERE name_key=? ORDER BY id DESC LIMIT 1", (key,)
            ).fetchone() if key else None
            if known is None:
                return jsonify({'error': f'Item {n} is not a known item'}), 400
            fields, err = _receipt_item_fields(
                {'description': known['description'], 'category': known['category'], **line}, partial=False)
            if err:
                return jsonify({'error': f'Item {n}: {err}'}), 400
            pid = match_product(conn, key, fields['description'])
            fields['description'] = conn.execute("SELECT name FROM products WHERE id=?", (pid,)).fetchone()[0]
            rows.append((fields, known, key, pid))
        subtotal = round(sum(f['total_price'] for f, _, _, _ in rows), 2)
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute(
            "INSERT INTO receipts (uploaded_at, status, processed_at, image_path, media_type, merchant, "
            "purchase_date, subtotal, tax, total, notes) VALUES (?, 'done', ?, '', '', ?, ?, ?, ?, ?, ?)",
            (now, now, merchant, date, subtotal, tax, round(subtotal + (tax or 0), 2), 'Entered by hand'),
        )
        rid = cur.lastrowid
        conn.executemany(
            "INSERT INTO receipt_items (receipt_id, position, description, quantity, unit, total_price, category, "
            "raw_text, item_code, name_key, product_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(rid, i, f['description'], f.get('quantity'), f.get('unit'), f['total_price'], f['category'],
              k['raw_text'], k['item_code'], key, pid) for i, (f, k, key, pid) in enumerate(rows)],
        )
    return jsonify({'ok': True, 'id': rid}), 201


@app.get("/api/receipts/known-items")
def api_receipt_known_items():
    """Every distinct printed line read off a receipt (grouped by name_key),
    with the product it points to (name, quantity). ?store=<merchant> limits
    it to lines bought at that store's chain (e.g. any Walmart)."""
    from smart_home import receipts as _receipts
    day = "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10))"
    store_filter, params = "", []
    with _conn() as conn:
        store = request.args.get('store')
        if store:
            family = _receipts._store_family(store)
            merchants = [m for (m,) in conn.execute("SELECT DISTINCT merchant FROM receipts WHERE merchant IS NOT NULL")
                         if _receipts._store_family(m) == family]
            if not merchants:
                return jsonify({'error': f'No receipts from {store!r}'}), 404
            store_filter = (f"AND i.name_key IN (SELECT i3.name_key FROM receipt_items i3 JOIN receipts r3 "
                            f"ON r3.id = i3.receipt_id WHERE r3.merchant IN ({','.join('?' * len(merchants))}))")
            params = merchants
        rows = conn.execute(f"""
            SELECT i.name_key, n.id AS product_id, n.name, n.quantity, n.unit, COUNT(*) AS times_bought,
                   MAX({day}) AS last_bought,
                   (SELECT i2.raw_text FROM receipt_items i2 WHERE i2.name_key = i.name_key
                    ORDER BY i2.id DESC LIMIT 1) AS raw_text,
                   (SELECT i2.item_code FROM receipt_items i2 WHERE i2.name_key = i.name_key
                    ORDER BY i2.id DESC LIMIT 1) AS item_code,
                   (SELECT i2.description FROM receipt_items i2 WHERE i2.name_key = i.name_key
                    ORDER BY i2.id DESC LIMIT 1) AS description,
                   (SELECT ROUND(i2.total_price / CASE WHEN i2.unit = 'ea' AND i2.quantity > 0 THEN i2.quantity ELSE 1 END, 2) FROM receipt_items i2 WHERE i2.name_key = i.name_key
                    ORDER BY i2.id DESC LIMIT 1) AS last_price,
                   (SELECT i2.category FROM receipt_items i2 WHERE i2.name_key = i.name_key
                    ORDER BY i2.id DESC LIMIT 1) AS category,
                   GROUP_CONCAT(DISTINCT r.merchant) AS merchants
            FROM receipt_items i
            JOIN receipts r ON r.id = i.receipt_id
            LEFT JOIN product_keys k ON k.name_key = i.name_key
            LEFT JOIN products n ON n.id = k.product_id
            WHERE i.name_key IS NOT NULL {store_filter}
            GROUP BY i.name_key
            ORDER BY last_bought DESC, raw_text
        """, params).fetchall()
    return jsonify({'items': [dict(r) for r in rows]})


_PHOTO_COLS = ("ph.id, ph.uploaded_at, ph.status, ph.receipt_id, ph.info_json, ph.info_status, ph.info_error, "
               "ph.info_used_at, p.quantity AS product_quantity, p.unit AS product_unit, ph.error, ph.processed_at, ph.product_id, ph.match_source, "
               "ph.model_product_id, ph.model_seen, ph.model_notes, p.name AS product_name, "
               "mp.name AS model_product_name, "
               # The photo its product shows (its newest); another id means this one is hidden
               "(SELECT MAX(ph2.id) FROM product_photos ph2 WHERE ph2.product_id = ph.product_id "
               "AND COALESCE(ph2.kind, 'front') = 'front') AS product_photo_id, ph.kind")
_PHOTO_FROM = ("FROM product_photos ph LEFT JOIN products p ON p.id = ph.product_id "
               "LEFT JOIN products mp ON mp.id = ph.model_product_id")


def _photo_json(row: sqlite3.Row) -> dict:
    from smart_home import product_photos as _photos
    r = dict(row)
    # A 'processing' row with no live worker was interrupted (e.g. by a server restart)
    if r['status'] == 'processing' and not _photos.is_running(r['id']):
        r['status'] = 'error'
        r['error'] = 'Matching was interrupted; tap Retry'
    if r['info_status'] == 'reading' and not _photos.is_running(r['id']):
        r['info_status'] = 'error'
        r['info_error'] = 'Reading was interrupted; read it again'
    try:
        r['info'] = json.loads(r.pop('info_json')) if r.get('info_json') else None
    except ValueError as e:
        r['info'] = None
        r['info_status'], r['info_error'] = 'error', f'Stored reading is not valid JSON: {e}'
    return r


@app.post("/api/product-photos")
def api_product_photo_upload():
    """Body is the raw image bytes, with Content-Type set to the image type.
    The photo is matched in the background to a product on the receipt it
    came with, or waits until that receipt is scanned."""
    from smart_home import product_photos as _photos
    image = request.get_data()
    if not image:
        return jsonify({'error': 'No image in request body'}), 400
    if len(image) > 20 * 1024 * 1024:
        return jsonify({'error': 'Image is larger than 20 MB'}), 413
    media_type = (request.content_type or '').split(';')[0].strip().lower()
    # ?product_id=&receipt_id= : the photo was taken in the app for that item
    # (bought on that receipt), so it's that product; no model needed.
    # &kind= : which part of the package it shows (product_photos.KINDS).
    try:
        product_id = int(request.args['product_id']) if request.args.get('product_id') else None
        receipt_id = int(request.args['receipt_id']) if request.args.get('receipt_id') else None
    except ValueError:
        return jsonify({'error': 'product_id and receipt_id must be numbers'}), 400
    kind = request.args.get('kind') or None
    # &together=1 : one of a set of photos of the product, read all together
    together = request.args.get('together') == '1'
    if together and product_id is None:
        return jsonify({'error': 'A photo taken together with others needs the product_id it was taken for'}), 400
    if kind is not None and kind not in _photos.KINDS:
        return jsonify({'error': f'kind must be one of: {", ".join(_photos.KINDS)}'}), 400
    if kind is not None and product_id is None:
        return jsonify({'error': 'A photo with a kind needs the product_id it was taken for'}), 400
    if product_id is not None:
        with _conn() as conn:
            if conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone() is None:
                return jsonify({'error': f'Product {product_id} not found'}), 404
    try:
        photo_id = _photos.save_upload(_db_path, image, media_type, kind, together)
        if product_id is not None:
            _photos.assign_taken_for(_db_path, photo_id, product_id, receipt_id, together)
        else:
            _photos.start(_db_path, photo_id)
    except _photos.PhotoError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'ok': True, 'id': photo_id}), 202


@app.get("/api/product-photos")
def api_product_photos_list():
    limit = min(int(request.args.get('limit', 100)), 1000)
    with _conn() as conn:
        rows = conn.execute(f"SELECT {_PHOTO_COLS} {_PHOTO_FROM} ORDER BY ph.id DESC LIMIT ?", (limit,)).fetchall()
    return jsonify({'photos': [_photo_json(r) for r in rows]})


@app.get("/api/product-photos/<int:photo_id>")
def api_product_photo_detail(photo_id):
    with _conn() as conn:
        row = conn.execute(f"SELECT {_PHOTO_COLS} {_PHOTO_FROM} WHERE ph.id=?", (photo_id,)).fetchone()
    if row is None:
        return jsonify({'error': 'Photo not found'}), 404
    return jsonify(_photo_json(row))


def _send_photo(row):
    if row is None:
        return jsonify({'error': 'Photo not found'}), 404
    try:
        with open(row['image_path'], 'rb') as f:
            resp = Response(f.read(), mimetype=row['media_type'])
    except OSError as e:
        return jsonify({'error': f'Image file missing: {e}'}), 500
    resp.headers['Cache-Control'] = 'max-age=86400'
    return resp


@app.get("/api/product-photos/<int:photo_id>/image")
def api_product_photo_image(photo_id):
    with _conn() as conn:
        row = conn.execute("SELECT image_path, media_type FROM product_photos WHERE id=?", (photo_id,)).fetchone()
    return _send_photo(row)


@app.post("/api/product-photos/<int:photo_id>/product")
def api_product_photo_set_product(photo_id):
    """Correct which product a photo shows. Body: {product_id}, or
    {product_id: null} to take it off its product.

    A picture is never covered: if the product already has another photo the
    answer is 409, unless {swap: true}, which moves that photo to this one's
    old product (or leaves it without a product if this one had none)."""
    data = request.get_json(silent=True) or {}
    if 'product_id' not in data:
        return jsonify({'error': 'product_id is required (null to clear)'}), 400
    pid = data['product_id']
    if pid is not None and not isinstance(pid, int):
        return jsonify({'error': 'product_id must be a number or null'}), 400
    swap = data.get('swap') is True
    with _conn() as conn:
        row = conn.execute("SELECT product_id, kind FROM product_photos WHERE id=?", (photo_id,)).fetchone()
        if row is None:
            return jsonify({'error': 'Photo not found'}), 404
        old = row['product_id']
        is_front = (row['kind'] or 'front') == 'front'
        others: list[int] = []
        if pid is not None:
            prod = conn.execute("SELECT name FROM products WHERE id=?", (pid,)).fetchone()
            if prod is None:
                return jsonify({'error': 'Product not found'}), 404
            # Only a picture (front photo) can cover another; a product has any number of the other kinds
            others = [r[0] for r in conn.execute(
                "SELECT id FROM product_photos WHERE product_id=? AND id != ? AND COALESCE(kind, 'front') = 'front' "
                "ORDER BY id DESC", (pid, photo_id))] if is_front else []
            if others and not swap:
                return jsonify({
                    'error': f'{prod["name"]} already has a picture (photo #{others[0]}). '
                             'Swap the two pictures, or move that one to another product first.',
                    'conflict_photo_ids': others,
                }), 409
        conn.execute("UPDATE product_photos SET product_id=?, match_source=?, status=?, error=NULL WHERE id=?",
                     (pid, 'manual' if pid else None, 'matched' if pid else 'unmatched', photo_id))
        if others:
            # The swap: the product's newest other photo goes to this photo's old
            # product, if that product now has no picture; any others are unassigned.
            dest = old if old is not None and old != pid and not conn.execute(
                "SELECT 1 FROM product_photos WHERE product_id=? AND COALESCE(kind, 'front') = 'front'",
                (old,)).fetchone() else None
            if dest is not None:
                conn.execute("UPDATE product_photos SET product_id=?, match_source='manual', status='matched', "
                             "error=NULL WHERE id=?", (dest, others[0]))
                others = others[1:]
            if others:
                conn.execute(f"UPDATE product_photos SET product_id=NULL, match_source=NULL, status='unmatched' "
                             f"WHERE id IN ({','.join('?' * len(others))})", others)
        prune_products(conn)
        out = conn.execute(f"SELECT {_PHOTO_COLS} {_PHOTO_FROM} WHERE ph.id=?", (photo_id,)).fetchone()
    return jsonify(_photo_json(out))


@app.post("/api/product-photos/<int:photo_id>/retry")
def api_product_photo_retry(photo_id):
    """Read the photo again. One without a product is also matched again
    (against the products on its receipt still missing a picture); one not yet
    paired with a receipt looks for one again. Its product is kept."""
    from smart_home import product_photos as _photos
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM product_photos WHERE id=?", (photo_id,)).fetchone() is None:
            return jsonify({'error': 'Photo not found'}), 404
        if _photos.is_running(photo_id):
            return jsonify({'error': 'This photo is already being matched'}), 409
    try:
        _photos.start(_db_path, photo_id)
    except _photos.PhotoError as e:
        return jsonify({'error': str(e)}), 409
    return jsonify({'ok': True}), 202


@app.post("/api/product-photos/read-unread")
def api_product_photos_read_unread():
    """Read the package info of every photo that was never read."""
    from smart_home import product_photos as _photos
    try:
        n = _photos.read_unread(_db_path)
    except _photos.PhotoError as e:
        return jsonify({'error': str(e)}), 409
    return jsonify({'ok': True, 'queued': n}), 202


def _save_photo_info(conn, photo_id: int, data: dict):
    """Merge edited fields into a photo's info. Returns (info, error response)."""
    from smart_home import product_photos as _photos
    fields, err = _photos.clean_info(data)
    if err:
        return None, (jsonify({'error': err}), 400)
    row = conn.execute("SELECT info_json FROM product_photos WHERE id=?", (photo_id,)).fetchone()
    if row is None:
        return None, (jsonify({'error': 'Photo not found'}), 404)
    if _photos.is_running(photo_id):
        return None, (jsonify({'error': 'This photo is being read; wait for it to finish'}), 409)
    info = json.loads(row['info_json']) if row['info_json'] else {}
    info.update(fields)
    conn.execute("UPDATE product_photos SET info_json=?, info_status=COALESCE(info_status, 'done') WHERE id=?",
                 (json.dumps(info), photo_id))
    return info, None


@app.patch("/api/product-photos/<int:photo_id>/info")
def api_product_photo_info(photo_id):
    """Correct what was read off the package (any of product_photos.INFO_FIELDS)."""
    with _conn() as conn:
        _, err = _save_photo_info(conn, photo_id, request.get_json(silent=True) or {})
        if err:
            return err
        row = conn.execute(f"SELECT {_PHOTO_COLS} {_PHOTO_FROM} WHERE ph.id=?", (photo_id,)).fetchone()
    return jsonify(_photo_json(row))


@app.post("/api/product-photos/<int:photo_id>/use")
def api_product_photo_use(photo_id):
    """Save any edited info fields in the body, then copy the photo's name,
    quantity and unit (net weight), count (pieces per package) and storage
    (frozen/refrigerated/shelf) to its product.
    A field left empty doesn't change the product. A nutrition photo's
    reading becomes its product's nutrition facts instead."""
    from smart_home import product_photos as _photos
    with _conn() as conn:
        ph = conn.execute("SELECT product_id, kind, info_json, model_notes FROM product_photos WHERE id=?",
                          (photo_id,)).fetchone()
        if ph is None:
            return jsonify({'error': 'Photo not found'}), 404
        pid = ph['product_id']
        if pid is None:
            return jsonify({'error': 'This photo has no product yet; assign it to one first'}), 409
        if ph['kind'] == 'nutrition':
            if not ph['info_json']:
                return jsonify({'error': 'This nutrition photo hasn\'t been read yet'}), 409
            _photos.save_nutrition(conn, pid, json.loads(ph['info_json']), photo_id=photo_id, notes=ph['model_notes'])
            conn.execute("UPDATE product_photos SET info_used_at=? WHERE id=?",
                         (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), photo_id))
            row = conn.execute(f"SELECT {_PHOTO_COLS} {_PHOTO_FROM} WHERE ph.id=?", (photo_id,)).fetchone()
            return jsonify({'ok': True, 'renamed': 0, 'changed': ['nutrition'], 'photo': _photo_json(row)})
        info, err = _save_photo_info(conn, photo_id, request.get_json(silent=True) or {})
        if err:
            return err
        if info.get('quantity') is not None and info.get('unit') not in _receipts_units():
            return jsonify({'error': 'Give the net weight a unit'}), 400
        changed = _photos.apply_info(conn, pid, info)
        renamed = conn.execute("SELECT COUNT(*) FROM receipt_items WHERE product_id=?", (pid,)).fetchone()[0] \
            if 'name' in changed else 0
        if not changed:
            conn.rollback()
            return jsonify({'error': 'Nothing to copy: give it a name, a net weight or a count'}), 400
        conn.execute("UPDATE product_photos SET info_used_at=? WHERE id=?",
                     (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), photo_id))
        row = conn.execute(f"SELECT {_PHOTO_COLS} {_PHOTO_FROM} WHERE ph.id=?", (photo_id,)).fetchone()
    return jsonify({'ok': True, 'renamed': renamed, 'changed': changed, 'photo': _photo_json(row)})


@app.delete("/api/product-photos/<int:photo_id>")
def api_product_photo_delete(photo_id):
    import os
    with _conn() as conn:
        row = conn.execute("SELECT image_path FROM product_photos WHERE id=?", (photo_id,)).fetchone()
        if row is None:
            return jsonify({'error': 'Photo not found'}), 404
        conn.execute("DELETE FROM product_photos WHERE id=?", (photo_id,))
        prune_products(conn)
    try:
        os.remove(row['image_path'])
    except FileNotFoundError:
        pass  # already gone; the row was the important part
    return jsonify({'ok': True})


def _receipts_units() -> list[str]:
    from smart_home import receipts as _receipts
    return _receipts.UNITS


@app.get("/api/products/needing-photos")
def api_products_needing_photos():
    """Products bought recently (?days=, default product_photos.RECENT_DAYS)
    that have no picture yet: the app's list of items to photograph. Older
    ones without a picture aren't listed; they come back when bought again."""
    from smart_home import product_photos as _photos
    try:
        days = int(request.args.get('days', _photos.RECENT_DAYS))
    except ValueError:
        return jsonify({'error': 'days must be a whole number'}), 400
    with _conn() as conn:
        items = _photos.needing_photos(conn, days)
    return jsonify({'days': days, 'items': items})


def _nutrition_json(conn, pid: int) -> dict | None:
    row = conn.execute("SELECT * FROM product_nutrition WHERE product_id=?", (pid,)).fetchone()
    return dict(row) if row else None


@app.post("/api/products/<int:pid>/read-photos")
def api_product_read_photos(pid):
    """Read all of the product's photos together again (in one model call)."""
    from smart_home import product_photos as _photos
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone() is None:
            return jsonify({'error': 'Product not found'}), 404
    if _photos.label_is_running(pid):
        return jsonify({'error': 'This product\'s photos are already being read'}), 409
    try:
        _photos.schedule_label_read(_db_path, pid, delay=0)
    except _photos.PhotoError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'ok': True}), 202


@app.get("/api/products/<int:pid>/nutrition")
def api_product_nutrition(pid):
    """A product's nutrition facts per serving (null if it has none), and the
    fields in order with their labels and units."""
    from smart_home import product_photos as _photos
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone() is None:
            return jsonify({'error': 'Product not found'}), 404
        return jsonify({'nutrition': _nutrition_json(conn, pid),
                        'fields': [{'key': k, 'label': l, 'unit': u} for k, l, u in _photos.NUTRITION_FIELDS]})


@app.patch("/api/products/<int:pid>/label")
def api_product_label_update(pid):
    """Correct what's kept from the package that has no other home:
    `ingredients`, `expiration_text` (as printed) and `expiration_date`
    (YYYY-MM-DD); empty clears one."""
    data = request.get_json(silent=True) or {}
    fields = {}
    for k in ('ingredients', 'expiration_text', 'expiration_date'):
        if k in data:
            fields[k] = str(data[k] or '').strip() or None
    if not fields:
        return jsonify({'error': 'Nothing to update'}), 400
    if fields.get('expiration_date'):
        try:
            datetime.date.fromisoformat(fields['expiration_date'])
        except ValueError:
            return jsonify({'error': 'expiration_date must be a date, YYYY-MM-DD'}), 400
    from smart_home import product_photos as _photos
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone() is None:
            return jsonify({'error': 'Product not found'}), 404
        conn.execute("INSERT INTO product_labels (product_id, status) VALUES (?, 'done') ON CONFLICT(product_id) DO NOTHING",
                     (pid,))
        sets = ', '.join(f'{k}=?' for k in fields)
        conn.execute(f"UPDATE product_labels SET {sets} WHERE product_id=?", (*fields.values(), pid))
        return jsonify({'ok': True, 'label': _photos.label_json(conn, pid)})


@app.patch("/api/products/<int:pid>/nutrition")
def api_product_nutrition_update(pid):
    """Correct a product's nutrition facts: any of product_photos.NUTRITION_FIELDS
    (null or "" clears one). Creates them if the product has none yet."""
    from smart_home import product_photos as _photos
    fields, err = _photos.clean_nutrition(request.get_json(silent=True) or {})
    if err:
        return jsonify({'error': err}), 400
    if not fields:
        return jsonify({'error': 'Nothing to update'}), 400
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone() is None:
            return jsonify({'error': 'Product not found'}), 404
        _photos.save_nutrition(conn, pid, fields, edited=True)
        return jsonify({'ok': True, 'nutrition': _nutrition_json(conn, pid)})


@app.get("/api/products/<int:pid>/photo")
def api_product_photo(pid):
    """A product's picture: its most recent photo."""
    with _conn() as conn:
        row = conn.execute("SELECT image_path, media_type FROM product_photos WHERE product_id=? "
                           "AND COALESCE(kind, 'front') = 'front' "
                           "ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    if row is None:
        return jsonify({'error': 'This product has no picture'}), 404
    return _send_photo(row)


_RECEIPT_ITEMS_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Products &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; letter-spacing: -.02em; }
    .nav { margin-bottom: 1rem; }
    .nav a { font-size: .85rem; color: #2e7dd4; text-decoration: none; }
    .nav a:hover { text-decoration: underline; }
    .intro { font-size: .9rem; color: #4a6080; margin-bottom: 1rem; max-width: 52rem; }
    .toolbar { display: flex; gap: .8rem; align-items: center; flex-wrap: wrap; margin-bottom: 1rem; }
    .toolbar input[type=search] { padding: .45rem .7rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .9rem; min-width: 16rem; }
    .toolbar label { font-size: .85rem; color: #4a6080; }
    .count { font-size: .85rem; color: #7a90a8; }
    .wrap { background: #fff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: .88rem; }
    th { text-align: left; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; padding: .7rem .8rem; border-bottom: 1px solid #e8eef4; white-space: nowrap; }
    td { padding: .55rem .8rem; border-bottom: 1px solid #f0f4f8; vertical-align: middle; }
    tr:last-child td { border-bottom: none; }
    .raw { font-family: ui-monospace, Menlo, monospace; font-size: .82rem; }
    .code { font-family: ui-monospace, Menlo, monospace; font-size: .8rem; color: #7a90a8; }
    .muted { color: #7a90a8; font-size: .8rem; }
    .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .name-cell { display: flex; gap: .4rem; align-items: center; min-width: 18rem; }
    .name-cell input { flex: 1; padding: .4rem .6rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .88rem; }
    .qty-cell { display: flex; gap: .25rem; align-items: center; white-space: nowrap; }
    .qty-cell input { width: 4.5rem; padding: .4rem .5rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .88rem; text-align: right; }
    .qty-cell select { padding: .38rem .3rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .85rem; background: #fff; }
    .dirty { border-color: #e07820 !important; }
    .name-cell button { background: #2e7dd4; color: #fff; border: none; border-radius: 6px; padding: .4rem .8rem; cursor: pointer; font-size: .82rem; }
    .name-cell button:disabled { background: #aabbc8; cursor: default; }
    .status { font-size: .78rem; min-width: 4rem; }
    .status.ok { color: #2db37a; }
    .status.err { color: #b00; }
    .empty { padding: 2rem; text-align: center; color: #7a90a8; }
    .thumb { width: 44px; height: 44px; object-fit: cover; border-radius: 6px; display: block; background: #f0f4f8; }
    .no-thumb { width: 44px; height: 44px; border-radius: 6px; border: 1px dashed #d0dce8; }
    .cat-cell { min-width: 10rem; }
    .cat-cell select, .cat-cell input { display: block; margin-top: .25rem; width: 100%; padding: .35rem .4rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .82rem; background: #fff; }
      .prod-link { color: #1a2535; font-weight: 600; text-decoration: none; }
    .prod-link:hover { color: #2e7dd4; text-decoration: underline; }
  </style>
</head>
<body>
  <h1>Products</h1>
  <p class="intro">Pictures come from the Products tab in the app. Every line on a receipt points to a product. Lines printed differently, even at different stores,
  can point to the same product: use <b>Change product</b> on a receipt to pick which one. A new receipt line is matched
  to the product its printed text or item number was linked to before, else to a product with the same name, else a
  new product is made. A product&rsquo;s name comes from a photo of it: read on the
  <a href="/receipts/photos">Product Photos</a> page, then <b>Use</b>. The default quantity is the amount in one
  purchase (e.g. a 21.7&nbsp;oz pizza); a quantity on a receipt line, such as a printed weight, overrides it.</p>
  <div class="toolbar">
    <input type="search" id="filter" placeholder="Filter by name, printed text or store">
    <span class="count" id="count"></span>
    <a href="/receipts/photos" style="font-size:.85rem;color:#2e7dd4;text-decoration:none">Manage product photos &rarr;</a>
  </div>
  <div class="wrap">
    <table>
      <thead><tr>
        <th></th><th>Product</th><th>Printed as</th><th>Store</th><th class="num">Bought</th><th class="num">Last price</th>
        <th title="Where the product goes (sort them one at a time on Sort into zones), and its Amazon category">Zone</th><th>Default quantity</th><th></th><th></th>
      </tr></thead>
      <tbody id="rows"><tr><td colspan="10" class="empty">Loading&hellip;</td></tr></tbody>
    </table>
  </div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '\u26a0 ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
async function fetchJSON(url, opts) {
  const r = await fetch(url, opts);
  let data = null;
  try { data = await r.json(); } catch (e) { /* non-JSON error body; reported below */ }
  if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status} ${r.statusText}`);
  return data;
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

let items = [], zones = [], NO_ZONE = 'none';

// Where the product goes; saves as soon as one is picked
function zoneSelect(it) {
  const opt = (v, t) => `<option value="${esc(v)}"${(it.zone || '') === v ? ' selected' : ''}>${esc(t)}</option>`;
  return `<select data-zone title="Saves as soon as you pick one">${opt('', 'Not sorted')}${zones.map(z => opt(z, z)).join('')}${opt(NO_ZONE, 'No zone')}</select>`;
}

function render() {
  const q = document.getElementById('filter').value.trim().toLowerCase();
  const shown = items.filter(it => !q || [it.name, it.printed, it.merchants, it.zone, (it.amazon_category || []).join(' '), (it.category_path || []).join(' ')]
    .some(v => v && String(v).toLowerCase().includes(q)));
  document.getElementById('count').textContent = `${shown.length} of ${items.length} products`;
  const tbody = document.getElementById('rows');
  if (!shown.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="empty">${items.length ? 'No products match.' : 'No products yet. Scan a receipt in the app.'}</td></tr>`;
    return;
  }
  tbody.innerHTML = shown.map(it => {
    const idx = items.indexOf(it);
    return `<tr data-idx="${idx}">
      <td>${it.photo_id ? `<a href="/receipts/photos#photo-${it.photo_id}" title="Reassign this picture"><img class="thumb" loading="lazy" src="/api/product-photos/${it.photo_id}/image" alt=""></a>` : '<div class="no-thumb" title="No picture yet. Take one in the Products tab of the app, or assign one on the Product Photos page."></div>'}</td>
      <td><a class="prod-link" href="/receipts/products/${it.id}">${esc(it.name || '(no name)')}</a></td>
      <td>${it.printed ? it.printed.split(' | ').map(t => `<div class="raw">${esc(t)}</div>`).join('') : '<span class="muted">(entered by hand)</span>'}</td>
      <td class="muted">${esc(it.merchants) || '&mdash;'}</td>
      <td class="num">${it.times_bought}&times;<div class="muted">${esc(it.last_bought)}</div></td>
      <td class="num">${it.last_price == null ? '&mdash;' : '$' + Number(it.last_price).toFixed(2)}</td>
      <td class="cat-cell">${zoneSelect(it)}${(it.category_path || []).length ? `<div><a href="/receipts/products/${it.id}">${esc(it.category_path.join(' \\u203a '))}</a></div>` : ''}${it.amazon_subcategory ? `<div class="muted" title="${esc((it.amazon_category || []).join(' \\u203a '))}">${esc(it.amazon_subcategory)}</div>` : ''}</td>
      <td><div class="qty-cell">
        <input type="text" data-f="quantity" inputmode="decimal" value="${it.quantity ?? ''}" placeholder="none">
        <select data-f="unit">${UNITS.map(u => `<option${u === (it.unit || 'oz') ? ' selected' : ''}>${u}</option>`).join('')}</select>
      </div></td>
      <td><div class="name-cell"><button data-save disabled>Save</button></div></td>
      <td class="status"></td>
    </tr>`;
  }).join('');
}

const UNITS = ['oz', 'lb', 'ea'];

function rowValues(tr) {
  const get = f => tr.querySelector(`[data-f="${f}"]`).value.trim();
  return {quantity: get('quantity'), unit: get('unit')};
}
// Which fields differ from what's saved, as an API body (null if none)
function changes(tr) {
  const it = items[+tr.dataset.idx], v = rowValues(tr), body = {};
  const savedQty = it.quantity == null ? '' : String(it.quantity);
  if (v.quantity !== savedQty || (v.quantity && v.unit !== it.unit)) {
    body.quantity = v.quantity === '' ? null : +v.quantity;
    body.unit = v.quantity === '' ? null : v.unit;
  }
  return Object.keys(body).length ? body : null;
}
function markDirty(tr) {
  const it = items[+tr.dataset.idx], v = rowValues(tr);
  tr.querySelector('[data-f="quantity"]').classList.toggle('dirty',
    v.quantity !== (it.quantity == null ? '' : String(it.quantity)) || (!!v.quantity && v.unit !== it.unit));
  tr.querySelector('[data-save]').disabled = !changes(tr);
}

async function save(tr) {
  const it = items[+tr.dataset.idx];
  const body = changes(tr);
  const status = tr.querySelector('.status');
  if (!body) return;
  if ('quantity' in body && body.quantity !== null && !(body.quantity > 0)) {
    status.className = 'status err';
    status.textContent = 'Quantity must be a number above 0';
    return;
  }
  tr.querySelector('[data-save]').disabled = true;
  status.className = 'status';
  status.textContent = 'Saving\u2026';
  try {
    const res = await fetchJSON(`/api/products/${it.id}`, {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if ('quantity' in body) { it.quantity = body.quantity; it.unit = body.unit; }
    tr.querySelector('[data-f="quantity"]').value = it.quantity ?? '';
    markDirty(tr);
    status.className = 'status ok';
    status.textContent = 'Saved';
  } catch (e) {
    markDirty(tr);
    status.className = 'status err';
    status.textContent = 'Failed';
    showNetworkError(`Could not save product: ${e.message}`);
  }
}

const rowsEl = document.getElementById('rows');
rowsEl.addEventListener('input', e => { if (e.target.dataset.f) markDirty(e.target.closest('tr')); });
rowsEl.addEventListener('change', e => {
  const tr = e.target.closest('tr');
  if (e.target.matches('[data-zone]')) { setZone(tr, e.target.value || null); return; }
  if (e.target.dataset.f) markDirty(tr);
});
async function setZone(tr, zone) {
  const it = items[+tr.dataset.idx], status = tr.querySelector('.status');
  status.className = 'status'; status.textContent = 'Saving\\u2026';
  try {
    await fetchJSON(`/api/products/${it.id}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'},
                                              body: JSON.stringify({zone})});
    it.zone = zone;
    status.className = 'status ok'; status.textContent = 'Saved';
  } catch (e) {
    status.className = 'status err'; status.textContent = 'Failed';
    showNetworkError(`Could not save the zone: ${e.message}`);
    tr.querySelector('[data-zone]').value = it.zone || '';
  }
}
rowsEl.addEventListener('keydown', e => {
  if (e.key === 'Enter' && e.target.dataset.f) save(e.target.closest('tr'));
});
rowsEl.addEventListener('click', e => {
  if (e.target.matches('[data-save]')) save(e.target.closest('tr'));
});
document.getElementById('filter').addEventListener('input', render);
// /receipts/items?q=Kitchen opens filtered (the /zones page links here)
document.getElementById('filter').value = new URLSearchParams(location.search).get('q') || '';

Promise.all([fetchJSON('/api/products'), fetchJSON('/api/receipts/config')])
  .then(([data, cfg]) => { items = data.products; zones = cfg.zones; NO_ZONE = cfg.no_zone; clearNetworkError(); render(); })
  .catch(e => {
    showNetworkError(`Could not load products: ${e.message}`);
    document.getElementById('rows').innerHTML =
      `<tr><td colspan="10" class="empty">Could not load products: ${esc(e.message)}</td></tr>`;
  });
</script>
</body>
</html>"""


# Shared by the Utilities pages
_UTILITY_JS = """
const UTILITY_COLORS = {Electricity: '#e0a800', Water: '#2e7dd4', Propane: '#e07820', 'Natural Gas': '#9b59b6',
                        Internet: '#2db37a', Phone: '#1abc9c', Trash: '#7f8c8d', Sewer: '#8e6e53',
                        Insurance: '#c0392b', Hosting: '#5865f2', 'Heating Fuel': '#a0522d',
                        'Water Softener Salt': '#7fb3d5', Other: '#34495e'};
// "every 6 months" for a bill covering several months, '' for one month
function fmtPeriod(b) { return b.period_months > 1 ? `every ${b.period_months} months` : ''; }
// How a propane bill is spread (a span from /api/utilities/summary): until
// the next bill, or for an open one, an estimate from earlier usage
function fmtSpan(span, b) {
  if (!span) return '';
  // The lease fee is spread over 12 months on its own
  const total = b.total == null ? null : b.total - (b.lease_fee || 0);
  const perMonth = total != null ? ` \\u00b7 ${money(total / span.days * 30.44)} a month` : '';
  if (span.final) return `Lasted ${span.days} days${perMonth}`;
  const elapsed = Math.round((Date.now() - new Date(span.start + 'T00:00')) / 864e5) + 1;
  if (span.estimated_days == null) return `Spread until the next bill (${elapsed} days so far)`;
  const over = elapsed > span.estimated_days;
  return `Estimated from ${esc(span.rate_basis)} to last ${span.estimated_days} days` + (over ? `, now ${elapsed}` : '')
    + ` \\u00b7 spread until the next bill`;
}
// Unit suggested when entering a bill by hand
const USAGE_UNITS = {Electricity: 'kWh', Water: 'gal', Propane: 'gal', 'Natural Gas': 'therm'};
function fmtUsage(b) {
  return b.usage_amount == null ? '' : `${(+b.usage_amount.toFixed(2)).toLocaleString()} ${esc(b.usage_unit || '')}`;
}
// Amount per unit used; small ones (water by the gallon) are given per 1,000 units.
// A printed price per unit (propane's price per gallon) is used as is, so a
// tank lease fee on the bill doesn't inflate it.
function unitCost(b) {
  if (b.unit_price != null) return `${money(b.unit_price)} per ${esc(b.usage_unit || 'unit')}`;
  if (b.total == null || !b.usage_amount) return '';
  const c = b.total / b.usage_amount, unit = esc(b.usage_unit || '');
  return c < 0.1 ? `${money(c * 1000)} per 1,000 ${unit}` : `${money(c)} per ${unit}`;
}
"""


_UTILITIES_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Utilities &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <style>__COMMON_CSS__
    .periods { display: flex; gap: .4rem; flex-wrap: wrap; margin-bottom: 1rem; }
    .periods button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; }
    .periods button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .grand { font-size: 2rem; font-weight: 700; font-variant-numeric: tabular-nums; }
    .layout { display: grid; grid-template-columns: minmax(0, 2fr) minmax(16rem, 1fr); gap: 1.2rem; align-items: start; }
    @media (max-width: 800px) { .layout { grid-template-columns: 1fr; } }
    .swatch { display: inline-block; width: .7rem; height: .7rem; border-radius: 2px; margin-right: .5rem; vertical-align: middle; }
    tr.bill { cursor: pointer; }
    tr.bill:hover td { background: #f7fafc; }
    .form { display: grid; grid-template-columns: 1fr 1fr; gap: .7rem; }
    .form label { display: block; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; margin-bottom: .25rem; }
    .form input, .form select { width: 100%; }
    .form .wide { grid-column: 1 / -1; }
    .usage { display: flex; gap: .4rem; }
    .usage input:last-child { width: 5rem; flex: none; }
    .propane-only { display: none; }
    .form.propane .propane-only { display: block; }
    .form.propane .not-propane { display: none; }
  </style>
</head>
<body>
  <h1>Utilities</h1>
  <div class="periods" id="periods">
    <button data-months="1">This month</button>
    <button data-months="3">3 months</button>
    <button data-months="6">6 months</button>
    <button data-months="12" class="active">12 months</button>
    <button data-months="120">All</button>
  </div>
  <div class="layout">
    <div>
      <div class="card">
        <h2>Spent on utilities</h2>
        <div class="grand" id="grand">&hellip;</div>
        <div class="muted" id="n-bills"></div>
        <div id="chart-wrap" style="margin-top:1rem;display:none"><canvas id="chart" height="110"></canvas></div>
      </div>
      <div class="card">
        <h2>Bills</h2>
        <table>
          <thead><tr><th>Billing date</th><th>Utility</th><th>Company</th><th class="num">Usage</th><th class="num">Cost per unit</th><th class="num">Amount</th></tr></thead>
          <tbody id="bills"><tr><td colspan="6" class="muted">Loading&hellip;</td></tr></tbody>
        </table>
        <div class="muted" style="margin-top:.8rem">Photograph a paper bill with the app&rsquo;s receipt camera; it&rsquo;s recognized as a bill and shows up here. Wood pellets and water softener salt on a store receipt count here too, with their share of the tax. A bill that covers several months is spread over them. A propane bill is spread day by day until the next one; the latest is spread at the rate earlier deliveries were used, and finalized when the next bill comes.</div>
      </div>
      <div class="card">
        <h2>Bills from email</h2>
        <div id="email-status" class="muted">Loading&hellip;</div>
        <div class="actions" style="margin:.6rem 0"><button class="btn secondary" id="email-check">Check email now</button></div>
        <table>
          <thead><tr><th>Received</th><th>Email</th><th>Result</th><th></th></tr></thead>
          <tbody id="emails"></tbody>
        </table>
      </div>
    </div>
    <div>
      <div class="card">
        <h2>By utility</h2>
        <table><tbody id="totals"></tbody></table>
      </div>
      <div class="card">
        <h2>Propane tank</h2>
        <div id="tank-status" class="muted">Loading&hellip;</div>
        <div class="form" style="margin-top:.8rem">
          <div><label for="t-date">Reading date</label><input type="date" id="t-date"></div>
          <div><label for="t-pct">Tank gauge %</label><input type="text" id="t-pct" inputmode="decimal" placeholder="e.g. 21"></div>
          <div class="wide actions"><button class="btn" id="t-add">Record reading</button> <span id="t-msg" class="muted"></span></div>
        </div>
        <table style="margin-top:.6rem"><tbody id="tank-readings"></tbody></table>
        <div class="form" style="margin-top:.8rem">
          <div><label for="t-size">Tank size (gal)</label><input type="text" id="t-size" inputmode="decimal" placeholder="e.g. 500"></div>
          <div class="actions" style="align-self:end"><button class="btn secondary" id="t-size-save">Save size</button></div>
        </div>
        <div class="muted" style="margin-top:.6rem">A reading on a delivery&rsquo;s date counts as after the delivery. With two readings, usage comes from the drop in the tank (plus anything delivered in between) instead of from the bills.</div>
      </div>
      <div class="card">
        <h2>Add a bill by hand</h2>
        <div class="form" id="add-form">
          <div><label for="f-utility">Utility</label><select id="f-utility"></select></div>
          <div><label for="f-merchant">Company</label><input type="text" id="f-merchant" list="companies"><datalist id="companies"></datalist></div>
          <div><label for="f-date">Billing date</label><input type="date" id="f-date"></div>
          <div><label for="f-total">Amount</label><input type="text" id="f-total" inputmode="decimal" placeholder="0.00"></div>
          <div class="wide not-propane"><label for="f-usage">Usage (optional)</label>
            <div class="usage"><input type="text" id="f-usage" inputmode="decimal" placeholder="e.g. 1440"><input type="text" id="f-unit" placeholder="unit"></div></div>
          <div class="propane-only"><label for="f-gallons">Gallons</label><input type="text" id="f-gallons" inputmode="decimal" placeholder="e.g. 150"></div>
          <div class="propane-only"><label for="f-price">Price per gallon</label><input type="text" id="f-price" inputmode="decimal" placeholder="0.000"></div>
          <div class="propane-only"><label for="f-lease">Annual tank lease fee</label><input type="text" id="f-lease" inputmode="decimal" placeholder="0.00 (optional)"></div>
          <div class="propane-only"><label for="f-reconnect">Tank reconnection fee</label><input type="text" id="f-reconnect" inputmode="decimal" placeholder="0.00 (optional)"></div>
          <div class="propane-only"><label for="f-tax">Tax</label><input type="text" id="f-tax" inputmode="decimal" placeholder="0.00 (optional)"></div>
          <div class="propane-only wide muted">For a bill with no propane delivered (e.g. the yearly lease on its own), enter 0 gallons.</div>
          <div class="propane-only wide muted" id="f-calc"></div>
          <div><label for="f-months">Months covered</label><input type="number" id="f-months" min="1" max="24" value="1"></div>
          <div class="wide actions"><button class="btn" id="f-save">Add bill</button> <span id="f-status" class="muted"></span></div>
        </div>
      </div>
    </div>
  </div>
<script>__COMMON_JS____UTILITY_JS__
let months = 12, chart = null, bills = [], spans = {}, fuel = [];

function renderSummary(s) {
  document.getElementById('grand').textContent = money(s.grand_total);
  const monthsSeen = [...new Set(s.rows.map(r => r.month))].sort();
  const avg = monthsSeen.length > 1 ? ` \\u00b7 ${money(s.grand_total / monthsSeen.length)} a month on average` : '';
  document.getElementById('n-bills').textContent = `${s.n_bills} bill${s.n_bills === 1 ? '' : 's'} since ${s.start}${avg}`;
  document.getElementById('totals').innerHTML = s.totals.length ? s.totals.map(t => {
    const latest = bills.find(b => b.status === 'done' && (b.utility || 'Other') === t.utility);
    return `<tr>
      <td><span class="swatch" style="background:${UTILITY_COLORS[t.utility] || '#34495e'}"></span>${esc(t.utility)}
        ${latest ? `<div class="muted">Last: ${money(latest.total)}${latest.usage_amount != null ? ' for ' + fmtUsage(latest) : ''}</div>` : ''}</td>
      <td class="num muted">${t.n_bills} bill${t.n_bills === 1 ? '' : 's'}</td>
      <td class="num">${money(t.amount)}</td></tr>`;
  }).join('') : '<tr><td class="muted">No bills in this period.</td></tr>';

  const wrap = document.getElementById('chart-wrap');
  if (monthsSeen.length < 2) { wrap.style.display = 'none'; return; }
  wrap.style.display = '';
  const datasets = s.totals.map(t => ({
    label: t.utility, backgroundColor: UTILITY_COLORS[t.utility] || '#34495e',
    data: monthsSeen.map(m => (s.rows.find(r => r.month === m && r.utility === t.utility) || {}).amount || 0),
  }));
  const labels = monthsSeen.map(m => new Date(m + '-15').toLocaleDateString(undefined, {month: 'short', year: 'numeric'}));
  if (chart) chart.destroy();
  chart = new Chart(document.getElementById('chart'), {
    type: 'bar', data: {labels, datasets},
    options: {
      animation: false,
      plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } },
                 tooltip: { callbacks: { label: ctx => ` ${ctx.dataset.label}: ${money(ctx.raw)}` } } },
      scales: { x: { stacked: true, grid: { display: false } },
                y: { stacked: true, ticks: { callback: v => '$' + v } } },
    },
  });
}

function renderBills() {
  const tbody = document.getElementById('bills');
  if (!bills.length && !fuel.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="muted">No bills yet.</td></tr>';
    return;
  }
  // Utilities from store receipts (wood pellets, softener salt), among the bills by date
  const day = b => b.purchase_date || b.uploaded_at.slice(0, 10);
  const rows = [...bills.map(b => ({day: day(b), b})), ...fuel.map(f => ({day: f.day, f}))]
    .sort((x, y) => y.day.localeCompare(x.day));
  tbody.innerHTML = rows.map(({b, f}) => f ? `<tr class="bill" data-receipt="${f.receipt_id}">
      <td>${esc(f.day)}</td>
      <td><span class="swatch" style="background:${UTILITY_COLORS[f.utility] || UTILITY_COLORS.Other}"></span>${esc(f.utility)}</td>
      <td>${esc(f.merchant || '')}<div class="muted">${esc(f.items || '')}</div></td>
      <td class="num"></td><td class="num muted"></td>
      <td class="num">${money(f.amount)}<div class="muted">from a receipt, with tax</div></td></tr>` : `<tr class="bill" data-id="${b.id}">
      <td>${esc(b.purchase_date || b.uploaded_at.slice(0, 10))}</td>
      <td><span class="swatch" style="background:${UTILITY_COLORS[b.utility] || '#34495e'}"></span>${esc(b.utility || 'Other')}</td>
      <td>${esc(b.merchant || '')}</td>
      <td class="num">${fmtUsage(b)}</td>
      <td class="num muted">${unitCost(b)}</td>
      <td class="num">${money(b.total)}${fmtPeriod(b) ? `<div class="muted">${fmtPeriod(b)}</div>` : ''}${
        spans[b.id] ? `<div class="muted">${fmtSpan(spans[b.id], b)}</div>`
        : b.utility === 'Propane' && b.usage_amount === 0 ? '<div class="muted">Fees only, no delivery</div>' : ''}</td></tr>`).join('');
  // Companies already billed for the chosen utility, for the hand-entry form
  updateCompanies();
}

function updateCompanies() {
  const u = document.getElementById('f-utility').value;
  const names = [...new Set(bills.filter(b => b.utility === u && b.merchant).map(b => b.merchant))];
  document.getElementById('companies').innerHTML = names.map(n => `<option value="${esc(n)}">`).join('');
}

async function load() {
  try {
    const [list, s] = await Promise.all([
      fetchJSON('/api/receipts?kind=bill&limit=1000'),
      fetchJSON(`/api/utilities/summary?months=${months}`),
    ]);
    clearNetworkError();
    bills = list.receipts;
    spans = s.spans || {};
    fuel = s.fuel_purchases || [];
    renderBills();
    renderSummary(s);
  } catch (e) {
    showNetworkError(`Could not load utilities: ${e.message}`);
  }
}

document.getElementById('periods').addEventListener('click', e => {
  const b = e.target.closest('button[data-months]');
  if (!b) return;
  months = +b.dataset.months;
  document.querySelectorAll('#periods button').forEach(x => x.classList.toggle('active', x === b));
  load();
});
const EMAIL_RESULTS = {imported: 'Added', skipped: 'Skipped', error: 'Failed', processing: 'Reading\\u2026'};
let emailTimer = null;
async function loadEmail() {
  clearTimeout(emailTimer);
  const status = document.getElementById('email-status'), tbody = document.getElementById('emails');
  let d;
  try {
    d = await fetchJSON('/api/utilities/email');
  } catch (e) {
    status.innerHTML = `<span class="err">Could not load email status: ${esc(e.message)}</span>`;
    return;
  }
  document.getElementById('email-check').disabled = !d.connected || d.checking;
  if (!d.connected) {
    status.innerHTML = 'Gmail isn\\u2019t connected. On tank2, run <code>smart-home gmail-setup</code>.';
    tbody.innerHTML = '';
    return;
  }
  const last = d.checks[0];
  let html = `Reads emails matching <code>${esc(d.query)}</code> every hour.`;
  if (d.checking) html += ' Checking now\\u2026';
  else if (!last) html += ' Not checked yet.';
  else if (!last.ok) html += `<div class="warn err">The last check (${esc(last.ts)}) failed: ${esc(last.error)}</div>`;
  else html += ` Last checked ${esc(last.ts)}: ${last.n_new} new, ${last.n_imported} added.`
               + (last.error ? ` <span class="err">${esc(last.error)}</span>` : '');
  status.innerHTML = html;
  tbody.innerHTML = d.emails.length ? d.emails.map(e => `<tr>
      <td class="muted">${esc(e.received_at.slice(0, 10))}</td>
      <td>${esc(e.subject)}<div class="muted">${esc(e.sender)}</div></td>
      <td class="${e.status === 'error' ? 'err' : ''}">${e.status === 'imported' && e.receipt_id
          ? `<a href="/utilities/${e.receipt_id}">Added</a>` : esc(EMAIL_RESULTS[e.status] || e.status)}
        ${e.reason ? `<div class="muted">${esc(e.reason)}</div>` : ''}</td>
      <td>${e.status === 'processing' ? '' : `<button class="btn secondary" data-read="${esc(e.message_id)}">Read again</button>`}</td></tr>`).join('')
    : '<tr><td colspan="4" class="muted">No bill emails found yet.</td></tr>';
  if (d.checking || d.emails.some(e => e.status === 'processing')) emailTimer = setTimeout(() => { loadEmail(); load(); }, 5000);
}
document.getElementById('email-check').addEventListener('click', async () => {
  try {
    await fetchJSON('/api/utilities/email/check', {method: 'POST'});
  } catch (e) {
    showNetworkError(`Could not check email: ${e.message}`);
  }
  loadEmail();
});
document.getElementById('emails').addEventListener('click', async e => {
  const b = e.target.closest('button[data-read]');
  if (!b) return;
  b.disabled = true;
  try {
    await fetchJSON(`/api/utilities/email/${encodeURIComponent(b.dataset.read)}/read`, {method: 'POST'});
  } catch (err) {
    showNetworkError(`Could not read the email again: ${err.message}`);
  }
  loadEmail();
});
document.getElementById('bills').addEventListener('click', e => {
  const tr = e.target.closest('tr.bill');
  if (tr) location.href = tr.dataset.receipt ? `/receipts/${tr.dataset.receipt}` : `/utilities/${tr.dataset.id}`;
});

const utilitySel = document.getElementById('f-utility');
const isPropane = () => utilitySel.value === 'Propane';
function setUtilityForm() {
  document.getElementById('f-unit').value = USAGE_UNITS[utilitySel.value] || '';
  document.getElementById('add-form').classList.toggle('propane', isPropane());
}
utilitySel.addEventListener('change', () => { setUtilityForm(); updateCompanies(); });
// Propane: amount = gallons x price per gallon + tank lease + reconnection fee + tax
const num = id => { const t = document.getElementById(id).value.replace(/[$,\\s]/g, ''); return t === '' ? null : +t; };
const PROPANE_EXTRAS = [['f-lease', 'lease'], ['f-reconnect', 'reconnection'], ['f-tax', 'tax']];
['f-gallons', 'f-price', ...PROPANE_EXTRAS.map(e => e[0])].forEach(id => document.getElementById(id).addEventListener('input', () => {
  const g = num('f-gallons'), p = num('f-price'), calc = document.getElementById('f-calc');
  const extras = PROPANE_EXTRAS.map(([id, what]) => [num(id) || 0, what]);
  // Zero gallons is a fees-only bill (e.g. the yearly lease on its own): no price needed
  if (g == null || (g && p == null) || isNaN(g) || isNaN(p) || extras.some(([v]) => isNaN(v))) { calc.textContent = ''; return; }
  const t = (g ? g * p : 0) + extras.reduce((sum, [v]) => sum + v, 0);
  document.getElementById('f-total').value = t.toFixed(2);
  const parts = extras.filter(([v]) => v).map(([v, what]) => `${money(v)} ${what}`);
  calc.textContent = g ? `${g.toLocaleString()} gal \\u00d7 ${money(p)}` + parts.map(x => ` + ${x}`).join('') + ` = ${money(t)}`
                       : `No propane delivered: ${parts.join(' + ') || 'no fees'} = ${money(t)}`;
}));
document.getElementById('f-date').value = new Date().toLocaleDateString('en-CA');
document.getElementById('f-save').addEventListener('click', async () => {
  const status = document.getElementById('f-status');
  const val = id => document.getElementById(id).value.trim();
  const total = parseFloat(val('f-total').replace(/[$,]/g, ''));
  if (!val('f-merchant')) { status.className = 'err'; status.textContent = 'Enter the company.'; return; }
  if (!val('f-date')) { status.className = 'err'; status.textContent = 'Enter the billing date.'; return; }
  if (isNaN(total)) { status.className = 'err'; status.textContent = 'Enter the amount.'; return; }
  const body = {utility: utilitySel.value, merchant: val('f-merchant'), purchase_date: val('f-date'),
                total, usage_amount: val('f-usage').replace(/,/g, '') || null, usage_unit: val('f-unit') || null,
                period_months: val('f-months') || null};
  if (isPropane()) {
    for (const [id, what] of [['f-gallons', 'gallons'], ['f-price', 'price per gallon'], ['f-lease', 'lease fee'],
                              ['f-reconnect', 'reconnection fee'], ['f-tax', 'tax']])
      if (Number.isNaN(num(id))) { status.className = 'err'; status.textContent = `The ${what} isn\\u2019t a number.`; return; }
    Object.assign(body, {usage_amount: num('f-gallons'), usage_unit: 'gal', unit_price: num('f-price'), lease_fee: num('f-lease'),
                         reconnect_fee: num('f-reconnect'), tax: num('f-tax')});
  }
  status.className = 'muted'; status.textContent = 'Saving\\u2026';
  try {
    await sendJSON('/api/utilities/bills', 'POST', body);
    status.textContent = 'Added';
    ['f-merchant', 'f-total', 'f-usage', 'f-gallons', 'f-price', 'f-lease', 'f-reconnect', 'f-tax'].forEach(id => { document.getElementById(id).value = ''; });
    document.getElementById('f-calc').textContent = '';
    document.getElementById('f-months').value = 1;
    await load();
  } catch (e) {
    status.className = 'err'; status.textContent = 'Could not add bill: ' + e.message;
  }
});

async function loadTank() {
  const status = document.getElementById('tank-status');
  let t;
  try {
    t = await fetchJSON('/api/utilities/propane');
  } catch (e) {
    status.innerHTML = `<span class="err">Could not load the propane tank: ${esc(e.message)}</span>`;
    return;
  }
  const size = document.getElementById('t-size');
  if (document.activeElement !== size) size.value = t.tank_gallons ?? '';
  let html = '';
  if (!t.tank_gallons) html = 'Enter the tank&rsquo;s size to turn gauge readings into gallons.';
  else if (!t.burn) html = t.readings.length ? 'Record another reading (at least a day later) to measure usage.'
                                             : 'No readings yet.';
  else {
    html = `Burning about <strong>${t.burn.gallons_per_day.toFixed(1)} gal a day</strong> (${(t.burn.gallons_per_day * 30.44).toFixed(0)} a month), over ${t.burn.over_days} days of readings.`;
    if (t.now) html += `<div>About ${t.now.percent}% (${t.now.gallons} gal) today, roughly ${t.now.days_left} days until empty.</div>`;
  }
  status.innerHTML = html;
  document.getElementById('tank-readings').innerHTML = t.readings.map(r => `<tr>
      <td>${esc(r.read_on)}</td><td class="num">${r.percent}%</td>
      <td class="num">${t.tank_gallons ? Math.round(r.percent / 100 * t.tank_gallons) + ' gal' : ''}</td>
      <td class="num"><button class="btn secondary" data-del-reading="${r.id}">Delete</button></td></tr>`).join('');
}
document.getElementById('t-date').value = new Date().toLocaleDateString('en-CA');
document.getElementById('t-add').addEventListener('click', async () => {
  const msg = document.getElementById('t-msg');
  const pct = document.getElementById('t-pct').value.replace('%', '').trim();
  if (pct === '' || isNaN(+pct)) { msg.className = 'err'; msg.textContent = 'Enter the gauge reading, e.g. 21.'; return; }
  msg.className = 'muted'; msg.textContent = 'Saving\\u2026';
  try {
    await sendJSON('/api/utilities/propane/readings', 'POST', {read_on: document.getElementById('t-date').value, percent: +pct});
    msg.textContent = 'Recorded';
    document.getElementById('t-pct').value = '';
    await Promise.all([loadTank(), load()]);
  } catch (e) {
    msg.className = 'err'; msg.textContent = 'Could not record it: ' + e.message;
  }
});
document.getElementById('t-size-save').addEventListener('click', async () => {
  const msg = document.getElementById('t-msg');
  try {
    await sendJSON('/api/utilities/propane/tank', 'PUT', {gallons: document.getElementById('t-size').value.trim()});
    msg.className = 'muted'; msg.textContent = 'Tank size saved';
    await Promise.all([loadTank(), load()]);
  } catch (e) {
    msg.className = 'err'; msg.textContent = 'Could not save the size: ' + e.message;
  }
});
document.getElementById('tank-readings').addEventListener('click', async e => {
  const b = e.target.closest('button[data-del-reading]');
  if (!b || !confirm('Delete this reading?')) return;
  try {
    await fetchJSON(`/api/utilities/propane/readings/${b.dataset.delReading}`, {method: 'DELETE'});
    await Promise.all([loadTank(), load()]);
  } catch (err) {
    showNetworkError(`Could not delete the reading: ${err.message}`);
  }
});
loadTank();

fetchJSON('/api/receipts/config')
  .then(c => {
    utilitySel.innerHTML = c.utilities.map(u => `<option>${esc(u)}</option>`).join('');
    setUtilityForm();
  })
  .catch(e => showNetworkError(`Could not load utility types: ${e.message}`))
  .finally(load);
loadEmail();
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS) \
    .replace("__UTILITY_JS__", _UTILITY_JS)


_UTILITY_BILL_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Utility bill &mdash; Smart Home</title>
  <style>__COMMON_CSS__
    .layout { display: grid; grid-template-columns: minmax(0, 3fr) minmax(16rem, 2fr); gap: 1.2rem; align-items: start; }
    @media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
    .bill { border-top: 6px solid var(--accent, #34495e); }
    .eyebrow { font-size: .78rem; font-weight: 700; text-transform: uppercase; letter-spacing: .08em; color: var(--accent, #34495e); }
    .company { font-size: 1.25rem; font-weight: 600; margin: .15rem 0 1rem; }
    .figures { display: flex; flex-wrap: wrap; gap: 1.2rem 2.4rem; margin-bottom: .4rem; }
    .figure .v { font-size: 1.9rem; font-weight: 700; font-variant-numeric: tabular-nums; line-height: 1.1; }
    .figure .l { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; }
    .figure .s { font-size: .82rem; color: #7a90a8; margin-top: .15rem; }
    .compare { font-size: .85rem; color: #4a6080; margin-top: .6rem; }
    .up { color: #b00; } .down { color: #1d7a50; }
    .form { display: grid; grid-template-columns: repeat(auto-fill, minmax(11rem, 1fr)); gap: .8rem; margin-bottom: 1rem; }
    .form label { display: block; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; margin-bottom: .25rem; }
    .form input, .form select { width: 100%; }
    .usage { display: flex; gap: .3rem; }
    .usage input:last-child { width: 4.5rem; flex: none; }
    .propane-only { display: none; }
    .form.propane .propane-only { display: block; }
    .actions { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }
    .photo { position: sticky; top: 1rem; }
    .photo img { width: 100%; border-radius: 8px; display: block; cursor: zoom-in; }
    .email-body { white-space: pre-wrap; font: .82rem/1.45 inherit; max-height: 70vh; overflow: auto; margin: .6rem 0 0; color: #2c3e50; }
    .charges-head { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; }
    .charges { width: 100%; border-collapse: collapse; font-size: .88rem; }
    .charges td { padding: .4rem .3rem; border-bottom: 1px solid #f0f4f8; vertical-align: top; }
    .charges td.amt { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .charges .detail { font-size: .76rem; color: #7a90a8; }
    .charges tr.total td { font-weight: 700; border-bottom: none; border-top: 2px solid #e8eef4; }
  </style>
</head>
<body>
  <h1 id="title">Utility bill</h1>
  <div id="banners"></div>
  <div class="layout">
    <div>
      <div class="card bill" id="bill-card">
        <div class="eyebrow" id="eyebrow"></div>
        <div class="company" id="company"></div>
        <div class="figures" id="figures"></div>
        <div class="compare" id="compare"></div>
      </div>
      <div class="card" id="charges-card" style="display:none">
        <div class="charges-head"><h2>Charges</h2><a id="pdf-link" target="_blank" style="display:none">View the bill PDF</a></div>
        <table class="charges" id="charges"></table>
      </div>
      <div class="card" id="edit-card">
        <h2>Correct the bill</h2>
        <div class="form" id="edit-form">
          <div><label for="utility">Utility</label><select id="utility"></select></div>
          <div><label for="merchant">Company</label><input type="text" id="merchant"></div>
          <div><label for="purchase_date">Billing date</label><input type="date" id="purchase_date"></div>
          <div><label for="usage_amount">Usage</label><div class="usage"><input type="text" id="usage_amount" inputmode="decimal" placeholder="e.g. 1440"><input type="text" id="usage_unit" placeholder="unit"></div></div>
          <div class="propane-only"><label for="unit_price">Price per gallon</label><input type="text" id="unit_price" inputmode="decimal" placeholder="0.000"></div>
          <div class="propane-only"><label for="lease_fee">Annual tank lease fee</label><input type="text" id="lease_fee" inputmode="decimal" placeholder="0.00"></div>
          <div class="propane-only"><label for="reconnect_fee">Tank reconnection fee</label><input type="text" id="reconnect_fee" inputmode="decimal" placeholder="0.00"></div>
          <div class="propane-only"><label for="tax">Tax</label><input type="text" id="tax" inputmode="decimal" placeholder="0.00"></div>
          <div><label for="total">Amount</label><input type="text" id="total" inputmode="decimal" placeholder="0.00"></div>
          <div><label for="period_months">Months covered</label><input type="number" id="period_months" min="1" max="24"></div>
        </div>
        <div class="actions">
          <button class="btn" id="save" disabled>Save</button>
          <span id="save-status" class="muted"></span>
        </div>
        <div class="muted" id="notes" style="margin-top:.8rem"></div>
      </div>
      <div class="card">
        <div class="actions" id="retry-row">
          <button class="btn secondary" id="retry">Read again</button>
          <span class="muted" id="retry-note">Re-reads the photo and replaces your corrections.</span>
        </div>
        <div class="actions" style="margin-top:.8rem">
          <button class="btn secondary" id="to-receipt">This is a store receipt</button>
          <button class="btn danger" id="delete">Delete bill</button>
        </div>
      </div>
    </div>
    <div class="card photo" id="photo-card">
      <h2>Photo</h2>
      <a id="photo-link" target="_blank"><img id="photo" alt="Bill photo"></a>
      <div class="muted err" id="photo-error"></div>
    </div>
    <div class="card photo" id="email-card" style="display:none">
      <h2>Email</h2>
      <div id="email-meta"></div>
      <pre class="email-body" id="email-body"></pre>
    </div>
  </div>
<script>__COMMON_JS____UTILITY_JS__
const RID = __RID__;
const FIELDS = ['utility', 'merchant', 'purchase_date', 'usage_amount', 'usage_unit', 'unit_price', 'lease_fee',
                'reconnect_fee', 'tax', 'total', 'period_months'];
const MONEY_FIELDS = ['total', 'lease_fee', 'reconnect_fee', 'tax'];
let bill = null, pollTimer = null, spans = {};

function fieldValue(k) {
  const v = bill[k];
  if (v == null) return k === 'utility' ? 'Other' : k === 'period_months' ? '1' : '';
  return MONEY_FIELDS.includes(k) ? v.toFixed(2) : String(v);
}
function parseAmount(s) {
  const t = String(s).replace(/[$,\\s]/g, '');
  return t === '' ? null : (isNaN(+t) ? NaN : +t);
}

// The same utility's bill before this one, to compare against
async function renderCompare() {
  const el = document.getElementById('compare');
  try {
    const {receipts} = await fetchJSON('/api/receipts?kind=bill&limit=1000');
    const day = b => b.purchase_date || b.uploaded_at.slice(0, 10);
    const prev = receipts.filter(b => b.id !== bill.id && b.status === 'done' && b.utility === bill.utility
                                      && day(b) < day(bill)).sort((a, b) => day(b).localeCompare(day(a)))[0];
    if (!prev || prev.total == null || bill.total == null) { el.textContent = ''; return; }
    const diff = bill.total - prev.total;
    let text = `Previous ${esc(bill.utility.toLowerCase())} bill (${esc(day(prev))}): ${money(prev.total)}`;
    if (prev.usage_amount != null) text += ` for ${fmtUsage(prev)}`;
    text += Math.abs(diff) < 0.005 ? ' \\u00b7 same amount'
      : ` \\u00b7 <span class="${diff > 0 ? 'up' : 'down'}">${diff > 0 ? '+' : '\\u2212'}${money(Math.abs(diff))}</span>`;
    el.innerHTML = text;
  } catch (e) {
    el.innerHTML = `<span class="err">Couldn\\u2019t load earlier bills: ${esc(e.message)}</span>`;
  }
}

function render() {
  const b = bill;
  const color = UTILITY_COLORS[b.utility] || UTILITY_COLORS.Other;
  document.getElementById('bill-card').style.setProperty('--accent', color);
  document.title = `${b.utility || 'Utility'} bill \\u2014 Smart Home`;
  const reading = b.status === 'processing';
  document.getElementById('title').textContent = reading ? 'Reading bill\\u2026' : `${b.utility || 'Utility'} bill`;
  let banners = '';
  if (reading) banners += '<div class="warn">The photo is being read. This page will update when it\\u2019s done.</div>';
  if (b.status === 'error') banners += `<div class="warn err">Couldn\\u2019t read this bill: ${esc(b.error)}</div>`;
  if (b.status === 'done' && b.pdf_error) banners += `<div class="warn err">${esc(b.pdf_error)}. The amount is from the email.</div>`;
  document.getElementById('banners').innerHTML = banners;
  document.getElementById('bill-card').style.display = document.getElementById('edit-card').style.display =
    b.status === 'done' ? '' : 'none';
  document.getElementById('retry').disabled = reading;
  const photo = !b.manual && !b.email_id;
  document.getElementById('photo-card').style.display = photo ? '' : 'none';
  document.getElementById('email-card').style.display = b.email_id ? '' : 'none';
  document.querySelector('.layout').style.gridTemplateColumns = b.manual ? '1fr' : '';
  document.getElementById('retry-row').style.display = b.manual ? 'none' : '';
  document.getElementById('retry-note').textContent =
    `Re-reads the ${b.email_id ? 'email' : 'photo'} and replaces your corrections.`;
  if (b.email_id) {
    const em = b.email;
    document.getElementById('email-meta').innerHTML = em
      ? `<div><strong>${esc(em.subject)}</strong></div><div class="muted">${esc(em.sender)} \\u00b7 ${esc(em.received_at)}</div>`
      : '<span class="err">The email this bill came from is missing from the database.</span>';
    document.getElementById('email-body').textContent = em ? em.body_text : '';
  }
  const img = document.getElementById('photo');
  if (photo && !img.getAttribute('src')) img.src = document.getElementById('photo-link').href = `/api/receipts/${RID}/image`;
  if (b.status !== 'done') return;

  document.getElementById('eyebrow').textContent = `${b.utility || 'Other'} bill`;
  document.getElementById('company').textContent = b.merchant || 'Unknown company';
  const figures = [`<div class="figure"><div class="v">${money(b.total)}</div><div class="l">Amount</div></div>`];
  if (b.usage_amount != null) figures.push(`<div class="figure"><div class="v">${fmtUsage(b)}</div><div class="l">Used</div>
      ${unitCost(b) ? `<div class="s">${unitCost(b)}</div>` : ''}</div>`);
  if (b.lease_fee != null) figures.push(`<div class="figure"><div class="v">${money(b.lease_fee)}</div>
      <div class="l">Tank lease</div><div class="s">${money(b.lease_fee / 12)} a month over 12 months</div></div>`);
  if (b.reconnect_fee != null) figures.push(`<div class="figure"><div class="v">${money(b.reconnect_fee)}</div>
      <div class="l">Tank reconnection</div></div>`);
  if (b.tax != null) figures.push(`<div class="figure"><div class="v">${money(b.tax)}</div><div class="l">Tax</div></div>`);
  const span = spans[b.id];
  if (span) figures.push(`<div class="figure"><div class="v">${span.final ? span.days + ' days'
        : span.estimated_days != null ? '~' + span.estimated_days + ' days' : 'Open'}</div>
      <div class="l">${span.final ? 'Lasted' : 'Expected to last'}</div><div class="s">${fmtSpan(span, b)}</div></div>`);
  if (b.period_months > 1 && b.total != null) figures.push(`<div class="figure"><div class="v">${money(b.total / b.period_months)}</div>
      <div class="l">A month</div><div class="s">Covers ${b.period_months} months</div></div>`);
  figures.push(`<div class="figure"><div class="v">${esc(b.purchase_date || '\\u2014')}</div><div class="l">Billing date</div></div>`);
  document.getElementById('figures').innerHTML = figures.join('');
  renderCharges();
  FIELDS.forEach(k => { const el = document.getElementById(k); el.value = fieldValue(k); el.classList.remove('dirty'); });
  setPropane();
  document.getElementById('save').disabled = true;
  document.getElementById('notes').textContent = !b.notes ? '' : b.manual ? b.notes : 'Note from the reader: ' + b.notes;
  renderCompare();
}

// The line items printed on the bill (read from its PDF). raw_text is
// "name  408 kWh @ $0.05816  23.73"; the middle part is shown under the name.
function renderCharges() {
  const b = bill, items = b.items || [];
  document.getElementById('charges-card').style.display = items.length || b.has_pdf ? '' : 'none';
  const link = document.getElementById('pdf-link');
  link.style.display = b.has_pdf ? '' : 'none';
  link.href = `/api/receipts/${RID}/pdf`;
  const sum = items.reduce((a, i) => a + i.total_price, 0);
  document.getElementById('charges').innerHTML = items.map(i => {
    const parts = (i.raw_text || '').split('  '), detail = parts.length === 3 ? parts[1] : '';
    return `<tr><td>${esc(i.description)}${detail ? `<div class="detail">${esc(detail)}</div>` : ''}</td>
      <td class="amt">${money(i.total_price)}</td></tr>`;
  }).join('') + (items.length ? `<tr class="total"><td>Total</td><td class="amt">${money(sum)}</td></tr>` : '');
}

async function load() {
  clearTimeout(pollTimer);
  try {
    bill = await fetchJSON(`/api/receipts/${RID}`);
    clearNetworkError();
    // Read again and it turned out to be a store receipt
    if (bill.kind !== 'bill') { location.replace(`/receipts/${RID}`); return; }
    if (bill.utility === 'Propane') spans = (await fetchJSON('/api/utilities/summary?months=1')).spans || {};
    render();
    if (bill.status === 'processing') pollTimer = setTimeout(load, 3000);
  } catch (e) {
    showNetworkError(`Could not load bill: ${e.message}`);
  }
}

function setPropane() {
  document.getElementById('edit-form').classList.toggle('propane', document.getElementById('utility').value === 'Propane');
}
document.getElementById('utility').addEventListener('change', setPropane);
// Propane: amount = gallons x price per gallon + tank lease + reconnection fee + tax
['usage_amount', 'unit_price', 'lease_fee', 'reconnect_fee', 'tax'].forEach(id => document.getElementById(id).addEventListener('input', () => {
  if (document.getElementById('utility').value !== 'Propane') return;
  const v = k => parseAmount(document.getElementById(k).value);
  const g = v('usage_amount'), p = v('unit_price'), extras = ['lease_fee', 'reconnect_fee', 'tax'].map(k => v(k) || 0);
  if (g == null || (g && p == null) || [g, p, ...extras].some(Number.isNaN)) return;
  document.getElementById('total').value = ((g ? g * p : 0) + extras.reduce((a, b) => a + b, 0)).toFixed(2);
}));
document.getElementById('edit-card').addEventListener('input', () => {
  let dirty = false;
  FIELDS.forEach(k => {
    const el = document.getElementById(k);
    const d = el.value.trim() !== fieldValue(k);
    el.classList.toggle('dirty', d);
    dirty = dirty || d;
  });
  document.getElementById('save').disabled = !dirty;
});
document.getElementById('save').addEventListener('click', async () => {
  const status = document.getElementById('save-status');
  const val = id => document.getElementById(id).value.trim();
  const fail = msg => { status.className = 'err'; status.textContent = msg; };
  const usage = parseAmount(val('usage_amount')), total = parseAmount(val('total'));
  if (Number.isNaN(usage)) return fail('Usage isn\\u2019t a number.');
  if (usage != null && !val('usage_unit')) return fail('Give a unit for the usage, e.g. gal or kWh.');
  if (Number.isNaN(total)) return fail('The amount isn\\u2019t a valid number.');
  const propane = val('utility') === 'Propane';
  const unitPrice = propane ? parseAmount(val('unit_price')) : null, lease = propane ? parseAmount(val('lease_fee')) : null;
  if (Number.isNaN(unitPrice)) return fail('The price per gallon isn\\u2019t a number.');
  if (Number.isNaN(lease)) return fail('The lease fee isn\\u2019t a number.');
  const reconnect = propane ? parseAmount(val('reconnect_fee')) : null, tax = propane ? parseAmount(val('tax')) : null;
  if (Number.isNaN(reconnect)) return fail('The reconnection fee isn\\u2019t a number.');
  if (Number.isNaN(tax)) return fail('The tax isn\\u2019t a number.');
  status.className = 'muted'; status.textContent = 'Saving\\u2026';
  try {
    await sendJSON(`/api/receipts/${RID}`, 'PATCH', {
      utility: val('utility'), merchant: val('merchant'), purchase_date: val('purchase_date') || null,
      usage_amount: usage, usage_unit: val('usage_unit'),
      ...(propane ? {unit_price: unitPrice, lease_fee: lease, reconnect_fee: reconnect, tax} : {}),
      total, period_months: val('period_months') || null});
    status.textContent = 'Saved';
    await load();
  } catch (e) {
    fail('Save failed: ' + e.message);
  }
});
document.getElementById('retry').addEventListener('click', async () => {
  if (!confirm(`Read the ${bill.email_id ? 'email' : 'photo'} again? This replaces your corrections.`)) return;
  try {
    await fetchJSON(`/api/receipts/${RID}/retry`, {method: 'POST'});
    await load();
  } catch (e) {
    showNetworkError(`Could not start reading: ${e.message}`);
  }
});
document.getElementById('to-receipt').addEventListener('click', async () => {
  if (!confirm('Move this to Receipts as a store receipt?')) return;
  try {
    await sendJSON(`/api/receipts/${RID}`, 'PATCH', {kind: 'receipt'});
    location.href = `/receipts/${RID}`;
  } catch (e) {
    showNetworkError(`Could not move it: ${e.message}`);
  }
});
document.getElementById('delete').addEventListener('click', async () => {
  if (!confirm('Delete this bill' + (bill && !bill.manual ? ' and its photo?' : '?'))) return;
  try {
    await fetchJSON(`/api/receipts/${RID}`, {method: 'DELETE'});
    location.href = '/utilities';
  } catch (e) {
    showNetworkError(`Could not delete bill: ${e.message}`);
  }
});
document.getElementById('photo').onerror = () => {
  document.getElementById('photo-error').textContent = 'Could not load the photo.';
};

fetchJSON('/api/receipts/config')
  .then(c => { document.getElementById('utility').innerHTML = c.utilities.map(u => `<option>${esc(u)}</option>`).join(''); })
  .catch(e => showNetworkError(`Could not load utility types: ${e.message}`))
  .finally(load);
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS) \
    .replace("__UTILITY_JS__", _UTILITY_JS)




@app.get("/receipts/items")
def receipt_items_page():
    return Response(_RECEIPT_ITEMS_PAGE, mimetype="text/html")


_PRODUCT_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Product &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    a { color: #2e7dd4; text-decoration: none; } a:hover { text-decoration: underline; }
    .card { background: #fff; border-radius: 12px; padding: 1.1rem 1.3rem; margin-bottom: 1.1rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); }
    .card h2 { font-size: .75rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; margin-bottom: .8rem; }
    .head { display: grid; grid-template-columns: 260px minmax(0, 1fr); gap: 1.3rem; align-items: start; }
    @media (max-width: 700px) { .head { grid-template-columns: 1fr; } }
    .photo img { width: 100%; border-radius: 10px; display: block; background: #f0f4f8; }
    .no-photo { aspect-ratio: 4 / 3; border-radius: 10px; background: #eef2f6; display: flex; align-items: center; justify-content: center; color: #7a90a8; font-size: .85rem; text-align: center; padding: 1rem; }
    h1 { font-size: 1.5rem; font-weight: 700; letter-spacing: -.02em; margin-bottom: .2rem; }
    .name-row { display: flex; align-items: baseline; gap: .6rem; flex-wrap: wrap; margin-bottom: .2rem; }
    .name-row h1 { margin-bottom: 0; }
    .name-row button { background: none; border: 1px solid #d0dce8; border-radius: 6px; padding: .2rem .6rem; font-size: .8rem; color: #4a6080; cursor: pointer; }
    .name-row button.primary { background: #2e7dd4; border-color: #2e7dd4; color: #fff; }
    .name-row button:disabled { opacity: .5; cursor: default; }
    #name-input { font-size: 1.3rem; font-weight: 700; padding: .2rem .45rem; border: 1.5px solid #2e7dd4; border-radius: 6px; min-width: min(30rem, 100%); flex: 1; }
    .sub { color: #4a6080; font-size: .9rem; margin-bottom: .9rem; }
    .facts { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: .3rem .9rem; font-size: .9rem; }
    .facts dt { color: #7a90a8; }
    .facts dd.ingredients { font-size: .82rem; line-height: 1.45; }
    .facts.edit { align-items: center; }
    .facts.edit input[type=text], .facts.edit textarea { width: 100%; }
    .facts input, .facts select, .facts textarea { font: inherit; font-size: .88rem; padding: .25rem .45rem; border: 1px solid #d0dce8; border-radius: 6px; }
    .missing { margin-top: .6rem; padding: .5rem .7rem; background: #fff6e5; border-left: 3px solid #e8a33d; border-radius: 4px; font-size: .88rem; }
    .missing .muted { display: block; margin-top: .2rem; font-size: .8rem; }
    .tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(10rem, 1fr)); gap: .8rem; margin-top: 1rem; }
    .tile { background: #f7fafc; border-radius: 8px; padding: .6rem .75rem; }
    .tile .v { font-size: 1.35rem; font-weight: 700; font-variant-numeric: tabular-nums; }
    .tile .l { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; margin-top: .1rem; }
    .headline { font-size: 1rem; margin-bottom: .9rem; }
    .headline b { font-variant-numeric: tabular-nums; }
    .bars { display: grid; grid-template-columns: minmax(8rem, 16rem) minmax(0, 1fr) 6.5rem; gap: 2px .8rem; align-items: center; font-size: .85rem; }
    .bars .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .bars .this { font-weight: 700; }
    .track { height: 14px; position: relative; }
    .bar { height: 100%; border-radius: 0 4px 4px 0; background: #9ec5ee; min-width: 2px; }
    .bar.this { background: #1f5fa8; }
    .row:hover .bar:not(.this) { background: #7fb0e6; }
    .row { display: contents; }
    .val { text-align: right; font-variant-numeric: tabular-nums; color: #1a2535; }
    .median { font-size: .75rem; color: #7a90a8; margin-top: .6rem; }
    table { width: 100%; border-collapse: collapse; font-size: .86rem; }
    th { text-align: left; font-size: .7rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; padding: .45rem .55rem; border-bottom: 1px solid #e8eef4; white-space: nowrap; }
    td { padding: .45rem .55rem; border-bottom: 1px solid #f0f4f8; }
    tr:last-child td { border-bottom: none; }
    .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .raw { font-family: ui-monospace, Menlo, monospace; font-size: .8rem; color: #4a6080; }
    .muted { color: #7a90a8; font-size: .85rem; }
    .err { color: #b00; }
      .read-box { margin-top: .6rem; font-size: .82rem; display: grid; gap: .35rem; }
    .read-box button { justify-self: start; background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem .8rem; font-size: .82rem; cursor: pointer; }
    .read-box button:disabled { opacity: .5; cursor: default; }
      .zone-row { display: flex; gap: .7rem; align-items: center; flex-wrap: wrap; }
    .zone-row select { font-size: .9rem; padding: .25rem .4rem; border: 1px solid #d0dce8; border-radius: 6px; }
    .gallery { display: grid; grid-template-columns: repeat(auto-fill, minmax(70px, 1fr)); gap: .45rem; margin-top: .6rem; }
    .gallery a { display: block; text-decoration: none; }
    .gallery img { width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: 6px; background: #f0f4f8; display: block; }
    .gallery span { display: block; font-size: .68rem; color: #7a90a8; text-align: center; margin-top: .15rem; }
    .nf { border: 2px solid #1a2535; padding: .5rem .7rem; max-width: 26rem; font-size: .88rem; }
    .nf .hd { font-size: 1.5rem; font-weight: 800; letter-spacing: -.01em; border-bottom: 1px solid #1a2535; padding-bottom: .1rem; }
    .nf .serv { border-bottom: 8px solid #1a2535; padding: .2rem 0 .3rem; }
    .nf table td { padding: .18rem 0; border-bottom: 1px solid #c9d3de; }
    .nf table td.num { padding-left: .8rem; }
    .nf tr.big td { font-size: 1.25rem; font-weight: 800; border-bottom: 4px solid #1a2535; }
    .nf tr.sub td:first-child { padding-left: 1rem; }
    .nf input { width: 6rem; font-size: .85rem; padding: .15rem .3rem; border: 1px solid #d0dce8; border-radius: 4px; text-align: right; }
    .nf input.wide { width: 100%; text-align: left; }
    .nf-actions { display: flex; gap: .5rem; align-items: center; margin-top: .7rem; flex-wrap: wrap; }
    .nf-actions button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem .8rem; font-size: .82rem; cursor: pointer; }
    .nf-actions button.primary { background: #2e7dd4; border-color: #2e7dd4; color: #fff; }
    .drop { margin-top: .7rem; border: 2px dashed #c9d3de; border-radius: 8px; padding: .6rem; text-align: center; font-size: .8rem; color: #7a90a8; }
    .drop span { display: block; font-size: .72rem; margin-top: .25rem; }
    .drop.busy { opacity: .6; }
    .pick { color: #2e7dd4; cursor: pointer; text-decoration: underline; }
    body.dragging::after { content: 'Drop the photos to add them to this product'; position: fixed; inset: .6rem; z-index: 9998;
      border: 4px dashed #2e7dd4; border-radius: 14px; background: rgba(240, 246, 253, .85); color: #1f5fa8;
      display: flex; align-items: center; justify-content: center; font-size: 1.3rem; font-weight: 700; pointer-events: none; }
  </style>
</head>
<body>
  <div id="main"><div class="card muted">Loading&hellip;</div></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '⚠ ' + msg;
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
const PID = +location.pathname.split('/').pop();
const STORAGE = {frozen: 'Frozen', refrigerated: 'Refrigerated', shelf: 'Shelf-stable'};
const money = v => v == null ? '—' : '$' + Number(v).toFixed(2);
// Per oz in cents under a dollar ("12.4¢/oz"), else dollars; per package as "$3.98 each"
function unitPrice(v, basis) {
  if (v == null) return '—';
  if (basis === 'oz') return v < 1 ? (v * 100).toFixed(1) + '¢/oz' : '$' + v.toFixed(2) + '/oz';
  if (basis === 'gal') return '$' + v.toFixed(3) + '/gal';
  return '$' + v.toFixed(2) + ' each';
}
const ordinal = n => n + (['th', 'st', 'nd', 'rd'][(n % 100 - 20) % 10] || ['th', 'st', 'nd', 'rd'][n % 100] || 'th');
const tile = (v, l) => `<div class="tile"><div class="v">${v}</div><div class="l">${l}</div></div>`;
function fmtDate(d) {
  if (!d) return '—';
  return new Date(d + 'T12:00:00').toLocaleDateString(undefined, {month: 'short', day: 'numeric', year: 'numeric'});
}

function render(d) {
  const p = d.product, f = d.frequency, info = d.info || {};
  document.title = `${p.name} — Smart Home`;
  const head = `<div class="card head">
    <div class="photo">${p.photo_id
      ? `<a href="/receipts/photos#photo-${p.photo_id}" title="See what was read from this photo"><img src="/api/product-photos/${p.photo_id}/image" alt="${esc(p.name)}"></a>`
      : '<div class="no-photo">No picture yet. Products bought in the last two weeks without one are listed in the app\u2019s Products tab.</div>'}
      ${p.photo_id ? readBox(p) : ''}${gallery(d.photos, p.photo_id)}
      <div class="drop" id="drop">Drop photos of the package anywhere on this page, or
        <label class="pick">choose them<input type="file" id="drop-file" accept="image/*,.heic,.heif" multiple hidden></label>.
        <span>Any side: front, Nutrition Facts, ingredients, expiration date\u2026 They\u2019re read together with the product\u2019s other photos.</span></div></div>
    <div>
      <div class="name-row" id="name-row">${nameHTML(p)}</div>
      <div class="sub zone-row">${zoneSelect(p)}${categorySelect(p)}
        <span>${p.amazon_category ? esc(p.amazon_category.join(' \u203a ')) : '<span class="muted">No Amazon category yet</span>'}</span></div>
      <div id="details">${detailsHTML(d)}</div>
      <div class="tiles">
        ${tile(f.times_bought + '×', 'Times bought')}
        ${tile(f.avg_days_between != null ? Math.round(f.avg_days_between) + ' days' : '—', 'Bought about every')}
        ${tile(fmtDate(f.last), 'Last bought')}
        ${tile(f.next_expected ? fmtDate(f.next_expected) : '—', 'Next expected')}
        ${tile(money(f.spent_last_year), 'Spent, last 12 months')}
      </div>
    </div>
  </div>`;

  let compare;
  const c = d.comparison;
  if (!c) {
    compare = '<div class="muted">Not enough price information to compare yet.</div>';
  } else if (c.of < 2) {
    compare = `<div class="headline">${unitPrice(c.unit_price, c.basis)}. No other product in ${esc(c.group_name)} is priced ${c.basis === 'oz' ? 'by weight' : 'per package'} to compare with.</div>`;
  } else {
    const max = Math.max(...c.products.map(x => x.unit_price));
    const vs = c.median_others ? Math.round((c.unit_price / c.median_others - 1) * 100) : null;
    const vsText = vs == null ? '' : vs === 0 ? ', the same as the median of the others'
      : `, ${Math.abs(vs)}% ${vs < 0 ? 'less' : 'more'} than the median of the others (${unitPrice(c.median_others, c.basis)})`;
    compare = `<div class="headline"><b>${unitPrice(c.unit_price, c.basis)}</b>: the ${c.rank === 1 ? '' : ordinal(c.rank) + ' '}cheapest of
      ${c.of} products in ${esc(c.group_name)}${vsText}.</div>
      <div class="bars" role="table" aria-label="Price ${c.basis === 'oz' ? 'per ounce' : 'per package'}, cheapest first">
      ${c.products.map(x => `<div class="row" role="row" title="${esc(x.name)}: ${unitPrice(x.unit_price, c.basis)}, bought ${x.times_bought}×">
        <div class="name${x.this ? ' this' : ''}" role="cell">${x.this ? esc(x.name) + ' (this product)' : `<a href="/receipts/products/${x.id}">${esc(x.name)}</a>`}</div>
        <div class="track" role="cell"><div class="bar${x.this ? ' this' : ''}" style="width:${(x.unit_price / max * 100).toFixed(1)}%"></div></div>
        <div class="val" role="cell">${unitPrice(x.unit_price, c.basis)}</div></div>`).join('')}
      </div>
      <div class="median">Each product's average over its last three purchases, ${c.basis === 'oz' ? 'per ounce of net weight' : 'per package (no net weight known)'}.
        Only products priced the same way are compared.</div>`;
  }

  const nutrition = `<div class="card" id="label-card">${labelHTML(d)}</div><div class="card" id="nf-card"><h2>Nutrition Facts</h2><div id="nutrition">${nutritionHTML(d)}</div></div>`;
  const rows = d.purchases.map(x => `<tr>
    <td>${fmtDate(x.day)}</td><td>${esc(x.merchant || '—')}</td><td class="raw">${esc(x.raw_text || '')}</td>
    <td class="num">${amountText(x, p)}</td>
    <td class="num">${money(x.price)}</td><td class="num">${unitPrice(x.unit_price, x.basis)}</td>
    <td><a href="/receipts/${x.receipt_id}">Receipt #${x.receipt_id}</a></td></tr>`).join('');
  document.getElementById('main').innerHTML = head + nutrition
    + `<div class="card"><h2>Price against ${c ? esc(c.group === 'category' ? 'its category' : c.group === 'subcategory' ? 'its Amazon sub-category' : 'its zone') : 'similar products'}</h2>${compare}</div>`
    + `<div class="card"><h2>Purchases</h2>${d.purchases.length ? `<table><thead><tr><th>Date</th><th>Store</th><th>Printed as</th>
        <th class="num" title="${p.label_type === 'variable' ? 'Weight from the receipt line' : 'Packages bought times the product\u2019s net weight'}">Amount</th><th class="num">Price</th><th class="num">Unit price</th><th></th></tr></thead><tbody>${rows}</tbody></table>`
        : '<div class="muted">No purchases on scanned receipts.</div>'}</div>`;
}

// Ounces as a person would say it: "1.4 lb" from a pound up, else "9.5 oz"
const fmtOz = oz => oz >= 16 ? `${+(oz / 16).toFixed(2)} lb` : `${+oz.toFixed(1)} oz`;
// What one purchase was: a fixed-label product's packages times its net
// weight; a variable-label one's weight from the receipt line
function amountText(x, p) {
  if (x.unit === 'gal') return `${+x.quantity} gal`;
  if (p.label_type === 'variable') return x.oz == null ? '' : x.oz_estimated
    ? `<span class="muted" title="No weight on the receipt; worked out from the price and the usual price per oz">\u2248 ${fmtOz(x.oz)}</span>` : fmtOz(x.oz);
  const size = p.quantity != null ? `${+p.quantity} ${esc(p.unit)}` : '';
  if (!size) return x.quantity != null ? `${+x.quantity} ${esc(x.unit || '')}` : '';
  return x.packages > 1 ? `${+x.packages} \u00d7 ${size}` : size;
}

// The product's name, with Rename: renames it on every receipt line too
let editingName = false;
function nameHTML(p) {
  if (!editingName) return `<h1>${esc(p.name)}</h1><button id="rename" title="Rename this product (and its lines on every receipt)">Rename</button>`;
  return `<input id="name-input" value="${esc(p.name)}" aria-label="Product name">
    <button class="primary" id="rename-save">Save</button><button id="rename-cancel">Cancel</button>`;
}
function showName() {
  document.getElementById('name-row').innerHTML = nameHTML(DETAIL.product);
  const input = document.getElementById('name-input');
  if (input) { input.focus(); input.select(); }
}
async function saveName() {
  const input = document.getElementById('name-input'), btn = document.getElementById('rename-save');
  const name = input.value.trim();
  if (!name) { showNetworkError('A product needs a name'); return; }
  if (name === DETAIL.product.name) { editingName = false; showName(); return; }
  btn.disabled = input.disabled = true;
  try {
    const r = await fetch(`/api/products/${PID}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'},
                                                  body: JSON.stringify({name})});
    const data = await r.json().catch(() => null);
    if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
    editingName = false;
    await loadProduct();
  } catch (err) {
    showNetworkError('Could not rename the product: ' + err.message);
    btn.disabled = input.disabled = false;
  }
}
document.addEventListener('click', e => {
  if (e.target.id === 'rename' || e.target.id === 'rename-cancel') {
    editingName = e.target.id === 'rename';
    showName();
  } else if (e.target.id === 'rename-save') {
    saveName();
  }
});
document.addEventListener('keydown', e => {
  if (e.target.id !== 'name-input') return;
  if (e.key === 'Enter') saveName();
  if (e.key === 'Escape') { editingName = false; showName(); }
});

// The package details: net weight, items per package, storage, and what's
// printed on it. Read off its photos; Edit corrects any of them.
let editingDetails = false;
const PKG_UNITS = ['oz', 'lb', 'gal', 'ea'];
// A text detail: the product's own (set by reading or by hand; '' is cleared),
// else what was read off its picture before products kept them
const pkgText = (d, k) => d.product[k] != null ? d.product[k] : (d.info || {})[k] || '';
function detailsHTML(d) {
  const p = d.product;
  if (!editingDetails) {
    const variable = p.label_type === 'variable';
    const weighed = d.purchases.filter(x => x.oz != null && !x.oz_estimated);
    const avgOz = weighed.length ? weighed.reduce((a, x) => a + x.oz, 0) / weighed.length : null;
    const rows = [
      ['Label', variable ? 'Variable weight: weighed and priced by the store, so each purchase\u2019s weight comes from its receipt'
        : `Fixed: the same package every time${p.label_type ? '' : ' (assumed)'}`],
      ['Net weight', variable
        ? (avgOz != null ? `Varies; ${fmtOz(avgOz)} on average over ${weighed.length} purchase${weighed.length === 1 ? '' : 's'}` : 'Varies')
        : p.quantity != null ? `${+p.quantity} ${p.unit}` : '\u2014'],
      ['Items per package', p.package_count != null ? String(p.package_count) : '\u2014'],
      ['Storage', STORAGE[p.storage] || '\u2014'], ['Brand', pkgText(d, 'brand')], ['Size as printed', pkgText(d, 'size_text')],
      ['UPC', pkgText(d, 'upc')], ['Other', pkgText(d, 'other_text')],
    ].filter(([, v]) => v);
    return `<dl class="facts">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join('')}</dl>
      <div class="nf-actions"><button id="details-edit">Edit details</button></div>`;
  }
  const text = (k, label, ph) => `<dt><label for="pd-${k}">${label}</label></dt>
    <dd><input type="text" id="pd-${k}" data-pd="${k}" value="${esc(pkgText(d, k))}" placeholder="${ph}"></dd>`;
  const lt = p.label_type || '';
  return `<dl class="facts edit">
    <dt><label for="pd-label">Label</label></dt>
    <dd><select id="pd-label" data-pd="label_type">${[['', 'Not decided (treated as fixed)'], ['fixed', 'Fixed: the same package every time'],
      ['variable', 'Variable weight: weighed and priced by the store']].map(([v, t]) =>
      `<option value="${v}"${lt === v ? ' selected' : ''}>${t}</option>`).join('')}</select></dd>
    <dt><label for="pd-quantity">Net weight</label></dt>
    <dd><input type="number" step="any" min="0" id="pd-quantity" data-pd="quantity" value="${esc(p.quantity ?? '')}" style="width:7rem">
      <select data-pd="unit" aria-label="Unit">${PKG_UNITS.map(u => `<option${(p.unit || 'oz') === u ? ' selected' : ''}>${u}</option>`).join('')}</select></dd>
    <dt><label for="pd-count">Items per package</label></dt>
    <dd><input type="number" step="1" min="1" id="pd-count" data-pd="count" value="${esc(p.package_count ?? '')}" style="width:7rem"
      placeholder="e.g. 4"> <span class="muted">pizzas, rolls, cans\u2026 in one package</span></dd>
    <dt><label for="pd-storage">Storage</label></dt>
    <dd><select id="pd-storage" data-pd="storage"><option value="">Not known</option>${Object.entries(STORAGE).map(([k, v]) =>
      `<option value="${k}"${p.storage === k ? ' selected' : ''}>${v}</option>`).join('')}</select></dd>
    ${text('brand', 'Brand', "e.g. Totino's")}${text('size_text', 'Size as printed', 'e.g. NET WT 42.8 OZ')}
    ${text('upc', 'UPC', 'digits only')}${text('other_text', 'Other', 'e.g. Family Size, Organic')}
  </dl><div class="nf-actions"><button class="primary" id="details-save">Save</button><button id="details-cancel">Cancel</button></div>`;
}
document.addEventListener('click', async e => {
  if (e.target.id === 'details-edit' || e.target.id === 'details-cancel') {
    editingDetails = e.target.id === 'details-edit';
    document.getElementById('details').innerHTML = detailsHTML(DETAIL);
    return;
  }
  if (e.target.id !== 'details-save') return;
  const body = {};
  document.querySelectorAll('[data-pd]').forEach(el => { body[el.dataset.pd] = el.value.trim(); });
  if (!body.quantity) { body.quantity = null; body.unit = null; }
  if (!body.count) body.count = null;
  if (!body.label_type) body.label_type = null;
  e.target.disabled = true;
  try {
    const r = await fetch(`/api/products/${PID}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'},
                                                  body: JSON.stringify(body)});
    const data = await r.json().catch(() => null);
    if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
    editingDetails = false;
    loadProduct();
  } catch (err) {
    showNetworkError('Could not save the details: ' + err.message);
    e.target.disabled = false;
  }
});

// What was read from all of the product's photos together: the ingredients,
// the expiration date, and the facts no photo showed
let editingLabel = false;
function labelHTML(d) {
  const l = d.label || {missing: []};
  if (editingLabel) {
    return `<h2>From the package</h2><dl class="facts edit">
      <dt><label for="lb-exp-text">Expiration</label></dt>
      <dd><input type="text" id="lb-exp-text" data-lb="expiration_text" value="${esc(l.expiration_text || '')}" placeholder="as printed, e.g. BEST BY 03 14 2027">
        <input type="date" data-lb="expiration_date" value="${esc(l.expiration_date || '')}" aria-label="Expiration date"></dd>
      <dt><label for="lb-ingr">Ingredients</label></dt>
      <dd><textarea id="lb-ingr" data-lb="ingredients" rows="6">${esc(l.ingredients || '')}</textarea></dd>
    </dl><div class="nf-actions"><button class="primary" id="label-save">Save</button><button id="label-cancel">Cancel</button></div>`;
  }
  let status = '';
  if (l.status === 'reading') status = '<div class="muted">Reading all of the photos together\u2026 (this page updates when it\u2019s done)</div>';
  else if (l.status === 'error') status = `<div class="err">Reading the photos failed: ${esc(l.error || 'unknown error')}</div>`;
  const missing = (l.missing || []).length
    ? `<div class="missing"><b>Not found on any photo:</b> ${l.missing.map(m => esc(m.title)).join(', ')}.
        <span class="muted">Drop more photos of the package on this page, or take them in the app\u2019s Products tab; they\u2019re read together with these.</span></div>`
    : l.status === 'done' && l.read_at ? '<div class="muted">Everything looked for was found.</div>' : '';
  const exp = l.expiration_text
    ? `<dt>Expiration</dt><dd>${l.expiration_date ? `<b>${fmtDate(l.expiration_date)}</b> ` : ''}<span class="muted">(printed \u201c${esc(l.expiration_text)}\u201d)</span></dd>` : '';
  const ingr = l.ingredients ? `<dt>Ingredients</dt><dd class="ingredients">${esc(l.ingredients)}</dd>` : '';
  const read = l.status === 'reading' ? '' : `<div class="nf-actions"><button id="label-edit">Edit</button>
    ${d.photos.length ? '<button id="read-label">Read all photos again</button>' : ''}
    ${l.read_at ? `<span class="muted">Read from ${l.photo_ids.length} photo${l.photo_ids.length === 1 ? '' : 's'}, ${esc(l.read_at)}</span>` : ''}</div>`;
  const none = !exp && !ingr && !l.status ? '<div class="muted">No ingredients or expiration date yet.</div>' : '';
  return `<h2>From the package</h2>${status}${exp || ingr ? `<dl class="facts">${exp}${ingr}</dl>` : none}
    ${missing}${l.notes ? `<div class="muted" style="margin-top:.4rem">Model\u2019s note: ${esc(l.notes)}</div>` : ''}${read}`;
}
document.addEventListener('click', async e => {
  if (e.target.id === 'label-edit' || e.target.id === 'label-cancel') {
    editingLabel = e.target.id === 'label-edit';
    document.getElementById('label-card').innerHTML = labelHTML(DETAIL);
    return;
  }
  if (e.target.id !== 'label-save') return;
  const body = {};
  document.querySelectorAll('[data-lb]').forEach(el => { body[el.dataset.lb] = el.value.trim(); });
  e.target.disabled = true;
  try {
    const r = await fetch(`/api/products/${PID}/label`, {method: 'PATCH', headers: {'Content-Type': 'application/json'},
                                                        body: JSON.stringify(body)});
    const data = await r.json().catch(() => null);
    if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
    editingLabel = false;
    loadProduct();
  } catch (err) {
    showNetworkError('Could not save: ' + err.message);
    e.target.disabled = false;
  }
});
document.addEventListener('click', async e => {
  if (e.target.id !== 'read-label') return;
  e.target.disabled = true;
  try {
    const r = await fetch(`/api/products/${PID}/read-photos`, {method: 'POST'});
    if (!r.ok) {
      const data = await r.json().catch(() => null);
      throw new Error((data && data.error) || `HTTP ${r.status}`);
    }
  } catch (err) {
    showNetworkError('Could not start reading the photos: ' + err.message);
    e.target.disabled = false;
    return;
  }
  loadProduct();
});

// Every photo of the product other than the picture shown above it
const KIND = {front: 'Label', nutrition: 'Nutrition Facts', net_weight: 'Net weight', other: 'Other'};
function gallery(photos, shown) {
  const rest = (photos || []).filter(x => x.id !== shown);
  if (!rest.length) return '';
  return `<div class="gallery">${rest.map(x => `<a href="/receipts/photos#photo-${x.id}" title="${KIND[x.kind]} photo #${x.id}, ${esc(x.uploaded_at)}">
    <img loading="lazy" src="/api/product-photos/${x.id}/image" alt="${KIND[x.kind]}"><span>${KIND[x.kind]}${
      x.info_status === 'reading' ? ' \u2026' : x.info_status === 'error' ? ' \u26a0' : ''}</span></a>`).join('')}</div>`;
}

// The Nutrition Facts, laid out like the panel; Edit turns the values into inputs
let DETAIL = null, editingNutrition = false;
const NF_SUB = new Set(['saturated_fat_g', 'trans_fat_g', 'dietary_fiber_g', 'total_sugars_g', 'added_sugars_g']);
const NF_MINOR = new Set(['vitamin_d_mcg', 'calcium_mg', 'iron_mg', 'potassium_mg']);
function nutritionHTML(d) {
  const n = d.nutrition, fields = d.nutrition_fields;
  const ph = d.photos.find(x => x.kind === 'nutrition');
  let status = '';
  if (ph && ph.info_status === 'reading') status = '<div class="muted">Reading the Nutrition Facts photo\u2026 (this page updates when it\u2019s done)</div>';
  else if (ph && ph.info_status === 'error') status = `<div class="err">Reading the Nutrition Facts photo failed: ${esc(ph.info_error || 'unknown error')}
    <button class="btn secondary" id="read-nutrition" data-photo="${ph.id}">Read it again</button></div>`;
  if (!n && !editingNutrition) {
    return status + `<div class="muted">${ph ? '' : 'No nutrition facts yet. Drop a photo of the Nutrition Facts panel on this page. '}
      </div><div class="nf-actions"><button id="nf-edit">Enter them by hand</button></div>`;
  }
  const v = k => (n || {})[k];
  const ed = editingNutrition;
  const amount = (k, unit) => ed
    ? `<input type="number" step="any" min="0" data-nf="${k}" value="${esc(v(k))}"> ${unit || ''}`
    : v(k) == null ? '\u2014' : `${+v(k)}${unit ? ' ' + unit : ''}`;
  const servings = v('servings_per_container');
  const perPkg = !ed && servings != null && v('calories') != null ? ` <span class="muted">(${Math.round(servings * v('calories'))} per package)</span>` : '';
  const rows = fields.filter(f => !['serving_size_text', 'serving_size_g', 'servings_per_container'].includes(f.key)).map(f => {
    const cls = f.key === 'calories' ? 'big' : NF_SUB.has(f.key) ? 'sub' : '';
    const label = NF_MINOR.has(f.key) || NF_SUB.has(f.key) ? f.label : `<b>${f.label}</b>`;
    return `<tr class="${cls}"><td>${label}</td><td class="num">${amount(f.key, f.unit)}${f.key === 'calories' ? perPkg : ''}</td></tr>`;
  }).join('');
  const sizeText = ed ? `<input class="wide" data-nf="serving_size_text" value="${esc(v('serving_size_text'))}" placeholder="as printed, e.g. 2/3 cup (55g)">`
    : esc(v('serving_size_text') || (v('serving_size_g') != null ? v('serving_size_g') + ' g' : '\u2014'));
  const src = n && n.photo_id ? `Read from <a href="/receipts/photos#photo-${n.photo_id}">photo #${n.photo_id}</a>` : 'Entered by hand';
  return status + `<div class="nf"><div class="hd">Nutrition Facts</div>
    <div class="serv">${ed ? `Servings per container ${amount('servings_per_container')}` : servings != null ? `${+servings} servings per container` : ''}
      <div><b>Serving size</b> ${sizeText}${ed ? `<div>Grams per serving ${amount('serving_size_g', 'g')}</div>` : ''}</div></div>
    <table style="width:100%"><tbody>${rows}</tbody></table></div>
    ${n && n.notes && !ed ? `<div class="muted" style="margin-top:.4rem">Model\u2019s note: ${esc(n.notes)}</div>` : ''}
    <div class="nf-actions">${ed ? '<button class="primary" id="nf-save">Save</button><button id="nf-cancel">Cancel</button>'
      : `<button id="nf-edit">Edit</button><span class="muted">${src}${n && n.edited_at ? `, edited ${esc(n.edited_at)}` : ''}</span>`}</div>`;
}
document.addEventListener('click', async e => {
  if (e.target.id === 'nf-edit' || e.target.id === 'nf-cancel') {
    editingNutrition = e.target.id === 'nf-edit';
    document.getElementById('nutrition').innerHTML = nutritionHTML(DETAIL);
    return;
  }
  if (e.target.id !== 'nf-save') return;
  const body = {};
  document.querySelectorAll('[data-nf]').forEach(el => { body[el.dataset.nf] = el.value.trim() || null; });
  e.target.disabled = true;
  try {
    const r = await fetch(`/api/products/${PID}/nutrition`, {method: 'PATCH', headers: {'Content-Type': 'application/json'},
                                                            body: JSON.stringify(body)});
    const data = await r.json().catch(() => null);
    if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
    editingNutrition = false;
    loadProduct();
  } catch (err) {
    showNetworkError('Could not save the nutrition facts: ' + err.message);
    e.target.disabled = false;
  }
});

// Photos of the package dropped anywhere on the page (or chosen) are uploaded
// as one set; the server reads them together with the product's other photos
// (once the last has arrived) and fills in whatever they show.
const isImage = f => (f.type || '').startsWith('image/') || /\.(heic|heif)$/i.test(f.name || '');
async function uploadPhotos(files) {
  const images = files.filter(isImage), skipped = files.filter(f => !isImage(f));
  if (!images.length) { showNetworkError('Nothing dropped was an image'); return; }
  const drop = document.getElementById('drop');
  if (drop) drop.classList.add('busy');
  const failed = skipped.map(f => `${f.name || 'a file'} (not an image)`);
  for (const [i, f] of images.entries()) {
    if (drop) drop.firstChild.textContent = `Uploading ${i + 1} of ${images.length}\u2026 `;
    // Chrome gives HEIC files (from an iPhone) no type; the server converts them to JPEG
    const type = f.type || 'image/heic';
    try {
      const r = await fetch(`/api/product-photos?product_id=${PID}&kind=other&together=1`,
                            {method: 'POST', headers: {'Content-Type': type}, body: f});
      const data = await r.json().catch(() => null);
      if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
    } catch (err) {
      failed.push(`${f.name || 'a photo'} (${err.message})`);
    }
  }
  if (failed.length) showNetworkError('Not uploaded: ' + failed.join(', '));
  loadProduct();
}
let dragDepth = 0;
const hasFiles = e => e.dataTransfer && [...e.dataTransfer.types].includes('Files');
document.addEventListener('dragenter', e => { if (hasFiles(e)) { dragDepth++; document.body.classList.add('dragging'); } });
document.addEventListener('dragleave', e => { if (hasFiles(e) && --dragDepth <= 0) { dragDepth = 0; document.body.classList.remove('dragging'); } });
document.addEventListener('dragover', e => { if (hasFiles(e)) { e.preventDefault(); e.dataTransfer.dropEffect = 'copy'; } });
document.addEventListener('drop', e => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  document.body.classList.remove('dragging');
  uploadPhotos([...e.dataTransfer.files]);
});
document.addEventListener('change', e => {
  if (e.target.id === 'drop-file') uploadPhotos([...e.target.files]);
});

// Reading the picture with the vision model (brand, size, UPC...). Pictures
// from Amazon order pages aren't read unless asked, here.
function readBox(p) {
  const ph = p.photo || {};
  if (ph.info_status === 'reading') return '<div class="read-box muted">Reading the picture\u2026 (this page updates when it\u2019s done)</div>';
  const label = ph.info_status ? 'Read the picture again' : 'Read the picture with the model';
  return `<div class="read-box">
    ${ph.match_source === 'amazon' && !ph.info_status ? '<div class="muted">Picture from the Amazon order page, not read yet.</div>' : ''}
    ${ph.info_status === 'error' ? `<div class="err">Reading failed: ${esc(ph.info_error || 'unknown error')}</div>` : ''}
    <button class="btn secondary" id="read-photo" data-photo="${p.photo_id}">${label}</button>
    ${ph.info_status === 'done' ? `<div class="muted">Read. <a href="/receipts/photos#photo-${p.photo_id}">Review it and Use</a> to copy it to the product.</div>` : ''}
  </div>`;
}

// Where the product goes (one of the zones); saved as soon as it's changed
let ZONES = [], NO_ZONE = 'none', CATEGORIES = [];
// Its category in that zone's tree, shown indented
function categorySelect(p) {
  const mine = CATEGORIES.filter(c => c.zone === p.zone);
  if (!p.zone || p.zone === NO_ZONE) return '';
  if (!mine.length) return `<a class="muted" href="/zones">No categories in ${esc(p.zone)} yet</a>`;
  return `<select id="category" title="Its category in ${esc(p.zone)}"><option value="">No category</option>${
    mine.map(c => `<option value="${c.id}"${c.id === p.category_id ? ' selected' : ''}>${'   '.repeat(c.depth)}${esc(c.name)}</option>`).join('')}</select>`;
}
function zoneSelect(p) {
  const opt = (v, t) => `<option value="${esc(v)}"${(p.zone || '') === v ? ' selected' : ''}>${esc(t)}</option>`;
  return `<select id="zone" title="Where this product goes">${opt('', 'Not sorted')}${ZONES.map(z => opt(z, z)).join('')}${opt(NO_ZONE, 'No zone')}</select>`;
}
document.addEventListener('change', async e => {
  if (e.target.id !== 'zone' && e.target.id !== 'category') return;
  e.target.disabled = true;
  const body = e.target.id === 'zone' ? {zone: e.target.value || null}
                                      : {category_id: e.target.value ? +e.target.value : null};
  try {
    const r = await fetch(`/api/products/${PID}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'},
                                                  body: JSON.stringify(body)});
    if (!r.ok) {
      const data = await r.json().catch(() => null);
      throw new Error((data && data.error) || `HTTP ${r.status}`);
    }
    loadProduct();
  } catch (err) {
    showNetworkError('Could not save: ' + err.message);
    e.target.disabled = false;
  }
});

let pollTimer = null;
function loadProduct() {
  clearTimeout(pollTimer);
  return fetch(`/api/products/${PID}/detail`)
    .then(async r => {
      const data = await r.json().catch(() => null);
      if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
      return data;
    })
    .then(d => {
      DETAIL = d;
      // Polling doesn't redraw over nutrition facts being edited
      if (!editingNutrition && !editingName && !editingDetails && !editingLabel) render(d);
      if ((d.product.photo && d.product.photo.info_status === 'reading') || d.photos.some(x => x.info_status === 'reading')
          || (d.label && d.label.status === 'reading'))
        pollTimer = setTimeout(loadProduct, 3000);
    })
    .catch(e => {
      showNetworkError('Could not load this product: ' + e.message);
      document.getElementById('main').innerHTML = `<div class="card err">Could not load this product: ${esc(e.message)}</div>`;
    });
}
document.addEventListener('click', async e => {
  const btn = e.target.closest('#read-photo, #read-nutrition');
  if (!btn) return;
  btn.disabled = true;
  try {
    const r = await fetch(`/api/product-photos/${btn.dataset.photo}/retry`, {method: 'POST'});
    if (!r.ok) {
      const data = await r.json().catch(() => null);
      throw new Error((data && data.error) || `HTTP ${r.status}`);
    }
  } catch (err) {
    showNetworkError('Could not start reading the picture: ' + err.message);
    btn.disabled = false;
    return;
  }
  loadProduct();
});
Promise.all(['/api/receipts/config', '/api/categories'].map(u =>
    fetch(u).then(r => r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status} from ${u}`)))))
  .then(([c, cats]) => { ZONES = c.zones; NO_ZONE = c.no_zone; CATEGORIES = cats.categories; })
  .catch(e => showNetworkError('Could not load the zones: ' + e.message))
  .finally(loadProduct);
</script>
</body>
</html>"""


_PRODUCT_PHOTOS_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Product Photos &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: .4rem; letter-spacing: -.02em; }
    .intro { font-size: .9rem; color: #4a6080; margin-bottom: 1rem; max-width: 56rem; }
    .toolbar { display: flex; gap: .8rem; align-items: center; flex-wrap: wrap; margin-bottom: 1rem; }
    .toolbar input[type=search] { padding: .45rem .7rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .9rem; min-width: 14rem; }
    .tabs { display: flex; gap: .3rem; flex-wrap: wrap; }
    .tabs button { background: #fff; border: 1px solid #d0dce8; border-radius: 999px; padding: .35rem .8rem; font-size: .82rem; cursor: pointer; color: #4a6080; }
    .tabs button.on { background: #2e7dd4; border-color: #2e7dd4; color: #fff; }
    .count { font-size: .85rem; color: #7a90a8; }
    .list { display: flex; flex-direction: column; gap: 1rem; }
    .card { background: #fff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05);
            display: grid; grid-template-columns: 220px minmax(0, 1.4fr) minmax(0, 1fr); scroll-margin-top: 1rem; overflow: hidden; }
    .card.target { outline: 3px solid #2e7dd4; }
    @media (max-width: 900px) { .card { grid-template-columns: 160px minmax(0, 1fr); } .live { grid-column: 1 / -1; border-left: none !important; border-top: 1px solid #e8eef4; } }
    .pic { background: #f0f4f8; }
    .pic img { width: 100%; height: 100%; min-height: 200px; object-fit: cover; display: block; }
    .col { padding: .85rem 1rem; display: flex; flex-direction: column; gap: .45rem; min-width: 0; }
    .live { border-left: 1px solid #e8eef4; background: #fafcfe; }
    h2 { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .06em; font-weight: 600; display: flex; justify-content: space-between; gap: .5rem; }
    .form { display: grid; grid-template-columns: 6.5rem minmax(0, 1fr); gap: .35rem .6rem; align-items: center; font-size: .85rem; }
    .form label { color: #4a6080; font-size: .8rem; }
    .form input, .form select, .assign select { padding: .35rem .45rem; border: 1px solid #d0dce8; border-radius: 6px; font-size: .85rem; font-family: inherit; background: #fff; min-width: 0; width: 100%; }
    .form input.changed { border-color: #e07820; background: #fff8f0; }
    .pair { display: flex; gap: .4rem; }
    .pair input { flex: 1; } .pair select { width: 5rem; flex: none; }
    .title { font-weight: 600; font-size: 1rem; }
    .title.none { color: #7a90a8; font-weight: 500; font-style: italic; }
    .kv { font-size: .85rem; } .kv span { color: #7a90a8; }
    .diff { font-size: .8rem; background: #fff8f0; border: 1px solid #f3c98b; border-radius: 6px; padding: .4rem .55rem; color: #8a4b00; }
    .diff div + div { margin-top: .15rem; }
    .muted { color: #7a90a8; font-size: .8rem; }
    .state { font-size: .8rem; }
    .state.ok { color: #2db37a; } .state.warn { color: #c46a00; } .state.err { color: #b00; }
    .warn-box { background: #fff4e5; border: 1px solid #f3c98b; color: #8a4b00; border-radius: 6px; padding: .4rem .55rem; font-size: .8rem; }
    .assign { display: flex; gap: .4rem; }
    .assign select { flex: 1; }
    button { font-family: inherit; }
    button.primary { background: #2e7dd4; color: #fff; border: none; border-radius: 6px; padding: .4rem .9rem; cursor: pointer; font-size: .85rem; white-space: nowrap; }
    button.primary:disabled { background: #aabbc8; cursor: default; }
    button.use { background: #1d7a50; }
    .btns { display: flex; gap: .4rem; flex-wrap: wrap; align-items: center; }
    .btns button:not(.primary), .toolbar button { background: #fff; border: 1px solid #d0dce8; color: #2e4a6a; border-radius: 6px; padding: .35rem .65rem; cursor: pointer; font-size: .8rem; }
    .btns button.danger { color: #b00; border-color: #e8b4b4; }
    .btns button.danger.armed { background: #b00; color: #fff; border-color: #b00; }
    .btns button:disabled { opacity: .5; cursor: default; }
    .msg { font-size: .8rem; }
    .msg.err { color: #b00; } .msg.ok { color: #2db37a; }
    .msg button { margin-top: .35rem; }
    .empty { padding: 2rem; text-align: center; color: #7a90a8; background: #fff; border-radius: 12px; }
    .empty.err { color: #b00; }
  </style>
</head>
<body>
  <h1>Product Photos</h1>
  <p class="intro">Each photo is read by the vision model: the product's name, size, price tag and barcode, as
  printed on the package, and whether it's kept frozen or refrigerated. Correct anything it got wrong, then
  <b>Use</b> copies the name, net weight, count and storage to the product. Photos taken in the app for an
  item (its label, Nutrition Facts and net weight) are copied to it as soon as they're read; a Nutrition Facts
  photo fills in the product's nutrition facts. A product shows one picture, its label photo, and a picture is never replaced: moving a label photo onto a product that
  already has one asks you to swap them instead.</p>
  <div class="toolbar">
    <div class="tabs" id="tabs">
      <button data-tab="all" class="on">All</button>
      <button data-tab="unused">Not used yet</button>
      <button data-tab="none">Need a product</button>
      <button data-tab="hidden">Hidden</button>
    </div>
    <input type="search" id="filter" placeholder="Filter by product or what was read">
    <button id="read-unread" hidden></button>
    <span class="count" id="count"></span>
  </div>
  <div class="list" id="list"><div class="empty">Loading&hellip;</div></div>
<script>
function showNetworkError(msg) {
  let el = document.getElementById('_net_err');
  if (!el) {
    el = document.createElement('div');
    el.id = '_net_err';
    el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#b00;color:#fff;padding:8px 16px;z-index:9999;font-size:14px;text-align:center';
    document.body.prepend(el);
  }
  el.textContent = '⚠ ' + msg;
}
function clearNetworkError() {
  const el = document.getElementById('_net_err');
  if (el) el.remove();
}
// Resolves to {ok, status, data}; throws only when the server can't be reached
async function call(url, opts) {
  const r = await fetch(url, opts);
  let data = null;
  try { data = await r.json(); } catch (e) { /* non-JSON body; status reported below */ }
  return {ok: r.ok, status: r.status, data,
          error: (data && data.error) || (r.ok ? null : `HTTP ${r.status} ${r.statusText}`)};
}
async function fetchJSON(url) {
  const res = await call(url);
  if (!res.ok) throw new Error(res.error);
  return res.data;
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
const sendJSON = (url, method, body) =>
  call(url, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});

const UNITS = ['ea', 'oz', 'lb'];
const STORAGE = {frozen: 'Frozen', refrigerated: 'Refrigerated', shelf: 'Shelf-stable'};
const FIELDS = [
  ['name', 'Name', 'text'], ['brand', 'Brand', 'text'], ['size_text', 'Size as printed', 'text'],
  ['quantity', 'Net weight', 'qty'], ['count', 'Count', 'count'], ['storage', 'Storage', 'storage'], ['storage_text', 'Storage as printed', 'text'],
  ['price', 'Price tag', 'number'], ['price_text', 'Tag as printed', 'text'],
  ['upc', 'UPC', 'text'], ['other_text', 'Other', 'text'],
];

let photos = [], products = [], tab = 'all', pollTimer = null, scrolled = false;
// Cards with unsaved edits: polling leaves them alone
const dirty = new Set();
const productById = id => products.find(p => p.id === id);
// Only a label (front) photo is a product's picture; nutrition and net weight photos are extra
const isFront = ph => (ph.kind || 'front') === 'front';
const isHidden = ph => isFront(ph) && ph.product_id != null && ph.product_photo_id !== ph.id;
const KIND = {front: 'Label', nutrition: 'Nutrition Facts', net_weight: 'Net weight', other: 'Other'};
const NUTRITION = [['serving_size_text', 'Serving size', ''], ['serving_size_g', 'Serving size', 'g'],
  ['servings_per_container', 'Servings per container', ''], ['calories', 'Calories', ''], ['total_fat_g', 'Total fat', 'g'],
  ['saturated_fat_g', 'Saturated fat', 'g'], ['trans_fat_g', 'Trans fat', 'g'], ['cholesterol_mg', 'Cholesterol', 'mg'],
  ['sodium_mg', 'Sodium', 'mg'], ['total_carbohydrate_g', 'Total carbohydrate', 'g'], ['dietary_fiber_g', 'Dietary fiber', 'g'],
  ['total_sugars_g', 'Total sugars', 'g'], ['added_sugars_g', 'Added sugars', 'g'], ['protein_g', 'Protein', 'g'],
  ['vitamin_d_mcg', 'Vitamin D', 'mcg'], ['calcium_mg', 'Calcium', 'mg'], ['iron_mg', 'Iron', 'mg'], ['potassium_mg', 'Potassium', 'mg']];
// What was read off a Nutrition Facts photo (corrected on the product's page)
function nutritionRead(ph) {
  if (!ph.info) return '';
  const rows = NUTRITION.filter(([k]) => ph.info[k] != null)
    .map(([k, l, u]) => `<label>${l}</label><div>${esc(ph.info[k])}${u ? ' ' + u : ''}</div>`);
  return rows.length ? `<div class="form">${rows.join('')}</div>` : '<div class="muted">Nothing could be read.</div>';
}
const needsProduct = ph => ph.product_id == null && !['processing', 'waiting'].includes(ph.status);
const isUnused = ph => ph.info_status === 'done' && ph.product_id != null && !ph.info_used_at;

async function load() {
  try {
    const [ph, pr] = await Promise.all([fetchJSON('/api/product-photos?limit=1000'), fetchJSON('/api/products')]);
    photos = ph.photos;
    products = pr.products.slice().sort((a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: 'base'}));
    clearNetworkError();
    render();
  } catch (e) {
    showNetworkError('Could not load photos: ' + e.message);
    if (!photos.length) document.getElementById('list').innerHTML =
      `<div class="empty err">Could not load photos: ${esc(e.message)}</div>`;
  }
  // While the model is reading a photo, check back every few seconds
  clearTimeout(pollTimer);
  if (photos.some(p => p.status === 'processing' || p.info_status === 'reading')) pollTimer = setTimeout(load, 3000);
  else if (photos.some(p => p.status === 'waiting')) pollTimer = setTimeout(load, 15000);
}

function productOptions(ph) {
  const free = [], taken = [];
  for (const p of products) {
    const sel = p.id === ph.product_id ? ' selected' : '';
    if (p.photo_id == null || p.photo_id === ph.id) free.push(`<option value="${p.id}"${sel}>${esc(p.name)}</option>`);
    else taken.push(`<option value="${p.id}"${sel}>${esc(p.name)} (has a picture)</option>`);
  }
  return `<option value="">Choose a product…</option>`
    + (free.length ? `<optgroup label="No picture yet">${free.join('')}</optgroup>` : '')
    + (taken.length ? `<optgroup label="Already have a picture">${taken.join('')}</optgroup>` : '');
}

function matchLine(ph) {
  switch (ph.status) {
    case 'processing': return '<div class="state warn">Matching to a product…</div>';
    case 'waiting': return '<div class="state warn">Waiting for its receipt to be scanned</div>';
    case 'matched': return `<div class="state ok">${{manual: 'Picked by hand', receipt: 'Taken for this item after scanning its receipt', amazon: 'From the Amazon order page'}[ph.match_source] || 'Matched by the model'}</div>`;
    case 'unmatched': return '<div class="state warn">No product</div>';
    default: return `<div class="state err">Matching failed: ${esc(ph.error || 'unknown error')}</div>`;
  }
}

function readLine(ph) {
  switch (ph.info_status) {
    case 'reading': return '<span class="state warn">Reading… usually 20–40 s</span>';
    case 'done': return ph.info_used_at ? `<span class="state ok">Used ${esc(ph.info_used_at)}</span>` : '<span class="state warn">Not used yet</span>';
    case 'error': return '<span class="state err">Reading failed</span>';
    default: return '<span class="muted">Not read yet</span>';
  }
}

const fmtQty = (q, u) => q == null ? '—' : `${+q} ${u || ''}`.trim();

function formRow(ph, [key, label, kind]) {
  const v = ph.info ? ph.info[key] : null;
  const dis = ph.info_status === 'reading' ? ' disabled' : '';
  if (kind === 'qty') {
    const unit = (ph.info && ph.info.unit) || 'oz';
    return `<label>${label}</label><div class="pair">
      <input type="number" step="any" min="0" data-f="quantity" value="${esc(v)}"${dis}>
      <select data-f="unit"${dis}>${UNITS.map(u => `<option${u === unit ? ' selected' : ''}>${u}</option>`).join('')}</select></div>`;
  }
  if (kind === 'storage') {
    return `<label>${label}</label><select data-f="storage"${dis}><option value="">Not known</option>${
      Object.entries(STORAGE).map(([k, t]) => `<option value="${k}"${k === v ? ' selected' : ''}>${t}</option>`).join('')}</select>`;
  }
  if (kind === 'count') {
    return `<label>${label}</label><input type="number" step="1" min="1" data-f="count" value="${esc(v)}" placeholder="pieces per package"${dis}>`;
  }
  return `<label>${label}</label><input type="${kind === 'number' ? 'number' : 'text'}"${kind === 'number' ? ' step="0.01" min="0"' : ''} data-f="${key}" value="${esc(v)}"${dis}>`;
}

// What Use would change on the product, from the form as it stands
function diffHTML(ph, vals) {
  const prod = ph.product_id != null ? productById(ph.product_id) : null;
  if (!prod) return '';
  const out = [];
  if (vals.name && vals.name !== prod.name) out.push(`<div>Name: ${esc(prod.name)} → <b>${esc(vals.name)}</b></div>`);
  if (vals.quantity != null && (+vals.quantity !== prod.quantity || vals.unit !== prod.unit))
    out.push(`<div>Net weight: ${esc(fmtQty(prod.quantity, prod.unit))} → <b>${esc(fmtQty(vals.quantity, vals.unit))}</b></div>`);
  if (vals.count != null && vals.count !== prod.package_count)
    out.push(`<div>Count: ${esc(prod.package_count ?? '—')} → <b>${esc(vals.count)}</b></div>`);
  if (vals.storage && vals.storage !== prod.storage)
    out.push(`<div>Storage: ${esc(STORAGE[prod.storage] || '—')} → <b>${esc(STORAGE[vals.storage])}</b></div>`);
  return out.length ? `<div class="diff">Use will change:${out.join('')}</div>` : '<div class="muted">The product already matches this.</div>';
}

function formValues(cardEl) {
  const vals = {};
  cardEl.querySelectorAll('[data-f]').forEach(el => {
    const v = el.value.trim();
    vals[el.dataset.f] = ['quantity', 'price', 'count'].includes(el.dataset.f) ? (v === '' ? null : +v) : (v || null);
  });
  if (vals.quantity == null) vals.unit = null;
  return vals;
}

function card(ph) {
  const prod = ph.product_id != null ? productById(ph.product_id) : null;
  const name = ph.product_name || (ph.product_id != null ? `Product #${ph.product_id}` : null);
  const hidden = isHidden(ph)
    ? `<div class="warn-box">Hidden: ${esc(name)} shows <a href="#photo-${ph.product_photo_id}">photo #${ph.product_photo_id}</a> instead. Move this one to the right product.</div>` : '';
  const modelPick = ph.model_product_id != null && ph.model_product_id !== ph.product_id
    ? `<div class="muted">Model picked: ${esc(ph.model_product_name || '#' + ph.model_product_id)}</div>` : '';
  const reading = ph.info_status === 'reading';
  const busy = reading || ph.status === 'processing';
  return `<div class="card" id="photo-${ph.id}" data-id="${ph.id}">
    <a class="pic" href="/api/product-photos/${ph.id}/image" target="_blank"><img loading="lazy" src="/api/product-photos/${ph.id}/image" alt=""></a>
    <div class="col">
      <h2><span>${ph.kind ? KIND[ph.kind] + ' photo: r' : 'R'}ead from it</span>${readLine(ph)}</h2>
      ${ph.info_status === 'error' ? `<div class="state err">${esc(ph.info_error || 'Reading failed')}</div>` : ''}
      ${ph.kind === 'nutrition' ? nutritionRead(ph) + (prod ? `<div class="muted">Correct them on <a href="/receipts/products/${prod.id}">the product\u2019s page</a>.</div>` : '')
        : `<div class="form">${FIELDS.map(f => formRow(ph, f)).join('')}</div>`}
      ${ph.model_notes ? `<div class="muted">Model's note: ${esc(ph.model_notes)}</div>` : ''}
      <div data-diff>${prod && ph.info ? diffHTML(ph, ph.info) : ''}</div>
      <div class="msg" data-msg></div>
      <div class="btns">
        <button class="primary use" data-act="use" ${!prod || reading ? 'disabled' : ''} title="${!prod ? 'Assign the photo to a product first' : ph.kind === 'nutrition' ? 'Make these the product\u2019s nutrition facts' : 'Copy the name, quantity and unit to the product'}">Use</button>
        ${ph.kind === 'nutrition' ? '' : `<button data-act="save" ${reading ? 'disabled' : ''}>Save without using</button>`}
        <button data-act="retry" ${busy ? 'disabled' : ''}>${ph.info_status ? 'Read again' : 'Read'}</button>
      </div>
    </div>
    <div class="col live">
      <h2><span>Product (live)</span></h2>
      <div class="title${name ? '' : ' none'}">${prod ? `<a href="/receipts/products/${prod.id}">${esc(name)}</a>` : esc(name || 'No product')}</div>
      ${prod ? `<div class="kv"><span>Net weight:</span> ${esc(fmtQty(prod.quantity, prod.unit))}</div>
        <div class="kv"><span>Count:</span> ${esc(prod.package_count ?? '—')}</div>
        <div class="kv"><span>Storage:</span> ${esc(STORAGE[prod.storage] || '—')}</div>
        ${prod.printed ? `<div class="kv"><span>On receipts:</span> ${esc(prod.printed)}</div>` : ''}
        ${prod.last_price != null ? `<div class="kv"><span>Last paid:</span> $${prod.last_price.toFixed(2)}</div>` : ''}` : ''}
      ${matchLine(ph)}
      ${hidden}
      ${modelPick}
      ${ph.receipt_id != null ? `<div class="muted">With <a href="/receipts/${ph.receipt_id}">receipt #${ph.receipt_id}</a></div>` : ''}
      <div class="assign">
        <select data-product ${busy ? 'disabled' : ''}>${productOptions(ph)}</select>
        <button class="primary" data-act="move" disabled>Move</button>
      </div>
      <div class="btns" style="margin-top:auto">
        ${ph.product_id != null ? '<button data-act="clear">Take off product</button>' : ''}
        <button data-act="delete" class="danger">Delete photo</button>
        <span class="muted">Photo #${ph.id} · ${esc(ph.uploaded_at)}</span>
      </div>
    </div>
  </div>`;
}

function render() {
  const q = document.getElementById('filter').value.trim().toLowerCase();
  const inTab = ph => tab === 'all' || (tab === 'none' ? needsProduct(ph) : tab === 'unused' ? isUnused(ph) : isHidden(ph));
  const text = ph => [ph.product_name, ph.model_product_name, String(ph.id), ...(ph.info ? Object.values(ph.info) : [])];
  const shown = photos.filter(ph => inTab(ph) && (!q || text(ph).some(v => v != null && String(v).toLowerCase().includes(q))));
  document.querySelector('[data-tab=unused]').textContent = `Not used yet (${photos.filter(isUnused).length})`;
  document.querySelector('[data-tab=none]').textContent = `Need a product (${photos.filter(needsProduct).length})`;
  document.querySelector('[data-tab=hidden]').textContent = `Hidden (${photos.filter(isHidden).length})`;
  document.getElementById('count').textContent = `${shown.length} of ${photos.length} photos`;
  // Pictures from Amazon order pages are read one at a time, from the product's page
  const unread = photos.filter(p => p.info_status == null && p.match_source !== 'amazon').length;
  const rb = document.getElementById('read-unread');
  rb.hidden = !unread;
  rb.textContent = `Read ${unread} photo${unread === 1 ? '' : 's'} not read yet`;

  const list = document.getElementById('list');
  if (!shown.length) {
    list.innerHTML = `<div class="empty">${photos.length ? 'No photos here.' : 'No photos yet. Take one in the app.'}</div>`;
    return;
  }
  // Rebuild, but keep the cards being edited as they are
  const keep = new Map([...list.querySelectorAll('.card')].filter(c => dirty.has(+c.dataset.id)).map(c => [+c.dataset.id, c]));
  const frag = document.createDocumentFragment();
  const tmp = document.createElement('div');
  for (const ph of shown) {
    if (keep.has(ph.id)) { frag.appendChild(keep.get(ph.id)); continue; }
    tmp.innerHTML = card(ph);
    frag.appendChild(tmp.firstElementChild);
  }
  list.replaceChildren(frag);
  highlightTarget();
}

function highlightTarget() {
  document.querySelectorAll('.card.target').forEach(c => c.classList.remove('target'));
  const el = location.hash && document.getElementById(location.hash.slice(1));
  if (!el) return;
  el.classList.add('target');
  if (!scrolled) { el.scrollIntoView({block: 'center'}); scrolled = true; }
}
window.addEventListener('hashchange', () => { scrolled = false; highlightTarget(); });

function setMsg(cardEl, html, cls) {
  const m = cardEl.querySelector('[data-msg]');
  m.className = 'msg ' + (cls || '');
  m.innerHTML = html;
}
function setBusy(cardEl, on) { cardEl.querySelectorAll('button, select, input').forEach(b => b.disabled = on); }

async function assign(cardEl, productId, swap) {
  const id = +cardEl.dataset.id;
  setBusy(cardEl, true);
  setMsg(cardEl, 'Saving…');
  let res;
  try {
    res = await sendJSON(`/api/product-photos/${id}/product`, 'POST', swap ? {product_id: productId, swap: true} : {product_id: productId});
  } catch (e) {
    setBusy(cardEl, false);
    setMsg(cardEl, 'Could not reach the server: ' + esc(e.message), 'err');
    return;
  }
  if (res.status === 409) {
    setBusy(cardEl, false);
    const ph = photos.find(p => p.id === id);
    const where = ph && ph.product_id != null && ph.product_id !== productId
      ? `the other picture moves to ${esc(ph.product_name)}` : 'the other picture is left without a product';
    setMsg(cardEl, `${esc(res.error)}<br><button class="primary" data-act="swap" data-pid="${productId}">Swap pictures</button>
      <span class="muted">(${where})</span>`, 'err');
    return;
  }
  if (!res.ok) {
    setBusy(cardEl, false);
    setMsg(cardEl, 'Could not save: ' + esc(res.error), 'err');
    return;
  }
  dirty.delete(id);
  await load();
}

async function saveInfo(cardEl, use) {
  const id = +cardEl.dataset.id;
  const vals = formValues(cardEl);
  setBusy(cardEl, true);
  setMsg(cardEl, use ? 'Copying to the product…' : 'Saving…');
  let res;
  try {
    res = use ? await sendJSON(`/api/product-photos/${id}/use`, 'POST', vals)
              : await sendJSON(`/api/product-photos/${id}/info`, 'PATCH', vals);
  } catch (e) {
    setBusy(cardEl, false);
    setMsg(cardEl, 'Could not reach the server: ' + esc(e.message), 'err');
    return;
  }
  if (!res.ok) {
    setBusy(cardEl, false);
    setMsg(cardEl, (use ? 'Could not use it: ' : 'Could not save: ') + esc(res.error), 'err');
    return;
  }
  dirty.delete(id);
  await load();
  const fresh = document.getElementById('photo-' + id);
  if (fresh) setMsg(fresh, use ? 'Copied to the product.' + (res.data.renamed ? ` Renamed ${res.data.renamed} receipt line(s).` : '') : 'Saved.', 'ok');
}

const list = document.getElementById('list');
list.addEventListener('input', e => {
  const cardEl = e.target.closest('.card');
  if (!cardEl || !e.target.matches('[data-f]')) return;
  const ph = photos.find(p => p.id === +cardEl.dataset.id);
  dirty.add(ph.id);
  const orig = ph.info ? ph.info[e.target.dataset.f] : null;
  e.target.classList.toggle('changed', String(orig ?? '') !== e.target.value.trim());
  if (ph.product_id != null) cardEl.querySelector('[data-diff]').innerHTML = diffHTML(ph, formValues(cardEl));
});
list.addEventListener('change', e => {
  const cardEl = e.target.closest('.card');
  if (!cardEl) return;
  const ph = photos.find(p => p.id === +cardEl.dataset.id);
  if (e.target.matches('select[data-f]')) {
    dirty.add(ph.id);
    if (ph.product_id != null) cardEl.querySelector('[data-diff]').innerHTML = diffHTML(ph, formValues(cardEl));
  }
  if (e.target.matches('[data-product]')) {
    const v = e.target.value === '' ? null : +e.target.value;
    cardEl.querySelector('[data-act=move]').disabled = v == null || v === ph.product_id;
    setMsg(cardEl, '');
  }
});

list.addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const cardEl = btn.closest('.card');
  const id = +cardEl.dataset.id;
  const act = btn.dataset.act;
  if (act === 'move') {
    await assign(cardEl, +cardEl.querySelector('[data-product]').value, false);
  } else if (act === 'swap') {
    await assign(cardEl, +btn.dataset.pid, true);
  } else if (act === 'clear') {
    await assign(cardEl, null, false);
  } else if (act === 'use' || act === 'save') {
    await saveInfo(cardEl, act === 'use');
  } else if (act === 'retry') {
    if (dirty.has(id) && !btn.classList.contains('armed')) {
      btn.classList.add('armed');
      btn.textContent = 'Discard edits and read again?';
      setTimeout(() => { btn.classList.remove('armed'); btn.textContent = 'Read again'; }, 4000);
      return;
    }
    btn.disabled = true;
    setMsg(cardEl, 'Asking the model to read it again…');
    try {
      const res = await call(`/api/product-photos/${id}/retry`, {method: 'POST'});
      if (!res.ok) { btn.disabled = false; setMsg(cardEl, 'Could not read it again: ' + esc(res.error), 'err'); return; }
    } catch (err) {
      btn.disabled = false; setMsg(cardEl, 'Could not reach the server: ' + esc(err.message), 'err'); return;
    }
    dirty.delete(id);
    await load();
  } else if (act === 'delete') {
    // Two clicks to delete, so a stray click can't lose a photo
    if (!btn.classList.contains('armed')) {
      btn.classList.add('armed');
      btn.textContent = 'Click again to delete';
      setTimeout(() => { btn.classList.remove('armed'); btn.textContent = 'Delete photo'; }, 4000);
      return;
    }
    btn.disabled = true;
    try {
      const res = await call(`/api/product-photos/${id}`, {method: 'DELETE'});
      if (!res.ok) { btn.disabled = false; setMsg(cardEl, 'Could not delete: ' + esc(res.error), 'err'); return; }
    } catch (err) {
      btn.disabled = false; setMsg(cardEl, 'Could not reach the server: ' + esc(err.message), 'err'); return;
    }
    dirty.delete(id);
    await load();
  }
});

document.getElementById('read-unread').addEventListener('click', async e => {
  const btn = e.target;
  btn.disabled = true;
  try {
    const res = await call('/api/product-photos/read-unread', {method: 'POST'});
    if (!res.ok) showNetworkError('Could not start reading: ' + res.error);
  } catch (err) {
    showNetworkError('Could not reach the server: ' + err.message);
  }
  btn.disabled = false;
  await load();
});

document.getElementById('tabs').addEventListener('click', e => {
  const b = e.target.closest('button[data-tab]');
  if (!b) return;
  tab = b.dataset.tab;
  document.querySelectorAll('#tabs button').forEach(x => x.classList.toggle('on', x === b));
  render();
});
document.getElementById('filter').addEventListener('input', render);
load();
</script>
</body>
</html>"""


def _line_weight(qty, unit, prod_qty, prod_unit, label_type):
    """(ounces bought, packages bought) on one receipt line; ounces None if not
    known. A fixed-label product (or one not decided yet) is the same package
    every time, so its weight is the product's net weight times the packages
    (a weight on the line is used only if the product has none). A
    variable-label one (weighed by the store) weighs what its line says."""
    to_oz = {'oz': 1, 'lb': 16}
    packages = qty if unit == 'ea' and qty else 1
    line_oz = qty * to_oz[unit] if unit in to_oz and qty else None
    prod_oz = packages * prod_qty * to_oz[prod_unit] if prod_unit in to_oz and prod_qty else None
    if label_type == 'variable':
        return line_oz, packages   # none printed: not known (its price per oz isn't either)
    return prod_oz or line_oz, packages


def _line_unit_price(price, qty, unit, prod_qty, prod_unit, label_type=None):
    """Price per oz when the weight is known (_line_weight), else per package.
    Returns (value, basis)."""
    if unit == 'gal' and qty:
        return price / qty, 'gal'   # fuel
    oz, packages = _line_weight(qty, unit, prod_qty, prod_unit, label_type)
    if not oz:
        if label_type == 'variable':
            return None, None   # priced by weight, but no weight on this line
        return price / packages, 'each'
    return price / oz, 'oz'


@app.get("/api/products/<int:pid>/detail")
def api_product_detail(pid):
    """One product: its picture and package info, every purchase, how often
    it's bought, and its price per oz (or per package) against the other
    products in its sub-category, or else its category."""
    from statistics import median
    with _conn() as conn:
        prod = conn.execute(
            "SELECT p.id, p.name, p.quantity, p.unit, p.count AS package_count, p.storage, p.subcategory_id, "
            "p.brand, p.size_text, p.upc, p.other_text, p.label_type, "
            "s.name AS subcategory, p.zone, p.amazon_category, p.category_id, "
            "(SELECT MAX(ph.id) FROM product_photos ph WHERE ph.product_id = p.id AND COALESCE(ph.kind, 'front') = 'front') AS photo_id "
            "FROM products p LEFT JOIN subcategories s ON s.id = p.subcategory_id WHERE p.id=?", (pid,)).fetchone()
        if prod is None:
            return jsonify({'error': 'Product not found'}), 404
        prod = _with_category(_with_amazon_category(dict(prod)), _category_paths(conn))
        info = None
        prod['photo'] = None
        if prod['photo_id']:
            ph = conn.execute("SELECT info_json, info_status, info_error, match_source FROM product_photos WHERE id=?",
                              (prod['photo_id'],)).fetchone()
            raw = ph['info_json']
            info = json.loads(raw) if raw else None
            from smart_home import product_photos as _photos
            status = ph['info_status']
            if status == 'reading' and not _photos.is_running(prod['photo_id']):
                status = 'error'  # interrupted, e.g. by a restart
            prod['photo'] = {'info_status': status, 'info_error': ph['info_error'] if status == 'error' else None,
                             'match_source': ph['match_source']}
            if ph['info_status'] == 'reading' and status == 'error':
                prod['photo']['info_error'] = 'Reading was interrupted; read it again'
        # Every line of every product, newest first: this product's purchases and its peers' prices
        lines = conn.execute(
            "SELECT i.id, i.receipt_id, i.product_id, i.quantity, i.unit, i.total_price, i.category, i.raw_text, "
            "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10)) AS day, r.merchant, "
            "p.name, p.quantity AS pq, p.unit AS pu, p.label_type AS plt, p.subcategory_id, p.zone, p.amazon_category, p.category_id "
            "FROM receipt_items i JOIN receipts r ON r.id = i.receipt_id JOIN products p ON p.id = i.product_id "
            "WHERE r.kind = 'receipt' ORDER BY day DESC, i.id DESC").fetchall()

    by_product: dict[int, list] = {}
    for ln in lines:
        by_product.setdefault(ln['product_id'], []).append(ln)
    mine = [ln for ln in by_product.get(pid, []) if ln['total_price'] > 0]

    def recent_unit_price(rows):
        """Average over the last three purchases, in the basis of the newest."""
        pts = [_line_unit_price(r['total_price'], r['quantity'], r['unit'], r['pq'], r['pu'], r['plt'])
               for r in rows if r['total_price'] > 0]
        pts = [x for x in pts if x[0] is not None][:3]
        if not pts:
            return None, None
        basis = pts[0][1]
        vals = [v for v, b in pts if b == basis]
        return sum(vals) / len(vals), basis

    purchases = []
    for ln in mine:
        up, basis = _line_unit_price(ln['total_price'], ln['quantity'], ln['unit'], ln['pq'], ln['pu'], ln['plt'])
        oz, packages = _line_weight(ln['quantity'], ln['unit'], ln['pq'], ln['pu'], ln['plt'])
        purchases.append({'receipt_id': ln['receipt_id'], 'day': ln['day'], 'merchant': ln['merchant'],
                          'raw_text': ln['raw_text'], 'quantity': ln['quantity'], 'unit': ln['unit'],
                          'oz': round(oz, 2) if oz else None, 'packages': packages, 'oz_estimated': False,
                          'price': ln['total_price'], 'unit_price': round(up, 4) if up is not None else None,
                          'basis': basis})
    # A variable-label line with no weight printed: its weight is about its
    # price over the product's usual price per oz (from the lines that have one)
    per_oz = [x['unit_price'] for x in purchases if x['basis'] == 'oz']
    if per_oz:
        usual = median(per_oz)
        for x in purchases:
            if x['unit_price'] is None and x['price'] > 0:
                x['oz'], x['oz_estimated'] = round(x['price'] / usual, 2), True

    days = sorted({ln['day'] for ln in mine})
    freq = {'times_bought': len(mine), 'first': days[0] if days else None, 'last': days[-1] if days else None,
            'total_spent': round(sum(ln['total_price'] for ln in mine), 2),
            'avg_days_between': None, 'next_expected': None}
    if len(days) >= 2:
        d0, d1 = (datetime.date.fromisoformat(d) for d in (days[0], days[-1]))
        gap = (d1 - d0).days / (len(days) - 1)
        freq['avg_days_between'] = round(gap, 1)
        freq['next_expected'] = (d1 + datetime.timedelta(days=round(gap))).isoformat()
    last_year = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()
    freq['spent_last_year'] = round(sum(ln['total_price'] for ln in mine if ln['day'] >= last_year), 2)

    from smart_home import receipts as _receipts
    category = _receipts.zone_label(prod['zone'])
    my_price, basis = recent_unit_price(by_product.get(pid, []))
    # Compared with products in the same category, else the same Amazon
    # sub-category, else the same zone
    mine_sub = prod['amazon_subcategory']
    group = ('category' if prod['category_id'] else 'subcategory' if mine_sub
             else 'zone' if prod['zone'] not in (None, _receipts.NO_ZONE) else None)
    peers = []
    if my_price is not None and group:
        for opid, rows in by_product.items():
            if group == 'category':
                in_group = rows[0]['category_id'] == prod['category_id']
            elif group == 'subcategory':
                in_group = _with_amazon_category({'amazon_category': rows[0]['amazon_category']})['amazon_subcategory'] == mine_sub
            else:
                in_group = rows[0]['zone'] == prod['zone']
            if not in_group:
                continue
            price, b = recent_unit_price(rows)
            if price is None or b != basis:
                continue   # savings lines, or priced per package when this is per oz (or the reverse)
            peers.append({'id': opid, 'name': rows[0]['name'], 'unit_price': round(price, 4),
                          'times_bought': sum(1 for r in rows if r['total_price'] > 0), 'this': opid == pid})
        peers.sort(key=lambda x: x['unit_price'])
    comparison = None
    if peers:
        others = [x['unit_price'] for x in peers if not x['this']]
        comparison = {'group': group,
                      'group_name': (' \u203a '.join(prod['category_path']) if group == 'category'
                                     else mine_sub if group == 'subcategory' else category),
                      'basis': basis, 'unit_price': round(my_price, 4),
                      'rank': next(i for i, x in enumerate(peers) if x['this']) + 1, 'of': len(peers),
                      'median_others': round(median(others), 4) if others else None, 'products': peers}
    from smart_home import product_photos as _photos
    with _conn() as conn:
        photos = []
        for r in conn.execute("SELECT id, kind, uploaded_at, info_status, info_error, match_source FROM product_photos "
                              "WHERE product_id=? ORDER BY id DESC", (pid,)):
            ph = dict(r)
            ph['kind'] = ph['kind'] or 'front'
            if ph['info_status'] == 'reading' and not _photos.is_running(ph['id']):
                ph['info_status'], ph['info_error'] = 'error', 'Reading was interrupted; read it again'
            photos.append(ph)
        nutrition = _nutrition_json(conn, pid)
        label = _photos.label_json(conn, pid)
        if label is None and photos:
            # Never read together: what's still missing, for the page to say so
            label = {'status': None, 'missing': [{'key': k, 'title': _photos.FACTS[k]}
                                                  for k in _photos.missing_facts(conn, pid)]}
    return jsonify({'product': prod, 'info': info, 'category': category, 'frequency': freq,
                    'purchases': purchases, 'comparison': comparison, 'photos': photos, 'nutrition': nutrition,
                    'label': label,
                    'nutrition_fields': [{'key': k, 'label': l, 'unit': u} for k, l, u in _photos.NUTRITION_FIELDS],
                    'photo_kinds': _photos.KINDS})


_SORT_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sort into zones &mdash; Smart Home</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: system-ui, sans-serif; background: #f0f4f8; color: #1a2535; padding: 1.5rem; }
    a { color: #2e7dd4; text-decoration: none; } a:hover { text-decoration: underline; }
    .top { display: flex; align-items: baseline; gap: 1rem; flex-wrap: wrap; margin-bottom: 1rem; }
    h1 { font-size: 1.5rem; font-weight: 700; letter-spacing: -.02em; }
    .muted { color: #7a90a8; } .err { color: #b00; }
    .card { background: #fff; border-radius: 12px; padding: 1.3rem; box-shadow: 0 1px 4px rgba(0,0,0,.08), 0 4px 12px rgba(0,0,0,.05); max-width: 860px; }
    .product { display: grid; grid-template-columns: 300px minmax(0, 1fr); gap: 1.4rem; align-items: start; }
    @media (max-width: 700px) { .product { grid-template-columns: 1fr; } }
    .pic img { width: 100%; max-height: 320px; object-fit: contain; border-radius: 10px; background: #f7f9fb; display: block; }
    .no-pic { aspect-ratio: 1; border-radius: 10px; background: #eef2f6; display: flex; align-items: center; justify-content: center; color: #7a90a8; font-size: .85rem; }
    .name { font-size: 1.15rem; font-weight: 600; line-height: 1.35; margin-bottom: .5rem; }
    .path { color: #4a6080; font-size: .85rem; margin-bottom: .7rem; }
    .facts { color: #4a6080; font-size: .85rem; line-height: 1.6; }
    .step { margin-top: 1.1rem; max-width: 860px; }
    .step h2 { font-size: .8rem; text-transform: uppercase; letter-spacing: .06em; color: #7a90a8; margin-bottom: .5rem; }
    .zones { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: .5rem; }
    .zones button, .cats button { background: #fff; border: 1px solid #d0dce8; border-radius: 10px; padding: .7rem .6rem; font-size: .95rem; cursor: pointer; text-align: left; }
    .zones button:hover, .cats button:hover, .cats button.first { border-color: #e07820; }
    .zones button kbd { float: right; color: #9aaabb; font: .75rem ui-monospace, monospace; }
    .zones button.none { color: #4a6080; }
    button:disabled { opacity: .5; cursor: default; }
    .cats { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: .45rem; }
    .cats .group { grid-column: 1 / -1; font-size: .8rem; font-weight: 600; color: #4a6080; margin-top: .4rem; }
    .cats button { padding: .5rem .6rem; font-size: .9rem; }
    .cats button.parent { font-weight: 600; }
    #cat-filter { width: 100%; max-width: 400px; font-size: .95rem; padding: .45rem .6rem; border: 1.5px solid #d0dce8; border-radius: 8px; margin-bottom: .6rem; }
    .actions { display: flex; gap: .6rem; margin-top: .8rem; flex-wrap: wrap; align-items: center; }
    .actions button { background: none; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem .8rem; color: #4a6080; cursor: pointer; font-size: .85rem; }
    #status { font-size: .85rem; }
  </style>
</head>
<body>
  <div class="top"><h1>Sort into zones</h1><span class="muted" id="left"></span>
    <a href="/receipts">&larr; Receipts</a><a href="/receipts/items">Products</a><a href="/zones">Edit zones</a></div>
  <div id="main"><div class="card muted">Loading&hellip;</div></div>
  <div class="step" id="zone-step"><h2>Zone</h2><div class="zones" id="zones"></div></div>
  <div class="step" id="cat-step" style="display:none"><h2 id="cat-title">Category</h2>
    <input type="search" id="cat-filter" placeholder="Type to filter, Enter picks the first (Esc: back to zones)">
    <div class="cats" id="cats"></div></div>
  <div class="actions"><button id="skip">Skip <span class="muted">(S)</span></button>
    <button id="undo" disabled>Undo <span class="muted">(Z)</span></button><span id="status" class="muted"></span></div>
<script>
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const money = v => v == null ? '' : '$' + Number(v).toFixed(2);
// Keyboard shortcut for each zone, in order (S and Z are skip and undo; 0 is No zone)
const KEYS = '123456789abcdefghijklmnopqrtuvwxy';
const GROCERY = 'Grocery';
let zones = [], NO_ZONE = 'none', categories = [], queue = [], done = [], busy = false, step = 'zone';

const catsOf = zone => categories.filter(c => c.zone === zone);
// A product still to sort: no zone yet, or a grocery without its category
const needsSorting = p => p.times_bought > 0 && (p.zone == null || (p.zone === GROCERY && p.category_id == null));

function setStatus(text, err) {
  const el = document.getElementById('status');
  el.className = err ? 'err' : 'muted'; el.textContent = text;
}

function render() {
  document.getElementById('left').textContent = `${queue.length} left to sort`;
  document.getElementById('undo').disabled = !done.length || busy;
  document.getElementById('skip').disabled = !queue.length || busy;
  const p = queue[0];
  const main = document.getElementById('main');
  if (!p) {
    document.getElementById('zone-step').style.display = document.getElementById('cat-step').style.display = 'none';
    main.innerHTML = `<div class="card">Every product is sorted. <a href="/receipts">See spending by zone &rarr;</a></div>`;
    return;
  }
  if (p.zone != null && step === 'zone' && p.zone !== NO_ZONE && catsOf(p.zone).length) step = 'category';
  const path = (p.amazon_category || []).join(' › ');
  main.innerHTML = `<div class="card product">
    <div class="pic">${p.photo_id ? `<img src="/api/product-photos/${p.photo_id}/image" alt="">` : '<div class="no-pic">No picture</div>'}</div>
    <div>
      <div class="name"><a href="/receipts/products/${p.id}" target="_blank">${esc(p.name)}</a></div>
      ${p.zone && p.zone !== NO_ZONE ? `<div class="path"><b>${esc(p.zone)}</b></div>` : ''}
      <div class="path">${path ? 'Amazon: ' + esc(path) : ''}</div>
      <div class="facts">${money(p.last_price)}${p.merchants ? ' at ' + esc(p.merchants) : ''}<br>
        Bought ${p.times_bought}&times;${p.last_bought ? ', last on ' + esc(p.last_bought) : ''}</div>
    </div></div>`;
  document.getElementById('zone-step').style.display = step === 'zone' ? '' : 'none';
  document.getElementById('cat-step').style.display = step === 'category' ? '' : 'none';
  document.querySelectorAll('#zones button').forEach(b => b.disabled = busy);
  if (step === 'category') renderCats();
}

function renderCats() {
  const p = queue[0];
  document.getElementById('cat-title').textContent = `Category in ${p.zone}`;
  const q = document.getElementById('cat-filter').value.trim().toLowerCase();
  const all = catsOf(p.zone);
  const hasKids = new Set(all.map(c => c.parent_id));
  const shown = all.filter(c => !q || c.path.join(' ').toLowerCase().includes(q));
  let html = '', first = true;
  for (const c of shown) {
    const cls = [hasKids.has(c.id) ? 'parent' : '', first ? 'first' : ''].join(' ');
    if (c.depth === 0 && !q) html += `<div class="group"></div>`;
    html += `<button class="${cls}" data-cat="${c.id}"${busy ? ' disabled' : ''}>${q ? esc(c.path.join(' › ')) : esc(c.name)}</button>`;
    first = false;
  }
  html += `<button data-cat=""${busy ? ' disabled' : ''} class="${shown.length ? '' : 'first'}">No category</button>`;
  document.getElementById('cats').innerHTML = html;
  if (document.activeElement !== document.getElementById('cat-filter')) document.getElementById('cat-filter').focus();
}

async function patch(id, body) {
  const r = await fetch(`/api/products/${id}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'},
                                                body: JSON.stringify(body)});
  if (!r.ok) {
    const d = await r.json().catch(() => null);
    throw new Error((d && d.error) || `HTTP ${r.status}`);
  }
}

function advance(p, was) {
  done.push({p, was});
  queue.shift();
  step = 'zone';
  document.getElementById('cat-filter').value = '';
}

async function chooseZone(zone) {
  const p = queue[0];
  if (!p || busy) return;
  busy = true; render(); setStatus('Saving…');
  const was = {zone: p.zone, category_id: p.category_id};
  try {
    await patch(p.id, {zone});
    p.zone = zone; p.category_id = null;
    if (zone !== NO_ZONE && catsOf(zone).length) {
      step = 'category'; p._was = was;
      setStatus(`${zone}: now its category`);
    } else {
      advance(p, was);
      setStatus(`${p.name.slice(0, 50)}: ${zone === NO_ZONE ? 'No zone' : zone}`);
    }
  } catch (e) {
    setStatus(`Couldn't save: ${e.message}`, true);
  }
  busy = false; render();
}

async function chooseCategory(cid) {
  const p = queue[0];
  if (!p || busy) return;
  const was = p._was || {zone: p.zone, category_id: p.category_id};
  if (cid == null) {  // leave it without a category
    advance(p, was); setStatus(`${p.name.slice(0, 50)}: ${p.zone}, no category`); render(); return;
  }
  busy = true; render(); setStatus('Saving…');
  try {
    await patch(p.id, {category_id: cid});
    p.category_id = cid;
    const c = categories.find(x => x.id === cid);
    advance(p, was);
    setStatus(`${p.name.slice(0, 50)}: ${p.zone} › ${c ? c.path.join(' › ') : ''}`);
  } catch (e) {
    setStatus(`Couldn't save: ${e.message}`, true);
  }
  busy = false; render();
}

async function undo() {
  const last = done[done.length - 1];
  if (!last || busy) return;
  busy = true; render(); setStatus('Undoing…');
  try {
    await patch(last.p.id, {zone: last.was.zone});
    if (last.was.category_id != null) await patch(last.p.id, {category_id: last.was.category_id});
    Object.assign(last.p, last.was);
    done.pop();
    queue.unshift(last.p);
    step = 'zone';
    setStatus(`Undid ${last.p.name.slice(0, 50)}`);
  } catch (e) {
    setStatus(`Couldn't undo: ${e.message}`, true);
  }
  busy = false; render();
}

function skip() {
  if (!queue.length || busy) return;
  queue.push(queue.shift());
  step = 'zone';
  document.getElementById('cat-filter').value = '';
  setStatus('Skipped; it comes back at the end');
  render();
}

document.getElementById('skip').addEventListener('click', skip);
document.getElementById('undo').addEventListener('click', undo);
document.getElementById('cats').addEventListener('click', e => {
  const b = e.target.closest('button[data-cat]');
  if (b) chooseCategory(b.dataset.cat ? +b.dataset.cat : null);
});
document.getElementById('cat-filter').addEventListener('input', renderCats);
document.getElementById('cat-filter').addEventListener('keydown', e => {
  if (e.key === 'Enter') { e.preventDefault(); const b = document.querySelector('#cats button.first'); if (b) b.click(); }
  if (e.key === 'Escape') { step = 'zone'; e.target.value = ''; e.target.blur(); render(); }
});
document.addEventListener('keydown', e => {
  if (e.metaKey || e.ctrlKey || e.altKey || step !== 'zone' || e.target.tagName === 'INPUT') return;
  const k = KEYS.indexOf(e.key.toLowerCase());
  if (e.key.length === 1 && k >= 0 && k < zones.length) chooseZone(zones[k]);
  else if (e.key === '0') chooseZone(NO_ZONE);
  else if (e.key === 's' || e.key === 'S' || e.key === 'ArrowRight') skip();
  else if (e.key === 'z' || e.key === 'Z' || e.key === 'Backspace') undo();
});

(async () => {
  try {
    const [cfg, prods, cats] = await Promise.all(['/api/receipts/config', '/api/products', '/api/categories'].map(async u => {
      const r = await fetch(u);
      const d = await r.json().catch(() => null);
      if (!r.ok) throw new Error((d && d.error) || `HTTP ${r.status} from ${u}`);
      return d;
    }));
    zones = cfg.zones; NO_ZONE = cfg.no_zone; categories = cats.categories;
    // In random order (a fresh shuffle each visit)
    queue = prods.products.filter(needsSorting);
    for (let i = queue.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [queue[i], queue[j]] = [queue[j], queue[i]];
    }
    document.getElementById('zones').innerHTML = zones.map((z, i) =>
      `<button data-zone="${esc(z)}">${esc(z)}<kbd>${KEYS[i] || ''}</kbd></button>`).join('')
      + `<button class="none" data-zone="${esc(NO_ZONE)}" title="Doesn't go anywhere in particular: fuel, supplies">No zone<kbd>0</kbd></button>`;
    document.getElementById('zones').addEventListener('click', e => {
      const b = e.target.closest('button[data-zone]');
      if (b) chooseZone(b.dataset.zone);
    });
    render();
  } catch (e) {
    document.getElementById('main').innerHTML = `<div class="card err">Could not load the products: ${esc(e.message)}</div>`;
  }
})();
</script>
</body>
</html>
"""


@app.get("/receipts/sort")
def sort_page():
    """Sort products into zones one at a time (edited on /receipts/zones)."""
    return Response(_SORT_PAGE, mimetype="text/html")


@app.get("/receipts/products/<int:pid>")
def product_page(pid):
    return Response(_PRODUCT_PAGE, mimetype="text/html")


@app.get("/receipts/photos")
def product_photos_page():
    return Response(_PRODUCT_PHOTOS_PAGE, mimetype="text/html")


def _months_start(months: int) -> str:
    """First day of the month `months - 1` months ago, so the range includes this month."""
    today = datetime.date.today()
    y, m = today.year, today.month - (months - 1)
    while m <= 0:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}-01"


def _utility_item_purchases(conn: sqlite3.Connection) -> list[dict]:
    """Store receipt items that are really utilities (wood pellets, softener
    salt; see receipts.UTILITY_ITEM_CATEGORIES), one entry per receipt and
    category, oldest first: receipt id, day, merchant, utility (the
    category), what was bought, and amount = those items plus their share
    of the receipt's tax (tax_share), in proportion to the items' prices."""
    from smart_home import receipts as _receipts
    day = "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10))"
    cats = _receipts.UTILITY_ITEM_CATEGORIES
    rows = conn.execute(
        f"SELECT r.id, {day} AS day, r.merchant, r.tax, i.category, SUM(i.total_price) AS spent, "
        f"GROUP_CONCAT(i.description, '; ') AS items, "
        f"(SELECT SUM(x.total_price) FROM receipt_items x WHERE x.receipt_id = r.id) AS all_items "
        f"FROM receipt_items i JOIN receipts r ON r.id = i.receipt_id "
        f"WHERE r.status='done' AND r.kind='receipt' AND i.category IN ({','.join('?' * len(cats))}) "
        f"GROUP BY r.id, i.category ORDER BY day, r.id",
        cats,
    ).fetchall()
    out = []
    for r in rows:
        share = r['tax'] * r['spent'] / r['all_items'] if r['tax'] and r['all_items'] else 0.0
        out.append({'receipt_id': r['id'], 'day': r['day'], 'merchant': r['merchant'], 'utility': r['category'],
                    'items': r['items'], 'tax_share': share, 'amount': round(r['spent'] + share, 2)})
    return out


@app.get("/api/receipts/summary")
def api_receipts_summary():
    """Spending per month per zone over the last N months (default 12),
    including the current month. A line counts in its product's zone
    (receipts.zone_label: "Unsorted" until it's sorted on /receipts/sort);
    a line without a product is "Shipping & fees", or "Refunds & credits"
    when negative. Sales tax is reported as its own group. Rows and totals
    keep the key "category" for the group's name. Utility bills are left out;
    they're summed by /api/utilities/summary, as are items that are really
    utilities (wood pellets, softener salt, by the line's category; with
    their share of the tax, see _utility_item_purchases)."""
    from smart_home import receipts as _receipts
    months = max(1, min(int(request.args.get('months', 12)), 120))
    start = _months_start(months)
    day = "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10))"
    with _conn() as conn:
        group = (f"CASE WHEN i.product_id IS NULL THEN (CASE WHEN i.total_price < 0 THEN '{_receipts.REFUNDS_GROUP}' "
                 f"ELSE '{_receipts.SHIPPING_GROUP}' END) WHEN p.zone IS NULL THEN '{_receipts.UNSORTED}' "
                 f"WHEN p.zone = '{_receipts.NO_ZONE}' THEN '{_receipts.NO_ZONE_LABEL}' ELSE p.zone END")
        item_rows = conn.execute(
            f"SELECT substr({day}, 1, 7) AS month, {group} AS category, SUM(i.total_price) AS amount "
            f"FROM receipt_items i JOIN receipts r ON r.id = i.receipt_id LEFT JOIN products p ON p.id = i.product_id "
            f"WHERE r.status='done' AND r.kind='receipt' AND {day} >= ? "
            f"AND i.category NOT IN ({','.join('?' * len(_receipts.UTILITY_ITEM_CATEGORIES))}) "
            f"GROUP BY month, {group}",
            (start, *_receipts.UTILITY_ITEM_CATEGORIES),
        ).fetchall()
        fuel_tax: dict[str, float] = {}
        for p in _utility_item_purchases(conn):
            if p['day'] >= start:
                fuel_tax[p['day'][:7]] = fuel_tax.get(p['day'][:7], 0) + p['tax_share']
        tax_rows = conn.execute(
            f"SELECT substr({day}, 1, 7) AS month, SUM(r.tax) AS amount FROM receipts r "
            f"WHERE r.status='done' AND r.kind='receipt' AND r.tax IS NOT NULL AND {day} >= ? GROUP BY month",
            (start,),
        ).fetchall()
        n_receipts = conn.execute(
            f"SELECT COUNT(*) FROM receipts r WHERE r.status='done' AND r.kind='receipt' AND {day} >= ?", (start,)
        ).fetchone()[0]
    rows = [{'month': r['month'], 'category': r['category'], 'amount': round(r['amount'], 2)} for r in item_rows]
    rows += [{'month': r['month'], 'category': _receipts.TAX_CATEGORY,
              'amount': round(r['amount'] - fuel_tax.get(r['month'], 0), 2)}
             for r in tax_rows if r['amount'] and abs(r['amount'] - fuel_tax.get(r['month'], 0)) >= 0.005]
    totals: dict[str, float] = {}
    for r in rows:
        totals[r['category']] = totals.get(r['category'], 0) + r['amount']
    return jsonify({
        'start': start,
        'months': months,
        'n_receipts': n_receipts,
        'rows': sorted(rows, key=lambda r: (r['month'], r['category'])),
        'totals': sorted(({'category': c, 'amount': round(a, 2)} for c, a in totals.items()),
                         key=lambda t: -t['amount']),
        'grand_total': round(sum(totals.values()), 2),
    })


# Utilities delivered on no schedule (a propane tank is filled when it runs
# low). Such a bill pays for what's burned from its billing date until the
# next delivery, so it's spread day by day over that span instead of by
# period_months. Its lease fee (yearly) is spread over 12 months instead.
_DELIVERED_UTILITIES = ('Propane',)
_LEASE_MONTHS = 12


def _is_fees_only(b) -> bool:
    """A delivered-utility bill with nothing delivered, e.g. the yearly tank
    lease paid on its own: zero gallons, or no gallons entered and nothing
    charged beyond its fees and tax. It isn't a delivery, so it neither
    starts nor ends one's span."""
    if b['usage_amount'] is not None:
        return b['usage_amount'] <= 0
    fees = (b['lease_fee'] or 0) + (b['reconnect_fee'] or 0) + (b['tax'] or 0)
    return fees > 0 and (b['amount'] or 0) - fees < 0.005


def _propane_burn(readings: list, deliveries: list, tank_gallons: float | None) -> dict | None:
    """Gallons of propane burned a day, from the tank readings (dicts with
    read_on and percent, oldest first) and deliveries (dicts with day and
    gallons). Between two readings, what was burned is the drop in the tank
    plus anything delivered after the first reading and on or before the
    second (a reading on a delivery day is taken after it). The readings
    since the latest delivery are used when there are two of them, since
    they're the most current; otherwise every pair. None without a tank
    size or two readings at least a day apart."""
    if not tank_gallons or len(readings) < 2:
        return None

    def rate(rs):
        used = days = 0.0
        for r0, r1 in zip(rs, rs[1:]):
            d = (datetime.date.fromisoformat(r1['read_on']) - datetime.date.fromisoformat(r0['read_on'])).days
            if d <= 0:
                continue
            delivered = sum(x['gallons'] or 0 for x in deliveries if r0['read_on'] < x['day'] <= r1['read_on'])
            used += (r0['percent'] - r1['percent']) / 100 * tank_gallons + delivered
            days += d
        return (used / days, days) if days and used > 0 else None

    latest = max((x['day'] for x in deliveries if (x['gallons'] or 0) > 0), default=None)
    recent = [r for r in readings if latest is None or r['read_on'] >= latest]
    got = rate(recent) or rate(readings)
    if got is None:
        return None
    per_day, days = got
    return {'gallons_per_day': per_day, 'over_days': round(days)}


def _propane_tank(conn: sqlite3.Connection) -> tuple[float | None, list]:
    """The tank's size in gallons (None if not set) and its readings, oldest first."""
    row = conn.execute("SELECT value FROM settings WHERE key='propane_tank_gallons'").fetchone()
    size = float(row['value']) if row and row['value'] else None
    readings = [dict(r) for r in conn.execute(
        "SELECT id, read_on, percent FROM propane_readings ORDER BY read_on, id")]
    return size, readings


def _delivery_spans(bills: list, today: datetime.date, tank_gallons: float | None = None,
                    readings: list | None = None) -> dict[int, dict]:
    """How each delivered-utility bill (see _DELIVERED_UTILITIES) is spread.
    bills are rows with id, day, utility, amount, lease_fee and usage_amount;
    what's spread by day is the amount less the lease fee. A bill followed
    by a later one is final: it lasted until that bill's date. The latest
    bill is open: how long it will last is its gallons over the propane
    burned a day, from the tank readings when there are enough (see
    _propane_burn), else from the earlier bills (gallons a day, or dollars a
    day if gallons weren't entered). With no estimate, or once it outlasts
    it, it's spread evenly through today. Returns {bill id: {start, end
    (exclusive), days, final, estimated_days, rate_basis}}."""
    spans: dict[int, dict] = {}
    for utility in _DELIVERED_UTILITIES:
        # Bills on the same day (e.g. a delivery and a fee) share one span
        groups: dict[str, list] = {}
        for b in bills:
            if b['utility'] == utility and not _is_fees_only(b):
                groups.setdefault(b['day'], []).append(b)
        days = sorted(groups)
        burn = None
        if utility == 'Propane':
            burn = _propane_burn(readings or [], [{'day': d, 'gallons': sum(b['usage_amount'] or 0 for b in groups[d])}
                                                  for d in days], tank_gallons)
        finals = []  # (gallons or None, amount, days) of each finished span
        for i, d in enumerate(days):
            start = datetime.date.fromisoformat(d)
            group = groups[d]
            gallons = sum(b['usage_amount'] or 0 for b in group)
            amount = sum((b['amount'] or 0) - (b['lease_fee'] or 0) for b in group)
            info = {'start': d, 'final': i + 1 < len(days), 'estimated_days': None, 'rate_basis': None}
            if info['final']:
                end = datetime.date.fromisoformat(days[i + 1])
                finals.append((gallons or None, amount, (end - start).days))
            else:
                est = None
                with_gal = [f for f in finals if f[0]]
                if gallons and burn:
                    est, info['rate_basis'] = gallons / burn['gallons_per_day'], 'tank readings'
                elif gallons and with_gal:
                    per_day = sum(f[0] for f in with_gal) / sum(f[2] for f in with_gal)
                    est, info['rate_basis'] = gallons / per_day, 'earlier bills'
                elif finals and sum(f[1] for f in finals) > 0:
                    per_day = sum(f[1] for f in finals) / sum(f[2] for f in finals)
                    est, info['rate_basis'] = amount / per_day, 'earlier bills'
                if est is not None:
                    info['estimated_days'] = round(est)
                end = max(start + datetime.timedelta(days=max(1, round(est or 0))),
                          today + datetime.timedelta(days=1))
            info['end'] = end.isoformat()
            info['days'] = max(1, (end - start).days)
            for b in group:
                spans[b['id']] = info
    return spans


def _spread_by_day(amount: float, start: datetime.date, end: datetime.date,
                   until: datetime.date) -> dict[str, float]:
    """amount spread evenly over the days start..end (exclusive), per month
    (YYYY-MM), counting only days before until."""
    total_days = max(1, (end - start).days)
    out: dict[str, float] = {}
    d = start
    while d < min(end, until):
        nxt = (d.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)
        n = (min(nxt, end, until) - d).days
        out[d.strftime("%Y-%m")] = out.get(d.strftime("%Y-%m"), 0) + amount * n / total_days
        d = min(nxt, end, until)
    return out


@app.get("/api/utilities/propane")
def api_propane():
    """The propane tank: its size, gauge readings (newest first), gallons
    burned a day (from the readings, see _propane_burn) and an estimate of
    how full it is today and how many days until it's empty."""
    with _conn() as conn:
        size, readings = _propane_tank(conn)
        deliveries = [dict(r) for r in conn.execute(
            "SELECT COALESCE(purchase_date, substr(uploaded_at, 1, 10)) AS day, usage_amount AS gallons "
            "FROM receipts WHERE status='done' AND kind='bill' AND utility='Propane'")]
    burn = _propane_burn(readings, deliveries, size)
    now = None
    if burn and readings:
        last = readings[-1]
        today = datetime.date.today()
        since = (today - datetime.date.fromisoformat(last['read_on'])).days
        delivered = sum(d['gallons'] or 0 for d in deliveries if last['read_on'] < d['day'] <= today.isoformat())
        gallons = max(0.0, last['percent'] / 100 * size + delivered - burn['gallons_per_day'] * since)
        gallons = min(gallons, size)
        now = {'percent': round(gallons / size * 100, 1), 'gallons': round(gallons),
               'days_left': round(gallons / burn['gallons_per_day'])}
    return jsonify({'tank_gallons': size, 'readings': readings[::-1], 'burn': burn, 'now': now})


@app.put("/api/utilities/propane/tank")
def api_propane_tank():
    """Set the tank's size: {gallons} (e.g. 500)."""
    data = request.get_json(silent=True) or {}
    try:
        gallons = float(data.get('gallons'))
    except (TypeError, ValueError):
        return jsonify({'error': 'gallons must be a number'}), 400
    if not 1 <= gallons <= 100000:
        return jsonify({'error': 'gallons must be between 1 and 100,000'}), 400
    with _conn() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('propane_tank_gallons', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(gallons),))
    return jsonify({'ok': True})


@app.post("/api/utilities/propane/readings")
def api_propane_reading_add():
    """Record the tank gauge: {read_on: YYYY-MM-DD, percent}. A reading on a
    delivery day counts as taken after the delivery."""
    data = request.get_json(silent=True) or {}
    try:
        read_on = datetime.date.fromisoformat(data.get('read_on') or '')
    except (TypeError, ValueError):
        return jsonify({'error': 'read_on must be YYYY-MM-DD'}), 400
    if read_on > datetime.date.today():
        return jsonify({'error': 'The reading can\'t be in the future'}), 400
    try:
        pct = float(str(data.get('percent')).replace('%', ''))
    except (TypeError, ValueError):
        return jsonify({'error': 'percent must be a number'}), 400
    if not 0 <= pct <= 100:
        return jsonify({'error': 'percent must be between 0 and 100'}), 400
    with _conn() as conn:
        cur = conn.execute("INSERT INTO propane_readings (read_on, percent) VALUES (?, ?)",
                           (read_on.isoformat(), pct))
    return jsonify({'ok': True, 'id': cur.lastrowid}), 201


@app.delete("/api/utilities/propane/readings/<int:reading_id>")
def api_propane_reading_delete(reading_id):
    with _conn() as conn:
        n = conn.execute("DELETE FROM propane_readings WHERE id=?", (reading_id,)).rowcount
    if not n:
        return jsonify({'error': 'Reading not found'}), 404
    return jsonify({'ok': True})


@app.get("/api/utilities/summary")
def api_utilities_summary():
    """Utility bills per month per utility over the last N months (default 12),
    by billing date. A bill's amount is its total, or its charges + tax if no
    total was read. A bill covering several months (period_months) is spread
    evenly over them, starting with its billing month; months after this one
    aren't counted yet. Store receipt items that are utilities (wood pellets,
    softener salt) count in the month bought; fuel_purchases lists them. A
    propane bill is spread by day until the next one
    (see _delivery_spans), counting only the days so far, and its lease fee
    over 12 months; spans gives how each was spread."""
    months = max(1, min(int(request.args.get('months', 12)), 120))
    start = _months_start(months)[:7]
    today = datetime.date.today()
    this_month = today.strftime("%Y-%m")
    day = "COALESCE(r.purchase_date, substr(r.uploaded_at, 1, 10))"
    amount = ("COALESCE(r.total, (SELECT SUM(i.total_price) FROM receipt_items i WHERE i.receipt_id = r.id) "
              "+ COALESCE(r.tax, 0), 0)")
    with _conn() as conn:
        bills = conn.execute(
            f"SELECT r.id, {day} AS day, COALESCE(r.utility, 'Other') AS utility, {amount} AS amount, "
            f"r.usage_amount, r.lease_fee, r.reconnect_fee, r.tax, COALESCE(r.period_months, 1) AS n "
            f"FROM receipts r "
            f"WHERE r.status='done' AND r.kind='bill'"
        ).fetchall()
        tank_gallons, readings = _propane_tank(conn)
        fuel = _utility_item_purchases(conn)
    spans = _delivery_spans(bills, today, tank_gallons, readings)
    cells: dict[tuple[str, str], dict] = {}
    # Utilities bought at a store (pellets, softener salt) count in the month bought
    for p in fuel:
        month = p['day'][:7]
        if start <= month <= this_month:
            c = cells.setdefault((month, p['utility']), {'amount': 0.0, 'n_bills': 0})
            c['amount'] += p['amount']
            c['n_bills'] += 1
    for b in bills:
        span = spans.get(b['id'])
        fees_only = b['utility'] in _DELIVERED_UTILITIES and _is_fees_only(b)
        if span or fees_only:
            lease = b['lease_fee'] or 0
            if span:
                shares = _spread_by_day(b['amount'] - lease, datetime.date.fromisoformat(span['start']),
                                        datetime.date.fromisoformat(span['end']), today + datetime.timedelta(days=1))
            else:  # any other fees on a fees-only bill count in its billing month
                rest = b['amount'] - lease
                shares = {b['day'][:7]: rest} if abs(rest) >= 0.005 else {}
            # The yearly lease fee, a twelfth a month from the billing month
            y, m = int(b['day'][:4]), int(b['day'][5:7])
            for _ in range(_LEASE_MONTHS if lease else 0):
                month = f"{y:04d}-{m:02d}"
                shares[month] = shares.get(month, 0) + lease / _LEASE_MONTHS
                y, m = (y + 1, 1) if m == 12 else (y, m + 1)
            counted = False
            for month, amt in sorted(shares.items()):
                if start <= month <= this_month:
                    c = cells.setdefault((month, b['utility']), {'amount': 0.0, 'n_bills': 0})
                    c['amount'] += amt
                    if not counted:
                        c['n_bills'] += 1
                        counted = True
            continue
        y, m = int(b['day'][:4]), int(b['day'][5:7])
        counted = False
        for _ in range(b['n']):
            month = f"{y:04d}-{m:02d}"
            if start <= month <= this_month:
                c = cells.setdefault((month, b['utility']), {'amount': 0.0, 'n_bills': 0})
                c['amount'] += b['amount'] / b['n']
                if not counted:
                    c['n_bills'] += 1  # each bill counted once, in its first month in range
                    counted = True
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    rows = [{'month': k[0], 'utility': k[1], 'amount': round(c['amount'], 2), 'n_bills': c['n_bills']}
            for k, c in cells.items()]
    totals: dict[str, dict] = {}
    for r in rows:
        t = totals.setdefault(r['utility'], {'utility': r['utility'], 'amount': 0.0, 'n_bills': 0})
        t['amount'] = round(t['amount'] + r['amount'], 2)
        t['n_bills'] += r['n_bills']
    return jsonify({
        'start': start + '-01',
        'months': months,
        'n_bills': sum(t['n_bills'] for t in totals.values()),
        'rows': sorted(rows, key=lambda r: (r['month'], r['utility'])),
        'totals': sorted(totals.values(), key=lambda t: -t['amount']),
        'grand_total': round(sum(t['amount'] for t in totals.values()), 2),
        'spans': {str(k): v for k, v in spans.items()},
        'fuel_purchases': [{k: v for k, v in p.items() if k != 'tax_share'} for p in fuel],
    })


@app.get("/api/utilities/email")
def api_utilities_email():
    """Whether Gmail is connected, the last few checks and the emails looked at."""
    from smart_home import gmail as _gmail
    cfg = _gmail.load_config()
    stale = (datetime.datetime.now() - _gmail.STALE_AFTER).strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as conn:
        checks = [dict(r) for r in conn.execute(
            "SELECT ts, ok, error, n_new, n_imported FROM email_bill_checks ORDER BY id DESC LIMIT 5")]
        emails = [dict(r) for r in conn.execute(
            "SELECT message_id, received_at, sender, subject, status, email_type, reason, receipt_id "
            "FROM email_bills ORDER BY received_at DESC LIMIT ?", (min(int(request.args.get('limit', 50)), 500),))]
        for e in emails:
            if e['status'] == 'processing' and not _gmail.is_rereading(e['message_id']):
                row = conn.execute("SELECT processed_at FROM email_bills WHERE message_id=?",
                                   (e['message_id'],)).fetchone()
                if row['processed_at'] and row['processed_at'] < stale:
                    e['status'] = 'error'
                    e['reason'] = 'Reading was interrupted; it will be read again on the next check'
    return jsonify({
        'connected': cfg is not None,
        'query': (cfg or {}).get('query') or _gmail.DEFAULT_QUERY,
        'checking': _gmail.is_checking(),
        'checks': checks,
        'emails': emails,
    })


@app.post("/api/utilities/email/check")
def api_utilities_email_check():
    from smart_home import gmail as _gmail
    if not _gmail.load_config():
        return jsonify({'error': 'Gmail isn\'t connected. Run `smart-home gmail-setup` on tank2.'}), 409
    if _gmail.is_checking():
        return jsonify({'error': 'Already checking email'}), 409
    _gmail.check_in_background(_db_path)
    return jsonify({'ok': True, 'started': True}), 202


@app.post("/api/utilities/email/<message_id>/read")
def api_utilities_email_read(message_id):
    """Read one email again (e.g. one that was skipped or failed)."""
    from smart_home import gmail as _gmail
    with _conn() as conn:
        row = conn.execute("SELECT status FROM email_bills WHERE message_id=?", (message_id,)).fetchone()
        if row is None:
            return jsonify({'error': 'Email not found'}), 404
        if _gmail.is_rereading(message_id):
            return jsonify({'error': 'This email is already being read'}), 409
        conn.execute("UPDATE email_bills SET status='processing', processed_at=? WHERE message_id=?",
                     (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message_id))
    _gmail.reread_in_background(_db_path, message_id)
    return jsonify({'ok': True, 'started': True}), 202


@app.post("/api/utilities/bills")
def api_utility_bill_add():
    """Enter a utility bill by hand (e.g. internet paid by autopay with no paper
    bill). Body: utility, merchant, purchase_date, total, and optionally
    usage_amount + usage_unit, period_months, and unit_price, lease_fee,
    reconnect_fee and tax (a propane bill's price per gallon, annual tank
    lease, tank reconnection fee and tax)."""
    from smart_home import receipts as _receipts
    data = request.get_json(silent=True) or {}
    utility = data.get('utility')
    if utility not in _receipts.UTILITIES:
        return jsonify({'error': f'utility must be one of: {", ".join(_receipts.UTILITIES)}'}), 400
    merchant = (data.get('merchant') or '').strip()
    if not merchant:
        return jsonify({'error': 'Enter the company the bill is from'}), 400
    date = data.get('purchase_date')
    try:
        datetime.date.fromisoformat(date or '')
    except (TypeError, ValueError):
        return jsonify({'error': 'purchase_date must be YYYY-MM-DD'}), 400
    try:
        total = round(float(data.get('total')), 2)
    except (TypeError, ValueError):
        return jsonify({'error': 'total must be a number'}), 400
    usage, unit = data.get('usage_amount'), (data.get('usage_unit') or '').strip()
    if usage in (None, ''):
        usage, unit = None, None
    else:
        try:
            usage = float(usage)
        except (TypeError, ValueError):
            return jsonify({'error': 'usage_amount must be a number'}), 400
        if not unit:
            return jsonify({'error': 'Give a unit for the usage, e.g. gal or kWh'}), 400
    period, err = _period_months_field(data.get('period_months'))
    if err:
        return jsonify({'error': err}), 400
    extra, err = _bill_money_fields(data)
    if err:
        return jsonify({'error': err}), 400
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as conn:
        cur = conn.execute(
            "INSERT INTO receipts (uploaded_at, status, processed_at, image_path, media_type, merchant, "
            "purchase_date, total, notes, kind, utility, usage_amount, usage_unit, period_months, "
            "unit_price, lease_fee, reconnect_fee, tax) "
            "VALUES (?, 'done', ?, '', '', ?, ?, ?, 'Entered by hand', 'bill', ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, now, merchant, date, total, utility, usage, unit, period,
             extra.get('unit_price'), extra.get('lease_fee'), extra.get('reconnect_fee'), extra.get('tax')),
        )
    return jsonify({'ok': True, 'id': cur.lastrowid}), 201


@app.get("/utilities/<int:rid>")
def utility_bill_page(rid):
    with _conn() as conn:
        row = conn.execute("SELECT kind FROM receipts WHERE id=?", (rid,)).fetchone()
    if row is not None and row['kind'] != 'bill':
        return redirect(f"/receipts/{rid}")
    return Response(_UTILITY_BILL_PAGE.replace("__RID__", str(rid)), mimetype="text/html")


@app.get("/api/gpu/runs")
def api_gpu_runs():
    """Every recorded scan with its temperature and power summary. status is
    'done', 'error', 'running', or 'interrupted' (never finished and no new
    sample for a minute: the machine crashed or the service restarted)."""
    with _conn() as conn:
        rows = conn.execute("""
            SELECT g.id, g.receipt_id, g.kind, g.started_at, g.ended_at, g.outcome, g.error, g.note,
                   r.merchant, COUNT(s.t) AS n_samples, MAX(s.t) AS duration,
                   (SELECT s2.junction FROM gpu_samples s2 WHERE s2.run_id = g.id AND s2.junction IS NOT NULL
                    ORDER BY s2.t LIMIT 1) AS start_junction,
                   MAX(s.junction) AS peak_junction, AVG(s.junction) AS avg_junction,
                   MAX(s.edge) AS peak_edge, MAX(s.mem) AS peak_mem,
                   MAX(s.power) AS peak_power, AVG(s.power) AS avg_power,
                   MAX(s.cpu) AS peak_cpu, MAX(s.fan_rpm) AS peak_fan, MAX(s.sclk) AS peak_sclk
            FROM gpu_runs g
            LEFT JOIN gpu_samples s ON s.run_id = g.id
            LEFT JOIN receipts r ON r.id = g.receipt_id
            GROUP BY g.id ORDER BY g.id DESC
        """).fetchall()
    now = datetime.datetime.now()
    out = []
    for row in rows:
        r = dict(row)
        for k in ('avg_junction', 'avg_power'):
            if r[k] is not None:
                r[k] = round(r[k], 1)
        if r['ended_at']:
            r['status'] = r['outcome'] or 'done'
        else:
            started = datetime.datetime.strptime(r['started_at'], "%Y-%m-%d %H:%M:%S")
            last = started + datetime.timedelta(seconds=r['duration'] or 0)
            r['status'] = 'running' if (now - last).total_seconds() < 60 else 'interrupted'
        out.append(r)
    from smart_home import gpu_monitor as _gpu
    return jsonify({'runs': out, 'test_running': _gpu.test_running()})


@app.get("/api/gpu/runs/<int:run_id>/samples")
def api_gpu_run_samples(run_id):
    with _conn() as conn:
        if conn.execute("SELECT 1 FROM gpu_runs WHERE id=?", (run_id,)).fetchone() is None:
            return jsonify({'error': 'Run not found'}), 404
        rows = conn.execute(
            "SELECT t, edge, junction, mem, power, sclk, fan_rpm, cpu FROM gpu_samples WHERE run_id=? ORDER BY t",
            (run_id,),
        ).fetchall()
    return jsonify({'samples': [dict(r) for r in rows]})


@app.patch("/api/gpu/runs/<int:run_id>")
def api_gpu_run_update(run_id):
    """Set a run's note, e.g. "after repaste"."""
    data = request.get_json(silent=True) or {}
    if 'note' not in data:
        return jsonify({'error': 'Nothing to update'}), 400
    with _conn() as conn:
        cur = conn.execute("UPDATE gpu_runs SET note=? WHERE id=?", ((data['note'] or '').strip() or None, run_id))
        if cur.rowcount == 0:
            return jsonify({'error': 'Run not found'}), 404
    return jsonify({'ok': True})


@app.delete("/api/gpu/runs/<int:run_id>")
def api_gpu_run_delete(run_id):
    with _conn() as conn:
        conn.execute("DELETE FROM gpu_samples WHERE run_id=?", (run_id,))
        cur = conn.execute("DELETE FROM gpu_runs WHERE id=?", (run_id,))
        if cur.rowcount == 0:
            return jsonify({'error': 'Run not found'}), 404
    return jsonify({'ok': True})


@app.post("/api/gpu/test")
def api_gpu_test():
    """Re-read a receipt's photo while recording temperatures; the receipt
    isn't changed. Body: receipt_id."""
    from smart_home import gpu_monitor as _gpu, receipts as _receipts
    try:
        rid = int((request.get_json(silent=True) or {}).get('receipt_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'receipt_id is required'}), 400
    try:
        _gpu.run_test(_db_path, rid)
    except _receipts.ReceiptError as e:
        return jsonify({'error': str(e)}), 409
    except OSError as e:
        return jsonify({'error': f'Could not open the photo: {e}'}), 500
    return jsonify({'ok': True}), 202


@app.get("/gpu")
def gpu_page():
    return Response(_GPU_PAGE, mimetype="text/html")


_GPU_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>GPU Temperatures &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <style>__COMMON_CSS__
    tr.run { cursor: pointer; }
    tr.run:hover td, tr.run.selected td { background: #f7fafc; }
    .badge { font-size: .75rem; padding: .1rem .5rem; border-radius: 999px; white-space: nowrap; }
    .badge.running { background: #e8f1fb; color: #2e7dd4; }
    .badge.error, .badge.interrupted { background: #fdeaea; color: #b00; }
    .badge.test { background: #eef7f1; color: #1d7a50; }
    .hot { color: #b00; font-weight: 600; }
    .f { color: #7a90a8; font-size: .78rem; }
    td input.note { width: 100%; min-width: 9rem; }
    .scroll { overflow-x: auto; }
  </style>
</head>
<body>
  <h1>GPU temperatures</h1>
  <div class="nav"><a href="/receipts">Receipts</a></div>
  <div class="card">
    <h2>Test scan</h2>
    <div class="actions">
      <select id="test-receipt"></select>
      <button class="btn" id="test-run">Run test scan</button>
      <span id="test-status" class="muted"></span>
    </div>
    <div class="muted" style="margin-top:.6rem">Reads the chosen receipt&rsquo;s photo again while recording, without changing the receipt. Use the same receipt each time so runs compare fairly. Every real scan is recorded too. The GPU&rsquo;s junction limit is 110&deg;C (230&deg;F); it throttles near it.</div>
  </div>
  <div class="card">
    <h2>Runs</h2>
    <div class="scroll"><table>
      <thead><tr><th>Started</th><th>Receipt</th><th class="num">Time</th><th class="num" title="Junction (hotspot) temperature at the first reading">Junction start</th><th class="num">Junction peak</th><th class="num">Junction avg</th><th class="num">Edge peak</th><th class="num">Memory peak</th><th class="num">Power peak / avg</th><th class="num">Fan peak</th><th class="num">CPU peak</th><th>Note</th><th></th></tr></thead>
      <tbody id="runs"><tr><td colspan="13" class="muted">Loading&hellip;</td></tr></tbody>
    </table></div>
  </div>
  <div class="card" id="chart-card" style="display:none">
    <h2 id="chart-title">Run</h2>
    <canvas id="chart" height="90"></canvas>
  </div>
<script>__COMMON_JS__
let runs = [], selected = null, chart = null, pollTimer = null;

function temp(c, hotAt) {
  if (c == null) return '\\u2014';
  return `<span class="${hotAt != null && c >= hotAt ? 'hot' : ''}">${c.toFixed(0)}\\u00b0C</span> <span class="f">${(c * 9 / 5 + 32).toFixed(0)}\\u00b0F</span>`;
}
function num(v, unit) { return v == null ? '\\u2014' : `${Math.round(v)}${unit}`; }

function renderRuns() {
  const tbody = document.getElementById('runs');
  if (!runs.length) { tbody.innerHTML = '<tr><td colspan="13" class="muted">Nothing recorded yet. Run a test scan or photograph a receipt.</td></tr>'; return; }
  tbody.innerHTML = runs.map(r => {
    const badges = (r.kind === 'test' ? '<span class="badge test">test</span> ' : '') +
      (r.status !== 'done' ? `<span class="badge ${r.status}" title="${esc(r.error || '')}">${r.status === 'interrupted' ? 'never finished' : r.status}</span>` : '');
    return `<tr class="run${r.id === selected ? ' selected' : ''}" data-id="${r.id}">
      <td>${esc(r.started_at)}</td>
      <td>${r.receipt_id ? `<a href="/receipts/${r.receipt_id}">#${r.receipt_id}</a> ${esc(r.merchant || '')}` : ''} ${badges}
        ${r.error ? `<div class="muted err">${esc(r.error)}</div>` : ''}</td>
      <td class="num">${r.duration != null ? Math.round(r.duration) + 's' : ''}</td>
      <td class="num">${temp(r.start_junction)}</td>
      <td class="num">${temp(r.peak_junction, 100)}</td>
      <td class="num">${temp(r.avg_junction, 100)}</td>
      <td class="num">${temp(r.peak_edge, 90)}</td>
      <td class="num">${temp(r.peak_mem, 95)}</td>
      <td class="num">${num(r.peak_power, ' W')} / ${num(r.avg_power, ' W')}</td>
      <td class="num">${num(r.peak_fan, ' rpm')}</td>
      <td class="num">${temp(r.peak_cpu, 90)}</td>
      <td><input type="text" class="note" data-id="${r.id}" value="${esc(r.note || '')}" placeholder="e.g. before repaste"></td>
      <td><button class="icon-btn" title="Delete run" data-delete="${r.id}">&times;</button></td></tr>`;
  }).join('');
}

async function showRun(id) {
  selected = id;
  renderRuns();
  const r = runs.find(x => x.id === id);
  try {
    const {samples} = await fetchJSON(`/api/gpu/runs/${id}/samples`);
    clearNetworkError();
    document.getElementById('chart-card').style.display = '';
    document.getElementById('chart-title').textContent = `Run ${r.started_at}${r.note ? ' \\u00b7 ' + r.note : ''}`;
    const line = (label, key, color, axis) => ({label, data: samples.map(s => s[key]), borderColor: color,
      backgroundColor: color, yAxisID: axis, pointRadius: 0, borderWidth: 2, spanGaps: true});
    if (chart) chart.destroy();
    chart = new Chart(document.getElementById('chart'), {
      type: 'line',
      data: {labels: samples.map(s => Math.round(s.t) + 's'), datasets: [
        line('Junction \\u00b0C', 'junction', '#e74c3c', 'temp'), line('Edge \\u00b0C', 'edge', '#e07820', 'temp'),
        line('Memory \\u00b0C', 'mem', '#9b59b6', 'temp'), line('CPU \\u00b0C', 'cpu', '#2db37a', 'temp'),
        line('Power W', 'power', '#2e7dd4', 'power')]},
      options: {animation: false, interaction: {mode: 'index', intersect: false},
        plugins: {legend: {position: 'bottom', labels: {boxWidth: 12, font: {size: 11}}}},
        scales: {temp: {position: 'left', title: {display: true, text: '\\u00b0C'}, suggestedMin: 30, suggestedMax: 110},
                 power: {position: 'right', title: {display: true, text: 'W'}, grid: {display: false}, suggestedMin: 0}}},
    });
  } catch (e) {
    showNetworkError(`Could not load run: ${e.message}`);
  }
}

async function load() {
  clearTimeout(pollTimer);
  try {
    const data = await fetchJSON('/api/gpu/runs');
    clearNetworkError();
    runs = data.runs;
    renderRuns();
    document.getElementById('test-run').disabled = data.test_running;
    const live = runs.find(r => r.status === 'running');
    if (live) {
      document.getElementById('test-status').textContent = data.test_running ? 'Test scan running\\u2026' : '';
      if (selected === live.id || selected == null) showRun(live.id);
      pollTimer = setTimeout(load, 3000);
    } else {
      document.getElementById('test-status').textContent = '';
      if (selected == null && runs.length) showRun(runs[0].id);
    }
  } catch (e) {
    showNetworkError(`Could not load runs: ${e.message}`);
  }
}

const runsEl = document.getElementById('runs');
runsEl.addEventListener('click', async e => {
  const del = e.target.closest('[data-delete]');
  if (del) {
    if (!confirm('Delete this run and its readings?')) return;
    try {
      await fetchJSON(`/api/gpu/runs/${del.dataset.delete}`, {method: 'DELETE'});
      if (selected === +del.dataset.delete) { selected = null; document.getElementById('chart-card').style.display = 'none'; }
      await load();
    } catch (e2) { showNetworkError(`Could not delete run: ${e2.message}`); }
    return;
  }
  if (e.target.closest('input, a')) return;
  const tr = e.target.closest('tr.run');
  if (tr) showRun(+tr.dataset.id);
});
runsEl.addEventListener('change', async e => {
  if (!e.target.matches('input.note')) return;
  try {
    await sendJSON(`/api/gpu/runs/${e.target.dataset.id}`, 'PATCH', {note: e.target.value});
    const r = runs.find(x => x.id === +e.target.dataset.id);
    if (r) r.note = e.target.value.trim() || null;
    clearNetworkError();
  } catch (e2) { showNetworkError(`Could not save note: ${e2.message}`); }
});

document.getElementById('test-run').addEventListener('click', async () => {
  const status = document.getElementById('test-status');
  status.className = 'muted'; status.textContent = 'Starting\\u2026';
  try {
    await sendJSON('/api/gpu/test', 'POST', {receipt_id: +document.getElementById('test-receipt').value});
    selected = null;
    setTimeout(load, 1500);
  } catch (e) {
    status.className = 'err'; status.textContent = 'Could not start: ' + e.message;
  }
});

fetchJSON('/api/receipts')
  .then(({receipts}) => {
    const withPhoto = receipts.filter(r => !r.manual && r.status === 'done');
    document.getElementById('test-receipt').innerHTML = withPhoto.map(r =>
      `<option value="${r.id}">#${r.id} ${esc(r.merchant || '')} ${esc(r.purchase_date || '')} (${r.n_items} lines)</option>`).join('');
  })
  .catch(e => showNetworkError(`Could not load receipts: ${e.message}`));
load();
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


@app.get("/utilities")
def utilities_page():
    return Response(_UTILITIES_PAGE, mimetype="text/html")


# The hub for everything that costs money to live here. Each section in
# SECTIONS has its own page and a summary API returning grand_total, rows
# ({month, amount}) and totals; add a section by adding an entry there.
_COST_OF_LIVING_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Cost of Living &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <style>__COMMON_CSS__
    .periods { display: flex; gap: .4rem; flex-wrap: wrap; margin-bottom: 1rem; }
    .periods button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; }
    .periods button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .grand { font-size: 2rem; font-weight: 700; font-variant-numeric: tabular-nums; }
    .sections { display: grid; grid-template-columns: repeat(auto-fill, minmax(20rem, 1fr)); gap: 1.2rem; align-items: start; }
    .section h2 a { color: inherit; text-decoration: none; }
    .section h2 a:hover { color: #2e7dd4; }
    .section .amount { font-size: 1.5rem; font-weight: 700; font-variant-numeric: tabular-nums; }
    .section .desc { margin: .2rem 0 .8rem; }
    .section table { margin-bottom: .8rem; }
    .section .links a { color: #2e7dd4; text-decoration: none; font-size: .85rem; margin-right: 1rem; }
    .section .links a:hover { text-decoration: underline; }
    .swatch { display: inline-block; width: .7rem; height: .7rem; border-radius: 2px; margin-right: .5rem; vertical-align: middle; }
  </style>
</head>
<body>
  <h1>Cost of Living</h1>
  <div class="periods" id="periods">
    <button data-months="1">This month</button>
    <button data-months="3">3 months</button>
    <button data-months="6">6 months</button>
    <button data-months="12" class="active">12 months</button>
    <button data-months="120">All</button>
  </div>
  <div class="card">
    <h2>Total cost of living</h2>
    <div class="grand" id="grand">&hellip;</div>
    <div class="muted" id="grand-sub"></div>
    <div id="chart-wrap" style="margin-top:1rem;display:none"><canvas id="chart" height="90"></canvas></div>
  </div>
  <div class="sections" id="sections"></div>
  <div class="sections" style="margin-top:1.2rem">
    <div class="card section">
      <h2><span class="swatch" style="background:#2db37a"></span><a href="/income">Income &rarr;</a></h2>
      <div class="amount" id="amt-income">&hellip;</div>
      <div class="muted desc" id="sub-income">Money coming in, compared to what you spend.</div>
      <table><tbody id="top-income"></tbody></table>
      <div class="links"><a href="/income">Income vs. spending</a></div>
    </div>
  </div>
<script>__COMMON_JS__
const SECTIONS = [
  {key: 'receipts', title: 'Receipts', href: '/receipts', api: '/api/receipts/summary', color: '#2e7dd4',
   desc: 'Everything you buy, read from receipt photos or entered by hand.', nameKey: 'category',
   count: s => `${s.n_receipts} receipt${s.n_receipts === 1 ? '' : 's'}`,
   links: [['/receipts', 'Receipts &amp; spending'], ['/receipts/new', '+ Add by hand'], ['/receipts/items', 'Products']]},
  {key: 'utilities', title: 'Utilities', href: '/utilities', api: '/api/utilities/summary', color: '#e07820',
   desc: 'Recurring costs for services: water, electricity, propane, internet\\u2026', nameKey: 'utility',
   count: s => `${s.n_bills} bill${s.n_bills === 1 ? '' : 's'}`,
   links: [['/utilities', 'Bills &amp; usage']]},
];
let months = 12, chart = null;

document.getElementById('sections').innerHTML = SECTIONS.map(sec => `
  <div class="card section">
    <h2><span class="swatch" style="background:${sec.color}"></span><a href="${sec.href}">${sec.title} &rarr;</a></h2>
    <div class="amount" id="amt-${sec.key}">&hellip;</div>
    <div class="muted desc" id="sub-${sec.key}">${esc(sec.desc)}</div>
    <table><tbody id="top-${sec.key}"></tbody></table>
    <div class="links">${sec.links.map(([h, t]) => `<a href="${h}">${t}</a>`).join('')}</div>
  </div>`).join('');

function renderSection(sec, s) {
  document.getElementById(`amt-${sec.key}`).textContent = money(s.grand_total);
  document.getElementById(`sub-${sec.key}`).textContent = `${sec.count(s)} \\u00b7 ${sec.desc}`;
  const top = s.totals.slice(0, 5);
  document.getElementById(`top-${sec.key}`).innerHTML = top.length ? top.map(t => `<tr>
      <td>${esc(t[sec.nameKey])}</td>
      <td class="num muted">${s.grand_total > 0 ? Math.round(t.amount / s.grand_total * 100) + '%' : ''}</td>
      <td class="num">${money(t.amount)}</td></tr>`).join('')
    : '<tr><td class="muted">Nothing in this period.</td></tr>';
}

function renderTotal(results) {
  const grand = results.reduce((a, s) => a + s.grand_total, 0);
  document.getElementById('grand').textContent = money(grand);
  const start = results.map(s => s.start).sort()[0];
  const monthsSeen = [...new Set(results.flatMap(s => s.rows.map(r => r.month)))].sort();
  const perMonth = monthsSeen.length ? ` \\u00b7 ${money(grand / monthsSeen.length)} a month on average` : '';
  document.getElementById('grand-sub').textContent = `Since ${start}${perMonth}`;

  const wrap = document.getElementById('chart-wrap');
  if (monthsSeen.length < 2) { wrap.style.display = 'none'; return; }
  wrap.style.display = '';
  const datasets = SECTIONS.map((sec, i) => ({
    label: sec.title, backgroundColor: sec.color,
    data: monthsSeen.map(m => results[i].rows.filter(r => r.month === m).reduce((a, r) => a + r.amount, 0)),
  }));
  const labels = monthsSeen.map(m => new Date(m + '-15').toLocaleDateString(undefined, {month: 'short', year: 'numeric'}));
  if (chart) chart.destroy();
  chart = new Chart(document.getElementById('chart'), {
    type: 'bar', data: {labels, datasets},
    options: {
      animation: false,
      plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } },
                 tooltip: { callbacks: { label: ctx => ` ${ctx.dataset.label}: ${money(ctx.raw)}` } } },
      scales: { x: { stacked: true, grid: { display: false } },
                y: { stacked: true, ticks: { callback: v => '$' + v } } },
    },
  });
}

async function load() {
  try {
    const results = await Promise.all(SECTIONS.map(sec => fetchJSON(`${sec.api}?months=${months}`)
      .catch(e => { throw new Error(`${sec.title}: ${e.message}`); })));
    clearNetworkError();
    SECTIONS.forEach((sec, i) => renderSection(sec, results[i]));
    renderTotal(results);
    loadIncome(results.reduce((a, s) => a + s.grand_total, 0));
  } catch (e) {
    showNetworkError(`Could not load cost of living: ${e.message}`);
  }
}

// Income isn't part of the cost of living; it's shown next to it
async function loadIncome(spent) {
  const amt = document.getElementById('amt-income'), sub = document.getElementById('sub-income');
  try {
    const s = await fetchJSON(`/api/income/summary?months=${months}`);
    const left = s.grand_total - spent;
    amt.textContent = money(s.grand_total);
    sub.innerHTML = `${s.n} payment${s.n === 1 ? '' : 's'} \\u00b7 <span style="color:${left >= 0 ? '#1d7a50' : '#b00'}">`
      + `${money(Math.abs(left))} ${left >= 0 ? 'more than' : 'less than'} spending</span>`;
    document.getElementById('top-income').innerHTML = [
      ...s.totals.slice(0, 3).map(t => `<tr><td>${esc(t.source)}</td><td class="num">${money(t.amount)}</td></tr>`),
      `<tr><td class="muted">Spending (receipts + utilities)</td><td class="num muted">${money(spent)}</td></tr>`,
    ].join('');
  } catch (e) {
    amt.textContent = '';
    sub.innerHTML = `<span class="err">Could not load income: ${esc(e.message)}</span>`;
  }
}

document.getElementById('periods').addEventListener('click', e => {
  const b = e.target.closest('button[data-months]');
  if (!b) return;
  months = +b.dataset.months;
  document.querySelectorAll('#periods button').forEach(x => x.classList.toggle('active', x === b));
  load();
});
load();
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


@app.get("/api/income/summary")
def api_income_summary():
    """Income per month per source over the last N months (default 12),
    like /api/receipts/summary, plus every entry (newest first) and the last
    email scan (see income.py)."""
    from smart_home import income as _income
    months = max(1, min(int(request.args.get('months', 12)), 120))
    start = _months_start(months)
    with _conn() as conn:
        rows = conn.execute(
            "SELECT substr(received_on, 1, 7) AS month, source, SUM(amount) AS amount, COUNT(*) AS n "
            "FROM income WHERE received_on >= ? GROUP BY month, source", (start,)).fetchall()
        entries = [dict(r) for r in conn.execute(
            "SELECT id, received_on, source, amount, email_id, subject FROM income ORDER BY received_on DESC, id DESC")]
        scan = _income.last_scan(conn)
    rows = [{'month': r['month'], 'source': r['source'], 'amount': round(r['amount'], 2), 'n': r['n']} for r in rows]
    totals: dict[str, dict] = {}
    for r in rows:
        t = totals.setdefault(r['source'], {'source': r['source'], 'amount': 0.0, 'n': 0})
        t['amount'] = round(t['amount'] + r['amount'], 2)
        t['n'] += r['n']
    return jsonify({
        'start': start,
        'months': months,
        'n': sum(t['n'] for t in totals.values()),
        'rows': sorted(rows, key=lambda r: (r['month'], r['source'])),
        'totals': sorted(totals.values(), key=lambda t: -t['amount']),
        'grand_total': round(sum(t['amount'] for t in totals.values()), 2),
        'entries': entries,
        'scan': scan,
    })


@app.post("/api/income/scan")
def api_income_scan():
    """Read income emails in the archive now (it also runs after each sync)."""
    from smart_home import income as _income
    r = _income.scan(_db_path)
    if not r['ok']:
        return jsonify({'error': f"The scan failed: {r['error']}"}), 500
    return jsonify(r)


@app.post("/api/income")
def api_income_add():
    """Enter income by hand: {received_on: YYYY-MM-DD, source, amount}."""
    data = request.get_json(silent=True) or {}
    try:
        day = datetime.date.fromisoformat(data.get('received_on') or '').isoformat()
    except (TypeError, ValueError):
        return jsonify({'error': 'received_on must be YYYY-MM-DD'}), 400
    source = (data.get('source') or '').strip()
    if not source:
        return jsonify({'error': 'Say where the income is from'}), 400
    try:
        amount = round(float(str(data.get('amount')).replace('$', '').replace(',', '')), 2)
    except (TypeError, ValueError):
        return jsonify({'error': 'amount must be a number'}), 400
    if amount <= 0:
        return jsonify({'error': 'amount must be more than zero'}), 400
    with _conn() as conn:
        cur = conn.execute("INSERT INTO income (received_on, source, amount, created_at) VALUES (?, ?, ?, ?)",
                           (day, source, amount, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    return jsonify({'ok': True, 'id': cur.lastrowid}), 201


@app.delete("/api/income/<int:income_id>")
def api_income_delete(income_id):
    """Delete income entered by hand. Income read from an email would just be
    read again by the next scan, so it can't be deleted."""
    with _conn() as conn:
        row = conn.execute("SELECT email_id FROM income WHERE id=?", (income_id,)).fetchone()
        if row is None:
            return jsonify({'error': 'Income not found'}), 404
        if row['email_id']:
            return jsonify({'error': 'Income read from an email can\'t be deleted'}), 409
        conn.execute("DELETE FROM income WHERE id=?", (income_id,))
    return jsonify({'ok': True})


_INCOME_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Income &mdash; Smart Home</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
  <style>__COMMON_CSS__
    .periods { display: flex; gap: .4rem; flex-wrap: wrap; margin-bottom: 1rem; }
    .periods button { background: #fff; color: #4a6080; border: 1px solid #d0dce8; border-radius: 6px; padding: .35rem 1rem; cursor: pointer; font-size: .85rem; font-weight: 500; }
    .periods button.active { background: #e07820; color: #fff; border-color: #e07820; }
    .layout { display: grid; grid-template-columns: minmax(0, 2fr) minmax(16rem, 1fr); gap: 1.2rem; align-items: start; }
    @media (max-width: 800px) { .layout { grid-template-columns: 1fr; } }
    .figures { display: flex; flex-wrap: wrap; gap: 1rem 2.4rem; }
    .figure .v { font-size: 1.7rem; font-weight: 700; font-variant-numeric: tabular-nums; line-height: 1.15; }
    .figure .l { font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; }
    .figure .s { font-size: .82rem; color: #7a90a8; }
    .pos { color: #1d7a50; } .neg { color: #b00; }
    .swatch { display: inline-block; width: .7rem; height: .7rem; border-radius: 2px; margin-right: .5rem; vertical-align: middle; }
    .form { display: grid; grid-template-columns: 1fr 1fr; gap: .7rem; }
    .form label { display: block; font-size: .72rem; color: #7a90a8; text-transform: uppercase; letter-spacing: .05em; font-weight: 600; margin-bottom: .25rem; }
    .form input { width: 100%; }
    .form .wide { grid-column: 1 / -1; }
    .entries { max-height: 28rem; overflow: auto; }
  </style>
</head>
<body>
  <h1>Income</h1>
  <div class="periods" id="periods">
    <button data-months="1">This month</button>
    <button data-months="3">3 months</button>
    <button data-months="6">6 months</button>
    <button data-months="12" class="active">12 months</button>
    <button data-months="120">All</button>
  </div>
  <div class="layout">
    <div>
      <div class="card">
        <h2>Income compared to spending</h2>
        <div class="figures" id="figures">&hellip;</div>
        <div id="chart-wrap" style="margin-top:1rem;display:none"><canvas id="chart" height="110"></canvas></div>
      </div>
      <div class="card">
        <h2>By month</h2>
        <table>
          <thead><tr><th>Month</th><th class="num">Income</th><th class="num">Receipts</th><th class="num">Utilities</th><th class="num">Left over</th></tr></thead>
          <tbody id="months"></tbody>
        </table>
      </div>
    </div>
    <div>
      <div class="card">
        <h2>By source</h2>
        <table><tbody id="totals"></tbody></table>
      </div>
      <div class="card">
        <h2>From email</h2>
        <div id="scan-status" class="muted">Loading&hellip;</div>
        <div class="actions" style="margin-top:.6rem"><button class="btn secondary" id="scan">Scan emails now</button></div>
      </div>
      <div class="card">
        <h2>Add income by hand</h2>
        <div class="form">
          <div><label for="f-date">Date</label><input type="date" id="f-date"></div>
          <div><label for="f-amount">Amount</label><input type="text" id="f-amount" inputmode="decimal" placeholder="0.00"></div>
          <div class="wide"><label for="f-source">From</label><input type="text" id="f-source" list="sources" placeholder="e.g. Paycheck"><datalist id="sources"></datalist></div>
          <div class="wide actions"><button class="btn" id="f-save">Add income</button> <span id="f-status" class="muted"></span></div>
        </div>
      </div>
      <div class="card">
        <h2>Payments</h2>
        <div class="entries"><table><tbody id="entries"></tbody></table></div>
      </div>
    </div>
  </div>
<script>__COMMON_JS__
const SOURCE_COLORS = ['#2db37a', '#16a085', '#27ae60', '#1abc9c', '#2e7dd4', '#8e44ad'];
let months = 12, chart = null;
const monthLabel = m => new Date(m + '-15').toLocaleDateString(undefined, {month: 'short', year: 'numeric'});
const sum = (rows, m) => rows.filter(r => r.month === m).reduce((a, r) => a + r.amount, 0);

function render(inc, rec, util) {
  const spent = rec.grand_total + util.grand_total, left = inc.grand_total - spent;
  const allMonths = [...new Set([...inc.rows, ...rec.rows, ...util.rows].map(r => r.month))].sort();
  const n = Math.max(1, allMonths.length);
  document.getElementById('figures').innerHTML = `
    <div class="figure"><div class="v pos">${money(inc.grand_total)}</div><div class="l">Income</div>
      <div class="s">${money(inc.grand_total / n)} a month</div></div>
    <div class="figure"><div class="v">${money(spent)}</div><div class="l">Spent</div>
      <div class="s">${money(rec.grand_total)} receipts + ${money(util.grand_total)} utilities</div></div>
    <div class="figure"><div class="v ${left >= 0 ? 'pos' : 'neg'}">${left < 0 ? '\\u2212' : ''}${money(Math.abs(left))}</div>
      <div class="l">${left >= 0 ? 'Left over' : 'Short'}</div>
      <div class="s">${spent > 0 ? `income covers ${Math.round(inc.grand_total / spent * 100)}% of spending` : ''}</div></div>`;

  document.getElementById('months').innerHTML = allMonths.length ? allMonths.slice().reverse().map(m => {
    const i = sum(inc.rows, m), r = sum(rec.rows, m), u = sum(util.rows, m), l = i - r - u;
    return `<tr><td>${monthLabel(m)}</td><td class="num pos">${money(i)}</td><td class="num">${money(r)}</td>
      <td class="num">${money(u)}</td><td class="num ${l >= 0 ? 'pos' : 'neg'}">${l < 0 ? '\\u2212' : ''}${money(Math.abs(l))}</td></tr>`;
  }).join('') : '<tr><td colspan="5" class="muted">Nothing in this period.</td></tr>';

  document.getElementById('totals').innerHTML = inc.totals.length ? inc.totals.map((t, i) => `<tr>
      <td><span class="swatch" style="background:${SOURCE_COLORS[i % SOURCE_COLORS.length]}"></span>${esc(t.source)}
        <div class="muted">${t.n} payment${t.n === 1 ? '' : 's'}</div></td>
      <td class="num">${money(t.amount)}</td></tr>`).join('')
    : '<tr><td class="muted">No income in this period.</td></tr>';

  document.getElementById('entries').innerHTML = inc.entries.length ? inc.entries.map(e => `<tr>
      <td>${esc(e.received_on)}</td>
      <td>${esc(e.source)}${e.email_id ? `<div class="muted"><a href="/email-archive/${encodeURIComponent(e.email_id)}">email</a></div>` : ''}</td>
      <td class="num">${money(e.amount)}</td>
      <td class="num">${e.email_id ? '' : `<button class="btn secondary" data-del="${e.id}">Delete</button>`}</td></tr>`).join('')
    : '<tr><td class="muted">No income yet.</td></tr>';
  document.getElementById('sources').innerHTML = [...new Set(inc.entries.map(e => e.source))]
    .map(s => `<option value="${esc(s)}">`).join('');

  const scan = inc.scan, st = document.getElementById('scan-status');
  let html = 'Reads Coinbase USDC reward emails from the email archive after each sync.';
  if (!scan) html += ' Not scanned yet.';
  else if (!scan.ok) html += `<div class="err">The last scan (${esc(scan.ts)}) failed: ${esc(scan.error)}</div>`;
  else html += ` Last scanned ${esc(scan.ts)}: ${scan.n_new} new.`;
  if (scan && scan.unreadable && scan.unreadable.length) html += `<div class="err" style="margin-top:.4rem">No amount in
      ${scan.unreadable.length} email${scan.unreadable.length === 1 ? '' : 's'}, so ${scan.unreadable.length === 1 ? 'it isn\\u2019t' : 'they aren\\u2019t'} counted:
      ${scan.unreadable.map(u => `<a href="/email-archive/${encodeURIComponent(u.message_id)}">${esc(u.received_at.slice(0, 10))}</a>`).join(', ')}</div>`;
  st.innerHTML = html;

  const wrap = document.getElementById('chart-wrap');
  if (allMonths.length < 2) { wrap.style.display = 'none'; return; }
  wrap.style.display = '';
  if (chart) chart.destroy();
  chart = new Chart(document.getElementById('chart'), {
    type: 'bar',
    data: {labels: allMonths.map(monthLabel), datasets: [
      {label: 'Income', backgroundColor: '#2db37a', stack: 'in', data: allMonths.map(m => sum(inc.rows, m))},
      {label: 'Receipts', backgroundColor: '#2e7dd4', stack: 'out', data: allMonths.map(m => sum(rec.rows, m))},
      {label: 'Utilities', backgroundColor: '#e07820', stack: 'out', data: allMonths.map(m => sum(util.rows, m))},
    ]},
    options: {
      animation: false,
      plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } },
                 tooltip: { callbacks: { label: ctx => ` ${ctx.dataset.label}: ${money(ctx.raw)}` } } },
      scales: { x: { stacked: true, grid: { display: false } }, y: { stacked: true, ticks: { callback: v => '$' + v } } },
    },
  });
}

async function load() {
  try {
    const [inc, rec, util] = await Promise.all([
      fetchJSON(`/api/income/summary?months=${months}`).catch(e => { throw new Error(`Income: ${e.message}`); }),
      fetchJSON(`/api/receipts/summary?months=${months}`).catch(e => { throw new Error(`Receipts: ${e.message}`); }),
      fetchJSON(`/api/utilities/summary?months=${months}`).catch(e => { throw new Error(`Utilities: ${e.message}`); }),
    ]);
    clearNetworkError();
    render(inc, rec, util);
  } catch (e) {
    showNetworkError(`Could not load income: ${e.message}`);
  }
}

document.getElementById('periods').addEventListener('click', e => {
  const b = e.target.closest('button[data-months]');
  if (!b) return;
  months = +b.dataset.months;
  document.querySelectorAll('#periods button').forEach(x => x.classList.toggle('active', x === b));
  load();
});
document.getElementById('scan').addEventListener('click', async e => {
  e.target.disabled = true;
  try {
    await fetchJSON('/api/income/scan', {method: 'POST'});
  } catch (err) {
    showNetworkError(`Could not scan emails: ${err.message}`);
  }
  e.target.disabled = false;
  load();
});
document.getElementById('f-date').value = new Date().toLocaleDateString('en-CA');
document.getElementById('f-save').addEventListener('click', async () => {
  const status = document.getElementById('f-status'), val = id => document.getElementById(id).value.trim();
  const amount = parseFloat(val('f-amount').replace(/[$,]/g, ''));
  if (!val('f-source')) { status.className = 'err'; status.textContent = 'Say where it\\u2019s from.'; return; }
  if (isNaN(amount)) { status.className = 'err'; status.textContent = 'Enter the amount.'; return; }
  status.className = 'muted'; status.textContent = 'Saving\\u2026';
  try {
    await sendJSON('/api/income', 'POST', {received_on: val('f-date'), source: val('f-source'), amount});
    status.textContent = 'Added';
    document.getElementById('f-amount').value = '';
    await load();
  } catch (e) {
    status.className = 'err'; status.textContent = 'Could not add it: ' + e.message;
  }
});
document.getElementById('entries').addEventListener('click', async e => {
  const b = e.target.closest('button[data-del]');
  if (!b || !confirm('Delete this income?')) return;
  try {
    await fetchJSON(`/api/income/${b.dataset.del}`, {method: 'DELETE'});
    await load();
  } catch (err) {
    showNetworkError(`Could not delete it: ${err.message}`);
  }
});
load();
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


@app.get("/income")
def income_page():
    return Response(_INCOME_PAGE, mimetype="text/html")


@app.get("/cost-of-living")
def cost_of_living_page():
    return Response(_COST_OF_LIVING_PAGE, mimetype="text/html")


@app.get("/api/ble-status")
def api_ble_status():
    """Whether the monitor's BLE scanner is running ({} if it hasn't said yet)."""
    import json
    with _conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='ble_scanner_status'").fetchone()
    return jsonify(json.loads(row[0]) if row else {})


# ---- Email archive (smart_home/email_archive.py) ------------------------------

@app.get("/api/email-archive/status")
def api_email_archive_status():
    from smart_home import email_archive as _archive
    return jsonify(_archive.status(_db_path))


@app.post("/api/email-archive/sync")
def api_email_archive_sync():
    from smart_home import email_archive as _archive, gmail as _gmail
    if not _gmail.CONFIG_PATH.exists():
        return jsonify({'error': "Gmail isn't connected. Run `smart-home gmail-setup` on tank2."}), 409
    if _archive.is_syncing(_db_path):
        return jsonify({'error': 'A sync is already running'}), 409
    _archive.sync_in_background(_db_path)
    return jsonify({'started': True}), 202


@app.get("/api/email-archive/messages")
def api_email_archive_messages():
    """?q= searches subject, sender, recipients and body (each word as a prefix)."""
    from smart_home import email_archive as _archive
    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except ValueError:
        return jsonify({'error': 'offset must be a number'}), 400
    try:
        return jsonify(_archive.search(_db_path, request.args.get('q', ''), offset))
    except sqlite3.OperationalError as e:
        return jsonify({'error': f'Search failed: {e}'}), 400


def _archived(message_id: str):
    """(row, parsed message, raw) or an error response."""
    from smart_home import email_archive as _archive
    try:
        found = _archive.get_message(_db_path, message_id)
    except _archive.ArchiveError as e:
        return None, (jsonify({'error': str(e)}), 500)
    if not found:
        return None, (jsonify({'error': 'That message isn’t in the archive'}), 404)
    row, raw = found
    return (row, _archive.parse(raw), raw), None


@app.get("/api/email-archive/messages/<message_id>")
def api_email_archive_message(message_id):
    from smart_home import email_archive as _archive
    found, err = _archived(message_id)
    if err:
        return err
    row, msg, _ = found
    return jsonify(dict(row,
                        date=_archive._header(msg, 'Date'),
                        to=_archive._header(msg, 'To'),
                        cc=_archive._header(msg, 'Cc'),
                        body=_archive.body_text(msg),
                        attachments=_archive.attachments(msg)))


@app.get("/api/email-archive/messages/<message_id>/raw")
def api_email_archive_raw(message_id):
    found, err = _archived(message_id)
    if err:
        return err
    return Response(found[2], mimetype="message/rfc822",
                    headers={'Content-Disposition': f'attachment; filename="{message_id}.eml"'})


@app.get("/api/email-archive/messages/<message_id>/attachments/<int:index>")
def api_email_archive_attachment(message_id, index):
    import urllib.parse
    from smart_home import email_archive as _archive
    found, err = _archived(message_id)
    if err:
        return err
    part = _archive.attachment(found[1], index)
    if not part:
        return jsonify({'error': 'No such attachment'}), 404
    filename, content_type, data = part
    return Response(data, mimetype=content_type,
                    headers={'Content-Disposition':
                             f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}"})


_EMAIL_ARCHIVE_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Email Archive &mdash; Smart Home</title>
  <style>__COMMON_CSS__
    .stats { display: flex; gap: 2rem; flex-wrap: wrap; margin-bottom: .8rem; }
    .stat .v { font-size: 1.5rem; font-weight: 700; font-variant-numeric: tabular-nums; }
    .bar { height: .5rem; background: #e8eef4; border-radius: 999px; overflow: hidden; margin: .4rem 0 .8rem; }
    .bar div { height: 100%; background: #2e7dd4; }
    .actions { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }
    .search { display: flex; gap: .5rem; margin-bottom: .9rem; }
    .search input { flex: 1; }
    tr.msg { cursor: pointer; }
    tr.msg:hover td { background: #f7fafc; }
    td.from { max-width: 14rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .snippet { color: #7a90a8; font-size: .8rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 40rem; }
    .label { font-size: .7rem; padding: .05rem .45rem; border-radius: 999px; background: #eef2f7; color: #4a6080; margin-right: .25rem; white-space: nowrap; }
    .label.deleted { background: #fdeaea; color: #b00; }
    .pager { display: flex; gap: .6rem; align-items: center; margin-top: .8rem; }
    details { margin-top: .8rem; font-size: .85rem; }
    summary { cursor: pointer; color: #2e7dd4; }
  </style>
</head>
<body>
  <h1>Email Archive</h1>
  <div class="card">
    <h2>Archive</h2>
    <div id="status" class="muted">Loading&hellip;</div>
  </div>
  <div class="card">
    <h2>Messages</h2>
    <form class="search" id="search">
      <input type="text" id="q" placeholder="Search subject, sender, recipients and text">
      <button class="btn" type="submit">Search</button>
    </form>
    <div class="muted" id="count"></div>
    <table>
      <thead><tr><th>Date</th><th>From</th><th>Subject</th></tr></thead>
      <tbody id="messages"><tr><td colspan="3" class="muted">Loading&hellip;</td></tr></tbody>
    </table>
    <div class="pager"><button class="btn secondary" id="prev">&larr; Newer</button><button class="btn secondary" id="next">Older &rarr;</button></div>
  </div>
<script>__COMMON_JS__
const HIDDEN_LABELS = new Set(['UNREAD', 'CATEGORY_PERSONAL', 'CATEGORY_UPDATES', 'CATEGORY_PROMOTIONS',
                               'CATEGORY_SOCIAL', 'CATEGORY_FORUMS', 'IMPORTANT']);
let q = '', offset = 0, statusTimer = null, wasSyncing = false;

function bytes(n) {
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}
function labels(list) {
  return list.filter(l => !HIDDEN_LABELS.has(l)).map(l => `<span class="label">${esc(l)}</span>`).join('');
}

function runText(r) {
  const what = r.kind === 'full' ? 'Full listing' : r.kind === 'update' ? 'Update' : 'Sync';
  if (!r.ended_at) return `${what} started ${esc(r.started_at)}: ${r.n_new} saved so far`;
  if (!r.ok) return `<span class="err">${what} ${esc(r.started_at)} failed: ${esc(r.error)}</span>`;
  return `${what} ${esc(r.started_at)}: ${r.n_new} new` + (r.error ? ` <span class="err">(${esc(r.error)})</span>` : '');
}

async function loadStatus() {
  clearTimeout(statusTimer);
  const el = document.getElementById('status');
  let s;
  try {
    s = await fetchJSON('/api/email-archive/status');
  } catch (e) {
    el.innerHTML = `<span class="err">Could not load the archive status: ${esc(e.message)}</span>`;
    statusTimer = setTimeout(loadStatus, 15000);
    return;
  }
  if (!s.connected) {
    el.innerHTML = 'Gmail isn\\u2019t connected. On tank2, run <code>smart-home gmail-setup</code>.';
    return;
  }
  const pct = s.gmail_total ? Math.min(100, s.n_messages / s.gmail_total * 100) : 0;
  const last = s.runs[0];
  let html = `<div class="stats">
      <div class="stat"><div class="v">${s.n_messages.toLocaleString()}</div><div class="muted">messages saved${s.gmail_total ? ` of about ${s.gmail_total.toLocaleString()} in Gmail` : ''}</div></div>
      <div class="stat"><div class="v">${bytes(s.size)}</div><div class="muted">on tank2</div></div>
      ${s.oldest ? `<div class="stat"><div class="v">${esc(s.oldest.slice(0, 4))}&ndash;${esc(s.newest.slice(0, 4))}</div><div class="muted">oldest to newest</div></div>` : ''}
      ${s.n_deleted ? `<div class="stat"><div class="v">${s.n_deleted.toLocaleString()}</div><div class="muted">deleted from Gmail, kept here</div></div>` : ''}
    </div>`;
  if (!s.full_listing_done) html += `<div class="bar"><div style="width:${pct.toFixed(1)}%"></div></div>
      <div class="muted" style="margin-bottom:.6rem">The first sync is copying the whole mailbox, newest first. It picks up where it left off after a restart.</div>`;
  if (last && !last.ok && last.ended_at) html += `<div class="warn err">The last sync (${esc(last.started_at)}) failed: ${esc(last.error)}</div>`;
  if (s.n_failed) html += `<div class="warn">${s.n_failed} message(s) couldn\\u2019t be saved. Each is tried again on every sync, up to ${s.max_attempts} times.</div>`;
  html += `<div class="actions"><button class="btn secondary" id="sync" ${s.syncing ? 'disabled' : ''}>${s.syncing ? 'Syncing\\u2026' : 'Sync now'}</button>
      <span class="muted">${last ? runText(last) : 'Not synced yet.'} Syncs every ${s.interval_minutes} minutes into <code>${esc(s.path)}</code>.</span></div>`;
  if (s.runs.length > 1 || s.failed.length) html += `<details><summary>Recent syncs${s.failed.length ? ' and failures' : ''}</summary>
      <table style="margin-top:.5rem"><tbody>${s.runs.map(r => `<tr><td>${runText(r)}</td></tr>`).join('')}</tbody></table>
      ${s.failed.length ? `<table style="margin-top:.5rem"><thead><tr><th>Message</th><th>Error</th><th class="num">Tries</th></tr></thead><tbody>
        ${s.failed.map(f => `<tr><td><code>${esc(f.message_id)}</code></td><td class="err">${esc(f.error)}</td><td class="num">${f.attempts}</td></tr>`).join('')}</tbody></table>` : ''}
    </details>`;
  el.innerHTML = html;
  document.getElementById('sync').addEventListener('click', syncNow);
  // While syncing, keep the numbers moving; refresh the list once it finishes
  if (s.syncing) statusTimer = setTimeout(loadStatus, 5000);
  else if (wasSyncing && !q && !offset) loadMessages();
  wasSyncing = s.syncing;
}

async function syncNow() {
  try {
    await fetchJSON('/api/email-archive/sync', {method: 'POST'});
  } catch (e) {
    showNetworkError(`Could not start a sync: ${e.message}`);
  }
  loadStatus();
}

async function loadMessages() {
  const tbody = document.getElementById('messages');
  let d;
  try {
    d = await fetchJSON(`/api/email-archive/messages?q=${encodeURIComponent(q)}&offset=${offset}`);
    clearNetworkError();
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="3" class="err">Could not load messages: ${esc(e.message)}</td></tr>`;
    return;
  }
  document.getElementById('count').textContent = d.total
    ? `${(offset + 1).toLocaleString()}\\u2013${(offset + d.messages.length).toLocaleString()} of ${d.total.toLocaleString()}${q ? ' matching' : ''}`
    : '';
  tbody.innerHTML = d.messages.length ? d.messages.map(m => `<tr class="msg" data-id="${esc(m.message_id)}">
      <td class="muted" style="white-space:nowrap">${esc(m.received_at.slice(0, 10))}</td>
      <td class="from" title="${esc(m.sender)}">${esc(m.sender)}</td>
      <td>${labels(m.labels)}${m.deleted_at ? '<span class="label deleted">Deleted from Gmail</span>' : ''}${esc(m.subject || '(no subject)')}
        <div class="snippet">${esc(m.snippet)}</div></td></tr>`).join('')
    : `<tr><td colspan="3" class="muted">${q ? 'Nothing matches.' : 'Nothing archived yet.'}</td></tr>`;
  document.getElementById('prev').disabled = offset === 0;
  document.getElementById('next').disabled = offset + d.messages.length >= d.total;
}

document.getElementById('search').addEventListener('submit', e => {
  e.preventDefault();
  q = document.getElementById('q').value.trim();
  offset = 0;
  loadMessages();
});
document.getElementById('prev').addEventListener('click', () => { offset = Math.max(0, offset - 50); loadMessages(); });
document.getElementById('next').addEventListener('click', () => { offset += 50; loadMessages(); });
document.getElementById('messages').addEventListener('click', e => {
  const tr = e.target.closest('tr.msg');
  if (tr) location.href = `/email-archive/${encodeURIComponent(tr.dataset.id)}`;
});
loadStatus();
loadMessages();
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


_EMAIL_MESSAGE_PAGE = """\\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Email &mdash; Smart Home</title>
  <style>__COMMON_CSS__
    h1 { overflow-wrap: anywhere; }
    .headers td:first-child { color: #7a90a8; width: 5rem; font-size: .8rem; text-transform: uppercase; letter-spacing: .05em; vertical-align: top; }
    .headers td { overflow-wrap: anywhere; }
    .body { white-space: pre-wrap; font: .88rem/1.5 system-ui, sans-serif; overflow-wrap: anywhere; color: #2c3e50; }
    .links a { color: #2e7dd4; text-decoration: none; margin-right: 1rem; font-size: .88rem; }
    .links a:hover { text-decoration: underline; }
    .label { font-size: .7rem; padding: .05rem .45rem; border-radius: 999px; background: #eef2f7; color: #4a6080; margin-right: .25rem; }
  </style>
</head>
<body>
  <h1 id="title">Email</h1>
  <div id="banners"></div>
  <div class="card">
    <table class="headers"><tbody id="headers"><tr><td colspan="2" class="muted">Loading&hellip;</td></tr></tbody></table>
    <div class="links" style="margin-top:.8rem" id="links"></div>
  </div>
  <div class="card"><div class="body" id="body"></div></div>
<script>__COMMON_JS__
const MID = decodeURIComponent(location.pathname.split('/').pop());
const API = `/api/email-archive/messages/${encodeURIComponent(MID)}`;
function bytes(n) {
  const u = ['B', 'KB', 'MB', 'GB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}
(async () => {
  let m;
  try {
    m = await fetchJSON(API);
  } catch (e) {
    document.getElementById('headers').innerHTML = `<tr><td colspan="2" class="err">Could not load this email: ${esc(e.message)}</td></tr>`;
    return;
  }
  document.title = `${m.subject || 'Email'} \\u2014 Smart Home`;
  document.getElementById('title').textContent = m.subject || '(no subject)';
  if (m.deleted_at) document.getElementById('banners').innerHTML =
    `<div class="warn">Deleted from Gmail (noticed ${esc(m.deleted_at)}). This is the archived copy.</div>`;
  const rows = [['From', m.sender], ['To', m.to], ['Cc', m.cc], ['Date', m.date || m.received_at]].filter(r => r[1]);
  document.getElementById('headers').innerHTML = rows.map(([k, v]) => `<tr><td>${k}</td><td>${esc(v)}</td></tr>`).join('')
    + (m.labels.length ? `<tr><td>Labels</td><td>${m.labels.map(l => `<span class="label">${esc(l)}</span>`).join('')}</td></tr>` : '');
  document.getElementById('links').innerHTML = `<a href="${API}/raw">Download .eml (${bytes(m.size)})</a>`
    + m.attachments.map(a => `<a href="${API}/attachments/${a.index}">&#128206; ${esc(a.filename)} (${bytes(a.size)})</a>`).join('');
  document.getElementById('body').textContent = m.body || '(No text in this email.)';
})();
</script>
</body>
</html>""".replace("__COMMON_CSS__", _RECEIPTS_COMMON_CSS).replace("__COMMON_JS__", _RECEIPTS_COMMON_JS)


@app.get("/email-archive")
def email_archive_page():
    return Response(_EMAIL_ARCHIVE_PAGE, mimetype="text/html")


@app.get("/email-archive/<message_id>")
def email_archive_message_page(message_id):
    return Response(_EMAIL_MESSAGE_PAGE, mimetype="text/html")


def run(db_path: str, host: str, port: int, debug: bool) -> None:
    global _db_path
    _db_path = db_path
    open_db(db_path).close()  # ensure schema exists
    app.run(host=host, port=port, debug=debug)
