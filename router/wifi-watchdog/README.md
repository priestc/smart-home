# wifi-watchdog (OpenWrt)

Restarts the router's Wi-Fi when it hangs. On the Linksys E8450 (OpenWrt
24.10, mt76 drivers) the Wi-Fi sometimes stops passing traffic while the
router and wired devices keep working, until the Wi-Fi is restarted.

Every minute it pings a few always-on devices on each radio. When none of a
radio's devices answer for 3 minutes in a row it restarts that radio; if that
doesn't fix it, all Wi-Fi; then it reboots the router (at most once every 6
hours); after that it restarts all Wi-Fi every 30 minutes. Each step is a
further 3 minutes of failures after the last.

Before acting it saves the system log, kernel log and Wi-Fi state to
`/etc/wifi-watchdog/incident-*.txt` (they survive the reboot), and posts the
event to smart-home (`/api/router/wifi-watchdog`), which shows it on /events
and sends a push notification. Recovery is posted too.

## Install / update

```sh
router/wifi-watchdog/deploy.sh          # ssh host "router" by default
```

The config (`/etc/config/wifiwatchdog`) is only written the first time; edit
it on the router afterwards (`uci` or vi), then `/etc/init.d/wifi-watchdog restart`.
Set `dry_run` to 1 to log and notify without restarting anything.

## On the router

```sh
wifi-watchdog check        # ping each radio's devices now
wifi-watchdog status       # recent events and incident files
wifi-watchdog test-notify  # send a test notification through smart-home
logread -e wifi-watchdog   # what the service has been doing
```
