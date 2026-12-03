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
#
# 模型预检：导出/快照/Analyzer 之前，先用同一 runner+model 对 analyzer/organizer 各发一个最小
#   请求（DREAM_PREFLIGHT_MODELS=1 默认开；同模型去重只探一次）。任一失败即 model_unavailable 退出：
#   不导出、不建快照、不烧 analyzer token、pending.json 原样保留；失败计入熔断器。
set -euo pipefail

export PATH="${PATH:+${PATH}:}/opt/homebrew/bin:$HOME/.local/bin:$HOME/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# KB_DIR 回退顺序与导出/唤醒默认值的唯一来源：tools/dream_config.py
KB_DIR="$(python3 "$SCRIPT_DIR/dream_config.py" --kb-dir)"
export KB_DIR

# 可选本机配置（不进代码仓）。优先级：命令行环境变量 > always-on.env > dream_config.py 默认值；
# 导出切片/唤醒阈值（DREAM_SOURCES / MIN_* / MAX_SESSIONS / MAX_EST_TOKENS / MAX_BYTES 等）的默认值由 dream_env.sh 填充。
ENV_FILE="$KB_DIR/.dream/always-on.env"
# shellcheck source=dream_env.sh
source "$SCRIPT_DIR/dream_env.sh"
dream_load_env "$ENV_FILE"

# 默认参数（均可在 always-on.env 或环境变量覆盖）
DREAM_RUNNER="${DREAM_RUNNER:-auto}"                           # auto | claude | codex | kimi | http（旧全局值，作为两角色的默认）
# 按角色选 runner：analyzer 与 organizer 均支持 claude / codex / kimi / http（沙箱化文件工具循环）。
# 未设置时回落到 DREAM_RUNNER，老配置无感。
ANALYZER_RUNNER="${ANALYZER_RUNNER:-${DREAM_RUNNER}}"          # auto | claude | codex | kimi | http
ORGANIZER_RUNNER="${ORGANIZER_RUNNER:-${DREAM_RUNNER}}"        # auto | claude | codex | kimi | http
ANALYZER_MODEL="${ANALYZER_MODEL:-}"                           # 留空=使用 CLI 默认模型；http 必填
ORGANIZER_MODEL="${ORGANIZER_MODEL:-}"                         # 留空=使用 CLI 默认模型；http 必填
# http runner：直连 OpenAI 兼容网关（沙箱化 5 文件工具循环）；key 可空
DREAM_HTTP_URL="${DREAM_HTTP_URL:-http://127.0.0.1:3425/v1/chat/completions}"
DREAM_HTTP_KEY="${DREAM_HTTP_KEY:-}"
DREAM_HTTP_MAX_TURNS="${DREAM_HTTP_MAX_TURNS:-36}"
ANALYZER_MAX_BUDGET_USD="${ANALYZER_MAX_BUDGET_USD:-10.00}"
ORGANIZER_MAX_BUDGET_USD="${ORGANIZER_MAX_BUDGET_USD:-10.00}"
ANALYZER_CONCURRENCY="${ANALYZER_CONCURRENCY:-2}"
MAX_CONSECUTIVE_FAILURES="${MAX_CONSECUTIVE_FAILURES:-5}"     # 连续失败自动熔断阈值（0=关闭熔断）
MAX_SHRINK_RATIO="${MAX_SHRINK_RATIO:-0.25}"                   # 治理闸门允许的单笔记最大萎缩比例
DREAM_NOTIFY="${DREAM_NOTIFY:-1}"                              # 熔断时 macOS 本地通知开关（0=关闭）
DREAM_PREFLIGHT_MODELS="${DREAM_PREFLIGHT_MODELS:-1}"          # 导出/快照前先探测 analyzer+organizer 模型可用性（0=关闭）
DREAM_PREFLIGHT_TIMEOUT_SEC="${DREAM_PREFLIGHT_TIMEOUT_SEC:-90}"  # 单个模型探测的最长等待秒数
DREAM_PREFLIGHT_BUDGET_USD="${DREAM_PREFLIGHT_BUDGET_USD:-0.50}"   # 单个模型探测的预算上限（USD）；CLI 对未知模型按 1M 上下文预估，0.02 会在启动即超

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
  # 注意：不能写 ${3:-{}}——bash 在默认值里遇嵌套花括号会多吞一个 }，导致
  # 调用方传入的合法 JSON（如 {"model_probe":{...}}）被追加成非法 JSON 而静默丢弃。
  local extra_json="${3:-}"
  if [ -z "$extra_json" ]; then extra_json="{}"; fi
  local newly_opened
  newly_opened=$(python3 "$SCRIPT_DIR/dream_ledger.py" write-status \
    --status-file "$STATUS_FILE" \
    --status "$st" \
    --message "$msg" \
    --extra-json "$extra_json" \
    --max-failures "${MAX_CONSECUTIVE_FAILURES:-5}" 2>/dev/null || echo "0")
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
  echo "ANALYZER: ${ANALYZER_RUNNER:-auto}/${ANALYZER_MODEL:-<default>}   ORGANIZER: ${ORGANIZER_RUNNER:-auto}/${ORGANIZER_MODEL:-<default>}"
  if [ "${ANALYZER_RUNNER:-}" = "http" ] || [ "${ORGANIZER_RUNNER:-}" = "http" ]; then
    echo "HTTP:     $DREAM_HTTP_URL (key=$([ -n "$DREAM_HTTP_KEY" ] && echo set || echo none), max_turns=${DREAM_HTTP_MAX_TURNS:-36})"
  fi
  echo "PREFLIGHT: $( [ "${DREAM_PREFLIGHT_MODELS:-1}" = "1" ] && echo "on (timeout=${DREAM_PREFLIGHT_TIMEOUT_SEC:-90}s budget=\$${DREAM_PREFLIGHT_BUDGET_USD:-0.50})" || echo "off" )"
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
data = None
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
if isinstance(data, dict) and isinstance(data.get("last_success"), dict):
    ls = data["last_success"]
    dur = f" {ls['duration_sec']}s" if ls.get("duration_sec") is not None else ""
    print(f"LAST_OK:  {ls.get('timestamp', '?')} ({ls.get('status', 'success')}{dur}) — {ls.get('message', '')}")
