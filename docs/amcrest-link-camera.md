# Getting video from the Amcrest LINK window camera into smart-home

## ✅ SOLVED (2026-12-11): native RTSP via the AMLINK Pro app

Amcrest is rebranding to **AMLINK**, and the new **AMLINK Pro** app (official; on the
App Store / Play Store) adds **per-camera RTSP** to this exact camera. Enabling it gives
a normal LAN RTSP stream — no cloud, no app, no emulator. This is the clean solution.

**How it was enabled:**
1. Updated the camera firmware (1.0.0.25 → 1.0.0.144) when the LINK app prompted.
2. Installed **AMLINK Pro**, signed in with the existing account (settings synced over).
3. Camera → settings → **General → RTSP → enable**. (Trade-off: enabling RTSP
   **disables Amcrest cloud storage + cloud events** — fine for a local-first setup.)
4. The app's RTSP screen shows the exact link and its parts.

**The stream (confirmed with ffprobe on tank2), creds redacted:**
- `rtsp://<user>:<pass>@192.168.1.194:554/live0` — main, h264 **2304×1296** (2K)
- `rtsp://<user>:<pass>@192.168.1.194:554/live1` — sub, h264 640×360
- The RTSP user/password is the camera's **default key** (shown in AMLINK Pro → RTSP).
  Change it in AMLINK Pro (RTSP → RTSP Security) and update `~/.config/rtsp-window.env`
  on tank2 to match. The real credentials live only in that `600` env file, never here.

**How it feeds smart-home** (smart-home pulls HTTP JPEG snapshots, not RTSP, so a tiny
adapter bridges the two):
- `tools/rtsp_adapter.py` runs on **tank2** as user service **`rtsp-window.service`**
  (enabled; linger is on, so it auto-starts on boot and auto-restarts if ffmpeg drops).
  It runs `ffmpeg` to decode the RTSP stream into a 1 fps latest-frame JPEG and serves
  `/snapshot`, `/vitals`, `/health` on `127.0.0.1:8098`. The RTSP URL (with the password)
  comes from `~/.config/rtsp-window.env` — passed via env, never hard-coded.
- Registered in `~/.config/smart-home/cameras.json` as camera **`window`** →
  `http://127.0.0.1:8098/snapshot`, rotation 0. Verified end to end through
  `/api/camera/snapshot/window` on tank2:5000.

**Remaining nice-to-haves:** draw a motion zone for `window` at `/camera`; the camera's
on-screen clock runs ~2 h ahead (fix its timezone in AMLINK Pro); change the default
RTSP password. A cleaner future refactor: add native RTSP (`cv2.VideoCapture`) support
to `smart_home/camera.py` and drop the adapter.

---

## History (how we got here — superseded by the RTSP solution above)

Status as of **2026-12-10**: **not solved.** This camera is locked to the Amcrest
LINK app + cloud and exposes no standard video stream on the LAN. This doc records
everything tried so a future attempt doesn't start from zero.

> **Note (2026-12-11):** the firmware update + AMLINK Pro changed this — the camera now
> *does* expose a standard LAN RTSP stream (see the SOLVED section above). The approaches
> below (Waydroid on tank2, then a Play-certified Android emulator on the Mac mini with a
> screencap bridge) all worked as stepping stones but are no longer used.

See also `waydroid-amcrest.md`, which documents an *earlier, separate* attempt that
was actually chasing the wrong app (Amcrest Smart Home, not LINK — see below).

## The hardware

From the label on the camera (photos: `~/Pictures/iPhone/IMG_0811.HEIC`,
`IMG_0812.HEIC`):

- **Model:** AL-W301W ("Amcrest Link 2K Window Camera", Amcrest Industries LLC)
- **Serial (SN):** W30120250508000185x
- **MAC:** `DC:76:C3:D0:07:BE`
- **FCC ID:** 2ZZ2-ALW301W
- A small round white camera that sticks to a window; has a RESET button and a mic/speaker.

