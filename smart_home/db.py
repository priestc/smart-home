from __future__ import annotations
import sqlite3
import datetime
from pathlib import Path


def open_db(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS readings (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          TEXT    NOT NULL,
            address     TEXT,
            label       TEXT,
            temp_f      REAL,
            humidity    REAL,
            rssi        INTEGER,
            battery     INTEGER,
            raw_reading TEXT,
            UNIQUE(ts, label)
        )
    """)
    # Latest reading per sensor (/api/current) and per-label history lookups.
    conn.execute("CREATE INDEX IF NOT EXISTS readings_label_ts ON readings (label, ts)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS temperature_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          TEXT    NOT NULL,
            event_type  TEXT    NOT NULL,
            value       REAL,
            details     TEXT,
            UNIQUE(ts, event_type)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS process_stats (
            ts          TEXT PRIMARY KEY,
            cpu_percent REAL,
            mem_mb      REAL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS plug_readings (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            TEXT NOT NULL,
            address       TEXT,
            label         TEXT,
            watts         REAL,
            watts_calc    REAL,
            volts         REAL,
            amps          REAL,
            energy_wh     REAL,
            power_factor  INTEGER,
            is_on         INTEGER,
            today_kwh     REAL,
            yesterday_kwh REAL,
            UNIQUE(ts, label)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS plug_readings_label_ts ON plug_readings (label, ts DESC)")
    for col in ("today_kwh REAL", "yesterday_kwh REAL", "watts_calc REAL"):
        try:
            conn.execute(f"ALTER TABLE plug_readings ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS garage_events (
            id    INTEGER PRIMARY KEY AUTOINCREMENT,
            ts    TEXT NOT NULL,
            name  TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('open','closed'))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS garage_events_name_ts ON garage_events (name, ts DESC)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS camera_events (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ts         TEXT NOT NULL,
            camera     TEXT NOT NULL,
            zone       TEXT NOT NULL,
            pct        REAL,
            screenshot BLOB
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS camera_events_camera_ts ON camera_events (camera, ts DESC)")
    # Vehicle presence (smart_home/vehicles.py): when a parked vehicle leaves a
    # camera zone and returns. 'event' is 'left' or 'returned' ('false_left' = a left later found wrong); vehicle_type is
    # the vision model's guess; screenshot is the full frame at the transition.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS vehicle_events (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           TEXT NOT NULL,
            camera       TEXT NOT NULL,
            zone         TEXT NOT NULL,
            vehicle      TEXT,
            event        TEXT NOT NULL,
            vehicle_type TEXT,
            notes        TEXT,
            screenshot   BLOB,
            clip_path    TEXT,
            corrected_ts TEXT,
            inaccurate   INTEGER DEFAULT 0
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS vehicle_events_cz_ts ON vehicle_events (camera, zone, ts DESC)")
    # Migrate older DBs: clip_path = permanent ±buffer event clip kept past the
    # 7-day prune for test data; corrected_ts = user-edited true event time;
    # inaccurate = 1 marks a known-imprecise time (e.g. an estimate across a
    # footage gap) so it is never used as a test fixture.
    for _col in ("clip_path TEXT", "corrected_ts TEXT", "inaccurate INTEGER DEFAULT 0"):
        try:
            conn.execute(f"ALTER TABLE vehicle_events ADD COLUMN {_col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    # Delivery log (smart_home/deliveries.py): delivery vehicles seen by the camera.
    # delivered = to us; clip_start/clip_end = what the saved clip should cover
    # (clip_end NULL while the vehicle is still here).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS deliveries (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            started    TEXT NOT NULL,
            ended      TEXT NOT NULL,
            stopped_at TEXT,
            camera     TEXT NOT NULL,
            carrier    TEXT NOT NULL,
            delivered  INTEGER NOT NULL,
            place      TEXT NOT NULL,
            direction  TEXT,
            notes      TEXT,
            photo      BLOB,
            alert_id   INTEGER,
            clip_start TEXT NOT NULL,
            clip_end   TEXT,
            clip_path  TEXT,
            clip_error TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS deliveries_started ON deliveries (started DESC)")
    # Last known presence per zone, so a watcher restart doesn't log a spurious
    # transition. present: 1 present, 0 absent, NULL not yet established.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS vehicle_state (
            camera       TEXT NOT NULL,
            zone         TEXT NOT NULL,
            present      INTEGER,
            vehicle_type TEXT,
            updated_at   TEXT,
            PRIMARY KEY (camera, zone)
        )
    """)
    # Every vision-model call the vehicle watcher makes (the expensive stage,
    # gated behind cheap pixel-change detection). Shown in the camera UI so the
    # model's activity is visible. reason = what triggered it; status ok/error.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS vehicle_model_runs (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           TEXT NOT NULL,
            camera       TEXT NOT NULL,
            zone         TEXT NOT NULL,
            reason       TEXT,
            status       TEXT,
            present      INTEGER,
            vehicle_type TEXT,
            model        TEXT,
            duration_ms  REAL,
            detail       TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS vehicle_model_runs_cz_ts ON vehicle_model_runs (camera, zone, ts DESC)")
    # Driveway alerts (smart_home/driveway_alert.py): each time a vehicle crosses
    # the camera's alert zone. status: alerted (push sent), pending (waiting to
    # see if it's the user's own vehicle), own_vehicle, outbound (leaving, no
    # alert), no_vehicle (model saw none), error. image = the photo pushed.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS driveway_alerts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           TEXT NOT NULL,
            decided_at   TEXT,
            camera       TEXT NOT NULL,
            zone         TEXT NOT NULL,
            direction    TEXT,
            dy           REAL,
            peak_motion  REAL,
            status       TEXT NOT NULL,
            vehicle_type TEXT,
            color        TEXT,
            make_model   TEXT,
            markings     TEXT,
            description  TEXT,
            model        TEXT,
            notified     INTEGER DEFAULT 0,
            detail       TEXT,
            image        BLOB
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS driveway_alerts_ts ON driveway_alerts (ts DESC)")
    # Night sky (smart_home/night_sky.py): one row per scanned night, and one
    # per thing found in the sky (meteors so far).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sky_scans (
            night          TEXT PRIMARY KEY,
            scanned_at     TEXT NOT NULL,
            segments       INTEGER,
            dark_segments  INTEGER,
            dark_frames    INTEGER,
            dark_from      TEXT,
            dark_to        TEXT,
            meteors        INTEGER,
            errors         TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sky_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            night       TEXT NOT NULL,
            ts          TEXT NOT NULL,
            kind        TEXT NOT NULL,
            duration_s  REAL,
            x           INTEGER,
            y           INTEGER,
            length_px   INTEGER,
            peak        INTEGER,
            frames      INTEGER,
            clip_path   TEXT,
            image_path  TEXT,
            notes       TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS sky_events_ts ON sky_events (ts)")
    # Camera alignment (smart_home/zone_align.py): each measurement of how far a
    # camera has turned/shifted since its zones were drawn. A is the 2x3 affine
    # (JSON) taking reference-image pixels to the camera's pixels at `ts`.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS camera_alignment (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ts        TEXT NOT NULL,
            camera    TEXT NOT NULL,
            source    TEXT NOT NULL,
            ok        INTEGER NOT NULL,
            angle     REAL,
            dx        REAL,
            dy        REAL,
            scale     REAL,
            inliers   INTEGER,
            matches   INTEGER,
            A         TEXT,
            ref_saved TEXT,
            note      TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS camera_alignment_cam_ts ON camera_alignment (camera, ts)")
    # Garage cars (smart_home/garage_auto.py): whether each garage car is home
    # or away. Only an away car's door can be auto-opened, and only for that car.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS garage_cars (
            car     TEXT PRIMARY KEY,
            door    TEXT NOT NULL,
            status  TEXT NOT NULL,
            since   TEXT,
            detail  TEXT
        )
    """)
    # focus_x/focus_y: the vehicle's normalized position in the photo, which
    # the iOS app centers on screen.
    # night: 1 if it happened in the dark (the push uses a wider zoom then).
    for _col in ("focus_x REAL", "focus_y REAL", "night INTEGER DEFAULT 0"):
        try:
            conn.execute(f"ALTER TABLE driveway_alerts ADD COLUMN {_col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    # Migrate: add screenshot column to existing DBs
    try:
        conn.execute("ALTER TABLE camera_events ADD COLUMN screenshot BLOB")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS camera_vitals (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            ts             TEXT NOT NULL,
            camera         TEXT NOT NULL,
            temp_c         REAL,
            wifi_rssi      INTEGER,
            free_heap_kb   INTEGER,
            uptime_s       INTEGER,
            psram_total_kb INTEGER,
            frame_age_s    REAL,
            ffmpeg_restarts INTEGER
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS camera_vitals_camera_ts ON camera_vitals (camera, ts DESC)")
    # Migrate: add psram_total_kb column to existing DBs
    try:
        conn.execute("ALTER TABLE camera_vitals ADD COLUMN psram_total_kb INTEGER")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: RTSP-adapter cameras report stream health instead of ESP32 sensors
    for _col, _type in (("frame_age_s", "REAL"), ("ffmpeg_restarts", "INTEGER")):
        try:
            conn.execute(f"ALTER TABLE camera_vitals ADD COLUMN {_col} {_type}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    # 10-second per-device bandwidth from the router was stored here until 12/2026;
    # the router now keeps daily totals itself (BandwidthByDevice).
    conn.execute("DROP TABLE IF EXISTS bandwidth_readings")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pool_readings (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            ts       TEXT NOT NULL,
            address  TEXT,
            label    TEXT,
            zone     TEXT,
            temp_c   REAL,
            ph       REAL,
            ec       INTEGER,
            tds      INTEGER,
            orp      INTEGER,
            chlorine REAL,
            battery  INTEGER,
            rssi     INTEGER,
            UNIQUE(ts, label)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS pool_readings_label_ts ON pool_readings (label, ts DESC)")
    try:
        conn.execute("ALTER TABLE pool_readings ADD COLUMN zone TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.execute("CREATE INDEX IF NOT EXISTS pool_readings_zone_ts ON pool_readings (zone, ts DESC)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS wc_zones (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS db_size_readings (
            ts    TEXT NOT NULL,
            name  TEXT NOT NULL,
            bytes INTEGER NOT NULL,
            PRIMARY KEY (ts, name)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS camera_process_stats (
            ts          TEXT    NOT NULL,
            camera      TEXT    NOT NULL,
            cpu_percent REAL,
            mem_mb      REAL,
            PRIMARY KEY (ts, camera)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ble_rssi (
            label   TEXT PRIMARY KEY,
            address TEXT,
            rssi    INTEGER,
            ts      TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gatt_tasks (
            id          TEXT PRIMARY KEY,
            ts          TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
            address     TEXT NOT NULL,
            device_type TEXT NOT NULL,
            label       TEXT,
            relay_id    TEXT NOT NULL,
            status      TEXT DEFAULT 'pending',
            result_hex  TEXT,
            error       TEXT,
            updated_ts  TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS relay_log (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           TEXT NOT NULL,
            relay_id     TEXT NOT NULL,
            batch_ts     TEXT,
            n_adverts    INTEGER,
            n_inserted   INTEGER,
            presence_json TEXT,
            labeled_json  TEXT,
            rev           INTEGER
        )
    """)
    for col, defn in [("labeled_json", "TEXT"), ("rev", "INTEGER"), ("server_cmd", "TEXT")]:
        try:
            conn.execute(f"ALTER TABLE relay_log ADD COLUMN {col} {defn}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS relay_checkin (
            relay_id    TEXT PRIMARY KEY,
            ts          TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS relay_presence_sighting (
            relay_id     TEXT NOT NULL,
            label        TEXT NOT NULL,
            ts           TEXT NOT NULL,
            last_seen_ts TEXT,
            PRIMARY KEY (relay_id, label)
        )
    """)
    try:
        conn.execute("ALTER TABLE relay_presence_sighting ADD COLUMN last_seen_ts TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        conn.execute("ALTER TABLE wc_zones ADD COLUMN mode TEXT NOT NULL DEFAULT 'continuous'")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        conn.execute("ALTER TABLE wc_zones ADD COLUMN zone_type TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS property_polygon (
            id           INTEGER PRIMARY KEY,
            polygon_json TEXT,
            center_lat   REAL,
            center_lon   REAL,
            updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gas_stations (
            place_id   TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            address    TEXT,
            city       TEXT,
            lat        REAL NOT NULL,
            lon        REAL NOT NULL,
            first_seen TEXT NOT NULL,
            last_seen  TEXT NOT NULL
        )
    """)
    # One row per station / fuel type / fetch day. price_updated is Google's
    # own timestamp for when the price was last reported, which can lag the
    # fetch date by days for less-trafficked stations.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gas_prices (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            fetch_date    TEXT NOT NULL,
            place_id      TEXT NOT NULL,
            fuel_type     TEXT NOT NULL,
            price         REAL NOT NULL,
            price_updated TEXT,
            UNIQUE(fetch_date, place_id, fuel_type)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS gas_prices_place_type_date ON gas_prices (place_id, fuel_type, fetch_date DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS gas_prices_date_type ON gas_prices (fetch_date, fuel_type)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gas_fetch_runs (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ts         TEXT NOT NULL,
            fetch_date TEXT NOT NULL,
            ok         INTEGER NOT NULL,
            n_requests INTEGER,
            n_stations INTEGER,
            n_prices   INTEGER,
            error      TEXT
        )
    """)
    # Water softener salt refills (see softener.py). days_late is how many days
    # later than ideal the salt went in (negative = early), by the user's judgement.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS softener_salt_additions (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            day        TEXT NOT NULL,
            days_late  INTEGER NOT NULL DEFAULT 0,
            note       TEXT,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS softener_reminders (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            addition_id INTEGER NOT NULL,
            sent_at     TEXT NOT NULL
        )
    """)
    try:  # 40 lb bags put in at that refill
        conn.execute("ALTER TABLE softener_salt_additions ADD COLUMN bags REAL NOT NULL DEFAULT 1")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    # Salt level readings: inches from the top of the salt down to the top of
    # the brine well tube (bigger = less salt). A reading taken just before or
    # just after a refill has addition_id set and phase 'before' or 'after';
    # a routine check has neither.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS softener_salt_levels (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            day         TEXT NOT NULL,
            inches      REAL NOT NULL,
            addition_id INTEGER,
            phase       TEXT,
            note        TEXT,
            created_at  TEXT NOT NULL
        )
    """)
    # Enphase solar (see enphase.py): one row a minute from the gateway.
    # *_wh are the meters' lifetime counters; net_w > 0 is importing from the grid.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS solar_readings (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            ts               TEXT NOT NULL,
            production_w     REAL,
            consumption_w    REAL,
            net_w            REAL,
            production_wh    REAL,
            consumption_wh   REAL,
            inverters_active INTEGER
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS solar_readings_ts ON solar_readings (ts)")
    try:  # 'enlighten' for 15-minute rows backfilled from the cloud; NULL from the gateway
        conn.execute("ALTER TABLE solar_readings ADD COLUMN source TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    conn.execute("""
        CREATE TABLE IF NOT EXISTS solar_inverter_readings (
            serial    TEXT NOT NULL,
            report_ts TEXT NOT NULL,
            watts     REAL,
            max_watts REAL,
            PRIMARY KEY (serial, report_ts)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS solar_status (
            id           INTEGER PRIMARY KEY CHECK (id = 1),
            last_attempt TEXT,
            last_ok      TEXT,
            last_error   TEXT
        )
    """)
    try:  # the last failure filling gaps in the readings from Enlighten (enphase.fill_gaps)
        conn.execute("ALTER TABLE solar_status ADD COLUMN gap_error TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    conn.execute("""
        CREATE TABLE IF NOT EXISTS softener_level_reminders (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at TEXT NOT NULL
        )
    """)
    # Receipts photographed in the iOS app and read by a local vision model. status is
    # 'processing', 'done' or 'error'; purchase_date falls back to the upload
    # date in summaries when the receipt doesn't print one.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS receipts (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            uploaded_at   TEXT NOT NULL,
            status        TEXT NOT NULL,
            error         TEXT,
            processed_at  TEXT,
            image_path    TEXT NOT NULL,
            media_type    TEXT NOT NULL,
            merchant      TEXT,
            purchase_date TEXT,
            subtotal      REAL,
            tax           REAL,
            total         REAL,
            notes         TEXT,
            raw_json      TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS receipt_items (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            receipt_id  INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
            position    INTEGER NOT NULL,
            description TEXT NOT NULL,
            quantity    REAL,
            total_price REAL NOT NULL,
            category    TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS receipt_items_receipt ON receipt_items (receipt_id)")
    # kind is 'receipt' or 'bill'. A utility bill also records which utility
    # it is and the usage printed on it (e.g. 1440 gal); its amount is total.
    # due_date is no longer used.
    # source is 'email' for a bill read from Gmail (email_id is its message;
    # see gmail.py), otherwise NULL. period_months is how many months a bill
    # covers (e.g. 6 for car insurance); NULL means one. unit_price is the
    # price per unit of usage as printed (a propane bill's price per gallon)
    # and lease_fee an annual tank lease charged on the bill, reconnect_fee a
    # tank reconnection charge; all are part of total (as is tax, which a
    # propane bill may print).
    # pdf_path is a bill's PDF fetched through its email's link (see
    # epe_bill.py), whose charges are the bill's receipt_items; pdf_error is
    # why the PDF couldn't be fetched or read. one_time is 1 for a charge that
    # isn't a regular bill (e.g. a solar application fee), which is left out of
    # the averages on /utilities.
    for col in ("kind TEXT NOT NULL DEFAULT 'receipt'", "utility TEXT", "usage_amount REAL",
                "usage_unit TEXT", "due_date TEXT", "source TEXT", "email_id TEXT", "period_months INTEGER",
                "unit_price REAL", "lease_fee REAL", "reconnect_fee REAL", "pdf_path TEXT", "pdf_error TEXT",
                "one_time INTEGER"):
        try:
            conn.execute(f"ALTER TABLE receipts ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    # Every email gmail.py has looked at. status is 'processing', 'imported'
    # (receipt_id is its bill), 'skipped' (reason says why) or 'error'.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS email_bills (
            message_id   TEXT PRIMARY KEY,
            received_at  TEXT NOT NULL,
            sender       TEXT NOT NULL,
            subject      TEXT NOT NULL,
            body_text    TEXT NOT NULL,
            status       TEXT NOT NULL,
            email_type   TEXT,
            reason       TEXT,
            receipt_id   INTEGER,
            processed_at TEXT
        )
    """)
    # A propane tank's gauge, read by hand: percent full on read_on. A
    # reading on a delivery's billing date is taken after the delivery. The
    # tank's size in gallons is the setting propane_tank_gallons.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS propane_readings (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            read_on TEXT NOT NULL,
            percent REAL NOT NULL
        )
    """)
    # Amazon order emails amazon.py has looked at (from the email archive).
    # status is 'processing', 'imported' (its receipts have source='amazon'
    # and email_id=message_id; for a cancellation, applied to the order's
    # receipt), 'skipped' or 'needs_attention' (a cancellation, reason says
    # why) or 'error' (reason says why; retried each scan).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS amazon_emails (
            message_id   TEXT PRIMARY KEY,
            received_at  TEXT NOT NULL,
            subject      TEXT NOT NULL,
            status       TEXT NOT NULL,
            reason       TEXT,
            processed_at TEXT
        )
    """)
    # kind is 'order' (NULL on older rows) or 'cancellation'; order_id is the
    # order a cancellation is for
    for col in ("kind TEXT", "order_id TEXT"):
        try:
            conn.execute(f"ALTER TABLE amazon_emails ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    # AliExpress orders found in the email archive (see aliexpress.py). status
    # is 'processing', 'imported' (receipt_id is its receipt), 'cancelled' or
    # 'error' (reason says why; retried each scan). n_emails is how many
    # emails about it had been looked at.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS aliexpress_orders (
            order_id     TEXT PRIMARY KEY,
            first_email  TEXT NOT NULL,
            n_emails     INTEGER NOT NULL,
            status       TEXT NOT NULL,
            reason       TEXT,
            receipt_id   INTEGER,
            processed_at TEXT
        )
    """)
    # picture_status is 'done' once its products' pictures were saved, or why
    # one couldn't be; NULL if not tried yet
    for col in ("picture_status TEXT", "picture_tries INTEGER NOT NULL DEFAULT 0"):
        try:
            conn.execute(f"ALTER TABLE aliexpress_orders ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    # Money coming in (see income.py). received_on is the day it was paid;
    # email_id is the Gmail message it was read from, NULL if entered by hand.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS income (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            received_on TEXT NOT NULL,
            source      TEXT NOT NULL,
            amount      REAL NOT NULL,
            email_id    TEXT UNIQUE,
            subject     TEXT,
            created_at  TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS income_received ON income (received_on)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS email_bill_checks (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ts         TEXT NOT NULL,
            ok         INTEGER NOT NULL,
            error      TEXT,
            n_new      INTEGER,
            n_imported INTEGER
        )
    """)
    # raw_text and item_code are the line as printed (e.g. Walmart's 12-digit
    # item number); name_key is derived from them and links the item to a
    # product (see product_keys). NULL for hand-added items.
    for col in ("raw_text TEXT", "item_code TEXT", "name_key TEXT"):
        try:
            conn.execute(f"ALTER TABLE receipt_items ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.execute("CREATE INDEX IF NOT EXISTS receipt_items_name_key ON receipt_items (name_key)")
    # A line's quantity is an amount of product in `unit` ('ea', 'oz' or 'lb'),
    # set when the receipt prints a weight or count, or entered by hand. It
    # overrides the product's default quantity.
    try:
        conn.execute("ALTER TABLE receipt_items ADD COLUMN unit TEXT")
        # Earlier readings put a guessed count of 1 on nearly every line
        conn.execute("UPDATE receipt_items SET quantity=NULL WHERE quantity=1")
        conn.execute("UPDATE receipt_items SET unit='ea' WHERE quantity IS NOT NULL")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    # GPU/CPU temperatures recorded once a second while a receipt is read
    # (smart_home/gpu_monitor.py). A run with no ended_at never finished:
    # the machine crashed or the service was restarted mid-scan.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gpu_runs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            receipt_id  INTEGER,
            kind        TEXT NOT NULL DEFAULT 'scan',  -- 'scan' or 'test' (photo re-read, results discarded)
            started_at  TEXT NOT NULL,
            ended_at    TEXT,
            outcome     TEXT,
            error       TEXT,
            note        TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gpu_samples (
            run_id   INTEGER NOT NULL REFERENCES gpu_runs(id) ON DELETE CASCADE,
            t        REAL NOT NULL,
            edge     REAL,
            junction REAL,
            mem      REAL,
            power    REAL,
            sclk     REAL,
            fan_rpm  REAL,
            cpu      REAL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS gpu_samples_run ON gpu_samples (run_id)")
    # Before products existed, friendly names and default quantities were kept
    # per printed line in receipt_known_items (earlier still, receipt_item_names);
    # _migrate_known_items_to_products turns them into products.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipt_item_names'").fetchone():
        conn.execute("CREATE TABLE IF NOT EXISTS receipt_known_items (name_key TEXT PRIMARY KEY, name TEXT, "
                     "quantity REAL, unit TEXT, updated_at TEXT NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO receipt_known_items (name_key, name, updated_at) "
                     "SELECT name_key, name, updated_at FROM receipt_item_names")
        conn.execute("DROP TABLE receipt_item_names")
    # A product is the thing a receipt-item (a line on a receipt) describes.
    # Many receipt-items point to one product, including lines from different
    # stores (the same pizza bought at Walmart and at Albertsons). quantity +
    # unit is the amount in one purchase (e.g. 21.7 oz); a receipt-item's own
    # quantity overrides it. receipt_items.description mirrors the product name.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            quantity   REAL,
            unit       TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    # Which product a printed line (receipt_items.name_key) is. Kept apart from
    # receipt_items so the link survives a receipt being re-read or deleted,
    # and the next receipt printing the same line finds its product.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS product_keys (
            name_key   TEXT PRIMARY KEY,
            product_id INTEGER NOT NULL REFERENCES products(id)
        )
    """)
    try:
        conn.execute("ALTER TABLE receipt_items ADD COLUMN product_id INTEGER REFERENCES products(id)")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.execute("CREATE INDEX IF NOT EXISTS receipt_items_product ON receipt_items (product_id)")
    # Sub-categories within a receipt category (e.g. "Frozen pizza" in
    # Groceries). A product belongs to at most one, so tagging it once covers
    # every receipt it's on. New ones are made from the receipt page.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS subcategories (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            category   TEXT NOT NULL,
            name       TEXT NOT NULL COLLATE NOCASE,
            created_at TEXT NOT NULL,
            UNIQUE (category, name)
        )
    """)
    try:
        conn.execute("ALTER TABLE products ADD COLUMN subcategory_id INTEGER REFERENCES subcategories(id)")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    # storage: how it's kept unopened, 'frozen', 'refrigerated' or 'shelf'.
    # count: pieces in one package (e.g. 130 pizza rolls), kept alongside the
    # net weight in quantity/unit. Both come from a product photo.
    # brand, size_text (every size as printed), upc, other_text: read off the
    # package or entered on the product's page; '' is one cleared by hand.
    # label_type: 'fixed' (the same package every time: its weight and count
    # come from the product) or 'variable' (weighed and priced by the store,
    # like a deli salad: each purchase's weight comes from its receipt line).
    # NULL is not decided yet, treated as fixed; detect_variable_label() and
    # reading the package's photos only ever change a NULL.
    for col in ("storage TEXT", "count INTEGER", "brand TEXT", "size_text TEXT", "upc TEXT", "other_text TEXT",
                "label_type TEXT"):
        try:
            conn.execute(f"ALTER TABLE products ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    detect_variable_label(conn)
    from smart_home import apps as _apps
    _apps.ensure_tables(conn)
    conn.commit()
    # Products are sorted into the zones on /zones (wc_zones; see
    # receipts.zones). The zones for products were added there once.
    if not conn.execute("SELECT 1 FROM settings WHERE key='product_zones_added'").fetchone():
        from smart_home import receipts as _receipts
        for z in _receipts.PRODUCT_ZONES_TO_ADD:
            if not conn.execute("SELECT 1 FROM wc_zones WHERE name = ? COLLATE NOCASE", (z,)).fetchone():
                conn.execute("INSERT INTO wc_zones (name, zone_type) VALUES (?, 'indoor_room')", (z,))
        conn.execute("INSERT INTO settings (key, value) VALUES ('product_zones_added', '1')")
        conn.commit()
    # builtin: a zone that can't be renamed or deleted (Grocery; see categories.py)
    try:
        conn.execute("ALTER TABLE wc_zones ADD COLUMN builtin INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    # Categories below a zone, a tree (see categories.py). zone is the zone's
    # name; parent_id NULL is the top of the zone; builtin ones (Grocery's)
    # can't be renamed, moved or deleted.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            zone       TEXT NOT NULL,
            parent_id  INTEGER REFERENCES categories(id),
            name       TEXT NOT NULL,
            builtin    INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS categories_zone ON categories (zone, parent_id)")
    # zone: where the product goes (a /zones zone's name, 'none', or NULL = not
    # sorted yet). amazon_category: Amazon's category path for it, a JSON list
    # (read by the Chrome extension); amazon_category_tried: when the
    # extension last tried to read it and couldn't.
    # category_id: the product's category in its zone's tree (categories.py)
    for col in ("zone TEXT", "amazon_category TEXT", "amazon_category_tried TEXT",
                "category_id INTEGER REFERENCES categories(id)"):
        try:
            conn.execute(f"ALTER TABLE products ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    from smart_home import categories as _categories
    _categories.ensure_builtin(conn)
    if conn.execute("SELECT COUNT(*) FROM subcategories").fetchone()[0] == 0:
        now = _now()
        conn.executemany("INSERT INTO subcategories (category, name, created_at) VALUES ('Groceries', ?, ?)",
                         [(n, now) for n in ("Frozen pizza", "Cream cheese", "Raw chicken", "Condiments")])
        conn.commit()
    conn.execute("CREATE INDEX IF NOT EXISTS product_keys_product ON product_keys (product_id)")
    # Photos of products taken in the iOS app. The vision model matches each
    # to one of the products that have no picture yet. status is 'processing',
    # 'matched' (product_id set), 'unmatched' (the model found no match; pick
    # one by hand) or 'error'. match_source is 'model' or 'manual';
    # model_product_id is what the model picked, kept after a correction.
    # A product's picture is its most recent photo.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS product_photos (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            uploaded_at      TEXT NOT NULL,
            status           TEXT NOT NULL,
            error            TEXT,
            processed_at     TEXT,
            image_path       TEXT NOT NULL,
            media_type       TEXT NOT NULL,
            product_id       INTEGER REFERENCES products(id),
            match_source     TEXT,
            model_product_id INTEGER,
            model_seen       TEXT,
            model_notes      TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS product_photos_product ON product_photos (product_id)")
    # The receipt the photo came with: it's matched only against that
    # receipt's products. status 'waiting' = no receipt scanned yet.
    # info_json: what the model read off the package (product_photos.INFO_FIELDS),
    # editable; info_status: NULL (never read), 'reading', 'done' or 'error';
    # info_used_at: when it was last copied to the product with "Use".
    for col in ("receipt_id INTEGER REFERENCES receipts(id)", "info_json TEXT", "info_status TEXT",
                "info_error TEXT", "info_used_at TEXT"):
        try:
            conn.execute(f"ALTER TABLE product_photos ADD COLUMN {col}")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
    # A product has several photos, each of one part of the package (kind):
    # 'front' (the label; the newest is the product's picture), 'nutrition'
    # (the Nutrition Facts panel), 'net_weight' (where the size is printed) or
    # 'other'. Photos from before kinds existed are NULL, treated as 'front'.
    try:
        conn.execute("ALTER TABLE product_photos ADD COLUMN kind TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    # A product's Nutrition Facts, per serving, read from its newest nutrition
    # photo (photo_id; how that reading went is on the photo) and editable on
    # its page (edited_at). See product_photos.NUTRITION_FIELDS.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS product_nutrition (
            product_id             INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
            photo_id               INTEGER,
            updated_at             TEXT NOT NULL,
            edited_at              TEXT,
            serving_size_text      TEXT,
            serving_size_g         REAL,
            servings_per_container REAL,
            calories               REAL,
            total_fat_g            REAL,
            saturated_fat_g        REAL,
            trans_fat_g            REAL,
            cholesterol_mg         REAL,
            sodium_mg              REAL,
            total_carbohydrate_g   REAL,
            dietary_fiber_g        REAL,
            total_sugars_g         REAL,
            added_sugars_g         REAL,
            protein_g              REAL,
            vitamin_d_mcg          REAL,
            calcium_mg             REAL,
            iron_mg                REAL,
            potassium_mg           REAL,
            notes                  TEXT
        )
    """)
    # together: 1 for a photo from a set taken in the app for its product
    # (as many as wanted, of any part of the package). Those aren't read one
    # at a time: all of the product's photos are read in one model call.
    try:
        conn.execute("ALTER TABLE product_photos ADD COLUMN together INTEGER")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    # What was read from all of a product's photos together (see
    # product_photos.read_label): status 'reading', 'done' or 'error'; the
    # facts read that have no column elsewhere (ingredients, expiration
    # date); and the facts not found on any photo (missing_json, keys of
    # product_photos.FACTS).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS product_labels (
            product_id       INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
            status           TEXT NOT NULL,
            error            TEXT,
            started_at       TEXT,
            read_at          TEXT,
            photo_ids        TEXT,
            info_json        TEXT,
            missing_json     TEXT,
            notes            TEXT,
            ingredients      TEXT,
            expiration_text  TEXT,
            expiration_date  TEXT
        )
    """)
    _migrate_known_items_to_products(conn)
    from smart_home import batteries as _batteries
    _batteries.ensure_schema(conn)
    conn.commit()
    return conn


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _migrate_known_items_to_products(conn: sqlite3.Connection) -> None:
    """One-time: every name_key in receipt_known_items (and every receipt-item
    without a product) gets a product, keeping its friendly name and default
    quantity. receipt_known_items is dropped afterwards."""
    # Only while the old table is still there: some lines are meant to have no
    # product (an Amazon order's shipping, discount and refund lines)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipt_known_items'").fetchone():
        return
    known = {r[0]: r[1:] for r in conn.execute("SELECT name_key, name, quantity, unit FROM receipt_known_items")}
    now = _now()
    for key, (name, qty, unit) in known.items():
        if conn.execute("SELECT 1 FROM product_keys WHERE name_key=?", (key,)).fetchone():
            continue
        latest = conn.execute("SELECT description FROM receipt_items WHERE name_key=? ORDER BY id DESC LIMIT 1",
                              (key,)).fetchone()
        name = name or (latest[0] if latest else None)
        if not name:
            continue
        pid = conn.execute("INSERT INTO products (name, quantity, unit, created_at, updated_at) VALUES (?,?,?,?,?)",
                           (name, qty, unit, now, now)).lastrowid
        conn.execute("INSERT INTO product_keys (name_key, product_id) VALUES (?,?)", (key, pid))
    # Most recent line first, so a new product takes the latest reading's name
    for iid, key, desc in conn.execute(
            "SELECT id, name_key, description FROM receipt_items WHERE product_id IS NULL ORDER BY id DESC").fetchall():
        pid = match_product(conn, key, desc)
        conn.execute("UPDATE receipt_items SET product_id=?, description=(SELECT name FROM products WHERE id=?) "
                     "WHERE id=?", (pid, pid, iid))
    conn.execute("DROP TABLE IF EXISTS receipt_known_items")


def match_product(conn: sqlite3.Connection, name_key: str | None, description: str) -> int:
    """The product a receipt-item describes: the one its printed line
    (name_key) is linked to, else a product with exactly the same name (so
    "Bananas" from two stores is one product), else a new product named
    `description`. A keyed line is linked to the result for next time."""
    pid = None
    if name_key:
        row = conn.execute("SELECT product_id FROM product_keys WHERE name_key=?", (name_key,)).fetchone()
        pid = row[0] if row else None
    if pid is None:
        row = conn.execute("SELECT id FROM products WHERE name = ? COLLATE NOCASE ORDER BY id LIMIT 1",
                           (description.strip(),)).fetchone()
        pid = row[0] if row else None
    if pid is None:
        now = _now()
        pid = conn.execute("INSERT INTO products (name, created_at, updated_at) VALUES (?,?,?)",
                           (description.strip(), now, now)).lastrowid
    if name_key:
        conn.execute("INSERT OR REPLACE INTO product_keys (name_key, product_id) VALUES (?,?)", (name_key, pid))
    return pid


def detect_variable_label(conn: sqlite3.Connection) -> int:
    """Mark undecided products (label_type NULL) as variable-label when their
    receipt lines print different weights (1.35 lb, 1.39 lb...): a fixed
    package weighs the same every time. Returns how many were marked."""
    cur = conn.execute("""
        UPDATE products SET label_type='variable' WHERE label_type IS NULL AND id IN (
            SELECT i.product_id FROM receipt_items i JOIN receipts r ON r.id = i.receipt_id
            WHERE r.kind = 'receipt' AND i.unit IN ('oz', 'lb') AND i.quantity > 0
            GROUP BY i.product_id
            HAVING COUNT(DISTINCT ROUND(i.quantity * CASE i.unit WHEN 'lb' THEN 16 ELSE 1 END, 1)) >= 2)""")
    return cur.rowcount   # committed by the caller


def prune_products(conn: sqlite3.Connection) -> None:
    """Delete products nothing points to any more (no receipt-item and no
    printed line), e.g. after a receipt-item was moved to another product."""
    conn.execute("DELETE FROM products WHERE id NOT IN (SELECT product_id FROM receipt_items WHERE product_id IS NOT NULL) "
                 "AND id NOT IN (SELECT product_id FROM product_keys) "
                 "AND id NOT IN (SELECT product_id FROM product_photos WHERE product_id IS NOT NULL)")
    conn.execute("DELETE FROM product_nutrition WHERE product_id NOT IN (SELECT id FROM products)")
    conn.execute("DELETE FROM product_labels WHERE product_id NOT IN (SELECT id FROM products)")


def upsert_ble_rssi(conn: sqlite3.Connection, label: str, address: str | None, rssi: int) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT OR REPLACE INTO ble_rssi (label, address, rssi, ts) VALUES (?,?,?,?)",
        (label, address, rssi, ts),
    )
    conn.commit()


def insert_reading(conn: sqlite3.Connection, reading, ts: str | None = None) -> None:
    if ts is None:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT OR IGNORE INTO readings (ts, address, label, temp_f, humidity, rssi, battery, raw_reading) VALUES (?,?,?,?,?,?,?,?)",
        (ts, reading.address, reading.label, reading.temp_f, reading.humidity, reading.rssi, reading.battery, reading.raw_reading),
    )
    conn.commit()


