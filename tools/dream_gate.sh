#!/usr/bin/env bash
# dream_gate.sh — dream 触发闸门:判断"该不该跑 dream",汇总多源导出,并管理 pending 与窗口推进。
# 设计依据 Anthropic dreaming cookbook:增量窗口 + 冷静期 + Token 预算 + 失败保留重试。
# 用法:
#   dream_gate.sh check              → 输出 RUN/SKIP + 待蒸馏队列数量(rc=0)
#   dream_gate.sh pending            → 列出 .dream/pending.json 中待蒸馏 transcript
#   dream_gate.sh export             → 导出多源增量会话到 .dream/transcripts/ 并记入 pending.json
#   dream_gate.sh mark-done [file..]         → 标记指定文件(或全部)蒸馏完成;队列清空时推进 last_run
#   dream_gate.sh history [--limit N]        → 查看最近蒸馏快照历史
#   dream_gate.sh undo [--run-id ID] [--force] → 回滚指定(或最近)一次蒸馏快照
#   dream_gate.sh salvage [list|dismiss|restore ...] → 管理治理闸门抢救出的高价值内容块
# 环境变量:
#   KB_DIR              知识库根目录(默认 ~/knowledge,兼容回退 ~/Documents/Alma/knowledge)
#   MIN_HOURS           最小间隔小时数(默认 20)
#   DREAM_SOURCES       导出源列表(默认见 dream_config.py；alma 需显式追加)
#   HEARTBEAT_THREAD    要排除的 Alma 心跳线程 ID(可选)
#   MIN_IDLE_MINUTES    活跃会话冷静期分钟数(默认 30)
#   MAX_LOOKBACK_DAYS   停跑重启最大回看天数(默认 7)
#   MAX_SESSIONS        单次最多导出会话数
#   MAX_EST_TOKENS      单次预估 Token 预算上限
#   MAX_SINGLE_SESSION_TOKENS 单会话 Token 硬顶
#   MAX_BYTES           单份分片字节上限
#   （以上默认值统一来自 tools/dream_config.py，并读取 $KB_DIR/.dream/always-on.env 覆盖，
#     保证手动导出与夜间 Always-On 唤醒的切片口径一致）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
KB_DIR="$(python3 "$SCRIPT_DIR/dream_config.py" --kb-dir)"
export KB_DIR
export KB="$KB_DIR"

# 本机运行参数：命令行环境变量 > always-on.env > dream_config.py 默认值（见 dream_env.sh）
# shellcheck source=dream_env.sh
source "$SCRIPT_DIR/dream_env.sh"
dream_load_env "$KB_DIR/.dream/always-on.env"

STATE="$KB_DIR/.dream/state.json"
HEARTBEAT_THREAD="${HEARTBEAT_THREAD:-}"
CMD="${1:-check}"
shift || true

if [ "$CMD" = "pending" ]; then
  exec python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --list-pending
fi

if [ "$CMD" = "mark-done" ]; then
  if [ "$#" -gt 0 ]; then
    exec python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --complete "$@"
  else
    exec python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --complete
  fi
fi

if [ "$CMD" = "history" ] || [ "$CMD" = "undo" ] || [ "$CMD" = "salvage" ]; then
  if [ "$#" -gt 0 ]; then
    exec python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" "$CMD" "$@"
  else
    exec python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" "$CMD"
  fi
fi

last_run=$(python3 - "$STATE" << 'PY' 2>/dev/null || echo ""
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    print(json.load(f).get("last_run", ""))
PY
)
if [ -z "$last_run" ]; then echo "SKIP no-state ($STATE)"; exit 0; fi

hours_since=$(python3 - "$last_run" << 'PY'
import datetime, sys
lr = datetime.datetime.fromisoformat(sys.argv[1])
now = datetime.datetime.now().astimezone()
print((now - lr).total_seconds() / 3600)
PY
)

is_due() {
  python3 - "$hours_since" "$MIN_HOURS" << 'PY'
import sys
sys.exit(0 if float(sys.argv[1]) >= float(sys.argv[2]) else 1)
PY
}

has_source() {
  case ",$DREAM_SOURCES," in
    *,"$1",*) return 0 ;;
    *) return 1 ;;
  esac
}

case "$CMD" in
check)
  PENDING_CNT=$(python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --list-pending | tail -n 1)
  if is_due; then
    echo "RUN hours_since=$hours_since sources=$DREAM_SOURCES ($PENDING_CNT)"
  else
    echo "SKIP hours_since=$hours_since min=$MIN_HOURS ($PENDING_CNT)"
  fi
  ;;