PY
  python3 "$SCRIPT_DIR/export_sessions.py" --kb-dir "$KB_DIR" --list-pending | tail -n 1
  if [ -f "$STATUS_FILE" ]; then
    echo "--- last-auto-run.json ---"
    cat "$STATUS_FILE"
    # 上次若是模型预检失败，单独高亮哪个模型挂了（--status 不发探测请求，不花钱）
    python3 - "$STATUS_FILE" << 'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        d = json.load(f)
except Exception:
    sys.exit(0)
probe = d.get("model_probe") if isinstance(d, dict) else None
if isinstance(probe, dict) and d.get("status") == "model_unavailable":
    bad = [k for k, v in probe.items() if v != "ok"]
    print("MODEL_PROBE: " + ", ".join(f"{k}={v}" for k, v in probe.items())
          + ("  <-- FAILED: " + ", ".join(bad) if bad else ""))
PY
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

# resolve_runner <role>：把角色的 runner 配置解析成可执行名。
#   http 是虚拟 runner（不检查 PATH，通过 tools/dream_http_chat.py 沙箱文件工具循环执行）
#   auto 按 claude > codex > kimi 顺序找第一个存在的 CLI
# 输出 runner 名；找不到输出空串（调用方按 error_no_runner 处理）
resolve_runner() {
  local role="$1"
  local want
  case "$role" in
    analyzer)  want="$ANALYZER_RUNNER" ;;
    organizer) want="$ORGANIZER_RUNNER" ;;
    *)         want="${DREAM_RUNNER:-auto}" ;;
  esac
  if [ "$want" != "auto" ]; then
    if [ "$want" = "http" ]; then echo "http"; return 0; fi
    command -v "$want" >/dev/null 2>&1 && { echo "$want"; return 0; }
    return 1
  fi
  local c
  for c in claude codex kimi; do
    command -v "$c" >/dev/null 2>&1 && { echo "$c"; return 0; }
  done
  return 1
}

# 兼容旧调用方：无参=全局默认（analyzer 与 organizer 共用时的口径）
detect_runner() { resolve_runner analyzer; }

