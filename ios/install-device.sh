#!/bin/bash
# Build the iOS app and install it straight onto a paired iPhone (USB or the
# same network), then launch it. Faster than TestFlight when you're at the Mac;
# use ios/testflight.sh when you're away from it.
#
#   bash ios/install-device.sh            # first available paired iPhone
#   bash ios/install-device.sh <UDID>     # a specific device
#
# Signing is automatic with the Apple account signed in to Xcode (development
# profile, so pushes to this build go through APNs sandbox; push.py learns
# which server each token needs on its own).
set -euo pipefail

cd "$(dirname "$0")/SmartHomeNotify"
DD="${TMPDIR:-/tmp}/smart-home-device-build"
BUNDLE="io.github.priestc.SmartHomeNotify"

DEVICE="${1:-}"
if [[ -z "$DEVICE" ]]; then
    DEVICE="$(xcrun devicectl list devices 2>/dev/null \
        | awk '/iPhone/ && /available/ && !/simulated/ {for (i=1;i<=NF;i++) if ($i ~ /^[0-9A-F]{8}-[0-9A-F]{16}$/) {print $i; exit}}')"
fi
if [[ -z "$DEVICE" ]]; then
    echo "error: no available paired iPhone found (xcrun devicectl list devices)." >&2
    echo "Unlock the phone and connect it by USB or to the same Wi-Fi as this Mac." >&2
    exit 1
fi
echo "Building for device $DEVICE..."

xcodebuild -project SmartHomeNotify.xcodeproj -scheme SmartHomeNotify -configuration Debug \
    -destination "id=$DEVICE" -derivedDataPath "$DD" -allowProvisioningUpdates \
    CURRENT_PROJECT_VERSION="$(date +%Y%m%d.%H%M)" \
    build | grep -E "error:|warning: .*(sign|provision)|BUILD (SUCCEEDED|FAILED)" || true
APP="$DD/Build/Products/Debug-iphoneos/SmartHomeNotify.app"
[[ -d "$APP" ]] || { echo "error: build failed (run without the grep filter to see why)" >&2; exit 1; }

echo "Installing..."
# The wireless link sometimes drops mid-install ("Connection invalid"); one
# retry is usually enough.
xcrun devicectl device install app --device "$DEVICE" "$APP" \
    || { echo "Install failed; retrying once..."; sleep 3;
         xcrun devicectl device install app --device "$DEVICE" "$APP"; }
echo "Launching..."
xcrun devicectl device process launch --device "$DEVICE" "$BUNDLE" \
    || echo "(Installed, but couldn't launch it — the phone may be locked. Open the app by hand.)"
