#!/bin/bash
# Builds "Token Tracker.app" (menu bar app) next to this script.
#   ./build.sh            build only
#   ./build.sh install    build, copy into /Applications and launch
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"

APP="Token Tracker.app"
TMP="${TMPDIR:-/tmp}"
BIN="$APP/Contents/MacOS/TokenTracker"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
for arch in arm64 x86_64; do
  swiftc -O -target "$arch-apple-macos13.0" app/main.swift -o "$TMP/TokenTracker-$arch" \
    -module-cache-path "$TMP/tokentracker-cache"
done
lipo -create "$TMP/TokenTracker-arm64" "$TMP/TokenTracker-x86_64" -output "$BIN"
# the app runs tracker.py from this folder
sed "s|__TRACKER_DIR__|$HERE|" app/Info.plist > "$APP/Contents/Info.plist"
codesign --force --sign - "$APP" >/dev/null 2>&1

echo "Built $HERE/$APP"

if [ "${1:-}" = "install" ]; then
  osascript -e 'quit app "Token Tracker"' 2>/dev/null || true
  sleep 1
  rm -rf "/Applications/$APP"
  cp -R "$APP" /Applications/
  open "/Applications/$APP"
  echo "Installed to /Applications and launched"
fi