# 残留快照收尾：上次运行若被外力中断（脚本运行中被改、重启、kill -9），其快照会永远
# 停在 active 且知识库处于半成品。EXIT trap 在这种死法下不可靠，所以这里主动收尾。
# 必须在 idle 退出之前也能执行：否则"上次被中断 + 这次恰好没新会话"会让半成品永久滞留。
# 若锁被持有说明有进程正在跑（它会自己收尾），跳过。
cleanup_stale_snapshots() {
  [ -f "$SCRIPT_DIR/dream_governance.py" ] || return 0
  local stale
  stale=$(python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" stale-active 2>/dev/null || true)
  [ -n "$stale" ] || return 0
  # "$1" == "--i-hold-lock": called from the main path after acquire_lock; skip the lock check
  if [ "${1:-}" != "--i-hold-lock" ] && [ -d "$LOCK_DIR" ]; then
    echo "stale snapshot(s) present but lock held; deferring cleanup to the running process: $(echo "$stale" | tr '\n' ' ')"
    return 0
  fi
  echo "--- Stale snapshot cleanup (interrupted previous run) ---"
  local sr
  for sr in $stale; do
    echo "stale active snapshot from an interrupted run: run_id=$sr (rolling back)"
    # idle 路径上 stdout 尚未重定向到 dream-<ts>.log，单独留痕以便审计
    echo "$(date '+%Y-%m-%dT%H:%M:%S%z') stale-cleanup run_id=$sr" >> "$LOGS_DIR/stale-cleanup.log"
    python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" undo --run-id "$sr" --force || \
      echo "WARN: stale rollback failed for $sr; continuing (manual 'dream_gate.sh undo $sr' may be needed)" >&2
  done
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
for s in alma claude codex antigravity kimi dsh zcode cursor; do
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
  [ "$DRY_RUN" -eq 0 ] && cleanup_stale_snapshots
  echo "IDLE interval (hours_since=$HOURS_SINCE < min=$MIN_HOURS, pending=0)"
  [ "$DRY_RUN" -eq 0 ] && write_status "idle_interval" "hours_since=$HOURS_SINCE < min=$MIN_HOURS"
  exit 0
fi

PREFLIGHT_JSON="{}"
NEW_SESSIONS=0
NEW_TOKENS=0
if [ "$PENDING_COUNT" -eq 0 ] && [ -n "$LOCAL_SOURCES" ]; then
  PREFLIGHT_JSON=$(HEARTBEAT_THREAD="${HEARTBEAT_THREAD:-}" python3 "$SCRIPT_DIR/export_sessions.py" \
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
  [ "$DRY_RUN" -eq 0 ] && cleanup_stale_snapshots
  echo "IDLE below-threshold (sessions=$NEW_SESSIONS<$MIN_NEW_SESSIONS or tokens=$NEW_TOKENS<$MIN_NEW_TOKENS)"
  [ "$DRY_RUN" -eq 0 ] && write_status "idle_below_threshold" "sessions=$NEW_SESSIONS tokens=$NEW_TOKENS" "$PREFLIGHT_JSON"
  exit 0
fi

RUNNER_ANALYZER="$(resolve_runner analyzer || true)"
RUNNER_ORGANIZER="$(resolve_runner organizer || true)"

# 配置校验全部在 dry-run 之前：dry-run 也要能看见配置错误，不能假装能跑
if [ -z "$RUNNER_ANALYZER" ]; then
  echo "ERROR: analyzer runner not found (ANALYZER_RUNNER=$ANALYZER_RUNNER; need claude/codex/kimi/http)" >&2
  if [ "$ANALYZER_RUNNER" = "auto" ]; then
    write_status "error_no_runner" "no headless runner (claude/codex/kimi) in PATH"  # 环境问题，计入熔断
  fi
  exit 1  # 显式配了找不到的 runner = 配置错误，不写 status
fi
if [ -z "$RUNNER_ORGANIZER" ]; then
  echo "ERROR: organizer runner not found (ORGANIZER_RUNNER=$ORGANIZER_RUNNER; need claude/codex/kimi/http)" >&2
  exit 1  # 配置错误不写 status：不是运行失败，不该计入熔断
fi
# http runner 必须显式指定模型 id（没有 CLI 默认值可回落）
if [ "$RUNNER_ANALYZER" = "http" ] && [ -z "$ANALYZER_MODEL" ]; then
  echo "ERROR: ANALYZER_RUNNER=http requires ANALYZER_MODEL (e.g. glm-5.3-flash)" >&2
  exit 1  # 配置错误不写 status：不是运行失败，不该计入熔断
fi
if [ "$RUNNER_ORGANIZER" = "http" ] && [ -z "$ORGANIZER_MODEL" ]; then
  echo "ERROR: ORGANIZER_RUNNER=http requires ORGANIZER_MODEL (e.g. glm-5.3)" >&2
  exit 1  # 配置错误不写 status：不是运行失败，不该计入熔断
fi

if [ "$DRY_RUN" -eq 1 ]; then
  echo "WOULD_RUN analyzer=${RUNNER_ANALYZER}/${ANALYZER_MODEL:-<default>} organizer=${RUNNER_ORGANIZER}/${ORGANIZER_MODEL:-<default>} pending=$PENDING_COUNT new_sessions=$NEW_SESSIONS new_tokens=$NEW_TOKENS"
  exit 0
fi
RUNNER="$RUNNER_ANALYZER"   # 旧变量名保留给只用一个 runner 的路径

if ! acquire_lock; then
  exit 0
fi
trap release_lock EXIT

RUN_TS="$(date +%Y-%m-%d-%H%M%S)"
RUN_START_EPOCH="$(date +%s)"
T_PREFLIGHT_SEC=0
T_ANALYZE_SEC=0
T_ORGANIZE_SEC=0
T_VALIDATE_SEC=0
T_GOVERN_SEC=0
ROLLED_BACK=0
RUN_TMP_DIR=""
LOG_FILE="$LOGS_DIR/dream-$RUN_TS.log"
exec > >(tee -a "$LOG_FILE") 2>&1

record_run_ledger() {
  local st="$1" msg="$2" a_ok="${3:-0}" a_fail="${4:-0}" v_cnt="${5:-0}" sim_cnt="${6:-0}"
  [ -f "$SCRIPT_DIR/dream_ledger.py" ] || return 0
  local now_ep dur rec_json
  now_ep="$(date +%s)"
  dur=$((now_ep - RUN_START_EPOCH))
  [ "$dur" -lt 0 ] && dur=0
  rec_json=$(python3 - "$RUN_TS" "$st" "$msg" "$dur" \
    "$RUNNER_ANALYZER" "${ANALYZER_MODEL:-}" "$RUNNER_ORGANIZER" "${ORGANIZER_MODEL:-}" \
    "$a_ok" "$a_fail" "$v_cnt" "$ROLLED_BACK" "$sim_cnt" "$LOG_FILE" \
    "$T_PREFLIGHT_SEC" "$T_ANALYZE_SEC" "$T_ORGANIZE_SEC" "$T_VALIDATE_SEC" "$T_GOVERN_SEC" << 'PY'
import json, sys
a = sys.argv[1:]
print(json.dumps({
    "run_id": a[0],
    "status": a[1],
    "message": a[2],
    "duration_sec": int(a[3]),
    "analyzer": {"runner": a[4], "model": a[5]},
    "organizer": {"runner": a[6], "model": a[7]},
    "analyzed_ok": int(a[8]),
    "analyzed_fail": int(a[9]),
    "validated_files": int(a[10]),
    "rolled_back": bool(int(a[11])),
    "sim_open": int(a[12]),
    "log_file": a[13],
    "stage_sec": {
        "preflight": int(a[14]),
        "analyze": int(a[15]),
        "organize": int(a[16]),
        "validate": int(a[17]),
        "govern": int(a[18]),
    },
}, ensure_ascii=False))
PY
  )
  python3 "$SCRIPT_DIR/dream_ledger.py" append-run \
    --kb-dir "$KB_DIR" \
    --record-json "$rec_json" \
    --usage-glob "${RUN_TMP_DIR:-}" >/dev/null 2>&1 || true
}

echo "=== Always-On Dream Wakeup ($RUN_TS) ==="
echo "analyzer=${RUNNER_ANALYZER}/${ANALYZER_MODEL:-<default>} organizer=${RUNNER_ORGANIZER}/${ORGANIZER_MODEL:-<default>}"
echo "pending_before=$PENDING_COUNT preflight_sessions=$NEW_SESSIONS preflight_tokens=$NEW_TOKENS"

# ---- 1z. 残留快照收尾（已持锁；idle 路径上也会在退出前调用一次） ----
cleanup_stale_snapshots --i-hold-lock

# runner_for_role <role>：analyzer/organizer 各自的 runner 名（主流程已解析到 RUNNER_ANALYZER/RUNNER_ORGANIZER）
runner_for_role() {
  case "$1" in
    analyzer)  echo "$RUNNER_ANALYZER" ;;
    organizer) echo "$RUNNER_ORGANIZER" ;;
    *)         echo "${RUNNER:-$RUNNER_ANALYZER}" ;;
  esac
}

