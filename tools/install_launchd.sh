#!/usr/bin/env bash
# install_launchd.sh — macOS launchd 定时唤醒任务安装/卸载/状态查询。
# 用法: ./tools/install_launchd.sh [install [HOUR] [MINUTE] | uninstall | status]
set -euo pipefail

CMD="${1:-status}" HOUR="${2:-3}" MINUTE="${3:-30}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LABEL="com.agent-dream.always-on"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
UID_NUM="$(id -u)"
KB="$(python3 "$SCRIPT_DIR/dream_config.py" --kb-dir)"
LOG_DIR="$KB/.dream/logs"

case "$CMD" in
  install)
    NUM_RE='^[0-9]+$'
    [[ "$HOUR" =~ $NUM_RE && "$MINUTE" =~ $NUM_RE ]] || { echo "ERROR: HOUR/MINUTE must be integers: $HOUR $MINUTE" >&2; exit 2; }
    HOUR_NUM=$((10#$HOUR)) MIN_NUM=$((10#$MINUTE))
    [ "$HOUR_NUM" -le 23 ] && [ "$MIN_NUM" -le 59 ] || { echo "ERROR: invalid time: $HOUR:$MINUTE" >&2; exit 2; }
    mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"
    python3 - "$PLIST" "$LABEL" "$REPO_DIR" "$KB" "$HOME" "$LOG_DIR" "$HOUR_NUM" "$MIN_NUM" << 'PY'
import plistlib, sys
from pathlib import Path
plist_p, label, repo, kb, home, log_dir, hour, minute = sys.argv[1:9]
data = {
    "Label": label,
    "ProgramArguments": ["/bin/bash", f"{repo}/tools/dream_always_on.sh"],
    "EnvironmentVariables": {"KB_DIR": kb, "PATH": f"/opt/homebrew/bin:{home}/.local/bin:{home}/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
    "StartCalendarInterval": {"Hour": int(hour), "Minute": int(minute)},
    "ProcessType": "Background", "LowPriorityIO": True, "Nice": 10,
    "StandardOutPath": f"{log_dir}/launchd-stdout.log",
    "StandardErrorPath": f"{log_dir}/launchd-stderr.log",
}
Path(plist_p).write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False))
PY
    launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
    launchctl bootstrap "gui/${UID_NUM}" "$PLIST"
    echo "Installed & loaded: $PLIST (daily at $(printf '%02d:%02d' "$((10#$HOUR))" "$((10#$MINUTE))"))"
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
  *) echo "用法: $0 [install [HOUR] [MINUTE] | uninstall | status]" >&2; exit 2 ;;
esac
