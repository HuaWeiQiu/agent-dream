#!/usr/bin/env bash
# dream_always_on.sh — Always-On 零消耗待机 + 阈值/定时唤醒 Dream 执行器。
# 设计依据：
#   - Anthropic Always-On 蓝图：99% 时间 0 token 休眠，唤醒后先做零 token 预检，未达阈值立即退出
#   - 分级模型降本：Analyzer 用轻量快模型，Organizer 用强模型
#   - 最小权限沙箱：LLM 阶段禁 Bash（仅 Read/Edit/Write/Glob/Grep），防 transcript 提示词注入越权
#   - Google RSI / SIM 护栏：只允许写 meta/sim-proposals.md 提案，绝不自动改全局规则或 Skill
#
# 用法：
#   dream_always_on.sh              # 正常唤醒（预检 -> 导出 -> 蒸馏 -> 校验 -> mark-done -> reindex）
#   dream_always_on.sh --dry-run    # 零 token 预检，只输出 WOULD_RUN / IDLE，不写文件
#   dream_always_on.sh --force      # 跳过 MIN_HOURS 间隔限制，但保留锁、阈值与预算上限
#   dream_always_on.sh --status         # 查看上次自动运行状态、pending 队列、熔断与 launchd 状态
#   dream_always_on.sh --reset-breaker  # 手动重置连续失败熔断器并清零失败计数
set -euo pipefail

export PATH="${PATH:+${PATH}:}/opt/homebrew/bin:$HOME/.local/bin:$HOME/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [ -n "${KB_DIR:-}" ]; then
  KB="$KB_DIR"
elif [ -d "$HOME/knowledge" ]; then
  KB="$HOME/knowledge"
elif [ -d "$HOME/Documents/Alma/knowledge" ]; then
  KB="$HOME/Documents/Alma/knowledge"
else
  KB="$HOME/knowledge"
fi
export KB_DIR="$KB"

# 可选本机配置（不进代码仓）
ENV_FILE="$KB_DIR/.dream/always-on.env"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi

# 默认参数（均可在 always-on.env 或环境变量覆盖）
DREAM_RUNNER="${DREAM_RUNNER:-auto}"                           # auto | claude | codex
ANALYZER_MODEL="${ANALYZER_MODEL:-}"                           # 留空=使用 CLI 默认模型
ORGANIZER_MODEL="${ORGANIZER_MODEL:-}"                         # 留空=使用 CLI 默认模型
ANALYZER_MAX_BUDGET_USD="${ANALYZER_MAX_BUDGET_USD:-10.00}"
ORGANIZER_MAX_BUDGET_USD="${ORGANIZER_MAX_BUDGET_USD:-10.00}"
ANALYZER_CONCURRENCY="${ANALYZER_CONCURRENCY:-2}"
DREAM_SOURCES="${DREAM_SOURCES:-alma,claude,codex,antigravity,kimi,dsh,zcode,cursor}"
MIN_HOURS="${MIN_HOURS:-20}"
MIN_IDLE_MINUTES="${MIN_IDLE_MINUTES:-30}"
MAX_LOOKBACK_DAYS="${MAX_LOOKBACK_DAYS:-7}"
MIN_NEW_SESSIONS="${MIN_NEW_SESSIONS:-1}"
MIN_NEW_TOKENS="${MIN_NEW_TOKENS:-1500}"
MAX_SESSIONS="${MAX_SESSIONS:-6}"
MAX_EST_TOKENS="${MAX_EST_TOKENS:-100000}"
MAX_SINGLE_SESSION_TOKENS="${MAX_SINGLE_SESSION_TOKENS:-60000}"
MAX_BYTES="${MAX_BYTES:-120000}"
MAX_CONSECUTIVE_FAILURES="${MAX_CONSECUTIVE_FAILURES:-5}"     # 连续失败自动熔断阈值（0=关闭熔断）
MAX_SHRINK_RATIO="${MAX_SHRINK_RATIO:-0.25}"                   # 治理闸门允许的单笔记最大萎缩比例
DREAM_NOTIFY="${DREAM_NOTIFY:-1}"                              # 熔断时 macOS 本地通知开关（0=关闭）

