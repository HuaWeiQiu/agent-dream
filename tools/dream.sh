#!/usr/bin/env bash
# dream.sh — 手动按 thread-id 导出单条 Alma 对话为脱敏 transcript。
# 用法: dream.sh [--advance] <thread-id> [thread-id...]
set -euo pipefail

ADVANCE=0
TIDS=()
TID_RE='^[A-Za-z0-9._-]+$'
for arg in "$@"; do
  if [ "$arg" = "--advance" ]; then
    ADVANCE=1
  else
    if ! [[ "$arg" =~ $TID_RE ]] || [[ "$arg" == *".."* ]]; then
      echo "ERROR: invalid thread-id: $arg" >&2
      exit 2
    fi
    TIDS+=("$arg")
  fi
done
[ "${#TIDS[@]}" -gt 0 ] || { echo "用法: $0 [--advance] <thread-id> [thread-id...]" >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
KB="$(python3 "$SCRIPT_DIR/dream_config.py" --kb-dir)"
STAGE="$KB/.dream/transcripts" STATE="$KB/.dream/state.json" MAX_PAGES="${MAX_PAGES:-200}"
mkdir -p "$STAGE"
DATE=$(date +%Y-%m-%d)

for TID in "${TIDS[@]}"; do
  OUT="$STAGE/${DATE}-${TID}.txt" TMP="$STAGE/${DATE}-${TID}.txt.tmp.$$"
  : > "$TMP"
  OFFSET=0 PAGES=0 FAILED=0
  while :; do
    PAGES=$((PAGES + 1))
    [ "$PAGES" -le "$MAX_PAGES" ] || { echo "WARN: $TID 达到最大分页上限 MAX_PAGES=$MAX_PAGES，中止翻页" >&2; break; }
    if ! PAGE=$(alma thread messages "$TID" 30 --full --offset "$OFFSET" 2>&1); then
      echo "ERROR: 导出 $TID (offset=$OFFSET) 失败: $PAGE" >&2
      FAILED=1; break
    fi
    printf '%s\n\n' "$PAGE" >> "$TMP"
    TOTAL=$(printf '%s\n' "$PAGE" | grep -o 'total=[0-9]*' | head -1 | cut -d= -f2 || true)
    OFFSET=$((OFFSET + 30))
    { [ -n "$TOTAL" ] && [ "$OFFSET" -ge "$TOTAL" ]; } && break
    grep -q "END OF MESSAGE PAGES" <<< "$PAGE" && break
    { [ -z "$TOTAL" ] && [ -z "$(printf '%s' "$PAGE" | tr -d '[:space:]')" ]; } && break
  done
  if [ "$FAILED" -eq 0 ] && [ -s "$TMP" ]; then
    python3 -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from dream_io import atomic_write_text, redact_secrets; s, d = Path(sys.argv[2]), Path(sys.argv[3]); atomic_write_text(d, redact_secrets(s.read_text(encoding="utf-8", errors="replace"))); s.unlink()' "$SCRIPT_DIR" "$TMP" "$OUT"
    echo "exported: $OUT ($(wc -c < "$OUT" | tr -d ' ') bytes)"
  else
    rm -f "$TMP"
    [ "$FAILED" -eq 0 ] && echo "EMPTY: $TID"
  fi
done

if [ "$ADVANCE" -eq 1 ]; then
  python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from dream_io import load_json, now_iso, save_json; s = load_json(sys.argv[2], {}); s = s if isinstance(s, dict) else {}; s["last_run"] = now_iso(); save_json(sys.argv[2], s, indent=1); print("next window starts at:", s["last_run"])' "$SCRIPT_DIR" "$STATE"
else
  echo "window unchanged (KB_DIR=$KB); run dream_gate.sh mark-done after distillation & validate.py pass"
fi