The MAC prefix `DC:76:C3` belongs to **Chen Uei Precision Industry Co., Ltd** — an
obscure ODM, *not* Dahua. So the standard Amcrest/Dahua RTSP tricks do not apply here.

## Key correction: it's the LINK app, not Smart Home

- This camera pairs **only with the "Amcrest LINK" app** (purple/blue LINK logo).
- Scanning its QR code in the older **"Amcrest Smart Home"** app gives
  **"invalid serial number"**. That Smart Home app is the Dahua/Imou line
  (`com.mm.android.amcrestsmarthome`) and is a dead end for this device.
- The entire `waydroid-amcrest.md` effort installed the *Smart Home* app, so even if
  that Waydroid networking issue had been fixed, it would never have seen this camera.
- The camera **has no setting for RTSP, ONVIF, or local streaming anywhere in the LINK
  app** (confirmed from memory of a previous attempt).

## Network findings (camera on Wi-Fi as 192.168.1.194)

Found the camera's IP from the router by its MAC:

```
ssh router 'grep -i "dc:76:c3" /tmp/dhcp.leases /proc/net/arp'
# -> 192.168.1.194
```

Full TCP port scan from tank2 (no root needed):

```
ssh tank2 'nmap -sT -p- -T4 --min-rate 2000 -Pn 192.168.1.194'
```

Only **three** ports are open, all proprietary:

| Port | What it is |
|------|------------|
| 7680 | open but silent to all probes (no banner, no HTTP) |
| 7681 | small HTTP API, `Server: vfhttpd/1.0`. **Every** path returns `401 {"code":401,"message":"unauthorized"}` — `/`, `/api`, `/snapshot.jpg`, `/stream`, `/cgi-bin`, etc. Real API, but locked behind credentials the LINK app negotiates. Not a web viewer. |
| 8000 | binary protocol. Replies `Unknown request` to any non-native input. Almost certainly the proprietary tunnel the app/cloud use for the live video stream. |

**There is no RTSP (554), no ONVIF, and no web server (80).** `vfhttpd` is not a known
public camera HTTP stack, so there is no documented auth/stream scheme to borrow.

Conclusion: **the camera is designed to talk only to the Amcrest LINK app and its
cloud, over the custom protocol on port 8000.** There is no supported local stream.

## Dead ends (don't repeat these)

- Standard Amcrest RTSP URL `rtsp://user:pass@ip:554/cam/realmonitor?...` — no port 554.
- ONVIF discovery / Home Assistant Amcrest integration — needs RTSP/ONVIF, which this
  camera lacks.
- Amcrest **Smart Home** app (incl. the whole `waydroid-amcrest.md` path) — wrong app,
  "invalid serial number".
- Probing `vfhttpd` (7681) paths unauthenticated — all 401.

## Options still open

### Option A — Waydroid + the real LINK app (IN PROGRESS, as of 2026-12-10)

Run the **Amcrest LINK** app (`com.amcrestlink.cloud`, not Smart Home) in Waydroid on
tank2, drive it over RDP to log in and open the live view, then capture frames off the
display into smart-home. Substantial progress was made 2026-12-10; the remaining blocker
is Google Play Services. **State of play below so the next session resumes from the
blocker, not from scratch.**

