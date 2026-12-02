#!/usr/bin/env bash
# dream.sh — 把 thread 导出成 transcript。
# 导出结果不落在仓库里:默认写到知识库的 .dream/transcripts/,可用 KB_DIR 覆盖。
# 注意:默认不推进 state.json 窗口(防止后续蒸馏/校验失败导致漏算),
# 请在蒸馏 + validate.py 全过后执行 `dream_gate.sh mark-done`,或显式传 `--advance`。
set -euo pipefail

ADVANCE=0
TIDS=()
for arg in "$@"; do
  if [ "$arg" = "--advance" ]; then
    ADVANCE=1
  else
    TIDS+=("$arg")
  fi
done

if [ "${#TIDS[@]}" -eq 0 ]; then
  echo "用法: $0 [--advance] <thread-id> [thread-id...]" >&2
  exit 2
fi

if [ -n "${KB_DIR:-}" ]; then
  KB="$KB_DIR"
elif [ -d "$HOME/knowledge" ]; then
  KB="$HOME/knowledge"
elif [ -d "$HOME/Documents/Alma/knowledge" ]; then
  KB="$HOME/Documents/Alma/knowledge"
else
  KB="$HOME/knowledge"
fi

STAGE="$KB/.dream/transcripts"
STATE="$KB/.dream/state.json"
MAX_PAGES="${MAX_PAGES:-200}"
mkdir -p "$STAGE"
DATE=$(date +%Y-%m-%d)

for TID in "${TIDS[@]}"; do
  OUT="$STAGE/${DATE}-${TID}.txt"
  TMP="${OUT}.tmp.$$"
  : > "$TMP"
  OFFSET=0
  PAGES=0
  FAILED=0
  while :; do
    PAGES=$((PAGES + 1))
    if [ "$PAGES" -gt "$MAX_PAGES" ]; then
      echo "WARN: $TID 达到最大分页上限 MAX_PAGES=$MAX_PAGES，中止翻页" >&2
      break
    fi
    if ! PAGE=$(alma thread messages "$TID" 30 --full --offset "$OFFSET" 2>&1); then
      echo "ERROR: 导出 $TID (offset=$OFFSET) 失败: $PAGE" >&2
      FAILED=1
      break
    fi
    printf '%s\n\n' "$PAGE" >> "$TMP"
    TOTAL=$(printf '%s\n' "$PAGE" | grep -o 'total=[0-9]*' | head -1 | cut -d= -f2 || true)
    OFFSET=$((OFFSET + 30))
    if [ -n "$TOTAL" ] && [ "$OFFSET" -ge "$TOTAL" ]; then
      break
    fi
    if grep -q "END OF MESSAGE PAGES" <<< "$PAGE"; then
      break
    fi
    if [ -z "$TOTAL" ] && [ -z "$(printf '%s' "$PAGE" | tr -d '[:space:]')" ]; then
      break
    fi
  done
  if [ "$FAILED" -eq 0 ] && [ -s "$TMP" ]; then
    mv "$TMP" "$OUT"
    echo "exported: $OUT ($(wc -c < "$OUT" | tr -d ' ') bytes)"
  else
    rm -f "$TMP"
    if [ "$FAILED" -eq 0 ]; then
      echo "EMPTY: $TID"
    fi
  fi
done

if [ "$ADVANCE" -eq 1 ]; then
  python3 - "$STATE" << 'PY'
import datetime, json, os, sys
p = sys.argv[1]
try:
    with open(p, encoding="utf-8") as f:
        s = json.load(f)
except Exception:
    s = {}
s["last_run"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
tmp = f"{p}.tmp.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(s, f, ensure_ascii=False, indent=1)
os.replace(tmp, p)
print("next window starts at:", s["last_run"])
PY
else
  echo "window unchanged (KB_DIR=$KB); run dream_gate.sh mark-done after distillation & validate.py pass"
fi
