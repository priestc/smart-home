from __future__ import annotations
import asyncio
import csv
import datetime
import io
import json
import shutil
import zipfile
import os
from pathlib import Path
import click
from bleak import BleakScanner, BleakClient
from smart_home.scanner import scan, is_pvvx_lywsd03mmc, is_ble_yc01
from smart_home import labels as _labels
from smart_home import ble_types as _ble_types
from smart_home import alert_config as _alert_config
from smart_home import pvvx as _pvvx
from smart_home import presence as _presence
from smart_home import push as _push
from smart_home import camera as _camera
from smart_home import garage as _garage
from smart_home import smart_plug as _smart_plug
from smart_home import pool as _pool
from smart_home import relay as _relay_mod
from smart_home import gas as _gas
from smart_home import reboot as _reboot
from smart_home.battery import dump_gatt
from smart_home.db import open_db, insert_reading, bulk_insert, insert_no_reading, insert_plug_reading, insert_pool_reading
from smart_home.db import OUTSIDE_SHADE_LABEL, SHADE_PROBE_PREFIX as _SHADE_PROBE_PREFIX, shade_probe_labels, write_outside_shade

DEFAULT_DB = os.path.expanduser("~/.local/share/smart-home/readings.db")



@click.group()
def main():
    """Monitor Govee H5074 temperature/humidity sensors via BLE."""


@main.command("label")
@click.option("--timeout", "-t", type=float, default=30.0,
              help="Seconds to scan for sensors (default: 30).")
def label_sensors(timeout):
    """Scan for sensors, then prompt for a label for each unlabeled one."""
    label_map = _labels.load()
    found: dict[str, str] = {}  # address -> govee name

    def on_reading(reading):
        if reading.address not in label_map and reading.address not in found:
            found[reading.address] = reading.name

    click.echo(f"Scanning for sensors ({int(timeout)}s)...")
    try:
        asyncio.run(scan(on_reading, duration=timeout))
    except KeyboardInterrupt:
        pass

    if not found:
        click.echo("No new (unlabeled) sensors found.")
        return

    click.echo(f"\nFound {len(found)} new sensor(s). Enter a label for each:\n")
    changed = False
    for addr, name in found.items():
        label = click.prompt(f"  {name} ({addr})").strip()
        if label:
            label_map[addr] = label
            changed = True

    if changed:
        _labels.save(label_map)
        click.echo("\nLabels saved.")


def _remove_ble_sensor(name, purge, db):
    label_map = _labels.load()
    name_lower = name.lower()
    match_addr = next(
        (addr for addr, lbl in label_map.items()
         if addr.lower() == name_lower or lbl.lower() == name_lower),
        None,
    )
    if match_addr is None:
        return False
    lbl = label_map.pop(match_addr)
    _labels.save(label_map)
    click.echo(f"Removed BLE sensor '{lbl}' ({match_addr}).")
    if purge:
        conn = open_db(db)
        deleted = conn.execute(
            "DELETE FROM readings WHERE address = ? OR label = ?",
            (match_addr, lbl),
        ).rowcount
        conn.commit()
        conn.close()
        click.echo(f"Purged {deleted} readings from database.")
    return True


DEVICE_CATEGORIES = {
    "1": "BLE Sensor (temperature/humidity)",
    "2": "Thermostat",
    "3": "Smart Plug",
}

DEVICE_TYPES = {
    "1": ("Govee H5074",         ("Govee_H5074", "GVH5074")),
    "2": ("Xiaomi LYWSD03MMC",   ("LYWSD03MMC", "ATC_")),
}

THERMOSTAT_TYPES = {
    "1": "Ecobee",
    "2": "Home Assistant (via local API)",
}

SMART_PLUG_TYPES = {
    "1": "SONOFF S31",
}


def _add_smart_plug():
    click.echo("What type of smart plug do you want to add?\n")
    for key, name in SMART_PLUG_TYPES.items():
        click.echo(f"  {key}. {name}")
    choice = click.prompt("\nEnter choice", type=click.Choice(list(SMART_PLUG_TYPES)))
    plug_type = SMART_PLUG_TYPES[choice]

    click.echo("\nScanning local network for Tasmota devices...")
    found = _smart_plug.discover()

    if not found:
        click.echo("No Tasmota devices found automatically.")
        ip = click.prompt("Enter the IP address of the plug manually").strip()
    elif len(found) == 1:
        d = found[0]
        found_label = d["friendly_name"] or d["topic"] or d["ip"]
        click.echo(f"Found: {found_label} ({d['ip']})")
        if not click.confirm("Is this the plug you want to add?", default=True):
            ip = click.prompt("Enter the IP address manually").strip()
        else:
            ip = d["ip"]
    else:
        click.echo(f"\nFound {len(found)} Tasmota device(s):\n")
        for i, d in enumerate(found, 1):
            found_label = d["friendly_name"] or d["topic"] or d["ip"]
            click.echo(f"  {i}. {found_label} ({d['ip']})")
        idx = click.prompt("\nWhich one is the plug you want to add?",
                           type=click.IntRange(1, len(found))) - 1
        ip = found[idx]["ip"]

    name = click.prompt("\nWhat do you want to name this plug?").strip()
    device = click.prompt("What device is plugged into it (what you want to record the power draw of)?").strip()

    plugs = _smart_plug.load_config()
    plugs.append({
        "type": plug_type,
        "name": name,
        "device": device,
        "ip": ip,
    })
    _smart_plug.save_config(plugs)

    click.echo(f"\nSaved. Plug '{name}' monitoring '{device}' ({plug_type} at {ip}) has been registered.")
    click.echo("Run 'smart-home monitor' to start polling this plug.")


def _add_thermostat():
    click.echo("What type of thermostat do you want to add?\n")
    for key, name in THERMOSTAT_TYPES.items():
        click.echo(f"  {key}. {name}")
    choice = click.prompt("\nEnter choice", type=click.Choice(list(THERMOSTAT_TYPES)))

    if choice == "1":
        _add_thermostat_ecobee()
    elif choice == "2":
        _add_thermostat_homeassistant()


def _add_thermostat_ecobee():
    from smart_home import ecobee as _ecobee

    click.echo("\nYou need an Ecobee developer API key.")
    click.echo("Create one at ecobee.com: My Apps → Add Application → select 'ecobeePin'.\n")
    api_key = click.prompt("Ecobee API key").strip()

    click.echo("\nRequesting PIN from Ecobee...")
    try:
        pin_data = _ecobee.request_pin(api_key)
    except Exception as e:
        click.echo(f"Failed: {e}")
        return

    pin = pin_data["ecobeePin"]
    code = pin_data["code"]
    expires_min = pin_data.get("expires_in", 900) // 60
    click.echo(f"\n  PIN: {pin}\n")
    click.echo("Go to ecobee.com → My Account → My Apps → Add Application")
    click.echo(f"and enter the PIN above. You have {expires_min} minutes.\n")
    click.prompt("Press Enter when done", default="", prompt_suffix="", show_default=False)

    click.echo("Authorizing...")
    try:
        token_data = _ecobee.authorize(api_key, code)
    except Exception as e:
        click.echo(f"Authorization failed: {e}")
        return

    cfg = {
        "api_key": api_key,
        "access_token": token_data["access_token"],
        "refresh_token": token_data["refresh_token"],
        "label": "",
    }

    click.echo("Connected! Fetching thermostat info...")
    try:
        thermostats = _ecobee.get_thermostats(cfg)
    except Exception as e:
        click.echo(f"Failed to fetch thermostat data: {e}")
        return

    if not thermostats:
        click.echo("No thermostats found on this account.")
        return

    if len(thermostats) == 1:
        t = thermostats[0]
        click.echo(f'Found: "{t["name"]}" (serial: {t["identifier"]})')
    else:
        click.echo(f"\nFound {len(thermostats)} thermostat(s):\n")
        for i, t in enumerate(thermostats, 1):
            click.echo(f"  {i}. {t['name']} ({t['identifier']})")
        idx = click.prompt("Which one?", type=click.IntRange(1, len(thermostats))) - 1
        t = thermostats[idx]

    room = click.prompt("\nWhat room is this thermostat in?").strip().lower().replace(" ", "-")
    label = f"indoor-{room}"
    click.echo(f"Label: {label}")

    cfg["label"] = label
    cfg["identifier"] = t["identifier"]
    _ecobee.save_config(cfg)
    click.echo("\nSaved. Run 'smart-home monitor' to start polling this thermostat.")


def _add_thermostat_homeassistant():
    from smart_home import homeassistant as _ha

    click.echo("\nYou'll need a long-lived access token from Home Assistant.")
    click.echo("Go to your HA profile page → Long-Lived Access Tokens → Create Token.\n")
    url = click.prompt("Home Assistant URL (e.g. http://homeassistant.local:8123)").strip().rstrip("/")
    token = click.prompt("Long-lived access token").strip()

    cfg = {"url": url, "token": token, "entity_id": "", "label": ""}

    click.echo("\nConnecting...")
    try:
        _ha.test_connection(cfg)
    except Exception as e:
        click.echo(f"Connection failed: {e}")
        return

    click.echo("Connected! Fetching climate entities...")
    try:
        entities = _ha.get_climate_entities(cfg)
    except Exception as e:
        click.echo(f"Failed to fetch entities: {e}")
        return

    if not entities:
        click.echo("No climate entities with temperature data found in Home Assistant.")
        return

    click.echo(f"\nFound {len(entities)} thermostat(s):\n")
    for i, e in enumerate(entities, 1):
        temp = e["current_temperature"]
        hum = f"  humidity={e['current_humidity']}%" if e["current_humidity"] is not None else ""
        click.echo(f"  {i}. {e['name']} ({e['entity_id']})  temp={temp}°F{hum}")

    if len(entities) == 1:
        entity = entities[0]
    else:
        idx = click.prompt("\nWhich one?", type=click.IntRange(1, len(entities))) - 1
        entity = entities[idx]

    room = click.prompt("\nWhat room is this thermostat in?").strip().lower().replace(" ", "-")
    label = f"indoor-{room}"
    click.echo(f"Label: {label}")

    cfg["entity_id"] = entity["entity_id"]
    cfg["label"] = label
    _ha.save_config(cfg)
    click.echo("\nSaved. Run 'smart-home monitor' to start polling this thermostat.")


@main.command("install-services")
def install_services():
    """Copy systemd service files to /etc/systemd/system/ and reload the daemon.

    Run with sudo:  sudo env PATH="$PATH" smart-home install-services
    """
    pkg_dir = Path(__file__).parent
    services = ["smart-home.service", "smart-home-api.service"]
    dest_dir = Path("/etc/systemd/system")
    for name in services:
        src = pkg_dir / name
        dst = dest_dir / name
        shutil.copy(src, dst)
        click.echo(f"Installed {dst}")
    os.system("systemctl daemon-reload")
    click.echo("\nDone. To enable and start:")
    click.echo("  sudo systemctl enable --now smart-home.service")
    click.echo("  sudo systemctl enable --now smart-home-api.service")
    click.echo("\nThe vehicle watcher runs as a systemd *user* service (like")
    click.echo("rtsp-window), so it needs no root. Install it with:")
    click.echo("  smart-home install-vehicles-service")


@main.command("install-vehicles-service")
def install_vehicles_service():
    """Install and start the vehicle watcher as a systemd *user* service.

    No root needed (like rtsp-window). Copies the unit to
    ~/.config/systemd/user/, reloads, and enables it. For it to keep running
    while logged out: sudo loginctl enable-linger $USER
    """
    src = Path(__file__).parent / "smart-home-vehicles.service"
    dest_dir = Path.home() / ".config" / "systemd" / "user"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst = dest_dir / "smart-home-vehicles.service"
    shutil.copy(src, dst)
    click.echo(f"Installed {dst}")
    os.system("systemctl --user daemon-reload")
    if os.system("systemctl --user enable --now smart-home-vehicles.service") == 0:
        click.echo("Enabled and started smart-home-vehicles.service (user).")
        click.echo("Logs: journalctl --user -u smart-home-vehicles -f")
    else:
        click.echo("Could not enable it; check: systemctl --user status smart-home-vehicles")


@main.command("list-devices")
def list_devices():
    """Show all registered devices of all types."""
    from smart_home import ecobee as _ecobee
    from smart_home import homeassistant as _ha

    any_found = False

    label_map = _labels.load()
    if label_map:
        any_found = True
        suppressed_offline = _alert_config.get_suppressed_offline()
        click.echo("\n  BLE Sensors:")
        click.echo("  " + "-" * 50)
        for addr, lbl in sorted(label_map.items(), key=lambda x: x[1]):
            note = "  [offline alerts off]" if lbl in suppressed_offline else ""
            click.echo(f"  {lbl:<24} {addr}{note}")

    ecobee_cfg = _ecobee.load_config()
    ha_cfg = _ha.load_config()
    if ecobee_cfg or ha_cfg:
        any_found = True
        click.echo("\n  Thermostats:")
        click.echo("  " + "-" * 50)
        if ecobee_cfg:
            lbl = ecobee_cfg.get("label", "(no label)")
            ident = ecobee_cfg.get("identifier", "")
            click.echo(f"  {lbl:<24} Ecobee ({ident})")
        if ha_cfg:
            lbl = ha_cfg.get("label", "(no label)")
            entity = ha_cfg.get("entity_id", "")
            click.echo(f"  {lbl:<24} Home Assistant ({entity})")

    plugs = _smart_plug.load_config()
    if plugs:
        any_found = True
        click.echo("\n  Smart Plugs:")
        click.echo("  " + "-" * 50)
        for p in plugs:
            click.echo(f"  {p.get('name', ''):<24} {p.get('type', '')} → {p.get('device', '')} ({p.get('ip', '')})")

    iphone_presence = _presence.load_iphone_devices()
    if iphone_presence:
        any_found = True
        state = _presence.load_state()
        now = datetime.datetime.now()
        TIMEOUT = datetime.timedelta(minutes=15)

        def _since(ts_str):
            if not ts_str:
                return "never"
            try:
                dt = datetime.datetime.fromisoformat(ts_str)
                secs = int((now - dt).total_seconds())
                if secs < 60:    return f"{secs}s ago"
                if secs < 3600:  return f"{secs // 60}m ago"
                if secs < 86400: return f"{secs // 3600}h {(secs % 3600) // 60}m ago"
                return f"{secs // 86400}d ago"
            except ValueError:
                return ts_str

        click.echo("\n  iPhone Presence Devices:")
        click.echo("  " + "-" * 50)
        for name, info in sorted(iphone_presence.items()):
            s = state.get(name, {})
            status = s.get("status", "unknown")
            last_seen = _since(s.get("last_seen"))
            bt = info.get("bluetooth_name", "—")
            ip = info.get("local_ip", "—")
            click.echo(f"  {name:<28} {status:<10} {last_seen}  (bt={bt}, ip={ip})")

    water_chemistry_devices = _pool.load_config()
    if water_chemistry_devices:
        any_found = True
        click.echo("\n  BLE-YC01 devices:")
        click.echo("  " + "-" * 50)
        for p in water_chemistry_devices:
            click.echo(f"  {p.get('label', ''):<24} BLE_YC01 ({p.get('address', '')})")

    if not any_found:
        click.echo("No devices registered. Run 'smart-home add-device' to add one.")


@main.command("recent-readings")
@click.argument("label")
@click.option("--limit", "-n", default=20, show_default=True, help="Number of readings to show.")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
def recent_readings(label, limit, db):
    """Show the most recent readings for a sensor label.

    Example: smart-home recent-readings inside
    """
    conn = open_db(db)
    rows = conn.execute(
        "SELECT ts, temp_f, humidity FROM readings WHERE label = ? ORDER BY ts DESC LIMIT ?",
        (label, limit),
    ).fetchall()
    if not rows:
        click.echo(f"No readings found for label '{label}'.")
        return
    rows = list(reversed(rows))  # show oldest first, most recent at bottom
    now = datetime.datetime.now()

    def ago(ts_str):
        try:
            dt = datetime.datetime.fromisoformat(ts_str)
        except ValueError:
            return ""
        secs = int((now - dt).total_seconds())
        if secs < 60:
            return f"{secs}s ago"
        if secs < 3600:
            return f"{secs // 60}m ago"
        if secs < 86400:
            return f"{secs // 3600}h {(secs % 3600) // 60}m ago"
        return f"{secs // 86400}d ago"

    click.echo(f"\n  Recent readings for: {label}\n")
    click.echo(f"  {'timestamp':<22} {'temp (°F)':<12} {'humidity':<12} {'when'}")
    click.echo("  " + "-" * 56)
    for ts, temp_f, humidity in rows:
        click.echo(f"  {ts:<22} {temp_f:<12.1f} {humidity:<12.1f} {ago(ts)}")


@main.command("watch-vehicles")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--once", is_flag=True, help="Run one detection pass over each zone and exit (for testing).")
def watch_vehicles(db, once):
    """Watch camera zones for a vehicle leaving and returning.

    Each poll crops a region around the zone and asks the local vision model
    (through the service delegator's 'vehicle-detector' task) whether a vehicle
    is parked there, logging 'left'/'returned' to vehicle_events. Runs as the
    smart-home-vehicles.service.
    """
    from smart_home import vehicles as _vehicles
    _vehicles.watch(db, once=once, log=click.echo)


@main.command("driveway-alert-replay")
@click.argument("clip", type=click.Path(exists=True, dir_okay=False))
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--reverse", is_flag=True, help="Play backwards (a departure becomes an arrival).")
@click.option("--start", default=None, help="Clip's first wall-clock time, 'YYYY-MM-DD HH:MM:SS'.")
@click.option("--save", is_flag=True, help="Save each episode to driveway_alerts.")
@click.option("--notify", is_flag=True, help="Save and send the real push for alert-worthy episodes.")
def driveway_alert_replay(clip, db, reverse, start, save, notify):
    """Run a recorded clip through the driveway alerter (for testing).

    Without --save/--notify it only prints what it detects and what the
    vision model says. The own-vehicle check is skipped in replays.
    """
    from smart_home import driveway_alert as _driveway
    ids = _driveway.replay(clip, db_path=db if (save or notify) else None,
                           reverse=reverse, start=start, notify=notify, log=click.echo)
    if ids:
        click.echo(f"Saved driveway_alerts rows: {ids}")