# 可选本地/远程 Embedding 参数（默认 off，零外部依赖；export 给 dream_brain.py build --prune）
export DREAM_EMBED_PROVIDER="${DREAM_EMBED_PROVIDER:-off}"
export DREAM_EMBED_MODEL="${DREAM_EMBED_MODEL:-bge-m3}"
if [ -z "${DREAM_EMBED_URL:-}" ]; then
  if [ "$DREAM_EMBED_PROVIDER" = "openai" ]; then
    DREAM_EMBED_URL="https://api.openai.com/v1/embeddings"
  else
    DREAM_EMBED_URL="http://127.0.0.1:11434/api/embed"
  fi
fi
export DREAM_EMBED_URL
export DREAM_EMBED_API_KEY="${DREAM_EMBED_API_KEY:-}"
export DREAM_EMBED_TIMEOUT_MS="${DREAM_EMBED_TIMEOUT_MS:-150}"

DRY_RUN=0
FORCE=0
MODE="run"
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --force) FORCE=1 ;;
    --status) MODE="status" ;;
    --reset-breaker) MODE="reset_breaker" ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数: $arg" >&2
      exit 2
      ;;
  esac
done

DREAM_DIR="$KB_DIR/.dream"
LOGS_DIR="$DREAM_DIR/logs"
LOCK_DIR="$DREAM_DIR/.run.lock"
STATUS_FILE="$DREAM_DIR/last-auto-run.json"
mkdir -p "$DREAM_DIR" "$LOGS_DIR"

write_status() {
  local st="$1"
  local msg="$2"
  local extra_json="${3:-{}}"
  local newly_opened
  newly_opened=$(python3 - "$STATUS_FILE" "$st" "$msg" "$extra_json" "$MAX_CONSECUTIVE_FAILURES" << 'PY'
import datetime, json, os, sys

path, status, msg, extra_raw, max_fail_raw = sys.argv[1:6]
try:
    extra = json.loads(extra_raw)
except Exception:
    extra = {}

try:
    max_failures = int(max_fail_raw)
except Exception:
    max_failures = 5

prev_failures = 0
prev_open = False
prev_opened_at = None
if os.path.isfile(path):
    try:
        with open(path, encoding="utf-8") as f:
            prev = json.load(f)
        if isinstance(prev, dict):
            prev_failures = int(prev.get("consecutive_failures", 0) or 0)
            prev_open = bool(prev.get("circuit_open", False))
            prev_opened_at = prev.get("circuit_opened_at") or None
    except Exception:
        pass

now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

SUCCESS_STATUSES = {"success", "partial_success", "breaker_reset"}
IDLE_STATUSES = {"idle_interval", "idle_below_threshold", "idle_empty_export"}
FAIL_STATUSES = {
    "error_no_runner",
    "analyzer_failed",
    "organizer_failed",
    "validation_failed",
    "governance_failed",
}

newly_opened = False
if status in SUCCESS_STATUSES:
    consecutive_failures = 0
    circuit_open = False
    circuit_opened_at = None
elif status in IDLE_STATUSES:
    consecutive_failures = prev_failures
    circuit_open = prev_open
    circuit_opened_at = prev_opened_at if prev_open else None
elif status in FAIL_STATUSES:
    consecutive_failures = prev_failures + 1
    if max_failures > 0 and consecutive_failures >= max_failures:
        circuit_open = True
        if not prev_open:
            newly_opened = True
            circuit_opened_at = now_iso
        else:
            circuit_opened_at = prev_opened_at or now_iso
    else:
        circuit_open = prev_open
        circuit_opened_at = prev_opened_at if prev_open else None
else:
    consecutive_failures = prev_failures
    circuit_open = prev_open
    circuit_opened_at = prev_opened_at if prev_open else None

payload = {
    "timestamp": now_iso,
    "status": status,
    "message": msg,
}
if isinstance(extra, dict):
    payload.update(extra)
payload["consecutive_failures"] = consecutive_failures
payload["circuit_open"] = circuit_open
if circuit_open and circuit_opened_at:
    payload["circuit_opened_at"] = circuit_opened_at
else:
    payload.pop("circuit_opened_at", None)

tmp = f"{path}.tmp.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
    f.write("\n")
os.replace(tmp, path)
print("1" if newly_opened else "0")
PY
  )
  if [ "${newly_opened:-0}" = "1" ] && [ "${DREAM_NOTIFY:-1}" = "1" ] && [ "$(uname -s)" = "Darwin" ] && command -v osascript >/dev/null 2>&1; then
    (
      osascript \
        -e 'on run argv' \
        -e 'display notification (item 1 of argv) with title "agent-dream"' \
        -e 'end run' \
        -- "Circuit breaker opened after ${st}. Fix root cause then run --reset-breaker." \
        >/dev/null 2>&1 </dev/null || true
    ) &
  fi
}