export)
  if is_due; then
    EXPORTED_ANY=0

    # 1) Alma threads（需显式把 alma 加进 DREAM_SOURCES，且本机装有 alma CLI）
    #    注意：dream.sh 目前整线程导出，不做增量游标 / Token 预算 / REDACT 脱敏 / trust 头标，
    #    因此 alma 不在 dream_config.py 的默认源列表里，避免夜间无预算地导出未脱敏的长线程。
    if has_source "alma" && command -v alma >/dev/null 2>&1; then
      THREADS=()
      # 过滤脚本走 -c、线程 JSON 走管道：旧写法 `cmd | python3 - <<'PY'` 里 heredoc 会覆盖管道输入
      # （shellcheck SC2259），json.load(sys.stdin) 永远读到 EOF，alma 源实际从未导出过任何线程。
      ALMA_FILTER_PY='
import datetime, json, sys
try:
    ts = json.load(sys.stdin)
except Exception:
    sys.exit(0)
lr = datetime.datetime.fromisoformat(sys.argv[1])
hb = sys.argv[2]
lookback = int(sys.argv[3])
if lookback > 0:
    floor = datetime.datetime.now().astimezone() - datetime.timedelta(days=lookback)
    if lr < floor:
        lr = floor
for t in ts if isinstance(ts, list) else []:
    tid = t.get("id", "")
    if not tid or (hb and tid == hb):
        continue
    up = t.get("updatedAt", "")
    try:
        u = datetime.datetime.fromisoformat(up.replace("Z", "+00:00")).astimezone()
    except Exception:
        continue
    if u > lr:
        print(tid)
'
      while IFS= read -r tid; do
        [ -n "$tid" ] && THREADS+=("$tid")
      done < <( (alma threads --json 2>/dev/null || true) | python3 -c "$ALMA_FILTER_PY" "$last_run" "$HEARTBEAT_THREAD" "$MAX_LOOKBACK_DAYS")
      if [ "${#THREADS[@]}" -gt 0 ]; then
        echo "EXPORTING [alma]: ${THREADS[*]}"
        ALMA_OUT=$("$SCRIPT_DIR/dream.sh" "${THREADS[@]}")
        printf '%s\n' "$ALMA_OUT"
        ALMA_FILES=()
        while IFS= read -r fpath; do
          [ -n "$fpath" ] && ALMA_FILES+=("$fpath")
        done < <(printf '%s\n' "$ALMA_OUT" | sed -n 's/^exported: \([^ ]*\) .*/\1/p')
        if [ "${#ALMA_FILES[@]}" -gt 0 ]; then
          python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --add-pending "${ALMA_FILES[@]}" >/dev/null
          EXPORTED_ANY=1
        fi
      fi
    fi

    # 2) 本地多源会话 (claude / codex / antigravity / kimi / dsh / zcode / cursor)
    LOCAL_SOURCES=""
    for s in claude codex antigravity kimi dsh zcode cursor; do
      if has_source "$s"; then
        LOCAL_SOURCES="${LOCAL_SOURCES:+$LOCAL_SOURCES,}$s"
      fi
    done
    if [ -n "$LOCAL_SOURCES" ] && [ -f "$SCRIPT_DIR/export_sessions.py" ]; then
      OUT=$(python3 "$SCRIPT_DIR/export_sessions.py" \
        --kb-dir "$KB_DIR" \
        --sources "$LOCAL_SOURCES" \
        --min-idle-minutes "$MIN_IDLE_MINUTES" \
        --max-lookback-days "$MAX_LOOKBACK_DAYS" \
        --max-sessions "$MAX_SESSIONS" \
        --max-est-tokens "$MAX_EST_TOKENS" \
        --max-single-session-tokens "$MAX_SINGLE_SESSION_TOKENS" \
        --max-bytes "$MAX_BYTES")
      printf '%s\n' "$OUT"
      if ! printf '%s\n' "$OUT" | grep -q '^total: 0 session(s)'; then
        EXPORTED_ANY=1
      fi
    fi

    if [ "$EXPORTED_ANY" -eq 0 ]; then
      echo "RUN no-new-sessions (window $hours_since h, sources=$DREAM_SOURCES) — 若 pending 为空则推进窗口避免空转"
      python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --complete >/dev/null 2>&1 || true
    fi
  else
    echo "SKIP hours_since=$hours_since min=$MIN_HOURS"
  fi
  ;;
*)
  echo "未知命令: $CMD (支持: check | pending | export | mark-done [file..] | history | undo | salvage)" >&2
  exit 2
  ;;
esac
