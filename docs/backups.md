# Backups

`smart-home backup` (run nightly at 02:30 by `smart-home-backup.timer`, a user unit on
tank2) copies smart-home's data to the RAID array:

```
/mnt/md0/Tank2/data_backups/smart-home/<YYYY-MM-DD_HHMMSS>/
  databases/readings.db.zst                 SQLite online backup, quick_check'd, zstd
  databases/email-archive/index.db.zst
  data/      ~/.local/share/smart-home   (everything except the .db files)
  config/    ~/.config/smart-home        (includes credentials; folder is mode 700)
  manifest.json
```

Unchanged files in `data/` and `config/` are hard links to the previous backup, so
each night only costs the compressed databases plus whatever files changed.
Kept: newest backup of each of the last 7 days, 4 weeks and 12 months.

The dashboard's Storage card shows the last backup and turns red if a backup
failed or the newest is over 36 hours old; a failure also sends a push.

## Commands

```
smart-home backup            # make a backup now
smart-home backup --list     # list backups
systemctl --user list-timers smart-home-backup.timer
journalctl --user -u smart-home-backup -n 50
```

## Installing the timer (tank2)

```
cp smart-home-backup.service smart-home-backup.timer ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now smart-home-backup.timer
```

## Restoring

Stop the services first so nothing writes while you restore:

```
sudo systemctl stop smart-home.service smart-home-api.service
B=/mnt/md0/Tank2/data_backups/smart-home/<backup>
D=~/.local/share/smart-home

# A database (move the live one and its -wal/-shm aside first)
mkdir -p ~/restore-aside && mv $D/readings.db* ~/restore-aside/
zstd -d $B/databases/readings.db.zst -o $D/readings.db

# Files (add --dry-run first to see what would change)
rsync -a $B/data/ $D/
rsync -a $B/config/ ~/.config/smart-home/

sudo systemctl start smart-home.service smart-home-api.service
```

To pull a single file back, just copy it out of `$B/data/...` or `$B/config/...`.