if [ "$MODE" = "status" ]; then
  echo "=== agent-dream Always-On Status ==="
  echo "KB_DIR:   $KB_DIR"
  echo "REPO_DIR: $REPO_DIR"
  echo "ENV_FILE: $ENV_FILE ($( [ -f "$ENV_FILE" ] && echo present || echo default ))"
  echo "RUNNER:   $DREAM_RUNNER | ANALYZER_MODEL=${ANALYZER_MODEL:-<default>} | ORGANIZER_MODEL=${ORGANIZER_MODEL:-<default>}"
  echo "LOCK:     $( [ -d "$LOCK_DIR" ] && echo "ACTIVE (pid=$(cat "$LOCK_DIR/pid" 2>/dev/null || echo ?))" || echo "free" )"
  python3 - "$STATUS_FILE" "$MAX_CONSECUTIVE_FAILURES" << 'PY'
import json, sys
path, max_raw = sys.argv[1:3]
try:
    max_f = int(max_raw)
except Exception:
    max_f = 5
consec = 0
is_open = False
try:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        consec = int(data.get("consecutive_failures", 0) or 0)
        is_open = bool(data.get("circuit_open", False))
except Exception:
    pass
state = "open" if is_open else "closed"
print(f"BREAKER: {state} (consecutive_failures={consec}/{max_f})")
PY
  python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --list-pending | tail -n 1
  if [ -f "$STATUS_FILE" ]; then
    echo "--- last-auto-run.json ---"
    cat "$STATUS_FILE"
  else
    echo "last-auto-run: (none yet)"
  fi
  if command -v launchctl >/dev/null 2>&1; then
    echo "--- launchd ---"
    launchctl print "gui/$(id -u)/com.agent-dream.always-on" 2>/dev/null | grep -E "state =|last exit code|path =" | head -n 6 || echo "not loaded"
  fi
  exit 0
fi

if [ "$MODE" = "reset_breaker" ]; then
  write_status "breaker_reset" "circuit breaker reset manually"
  echo "BREAKER_RESET consecutive_failures=0 circuit_open=false"
  exit 0
fi

# ---- 进程排他锁（含僵死 PID 清理） ----
acquire_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "$$" > "$LOCK_DIR/pid"
    return 0
  fi
  local old_pid
  old_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || echo "")"
  if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
    echo "SKIP lock-held (pid=$old_pid)"
    return 1
  fi
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR"
  echo "$$" > "$LOCK_DIR/pid"
  return 0
}

release_lock() {
  rm -rf "$LOCK_DIR" 2>/dev/null || true
}

detect_runner() {
  if [ "$DREAM_RUNNER" != "auto" ]; then
    command -v "$DREAM_RUNNER" >/dev/null 2>&1 && { echo "$DREAM_RUNNER"; return 0; }
    return 1
  fi
  if command -v claude >/dev/null 2>&1; then
    echo "claude"; return 0
  fi
  if command -v codex >/dev/null 2>&1; then
    echo "codex"; return 0
  fi
  return 1
}

