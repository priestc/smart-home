#!/bin/bash
# Continuous segmented recording of the window camera RTSP stream.
#
# Fragmented MP4 (+frag_keyframe+empty_moov) so even a segment truncated by a
# crash stays playable. 5-minute segments, timestamped.
#
# Resilience: a half-open RTSP stream used to leave ffmpeg alive but silent --
# it stopped writing segments at 11:08 one day and never recovered, so an
# all-day recording captured nothing after that. Two guards now prevent that:
#   1. -timeout makes ffmpeg abort a stalled socket read instead of blocking.
#   2. a watchdog kills ffmpeg if the newest segment stops growing, in case
#      ffmpeg ignores the timeout. Either way the loop respawns it; systemd
#      Restart=always is the outer backstop.
#
# Env:
#   RTSP_URL         (required)
#   REC_DIR          output dir, default ~/camera-recordings/window
#   REC_IO_TIMEOUT_S ffmpeg socket I/O timeout, default 15
#   REC_STALL_S      kill ffmpeg if newest segment unchanged this long, default 45
set -u
: "${RTSP_URL:?RTSP_URL not set}"
OUT="${REC_DIR:-$HOME/camera-recordings/window}"
IO_TIMEOUT_US=$(( ${REC_IO_TIMEOUT_S:-15} * 1000000 ))
STALL_S="${REC_STALL_S:-45}"
mkdir -p "$OUT"

newest_mtime() {
  # most-recent mtime (epoch) among segment files, or 0 if none yet
  find "$OUT" -maxdepth 1 -name 'window-*.mp4' -printf '%T@\n' 2>/dev/null \
    | sort -nr | head -1 | cut -d. -f1
}

while true; do
  ffmpeg -nostdin -rtsp_transport tcp \
    -timeout "$IO_TIMEOUT_US" \
    -i "$RTSP_URL" \
    -c copy -an \
    -f segment -segment_time 300 -segment_format mp4 \
    -segment_format_options movflags=+frag_keyframe+empty_moov+default_base_moof \
    -reset_timestamps 1 -strftime 1 \
    -loglevel warning \
    "$OUT/window-%Y%m%d-%H%M%S.mp4" &
  FF_PID=$!

  # Watchdog: if the newest segment's mtime stops advancing for STALL_S while
  # ffmpeg is still alive, the capture has wedged -- kill it so we respawn.
  last_m=$(newest_mtime); last_change=$(date +%s)
  while kill -0 "$FF_PID" 2>/dev/null; do
    sleep 10
    m=$(newest_mtime); now=$(date +%s)
    if [ "${m:-0}" != "${last_m:-0}" ]; then
      last_m="$m"; last_change="$now"
    elif [ $(( now - last_change )) -ge "$STALL_S" ]; then
      echo "window-record: no new segment data for $(( now - last_change ))s; killing wedged ffmpeg" >&2
      kill -9 "$FF_PID" 2>/dev/null
      break
    fi
  done
  wait "$FF_PID" 2>/dev/null
  echo "window-record: ffmpeg exited; restarting in 3s" >&2
  sleep 3
done