**What works now (persistent):**
- **Networking root cause fixed permanently.** Waydroid's `dnsmasq` never advertised a
  gateway (DHCP opt 3) or DNS (opt 6), so Android got an IP but apps had no internet
  (shell `ping` worked, apps couldn't resolve — Android marks the net un-validated).
  Fix: patched `/usr/lib/waydroid/data/scripts/waydroid-net.sh` (the dnsmasq launch line)
  to add `--dhcp-option=3,${LXC_ADDR} --dhcp-option=6,8.8.8.8,8.8.4.4`. Original backed up
  as `waydroid-net.sh.bak-*`. This survives reboots and every session now self-configures.
  (Waydroid handles NAT/forwarding itself via **iptables-legacy** — don't add nft rules.)
  - **Why upstream Waydroid works for most people but failed here.** Confirmed against
    upstream 1.6.3: the stock script has *no* `--dhcp-option` at all. That's normally fine —
    dnsmasq's built-in default hands out its own address (`192.168.240.1`) as both gateway
    and DNS, then forwards DNS upstream via the host's `/etc/resolv.conf`. So our opt-3 is
    effectively redundant (same value dnsmasq would default to); the opt-3 part was never
    the real problem. The real failure was the **DNS-forwarding step** on tank2: the host's
    `/etc/resolv.conf` points at the systemd-resolved stub (`127.0.0.53`) and/or the
    host firewall is **nftables** while Waydroid writes **iptables-legacy** rules, so
    dnsmasq's forwarded queries never completed. Setting opt-6 to `8.8.8.8,8.8.4.4` makes
    Android bypass dnsmasq and query public resolvers directly — a pragmatic local
    workaround, **not an upstream-mergeable fix** (hardcoding Google DNS leaks queries and
    breaks local name resolution). If this is ever revisited for upstreaming, the proper fix
    is to repair dnsmasq's forwarding (resolved stub / firewall table) or make the DNS
    server configurable, not hardcode `8.8.8.8`.
- Also set (persist in /data): `settings put global captive_portal_mode 0` and
  `captive_portal_detection_enabled 0`, so Android validates the ethernet net for apps.
- **Display: Weston RDP backend on port 3390.** tank2 is headless, so Weston runs with the
  RDP backend; connect from the Mac with **Microsoft Remote Desktop → 192.168.1.190:3390**.
  TLS cert/key in `~/wd-rdp.crt` + `~/wd-rdp-trad.key` (key MUST be PKCS#1 "BEGIN RSA
  PRIVATE KEY" — FreeRDP rejects PKCS#8; convert with `openssl rsa -in k -out k2 -traditional`).
  Run via supervisor `~/wd-display.sh` as a user service so it auto-restarts:
  `systemd-run --user --unit=weston-rdp --property=Restart=always --setenv=XDG_RUNTIME_DIR=/run/user/1000 bash ~/wd-display.sh`
- Aurora Store (Anonymous) works; installed the LINK app from it.

**Gotchas learned:**
- Weston 13's RDP backend **segfaults on RDP clipboard redirection** — disable clipboard
  sharing in the RDP client, or rely on the supervisor auto-restart. If Weston restarts,
  the Android session must be **restarted** (not just `show-full-ui`) so SurfaceFlinger
  rebinds to the new compositor.
- Tiny fonts over RDP = low density at the wide RDP resolution. Fix: `waydroid shell -- wm density 320`.
- `adb connect <waydroid-ip>:5555` hangs/stays offline here — don't rely on adb; use
  `waydroid shell` (needs root) or the RDP display.
- No passwordless sudo on tank2 except specific systemctl; every `waydroid shell`,
  iptables, and the script patch needed the user to run `ssh -t tank2 'sudo ...'`.

**THE BLOCKER (where we stopped):** the LINK app launches, then crashes after a few
seconds: *"Something went wrong — Check that Google Play is enabled on your device."*
The image is **vanilla** (no Google apps). LINK requires **Google Play Services**.

**Next session — resume here:**
1. Bring the display back up (session + Weston don't survive a tank2 reboot; the dnsmasq
   patch + /data apps do): `ssh tank2`, then the `systemd-run ... bash ~/wd-display.sh`
   line above. Confirm `waydroid status` = RUNNING and `ss -tln | grep 3390` listening.
2. Switch to the GApps image: `sudo waydroid session stop; sudo waydroid init -s GAPPS -f`
   (~1 GB re-download), then `sudo systemctl restart waydroid-container`, restart session.
   /data (installed apps) should persist; reinstall LINK via Aurora if not.
3. Certify the device: get the GSF ID (`sudo waydroid shell -- sqlite3 /data/data/com.google.android.gsf/databases/gservices.db "select * from main where name='android_id'"` or an app), register at <https://www.google.com/android/uncertified/> with the user's Google account, wait ~15-30 min, clear Play Services data / restart session.
4. Open LINK, log into the user's Amcrest account, open the window camera's **live view**.
5. **Moment of truth:** confirm live video actually renders in Waydroid (grab a frame with
   `weston-screenshooter`, which works once an RDP client is connected and the output has a
   mode). If it renders → build the capture loop (screenshot → crop to video region → feed
   smart-home as a camera, like the ESP32-CAM snapshot path). If black/refused → Waydroid
   is a dead end; go to Option C.

**Fragility (unchanged):** needs root on each session rebuild, interactive Amcrest login,
and survives neither tank2 reboots (frequent — see [[project_tank2_mce_crashes]]) nor LINK
app updates/forced re-logins cleanly. Capture would need babysitting.

### Option B — reverse-engineer the port 8000 / cloud protocol
Capture the LINK app's traffic (e.g. phone through a proxy / `tcpdump` on the AP) to
learn the port-8000 handshake or the cloud API, then reimplement a client. High effort,
likely obfuscated/encrypted, and brittle against firmware changes.

### Option C (recommended) — use a camera that streams natively
This window camera is locked down by design. A cheap RTSP/ONVIF camera (Reolink, or an
Amcrest from their **IP camera** line rather than the LINK line) streams straight into
smart-home with OpenCV — no emulator, no cloud. Given the trouble with both the
ESP32-CAM and this LINK camera, this is the durable path.

## Quick-start for a future session

```bash
# Is the camera online? (needs it set up in the Amcrest LINK app + powered)
ssh router 'grep -i "dc:76:c3" /tmp/dhcp.leases /proc/net/arp'   # -> its current IP

# Re-confirm open ports (IP may have changed via DHCP)
ssh tank2 'nmap -sT -p- -T4 -Pn <ip>'

# Waydroid is set up on tank2 — see "Option A" above for the full resume procedure.
# dnsmasq gateway fix is permanent; display (Weston RDP + session) needs restarting:
ssh tank2 'systemd-run --user --unit=weston-rdp --property=Restart=always \
  --setenv=XDG_RUNTIME_DIR=/run/user/1000 bash ~/wd-display.sh'   # then RDP to :3390
ssh tank2 'waydroid status'
```

## Files left on tank2 (2026-12-10)
- `~/wd-display.sh` — supervisor: runs Weston RDP (port 3390) + Android UI; auto-restarts.
- `~/wd-rdp.crt`, `~/wd-rdp-trad.key` — RDP TLS cert + PKCS#1 key.
- `~/wd-net.sh` — **obsolete** manual per-session net fix (superseded by the dnsmasq patch).
- `~/bt-recover.sh` — unrelated: MT7922 Bluetooth USB reset attempt (see [[project_tank2_mt7922_bt]]).
- `/usr/lib/waydroid/data/scripts/waydroid-net.sh` — patched (dhcp options); backup alongside.

## SD card playback (tested 12/14)

A microSD card was added on 12/14 (formatted in AMLINK Pro, continuous recording).
It does **not** open any new ports (still 554, 7680, 7681). With valid credentials
the RTSP server has exactly two streams, `/live0` (main) and `/live1` (sub);
every playback form returns `404 Stream Not Found` -- Dahua
`/cam/playback?channel=1&starttime=YYYY_MM_DD_HH_MM_SS`, `?starttime=` on
live0/record0/playback0/sd0/replay, and bare /playback, /record, /vod, /sdcard,
/tf, /media, /file, /stream0, /ch0, /main, /sub. (Unauthenticated DESCRIBE
returns 200 for any path, so only authenticated tests mean anything.) The card
is a manual backup: export the missing period from AMLINK Pro.

Testing needs the recorder stopped (`systemctl --user stop rtsp-window`): a
second concurrent stream froze the camera for 4.5 h on 12/11.
Note: the adapter only logs gaps while it runs, so time while it is stopped
(including tank2 reboots) is not in footage-gaps.jsonl.