# ---- 零 Token 预检阶段 ----
if [ "$FORCE" -eq 0 ] && [ -f "$STATUS_FILE" ]; then
  BREAKER_CHECK=$(python3 - "$STATUS_FILE" "$MAX_CONSECUTIVE_FAILURES" << 'PY'
import json, sys
path, max_raw = sys.argv[1:3]
try:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
except Exception:
    sys.exit(0)
if isinstance(data, dict) and bool(data.get("circuit_open", False)):
    consec = int(data.get("consecutive_failures", 0) or 0)
    last_st = str(data.get("status", "unknown") or "unknown")
    print(f"CIRCUIT_OPEN consecutive_failures={consec} max={max_raw} last_status={last_st} — fix root cause then run --reset-breaker or --force")
PY
  )
  if [ -n "$BREAKER_CHECK" ]; then
    echo "$BREAKER_CHECK"
    exit 0
  fi
fi
LOCAL_SOURCES=""
for s in claude codex antigravity kimi dsh zcode cursor; do
  case ",$DREAM_SOURCES," in
    *,"$s",*) LOCAL_SOURCES="${LOCAL_SOURCES:+$LOCAL_SOURCES,}$s" ;;
  esac
done

PENDING_COUNT=$(python3 - "$DREAM_DIR/pending.json" << 'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    print(len(data) if isinstance(data, list) else 0)
except Exception:
    print(0)
PY
)

DUE=1
HOURS_SINCE="unknown"
if [ "$FORCE" -eq 0 ] && [ "$PENDING_COUNT" -eq 0 ]; then
  CHECK_OUT=$(KB_DIR="$KB_DIR" MIN_HOURS="$MIN_HOURS" DREAM_SOURCES="$DREAM_SOURCES" "$SCRIPT_DIR/dream_gate.sh" check)
  HOURS_SINCE=$(printf '%s\n' "$CHECK_OUT" | sed -n 's/.*hours_since=\([^ ]*\).*/\1/p')
  if printf '%s\n' "$CHECK_OUT" | grep -q '^SKIP '; then
    DUE=0
  fi
fi

if [ "$DUE" -eq 0 ]; then
  echo "IDLE interval (hours_since=$HOURS_SINCE < min=$MIN_HOURS, pending=0)"
  [ "$DRY_RUN" -eq 0 ] && write_status "idle_interval" "hours_since=$HOURS_SINCE < min=$MIN_HOURS"
  exit 0
fi

PREFLIGHT_JSON="{}"
NEW_SESSIONS=0
NEW_TOKENS=0
if [ "$PENDING_COUNT" -eq 0 ] && [ -n "$LOCAL_SOURCES" ]; then
  PREFLIGHT_JSON=$(python3 "$SCRIPT_DIR/export_sessions.py" \
    --kb-dir "$KB_DIR" \
    --sources "$LOCAL_SOURCES" \
    --dry-run \
    --json-summary \
    --min-idle-minutes "$MIN_IDLE_MINUTES" \
    --max-lookback-days "$MAX_LOOKBACK_DAYS" \
    --max-sessions "$MAX_SESSIONS" \
    --max-est-tokens "$MAX_EST_TOKENS" \
    --max-single-session-tokens "$MAX_SINGLE_SESSION_TOKENS" \
    --max-bytes "$MAX_BYTES")
  read -r NEW_SESSIONS NEW_TOKENS < <(python3 - "$PREFLIGHT_JSON" << 'PY'
import json, sys
d = json.loads(sys.argv[1])
print(int(d.get("sessions", 0)), int(d.get("est_tokens", 0)))
PY
  )
fi

if [ "$PENDING_COUNT" -eq 0 ] && { [ "$NEW_SESSIONS" -lt "$MIN_NEW_SESSIONS" ] || [ "$NEW_TOKENS" -lt "$MIN_NEW_TOKENS" ]; }; then
  echo "IDLE below-threshold (sessions=$NEW_SESSIONS<$MIN_NEW_SESSIONS or tokens=$NEW_TOKENS<$MIN_NEW_TOKENS)"
  [ "$DRY_RUN" -eq 0 ] && write_status "idle_below_threshold" "sessions=$NEW_SESSIONS tokens=$NEW_TOKENS" "$PREFLIGHT_JSON"
  exit 0
fi

