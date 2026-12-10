"""Nightly backups of smart-home's data to the RAID array (/mnt/md0).

Each run makes one folder, <DEST>/<YYYY-MM-DD_HHMMSS>/, holding:

  databases/   Every SQLite database under the data dir (readings.db, the email
               archive's index.db), copied with SQLite's online backup API so a
               database that's being written to is still copied consistently,
               checked with PRAGMA quick_check, then compressed: <name>.db.zst.
               Restore with: zstd -d readings.db.zst -o readings.db
  data/        Everything else in ~/.local/share/smart-home (email .eml files,
               receipts, product photos, bill PDFs, ...), via rsync.
  config/      ~/.config/smart-home (device config and credentials), via rsync.
  manifest.json  What was copied, sizes, durations and check results.

data/ and config/ use rsync --link-dest against the previous backup, so a file
that hasn't changed is a hard link to the earlier copy and costs no space: the
9 GB email archive is stored once, not once per night.

A backup is built under a ".partial-" name and only renamed into place once
every step has succeeded, so a folder without that prefix is always complete.
Retention keeps the newest backup of each of the last KEEP_DAILY days,
KEEP_WEEKLY ISO weeks and KEEP_MONTHLY months; the rest are deleted.

The result of every run (success or the error) is written to STATUS_FILE,
which the dashboard's Storage card shows; a failure also sends a push
notification. Run by smart-home-backup.timer, or by hand: `smart-home backup`.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

DATA_DIR = Path.home() / ".local" / "share" / "smart-home"
CONFIG_DIR = Path.home() / ".config" / "smart-home"
MOUNT = Path("/mnt/md0")
DEST = MOUNT / "Tank2" / "data_backups" / "smart-home"
STATUS_FILE = DATA_DIR / "backup_status.json"

KEEP_DAILY = 7
KEEP_WEEKLY = 4
KEEP_MONTHLY = 12
# The dashboard calls the backups stale when the newest is older than this
STALE_AFTER_HOURS = 36

_NAME_FMT = "%Y-%m-%d_%H%M%S"
_PARTIAL = ".partial-"
# Live SQLite files are copied with the backup API, never by rsync; lock files are
# runtime state.
_RSYNC_EXCLUDES = ["*.db", "*.db-wal", "*.db-shm", "*.db-journal", "*.lock", ".*.lock"]


class BackupError(RuntimeError):
    pass


def _log(msg: str) -> None:
    print(f"{datetime.datetime.now():%H:%M:%S} {msg}", flush=True)


def list_backups(dest: Path = DEST) -> list[Path]:
    """Complete backups, oldest first."""
    if not dest.is_dir():
        return []
    out = []
    for p in dest.iterdir():
        if p.is_dir() and not p.name.startswith("."):
            try:
                datetime.datetime.strptime(p.name, _NAME_FMT)
            except ValueError:
                continue
            out.append(p)
    return sorted(out, key=lambda p: p.name)


def _find_databases(root: Path) -> list[Path]:
    """Non-empty SQLite databases under root (0-byte leftovers are skipped)."""
    return sorted(p for p in root.rglob("*.db") if p.is_file() and p.stat().st_size > 0)


def _backup_database(src: Path, dst: Path) -> dict:
    """Online-copy src to dst, check it, compress it to dst.zst. Returns manifest info."""
    t0 = time.monotonic()
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Read-only URI: the backup never writes to (or creates) the live database
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=60)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        source.close()
    try:
        result = target.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        target.close()
    if result != "ok":
        raise BackupError(f"{src.name}: the copy failed PRAGMA quick_check: {result}")
    size = dst.stat().st_size
    p = subprocess.run(["zstd", "-q", "-T0", "-3", "--rm", str(dst)], capture_output=True, text=True)
    if p.returncode != 0:
        raise BackupError(f"zstd failed on {dst.name}: {p.stderr.strip() or 'exit ' + str(p.returncode)}")
    return {"source": str(src), "file": str(dst.with_name(dst.name + ".zst")), "bytes": size,
            "compressed_bytes": dst.with_name(dst.name + ".zst").stat().st_size,
            "quick_check": result, "seconds": round(time.monotonic() - t0, 1)}


def _rsync(src: Path, dst: Path, link_dest: Path | None) -> dict:
    t0 = time.monotonic()
    cmd = ["rsync", "-a", "--stats"] + [f"--exclude={e}" for e in _RSYNC_EXCLUDES]
    if link_dest is not None and link_dest.is_dir():
        cmd.append(f"--link-dest={link_dest}")
    cmd += [f"{src}/", f"{dst}/"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    # 24 = some source files vanished mid-copy (e.g. a temp file); the rest is fine
    if p.returncode not in (0, 24):
        raise BackupError(f"rsync of {src} failed (exit {p.returncode}): {p.stderr.strip()[-500:]}")
    stats = {}
    for line in p.stdout.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k in ("Number of files", "Number of regular files transferred", "Total file size",
                     "Total transferred file size"):
                stats[k] = v.strip().split(" ")[0].replace(",", "")
    return {"source": str(src), "stats": stats, "seconds": round(time.monotonic() - t0, 1)}


def _prune(dest: Path, now: datetime.datetime) -> list[str]:
    """Delete backups outside the retention policy, and leftover partial folders."""
    backups = list_backups(dest)
    keep: set[Path] = set()
    if backups:
        keep.add(backups[-1])  # never delete the newest
    for key_fn, count in ((lambda d: d.date(), KEEP_DAILY),
                          (lambda d: d.isocalendar()[:2], KEEP_WEEKLY),
                          (lambda d: (d.year, d.month), KEEP_MONTHLY)):
        seen = []
        for b in reversed(backups):  # newest first: keep the newest backup in each period
            k = key_fn(datetime.datetime.strptime(b.name, _NAME_FMT))
            if k not in seen:
                seen.append(k)
                if len(seen) > count:
                    break
                keep.add(b)
    removed = []
    for b in backups:
        if b not in keep:
            shutil.rmtree(b)
            removed.append(b.name)
    for p in dest.iterdir():
        # A partial folder older than a day is from a run that crashed
        if p.name.startswith(_PARTIAL) and time.time() - p.stat().st_mtime > 86400:
            shutil.rmtree(p)
            removed.append(p.name)
    return removed


def _write_status(status: dict) -> None:
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=2))
    os.replace(tmp, STATUS_FILE)


def load_status() -> dict:
    try:
        return json.loads(STATUS_FILE.read_text())
    except FileNotFoundError:
        return {}


def run_backup(dest: Path = DEST) -> dict:
    """Make one backup and prune old ones. Raises BackupError on failure."""
    if not os.path.ismount(MOUNT):
        # An unmounted array leaves an empty directory on the root SSD; writing there
        # would fill the SSD and look like a backup that isn't on the RAID.
        raise BackupError(f"{MOUNT} is not mounted")
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)  # holds credentials from ~/.config/smart-home

    lock_f = open(dest / ".backup.lock", "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise BackupError("another backup is already running")

    try:
        now = datetime.datetime.now()
        name = now.strftime(_NAME_FMT)
        work = dest / f"{_PARTIAL}{name}"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir()
        previous = (list_backups(dest) or [None])[-1]
        t0 = time.monotonic()

        dbs = _find_databases(DATA_DIR)
        need = sum(p.stat().st_size for p in dbs) * 2
        free = shutil.disk_usage(dest).free
        if free < need:
            raise BackupError(f"only {free / 1e9:.1f} GB free on {MOUNT}; need about {need / 1e9:.1f} GB")

        manifest = {"name": name, "started": now.isoformat(timespec="seconds"),
                    "previous": previous.name if previous else None, "databases": [], "trees": []}
        for db in dbs:
            _log(f"database {db.relative_to(DATA_DIR)} ({db.stat().st_size / 1e9:.2f} GB)")
            manifest["databases"].append(
                _backup_database(db, work / "databases" / db.relative_to(DATA_DIR)))
        for label, src in (("data", DATA_DIR), ("config", CONFIG_DIR)):
            _log(f"files {src}")
            manifest["trees"].append(_rsync(src, work / label, previous / label if previous else None))

        manifest["seconds"] = round(time.monotonic() - t0, 1)
        (work / "manifest.json").write_text(json.dumps(manifest, indent=2))
        work.rename(dest / name)
        removed = _prune(dest, now)
        if removed:
            _log(f"pruned {', '.join(removed)}")
        _log(f"backup {name} complete in {manifest['seconds']}s")
        return {"name": name, "seconds": manifest["seconds"], "removed": removed,
                "databases": [{"file": Path(d["file"]).name, "bytes": d["bytes"],
                               "compressed_bytes": d["compressed_bytes"]} for d in manifest["databases"]]}
    finally:
        fcntl.flock(lock_f, fcntl.LOCK_UN)
        lock_f.close()


def run_and_record(dest: Path = DEST, notify: bool = True) -> bool:
    """run_backup, with the outcome written to STATUS_FILE and a push on failure."""
    status = load_status()
    status["last_attempt"] = time.time()
    try:
        result = run_backup(dest)
    except Exception as e:  # any failure must be recorded and shown, not just logged
        status.update(ok=False, error=f"{type(e).__name__}: {e}" if not isinstance(e, BackupError) else str(e))
        _write_status(status)
        _log(f"BACKUP FAILED: {status['error']}")
        if notify:
            try:
                from smart_home import push
                push.send_notification(title="Smart Home backup failed", body=status["error"][:200])
            except Exception as pe:
                _log(f"push notification also failed: {pe}")
        return False
    status.update(ok=True, error=None, last_success=time.time(), last_backup=result)
    _write_status(status)
    return True


def summary(dest: Path = DEST) -> dict:
    """Status for the dashboard: the last run's outcome, plus what's on the array."""
    status = load_status()
    backups = list_backups(dest) if os.path.ismount(MOUNT) else []
    newest = backups[-1].name if backups else None
    newest_ts = (datetime.datetime.strptime(newest, _NAME_FMT).timestamp() if newest else None)
    problem = None
    if not os.path.ismount(MOUNT):
        problem = f"{MOUNT} is not mounted"
    elif status.get("ok") is False:
        problem = status.get("error") or "the last backup failed"
    elif newest_ts is None:
        problem = "no backups yet"
    elif time.time() - newest_ts > STALE_AFTER_HOURS * 3600:
        problem = f"newest backup is over {STALE_AFTER_HOURS} hours old"
    return {"count": len(backups), "newest": newest, "newest_ts": newest_ts,
            "last_attempt": status.get("last_attempt"), "last_success": status.get("last_success"),
            "last_backup": status.get("last_backup"), "problem": problem, "dest": str(dest)}