# http_chat <model> <prompt> <timeout_sec> [extra_args...]：打 OpenAI 兼容端点。
# 探针传 --probe-tools；真跑传 --kb-dir "$KB_DIR" --max-turns "$DREAM_HTTP_MAX_TURNS" 启用沙箱文件工具循环。
# 密钥通过环境变量 DREAM_HTTP_KEY 传入，不暴露在 ps 命令行参数里。
http_chat() {
  local model="$1" prompt_text="$2" tmo="${3:-600}"
  if [ "$#" -ge 3 ]; then
    shift 3
  else
    shift "$#"
  fi
  [ -n "$model" ] || { echo "http runner requires model" >&2; return 2; }
  printf '%s' "$prompt_text" | DREAM_HTTP_KEY="$DREAM_HTTP_KEY" python3 "$SCRIPT_DIR/dream_http_chat.py" \
    --url "$DREAM_HTTP_URL" --model "$model" --timeout "$tmo" "$@"
}

# ---- 1a. 模型可用性预检：在导出/快照/烧 analyzer token 之前，先用同一 runner+model 发最小请求 ----
# 为什么：模型 ID 在网关下线时，analyzer 仍可能正常（不同模型），要烧完全部 analyzer
# 才在 organizer 处发现 503，再回滚。预检把这类错误前移到花任何大钱之前。
PREFLIGHT_PROBE_MARKER="AGENT_DREAM_PREFLIGHT_PROBE"
run_with_timeout() {
  local secs="$1"; shift
  # macOS 无 GNU timeout；perl alarm 在 macOS/Linux 均自带
  perl -e 'alarm shift; exec @ARGV or die "exec failed: $!"' -- "$secs" "$@" 2>/dev/null
}
probe_model() {
  local role="$1"
  local model="$2"
  local out rc runner
  runner="$(runner_for_role "$role")"
  if [ "$runner" = "claude" ]; then
    local cmd=(claude -p --no-session-persistence --output-format text)
    if [ -n "$DREAM_PREFLIGHT_BUDGET_USD" ] && [ "$DREAM_PREFLIGHT_BUDGET_USD" != "0" ]; then
      cmd+=(--max-budget-usd "$DREAM_PREFLIGHT_BUDGET_USD")
    fi
    [ -n "$model" ] && cmd+=(--model "$model")
    out=$(printf '%s' "$PREFLIGHT_PROBE_MARKER: reply with exactly OK and nothing else." \
      | AGENT_DREAM_NO_HOOK=1 run_with_timeout "$DREAM_PREFLIGHT_TIMEOUT_SEC" "${cmd[@]}" 2>&1)
    rc=$?
  elif [ "$runner" = "codex" ]; then
    local cmd=(codex exec --skip-git-repo-check -s read-only)
    [ -n "$model" ] && cmd+=(-m "$model")
    cmd+=(-)
    out=$(printf '%s' "$PREFLIGHT_PROBE_MARKER: reply with exactly OK and nothing else." \
      | run_with_timeout "$DREAM_PREFLIGHT_TIMEOUT_SEC" "${cmd[@]}" 2>&1)
    rc=$?
  elif [ "$runner" = "kimi" ]; then
    local cmd=(kimi -y)
    [ -n "$model" ] && cmd+=(-m "$model")
    cmd+=(-p "$PREFLIGHT_PROBE_MARKER: reply with exactly OK and nothing else.")
    out=$(cd "$KB_DIR" && run_with_timeout "$DREAM_PREFLIGHT_TIMEOUT_SEC" "${cmd[@]}" 2>&1)
    rc=$?
  elif [ "$runner" = "http" ]; then
    # http 探针：附带 --probe-tools 验证端点/模型接受 tools schema，遵循 DREAM_PREFLIGHT_TIMEOUT_SEC
    out=$(http_chat "$model" "$PREFLIGHT_PROBE_MARKER: reply with exactly OK and nothing else." "${DREAM_PREFLIGHT_TIMEOUT_SEC:-90}" --probe-tools 2>&1)
    rc=$?
  else
    echo "ERROR: unsupported runner '$runner' for role $role" >&2
    return 1
  fi
  if [ "$rc" -ne 0 ]; then
    echo "MODEL_PROBE_FAIL role=$role model=${model:-<default>} rc=$rc" >&2
    printf '%s' "$out" | tail -n 3 | sed 's/^/    /' >&2
    return 1
  fi
  echo "MODEL_PROBE_OK role=$role model=${model:-<default>}"
}