RUNNER="$(detect_runner || true)"
if [ "$DRY_RUN" -eq 1 ]; then
  echo "WOULD_RUN runner=${RUNNER:-<missing>} pending=$PENDING_COUNT new_sessions=$NEW_SESSIONS new_tokens=$NEW_TOKENS analyzer_model=${ANALYZER_MODEL:-<default>} organizer_model=${ORGANIZER_MODEL:-<default>}"
  exit 0
fi

if [ -z "$RUNNER" ]; then
  echo "ERROR: no supported headless runner found (claude/codex)" >&2
  write_status "error_no_runner" "DREAM_RUNNER=$DREAM_RUNNER not found in PATH"
  exit 1
fi

if ! acquire_lock; then
  exit 0
fi
trap release_lock EXIT

RUN_TS="$(date +%Y-%m-%d-%H%M%S)"
LOG_FILE="$LOGS_DIR/dream-$RUN_TS.log"
exec > >(tee -a "$LOG_FILE") 2>&1

echo "=== Always-On Dream Wakeup ($RUN_TS) ==="
echo "runner=$RUNNER analyzer_model=${ANALYZER_MODEL:-<default>} organizer_model=${ORGANIZER_MODEL:-<default>}"
echo "pending_before=$PENDING_COUNT preflight_sessions=$NEW_SESSIONS preflight_tokens=$NEW_TOKENS"

# ---- 1. 导出增量会话（如无遗留 pending） ----
if [ "$PENDING_COUNT" -eq 0 ]; then
  KB_DIR="$KB_DIR" \
  MIN_HOURS=0 \
  DREAM_SOURCES="$DREAM_SOURCES" \
  MIN_IDLE_MINUTES="$MIN_IDLE_MINUTES" \
  MAX_LOOKBACK_DAYS="$MAX_LOOKBACK_DAYS" \
  MAX_SESSIONS="$MAX_SESSIONS" \
  MAX_EST_TOKENS="$MAX_EST_TOKENS" \
  MAX_SINGLE_SESSION_TOKENS="$MAX_SINGLE_SESSION_TOKENS" \
  MAX_BYTES="$MAX_BYTES" \
    "$SCRIPT_DIR/dream_gate.sh" export
fi

PENDING_FILES=()
while IFS= read -r fn; do
  [ -n "$fn" ] && PENDING_FILES+=("$fn")
done < <(python3 - "$DREAM_DIR/pending.json" << 'PY'
import json, sys
try:
    for x in json.load(open(sys.argv[1], encoding="utf-8")):
        if str(x).strip():
            print(str(x).strip())
except Exception:
    pass
PY
)

if [ "${#PENDING_FILES[@]}" -eq 0 ]; then
  echo "No pending transcripts after export; exiting cleanly."
  write_status "idle_empty_export" "export produced 0 pending files"
  exit 0
fi

# 记录蒸馏前的时间戳锚点，用于精准定位本轮改动/新增的笔记
MARKER_FILE="$DREAM_DIR/.run-marker.$$"
RUN_TMP_DIR="$DREAM_DIR/.run-tmp.$$"
touch "$MARKER_FILE"
mkdir -p "$RUN_TMP_DIR"
trap 'rm -f "$MARKER_FILE"; rm -rf "$RUN_TMP_DIR"; release_lock' EXIT

SNAPSHOT_TAKEN=0
rollback_snapshot_if_taken() {
  if [ "$SNAPSHOT_TAKEN" -eq 1 ] && [ -f "$SCRIPT_DIR/dream_governance.py" ]; then
    echo "Rolling back governance snapshot (run_id=$RUN_TS)..." >&2
    python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" undo --run-id "$RUN_TS" --force || true
    SNAPSHOT_TAKEN=0
  fi
}

# 蒸馏前整库快照（用于治理 diff 校验与违规自动回滚）
if [ -f "$SCRIPT_DIR/dream_governance.py" ]; then
  echo "--- Snapshot (run_id=$RUN_TS) ---"
  if ! python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" snapshot --run-id "$RUN_TS"; then
    echo "ERROR: Governance snapshot failed for run $RUN_TS; aborting before Analyzer." >&2
    rollback_snapshot_if_taken
    write_status "governance_failed" "governance snapshot failed for run $RUN_TS"
    exit 1
  fi
  SNAPSHOT_TAKEN=1
