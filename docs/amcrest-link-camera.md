# Getting video from the Amcrest LINK window camera into smart-home

Status as of **2026-12-10**: **not solved.** This camera is locked to the Amcrest
LINK app + cloud and exposes no standard video stream on the LAN. This doc records
everything tried so a future attempt doesn't start from zero.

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

## Options still open (not yet attempted)

### Option A — Waydroid + the real LINK app, headless frame capture
Run the **Amcrest LINK** app (not Smart Home) in the Waydroid install that still exists
on tank2, point it at a virtual display, and capture frames off that display into
smart-home. Reuses existing Waydroid, but:
- Must first fix the post-reboot networking issue documented in `waydroid-amcrest.md`
  (dnsmasq not advertising a default gateway; needs `--dhcp-option=3,192.168.240.1`).
- Fragile: an app update or forced re-login can break capture at any time.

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

# Waydroid is still installed on tank2 (see waydroid-amcrest.md for the networking fix)
ssh tank2 'waydroid status'
```
