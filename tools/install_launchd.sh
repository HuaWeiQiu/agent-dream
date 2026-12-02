#!/usr/bin/env bash
# install_launchd.sh — 在 macOS 上安装/卸载/查看 agent-dream Always-On 定时唤醒任务。
# 用法：
#   ./tools/install_launchd.sh install [HOUR] [MINUTE]   # 默认每天 03:30 唤醒（0 token 预检）
#   ./tools/install_launchd.sh uninstall
#   ./tools/install_launchd.sh status
set -euo pipefail

CMD="${1:-status}"
HOUR="${2:-3}"
MINUTE="${3:-30}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LABEL="com.agent-dream.always-on"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
UID_NUM="$(id -u)"

if [ -n "${KB_DIR:-}" ]; then
  KB="$KB_DIR"
elif [ -d "$HOME/knowledge" ]; then
  KB="$HOME/knowledge"
else
  KB="$HOME/knowledge"
fi
LOG_DIR="$KB/.dream/logs"

case "$CMD" in
  install)
    mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"
    cat > "$PLIST" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${REPO_DIR}/tools/dream_always_on.sh</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>KB_DIR</key>
    <string>${KB}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:${HOME}/.local/bin:${HOME}/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>${HOUR}</integer>
    <key>Minute</key>
    <integer>${MINUTE}</integer>
  </dict>
  <key>ProcessType</key>
  <string>Background</string>
  <key>LowPriorityIO</key>
  <true/>
  <key>Nice</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/launchd-stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/launchd-stderr.log</string>
</dict>
</plist>
EOF
    launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
    launchctl bootstrap "gui/${UID_NUM}" "$PLIST"
    echo "Installed & loaded: $PLIST (daily at $(printf '%02d:%02d' "$HOUR" "$MINUTE"))"
    ;;
  uninstall)
    launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Uninstalled: $LABEL"
    ;;
  status)
    echo "Plist: $PLIST ($( [ -f "$PLIST" ] && echo exists || echo missing ))"
    launchctl print "gui/${UID_NUM}/${LABEL}" 2>/dev/null | grep -E "state =|last exit code|path =|active count" || echo "launchd: not loaded"
    ;;
  *)
    echo "用法: $0 [install [HOUR] [MINUTE] | uninstall | status]" >&2
    exit 2
    ;;
esac