fi

run_llm_prompt() {
  local role="$1"
  local model="$2"
  local budget="$3"
  local prompt_text="$4"

  if [ "$RUNNER" = "claude" ]; then
    local cmd=(
      claude -p
      --no-session-persistence
      --permission-mode acceptEdits
      --allowed-tools "Read,Edit,Write,Glob,Grep"
      --add-dir "$KB_DIR"
    )
    if [ -n "$budget" ] && [ "$budget" != "0" ] && [ "$budget" != "0.0" ] && [ "$budget" != "0.00" ]; then
      cmd+=(--max-budget-usd "$budget")
    fi
    if [ -n "$model" ]; then
      cmd+=(--model "$model")
    fi
    (cd "$KB_DIR" && AGENT_DREAM_NO_HOOK=1 printf '%s' "$prompt_text" | AGENT_DREAM_NO_HOOK=1 "${cmd[@]}")
  elif [ "$RUNNER" = "codex" ]; then
    local cmd=(codex exec -C "$KB_DIR" --skip-git-repo-check -s workspace-write)
    if [ -n "$model" ]; then
      cmd+=(-m "$model")
    fi
    cmd+=(-)
    printf '%s' "$prompt_text" | "${cmd[@]}"
  else
    echo "ERROR: unsupported runner $RUNNER" >&2
    return 1
  fi
}

# ---- 2. Analyzer 阶段（轻量模型按并发槽位蒸馏，兼容 macOS Bash 3.2） ----
ANALYZER_TMPL="$REPO_DIR/prompts/analyzer.zh.md"
ANALYZED_OK=()
ANALYZED_FAIL=()
CONC="$ANALYZER_CONCURRENCY"
if ! [[ "$CONC" =~ ^[0-9]+$ ]] || [ "$CONC" -lt 1 ]; then
  CONC=1
fi
echo "analyzer_concurrency=$CONC pending_files=${#PENDING_FILES[@]}"

ACTIVE_PIDS=()
count_running_pids() {
  local cnt=0
  local p
  if [ "${#ACTIVE_PIDS[@]}" -gt 0 ]; then
    for p in "${ACTIVE_PIDS[@]}"; do
      if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
        cnt=$((cnt + 1))
      fi
    done
  fi
  echo "$cnt"
}

JOB_IDX=0
JOB_FILES=()
for fn in "${PENDING_FILES[@]}"; do
  TPATH="$DREAM_DIR/transcripts/$fn"
  if [ ! -f "$TPATH" ]; then
    echo "WARN: pending transcript missing on disk, skipping: $TPATH"
    ANALYZED_FAIL+=("$fn")
    continue
  fi
  JOB_IDX=$((JOB_IDX + 1))
  JOB_FILES+=("$fn")
  OUT_LOG="$RUN_TMP_DIR/analyzer-${JOB_IDX}.log"
  RC_FILE="$RUN_TMP_DIR/analyzer-${JOB_IDX}.rc"

  if [ "$CONC" -le 1 ] || [ "${#PENDING_FILES[@]}" -le 1 ]; then
    echo "--- Analyzer: $fn ---"
    PROMPT=$(python3 - "$ANALYZER_TMPL" "$TPATH" "$KB_DIR" << 'PY'
import sys
tmpl = open(sys.argv[1], encoding="utf-8").read()
out = tmpl.replace("{transcript_path}", sys.argv[2]).replace("{mem_dir}", sys.argv[3])
out += f"\n\n现在开始执行：只处理 {sys.argv[2]}，共享记忆目录在 {sys.argv[3]}。严禁修改知识库目录之外的任何文件。\n"
print(out)
PY
    )
    if run_llm_prompt "analyzer" "$ANALYZER_MODEL" "$ANALYZER_MAX_BUDGET_USD" "$PROMPT"; then
      ANALYZED_OK+=("$fn")
    else
      echo "ERROR: Analyzer failed on $fn" >&2
      ANALYZED_FAIL+=("$fn")
    fi
  else
    while [ "$(count_running_pids)" -ge "$CONC" ]; do
      sleep 1
    done
    (
      echo "--- Analyzer [${JOB_IDX}/${#PENDING_FILES[@]}]: $fn ---"
      PROMPT=$(python3 - "$ANALYZER_TMPL" "$TPATH" "$KB_DIR" << 'PY'
import sys
tmpl = open(sys.argv[1], encoding="utf-8").read()
out = tmpl.replace("{transcript_path}", sys.argv[2]).replace("{mem_dir}", sys.argv[3])
out += f"\n\n现在开始执行：只处理 {sys.argv[2]}，共享记忆目录在 {sys.argv[3]}。严禁修改知识库目录之外的任何文件。\n"
print(out)
PY
      )
      if run_llm_prompt "analyzer" "$ANALYZER_MODEL" "$ANALYZER_MAX_BUDGET_USD" "$PROMPT"; then
        echo "0" > "$RC_FILE"
      else
        echo "ERROR: Analyzer failed on $fn" >&2
        echo "1" > "$RC_FILE"
      fi
    ) > "$OUT_LOG" 2>&1 &
    ACTIVE_PIDS+=("$!")
  fi