preflight_models() {
  [ "${DREAM_PREFLIGHT_MODELS:-1}" = "1" ] || { echo "model preflight disabled (DREAM_PREFLIGHT_MODELS=0)"; return 0; }
  echo "--- Model Preflight ---"
  local probe_list=() seen="" spec role model rname key
  # analyzer 与 organizer 仅在 runner 与 model 完全相同时去重只探一次；
  # 避免不同 runner（如 claude + codex/kimi/http）同名/同默认模型被误跳过
  for spec in "analyzer:$ANALYZER_MODEL" "organizer:$ORGANIZER_MODEL"; do
    role="${spec%%:*}"
    model="${spec#*:}"
    rname="$(runner_for_role "$role")"
    key="${rname}|${model:-<default>}"
    case ",$seen," in *",$key,"*) continue ;; esac
    seen="$seen,$key"
    probe_list+=("$role|$model")
  done
  local results=() failed=0
  for spec in "${probe_list[@]}"; do
    role="${spec%%|*}"
    model="${spec#*|}"
    if probe_model "$role" "$model"; then
      results+=("\"${role}\":\"ok\"")
    else
      results+=("\"${role}\":\"fail\"")
      failed=1
    fi
  done
  # 用逗号拼接 JSON 键值对（bash 3.2 无 mapfile/join，手工拼）
  local probe_json="{" idx=0
  for r in "${results[@]}"; do
    [ "$idx" -gt 0 ] && probe_json+=","
    probe_json+="$r"
    idx=$((idx + 1))
  done
  probe_json+="}"
  if [ "$failed" -ne 0 ]; then
    T_PREFLIGHT_SEC=$(( $(date +%s) - _t0 ))
    echo "ERROR: model preflight failed; aborting BEFORE export/snapshot/analyzer. pending.json untouched." >&2
    record_run_ledger "model_unavailable" "model preflight failed; no tokens spent on analyzer" 0 0 0 0
    write_status "model_unavailable" "model preflight failed; no tokens spent on analyzer" "{\"model_probe\":$probe_json}"
    exit 1
  fi
}
_t0="$(date +%s)"
preflight_models
T_PREFLIGHT_SEC=$(( $(date +%s) - _t0 ))