def insert_no_reading(conn: sqlite3.Connection, label: str, address: str | None = None) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT OR IGNORE INTO readings (ts, address, label, temp_f, humidity) VALUES (?,?,?,NULL,NULL)",
        (ts, address, label),
    )
    conn.commit()


def insert_plug_reading(conn: sqlite3.Connection, label: str, address: str | None,
                        watts: float | None, volts: float | None, amps: float | None,
                        energy_wh: float | None, power_factor: int | None, is_on: bool | None,
                        today_kwh: float | None = None, yesterday_kwh: float | None = None,
                        watts_calc: float | None = None) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT OR IGNORE INTO plug_readings "
        "(ts, address, label, watts, watts_calc, volts, amps, energy_wh, power_factor, is_on, today_kwh, yesterday_kwh) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, address, label, watts, watts_calc, volts, amps, energy_wh, power_factor,
         int(is_on) if is_on is not None else None, today_kwh, yesterday_kwh),
    )
    conn.commit()


def insert_pool_reading(conn: sqlite3.Connection, reading, zone: str | None = None) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT OR IGNORE INTO pool_readings "
        "(ts, address, label, zone, temp_c, ph, ec, tds, orp, chlorine, battery, rssi) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, reading.address, reading.label, zone, reading.temp_c, reading.ph,
         reading.ec, reading.tds, reading.orp, reading.chlorine, reading.battery, reading.rssi),
    )
    conn.commit()