done

if [ "$CONC" -gt 1 ] && [ "${#PENDING_FILES[@]}" -gt 1 ] && [ "$JOB_IDX" -gt 0 ]; then
  if [ "${#ACTIVE_PIDS[@]}" -gt 0 ]; then
    for p in "${ACTIVE_PIDS[@]}"; do
      [ -n "$p" ] && wait "$p" || true
    done
  fi
  for ((idx = 1; idx <= JOB_IDX; idx++)); do
    if [ "$idx" -gt "${#JOB_FILES[@]}" ]; then
      break
    fi
    fn="${JOB_FILES[$((idx - 1))]}"
    OUT_LOG="$RUN_TMP_DIR/analyzer-${idx}.log"
    RC_FILE="$RUN_TMP_DIR/analyzer-${idx}.rc"
    [ -f "$OUT_LOG" ] && cat "$OUT_LOG"
    rc="$(cat "$RC_FILE" 2>/dev/null || echo 1)"
    if [ "$rc" = "0" ]; then
      ANALYZED_OK+=("$fn")
    else
      ANALYZED_FAIL+=("$fn")
    fi
  done
fi

if [ "${#ANALYZED_OK[@]}" -eq 0 ]; then
  echo "ERROR: All analyzer runs failed; keeping pending.json intact." >&2
  rollback_snapshot_if_taken
  write_status "analyzer_failed" "0/${#PENDING_FILES[@]} transcripts analyzed"
  exit 1
fi

# ---- 3. Organizer 阶段（强模型合并去重 + SIM 提案整理 + _index.md） ----
echo "--- Organizer ---"
ORG_TMPL="$REPO_DIR/prompts/organizer.zh.md"
ORG_PROMPT=$(python3 - "$ORG_TMPL" "$KB_DIR" << 'PY'
import sys
tmpl = open(sys.argv[1], encoding="utf-8").read()
out = tmpl.replace("{mem_dir}", sys.argv[2])
out += f"\n\n现在开始整理共享记忆目录 {sys.argv[2]}。严禁修改知识库目录之外的任何文件。\n"
print(out)
PY
)
if ! run_llm_prompt "organizer" "$ORGANIZER_MODEL" "$ORGANIZER_MAX_BUDGET_USD" "$ORG_PROMPT"; then
  echo "ERROR: Organizer failed; keeping pending.json intact." >&2
  rollback_snapshot_if_taken
  write_status "organizer_failed" "organizer returned non-zero"
  exit 1
fi

# ---- 4. 硬闸门校验（针对本轮所有新建/改动笔记 + _index.md） ----
echo "--- Validate (deep + strict-layout) ---"
TOUCHED=()
while IFS= read -r f; do
  [ -n "$f" ] && TOUCHED+=("$f")
done < <(find "$KB_DIR" -path "$KB_DIR/.dream" -prune -o -type f -name '*.md' -newer "$MARKER_FILE" -print | sort)