# ---- 1. 导出增量会话（如无遗留 pending） ----
if [ "$PENDING_COUNT" -eq 0 ]; then
  KB_DIR="$KB_DIR" \
  MIN_HOURS=0 \
  DREAM_SOURCES="$DREAM_SOURCES" \
  HEARTBEAT_THREAD="${HEARTBEAT_THREAD:-}" \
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
    ROLLED_BACK=1
  fi
}

# 蒸馏前整库快照（用于治理 diff 校验与违规自动回滚）
if [ -f "$SCRIPT_DIR/dream_governance.py" ]; then
  echo "--- Snapshot (run_id=$RUN_TS) ---"
  if ! python3 "$SCRIPT_DIR/dream_governance.py" --kb-dir "$KB_DIR" snapshot --run-id "$RUN_TS"; then
    echo "ERROR: Governance snapshot failed for run $RUN_TS; aborting before Analyzer." >&2
    rollback_snapshot_if_taken
    record_run_ledger "governance_failed" "governance snapshot failed for run $RUN_TS" 0 0 0 0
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
  local runner
  runner="$(runner_for_role "$role")"

  if [ "$runner" = "claude" ]; then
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
  elif [ "$runner" = "codex" ]; then
    local cmd=(codex exec -C "$KB_DIR" --skip-git-repo-check -s workspace-write)
    if [ -n "$model" ]; then
      cmd+=(-m "$model")
    fi
    cmd+=(-)
    printf '%s' "$prompt_text" | "${cmd[@]}"
  elif [ "$runner" = "kimi" ]; then
    # Kimi Code 非交互：-m 别名(-p 之前) -p "<prompt>" -y 自动批准；cwd 决定工作区。
    # 注意：-m 的值必须是 ~/.kimi-code/config.toml 中配置的模型键名，留空用 kimi 默认模型。
    local cmd=(kimi -y --add-dir "$KB_DIR")
    if [ -n "$model" ]; then
      cmd+=(-m "$model")
    fi
    cmd+=(-p "$prompt_text")
    (cd "$KB_DIR" && "${cmd[@]}")
  elif [ "$runner" = "http" ]; then
    # 沙箱化 5 文件工具 Agent 循环（glob/grep/read_file/edit_file/write_file，严格锁死在 $KB_DIR 内）
    local usage_args=()
    if [ -n "${RUN_TMP_DIR:-}" ] && [ -d "$RUN_TMP_DIR" ]; then
      usage_args=(--usage-file "$RUN_TMP_DIR/usage-${role}-${JOB_IDX:-0}-${RANDOM}-$$.json")
    fi
    http_chat "$model" "$prompt_text" 900 --kb-dir "$KB_DIR" --max-turns "${DREAM_HTTP_MAX_TURNS:-36}" ${usage_args[@]+"${usage_args[@]}"}
  else
    echo "ERROR: unsupported runner '$runner' for role $role" >&2
    return 1
  fi
}

