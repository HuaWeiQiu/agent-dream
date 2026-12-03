#!/usr/bin/env bash
# build.sh — 把 main.swift 编成独立 .app 放进 /Applications。
# 幂等；重复跑会覆盖。只依赖 Xcode Command Line Tools（swiftc）。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="/Applications/dream.app"
BIN="$APP/Contents/MacOS/dream"
mkdir -p "$APP/Contents/MacOS"
swiftc -O "$HERE/main.swift" -o "$BIN" 2>&1 | grep -v "warning:" || true
cat > "$APP/Contents/Info.plist" << 'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>dream</string>
  <key>CFBundleDisplayName</key><string>dream</string>
  <key>CFBundleIdentifier</key><string>dev.agent-dream.panel</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>dream</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSUIElement</key><false/>
</dict></plist>
PLIST
echo "built → $APP"
echo "首次打开若被 Gatekeeper 拦：xattr -dr com.apple.quarantine \"$APP\""
