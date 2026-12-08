#!/bin/sh
# Install or update wifi-watchdog on the router over SSH (ssh+cat, no extra
# binaries needed on the router). Usage: ./deploy.sh [ssh-host]  (default: router)
# /etc/config/wifiwatchdog is only written the first time, so changes made on
# the router survive later deploys.
set -e
HOST="${1:-router}"
cd "$(dirname "$0")"

push() { ssh "$HOST" "cat > $2 && chmod $3 $2" < "$1"; }

echo "→ Deploying wifi-watchdog to $HOST"
push wifi-watchdog /usr/bin/wifi-watchdog 755
push wifi-watchdog.init /etc/init.d/wifi-watchdog 755
if ssh "$HOST" "[ -e /etc/config/wifiwatchdog ]"; then
	echo "  keeping the router's /etc/config/wifiwatchdog"
else
	push wifiwatchdog.config /etc/config/wifiwatchdog 644
fi
# Keep the config, events log and incident files across firmware upgrades
ssh "$HOST" "printf '/etc/config/wifiwatchdog\n/etc/wifi-watchdog/\n' > /lib/upgrade/keep.d/wifi-watchdog"
ssh "$HOST" "/etc/init.d/wifi-watchdog enable && /etc/init.d/wifi-watchdog restart"
echo "  running. Check it with: ssh $HOST wifi-watchdog check"
