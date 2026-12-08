# Router upgrade: OpenWrt 24.10.0 → 24.10.8

(Reuse these steps for the next upgrade; for 25.12, opkg commands become apk.)

Router: Linksys E8450 (UBI layout), target `mediatek/mt7622`, ssh host `router`.
Done 2026-12-08 09:48 (back up in 80 s; everything reinstalled and checked by 09:54).
Backup of the 24.10.0 settings: `~/router-backups/` on the Mac.

## Why

The Wi-Fi hung on 2026-12-07 (both radios, router otherwise up). The Wi-Fi
drivers (mt76) are the likely cause, and the installed ones are old:

| | OpenWrt | mt76 driver build | kernel |
|---|---|---|---|
| now | 24.10.0 (Feb 2025) | 2025-01-14 | 6.6.73 |
| **target** | **24.10.8 (Jul 2026)** | **2025-11-06** | 6.6.144 |
| later | 25.12.6 (Oct 2026) | 2026-03-19 | 6.12.112 |

**24.10.8** first: ten months of driver fixes, same package manager (opkg),
settings carry over as they are, every package reinstalls the same way. Low risk.

**25.12 later**, as its own step: newer driver still, but it replaces opkg
with apk and moves to kernel 6.12, so it's a bigger change. 24.10 has had no
release since July, so it's probably near the end of support: plan on 25.12
within a few months, or sooner if the Wi-Fi hangs again on 24.10.8.

## What the upgrade wipes

A sysupgrade keeping settings keeps `/etc/config/*`, changed config files, and
the paths in `/etc/sysupgrade.conf` and `/lib/upgrade/keep.d/` (Tailscale's
state, wifi-watchdog's config, events and incident files are listed there).
It **removes every package not in the stock image** and every hand-copied
file. To put back afterwards:

- Packages: `curl iptables-mod-conntrack-extra iptables-nft luci-app-nlbwmon
  luci-app-vnstat2 openssh-sftp-client sshpass tailscale`
- BandwidthByDevice (`~/Documents/GitHub/BandwidthByDevice`, copied by its deploy.sh)
- wifi-watchdog (`router/wifi-watchdog`, copied by its deploy.sh)

Until they're back: no Tailscale (no remote access to the router), no
bandwidth data to smart-home, no Wi-Fi watchdog. So do it from home, on a
wired computer, when about 15 minutes without internet is fine (the flash and
reboot take about 3–5 minutes).

## Steps

### 1. Back up (Mac, wired)

```sh
mkdir -p ~/router-backups
ssh router 'sysupgrade -b /tmp/backup-24.10.0.tar.gz' && scp -O router:/tmp/backup-24.10.0.tar.gz ~/router-backups/
ssh router 'opkg list-installed' > ~/router-backups/packages-24.10.0.txt
```

### 2. Download and check the image (on the router)

```sh
ssh router 'cd /tmp && wget https://downloads.openwrt.org/releases/24.10.8/targets/mediatek/mt7622/openwrt-24.10.8-mediatek-mt7622-linksys_e8450-ubi-squashfs-sysupgrade.itb \
  && echo "5e6fe8130d16c62d0d130d580a125f0595c52ab395df08e8cf4656b19a6319bc  openwrt-24.10.8-mediatek-mt7622-linksys_e8450-ubi-squashfs-sysupgrade.itb" | sha256sum -c \
  && sysupgrade -T openwrt-24.10.8-mediatek-mt7622-linksys_e8450-ubi-squashfs-sysupgrade.itb'
```

`sha256sum -c` must say OK and `sysupgrade -T` (test only) must not complain.

### 3. Flash, keeping settings

```sh
ssh router 'sysupgrade -v /tmp/openwrt-24.10.8-mediatek-mt7622-linksys_e8450-ubi-squashfs-sysupgrade.itb'
```

The SSH session drops. Wait about 3 minutes, then `ssh router 'cat /etc/openwrt_release'`
should say 24.10.8. The SSH host key is kept, so there's no warning.

### 4. Put the extras back

```sh
ssh router 'opkg update && opkg install curl iptables-mod-conntrack-extra iptables-nft luci-app-nlbwmon luci-app-vnstat2 openssh-sftp-client sshpass tailscale'
ssh router 'mkdir -p /www/luci-static/resources/view/bandwidthbydevice /www/luci-static/resources/bandwidthbydevice /usr/share/luci/menu.d /usr/libexec/rpcd /usr/share/rpcd/acl.d'  # its deploy.sh doesn't create them
~/Documents/GitHub/BandwidthByDevice/deploy.sh && ssh router '/etc/init.d/bandwidthbydevice enable && /etc/init.d/bandwidthbydevice restart && /etc/init.d/rpcd restart'
router/wifi-watchdog/deploy.sh
```

### 5. Check

```sh
ssh router 'wifi-watchdog check; tailscale status | head -3; /etc/init.d/bandwidthbydevice status; logread | grep -iE "mt79|mt76" | tail'
```

- Both radios: every device answered.
- Tailscale: logged in under the same name (its state was kept).
- smart-home: bandwidth page has new data; solar page "Last read" is recent.
- Phones and IoT devices back on Wi-Fi.

## If something goes wrong

- **Boots but something's broken:** restore the old settings with
  `sysupgrade -r ~/router-backups/backup-24.10.0.tar.gz` (copy it to the router's /tmp first) and reboot,
  or flash the 24.10.0 sysupgrade image the same way as step 3.
- **Doesn't boot / unreachable:** the E8450 UBI layout has a recovery image.
  Hold the reset button while powering it on until the LED changes, then open
  http://192.168.1.1 from a wired computer and flash the sysupgrade image there.
  The backup from step 1 can be restored afterwards in LuCI (System → Backup).