def bulk_insert(conn: sqlite3.Connection, rows: list[tuple]) -> int:
    """Insert (ts, label, temp_f, humidity) tuples. Returns number of rows inserted."""
    before = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
    conn.executemany(
        "INSERT OR IGNORE INTO readings (ts, label, temp_f, humidity) VALUES (?,?,?,?)",
        rows,
    )
    conn.commit()
    after = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
    return after - before


# "outside-shade" is not a physical sensor: it's the lowest reading among the
# probes labeled outside-shade-* (east and west), so the sun on one of them
# doesn't spike the outside temperature.
OUTSIDE_SHADE_LABEL = "outside-shade"
SHADE_PROBE_PREFIX = "outside-shade-"


def shade_probe_labels(label_map: dict) -> list[str]:
    return sorted({l for l in label_map.values() if (l or "").startswith(SHADE_PROBE_PREFIX)})


def write_outside_shade(conn: sqlite3.Connection, ts: str, probe_labels: list[str]):
    """(Re)write the derived outside-shade row for minute `ts` from the probe
    rows stored for it: the coolest probe, but only when every probe has a
    reading. If one is missing the "lowest" would just be whichever is left
    (often the sunlit one), so the row is NULL and the chart shows a gap.
    Called again when a relay delivers a probe reading late, so the row
    follows the data. Returns (temp_f, humidity) or None."""
    if not probe_labels:
        return None
    marks = ",".join("?" * len(probe_labels))
    rows = conn.execute(
        f"SELECT label, temp_f, humidity FROM readings "
        f"WHERE ts = ? AND label IN ({marks}) AND temp_f IS NOT NULL",
        (ts, *probe_labels),
    ).fetchall()
    shade = None
    if len({r[0] for r in rows}) == len(probe_labels):
        coolest = min(rows, key=lambda r: r[1])
        shade = (coolest[1], coolest[2])
    conn.execute(
        "INSERT INTO readings (ts, address, label, temp_f, humidity) VALUES (?, 'derived', ?, ?, ?) "
        "ON CONFLICT(ts, label) DO UPDATE SET temp_f = excluded.temp_f, humidity = excluded.humidity",
        (ts, OUTSIDE_SHADE_LABEL, shade[0] if shade else None, shade[1] if shade else None),
    )
    return shade