# ---- 2. Analyzer 阶段（轻量模型按并发槽位蒸馏，兼容 macOS Bash 3.2） ----
_t_an="$(date +%s)"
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

T_ANALYZE_SEC=$(( $(date +%s) - _t_an ))
if [ "${#ANALYZED_OK[@]}" -eq 0 ]; then
  echo "ERROR: All analyzer runs failed; keeping pending.json intact." >&2
  rollback_snapshot_if_taken
  record_run_ledger "analyzer_failed" "0/${#PENDING_FILES[@]} transcripts analyzed" 0 "${#ANALYZED_FAIL[@]}" 0 0
  write_status "analyzer_failed" "0/${#PENDING_FILES[@]} transcripts analyzed"
  exit 1
fi

# ---- 3. Organizer 阶段（强模型合并去重 + SIM 提案整理 + _index.md） ----
_t_org="$(date +%s)"
echo "--- Organizer ---"
ORG_TMPL="$REPO_DIR/prompts/organizer.zh.md"
# 把本轮 Analyzer 新建/改动的笔记清单附给 Organizer（单写者维护 _index.md 时可直接对照补漏）
ANALYZER_TOUCHED=$(find "$KB_DIR" -path "$KB_DIR/.dream" -prune -o -type f -name '*.md' ! -name '_index.md' -newer "$MARKER_FILE" -print | sort || true)
ORG_PROMPT=$(python3 - "$ORG_TMPL" "$KB_DIR" "$ANALYZER_TOUCHED" << 'PY'
import os, sys
tmpl = open(sys.argv[1], encoding="utf-8").read()
kb = sys.argv[2]
touched = [os.path.relpath(p, kb) for p in sys.argv[3].splitlines() if p.strip()]
out = tmpl.replace("{mem_dir}", kb)
if touched:
    out += "\n\n本轮并发分析员新建/改动的笔记清单（请确保它们均已在 `_index.md` 收录且符合 ≤200 字节指针卡约束）：\n"
    out += "\n".join(f"- {r}" for r in touched)
out += f"\n\n现在开始整理共享记忆目录 {kb}。严禁修改知识库目录之外的任何文件。\n"
print(out)
PY
)
if ! run_llm_prompt "organizer" "$ORGANIZER_MODEL" "$ORGANIZER_MAX_BUDGET_USD" "$ORG_PROMPT"; then
  T_ORGANIZE_SEC=$(( $(date +%s) - _t_org ))
  echo "ERROR: Organizer failed; keeping pending.json intact." >&2
  rollback_snapshot_if_taken
  record_run_ledger "organizer_failed" "organizer returned non-zero" "${#ANALYZED_OK[@]}" "${#ANALYZED_FAIL[@]}" 0 0
  write_status "organizer_failed" "organizer returned non-zero"
  exit 1
fi
T_ORGANIZE_SEC=$(( $(date +%s) - _t_org ))

# ---- 3z. SIM 提案待闭环提醒（只提醒不阻塞；退出码不变） ----
# 为什么：sim-proposals.md 的 actual_outcome 设计为"人工采纳后回填"，但没有任何
# 触发点提醒人去回填，账本会停在 hypothesis 没有 observed——这恰是 SIM 论文里
# 被 Full SIM 击败的 Problem-Only 基线。这里在 organizer 之后扫一遍，把待闭环
# 条目亮出来，条数写进 status 的 sim_open 字段供 --status / 监控读取。
SIM_OPEN_COUNT=0
if [ -f "$KB_DIR/meta/sim-proposals.md" ]; then
  # 判定口径的唯一实现在 tools/dream_sim.py（brain_brief / dashboard 共用），这里只取计数并打印明细
  SIM_OPEN_COUNT=$(python3 "$SCRIPT_DIR/dream_sim.py" --kb-dir "$KB_DIR" open-count --report || echo 0)
  SIM_OPEN_COUNT="${SIM_OPEN_COUNT##*$'\n'}"
  case "$SIM_OPEN_COUNT" in ''|*[!0-9]*) SIM_OPEN_COUNT=0 ;; esac
fi

# ---- 4. 硬闸门校验（针对本轮所有新建/改动笔记 + _index.md） ----
_t_val="$(date +%s)"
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