@main.command("driveway-alerts")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--limit", "-n", default=20, show_default=True, help="Number to show.")
def driveway_alerts(db, limit):
    """Show recent driveway alert episodes and what was decided."""
    conn = open_db(db)
    rows = conn.execute(
        "SELECT id, ts, direction, status, color, make_model, vehicle_type, notified, detail "
        "FROM driveway_alerts ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    if not rows:
        click.echo("No driveway alerts yet.")
        return
    for r in reversed(rows):
        what = " ".join(x for x in (r["color"], r["make_model"], r["vehicle_type"]) if x)
        click.echo(f"  #{r['id']:<4} {r['ts']}  {r['direction']:<8} {r['status']:<11} "
                   f"{'pushed ' if r['notified'] else ''}{what}"
                   + (f"  [{r['detail']}]" if r["detail"] else ""))


@main.command("vehicle-events")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--limit", "-n", default=20, show_default=True, help="Number of events to show.")
def vehicle_events(db, limit):
    """Show recent vehicle leave/return events."""
    conn = open_db(db)
    rows = conn.execute(
        "SELECT ts, camera, zone, vehicle, event, vehicle_type FROM vehicle_events "
        "ORDER BY ts DESC LIMIT ?", (limit,),
    ).fetchall()
    if not rows:
        click.echo("No vehicle events yet.")
        return
    click.echo(f"\n  {'timestamp':<22} {'vehicle':<10} {'event':<9} {'camera/zone':<18} {'type'}")
    click.echo("  " + "-" * 72)
    for ts, camera, zone, vehicle, event, vtype in reversed(rows):
        click.echo(f"  {ts:<22} {(vehicle or '-'):<10} {event:<9} {f'{camera}/{zone}':<18} {vtype or ''}")


@main.command("sensor-history")
@click.option("--label", "-l", default=None, help="Filter by sensor label.")
@click.option("--limit", "-n", default=20, show_default=True, help="Number of rows to show.")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
def sensor_history(label, limit, db):
    """Show recent sensor readings from the database."""
    conn = open_db(db)
    params = [limit]
    where = ""
    if label:
        where = "WHERE label = ? "
        params.insert(0, label)
    rows = conn.execute(
        f"SELECT ts, label, temp_f, humidity FROM readings {where}ORDER BY ts DESC LIMIT ?",
        params,
    ).fetchall()
    if not rows:
        click.echo("No readings found.")
        return
    click.echo(f"  {'timestamp':<22} {'label':<20} {'temp (°F)':<12} {'humidity'}")
    click.echo("  " + "-" * 62)
    for ts, lbl, temp_f, humidity in rows:
        temp_str = f"{temp_f:.1f}" if temp_f is not None else "—"
        hum_str  = f"{humidity:.1f}%" if humidity is not None else "—"
        click.echo(f"  {ts:<22} {(lbl or ''):<20} {temp_str:<12} {hum_str}")


@main.command("add-device")
@click.option("--timeout", "-t", type=float, default=15.0,
              help="Seconds to scan for BLE devices (default: 15).")
def add_device(timeout):
    """Register a new device of any type."""
    click.echo("What type of device do you want to add?\n")
    for key, name in DEVICE_CATEGORIES.items():
        click.echo(f"  {key}. {name}")
    choice = click.prompt("\nEnter choice", type=click.Choice(list(DEVICE_CATEGORIES)))

    if choice == "1":
        _add_ble_sensor(timeout)
    elif choice == "2":
        _add_thermostat()
    elif choice == "3":
        _add_smart_plug()


def _add_ble_sensor(timeout):
    click.echo("\nWhat type of BLE sensor do you want to add?\n")
    for key, (name, _) in DEVICE_TYPES.items():
        click.echo(f"  {key}. {name}")
    choice = click.prompt("\nEnter choice", type=click.Choice(list(DEVICE_TYPES)))
    type_label, name_prefixes = DEVICE_TYPES[choice]

    label_map = _labels.load()
    found: dict[str, str] = {}  # address -> device name

    def callback(device, adv):
        name = device.name or adv.local_name or ""
        if any(name.startswith(p) for p in name_prefixes):
            if device.address not in label_map and device.address not in found:
                found[device.address] = name

    async def _run():
        async with BleakScanner(detection_callback=callback):
            await asyncio.sleep(timeout)

    click.echo(f"\nScanning for {type_label} sensors ({int(timeout)}s)...")
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass

    if not found:
        click.echo(f"No new {type_label} devices found.")
        return

    click.echo(f"\nFound {len(found)} new sensor(s). Enter a label for each:\n")
    changed = False
    for addr, name in found.items():
        lbl = click.prompt(f"  {name} ({addr})").strip()
        if lbl:
            label_map[addr] = lbl
            changed = True

    if changed:
        _labels.save(label_map)
        click.echo("\nLabels saved.")


RELAY_TYPES = {
    "1": "ESP32",
}


@main.command("relay-log")
@click.option("--db", default=DEFAULT_DB, show_default=True)
def relay_log(db):
    """Stream incoming relay payloads in real time (Ctrl+C to stop)."""
    import time
    import json as _json
    import sqlite3
    conn = open_db(db)
    conn.row_factory = sqlite3.Row

    # Per-relay last-seen timestamp for delta calculation.
    last_ts_per_relay: dict[str, datetime.datetime] = {}

    def _format_row(row) -> str:
        ts_utc = datetime.datetime.strptime(row["ts"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=datetime.timezone.utc
        )
        ts_local = ts_utc.astimezone().strftime("%H:%M:%S")

        delta_str = ""
        relay_id = row["relay_id"]
        if relay_id in last_ts_per_relay:
            secs = int((ts_utc - last_ts_per_relay[relay_id]).total_seconds())
            delta_str = click.style(f"+{secs}s", fg="bright_black")
        last_ts_per_relay[relay_id] = ts_utc

        parts = [
            click.style(f"[{ts_local}]", fg="blue"),
            click.style(f"{relay_id:<14}", fg="green", bold=True),
        ]
        if delta_str:
            parts.append(delta_str)

        # Startup entry (n_adverts == -2)
        if row["n_adverts"] == -2:
            info = _json.loads(row["labeled_json"] or "{}")
            rev = info.get("_rev")
            rev_str = f" r{rev}" if rev is not None else ""
            parts.append(click.style(f"ONLINE{rev_str}", fg="green", bold=True))
            return "  ".join(parts)

        # Crash entry (n_adverts == -1)
        if row["n_adverts"] == -1:
            crash_info = _json.loads(row["labeled_json"] or "{}")
            reason = crash_info.get("_crash", "?")
            op = crash_info.get("_op")
            uptime = crash_info.get("_uptime")
            msg = f"CRASH: {reason}"
            if op:
                msg += f" (in: {op})"
            if uptime is not None:
                msg += f" [up {uptime}s]"
            parts.append(click.style(msg, fg="red", bold=True))
            return "  ".join(parts)

        is_pool = row["rev"] is None and row["n_adverts"] == 0
        rev_str = f"r{row['rev']}" if row["rev"] is not None else "r?"

        if is_pool:
            if row["n_inserted"] == 0:
                parts.append(click.style("BLE-YC01 offline", fg="yellow"))
                return "  ".join(parts)
            if row["labeled_json"]:
                ldata = _json.loads(row["labeled_json"])
                for lbl, rssi in sorted((k, v) for k, v in ldata.items() if not k.startswith("_")):
                    parts.append(click.style(f"{lbl} {rssi}dBm", fg="magenta"))
            parts.append(click.style("BLE-YC01", fg="cyan"))
            return "  ".join(parts)

        parts.append(click.style(rev_str, fg="cyan"))
        parts.append(f"{row['n_adverts']:>3} devices")
        if row["batch_ts"]:
            try:
                b_utc = datetime.datetime.strptime(row["batch_ts"], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=datetime.timezone.utc
                )
                batch_t = b_utc.astimezone().strftime("%H:%M:%S")
                lag_s = int((ts_utc - b_utc).total_seconds())
                lag_color = "green" if abs(lag_s) < 5 else "yellow" if abs(lag_s) < 15 else "red"
                lag_str = click.style(f"({lag_s:+d}s)", fg=lag_color)
            except (ValueError, TypeError):
                batch_t = row["batch_ts"][11:19]
                lag_str = ""
            parts.append(f"batch={batch_t} {lag_str}")
        labeled = _json.loads(row["labeled_json"]) if row["labeled_json"] else {}
        for label, rssi in sorted((k, v) for k, v in labeled.items() if not k.startswith("_")):
            parts.append(click.style(f"{label} {rssi}dBm", fg="magenta"))
        if labeled.get("_pool_skip"):
            skip_status = labeled.get("_pool_status", "")
            if skip_status.startswith("shutoff-skip"):
                parts.append(click.style(f"BLE-YC01: {skip_status}", fg="yellow"))
            else:
                parts.append(click.style("BLE-YC01: skip", fg="white", dim=True))
        elif labeled.get("_pool_seen"):
            status = labeled.get("_pool_status") or "unknown"
            parts.append(click.style(f"BLE-YC01: no reading [{status}]", fg="blue"))
        elif labeled.get("_pool_offline"):
            status = labeled.get("_pool_status", "")
            label = f"BLE-YC01: {status}" if status else "BLE-YC01 offline"
            parts.append(click.style(label, fg="yellow"))
        if labeled.get("_buffered"):
            parts.append(click.style("*buffered", fg="cyan"))
        mem = labeled.get("_mem")
        if isinstance(mem, dict):
            def _kb(key):
                v = mem.get(key)
                return f"{v / 1024:.0f}k" if isinstance(v, (int, float)) else "?"
            min_free = mem.get("min_free")
            color = ("red" if isinstance(min_free, int) and min_free < 30 * 1024
                     else "yellow" if isinstance(min_free, int) and min_free < 60 * 1024
                     else "bright_black")
            buf = f"buf {mem.get('buf_n', '?')}×={_kb('buf_bytes')}"
            if "fs_free" in mem:
                buf += f" (flash {_kb('fs_free')} free)"
            parts.append(click.style(
                f"heap {_kb('free')} free (min {_kb('min_free')}, block {_kb('max_alloc')})"
                f"  {buf}  max-post {_kb('max_payload')}", fg=color))
        if labeled.get("_buf_error"):
            parts.append(click.style(f"BUFFER ERROR: {labeled['_buf_error']}", fg="red", bold=True))

        # Show server-to-relay commands
        server_cmd = _json.loads(row["server_cmd"]) if row["server_cmd"] else {}
        yc01_cmd = server_cmd.get("ble_yc01", "")
        if yc01_cmd.startswith("stop"):
            reason = yc01_cmd.split(":", 1)[1] if ":" in yc01_cmd else "user"
            display = "auto-shutoff" if reason == "auto" else "user-shutoff"
            parts.append(click.style(f"→ YC01: STOP ({display})", fg="red", bold=True))
        elif server_cmd.get("ble_yc01") == "cancel_shutoff":
            parts.append(click.style("→ YC01: CANCEL SHUTOFF", fg="green", bold=True))
        elif server_cmd.get("ble_yc01", "").startswith("assign:"):
            lbl = server_cmd["ble_yc01"][len("assign:"):]
            parts.append(click.style(f"→ YC01: assign {lbl}", fg="cyan"))
        if server_cmd.get("pair_mode"):
            parts.append(click.style(f"→ PAIR: {server_cmd['pair_mode']}", fg="yellow", bold=True))

        return "  ".join(parts)

    # Show last 10 entries so there's immediate context on startup.
    recent = conn.execute(
        "SELECT id, ts, relay_id, batch_ts, n_adverts, n_inserted, labeled_json, rev, server_cmd "
        "FROM relay_log ORDER BY id DESC LIMIT 10",
    ).fetchall()
    recent = list(reversed(recent))
    if recent:
        click.echo(click.style("--- last 10 entries ---", dim=True))
        for row in recent:
            click.echo(_format_row(row))
        click.echo(click.style("--- live ---", dim=True))
    last_id = recent[-1]["id"] if recent else 0

    click.echo("Watching relay traffic… (Ctrl+C to stop)\n")
    try:
        while True:
            rows = conn.execute(
                "SELECT id, ts, relay_id, batch_ts, n_adverts, n_inserted, labeled_json, rev, server_cmd "
                "FROM relay_log WHERE id > ? ORDER BY id",
                (last_id,),
            ).fetchall()
            for row in rows:
                last_id = row["id"]
                click.echo(_format_row(row))
            time.sleep(1)
    except KeyboardInterrupt:
        click.echo("\033[0m", nl=False)  # reset any partial ANSI colour sequence


@main.command("solar-backfill")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--start", required=True, help="First day, YYYY-MM-DD.")
@click.option("--end", default=None, help="Last day, YYYY-MM-DD (default today).")
def solar_backfill(db, start, end):
    """Fill the time before the Enphase gateway was connected with
    Enlighten's 15-minute production. Safe to re-run."""
    from smart_home import enphase as _enphase
    cfg = _enphase.load_config()
    if not cfg:
        raise click.ClickException("Solar isn't set up; connect the gateway on /solar first")
    conn = open_db(db)
    try:
        r = _enphase.backfill(conn, cfg, start, end or datetime.date.today().isoformat())
    except _enphase.EnphaseError as e:
        raise click.ClickException(str(e))
    finally:
        conn.close()
    click.echo(f"Enlighten system {r['system_id']}: {r['n_rows']} readings, {r['kwh']} kWh, "
               f"{r['first']} to {r['last']} (gateway readings start {r['gateway_from']})")


@main.command("fetch-gas-prices")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
def fetch_gas_prices(db):
    """Fetch today's gas prices for the configured gas area now."""
    open_db(db).close()
    try:
        result = _gas.run_fetch(db)
    except Exception as e:
        raise click.ClickException(str(e))
    click.echo(f"Stored {result['n_prices']} prices from {result['n_stations']} stations "
               f"({result['n_requests']} API requests).")
    if result.get("warning"):
        click.echo(f"Warning: {result['warning']}")


@main.command("gmail-setup")
@click.option("--query", default=None, help="Gmail search for bill emails (default: label:Billz newer_than:1y).")
def gmail_setup(query):
    """Give read-only access to Gmail so emailed bills show up on /utilities."""
    from smart_home import gmail as _gmail
    cfg = _gmail.load_config() or {}
    click.echo("You need an OAuth client from a Google Cloud project (one-time):")
    click.echo("  1. console.cloud.google.com: create a project, then APIs & Services → Library → enable the Gmail API.")
    click.echo("  2. OAuth consent screen: External, add yourself as a test user, then click PUBLISH APP")
    click.echo("     (in Testing mode access expires every 7 days).")
    click.echo("  3. Credentials → Create credentials → OAuth client ID → Desktop app.\n")
    client_id = click.prompt("Client ID", default=cfg.get("client_id") or None).strip()
    client_secret = click.prompt("Client secret", default=cfg.get("client_secret") or None,
                                 hide_input=True).strip()
    click.echo("\nOpen this in a browser and allow access:\n")
    click.echo(_gmail.auth_url(client_id))
    click.echo(f"\nThe browser then goes to {_gmail.REDIRECT_URI}/?code=... and says it can't connect;")
    click.echo("that's expected. Copy that whole address from the address bar.\n")
    pasted = click.prompt("Address (or just the code)")
    try:
        refresh = _gmail.exchange_code(client_id, client_secret, _gmail.code_from_redirect(pasted))
    except _gmail.GmailError as e:
        raise click.ClickException(str(e))
    cfg.update(client_id=client_id, client_secret=client_secret, refresh_token=refresh)
    if query:
        cfg["query"] = query
    q = cfg.get("query") or _gmail.DEFAULT_QUERY
    try:
        n = len(_gmail.list_message_ids(cfg, q))
    except _gmail.GmailError as e:
        raise click.ClickException(f"Connected, but listing emails failed: {e}")
    _gmail.save_config(cfg)
    click.echo(f"\nConnected. {n} email(s) match '{q}'.")
    click.echo("The monitor reads new ones every hour; /utilities has a 'Check email now' button.")


@main.command("email-archive-sync")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
def email_archive_sync(db):
    """Bring the local copy of the Gmail mailbox (/email-archive) up to date now."""
    from smart_home import email_archive as _archive
    click.echo(f"Archiving into {_archive.archive_dir(db)}")
    try:
        r = _archive.sync(db, progress=lambda n, f: click.echo(f"  {n} saved, {f} failed"))
    except _archive.ArchiveError as e:
        raise click.ClickException(str(e))
    click.echo(f"Done: {r['n_new']} new message(s), {r['n_failed']} couldn't be saved.")


@main.command("bench-suite")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--receipts", "n_receipts", default=20, show_default=True, help="Most recent receipts to include.")
@click.option("--nutrition", "n_nutrition", default=8, show_default=True, help="Most recent Nutrition Facts photos.")
def bench_suite(db, n_receipts, n_nutrition):
    """Define (or update) the service delegator's benchmark of the vision model
    reads, from the newest receipts and Nutrition Facts photos. Then run it on
    models with: service-delegator bench run smart-home-vision MODEL..."""
    from smart_home import bench_suite as _bench
    try:
        r = _bench.upload(db, n_receipts, n_nutrition)
    except RuntimeError as e:
        raise click.ClickException(str(e))
    click.echo(f"Suite {r['suite']}: {r['cases']} cases sent, {r['active_cases']} active.")
    click.echo(f"Run it: service-delegator bench run {r['suite']} MODEL...   (results at /bench)")


@main.command("firmware-dir")
def firmware_dir():
    """Print the path to the relay firmware directory (useful for scripting)."""
    from smart_home.relay import FIRMWARE_DIR
    click.echo(str(FIRMWARE_DIR))


@main.command("add-relay")
def add_relay():
    """Provision a new BLE relay device. Plug it into USB first."""
    from smart_home import relay as _relay

    click.echo("What type of relay device?\n")
    for key, name in RELAY_TYPES.items():
        click.echo(f"  {key}. {name}")
    click.prompt("\nEnter choice", type=click.Choice(list(RELAY_TYPES)))

    ports = _relay.detect_serial_ports()
    if not ports:
        click.echo(
            "\nNo USB serial ports detected. Make sure the ESP32 is plugged in."
        )
        return

    if len(ports) == 1:
        port = ports[0]
        click.echo(f"\nDetected serial port: {port}")
    else:
        click.echo(f"\nFound {len(ports)} serial port(s):\n")
        for i, p in enumerate(ports, 1):
            click.echo(f"  {i}. {p}")
        idx = click.prompt(
            "\nWhich port is the ESP32?",
            type=click.IntRange(1, len(ports)),
        ) - 1
        port = ports[idx]

    relay_id = (
        click.prompt("\nName for this relay (e.g. living-room)").strip()
        .lower()
        .replace(" ", "-")
    )

    defaults = _relay.load_defaults()

    if defaults.get("wifi_ssid"):
        click.echo(f"\nUsing saved WiFi network: {defaults['wifi_ssid']}")
        wifi_ssid = defaults["wifi_ssid"]
        wifi_pass = defaults["wifi_pass"]
    else:
        wifi_ssid = click.prompt("\nWiFi SSID").strip()
        wifi_pass = click.prompt("WiFi password", hide_input=True).strip()
        if click.confirm("Save WiFi credentials for future relays?", default=True):
            defaults["wifi_ssid"] = wifi_ssid
            defaults["wifi_pass"] = wifi_pass
            _relay.save_defaults(defaults)

    if defaults.get("server_url"):
        server_url = defaults["server_url"]
        click.echo(f"Using saved server URL: {server_url}")
    else:
        server_url = click.prompt(
            "\nSmart Home server URL (e.g. http://192.168.1.100:5000)"
        ).strip()
        if not server_url.startswith(("http://", "https://")):
            server_url = "http://" + server_url
            click.echo(f"  (added http:// prefix → {server_url})")
        if click.confirm("Save server URL for future relays?", default=True):
            defaults["server_url"] = server_url
            _relay.save_defaults(defaults)

    token = _relay.generate_token()

    if not (_relay.FIRMWARE_DIR / "esp32_relay.ino.bin").exists():
        click.echo(f"\nError: {_relay.firmware_missing_message()}")
        return

    click.echo(f"\nFlashing firmware to {port} ...")
    try:
        _relay.flash_and_provision(
            port=port,
            relay_id=relay_id,
            token=token,
            wifi_ssid=wifi_ssid,
            wifi_pass=wifi_pass,
            server_url=server_url,
            print_fn=click.echo,
        )
    except FileNotFoundError as e:
        click.echo(f"\nError: {e}")
        return
    except (RuntimeError, TimeoutError) as e:
        click.echo(f"\nProvisioning failed: {e}")
        return

    relays = _relay.load_relays()
    relays.append({"id": relay_id, "token": token, "type": "esp32"})
    _relay.save_relays(relays)

    click.echo(f"\nRelay '{relay_id}' registered successfully!")
    click.echo(f"It will POST to {server_url}/api/ble-relay every ~18 seconds.")


@main.command("update-relay")
@click.argument("relay_name", required=False, default=None)
def update_relay(relay_name):
    """Flash new firmware onto an existing relay, preserving its configuration.

    Unlike add-relay, this does not reset or re-provision the device.
    The relay's WiFi credentials, token, and name stored in NVS are kept intact.

    Optionally pass RELAY_NAME to skip the interactive selection step.
    """
    from smart_home import relay as _relay

    relays = _relay.load_relays()
    seen: set = set()
    unique: list = []
    for r in relays:
        if r["id"] not in seen:
            seen.add(r["id"])
            unique.append(r)

    if not unique:
        click.echo("No relays registered. Use add-relay to provision one first.")
        return

    # relay_id starts as None; will be resolved by MAC detection or manual selection below.
    relay_id = None
    mac = None

    if relay_name is not None:
        if relay_name not in {r["id"] for r in unique}:
            click.echo(f"Error: relay '{relay_name}' not found.", err=True)
            known = sorted(r["id"] for r in unique)
            click.echo(f"Known relays: {', '.join(known)}", err=True)
            return
        relay_id = relay_name

    ports = _relay.detect_serial_ports()
    if not ports:
        click.echo("\nNo USB serial ports detected. Plug in the relay and try again.")
        return

    if len(ports) == 1:
        port = ports[0]
        click.echo(f"\nDetected serial port: {port}")
    else:
        click.echo(f"\nFound {len(ports)} serial port(s):\n")
        for i, p in enumerate(ports, 1):
            click.echo(f"  {i}. {p}")
        idx = click.prompt("Which port is the relay?", type=click.IntRange(1, len(ports)))
        port = ports[idx - 1]

    # Try to identify the relay automatically by its MAC address.
    if relay_id is None:
        click.echo("\nReading chip MAC address to identify relay...")
        mac = _relay.read_chip_mac(port)
        if mac:
            click.echo(f"  MAC: {mac}")
            matched = next((r for r in unique if r.get("mac", "").lower() == mac), None)
            if matched:
                relay_id = matched["id"]
                click.echo(f"  Identified as relay '{relay_id}'.")
            else:
                click.echo("  MAC not recognised — manual selection required.\n")
        else:
            click.echo("  Could not read MAC — manual selection required.\n")

    if relay_id is None:
        click.echo("Which relay do you want to update?\n")
        for i, r in enumerate(unique, 1):
            click.echo(f"  {i}. {r['id']}")
        choice = click.prompt("\nEnter choice", type=click.IntRange(1, len(unique)))
        relay_id = unique[choice - 1]["id"]

    new_ver, new_rev = _relay.firmware_version()
    if new_ver != "?":
        click.echo(f"\nLatest firmware: v{new_ver}  (rev{new_rev})")
        relay_config = next((r for r in unique if r["id"] == relay_id), None)
        cur_rev = relay_config.get("firmware_rev") if relay_config else None
        if cur_rev is not None:
            click.echo(f"Current firmware: rev{cur_rev}")
            if cur_rev == new_rev:
                click.echo(
                    f"\nRelay '{relay_id}' is already running the latest firmware "
                    f"(rev{cur_rev}). Nothing to do."
                )
                return
        else:
            click.echo(f"Current firmware version unknown — proceeding with flash.")

    click.echo(f"\nFlashing firmware to relay '{relay_id}' at {port} ...")
    click.echo("WiFi credentials and token stored on the device will be preserved.\n")
    try:
        _relay.flash_firmware(port, print_fn=click.echo)
    except (FileNotFoundError, RuntimeError) as e:
        click.echo(f"\nError: {e}")
        return
    except Exception as e:
        click.echo(f"\nFlash failed: {e}")
        return

    # Persist the MAC address so future runs can auto-identify this relay.
    if mac is None:
        mac = _relay.read_chip_mac(port)
    if mac:
        relays = _relay.load_relays()
        for r in relays:
            if r["id"] == relay_id and r.get("mac", "").lower() != mac:
                r["mac"] = mac
                _relay.save_relays(relays)
                break

    click.echo(f"\nDone. Relay '{relay_id}' flashed with v{new_ver} (rev{new_rev}).")


@main.command("flash-gui")
def flash_gui():
    """Open a window that watches USB for an ESP32 relay and updates its firmware.

    USB plug/unplug events show up in real time, so it also tells you
    quickly whether a cable carries data or only power.
    """
    try:
        from smart_home import flash_gui as _gui
    except ImportError as e:
        click.echo(f"Can't start the GUI: {e}\n"
                   "On Debian/Ubuntu, install Tk with: sudo apt install python3-tk",
                   err=True)
        raise SystemExit(1)
    _gui.run()


@main.command("import")
@click.argument("zipfile_path", metavar="ZIPFILE")
@click.option("--label", required=True, help="Label to assign to all imported readings.")
@click.option("--db", default=DEFAULT_DB, show_default=True,
              help="SQLite database path.")
def import_zip(zipfile_path, label, db):
    """Import temperature history from a Govee export zip file.

    Example: govee-monitor import inside.zip --label=Inside
    """
    rows = []
    with zipfile.ZipFile(zipfile_path) as zf:
        csv_names = sorted(n for n in zf.namelist() if n.endswith(".csv"))
        if not csv_names:
            click.echo("No CSV files found in zip.")
            return
        click.echo(f"Reading {len(csv_names)} CSV file(s)...")
        for name in csv_names:
            raw = zf.read(name).decode("utf-8-sig")  # strips BOM
            reader = csv.reader(io.StringIO(raw))
            next(reader)  # skip header
            for line in reader:
                if len(line) < 3:
                    continue
                ts = line[0].strip()
                try:
                    temp_f = float(line[1].strip())
                    humidity = float(line[2].strip())
                except ValueError:
                    continue
                rows.append((ts, label, temp_f, humidity))

    if not rows:
        click.echo("No data rows found.")
        return

    conn = open_db(db)
    inserted = bulk_insert(conn, rows)
    click.echo(f"Imported {inserted} new rows ({len(rows)} total, {len(rows)-inserted} duplicates skipped).")


@main.command("configure-push")
def configure_push():
    """Set up Apple Push Notification (APNs) credentials.

    You'll need an APNs Auth Key (.p8 file) from the Apple Developer portal:
    Certificates, Identifiers & Profiles → Keys → Create a key with APNs enabled.
    """
    click.echo("\nAPNs Push Notification Setup\n")
    click.echo("You need an APNs Auth Key from developer.apple.com.")
    click.echo("Go to: Certificates, Identifiers & Profiles → Keys → + → Enable Apple Push Notifications\n")

    key_file = click.prompt("Path to .p8 key file").strip()
    if not Path(key_file).expanduser().exists():
        click.echo(f"File not found: {key_file}")
        return

    key_id   = click.prompt("Key ID (10-character string from the key page)").strip()
    team_id  = click.prompt("Team ID (10-character string from your account page)").strip()
    bundle_id = click.prompt("App Bundle ID (e.g. com.yourname.smarthomenotify)").strip()
    sandbox  = click.confirm("Use sandbox/development APNs? (Yes for dev builds, No for App Store)", default=True)

    creds = {
        "key_file": str(Path(key_file).expanduser()),
        "key_id": key_id,
        "team_id": team_id,
        "bundle_id": bundle_id,
        "sandbox": sandbox,
    }
    _push.save_credentials(creds)
    click.echo("\nCredentials saved. The monitor will now send push notifications when a presence device goes away.")
    click.echo("\nTo test, run:  smart-home test-push")


@main.command("configure-camera")
def configure_camera():
    """Add or update an XIAO ESP32-S3 camera.

    Stores the camera's IP in ~/.config/smart-home/cameras.json.
    Use the web UI at /camera to define motion zones on the live frame.
    """
    import httpx

    click.echo("\nCamera Setup\n")
    name = click.prompt("Camera name (e.g. 'front-door')").strip()
    ip   = click.prompt("Camera IP address (e.g. 192.168.1.100)").strip()
    url  = f"http://{ip}"

    import httpx

    SNAPSHOT_PATHS = ["/snapshot", "/capture", "/jpg", "/image.jpg"]
    click.echo("Probing snapshot endpoint...")
    snapshot_path = None
    for path in SNAPSHOT_PATHS:
        try:
            r = httpx.get(f"{url}{path}", timeout=5.0)
            if r.status_code == 200 and "image" in r.headers.get("content-type", ""):
                snapshot_path = path
                click.echo(f"✓ Connected via {path} ({len(r.content)//1024} KB snapshot).")
                break
        except Exception:
            pass

    if snapshot_path is None:
        snapshot_path = click.prompt(
            "Could not auto-detect snapshot path. Enter it manually (e.g. /capture)",
            default="/snapshot",
        ).strip()

    cameras = _camera.load_config()
    existing = next((c for c in cameras if c["name"] == name), None)
    if existing:
        existing["url"] = url
        existing["snapshot_path"] = snapshot_path
        click.echo(f"Updated existing camera '{name}'.")
    else:
        cameras.append({"name": name, "url": url, "snapshot_path": snapshot_path, "zones": []})
        click.echo(f"Added camera '{name}'.")

    _camera.save_config(cameras)
    click.echo("\nDone. Define motion zones at: http://<your-server>:5000/camera")


@main.command("discover-shelly")
@click.option("--subnet", default=None, help="Override subnet to scan (e.g. 192.168.0). Default: auto-detect.")
def discover_shelly(subnet):
    """Scan the local network for Shelly devices and print their IPs and models."""
    detected = _garage.local_subnet() if subnet is None else subnet
    click.echo(f"Scanning {detected}.1-254 for Shelly devices...")
    found = _garage.discover(detected)
    if not found:
        click.echo("No Shelly devices found.")
        return
    click.echo(f"Found {len(found)} device(s):\n")
    for d in found:
        name  = d.get("name") or d.get("id") or "unknown"
        model = d.get("app") or d.get("type") or "?"
        gen   = d.get("gen", "?")
        mac   = d.get("mac", "?")
        click.echo(f"  {d['ip']:16s}  {name}  (model: {model}, gen: {gen}, mac: {mac})")


@main.command("configure-garage")
def configure_garage():
    """Add or update a Shelly Gen3 garage door switch.

    The Shelly should already be wired to the garage door button terminals.
    Runs Shelly discovery automatically to help you find the IP.
    """
    click.echo("\nGarage Door Setup\n")
    name = click.prompt("Name (e.g. 'garage', 'left-bay')").strip()

    click.echo(f"Scanning network for Shelly devices...")
    found = _garage.discover()
    if found:
        click.echo(f"Found {len(found)} Shelly device(s):\n")
        for i, d in enumerate(found):
            label = d.get("name") or d.get("id") or "unknown"
            model = d.get("app") or d.get("type") or "?"
            click.echo(f"  [{i+1}] {d['ip']:16s}  {label}  ({model})")
        click.echo(f"  [0] Enter IP manually\n")
        choice = click.prompt("Select device number (or 0 to type manually)", default=1, type=int)
        if 1 <= choice <= len(found):
            ip = found[choice - 1]["ip"]
            click.echo(f"Using {ip}")
        else:
            ip = click.prompt("Shelly IP address").strip()
    else:
        click.echo("No Shelly devices found on the network.")
        ip = click.prompt("Shelly IP address").strip()

    pulse = click.prompt("Pulse duration in seconds", default=0.5, type=float)

    click.echo(f"Testing connection to http://{ip}/...")
    try:
        status = _garage.get_status(ip)
        state = "ON" if status.get("output") else "OFF"
        click.echo(f"✓ Connected. Switch is currently {state}.")
    except Exception as e:
        click.echo(f"⚠️  Could not reach Shelly: {e}")
        click.echo("   Saved anyway — check the IP and try again.")

    garages = _garage.load_config()
    existing = next((g for g in garages if g["name"] == name), None)
    if existing:
        existing["ip"] = ip
        existing["pulse_seconds"] = pulse
        click.echo(f"Updated '{name}'.")
    else:
        garages.append({"name": name, "ip": ip, "pulse_seconds": pulse})
        click.echo(f"Added '{name}'.")

    _garage.save_config(garages)
    click.echo(f"\nDone. Control it at: http://<your-server>:5000/garage")


@main.command("configure-water-chemistry")
@click.option("--timeout", "-t", type=float, default=20.0,
              help="Seconds to scan for BLE_YC01 devices (default: 20).")
def configure_water_chemistry(timeout):
    """Register a BLE_YC01 water chemistry device.

    Scans for BLE_YC01 advertisements and saves the device's MAC address and
    a user-assigned label to ~/.config/smart-home/pool_monitors.json.
    """
    click.echo("\nBLE-YC01 Setup\n")
    click.echo(f"Scanning for BLE_YC01 devices ({int(timeout)}s)...")
    found: dict[str, str] = {}  # address -> ble name

    def callback(device, adv):
        if is_ble_yc01(device, adv):
            name = device.name or adv.local_name or device.address
            found[device.address] = name

    async def _run():
        async with BleakScanner(detection_callback=callback):
            await asyncio.sleep(timeout)

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass

    if not found:
        click.echo("No BLE_YC01 devices found. Make sure the device is powered on and nearby.")
        return

    if len(found) == 1:
        addr, ble_name = next(iter(found.items()))
        click.echo(f"Found: {ble_name} ({addr})")
    else:
        click.echo(f"\nFound {len(found)} device(s):\n")
        items = list(found.items())
        for i, (addr, ble_name) in enumerate(items, 1):
            click.echo(f"  {i}. {ble_name} ({addr})")
        idx = click.prompt("\nWhich one?", type=click.IntRange(1, len(items))) - 1
        addr, ble_name = items[idx]

    label = click.prompt("Label for this BLE-YC01 device (e.g. 'swimming-pool')").strip()

    monitors = _pool.load_config()
    existing = next((m for m in monitors if m["address"] == addr), None)
    if existing:
        existing["label"] = label
        click.echo(f"Updated existing entry for {addr}.")
    else:
        monitors.append({"address": addr, "label": label})
        click.echo(f"Added BLE-YC01 '{label}' ({addr}).")

    _pool.save_config(monitors)
    click.echo("\nSaved. Run 'smart-home monitor' to start polling this device.")


@main.command("remove-device")
@click.argument("name")
@click.option("--purge", is_flag=True, help="Also delete DB readings (BLE sensors only).")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
def remove_device(name, purge, db):
    """Remove a registered device by name. Works for all device types."""
    from smart_home import ecobee as _ecobee
    from smart_home import homeassistant as _ha

    name_lower = name.lower()
    removed = []

    if _remove_ble_sensor(name, purge, db):
        removed.append("BLE sensor")

    ecobee_cfg = _ecobee.load_config()
    if ecobee_cfg and ecobee_cfg.get("label", "").lower() == name_lower:
        _ecobee.CONFIG_PATH.unlink(missing_ok=True)
        click.echo(f"Removed Ecobee thermostat '{ecobee_cfg['label']}'.")
        removed.append("thermostat")

    ha_cfg = _ha.load_config()
    if ha_cfg and ha_cfg.get("label", "").lower() == name_lower:
        _ha.CONFIG_PATH.unlink(missing_ok=True)
        click.echo(f"Removed Home Assistant thermostat '{ha_cfg['label']}'.")
        removed.append("thermostat")

    plugs = _smart_plug.load_config()
    new_plugs = [p for p in plugs if p.get("name", "").lower() != name_lower]
    if len(new_plugs) < len(plugs):
        _smart_plug.save_config(new_plugs)
        click.echo(f"Removed smart plug '{name}'.")
        removed.append("smart plug")

    cameras = _camera.load_config()
    new_cameras = [c for c in cameras if c.get("name", "").lower() != name_lower]
    if len(new_cameras) < len(cameras):
        _camera.save_config(new_cameras)
        click.echo(f"Removed camera '{name}'.")
        removed.append("camera")

    garages = _garage.load_config()
    new_garages = [g for g in garages if g.get("name", "").lower() != name_lower]
    if len(new_garages) < len(garages):
        _garage.save_config(new_garages)
        click.echo(f"Removed garage '{name}'.")
        removed.append("garage")

    iphone_devices = _presence.load_iphone_devices()
    if name_lower in [d.lower() for d in iphone_devices]:
        iphone_devices = {k: v for k, v in iphone_devices.items() if k.lower() != name_lower}
        _presence.save_iphone_devices(iphone_devices)
        click.echo(f"Removed iPhone presence device '{name}'.")
        removed.append("presence device")

    water_chemistry_devices = _pool.load_config()
    new_water_chemistry = [p for p in water_chemistry_devices if p.get("label", "").lower() != name_lower and p.get("address", "").lower() != name_lower]
    if len(new_water_chemistry) < len(water_chemistry_devices):
        _pool.save_config(new_water_chemistry)
        click.echo(f"Removed BLE-YC01 '{name}'.")
        removed.append("BLE-YC01")

    if not removed:
        click.echo(f"No device found matching {name!r}.")
        click.echo("Run 'smart-home list-devices' to see all registered devices.")


@main.command("set-on-threshold")
@click.argument("device_label")
@click.argument("watts", type=float)
def set_on_threshold(device_label, watts):
    """Set the minimum watt threshold that marks a measured device as 'on'.

    DEVICE_LABEL is the name of what is plugged into the smart plug (as set
    during add-device, e.g. "Entertainment" or "TV"). WATTS is the threshold —
    readings at or below this value are treated as 'off'.

    The threshold is stored by device label, not by plug. If you later change
    what the plug monitors (i.e. change the device label), the old threshold is
    automatically invalidated and the new label starts at zero.

    Example:

        smart-home set-on-threshold Entertainment 14
    """
    plugs = _smart_plug.load_config()
    known = [p.get("device", "?") for p in plugs]
    if device_label not in known:
        click.echo(f"Device label '{device_label}' not found. Known labels: {', '.join(known)}", err=True)
        raise SystemExit(1)
    thresholds = _smart_plug.load_thresholds()
    thresholds[device_label] = watts
    _smart_plug.save_thresholds(thresholds)
    click.echo(f"On-threshold for '{device_label}' set to {watts} W.")


@main.command("set-energy-cost")
@click.argument("rate", type=float)
def set_energy_cost(rate):
    """Set the electricity cost used to calculate energy spend in the web UI.

    RATE is the cost in dollars per kWh (e.g. 0.12 for 12 cents/kWh).
    The value is stored in ~/.config/smart-home/energy_cost.json and
    pre-filled automatically in the electricity cost input on all energy charts.

    Example:

        smart-home set-energy-cost 0.12
    """
    if rate <= 0:
        click.echo("Rate must be greater than zero.", err=True)
        raise SystemExit(1)
    _smart_plug.save_energy_cost(rate)
    click.echo(f"Energy cost set to ${rate:.4f}/kWh.")


@main.command("test-push")
def test_push():
    """Send a test push notification to all registered devices."""
    tokens = _push.load_tokens()
    if not tokens:
        click.echo("No devices registered. Open the SmartHome iOS app and tap 'Register for Notifications'.")
        return
    creds = _push.load_credentials()
    if not creds:
        click.echo("Push not configured. Run 'smart-home configure-push' first.")
        return
    click.echo(f"Sending test notification to {len(tokens)} device(s)...")
    _push.send_notification(title="Smart Home", body="Test notification — push is working!")
    click.echo("Done.")


@main.command("toggle-offline-alert")
@click.argument("label", required=False)
def toggle_offline_alert(label):
    """Toggle offline push alerts on or off for a sensor.

    LABEL is the friendly name of the sensor (as shown in the UI and by
    'smart-home list-devices'). When suppressed, the sensor going offline is
    still logged to the database but no push notification is sent.

    Omit LABEL to list current suppression state.
    """
    label_map = _labels.load()
    known_labels = set(label_map.values())

    if not label:
        suppressed = _alert_config.get_suppressed_offline()
        if not suppressed:
            click.echo("No sensors have offline alerts suppressed.")
        else:
            click.echo("Offline alerts suppressed for:")
            for lbl in sorted(suppressed):
                click.echo(f"  {lbl}")
        return

    if label not in known_labels:
        click.echo(f"Label '{label}' not found. Known labels: {', '.join(sorted(known_labels))}", err=True)
        raise SystemExit(1)

    suppressed = _alert_config.get_suppressed_offline()
    if label in suppressed:
        suppressed.discard(label)
        _alert_config.set_suppressed_offline(suppressed)
        click.echo(f"Offline alerts for '{label}' are now ENABLED.")
    else:
        suppressed.add(label)
        _alert_config.set_suppressed_offline(suppressed)
        click.echo(f"Offline alerts for '{label}' are now SUPPRESSED.")


@main.command("presence-history")
@click.option("--days", "-d", default=7, show_default=True, help="How many days back to analyze.")
@click.option("--label", "-l", default=None, help="Filter by presence device label.")
def presence_history(days, label):
    """Show presence history: away count and time breakdown.

    Example: smart-home presence-history --days 30
    """
    entries = _presence.load_history()
    devices = _presence.load_iphone_devices()

    if not entries and not devices:  # devices is a dict; falsy when empty
        click.echo("No presence devices registered.")
        return
    if not entries:
        click.echo("No presence history recorded yet. The monitor must run to build history.")
        return

    now = datetime.datetime.now()
    window_start = now - datetime.timedelta(days=days)

    def fmt_dur(secs):
        secs = int(secs)
        if secs < 60:    return f"{secs}s"
        if secs < 3600:  return f"{secs // 60}m"
        d, h, m = secs // 86400, (secs % 86400) // 3600, (secs % 3600) // 60
        if d:  return f"{d}d {h}h" if h else f"{d}d"
        return f"{h}h {m}m" if m else f"{h}h"

    # Group entries by ble_name
    by_device: dict[str, list] = {}
    for e in entries:
        by_device.setdefault(e["ble_name"], []).append(e)

    # Filter by label if requested
    if label:
        by_device = {k: v for k, v in by_device.items()
                     if v[0]["label"].lower() == label.lower()}
        if not by_device:
            click.echo(f"No history found for label '{label}'.")
            return

    for ble_name, dev_entries in sorted(by_device.items(), key=lambda x: x[1][0]["label"]):
        dev_label = dev_entries[0]["label"]
        dev_entries.sort(key=lambda e: e["ts"])

        # Split into before/within the window to determine initial status
        pre = [e for e in dev_entries if e["ts"] < window_start.isoformat()]
        in_win = [e for e in dev_entries if e["ts"] >= window_start.isoformat()]

        initial_status = pre[-1]["status"] if pre else "unknown"

        # Build list of (datetime, status) transitions within the window
        transitions = [(window_start, initial_status)]
        for e in in_win:
            transitions.append((datetime.datetime.fromisoformat(e["ts"]), e["status"]))
        transitions.append((now, None))  # sentinel

        # Build periods: (start, end, status)
        periods = []
        for i in range(len(transitions) - 1):
            start_dt, status = transitions[i]
            end_dt = transitions[i + 1][0]
            if status and status != "unknown":
                periods.append((start_dt, end_dt, status))

        home_secs = sum((e - s).total_seconds() for s, e, st in periods if st == "home")
        away_secs = sum((e - s).total_seconds() for s, e, st in periods if st == "away")
        total_secs = home_secs + away_secs
        away_periods = [(s, e) for s, e, st in periods if st == "away"]

        click.echo(f"\n  {dev_label}  (last {days} day{'s' if days != 1 else ''})")
        click.echo(f"  {'─' * 50}")

        if total_secs == 0:
            click.echo("  No data in this window.")
            continue

        home_pct = 100 * home_secs / total_secs
        away_pct = 100 * away_secs / total_secs
        click.echo(f"  Away events : {len(away_periods)}")
        click.echo(f"  Time home   : {fmt_dur(home_secs):>10}  ({home_pct:.0f}%)")
        click.echo(f"  Time away   : {fmt_dur(away_secs):>10}  ({away_pct:.0f}%)")

        if away_periods:
            click.echo(f"\n  Away periods:")
            for s, e in away_periods:
                dur = fmt_dur((e - s).total_seconds())
                end_str = e.strftime("%m-%d %H:%M") if e != now else "now"
                click.echo(f"    {s.strftime('%m-%d %H:%M')} → {end_str}  ({dur})")


@main.command()
@click.option("--duration", "-d", type=float, default=None,
              help="How many seconds to scan (default: indefinitely).")
@click.option("--verbose", "-v", is_flag=True, help="Show raw advertisement data.")
@click.option("--db", default=DEFAULT_DB, show_default=True,
              help="SQLite database path for storing readings.")
@click.option("--no-db", is_flag=True, help="Disable database logging.")
def monitor(duration, verbose, db, no_db):
    """Scan all BLE devices: log sensor readings and track presence."""
    label_map = _labels.load()
    pvvx_addresses = _pvvx.load_addresses()
    seen: set[str] = set()
    last_seen: dict[str, datetime.datetime] = {}   # address -> last advertisement received
    last_no_reading: dict[str, datetime.datetime] = {}  # address -> last no_reading insert
    sensor_offline_alerted: set[str] = set()  # addresses for which offline alert was sent this episode
    battery_low_alerted: set[str] = set()     # labels for which battery-low alert was sent
    MISSING_THRESHOLD = datetime.timedelta(minutes=10)
    pool_last_reading: dict[str, datetime.datetime] = {}  # pool label -> time of last successful reading
    pool_offline_alerted: set[str] = set()               # pool labels with active offline alert

    # BLE_YC01 water chemistry devices — persistent GATT connection keeps the device awake.
    pool_config = {m["address"].upper(): m["label"] for m in _pool.load_config()}
    yc01_devices: dict[str, tuple] = {}  # address -> (BLEDevice, last_rssi)

    scanner_ref: list = []

    # Tracks which presence devices have already had their auto-open fired this
    # "home" episode. Reset to empty when the device goes "away" again.
    _auto_open_done: set[str] = set()

    # Tracks which garage door names were auto-closed on departure so that only
    # those doors are re-opened on arrival (not doors the user left open manually).
    # Persisted to disk so service restarts don't lose the state mid-trip.
    _saved_status = _presence.load_state()
    _anyone_away = any(
        v.get("status") == "away" for v in _saved_status.values()
    )
    _auto_closed_doors: set[str] = (
        _garage.load_auto_closed() if _anyone_away else set()
    )

    # Doors currently in an active presence-tracking window: opened (likely a
    # departure) and not yet reopened (a return). Active iPhone pinging
    # (check_iphone_network / check_iphone_bluetooth) only runs while this set
    # is non-empty — that's the only time we actually need to know where the
    # phone is — so the phone isn't pinged 24/7 just to sit idle at home.
    # Seeded from _auto_closed_doors: those doors are, by definition, closed
    # and waiting for a return, so tracking should resume for them too.
    _ping_active_doors: set[str] = set(_auto_closed_doors)

    # Timestamp of when each door was last auto-opened on arrival.
    # Auto-close is suppressed for 10 minutes after an auto-open so that a brief
    # connectivity drop while pulling into the garage doesn't immediately close it.
    _auto_opened_at: dict[str, datetime.datetime] = {}
    AUTO_OPEN_LOCKOUT = datetime.timedelta(minutes=10)

    # iPhone presence signal timeouts.
    # Device is "home" if either BLE or network has been seen within its timeout.
    # Device is "away" only when both signals are absent.
    IPHONE_BLE_TIMEOUT = datetime.timedelta(seconds=45)
    IPHONE_NET_TIMEOUT = datetime.timedelta(seconds=30)

    # In-memory last-seen timestamps; keyed by device name.
    # Seeded from saved state so a service restart doesn't falsely mark devices away.
    iphone_ble_last_seen: dict[str, datetime.datetime] = {}
    iphone_net_last_seen: dict[str, datetime.datetime] = {}
    for _sname, _sentry in _saved_status.items():
        for _key, _dest in (("ble_last_seen", iphone_ble_last_seen), ("net_last_seen", iphone_net_last_seen)):
            _ts = _sentry.get(_key)
            if _ts:
                try:
                    _dest[_sname] = datetime.datetime.fromisoformat(_ts)
                except ValueError:
                    pass

    # {bluetooth_name: device_name} — rebuilt whenever devices are reloaded.
    # Allows on_device() to match BLE advertisements to registered iPhones.
    _iphone_devices_cache: dict[str, dict] = _presence.load_iphone_devices()
    _bt_name_map: dict[str, str] = {
        info.get("bluetooth_name", ""): name
        for name, info in _iphone_devices_cache.items()
        if info.get("bluetooth_name")
    }

    async def _auto_open_on_arrival(name: str) -> None:
        loop = asyncio.get_running_loop()
        log_ts = datetime.datetime.now().strftime("%H:%M:%S")
        click.echo(f"[{log_ts}] Presence: {name} arrived — checking auto-open garages")
        for g in _garage.load_config():
            if not g.get("auto"):
                continue
            configured = g.get("presence_device")
            if configured and configured != name:
                continue
            gname, ip, pulse = g["name"], g["ip"], g.get("pulse_seconds", 0.5)
            if gname not in _auto_closed_doors:
                click.echo(f"[{log_ts}] Skipping '{gname}' — not auto-closed on departure")
                continue
            try:
                status = await loop.run_in_executor(None, _garage.get_status, ip)
                if status.get("door_closed") is True:
                    await loop.run_in_executor(None, _garage.trigger, ip, pulse)
                    _auto_closed_doors.discard(gname)
                    _garage.save_auto_closed(_auto_closed_doors)
                    _auto_opened_at[gname] = datetime.datetime.now()
                    log_ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(f"[{log_ts}] Auto-opened garage '{gname}' ({name} arrived)")
                    _push.send_notification(
                        title="Garage opening",
                        body=f"Auto-opening '{gname}' — {name} arrived",
                    )
            except Exception as e:
                click.echo(f"[{log_ts}] Auto-open failed for '{gname}': {e}")

    def _fire_auto_open(name: str) -> None:
        if name in _auto_open_done:
            return
        _auto_open_done.add(name)
        try:
            asyncio.get_running_loop().create_task(_auto_open_on_arrival(name))
        except RuntimeError:
            _auto_open_done.discard(name)

    def on_device(device, adv):
        now = datetime.datetime.now()
        last_ble_activity["ts"] = now
        ble_name = device.name or adv.local_name or ""

        # Match BLE advertisement against registered iPhone bluetooth names.
        if ble_name and ble_name in _bt_name_map:
            iphone_ble_last_seen[_bt_name_map[ble_name]] = now

        if is_ble_yc01(device, adv):
            curr_upper = device.address.upper()
            is_new = curr_upper not in yc01_devices
            yc01_devices[curr_upper] = (device, adv.rssi)
            if is_new and curr_upper in pool_config:
                click.echo(f"[{now.strftime('%H:%M:%S')}] Discovered water chemistry device: {pool_config[curr_upper]} ({device.address})")

        if verbose:
            if ble_name:
                click.echo(f"[ble] untracked: {ble_name!r} ({device.address})")
                if adv.manufacturer_data:
                    for cid, mfr_data in adv.manufacturer_data.items():
                        click.echo(f"  manufacturer_data[0x{cid:04X}] = {mfr_data.hex()}")
                if adv.service_data:
                    for uuid, svc_data in adv.service_data.items():
                        click.echo(f"  service_data[{uuid}] = {svc_data.hex()}")

    async def _verify_and_retry_close(door_name: str, ip: str, pulse: float, device_name: str) -> None:
        """Poll every 30s after auto-close; re-trigger if still open. Gives up after 3 retries."""
        loop = asyncio.get_running_loop()
        max_retries = 3
        for attempt in range(max_retries + 1):
            await asyncio.sleep(30)
            now = datetime.datetime.now()
            is_home = _presence.load_state().get(device_name, {}).get("status") == "home"
            if is_home:
                ts = now.strftime("%H:%M:%S")
                click.echo(f"[{ts}] Verify-close aborted for '{door_name}' — device returned home")
                return
            try:
                status = await loop.run_in_executor(None, _garage.get_status, ip)
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                if status.get("door_closed") is True:
                    click.echo(f"[{ts}] Verified closed: garage '{door_name}'")
                    _push.send_notification(
                        title="Garage door closed",
                        body=f"'{door_name}' is now closed",
                    )
                    return
                elif attempt < max_retries:
                    click.echo(f"[{ts}] Garage '{door_name}' still open — retrying close ({attempt + 1}/{max_retries})")
                    await loop.run_in_executor(None, _garage.trigger, ip, pulse)
                else:
                    click.echo(f"[{ts}] Gave up closing '{door_name}' after {max_retries} retries")
                    _push.send_notification(
                        title="Garage door left open",
                        body=f"Could not confirm '{door_name}' closed — please check manually",
                    )
            except Exception as e:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] Verify-close check failed for '{door_name}': {e}")

    def _seed_presence_tracking(presence_device: str | None) -> None:
        """Mark relevant device(s) as 'seen now' when a tracking window opens.

        Without this, resuming pinging after a long idle period would see a
        stale last-seen timestamp, time out immediately, and misreport the
        person as 'away' the instant they open the door to leave.
        """
        now = datetime.datetime.now()
        names = [presence_device] if presence_device else list(_iphone_devices_cache.keys())
        for n in names:
            iphone_ble_last_seen[n] = now
            iphone_net_last_seen[n] = now

    async def check_iphone_network():
        """Ping each registered iPhone's local IP every 10s, but only while a
        garage door is open and we're waiting to detect departure/return
        (see _ping_active_doors); idle otherwise to avoid draining battery."""
        import subprocess as _sp
        loop = asyncio.get_running_loop()
        while True:
            if not _ping_active_doors:
                await asyncio.sleep(5)
                continue
            # Reload and refresh the BLE name map in case devices changed.
            _iphone_devices_cache.clear()
            _iphone_devices_cache.update(_presence.load_iphone_devices())
            _bt_name_map.clear()
            _bt_name_map.update({
                info.get("bluetooth_name", ""): name
                for name, info in _iphone_devices_cache.items()
                if info.get("bluetooth_name")
            })
            for name, info in list(_iphone_devices_cache.items()):
                ip = info.get("local_ip", "")
                if not ip:
                    continue
                try:
                    result = await loop.run_in_executor(
                        None,
                        lambda _ip=ip: _sp.run(
                            ["ping", "-c", "1", "-W", "1", _ip],
                            capture_output=True,
                        ),
                    )
                    if result.returncode == 0:
                        iphone_net_last_seen[name] = datetime.datetime.now()
                except Exception:
                    pass
            await asyncio.sleep(10)

    async def check_iphone_bluetooth():
        """Detect iPhones in BT Classic range via hcitool name (no root needed)."""
        import subprocess as _sp
        import re as _re
        loop = asyncio.get_running_loop()

        def _normalize(s: str) -> str:
            return _re.sub(r"[^a-z0-9]", "", s.lower())

        def _get_paired_macs() -> dict[str, str]:
            r = _sp.run(["bluetoothctl", "devices"], capture_output=True, text=True, timeout=5)
            result = {}
            for line in r.stdout.splitlines():
                parts = line.strip().split(" ", 2)
                if len(parts) == 3 and parts[0] == "Device":
                    result[parts[2]] = parts[1]
            return result

        def _find_mac(bt_name: str, paired: dict[str, str]) -> str | None:
            if not bt_name:
                return None
            if bt_name in paired:
                return paired[bt_name]
            norm = _normalize(bt_name)
            # normalized exact (handles apostrophes, hyphens: "Chriss-iPhone" == "chris's iPhone")
            for name, mac in paired.items():
                if _normalize(name) == norm:
                    return mac
            # normalized substring fallback ("iPhone" inside "chris's iPhone")
            for name, mac in paired.items():
                if norm and norm in _normalize(name):
                    return mac
            return None

        while True:
            if not _ping_active_doors:
                await asyncio.sleep(5)
                continue
            try:
                paired = await loop.run_in_executor(None, _get_paired_macs)
                for dev_name, info in list(_iphone_devices_cache.items()):
                    mac = _find_mac(info.get("bluetooth_name", ""), paired)
                    if not mac:
                        continue
                    r = await loop.run_in_executor(
                        None,
                        lambda _m=mac: _sp.run(
                            ["timeout", "3", "hcitool", "name", _m],
                            capture_output=True, text=True,
                        ),
                    )
                    if r.returncode == 0 and r.stdout.strip():
                        iphone_ble_last_seen[dev_name] = datetime.datetime.now()
            except Exception as e:
                click.echo(f"[BT] check_iphone_bluetooth error: {e}")
            await asyncio.sleep(15)

    async def check_iphone_presence():
        """Mark devices home/away based on BLE + network signals; away only when both absent."""
        while True:
            await asyncio.sleep(15)
            if not _ping_active_doors:
                continue
            now = datetime.datetime.now()
            if not _iphone_devices_cache:
                continue
            state = _presence.load_state()
            changed = False
            for name in list(_iphone_devices_cache.keys()):
                entry = state.get(name, {})
                old_status = entry.get("status", "unknown")

                ble_last = iphone_ble_last_seen.get(name)
                net_last = iphone_net_last_seen.get(name)
                ble_present = ble_last is not None and (now - ble_last) < IPHONE_BLE_TIMEOUT
                net_present = net_last is not None and (now - net_last) < IPHONE_NET_TIMEOUT
                new_status = "home" if (ble_present or net_present) else "away"

                if new_status != old_status:
                    ts = now.strftime("%H:%M:%S")
                    signals = f"ble={'✓' if ble_present else '✗'} net={'✓' if net_present else '✗'}"
                    click.echo(f"[{ts}] Presence: {name} is {new_status} ({signals})")
                    if new_status == "away":
                        _auto_open_done.discard(name)
                        _auto_closed_doors.clear()
                        for g in _garage.load_config():
                            configured = g.get("presence_device")
                            if g.get("auto") and (not configured or configured == name):
                                gname = g["name"]
                                opened_at = _auto_opened_at.get(gname)
                                if opened_at and (now - opened_at) < AUTO_OPEN_LOCKOUT:
                                    remaining = int((AUTO_OPEN_LOCKOUT - (now - opened_at)).total_seconds() / 60)
                                    click.echo(f"[{ts}] Skipping auto-close for '{gname}' — within {AUTO_OPEN_LOCKOUT.seconds // 60}min lockout after auto-open ({remaining}min remaining)")
                                    continue
                                try:
                                    door_status = _garage.get_status(g["ip"])
                                    if door_status.get("door_closed") is False:
                                        _garage.trigger(g["ip"], g.get("pulse_seconds", 0.5))
                                        _auto_closed_doors.add(gname)
                                        _garage.save_auto_closed(_auto_closed_doors)
                                        click.echo(f"[{ts}] Auto-closing garage '{gname}' ({name} left)")
                                        asyncio.get_running_loop().create_task(
                                            _verify_and_retry_close(gname, g["ip"], g.get("pulse_seconds", 0.5), name)
                                        )
                                except Exception as e:
                                    click.echo(f"[{ts}] Auto-close failed for '{gname}': {e}")
                    else:
                        _fire_auto_open(name)
                    _presence.append_history({
                        "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "ble_name": name,
                        "label": name,
                        "status": new_status,
                    })

                # Always persist signal timestamps so the web UI can show them.
                candidates = [t for t in [ble_last, net_last] if t is not None]
                new_ble_last = ble_last.isoformat() if ble_last else None
                new_net_last = net_last.isoformat() if net_last else None
                if (new_status != old_status
                        or entry.get("ble_last_seen") != new_ble_last
                        or entry.get("net_last_seen") != new_net_last):
                    entry = dict(entry)
                    entry["name"] = name
                    entry["status"] = new_status
                    entry["last_seen"] = max(candidates).isoformat() if candidates else entry.get("last_seen")
                    entry["ble_last_seen"] = new_ble_last
                    entry["net_last_seen"] = new_net_last
                    state[name] = entry
                    changed = True
            if changed:
                _presence.save_state(state)

    conn = None if no_db else open_db(db)
    if conn:
        click.echo(f"Logging to {db}")
    _reboot.check_for_reboot(None if no_db else db)
    if _iphone_devices_cache:
        click.echo(f"Tracking iPhone presence for: {', '.join(_iphone_devices_cache.keys())}")

    # Load hourly records from DB:
    # {label_key: {hour_of_day: {temp_max, temp_min, humi_max, humi_min}}}
    # Special keys: "__inside_avg__" and "__in_out_diff__"
    # Only sensors with >= 1 year of data are eligible for record notifications.
    ONE_YEAR = datetime.timedelta(days=365)
    hourly_records: dict[str, dict[int, dict]] = {}
    # labels_with_enough_data: set of label keys eligible for record checks
    labels_with_enough_data: set[str] = set()
    if conn:
        # Determine which per-sensor labels have >= 1 year of data
        age_rows = conn.execute("""
            SELECT label,
                   julianday('now') - julianday(MIN(ts)) AS age_days
            FROM readings
            WHERE label IS NOT NULL AND temp_f IS NOT NULL
            GROUP BY label
        """).fetchall()
        for lbl, age_days in age_rows:
            if age_days >= 365:
                labels_with_enough_data.add(lbl)

        # Check if inside sensors collectively have >= 1 year of data
        inside_age = conn.execute("""
            SELECT julianday('now') - julianday(MIN(ts))
            FROM readings
            WHERE label LIKE '%inside%' AND temp_f IS NOT NULL
        """).fetchone()[0] or 0
        if inside_age >= 365:
            labels_with_enough_data.add("__inside_avg__")

        # Check if both inside AND outside sensors have >= 1 year of data
        outside_age = conn.execute("""
            SELECT julianday('now') - julianday(MIN(ts))
            FROM readings
            WHERE label = 'outside-shade' AND temp_f IS NOT NULL
        """).fetchone()[0] or 0
        if inside_age >= 365 and outside_age >= 365:
            labels_with_enough_data.add("__in_out_diff__")

        if labels_with_enough_data:
            click.echo(f"Hourly records enabled for: {', '.join(sorted(labels_with_enough_data))}")
        else:
            click.echo("Hourly records disabled — no sensor has 1 year of data yet.")

        rows = conn.execute("""
            SELECT label,
                   CAST(strftime('%H', ts) AS INTEGER) as hour,
                   MAX(temp_f), MIN(temp_f),
                   MAX(humidity), MIN(humidity)
            FROM readings
            WHERE label IS NOT NULL AND temp_f IS NOT NULL
            GROUP BY label, hour
        """).fetchall()
        for lbl, hour, mx_t, mn_t, mx_h, mn_h in rows:
            hourly_records.setdefault(lbl, {})[hour] = {
                "temp_max": mx_t, "temp_min": mn_t,
                "humi_max": mx_h, "humi_min": mn_h,
            }

        inside_avg_rows = conn.execute("""
            SELECT CAST(strftime('%H', ts) AS INTEGER) as hour,
                   MAX(avg_t), MIN(avg_t), MAX(avg_h), MIN(avg_h)
            FROM (
                SELECT ts, AVG(temp_f) as avg_t, AVG(humidity) as avg_h
                FROM readings
                WHERE label LIKE '%inside%' AND temp_f IS NOT NULL
                GROUP BY ts
            )
            GROUP BY hour
        """).fetchall()
        for hour, mx_t, mn_t, mx_h, mn_h in inside_avg_rows:
            hourly_records.setdefault("__inside_avg__", {})[hour] = {
                "temp_max": mx_t, "temp_min": mn_t,
                "humi_max": mx_h, "humi_min": mn_h,
            }

        diff_rows = conn.execute("""
            SELECT CAST(strftime('%H', i.ts) AS INTEGER) as hour,
                   MAX(i.avg_t - o.avg_t), MIN(i.avg_t - o.avg_t)
            FROM (
                SELECT ts, AVG(temp_f) as avg_t
                FROM readings
                WHERE label LIKE '%inside%' AND temp_f IS NOT NULL
                GROUP BY ts
            ) i
            JOIN (
                SELECT ts, AVG(temp_f) as avg_t
                FROM readings
                WHERE label = 'outside-shade' AND temp_f IS NOT NULL
                GROUP BY ts
            ) o ON i.ts = o.ts
            GROUP BY hour
        """).fetchall()
        for hour, mx_d, mn_d in diff_rows:
            hourly_records.setdefault("__in_out_diff__", {})[hour] = {
                "temp_max": mx_d, "temp_min": mn_d,
                "humi_max": None, "humi_min": None,
            }

    # Seed pool_last_reading from DB so offline detection works right after a restart.
    # Without this, pool_last_reading is empty and the offline check silently skips.
    if conn and pool_config:
        for pool_lbl in pool_config.values():
            row = conn.execute(
                "SELECT ts FROM pool_readings WHERE label=? ORDER BY ts DESC LIMIT 1",
                (pool_lbl,),
            ).fetchone()
            if row:
                pool_last_reading[pool_lbl] = datetime.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
                click.echo(f"BLE-YC01 '{pool_lbl}' last reading: {row[0]}")

    # Identify relay-connected pools (node != "server"). Their pool_last_reading is
    # never updated by _yc01_persistent_loop, so snapshot_loop must refresh from DB.
    _relay_pool_labels: set[str] = {
        m["label"] for m in _pool.load_config()
        if m.get("node", "server") != "server"
    }

    # For relay pools whose last reading is absent or stale: record a sensor_offline
    # DB event (if not already offline) so that the next relay POST fires sensor_online.
    # The snapshot_loop skips relay pools — events are handled by web.py on each POST.
    if conn:
        for pool_lbl in _relay_pool_labels:
            last_dt = pool_last_reading.get(pool_lbl)
            if last_dt is None or (datetime.datetime.now() - last_dt).total_seconds() >= 600:
                pool_offline_alerted.add(pool_lbl)
                last_evt = conn.execute(
                    "SELECT event_type FROM temperature_events "
                    "WHERE event_type IN ('sensor_offline','sensor_online') "
                    "AND (details=? OR details LIKE ?) ORDER BY ts DESC LIMIT 1",
                    (pool_lbl, f"{pool_lbl} — %"),
                ).fetchone()
                if last_evt is None or last_evt[0] == "sensor_online":
                    ts_now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    conn.execute(
                        "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                        (ts_now, "sensor_offline", None, pool_lbl),
                    )
                    conn.commit()
                    click.echo(f"BLE-YC01 '{pool_lbl}' offline event inserted at startup")

    # Tracks which hour-of-day the record check last ran; -1 forces a run at startup
    _last_record_check_hour = -1

    async def _yc01_persistent_loop(addr: str, label: str) -> None:
        """Maintain a persistent GATT connection to a BLE_YC01 water chemistry device.

        Keeping the connection open prevents the device from entering sleep/off mode.

        Strategy:
        - First attempt: connect immediately by address string.  The device may still be
          powered on from a previous session (e.g. service restart), and an immediate
          connect grabs it before it times out.
        - Subsequent attempts: wait for a fresh BLE advertisement before connecting so
          BlueZ has the device cached and the device is actively advertising.  Fall back
          to address-string connect if no advertisement arrives within 30 s.
        """
        addr_upper = addr.upper()
        fail_count = 0
        first_attempt = True

        while True:
            # Re-read config each iteration so node changes take effect without restart.
            _monitors = _pool.load_config()
            _mcfg = next((m for m in _monitors if m["address"].upper() == addr_upper), None)
            if (_mcfg or {}).get("node", "server") != "server":
                await asyncio.sleep(30)
                continue

            def _pick_device():
                """Return BLEDevice for this water chemistry device, handling RPA address rotation."""
                if addr_upper in yc01_devices:
                    return yc01_devices[addr_upper][0]
                if yc01_devices:
                    # Device advertised with a rotated RPA — use whatever YC01 we see
                    # and re-key it under the configured address for RSSI lookups.
                    rotated_addr, (dev, rssi) = next(iter(yc01_devices.items()))
                    yc01_devices[addr_upper] = (dev, rssi)
                    click.echo(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Pool: {label} found with rotated address {dev.address}")
                    return dev
                return addr  # last resort: address string (likely to fail)

            if first_attempt:
                # Immediate connect on startup — catch the device while it may still
                # be powered on from before the service restarted.
                first_attempt = False
                ble_device = _pick_device()
            else:
                # Keep scanner running while waiting — this is what lets us catch the
                # brief advertising window after the device powers back on.
                wait_start = datetime.datetime.now()
                while addr_upper not in yc01_devices and not yc01_devices:
                    if (datetime.datetime.now() - wait_start).total_seconds() >= 30:
                        break  # fall back to address-string connect after 30 s
                    await asyncio.sleep(1)
                ble_device = _pick_device()

            ts = datetime.datetime.now().strftime("%H:%M:%S")
            scanner = scanner_ref[0] if scanner_ref else None
            if scanner:
                await scanner.stop()
            click.echo(f"[{ts}] BLE-YC01:connecting to {label} ({addr})...")
            try:
                async with BleakClient(ble_device, timeout=20.0) as client:
                    fail_count = 0
                    if scanner:
                        await scanner.start()
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    _, last_rssi = yc01_devices.get(addr_upper, (None, None))
                    click.echo(f"[{ts}] BLE-YC01:connected to {label} ({addr})  rssi={last_rssi}dBm")
                    while client.is_connected:
                        try:
                            raw = await client.read_gatt_char(_pool.READ_UUID)
                        except Exception as e:
                            ts = datetime.datetime.now().strftime("%H:%M:%S")
                            click.echo(f"[{ts}] BLE-YC01:GATT read failed for {label}: {e}")
                            break
                        reading = _pool.parse_gatt_data(raw)
                        ts = datetime.datetime.now().strftime("%H:%M:%S")
                        if reading is not None:
                            reading.address = addr
                            reading.label = label
                            _, last_rssi = yc01_devices.get(addr_upper, (None, None))
                            reading.rssi = last_rssi
                            click.echo(f"[{ts}] BLE-YC01:{reading}")
                            if conn:
                                zone = _pool.get_device_zone(label, addr)
                                insert_pool_reading(conn, reading, zone=zone)
                                pool_last_reading[label] = datetime.datetime.now()
                        else:
                            click.echo(f"[{ts}] BLE-YC01:GATT data too short from {label}")
                        await asyncio.sleep(30)
            except Exception as e:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] BLE-YC01:{label} ({addr}) connection failed: {e}")
                # Remove stale cache entry — forces a fresh advertisement wait next loop.
                yc01_devices.pop(addr_upper, None)
            finally:
                if scanner:
                    try:
                        await scanner.start()
                    except Exception:
                        pass

            fail_count += 1
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            click.echo(f"[{ts}] BLE-YC01:{label} disconnected (attempt {fail_count}), waiting for re-advertisement...")

    # latest reading per address, updated on every advertisement
    latest_reading: dict[str, object] = {}
    # high-res buffer: label -> [(epoch_time, temp_f), ...] kept for ~60 seconds
    high_res_buffer: dict[str, list] = {}
    # Updated on every BLE advertisement seen (any device), used by ble_watchdog_loop
    # to detect a scanner that's silently stopped receiving callbacks (e.g. after the
    # adapter is reset out from under bleak's D-Bus subscription — see incident where
    # a USB reset of the Bluetooth dongle killed advertisement delivery with no
    # exception raised, silently taking all temperature sensors offline).
    last_ble_activity = {"ts": datetime.datetime.now()}
    # Whether the scanner is running; the watchdog only counts silence while it is
    ble_scanning = {"on": False, "since": None}

    def on_ble_status(error):
        """Record whether the BLE scanner is running, for the dashboard's banner.
        ts is when it started, or when it first failed to (not the latest retry)."""
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if error is None or ble_scanning["on"] or not ble_scanning["since"]:
            ble_scanning["since"] = now
        ble_scanning["on"] = error is None
        if error is None:
            last_ble_activity["ts"] = datetime.datetime.now()
        if conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ble_scanner_status', ?)",
                         (json.dumps({"ok": error is None, "error": error, "ts": ble_scanning["since"]}),))
            conn.commit()

    def on_reading(reading):
        db_label = label_map.get(reading.address)
        reading.label = db_label or reading.name or reading.address  # always show something in terminal
        _ble_types.record(reading.address, reading.device_type)
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        click.echo(f"[{ts}] {reading}")
        seen.add(reading.address)
        now = datetime.datetime.now()
        last_seen[reading.address] = now
        if db_label:
            latest_reading[reading.address] = reading
            if reading.temp_f is not None:
                high_res_buffer.setdefault(db_label, []).append(
                    (now.timestamp(), reading.temp_f)
                )
                if db_label.startswith(_SHADE_PROBE_PREFIX):
                    shade = _outside_shade_min(now)
                    if shade is not None:
                        high_res_buffer.setdefault(OUTSIDE_SHADE_LABEL, []).append(
                            (now.timestamp(), shade[0])
                        )

    def _outside_shade_min(now_dt):
        """The coolest of the outside shade probes heard in the last 70 seconds, as
        (temp_f, humidity), or None. Taking the lowest one cancels out whichever
        probe the sun happens to be hitting (the east one in the morning).

        Every probe must be current: if one has gone silent, the "lowest" would
        just be whichever is left (often the sunlit one), spiking the line, so
        return None and let the chart show a gap instead."""
        addrs = [addr for addr, label in label_map.items()
                 if (label or "").startswith(_SHADE_PROBE_PREFIX)]
        if not addrs:
            return None
        probes = []
        for addr in addrs:
            r = latest_reading.get(addr)
            last = last_seen.get(addr)
            if (r is None or r.temp_f is None or last is None
                    or (now_dt - last).total_seconds() >= 70):
                return None
            probes.append(r)
        coolest = min(probes, key=lambda r: r.temp_f)
        return coolest.temp_f, coolest.humidity

    async def _backfill_pvvx(
        db_conn,
        address: str,
        label: str,
        offline_start: datetime.datetime,
        online_at: datetime.datetime,
    ) -> None:
        """Fetch PVVX sensor history and backfill the DB for the offline period."""
        log_ts = datetime.datetime.now().strftime("%H:%M:%S")
        click.echo(f"[{log_ts}] Backfilling PVVX history for {label} ({address})...")
        scanner = scanner_ref[0] if scanner_ref else None
        if scanner:
            await scanner.stop()
        try:
            records = await _pvvx.read_pvvx_history(address)
        finally:
            if scanner:
                await scanner.start()
        if not records:
            click.echo(f"[{log_ts}] No PVVX history returned for {label}")
            return

        # Filter to records within the offline window
        start_ts = offline_start.strftime("%Y-%m-%d %H:%M:%S")
        end_ts   = online_at.strftime("%Y-%m-%d %H:%M:%S")
        in_window = [r for r in records if start_ts <= r["ts"] <= end_ts]
        if not in_window:
            click.echo(f"[{log_ts}] PVVX history: no records in offline window for {label}")
            return

        # Delete the null placeholder rows that were inserted during the outage
        db_conn.execute(
            "DELETE FROM readings WHERE label=? AND ts>=? AND ts<=? AND temp_f IS NULL",
            (label, start_ts, end_ts),
        )

        # Insert history records (convert temp_c to temp_f)
        inserted = 0
        for r in in_window:
            temp_f = round(r["temp_c"] * 9 / 5 + 32, 2)
            cur = db_conn.execute(
                "INSERT OR IGNORE INTO readings (ts, address, label, temp_f, humidity) VALUES (?,?,?,?,?)",
                (r["ts"], address, label, temp_f, r["humidity"]),
            )
            inserted += cur.rowcount
        db_conn.commit()
        log_ts = datetime.datetime.now().strftime("%H:%M:%S")
        click.echo(f"[{log_ts}] PVVX backfill for {label}: {inserted} rows inserted ({len(in_window)} in window, {len(records)} total)")

    async def process_stats_loop():
        """Once per minute, record this process's CPU and memory usage."""
        import psutil
        proc = psutil.Process()
        proc.cpu_percent()  # first call establishes baseline; returns 0
        while True:
            await asyncio.sleep(60)
            if not conn:
                continue
            ts = datetime.datetime.now().replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
            cpu = proc.cpu_percent()  # % since last call, non-blocking
            mem = proc.memory_info().rss / 1024 / 1024
            conn.execute(
                "INSERT OR REPLACE INTO process_stats (ts, cpu_percent, mem_mb) VALUES (?,?,?)",
                (ts, round(cpu, 1), round(mem, 1)),
            )
            conn.commit()

    async def db_size_loop():
        """Every 5 minutes, record the allocated size of each table in the database via dbstat."""
        while True:
            await asyncio.sleep(300)
            if not conn:
                continue
            ts = datetime.datetime.now().replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
            rows = conn.execute("""
                SELECT d.name, SUM(d.pgsize)
                FROM dbstat d
                JOIN sqlite_master m ON m.name = d.name AND m.type = 'table'
                GROUP BY d.name
            """).fetchall()
            for name, size in rows:
                conn.execute(
                    "INSERT OR REPLACE INTO db_size_readings (ts, name, bytes) VALUES (?,?,?)",
                    (ts, name, size),
                )
            conn.commit()

    async def gas_price_loop():
        """Once a day, fetch gas prices for every station inside the gas area."""
        while True:
            await asyncio.sleep(60)
            if not conn:
                continue
            try:
                if not _gas.daily_fetch_due(conn):
                    await asyncio.sleep(3540)
                    continue
                result = await asyncio.to_thread(_gas.run_fetch, db)
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] Gas prices: {result['n_stations']} stations, "
                           f"{result['n_prices']} prices ({result['n_requests']} API requests)")
                if result.get("warning"):
                    click.echo(f"[{ts}] Gas prices warning: {result['warning']}")
            except Exception as e:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] Gas price fetch failed: {e}")
            await asyncio.sleep(3540)

    async def softener_salt_loop():
        """Every hour, push a reminder if it's time to add water softener salt, or to
        check its level (every 30 days)."""
        from smart_home import softener as _softener
        while True:
            await asyncio.sleep(90)
            if conn:
                try:
                    def _check():
                        c = open_db(db)
                        try:
                            return [r for r in (_softener.check_reminder(c),
                                                _softener.check_level_reminder(c)) if r]
                        finally:
                            c.close()
                    for result in await asyncio.to_thread(_check):
                        ts = datetime.datetime.now().strftime("%H:%M:%S")
                        click.echo(f"[{ts}] Softener salt: {result}")
                except Exception as e:
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(f"[{ts}] Softener salt reminder check failed: {e}")
            await asyncio.sleep(3510)

    async def solar_loop():
        """Every minute, read the Enphase gateway (once it's set up on /solar).
        The config is re-read each time, so setting it up needs no restart."""
        from smart_home import enphase as _enphase
        n = 0
        last_err = None
        GAP_CHECK_POLLS = 30  # ~half an hour
        gap_waiting = set()  # gaps already reported as waiting, so it's said once
        while True:
            cfg = _enphase.load_config()
            if cfg and cfg.get("token") and conn:
                def _poll(with_inv):
                    c = open_db(db)
                    try:
                        try:
                            return _enphase.poll(c, cfg, with_inv)[0]
                        except Exception as e:
                            _enphase.record_error(c, str(e))
                            raise
                    finally:
                        c.close()
                try:
                    await asyncio.to_thread(_poll, n % _enphase.INVERTER_EVERY == 0)
                    if last_err:
                        click.echo(f"[{datetime.datetime.now():%H:%M:%S}] Solar: polling again")
                    last_err = None
                    n += 1
                except Exception as e:
                    if str(e) != last_err:  # don't repeat the same failure every minute
                        click.echo(f"[{datetime.datetime.now():%H:%M:%S}] Solar poll failed: {e}")
                    last_err = str(e)
                # Fill gaps in the readings (gateway/network/monitor down) from
                # Enlighten, every GAP_CHECK_POLLS polls while there are any.
                if not last_err and cfg.get("password") and n % GAP_CHECK_POLLS == 1:
                    def _fill():
                        c = open_db(db)
                        try:
                            if not _enphase.find_gaps(c):
                                return []
                            try:
                                done = _enphase.fill_gaps(c, cfg)
                            except Exception as e:
                                _enphase.record_gap_error(c, str(e))
                                raise
                            _enphase.record_gap_error(c, None)
                            return done
                        finally:
                            c.close()
                    try:
                        for g in await asyncio.to_thread(_fill):
                            msg = (f"waiting ({g['waiting']})" if "waiting" in g
                                   else f"filled with {g['n_rows']} Enlighten readings, {g['kwh']} kWh")
                            if "waiting" not in g or g["start"] not in gap_waiting:
                                click.echo(f"[{datetime.datetime.now():%H:%M:%S}] Solar gap "
                                           f"{g['start']} to {g['end']}: {msg}")
                            if "waiting" in g:
                                gap_waiting.add(g["start"])
                    except Exception as e:
                        click.echo(f"[{datetime.datetime.now():%H:%M:%S}] Solar gap fill failed: {e}")
            await asyncio.sleep(_enphase.POLL_SECONDS)

    async def gmail_bill_loop():
        """Every hour, read new bill emails from Gmail (if it's connected)."""
        from smart_home import gmail as _gmail
        while True:
            await asyncio.sleep(120)
            if not conn:
                continue
            try:
                if not _gmail.check_due(conn):
                    continue
                result = await asyncio.to_thread(_gmail.check, db)
                if result["n_new"]:
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(f"[{ts}] Bill emails: {result['n_new']} new, {result['n_imported']} added, "
                               f"{result['n_errors']} failed")
            except Exception as e:
                # Also recorded in email_bill_checks and shown on /utilities
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] Bill email check failed: {e}")

    async def email_archive_loop():
        """Keep the local copy of the Gmail mailbox up to date (if Gmail is connected)."""
        from smart_home import email_archive as _archive
        while True:
            await asyncio.sleep(60)
            if not conn:
                continue
            try:
                if await asyncio.to_thread(_archive.sync_due, db):
                    _archive.sync_in_background(db)
            except Exception as e:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] Email archive check failed: {e}")

    BLE_STALL_THRESHOLD = datetime.timedelta(minutes=10)

    async def ble_watchdog_loop():
        """Detect a BLE scanner that's silently stopped receiving advertisements.

        Bleak subscribes to BlueZ over D-Bus; if the adapter is torn down and
        recreated out from under it (e.g. a USB reset of the Bluetooth dongle),
        the subscription goes dead with no exception raised — the process keeps
        running but never sees another advertisement. Exit non-zero so systemd
        (Restart=on-failure) restarts the process and re-attaches to the live
        adapter, which is the only thing that actually recovers from this.
        """
        while True:
            await asyncio.sleep(60)
            if not ble_scanning["on"]:
                continue  # no adapter: the scanner retries by itself, restarting won't help
            stale_for = datetime.datetime.now() - last_ble_activity["ts"]
            if stale_for > BLE_STALL_THRESHOLD:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(
                    f"[{ts}] BLE watchdog: no advertisements seen in "
                    f"{stale_for.total_seconds():.0f}s (threshold "
                    f"{BLE_STALL_THRESHOLD.total_seconds():.0f}s) — scanner appears "
                    f"stalled, restarting process"
                )
                os._exit(1)

    async def snapshot_loop():
        """Once per minute, write the latest reading for every sensor to the DB
        using a single shared timestamp so all readings align in the database."""
        nonlocal _last_record_check_hour
        while True:
            await asyncio.sleep(60)
            if not conn or not latest_reading:
                continue
            now_dt = datetime.datetime.now()
            ts = now_dt.replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
            for addr, reading in list(latest_reading.items()):
                last = last_seen.get(addr)
                # For BLE sensors (tracked via last_seen), write NULL if not recently broadcasting.
                # For polled sensors (HA, Ecobee — no last_seen entry), always write the reading.
                if last is not None and (now_dt - last).total_seconds() >= 70:
                    if reading.label:
                        conn.execute(
                            "INSERT OR IGNORE INTO readings (ts, address, label, temp_f, humidity) VALUES (?,?,?,NULL,NULL)",
                            (ts, reading.address, reading.label),
                        )
                else:
                    conn.execute(
                        "INSERT OR IGNORE INTO readings (ts, address, label, temp_f, humidity, rssi, battery, raw_reading) VALUES (?,?,?,?,?,?,?,?)",
                        (ts, reading.address, reading.label, reading.temp_f, reading.humidity, reading.rssi, reading.battery, reading.raw_reading),
                    )
                    if reading.label and reading.rssi is not None:
                        conn.execute(
                            "INSERT OR REPLACE INTO ble_rssi (label, address, rssi, ts) VALUES (?,?,?,?)",
                            (reading.label, reading.address, reading.rssi, ts),
                        )
            # Null readings for labeled sensors that didn't report this cycle
            for addr, label in label_map.items():
                if label and addr not in latest_reading:
                    conn.execute(
                        "INSERT OR IGNORE INTO readings (ts, address, label, temp_f, humidity) VALUES (?,?,?,NULL,NULL)",
                        (ts, addr, label),
                    )
            # The site's "outside-shade" is derived: the lowest of the outside-shade-* probes
            # (from the probe rows stored for this minute, relay-delivered ones included)
            write_outside_shade(conn, ts, shade_probe_labels(label_map))
            # Evaluate sensor events for every labeled sensor
            log_ts = now_dt.strftime("%H:%M:%S")
            for addr, label in label_map.items():
                if not label:
                    continue
                last = last_seen.get(addr)
                recently_seen = last is not None and (now_dt - last).total_seconds() < 70

                if recently_seen:
                    # Sensor came back online after being offline
                    if addr in sensor_offline_alerted:
                        sensor_offline_alerted.discard(addr)
                        offline_row = conn.execute(
                            "SELECT ts FROM temperature_events WHERE event_type='sensor_offline' AND details=? ORDER BY ts DESC LIMIT 1",
                            (label,),
                        ).fetchone()
                        if offline_row:
                            offline_dt = datetime.datetime.strptime(offline_row[0], "%Y-%m-%d %H:%M:%S")
                            secs = int((now_dt - offline_dt).total_seconds())
                            hrs, rem = divmod(secs, 3600)
                            m = rem // 60
                            duration = f"{hrs}h {m}m" if hrs else f"{m}m"
                            online_details = f"{label} — offline for {duration}"
                        else:
                            online_details = label
                        conn.execute(
                            "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                            (ts, "sensor_online", None, online_details),
                        )
                        if label not in _alert_config.get_suppressed_offline():
                            _push.send_notification(title="Sensor Online", body=f"{label} is back online")
                        click.echo(f"[{log_ts}] Sensor back online: {label}")
                        # Backfill PVVX history for the offline period
                        if addr in pvvx_addresses and offline_row:
                            asyncio.get_running_loop().create_task(
                                _backfill_pvvx(conn, addr, label, offline_dt, now_dt)
                            )
                    # Battery check
                    reading = latest_reading.get(addr)
                    if reading and reading.battery is not None:
                        if reading.battery < 20 and label not in battery_low_alerted:
                            battery_low_alerted.add(label)
                            conn.execute(
                                "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                                (ts, "battery_low", reading.battery, f"{label} battery at {reading.battery}%"),
                            )
                            _push.send_notification(title="Battery Low", body=f"{label} battery is at {reading.battery}%")
                            click.echo(f"[{log_ts}] Battery low: {label} at {reading.battery}%")
                        elif reading.battery >= 30:
                            battery_low_alerted.discard(label)
                else:
                    # Sensor offline — fire once per episode, but only after 5 minutes missing
                    if last is not None and addr not in sensor_offline_alerted:
                        if (now_dt - last).total_seconds() >= 300:
                            sensor_offline_alerted.add(addr)
                            conn.execute(
                                "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                                (ts, "sensor_offline", None, label),
                            )
                            if label not in _alert_config.get_suppressed_offline():
                                _push.send_notification(title="Sensor Offline", body=f"{label} has stopped responding")
                            click.echo(f"[{log_ts}] Sensor offline: {label}")

            # Check water chemistry device connectivity
            POOL_OFFLINE_THRESHOLD = datetime.timedelta(minutes=10)

            # Relay pools are not updated by _yc01_persistent_loop — refresh from DB.
            for pool_lbl in _relay_pool_labels:
                row = conn.execute(
                    "SELECT ts FROM pool_readings WHERE label=? ORDER BY ts DESC LIMIT 1",
                    (pool_lbl,),
                ).fetchone()
                if row:
                    pool_last_reading[pool_lbl] = datetime.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")

            for pool_label in list(pool_config.values()):
                if pool_label in _relay_pool_labels:
                    continue  # events fired immediately by web.py on each relay POST
                last = pool_last_reading.get(pool_label)
                if last is None:
                    continue
                if pool_label in pool_offline_alerted:
                    if (now_dt - last) < POOL_OFFLINE_THRESHOLD:
                        pool_offline_alerted.discard(pool_label)
                        offline_row = conn.execute(
                            "SELECT ts FROM temperature_events WHERE event_type='sensor_offline' AND details=? ORDER BY ts DESC LIMIT 1",
                            (pool_label,),
                        ).fetchone()
                        if offline_row:
                            offline_dt = datetime.datetime.strptime(offline_row[0], "%Y-%m-%d %H:%M:%S")
                            secs = int((now_dt - offline_dt).total_seconds())
                            hrs, rem = divmod(secs, 3600)
                            m = rem // 60
                            duration = f"{hrs}h {m}m" if hrs else f"{m}m"
                            online_details = f"{pool_label} — offline for {duration}"
                        else:
                            online_details = pool_label
                        conn.execute(
                            "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                            (ts, "sensor_online", None, online_details),
                        )
                        if pool_label not in _alert_config.get_suppressed_offline():
                            _push.send_notification(title="BLE-YC01 Online", body=f"{pool_label} is back online")
                        click.echo(f"[{log_ts}] BLE-YC01 back online: {pool_label}")
                else:
                    if (now_dt - last) >= POOL_OFFLINE_THRESHOLD:
                        pool_offline_alerted.add(pool_label)
                        conn.execute(
                            "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                            (ts, "sensor_offline", None, pool_label),
                        )
                        if pool_label not in _alert_config.get_suppressed_offline():
                            _push.send_notification(title="BLE-YC01 Offline", body=f"{pool_label} has stopped responding")
                        click.echo(f"[{log_ts}] BLE-YC01 offline: {pool_label}")

            conn.commit()
            n = len(latest_reading)
            click.echo(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Snapshot written: {n} sensor(s) at {ts}")

            # Check for hourly temperature/humidity records — once per hour only
            now_hour = datetime.datetime.now().hour
            if now_hour == _last_record_check_hour:
                continue
            _last_record_check_hour = now_hour
            h_str = f"{now_hour % 12 or 12}{'AM' if now_hour < 12 else 'PM'}"

            # Battery replacements: a sensor's battery level jumping up
            try:
                from smart_home import batteries as _batteries
                for ins in _batteries.detect(conn, {a: l for a, l in label_map.items() if l}):
                    details = f"{ins['label']} battery {ins['before_pct']}% → {ins['after_pct']}%"
                    conn.execute(
                        "INSERT OR IGNORE INTO temperature_events (ts, event_type, value, details) VALUES (?,?,?,?)",
                        (ins["installed_ts"], "battery_replaced", ins["after_pct"], details),
                    )
                    conn.commit()
                    _push.send_notification(
                        title="Battery replaced",
                        body=f"{details}. Pick which battery went in on the Sensor Battery Life page.",
                    )
                    click.echo(f"[{log_ts}] Battery replacement detected: {details} at {ins['installed_ts']}")
            except Exception as e:
                click.echo(f"[{log_ts}] Battery replacement check failed: {e}")

            def _check_record(label_key: str, temp: float | None, humi: float | None) -> None:
                if label_key not in labels_with_enough_data:
                    return
                display = {
                    "__inside_avg__": "Inside Average",
                    "__in_out_diff__": "In/Out Diff",
                }.get(label_key, label_key)
                rec = hourly_records.setdefault(label_key, {}).setdefault(now_hour, {
                    "temp_max": None, "temp_min": None,
                    "humi_max": None, "humi_min": None,
                })
                if temp is not None:
                    if rec["temp_max"] is None or temp > rec["temp_max"]:
                        old = rec["temp_max"]
                        rec["temp_max"] = temp
                        if old is not None:
                            _push.send_notification(
                                title=f"Hourly record: {display}",
                                body=f"New {h_str} high temp: {temp:.1f}°F (was {old:.1f}°F)",
                            )
                            click.echo(f"[{log_ts}] Record {h_str} high temp for {label_key}: {temp:.1f}°F")
                    if rec["temp_min"] is None or temp < rec["temp_min"]:
                        old = rec["temp_min"]
                        rec["temp_min"] = temp
                        if old is not None:
                            _push.send_notification(
                                title=f"Hourly record: {display}",
                                body=f"New {h_str} low temp: {temp:.1f}°F (was {old:.1f}°F)",
                            )
                            click.echo(f"[{log_ts}] Record {h_str} low temp for {label_key}: {temp:.1f}°F")
                if humi is not None:
                    if rec["humi_max"] is None or humi > rec["humi_max"]:
                        old = rec["humi_max"]
                        rec["humi_max"] = humi
                        if old is not None:
                            _push.send_notification(
                                title=f"Hourly record: {display}",
                                body=f"New {h_str} high humidity: {humi:.1f}% (was {old:.1f}%)",
                            )
                            click.echo(f"[{log_ts}] Record {h_str} high humidity for {label_key}: {humi:.1f}%")
                    if rec["humi_min"] is None or humi < rec["humi_min"]:
                        old = rec["humi_min"]
                        rec["humi_min"] = humi
                        if old is not None:
                            _push.send_notification(
                                title=f"Hourly record: {display}",
                                body=f"New {h_str} low humidity: {humi:.1f}% (was {old:.1f}%)",
                            )
                            click.echo(f"[{log_ts}] Record {h_str} low humidity for {label_key}: {humi:.1f}%")

            for addr, reading in list(latest_reading.items()):
                lbl = label_map.get(addr)
                if lbl:
                    _check_record(lbl, reading.temp_f, reading.humidity)

            inside_temps = [r.temp_f for r in latest_reading.values()
                            if r.label and "inside" in r.label and r.temp_f is not None]
            inside_humis = [r.humidity for r in latest_reading.values()
                            if r.label and "inside" in r.label and r.humidity is not None]
            if inside_temps:
                _check_record(
                    "__inside_avg__",
                    sum(inside_temps) / len(inside_temps),
                    sum(inside_humis) / len(inside_humis) if inside_humis else None,
                )

            shade = _outside_shade_min(now_dt)
            if shade is not None:
                _check_record(OUTSIDE_SHADE_LABEL, shade[0], shade[1])
            if inside_temps and shade is not None:
                diff = sum(inside_temps) / len(inside_temps) - shade[0]
                _check_record("__in_out_diff__", diff, None)

    from smart_home import ecobee as _ecobee
    from smart_home import homeassistant as _ha
    ecobee_cfg = _ecobee.load_config()
    ha_cfg = _ha.load_config()

    async def poll_homeassistant_loop():
        label = ha_cfg.get("label", "home-assistant")
        click.echo(f"Home Assistant thermostat configured: {label}")
        POLL_INTERVAL = 180
        while True:
            try:
                reading = _ha.fetch_reading(ha_cfg)
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] {reading}")
                latest_reading[reading.address] = reading
            except Exception as e:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] Home Assistant poll failed: {e}")
            await asyncio.sleep(POLL_INTERVAL)

    async def poll_ecobee_loop():
        nonlocal ecobee_cfg
        label = ecobee_cfg.get("label", "ecobee")
        click.echo(f"Ecobee thermostat configured: {label}")
        POLL_INTERVAL = 180  # 3 minutes — matches Ecobee's runtime update frequency
        while True:
            try:
                reading, ecobee_cfg = _ecobee.fetch_reading(ecobee_cfg)
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] {reading}")
                latest_reading[reading.address] = reading
            except Exception as e:
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                click.echo(f"[{ts}] Ecobee poll failed: {e}")
            await asyncio.sleep(POLL_INTERVAL)

    from smart_home.events import detect_and_insert_events

    async def check_events_loop():
        """After each snapshot cycle, scan for parity crossing events."""
        await asyncio.sleep(65)  # let the first snapshot settle
        while True:
            if conn:
                try:
                    # Prune buffer entries older than 60 seconds
                    cutoff = datetime.datetime.now().timestamp() - 60.0
                    for lbl in list(high_res_buffer):
                        high_res_buffer[lbl] = [
                            (t, v) for t, v in high_res_buffer[lbl] if t >= cutoff
                        ]
                    n = detect_and_insert_events(conn, high_res_buffer)
                    if n:
                        ts = datetime.datetime.now().strftime("%H:%M:%S")
                        click.echo(f"[{ts}] Temperature event(s) detected: {n}")
                except Exception as e:
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(f"[{ts}] Event check failed: {e}")
            await asyncio.sleep(60)

    garages_cfg = _garage.load_config()
    _door_states: dict[str, bool | None] = {}  # name -> door_closed (True=closed, False=open)
    _door_opened_at: dict[str, datetime.datetime] = {}   # name -> when door transitioned to open
    _door_open_alerted_at: dict[str, datetime.datetime] = {}  # name -> last "still open" alert sent
    if conn:
        for g in garages_cfg:
            row = conn.execute(
                "SELECT state FROM garage_events WHERE name=? ORDER BY ts DESC LIMIT 1",
                (g["name"],),
            ).fetchone()
            if row:
                _door_states[g["name"]] = (row[0] == "closed")

    async def garage_door_loop():
        """Poll Shelly garage doors every 15s; log open/closed transitions to garage_events."""
        if not garages_cfg or not conn:
            return
        while True:
            now = datetime.datetime.now()
            ts = now.strftime("%Y-%m-%d %H:%M:%S")
            log_ts = now.strftime("%H:%M:%S")
            for g in garages_cfg:
                name = g["name"]
                try:
                    status = _garage.get_status(g["ip"])
                    door_closed = status.get("door_closed")
                    if door_closed is None:
                        continue
                    prev = _door_states.get(name)
                    if prev != door_closed:
                        _door_states[name] = door_closed
                        state_str = "closed" if door_closed else "open"
                        conn.execute(
                            "INSERT INTO garage_events (ts, name, state) VALUES (?,?,?)",
                            (ts, name, state_str),
                        )
                        conn.commit()
                        click.echo(f"[{log_ts}] Garage '{name}': {state_str}")
                        if door_closed is False:
                            _door_opened_at[name] = now
                            _door_open_alerted_at.pop(name, None)
                            # Toggle the presence-tracking window for auto doors:
                            # first open after idle = likely departure, start
                            # tracking; the next open (after an auto-close) =
                            # the return, stop tracking.
                            if g.get("auto"):
                                if name in _ping_active_doors:
                                    _ping_active_doors.discard(name)
                                    click.echo(f"[{log_ts}] Presence tracking stopped — '{name}' reopened")
                                else:
                                    _ping_active_doors.add(name)
                                    _seed_presence_tracking(g.get("presence_device"))
                                    click.echo(f"[{log_ts}] Presence tracking started — '{name}' opened")
                        else:
                            _door_opened_at.pop(name, None)
                            _door_open_alerted_at.pop(name, None)

                    # Hourly "still open" alert after the door has been open > 1 hour
                    if _door_states.get(name) is False and name in _door_opened_at:
                        open_duration = now - _door_opened_at[name]
                        if open_duration >= datetime.timedelta(hours=1):
                            last_alert = _door_open_alerted_at.get(name)
                            if last_alert is None or (now - last_alert) >= datetime.timedelta(hours=1):
                                hours_open = int(open_duration.total_seconds() // 3600)
                                _push.send_notification(
                                    title="Garage door still open",
                                    body=f"'{name}' has been open for {hours_open} hour{'s' if hours_open != 1 else ''}",
                                )
                                _door_open_alerted_at[name] = now
                                click.echo(f"[{log_ts}] Sent open-door alert for '{name}' ({hours_open}h open)")
                except Exception as e:
                    click.echo(f"[{log_ts}] Garage poll failed for '{name}': {e}")
            await asyncio.sleep(15)

    cameras_cfg = _camera.load_config()
    # In-zone motion detection was removed (too many false positives); presence
    # of a vehicle is handled by the separate smart-home-vehicles service. The
    # camera's zones remain (edited in the UI) and are used there. Here we only
    # apply any saved image flip and poll vitals.
    for cam in cameras_cfg:
        if cam.get("flipped"):
            import httpx as _httpx_cam
            base = cam["url"].rstrip("/")
            try:
                _httpx_cam.get(f"{base}/control?var=vflip&val=1", timeout=3)
                _httpx_cam.get(f"{base}/control?var=hmirror&val=1", timeout=3)
                click.echo(f"  Applied flip to {cam['name']}")
            except Exception as e:
                click.echo(f"  Could not apply flip to {cam['name']}: {e}")

    async def camera_vitals_loop():
        """Poll each camera's /vitals endpoint every 60s and store in camera_vitals."""
        import httpx as _httpx
        await asyncio.sleep(5)  # let things settle on startup
        while True:
            for cam in cameras_cfg:
                url = cam.get("url", "").rstrip("/") + "/vitals"
                try:
                    def _fetch(u=url):
                        r = _httpx.get(u, timeout=5.0)
                        r.raise_for_status()
                        return r.json()
                    data = await asyncio.get_event_loop().run_in_executor(None, _fetch)
                    temp_c      = data.get("temperature_c")
                    wifi_rssi   = data.get("wifi_rssi_dbm")
                    free_heap   = data.get("free_heap_kb")
                    uptime_s    = data.get("uptime_s")
                    psram_total = data.get("psram_total_kb")
                    frame_age   = data.get("frame_age_s")      # RTSP-adapter cams
                    ffmpeg_rst  = data.get("ffmpeg_restarts")  # RTSP-adapter cams
                    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    log_ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(f"[{log_ts}] Camera vitals {cam['name']}: {temp_c}°C  RSSI={wifi_rssi}dBm  heap={free_heap}KB  uptime={uptime_s}s  psram={psram_total}KB  frame_age={frame_age}s  ffmpeg_restarts={ffmpeg_rst}")
                    if conn:
                        conn.execute(
                            "INSERT INTO camera_vitals (ts, camera, temp_c, wifi_rssi, free_heap_kb, uptime_s, psram_total_kb, frame_age_s, ffmpeg_restarts) VALUES (?,?,?,?,?,?,?,?,?)",
                            (ts, cam["name"], temp_c, wifi_rssi, free_heap, uptime_s, psram_total, frame_age, ffmpeg_rst),
                        )
                        conn.commit()
                except Exception as e:
                    log_ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(f"[{log_ts}] Camera vitals {cam['name']} error: {e}")
            await asyncio.sleep(60)

    plugs_cfg = _smart_plug.load_config()

    async def poll_smart_plugs_loop():
        POLL_INTERVAL = 30
        for p in plugs_cfg:
            click.echo(f"Smart plug configured: {p['name']} ({p['device']}) at {p['ip']}")
        while True:
            thresholds = _smart_plug.load_thresholds()
            for p in plugs_cfg:
                try:
                    loop = asyncio.get_running_loop()
                    reading = await loop.run_in_executor(None, _smart_plug.fetch_reading, p["ip"])
                    threshold = thresholds.get(p["device"], 0)
                    w = reading.get("watts_calc") if reading.get("watts_calc") is not None else (reading.get("watts") or 0)
                    reading["is_on"] = w > threshold
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(
                        f"[{ts}] Plug '{p['name']}' ({p['device']}): "
                        f"{reading['watts']}W  {reading['volts']}V  {reading['amps']}A  "
                        f"pf={reading['power_factor']}  total={reading['energy_wh']}Wh"
                    )
                    if conn:
                        insert_plug_reading(
                            conn, p["device"], p.get("ip"),
                            reading["watts"], reading["volts"], reading["amps"],
                            reading["energy_wh"], reading["power_factor"], reading["is_on"],
                            reading["today_kwh"], reading["yesterday_kwh"],
                            reading.get("watts_calc"),
                        )
                except Exception as e:
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    click.echo(f"[{ts}] Plug poll failed for '{p['name']}': {e}")
            await asyncio.sleep(POLL_INTERVAL)

    # ────────────────────────────────────────────────────────────────────────

    click.echo("Monitoring BLE devices... (Ctrl+C to stop)")
    try:
        extra = [snapshot_loop(), check_events_loop(), process_stats_loop(), garage_door_loop(), db_size_loop(), gas_price_loop(), gmail_bill_loop(), softener_salt_loop(), solar_loop(), email_archive_loop(), check_iphone_network(), check_iphone_bluetooth(), check_iphone_presence(), ble_watchdog_loop()]
        if cameras_cfg:
            extra.append(camera_vitals_loop())
        if ecobee_cfg:
            extra.append(poll_ecobee_loop())
        if ha_cfg:
            extra.append(poll_homeassistant_loop())
        if plugs_cfg:
            extra.append(poll_smart_plugs_loop())
        for m in _pool.load_config():
            extra.append(_yc01_persistent_loop(m["address"], m.get("label", m["address"])))
        asyncio.run(scan(
            on_reading,
            duration=duration,
            verbose=verbose,
            on_device=on_device,
            extra_tasks=extra,
            scanner_ref=scanner_ref,
            on_status=on_ble_status,
        ))
    except KeyboardInterrupt:
        click.echo(f"\nDone. Saw {len(seen)} device(s).")


@main.command()
@click.option("--host", default="0.0.0.0", show_default=True, help="Bind address.")
@click.option("--port", default=5000, show_default=True, help="Port to listen on.")
@click.option("--db", default=DEFAULT_DB, show_default=True,
              help="SQLite database path.")
@click.option("--debug", is_flag=True, hidden=True)
def serve(host, port, db, debug):
    """Run the HTTP API server.

    Endpoints:\n
      GET /api/current           — latest reading per sensor\n
      GET /api/history           — historical readings\n
        ?label=inside            — filter by label\n
        ?start=2026-01-01        — earliest timestamp\n
        ?end=2026-03-12          — latest timestamp\n
        ?limit=1000              — max rows (default 1000, max 10000)
    """
    from smart_home.web import run
    click.echo(f"Serving on http://{host}:{port}  (db: {db})")
    run(db_path=db, host=host, port=port, debug=debug)


@main.command()
@click.option("--timeout", "-t", type=float, default=30.0,
              help="Seconds to scan (default: 30).")
@click.option("--verbose", "-v", is_flag=True, help="Show raw advertisement data.")
def scan_once(timeout, verbose):
    """Scan for a fixed duration and print all devices found."""
    label_map = _labels.load()
    readings: dict[str, object] = {}

    def on_reading(reading):
        reading.label = label_map.get(reading.address)
        readings[reading.address] = reading

    click.echo(f"Scanning for {timeout}s...")
    try:
        asyncio.run(scan(on_reading, duration=timeout, verbose=verbose))
    except KeyboardInterrupt:
        pass

    if not readings:
        click.echo("No Govee H5074 devices found.")
    else:
        click.echo(f"\nFound {len(readings)} device(s):")
        for r in readings.values():
            click.echo(f"  {r}")


@main.command("gatt-dump")
@click.argument("sensor", required=False)
@click.option("--mac-address", "-m", default=None, help="Connect by MAC address directly.")
def gatt_dump(sensor, mac_address):
    """Dump all GATT services for a sensor.

    SENSOR can be a label name (e.g. 'outside-shade-east') or a MAC address.
    Use --mac-address to force MAC address lookup.\n
    Examples:\n
      smart-home gatt-dump outside-shade-east\n
      smart-home gatt-dump --mac-address A4:C1:38:F6:DD:80
    """
    if mac_address:
        address = mac_address
    elif sensor:
        label_map = _labels.load()
        # Check if it looks like a MAC address
        if len(sensor) == 17 and sensor.count(":") == 5:
            address = sensor
        else:
            # Look up by label
            match = next(
                (addr for addr, lbl in label_map.items() if lbl.lower() == sensor.lower()),
                None,
            )
            if match is None:
                click.echo(f"No sensor found with label {sensor!r}.")
                click.echo("Known labels: " + ", ".join(sorted(label_map.values())))
                return
            address = match
            click.echo(f"Resolved {sensor!r} → {address}")
    else:
        click.echo("Provide a sensor label or --mac-address. Known labels:")
        label_map = _labels.load()
        for addr, lbl in sorted(label_map.items(), key=lambda x: x[1]):
            click.echo(f"  {lbl}  ({addr})")
        return
    asyncio.run(dump_gatt(address))


@main.command("pvvx-history")
@click.argument("sensor")
@click.option("--count", "-n", type=int, default=20, help="Number of most-recent records to show (default: 20). 0 = all.")
@click.option("--verbose", "-v", is_flag=True, help="Show raw BLE communication details.")
def pvvx_history(sensor, count, verbose):
    """Read and display PVVX internal history for a sensor.

    SENSOR can be a label name (e.g. 'outside-shade-east') or a MAC address.
    Shows timestamps and the interval between records so you can verify
    the sensor's snapshot frequency.
    """
    label_map = _labels.load()
    if len(sensor) == 17 and sensor.count(":") == 5:
        address = sensor.upper()
        label = label_map.get(address, address)
    else:
        match = next(
            (addr for addr, lbl in label_map.items() if lbl.lower() == sensor.lower()),
            None,
        )
        if match is None:
            click.echo(f"No sensor found with label {sensor!r}.")
            click.echo("Known labels: " + ", ".join(sorted(label_map.values())))
            return
        address = match
        label = sensor
        click.echo(f"Resolved {sensor!r} → {address}")

    import subprocess as _sp

    # Stop the monitor service if it's running (it holds the BLE adapter)
    svc_was_running = _sp.run(
        ["sudo", "-n", "systemctl", "is-active", "--quiet", "smart-home.service"]
    ).returncode == 0
    if svc_was_running:
        click.echo("Stopping smart-home.service...")
        _sp.run(["sudo", "-n", "systemctl", "stop", "smart-home.service"], check=True)

    try:
        click.echo(f"Reading PVVX history for {label} ({address})...")
        records = asyncio.run(_pvvx.read_pvvx_history(address, verbose=verbose))
    finally:
        if svc_was_running:
            click.echo("Restarting smart-home.service...")
            _sp.run(["sudo", "-n", "systemctl", "start", "smart-home.service"])

    if not records:
        click.echo("No history records returned (sensor not found or not PVVX firmware).")
        return

    # Sort by timestamp
    records.sort(key=lambda r: r["ts"])

    click.echo(f"Total records in sensor: {len(records)}")
    click.echo(f"Oldest: {records[0]['ts']}   Newest: {records[-1]['ts']}")
    click.echo()

    # Show the requested tail (most recent)
    subset = records if count == 0 else records[-count:]
    import datetime as _dt
    prev_ts = None
    click.echo(f"{'Timestamp':<22}  {'Temp':>7}  {'Hum':>6}  {'Vbat':>7}  {'Interval':>10}")
    click.echo("-" * 63)
    for r in subset:
        ts_dt = _dt.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S")
        if prev_ts is not None:
            gap = int((ts_dt - prev_ts).total_seconds())
            interval = f"{gap}s"
        else:
            interval = "—"
        temp_f = r["temp_c"] * 9 / 5 + 32
        click.echo(f"{r['ts']:<22}  {temp_f:>6.1f}F  {r['humidity']:>5.1f}%  {r['vbat_mv']:>5}mV  {interval:>10}")
        prev_ts = ts_dt


@main.command("backfill")
@click.option("--start", default=None, help="Gap start timestamp (e.g. '2026-04-17 17:45:00'). Auto-detected if omitted.")
@click.option("--end",   default=None, help="Gap end timestamp. Auto-detected if omitted.")
@click.option("--db", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
def backfill(start, end, db):
    """Pull stored history from PVVX sensors and fill a gap in the database.

    Automatically detects the largest gap in readings for each PVVX sensor
    and fetches its on-device history to fill it in. Govee sensors (H5074)
    do not store history on-device; use 'smart-home import' with a Govee
    app export for those.

    The monitor service is stopped during the BLE connection and restarted
    afterwards.
    """
    import subprocess as _sp

    conn = open_db(db)
    label_map  = _labels.load()
    pvvx_addrs = _pvvx.load_addresses()

    # Build list of PVVX sensors that have a label
    pvvx_sensors = [
        (addr, lbl)
        for addr, lbl in label_map.items()
        if addr.upper() in pvvx_addrs
    ]

    if not pvvx_sensors:
        click.echo("No PVVX sensors registered. Run 'smart-home mark-pvvx <address>' first.")
        conn.close()
        return

    # Auto-detect gap per sensor (largest contiguous run of missing minutes)
    def detect_gap(label):
        rows = conn.execute(
            "SELECT ts FROM readings WHERE label=? ORDER BY ts DESC LIMIT 2000",
            (label,),
        ).fetchall()
        if len(rows) < 2:
            return None, None
        # Walk from newest backwards looking for a jump > 5 minutes
        for i in range(len(rows) - 1):
            newer = datetime.datetime.strptime(rows[i][0],   "%Y-%m-%d %H:%M:%S")
            older = datetime.datetime.strptime(rows[i+1][0], "%Y-%m-%d %H:%M:%S")
            gap_minutes = (newer - older).total_seconds() / 60
            if gap_minutes > 5:
                return older, newer
        return None, None

    svc_was_running = _sp.run(
        ["sudo", "-n", "systemctl", "is-active", "--quiet", "smart-home.service"]
    ).returncode == 0
    if svc_was_running:
        click.echo("Stopping smart-home.service for BLE access...")
        _sp.run(["sudo", "-n", "systemctl", "stop", "smart-home.service"], check=True)

    total_inserted = 0
    try:
        for addr, label in pvvx_sensors:
            # Determine gap window
            if start and end:
                gap_start = datetime.datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
                gap_end   = datetime.datetime.strptime(end,   "%Y-%m-%d %H:%M:%S")
            else:
                gap_start, gap_end = detect_gap(label)
                if gap_start is None:
                    click.echo(f"{label}: no gap detected, skipping.")
                    continue
                click.echo(f"{label}: detected gap {gap_start} → {gap_end} ({int((gap_end-gap_start).total_seconds()/60)} min)")

            click.echo(f"{label} ({addr}): fetching on-device history...")
            records = asyncio.run(_pvvx.read_pvvx_history(addr, count=255, verbose=False))

            if not records:
                click.echo(f"  No records returned — sensor not in range or not PVVX firmware.")
                continue

            records.sort(key=lambda r: r["ts"])
            click.echo(f"  Sensor has {len(records)} records ({records[0]['ts']} → {records[-1]['ts']})")

            start_str = gap_start.strftime("%Y-%m-%d %H:%M:%S")
            end_str   = gap_end.strftime("%Y-%m-%d %H:%M:%S")
            in_window = [r for r in records if start_str <= r["ts"] <= end_str]

            if not in_window:
                click.echo(f"  No records fall within the gap window — sensor may not store that far back.")
                continue

            inserted = 0
            for r in in_window:
                temp_f = round(r["temp_c"] * 9 / 5 + 32, 4)
                cur = conn.execute(
                    "INSERT OR IGNORE INTO readings (ts, address, label, temp_f, humidity) VALUES (?,?,?,?,?)",
                    (r["ts"], addr, label, temp_f, r["humidity"]),
                )
                inserted += cur.rowcount
            conn.commit()
            total_inserted += inserted
            click.echo(f"  Inserted {inserted} rows ({len(in_window)} in window).")

    finally:
        conn.close()
        if svc_was_running:
            click.echo("Restarting smart-home.service...")
            _sp.run(["sudo", "-n", "systemctl", "start", "smart-home.service"])

    click.echo(f"\nDone. Total rows inserted: {total_inserted}")
    if any(lbl for addr, lbl in label_map.items() if addr.upper() not in pvvx_addrs):
        govee = [lbl for addr, lbl in label_map.items() if addr.upper() not in pvvx_addrs]
        click.echo(f"\nNote: {', '.join(govee)} are Govee sensors with no on-device history.")
        click.echo("      Export from the Govee app and use 'smart-home import' to fill their gap.")


@main.command("scan-all")
@click.option("--timeout", "-t", type=float, default=15.0,
              help="Seconds to scan (default: 15).")
def scan_all(timeout):
    """Scan for ALL nearby BLE devices and dump their raw advertisement data.

    Use this to diagnose what your sensors are actually advertising.
    """
    from bleak import BleakScanner

    seen = {}

    def callback(device, adv):
        seen[device.address] = (device, adv)

    async def _run():
        async with BleakScanner(detection_callback=callback):
            await asyncio.sleep(timeout)

    click.echo(f"Scanning all BLE devices for {timeout}s...")
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass

    if not seen:
        click.echo("No BLE devices found. Check that bluetoothd is running and you have permission.")
        return

    label_map = _labels.load()
    supported, unsupported = {}, {}
    for addr, (device, adv) in seen.items():
        name = device.name or adv.local_name or ""
        is_supported = any(name.startswith(p) for _, prefixes in DEVICE_TYPES.values() for p in prefixes)
        (supported if is_supported else unsupported)[addr] = (device, adv)

    def print_device(addr, device, adv, show_label=False):
        name = device.name or adv.local_name or "(no name)"
        label = label_map.get(addr)
        label_str = f"  [{label}]" if label else "  [no label]" if show_label else ""
        click.echo(f"  {addr}  name={name!r}  rssi={adv.rssi}{label_str}")
        if adv.manufacturer_data:
            for cid, data in adv.manufacturer_data.items():
                click.echo(f"    manufacturer[0x{cid:04X}] = {data.hex()}")
        if adv.service_data:
            for uuid, data in adv.service_data.items():
                click.echo(f"    service_data[{uuid}] = {data.hex()}")
        if adv.service_uuids:
            click.echo(f"    service_uuids = {adv.service_uuids}")

    click.echo(f"\n── Supported devices ({len(supported)}) ──────────────────────────")
    if supported:
        for addr, (device, adv) in sorted(supported.items()):
            print_device(addr, device, adv, show_label=True)
    else:
        click.echo("  (none found)")

    click.echo(f"\n── Unsupported devices ({len(unsupported)}) ─────────────────────")
    if unsupported:
        for addr, (device, adv) in sorted(unsupported.items()):
            print_device(addr, device, adv)


@main.command("mark-pvvx")
@click.argument("address")
def mark_pvvx(address):
    """Mark a sensor as already running PVVX firmware.

    Use this if a sensor was flashed before this tracking was added.
    ADDRESS is the MAC address (e.g. A4:C1:38:7C:6F:9D).
    """
    _pvvx.mark_address(address)
    click.echo(f"Marked {address.upper()} as PVVX.")
    click.echo(f"Known PVVX devices: {sorted(_pvvx.load_addresses())}")


@main.command("flash")
@click.argument("address", required=False)
@click.option(
    "--firmware", "-f", "firmware_path", default=None,
    help="Path to a .bin file to flash (default: download latest PVVX from GitHub).",
)
@click.option(
    "--timeout", "-t", type=float, default=40.0,
    help="Seconds to wait for sensor after power-cycle (default: 40).",
)
def flash_device(address, firmware_path, timeout):
    """Flash PVVX custom firmware onto a LYWSD03MMC temperature sensor.

    After flashing, the sensor broadcasts temperature/humidity passively
    (no GATT connection needed) and its BLE name changes to ATC_XXXXXX.
    Existing labels are preserved — the MAC address does not change.

    If ADDRESS is not given, scans for nearby LYWSD03MMC sensors first.
    """
    from smart_home import flasher as _flasher

    label_map = _labels.load()

    # ── 1. Identify the target sensor ────────────────────────────────────────
    if not address:
        click.echo("Scanning for LYWSD03MMC sensors (10s)...")
        found: dict[str, str] = {}

        def _cb(device, adv):
            name = device.name or adv.local_name or ""
            if name.startswith("LYWSD03MMC") and device.address not in found:
                found[device.address] = name

        async def _quick_scan():
            async with BleakScanner(detection_callback=_cb):
                await asyncio.sleep(10.0)

        try:
            asyncio.run(_quick_scan())
        except KeyboardInterrupt:
            pass

        if not found:
            click.echo(
                "No LYWSD03MMC sensors found.\n"
                "  • Make sure the sensor is powered on.\n"
                "  • If it was already flashed with PVVX it will show as ATC_XXXXXX.\n"
                "  • You can pass the MAC address directly: smart-home flash AA:BB:CC:DD:EE:FF"
            )
            return

        items = list(found.items())
        click.echo(f"\nFound {len(items)} sensor(s):\n")
        for i, (addr, name) in enumerate(items, 1):
            lbl = label_map.get(addr, "")
            click.echo(f"  {i}.  {addr}  {name}" + (f"  [{lbl}]" if lbl else ""))

        if len(items) == 1:
            address = items[0][0]
            click.echo(f"\nAuto-selected the only sensor.")
        else:
            idx = click.prompt("\nEnter number to flash", type=int)
            if not 1 <= idx <= len(items):
                click.echo("Invalid choice.")
                return
            address = items[idx - 1][0]

    address = address.upper()
    sensor_label = label_map.get(address, address)
    click.echo(f"\nSensor to flash: {sensor_label} ({address})")

    # ── 2. Load / download firmware ───────────────────────────────────────────
    if firmware_path:
        firmware_data = Path(firmware_path).read_bytes()
        click.echo(f"Firmware: {firmware_path} ({len(firmware_data):,} bytes)")
    else:
        click.echo("Downloading PVVX firmware...")
        try:
            firmware_data = _flasher.download_firmware()
        except Exception as e:
            click.echo(f"Download failed: {e}\nUse --firmware /path/to/ATC_v57.bin instead.")
            return
        click.echo(f"Firmware ready ({len(firmware_data):,} bytes)")

    try:
        total_blocks = _flasher.validate_firmware(firmware_data)
    except ValueError as e:
        click.echo(f"Invalid firmware: {e}")
        return

    # ── 3. Power-cycle instruction ────────────────────────────────────────────
    click.echo()
    click.echo("The sensor must be in connectable mode to accept the firmware.")
    click.echo("Steps:")
    click.echo("  1. Remove the battery from the sensor")
    click.echo("  2. Press Enter below")
    click.echo("  3. Immediately reinsert the battery")
    click.echo()
    click.prompt(
        "Press Enter, then quickly reinsert the battery",
        default="", prompt_suffix=" > ", show_default=False,
    )

    # ── 4. Scan for device, then flash immediately when seen ─────────────────
    click.echo(f"Waiting for {sensor_label} (up to {int(timeout)}s)...")
    target: list = [None]
    flash_error: list[str | None] = [None]

    async def _wait_and_flash():
        found_ev = asyncio.Event()

        def _det(device, adv):
            if device.address.upper() == address:
                target[0] = device
                found_ev.set()

        scanner = BleakScanner(detection_callback=_det)
        async with scanner:
            try:
                await asyncio.wait_for(found_ev.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                flash_error[0] = (
                    f"Sensor not found within {int(timeout)}s. "
                    "Try power-cycling again immediately before inserting the battery."
                )
                return

        click.echo(f"Found {sensor_label}! Connecting and flashing ({total_blocks} blocks)...")
        click.echo()

        last_pct: list[int] = [-1]
        bar_started: list[bool] = [False]

        def _progress(done: int, total: int, reconnecting: bool = False) -> None:
            if reconnecting:
                click.echo(f"\n  Connection dropped at block {done}/{total}, reconnecting and restarting from block 0...")
                last_pct[0] = -1  # force redraw after reconnect
                return
            pct = done * 100 // total
            if pct != last_pct[0]:
                last_pct[0] = pct
                filled = pct // 5
                bar = "#" * filled + "." * (20 - filled)
                click.echo(f"\r  [{bar}] {pct:3d}%  ({done}/{total} blocks)", nl=False)
                bar_started[0] = True

        # Print an initial empty bar so something is always visible while flashing.
        _progress(0, total_blocks)

        try:
            await _flasher.flash_firmware(target[0], firmware_data, progress=_progress)
        except Exception as e:
            flash_error[0] = str(e)
        finally:
            if bar_started[0]:
                click.echo()  # newline after progress bar

    try:
        asyncio.run(_wait_and_flash())
    except KeyboardInterrupt:
        click.echo("\nAborted.")
        return

    if flash_error[0]:
        click.echo(f"\nFlash failed: {flash_error[0]}")
        return

    # ── 5. Verify firmware installation ──────────────────────────────────────
    atc_name = "ATC_" + address.replace(":", "")[-6:]
    click.echo(f"\nFlash complete! The sensor is rebooting.")
    click.echo(f"Verifying firmware installation (waiting for {atc_name} advertisement)...")

    verify_timeout = 30.0
    verified: list[bool] = [False]

    old_name_seen: list[bool] = [False]

    async def _verify_firmware():
        found_ev = asyncio.Event()

        def _det(device, adv):
            name = device.name or adv.local_name or ""
            # If the MAC address is still advertising as LYWSD03MMC, the flash
            # did not take — record it and stop waiting.
            if device.address.upper() == address.upper() and name.upper().startswith("LYWSD03MMC"):
                old_name_seen[0] = True
                found_ev.set()
                return
            # Match by expected ATC name, or by MAC address advertising as PVVX
            if name.upper() == atc_name.upper() or (
                device.address.upper() == address.upper() and name.upper().startswith("ATC_")
            ):
                verified[0] = True
                found_ev.set()

        async with BleakScanner(detection_callback=_det):
            try:
                await asyncio.wait_for(found_ev.wait(), timeout=verify_timeout)
            except asyncio.TimeoutError:
                pass

    try:
        asyncio.run(_verify_firmware())
    except KeyboardInterrupt:
        click.echo("\nVerification skipped.")

    if old_name_seen[0]:
        click.echo(
            f"✗ Flash failed — {address} is still advertising as LYWSD03MMC.\n"
            "   The sensor did not accept the new firmware. Try again:\n"
            "   power the sensor off and back on, then re-run: smart-home flash"
        )
        return
    elif verified[0]:
        click.echo(f"✓ Firmware verified — {atc_name} is advertising successfully.")
    else:
        click.echo(
            f"⚠  Could not detect {atc_name} within {int(verify_timeout)}s.\n"
            "   The flash may still have succeeded — the sensor sometimes takes\n"
            "   longer to reboot. You can confirm manually with: smart-home scan"
        )

    # ── 6. Post-flash ─────────────────────────────────────────────────────────
    _pvvx.mark_address(address)

    click.echo(f"New BLE name: {atc_name}")
    click.echo()

    if address not in label_map:
        if click.confirm("Save a label for this sensor?", default=True):
            lbl = click.prompt("Label", default=atc_name).strip()
            if lbl:
                label_map[address] = lbl
                _labels.save(label_map)
                click.echo("Label saved.")
    else:
        click.echo(f"Existing label kept: {label_map[address]}")


@main.command("see-monitor")
def see_monitor():
    """Stream the smart-home monitor service log (journalctl -u smart-home.service)."""
    os.execvp("journalctl", ["journalctl", "-u", "smart-home.service"])


@main.command("backup")
@click.option("--list", "list_only", is_flag=True, help="List the backups on the array instead of making one.")
@click.option("--no-notify", is_flag=True, help="Don't send a push notification if the backup fails.")
def backup_cmd(list_only, no_notify):
    """Back up databases, data and config to /mnt/md0 (run nightly by smart-home-backup.timer)."""
    import sys
    from smart_home import backup as _backup
    if list_only:
        s = _backup.summary()
        if s["problem"]:
            click.echo(f"Problem: {s['problem']}", err=True)
        for b in _backup.list_backups():
            click.echo(b.name)
        click.echo(f"{s['count']} backups in {s['dest']}")
        return
    if not _backup.run_and_record(notify=not no_notify):
        sys.exit(1)


if __name__ == "__main__":
    main()