# 总是包含 _index.md
if [ -f "$KB_DIR/_index.md" ]; then
  HAS_IDX=0
  if [ "${#TOUCHED[@]}" -gt 0 ]; then
    for f in "${TOUCHED[@]}"; do
      [ "$f" = "$KB_DIR/_index.md" ] && HAS_IDX=1
    done
  fi
  [ "$HAS_IDX" -eq 0 ] && TOUCHED+=("$KB_DIR/_index.md")
fi

FAILED_FILES=()
if [ "${#TOUCHED[@]}" -gt 0 ]; then
  for f in "${TOUCHED[@]}"; do
    if ! python3 "$SCRIPT_DIR/validate.py" --check --mode deep --strict-layout --root "$KB_DIR" --file "$f"; then
      FAILED_FILES+=("$f")
    fi
  done
fi

if [ "${#FAILED_FILES[@]}" -gt 0 ]; then
  echo "ERROR: Validation failed on ${#FAILED_FILES[@]} file(s): ${FAILED_FILES[*]}" >&2
  rollback_snapshot_if_taken
  write_status "validation_failed" "failed files: ${FAILED_FILES[*]}"
  exit 1
fi

# ---- 4.5. 治理闸门（军规保护 + 萎缩比例 + 遗失块抢救；违规自动回滚） ----
if [ -f "$SCRIPT_DIR/dream_governance.py" ]; then
  echo "--- Governance check-diff (run_id=$RUN_TS, max_shrink_ratio=$MAX_SHRINK_RATIO) ---"
  if ! python3 "$SCRIPT_DIR/dream_governance.py" \
    --kb-dir "$KB_DIR" \
    check-diff \
    --run-id "$RUN_TS" \
    --max-shrink-ratio "$MAX_SHRINK_RATIO" \
    --apply-salvage; then
    echo "ERROR: Governance check-diff blocked run $RUN_TS; rolling back snapshot..." >&2
    rollback_snapshot_if_taken
    write_status "governance_failed" "governance check-diff blocked and rolled back run $RUN_TS"
    exit 1
  fi
fi

# ---- 5. 标记完成 + 重建检索索引 + 日志滚动 ----
if [ "${#ANALYZED_FAIL[@]}" -eq 0 ]; then
  KB_DIR="$KB_DIR" "$SCRIPT_DIR/dream_gate.sh" mark-done
else
  KB_DIR="$KB_DIR" "$SCRIPT_DIR/dream_gate.sh" mark-done "${ANALYZED_OK[@]}"
fi

if command -v basic-memory >/dev/null 2>&1; then
  basic-memory reindex || echo "WARN: basic-memory reindex returned non-zero" >&2
fi

if [ -f "$SCRIPT_DIR/dream_brain.py" ]; then
  python3 "$SCRIPT_DIR/dream_brain.py" --kb-dir "$KB_DIR" build --prune || echo "WARN: dream_brain.py build returned non-zero" >&2
fi

# 仅保留最近 14 份日志
find "$LOGS_DIR" -type f -name 'dream-*.log' -mtime +14 -delete 2>/dev/null || true

EXTRA=$(python3 - "${#ANALYZED_OK[@]}" "${#ANALYZED_FAIL[@]}" "${#TOUCHED[@]}" "$LOG_FILE" << 'PY'
import json, sys
print(json.dumps({
    "analyzed_ok": int(sys.argv[1]),
    "analyzed_fail": int(sys.argv[2]),
    "validated_files": int(sys.argv[3]),
    "log_file": sys.argv[4],
}))
PY
)
if [ "${#ANALYZED_FAIL[@]}" -eq 0 ]; then
  write_status "success" "distilled ${#ANALYZED_OK[@]} transcript(s), validated ${#TOUCHED[@]} file(s)" "$EXTRA"
else
  write_status "partial_success" "ok=${#ANALYZED_OK[@]} fail=${#ANALYZED_FAIL[@]}, remaining kept in pending.json" "$EXTRA"
fi
echo "=== Always-On Dream Complete ==="
