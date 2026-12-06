#!/usr/bin/env bash
# dream_gate.sh — dream 触发闸门：check | pending | export | mark-done | history | undo | salvage | quarantine | sim | correct
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
KB_DIR="$(python3 "$SCRIPT_DIR/dream_config.py" --kb-dir)"
export KB_DIR KB="$KB_DIR"
# shellcheck source=dream_env.sh
source "$SCRIPT_DIR/dream_env.sh"
dream_load_env "$KB_DIR/.dream/always-on.env"

STATE="$KB_DIR/.dream/state.json" HEARTBEAT_THREAD="${HEARTBEAT_THREAD:-}" CMD="${1:-check}"
shift || true

case "$CMD" in
  pending) exec python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --list-pending ;;
  mark-done) exec python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --complete ${1+"$@"} ;;
  history|undo|salvage) exec python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" "$CMD" ${1+"$@"} ;;
  quarantine) exec python3 "$SCRIPT_DIR/dream_compiler.py" --kb-dir "$KB_DIR" quarantine ${1+"$@"} ;;
  sim) exec python3 "$SCRIPT_DIR/dream_sim.py" --kb-dir "$KB_DIR" ${1+"$@"} ;;
  correct) exec python3 "$SCRIPT_DIR/dream_correct.py" --kb-dir "$KB_DIR" ${1+"$@"} ;;
  check|export) ;;
  *) echo "未知命令: $CMD (支持: check | pending | export | mark-done [file..] | history | undo | salvage | quarantine | sim | correct)" >&2; exit 2 ;;
esac

GATE_INFO=$(python3 - "$SCRIPT_DIR" "$KB_DIR" "$MIN_HOURS" << 'PY'
import datetime, pathlib, sys
sys.path.insert(0, sys.argv[1])
from dream_io import parse_iso_dt
import dream_store
st = dream_store.load_state(pathlib.Path(sys.argv[2]), readonly=True)
lr = parse_iso_dt(st.get("last_run") if isinstance(st, dict) else None, utc=True)
if lr is None:
    print("NO_STATE 0")
else:
    hrs = (datetime.datetime.now(datetime.timezone.utc) - lr).total_seconds() / 3600
    print(f"{'DUE' if hrs >= float(sys.argv[3]) else 'WAIT'} {hrs}")
PY
)
read -r GATE_STATUS hours_since <<< "$GATE_INFO"
[ "$GATE_STATUS" = "NO_STATE" ] && { echo "SKIP no-state ($KB_DIR)"; exit 0; }

case "$CMD" in
  check)
    PENDING_CNT=$(python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --list-pending | tail -n 1)
    if [ "$GATE_STATUS" = "DUE" ]; then echo "RUN hours_since=$hours_since sources=$DREAM_SOURCES ($PENDING_CNT)"
    else echo "SKIP hours_since=$hours_since min=$MIN_HOURS ($PENDING_CNT)"; fi ;;
  export)
    [ "$GATE_STATUS" = "DUE" ] || { echo "SKIP hours_since=$hours_since min=$MIN_HOURS"; exit 0; }
    EXPORTED_ANY=0 LOCAL_SOURCES=""
    for s in alma claude codex antigravity kimi dsh zcode cursor; do
      case ",$DREAM_SOURCES," in *,"$s",*) LOCAL_SOURCES="${LOCAL_SOURCES:+$LOCAL_SOURCES,}$s" ;; esac
    done
    if [ -n "$LOCAL_SOURCES" ] && [ -f "$SCRIPT_DIR/export_sessions.py" ]; then
      EXTRA_ARGS=()
      [ -n "$HEARTBEAT_THREAD" ] && EXTRA_ARGS+=(--exclude "$HEARTBEAT_THREAD")
      OUT=$(python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --sources "$LOCAL_SOURCES" \
        --min-idle-minutes "$MIN_IDLE_MINUTES" --max-lookback-days "$MAX_LOOKBACK_DAYS" \
        --max-sessions "$MAX_SESSIONS" --max-est-tokens "$MAX_EST_TOKENS" \
        --max-single-session-tokens "$MAX_SINGLE_SESSION_TOKENS" --max-bytes "$MAX_BYTES" \
        ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"})
      printf '%s\n' "$OUT"
      printf '%s\n' "$OUT" | grep -q '^total: 0 session(s)' || EXPORTED_ANY=1
    fi
    if [ "$EXPORTED_ANY" -eq 0 ]; then
      echo "RUN no-new-sessions (window $hours_since h, sources=$DREAM_SOURCES) — 若 pending 为空则推进窗口避免空转"
      python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --complete >/dev/null 2>&1 || true
    fi ;;
esac