T_VALIDATE_SEC=$(( $(date +%s) - _t_val ))
if [ "${#FAILED_FILES[@]}" -gt 0 ]; then
  echo "ERROR: Validation failed on ${#FAILED_FILES[@]} file(s): ${FAILED_FILES[*]}" >&2
  rollback_snapshot_if_taken
  record_run_ledger "validation_failed" "failed files: ${FAILED_FILES[*]}" "${#ANALYZED_OK[@]}" "${#ANALYZED_FAIL[@]}" "${#TOUCHED[@]}" "$SIM_OPEN_COUNT"
  write_status "validation_failed" "failed files: ${FAILED_FILES[*]}"
  exit 1
fi

# ---- 4.5. 治理闸门（军规保护 + 萎缩比例 + 遗失块抢救；违规自动回滚） ----
_t_gov="$(date +%s)"
if [ -f "$SCRIPT_DIR/dream_governance.py" ]; then
  echo "--- Governance check-diff (run_id=$RUN_TS, max_shrink_ratio=$MAX_SHRINK_RATIO) ---"
  if ! python3 "$SCRIPT_DIR/dream_governance.py" \
    --kb-dir "$KB_DIR" \
    check-diff \
    --run-id "$RUN_TS" \
    --max-shrink-ratio "$MAX_SHRINK_RATIO" \
    --apply-salvage; then
    T_GOVERN_SEC=$(( $(date +%s) - _t_gov ))
    echo "ERROR: Governance check-diff blocked run $RUN_TS; rolling back snapshot..." >&2
    rollback_snapshot_if_taken
    record_run_ledger "governance_failed" "governance check-diff blocked and rolled back run $RUN_TS" "${#ANALYZED_OK[@]}" "${#ANALYZED_FAIL[@]}" "${#TOUCHED[@]}" "$SIM_OPEN_COUNT"
    write_status "governance_failed" "governance check-diff blocked and rolled back run $RUN_TS"
    exit 1
  fi
fi
T_GOVERN_SEC=$(( $(date +%s) - _t_gov ))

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

RUN_DURATION_SEC=$(( $(date +%s) - RUN_START_EPOCH ))
[ "$RUN_DURATION_SEC" -lt 0 ] && RUN_DURATION_SEC=0
USAGE_JSON="{}"
if [ -n "${RUN_TMP_DIR:-}" ] && [ -d "$RUN_TMP_DIR" ] && [ -f "$SCRIPT_DIR/dream_ledger.py" ]; then
  USAGE_JSON=$(python3 "$SCRIPT_DIR/dream_ledger.py" sum-usage --dir "$RUN_TMP_DIR" 2>/dev/null || echo "{}")
fi
EXTRA=$(python3 - "$RUN_TS" "${#ANALYZED_OK[@]}" "${#ANALYZED_FAIL[@]}" "${#TOUCHED[@]}" "$LOG_FILE" "$SIM_OPEN_COUNT" "$RUN_DURATION_SEC" "$USAGE_JSON" << 'PY'
import json, sys
d = {
    "run_id": sys.argv[1],
    "analyzed_ok": int(sys.argv[2]),
    "analyzed_fail": int(sys.argv[3]),
    "validated_files": int(sys.argv[4]),
    "log_file": sys.argv[5],
    "sim_open": int(sys.argv[6]),
    "duration_sec": int(sys.argv[7]),
}
try:
    u = json.loads(sys.argv[8])
    if isinstance(u, dict) and u:
        d["usage"] = u
except Exception:
    pass
print(json.dumps(d, ensure_ascii=False))
PY
)
if [ "${#ANALYZED_FAIL[@]}" -eq 0 ]; then
  FINAL_MSG="distilled ${#ANALYZED_OK[@]} transcript(s), validated ${#TOUCHED[@]} file(s)"
  record_run_ledger "success" "$FINAL_MSG" "${#ANALYZED_OK[@]}" "${#ANALYZED_FAIL[@]}" "${#TOUCHED[@]}" "$SIM_OPEN_COUNT"
  write_status "success" "$FINAL_MSG" "$EXTRA"
else
  FINAL_MSG="ok=${#ANALYZED_OK[@]} fail=${#ANALYZED_FAIL[@]}, remaining kept in pending.json"
  record_run_ledger "partial_success" "$FINAL_MSG" "${#ANALYZED_OK[@]}" "${#ANALYZED_FAIL[@]}" "${#TOUCHED[@]}" "$SIM_OPEN_COUNT"
  write_status "partial_success" "$FINAL_MSG" "$EXTRA"
fi
echo "=== Always-On Dream Complete ==="
