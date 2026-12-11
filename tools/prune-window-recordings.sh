#!/bin/bash
# Delete window-camera recording segments older than RETENTION_DAYS.
# Run daily from a systemd --user timer. Only touches window-*.mp4 segments in
# REC_DIR, nothing else.
#
# Env:
#   REC_DIR          recordings dir, default ~/camera-recordings/window
#   RETENTION_DAYS   keep this many days, default 7
set -u
DIR="${REC_DIR:-$HOME/camera-recordings/window}"
DAYS="${RETENTION_DAYS:-7}"

[ -d "$DIR" ] || { echo "prune: $DIR does not exist, nothing to do"; exit 0; }

# Count/space before, for the log.
before=$(find "$DIR" -maxdepth 1 -name 'window-*.mp4' -mtime +"$DAYS" | wc -l)
echo "prune: deleting $before segment(s) older than ${DAYS}d from $DIR"
find "$DIR" -maxdepth 1 -name 'window-*.mp4' -mtime +"$DAYS" -print -delete
remaining=$(find "$DIR" -maxdepth 1 -name 'window-*.mp4' | wc -l)
echo "prune: $remaining segment(s) remain ($(du -sh "$DIR" 2>/dev/null | cut -f1) on disk)"
