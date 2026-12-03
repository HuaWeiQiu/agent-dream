#!/usr/bin/env bash
# bootstrap.sh — 新电脑 / 新公司一键部署 agent-dream（零公司硬编码、幂等、自动备份）。
#
# 用法：
#   ./tools/bootstrap.sh [--kb-dir ~/knowledge] [--with-launchd] [--hour 3] [--minute 30]
#
# 自动完成：
#   1. 初始化空白知识库骨架 ($KB_DIR/{projects,lessons,meta,.dream/{transcripts,logs}}, _index.md, state.json, ignore, projects.json, always-on.env, synonyms.json)
#   2. 安装共享 Agent Skill (~/.agents/skills/agent-dream-memory/SKILL.md)
#   3. 自动探测本机已安装的 Agent（Claude Code / Codex / Antigravity / Cursor / Kimi Code / DeepSeek Harness）
#      并幂等挂好读侧规则、共享 Skill、agent-dream 零依赖 stdio MCP 与 Claude Code 自动联想/赫布强化 Hook
#   4. 若装有 basic-memory，自动注册 kb 项目并建初始脑图索引 (dream_brain.py build)
#   5. 传入 --with-launchd 时在 macOS 上自动安装每天定时唤醒任务
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
KB_DIR="${KB_DIR:-$HOME/knowledge}"
WITH_LAUNCHD=0
HOUR=3
MINUTE=30

while [ "$#" -gt 0 ]; do
  case "$1" in
    --kb-dir) KB_DIR="$2"; shift 2 ;;
    --with-launchd) WITH_LAUNCHD=1; shift ;;
    --hour) HOUR="$2"; shift 2 ;;
    --minute) MINUTE="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,16p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 2
      ;;
  esac
done

KB_DIR="${KB_DIR/#\~/$HOME}"
export KB_DIR

echo "=== agent-dream bootstrap ==="
echo "REPO_DIR: $REPO_DIR"
echo "KB_DIR:   $KB_DIR"
echo "HOME:     $HOME"

# ---------------------------------------------------------------------------
# 1. 初始化空白知识库结构（已存在文件一律不覆盖）
# ---------------------------------------------------------------------------
mkdir -p \
  "$KB_DIR/projects" \
  "$KB_DIR/lessons" \
  "$KB_DIR/meta" \
  "$KB_DIR/.dream/transcripts" \
  "$KB_DIR/.dream/logs"

if [ ! -f "$KB_DIR/_index.md" ]; then
  cat > "$KB_DIR/_index.md" << 'EOF'
# 项目知识库索引

> 所有本地 Agent 动手前先读此目录，按需只展开相关 1–3 篇笔记；若实机/最新代码与旧笔记矛盾，以实机为准。

## 跨项目通用 (lessons)

## 元记忆与自进化 (meta)
EOF
  echo "[init] created $KB_DIR/_index.md"
fi

if [ ! -f "$KB_DIR/.dream/state.json" ]; then
  python3 - "$KB_DIR/.dream/state.json" << 'PY'
import datetime, json, sys
p = sys.argv[1]
data = {
    "last_run": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    "sessions": {},
}
with open(p, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY
  echo "[init] created $KB_DIR/.dream/state.json"
fi

if [ ! -f "$KB_DIR/.dream/ignore" ]; then
  cat > "$KB_DIR/.dream/ignore" << 'EOF'
# 忽略临时测试目录或不想入库的 session_id（支持子串或 glob）
/tmp/
/private/tmp/
EOF
  echo "[init] created $KB_DIR/.dream/ignore"
fi

if [ ! -f "$KB_DIR/.dream/projects.json" ]; then
  printf '{}\n' > "$KB_DIR/.dream/projects.json"
  echo "[init] created $KB_DIR/.dream/projects.json"
fi

if [ ! -f "$KB_DIR/.dream/always-on.env" ]; then
  cat > "$KB_DIR/.dream/always-on.env" << 'EOF'
# agent-dream Always-On 本机运行参数（不入代码仓，按需调整）
# 使用 := 赋值，允许命令行环境变量临时覆盖（如 MIN_IDLE_MINUTES=0）。

: "${DREAM_RUNNER:=auto}"
# 按角色选 runner（可选）：analyzer 与 organizer 均支持 claude|codex|kimi|http（沙箱 5 文件工具循环）。不设则用 DREAM_RUNNER。
: "${ANALYZER_RUNNER:=${DREAM_RUNNER}}"
: "${ORGANIZER_RUNNER:=${DREAM_RUNNER}}"
: "${DREAM_HTTP_URL:=http://127.0.0.1:3425/v1/chat/completions}"
: "${DREAM_HTTP_KEY:=}"
: "${DREAM_HTTP_MAX_TURNS:=36}"
: "${ANALYZER_MODEL:=}"
: "${ORGANIZER_MODEL:=}"
: "${ANALYZER_MAX_BUDGET_USD:=10.00}"
: "${ORGANIZER_MAX_BUDGET_USD:=10.00}"
: "${ANALYZER_CONCURRENCY:=2}"

# 启动前模型预检：导出/快照/Analyzer 之前先对 analyzer/organizer 模型各发一个最小请求，
# 任一失败即退出不烧 token（0=关闭）。CLI 对未知模型按 1M 上下文预估，预算太低会在启动即超。
: "${DREAM_PREFLIGHT_MODELS:=1}"
: "${DREAM_PREFLIGHT_TIMEOUT_SEC:=90}"
: "${DREAM_PREFLIGHT_BUDGET_USD:=0.50}"

: "${MIN_HOURS:=20}"
: "${MIN_IDLE_MINUTES:=30}"
: "${MAX_LOOKBACK_DAYS:=7}"
: "${MIN_NEW_SESSIONS:=1}"
: "${MIN_NEW_TOKENS:=1500}"
: "${MAX_SESSIONS:=6}"
: "${MAX_EST_TOKENS:=100000}"
: "${MAX_SINGLE_SESSION_TOKENS:=60000}"
: "${MAX_BYTES:=120000}"

# 可选本地/远程 Embedding 点火层（默认 off，零外部依赖；openai 模式可额外设置 DREAM_EMBED_API_KEY）
: "${DREAM_EMBED_PROVIDER:=off}"   # off | ollama | openai
: "${DREAM_EMBED_MODEL:=bge-m3}"
: "${DREAM_EMBED_URL:=http://127.0.0.1:11434/api/embed}"
: "${DREAM_EMBED_TIMEOUT_MS:=150}"

# 索引收敛与 transcript 保留策略：主力用 brain.db，basic-memory 降级为可选（1=开启 reindex）
: "${DREAM_BASIC_MEMORY_REINDEX:=0}"
: "${TRANSCRIPT_COMPRESS_DAYS:=30}"
: "${TRANSCRIPT_DELETE_DAYS:=90}"
EOF
  echo "[init] created $KB_DIR/.dream/always-on.env"
fi

if [ ! -f "$KB_DIR/.dream/synonyms.json" ]; then
  cat > "$KB_DIR/.dream/synonyms.json" << 'EOF'
[
  ["mic", "microphone", "麦克风", "麦", "audioInputs"],
  ["disconnect", "offline", "isolated", "断连", "掉线", "断网"],
  ["cache", "stale", "缓存", "去重", "不刷新"],
  ["auth", "token", "pat", "鉴权", "权限", "凭据"]
]
EOF
  echo "[init] created $KB_DIR/.dream/synonyms.json"
fi

# ---------------------------------------------------------------------------
# 2. 安装通用共享 Skill (~/.agents/skills/agent-dream-memory/SKILL.md)
# ---------------------------------------------------------------------------
SKILL_DIR="$HOME/.agents/skills/agent-dream-memory"
mkdir -p "$SKILL_DIR"
cat > "$SKILL_DIR/SKILL.md" << EOF
---
name: agent-dream-memory
description: >
  Use before starting work whenever the user mentions a local project, past bugs, performance
  baselines, architecture trade-offs, military rules, or asks "how did we do this before",
  or asks to run dream distillation / review SIM proposals.
---

# 全局项目记忆触发规则（agent-dream）

本机所有 AI Agent 共读同一份项目经验库：\`$KB_DIR\`（由 \`$REPO_DIR\` 维护）。

## 何时主动查记忆

1. 用户提到具体项目、历史报错、性能基线、架构取舍、军规红线或「之前怎么做的」时，**动手前优先调用 \`agent-dream\` MCP 的 \`brain_recall\` 工具**（未接 MCP 时回退执行 \`python3 $REPO_DIR/tools/dream_brain.py recall "<关键词/现象>" --cwd "\$PWD" --explain\`，或直读 \`$KB_DIR/_index.md\` / 使用 \`basic-memory\` 搜索）。
2. 命中相关 \`[[slug]]\` 后，**优先通过 MCP 的 \`brain_read\` 展开对应的 1–3 篇笔记**（位于 \`$KB_DIR/projects/<项目名>/\` 或 \`$KB_DIR/lessons/\`），遵守其中的军规并避开已证伪的弯路。
3. **赫布自动强化**：通过 MCP \`brain_read\` 读取或在 Claude Code 中触发 \`PostToolUse(Read)\` 时，系统会自动强化命中的记忆节点并建立同会话共读边，无需手动记账（仅在离线脚本或无 MCP/Hook 环境中按需回退使用 \`dream_brain.py reinforce <slug1> <slug2>\`）。
4. **不要把过期细节当现状**：如果代码或实机事实与旧笔记矛盾，以实机为准。

## 何时沉淀记忆（Dream）与审核 SIM 提案

1. 当用户明确要求跑 \`dream\` / 沉淀经验时，按 \`$REPO_DIR/README.md\` 执行导出 → 蒸馏 → \`validate.py --check --mode deep --strict-layout\` → \`mark-done\` + \`dream_brain.py build --prune\` + \`basic-memory reindex\`。
2. 当用户说「看看 SIM 提案」「审核自进化建议」时，读取 \`$KB_DIR/meta/sim-proposals.md\` 列出所有 \`pending_review\` 条目供人工拍板。
EOF
echo "[skill] installed $SKILL_DIR/SKILL.md"

# ---------------------------------------------------------------------------
# 3. 幂等写入全局规则块 + 挂接已探测到的本地 Agent
# ---------------------------------------------------------------------------
upsert_rule_block() {
  local target_file="$1"
  mkdir -p "$(dirname "$target_file")"
  python3 - "$target_file" "$KB_DIR" "$REPO_DIR" << 'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
kb_dir, repo_dir = sys.argv[2], sys.argv[3]
start_mark = "<!-- agent-dream:start -->"
end_mark = "<!-- agent-dream:end -->"
block = f"""{start_mark}
# 全局项目记忆触发规则（agent-dream）

本机所有 AI Agent 共读同一份项目经验库：`{kb_dir}`（由 `{repo_dir}` 维护）。

- **动手前查记忆**：当用户提到具体项目、历史报错、性能基线、架构取舍、军规红线或「之前怎么做的」时，优先调用 `agent-dream` MCP 的 `brain_recall` / `brain_read`（无 MCP 时回退运行 `python3 {repo_dir}/tools/dream_brain.py recall "<现象>" --cwd "$PWD"` 或读 `{kb_dir}/_index.md`），命中后只展开 1–3 篇相关笔记；若代码/实机与旧笔记矛盾，以实机为准。
- **沉淀记忆（Dream）**：当用户要求跑 `dream` / 沉淀经验时，按 `{repo_dir}/README.md` 执行导出 → 蒸馏 → `validate.py --check --mode deep --strict-layout` → `mark-done` + `dream_brain.py build --prune`。
{end_mark}
"""

existing = path.read_text(encoding="utf-8") if path.is_file() else ""
if start_mark in existing and end_mark in existing:
    pre = existing.split(start_mark, 1)[0]
    post = existing.split(end_mark, 1)[1].lstrip("\n")
    updated = (pre.rstrip("\n") + "\n\n" if pre.strip() else "") + block + ("\n" + post if post else "")
elif "全局项目记忆触发规则（agent-dream）" in existing:
    # 已有手工配置的同款规则，不重复追加
    sys.exit(0)
else:
    updated = (existing.rstrip("\n") + "\n\n" if existing.strip() else "") + block

path.write_text(updated, encoding="utf-8")
PY
}

upsert_json_mcp_server() {
  local target_file="$1"
  local server_name="$2"
  local cmd="$3"
  local secure_mode="$4"
  shift 4
  mkdir -p "$(dirname "$target_file")"
  python3 - "$target_file" "$server_name" "$cmd" "$secure_mode" "$@" << 'PY'
import json, os, shutil, sys
from pathlib import Path

p = Path(sys.argv[1])
server_name = sys.argv[2]
cmd = sys.argv[3]
secure = sys.argv[4] == "1"
args = sys.argv[5:]

if p.is_file():
    if secure:
        bak = p.with_name(p.name + ".bak-pre-dream-bootstrap")
        if not bak.exists():
            shutil.copy2(p, bak)
            os.chmod(bak, 0o600)
    raw = p.read_text(encoding="utf-8")
    data = json.loads(raw) if raw.strip() else {}
else:
    data = {}

if not isinstance(data, dict):
    data = {}

servers = data.setdefault("mcpServers", {})
if server_name not in servers:
    servers[server_name] = {
        "command": cmd,
        "args": args,
    }
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if secure:
        os.chmod(tmp, 0o600)
    os.replace(tmp, p)
PY
}

upsert_codex_mcp_server() {
  local target_file="$1"
  local server_name="$2"
  local cmd="$3"
  shift 3
  mkdir -p "$(dirname "$target_file")"
  python3 - "$target_file" "$server_name" "$cmd" "$@" << 'PY'
import json, os, re, shutil, sys
from pathlib import Path

p = Path(sys.argv[1])
server_name = sys.argv[2]
cmd = sys.argv[3]
args = sys.argv[4:]

existing = ""
if p.is_file():
    existing = p.read_text(encoding="utf-8")

esc = re.escape(server_name)
pat = re.compile(rf'(?m)^\s*\[mcp_servers\.(?:{esc}|"{esc}"|\'{esc}\')\]')
if pat.search(existing):
    sys.exit(0)

if p.is_file():
    bak = p.with_name(p.name + ".bak-pre-dream-bootstrap")
    if not bak.exists():
        shutil.copy2(p, bak)

block = (
    f"[mcp_servers.{server_name}]\n"
    f"command = {json.dumps(cmd, ensure_ascii=False)}\n"
    f"args = {json.dumps(args, ensure_ascii=False)}\n"
)
if existing.strip():
    updated = existing.rstrip("\n") + "\n\n" + block
else:
    updated = block

tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
tmp.write_text(updated, encoding="utf-8")
os.replace(tmp, p)
PY
}

MCP_SERVER_PY="$REPO_DIR/tools/dream_brain_mcp.py"
MCP_ARGS=("$MCP_SERVER_PY")
if [ "$KB_DIR" != "$HOME/knowledge" ]; then
  MCP_ARGS+=("--kb-dir" "$KB_DIR")
fi

WIRED=()

# Claude Code
if [ -d "$HOME/.claude" ] || [ -f "$HOME/.claude.json" ] || command -v claude >/dev/null 2>&1; then
  upsert_rule_block "$HOME/.claude/CLAUDE.md"
  python3 - "$HOME/.claude/settings.json" "$REPO_DIR/tools/dream_brain.py" << 'PY'
import json, os, shutil, sys
from pathlib import Path

p = Path(sys.argv[1])
brain_py = sys.argv[2]
p.parent.mkdir(parents=True, exist_ok=True)
if p.is_file():
    bak = p.with_name(p.name + ".bak-pre-dream-bootstrap")
    if not bak.exists():
        shutil.copy2(p, bak)
        os.chmod(bak, 0o600)
    raw = p.read_text(encoding="utf-8")
    data = json.loads(raw) if raw.strip() else {}
else:
    data = {}

hooks = data.setdefault("hooks", {})
changed = False

ups = hooks.setdefault("UserPromptSubmit", [])
cmd_prompt = f"python3 {brain_py} hook"
has_prompt = any(
    isinstance(e, dict) and any(isinstance(h, dict) and h.get("command") == cmd_prompt for h in e.get("hooks", []))
    for e in ups
)
if not has_prompt:
    ups.append({"hooks": [{"type": "command", "command": cmd_prompt, "timeout": 5}]})
    changed = True

ptu = hooks.setdefault("PostToolUse", [])
cmd_read = f"python3 {brain_py} hook-read"
has_read = any(
    isinstance(e, dict)
    and e.get("matcher") == "Read"
    and any(isinstance(h, dict) and h.get("command") == cmd_read for h in e.get("hooks", []))
    for e in ptu
)
if not has_read:
    ptu.append({"matcher": "Read", "hooks": [{"type": "command", "command": cmd_read, "timeout": 5}]})
    changed = True

if changed:
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
PY
  if [ -f "$HOME/.claude.json" ] || [ -d "$HOME/.claude" ]; then
    upsert_json_mcp_server "$HOME/.claude.json" "agent-dream" "python3" 1 "${MCP_ARGS[@]}"
  fi
  WIRED+=("claude(CLAUDE.md+UserPromptSubmit/PostToolUse hooks+MCP)")
fi

# Codex
if [ -d "$HOME/.codex" ] || command -v codex >/dev/null 2>&1; then
  upsert_rule_block "$HOME/.codex/AGENTS.md"
  upsert_codex_mcp_server "$HOME/.codex/config.toml" "agent-dream" "python3" "${MCP_ARGS[@]}"
  WIRED+=("codex(AGENTS.md+MCP)")
fi

# Antigravity / Gemini
if [ -d "$HOME/.gemini" ]; then
  upsert_rule_block "$HOME/.gemini/GEMINI.md"
  upsert_json_mcp_server "$HOME/.gemini/config/mcp_config.json" "agent-dream" "python3" 0 "${MCP_ARGS[@]}"
  WIRED+=("antigravity(GEMINI.md+MCP)")
fi

# Kimi Code
if [ -d "$HOME/.kimi-code" ] || command -v kimi >/dev/null 2>&1; then
  upsert_rule_block "$HOME/.kimi-code/SYSTEM.md"
  upsert_json_mcp_server "$HOME/.kimi-code/mcp.json" "agent-dream" "python3" 0 "${MCP_ARGS[@]}"
  WIRED+=("kimi(SYSTEM.md+MCP)")
fi

# Cursor
if [ -d "$HOME/.cursor" ]; then
  mkdir -p "$HOME/.cursor/skills"
  ln -sfn "$SKILL_DIR" "$HOME/.cursor/skills/agent-dream-memory"
  upsert_json_mcp_server "$HOME/.cursor/mcp.json" "agent-dream" "python3" 0 "${MCP_ARGS[@]}"
  BM_BIN="$(command -v basic-memory || true)"
  if [ -n "$BM_BIN" ]; then
    upsert_json_mcp_server "$HOME/.cursor/mcp.json" "basic-memory" "$BM_BIN" 0 "mcp" "--transport" "stdio" "--project" "kb"
    WIRED+=("cursor(skill+agent-dream/basic-memory MCP)")
  else
    WIRED+=("cursor(skill+agent-dream MCP)")
  fi
fi

# DeepSeek Harness (dsh)
if [ -d "$HOME/.dsh" ] || command -v dsh >/dev/null 2>&1; then
  mkdir -p "$HOME/.dsh/skills"
  if [ ! -e "$HOME/.dsh/skills/agent-dream-memory" ] || [ -L "$HOME/.dsh/skills/agent-dream-memory" ]; then
    ln -sfn "$SKILL_DIR" "$HOME/.dsh/skills/agent-dream-memory"
  fi
  DSH_PATCH="$HOME/.dsh/profiles/desktop/cordis.patch.yml"
  if [ -f "$DSH_PATCH" ]; then
    python3 - "$DSH_PATCH" "${MCP_ARGS[@]}" << 'PY'
import json, os, shutil, sys
from pathlib import Path

p = Path(sys.argv[1])
args = sys.argv[2:]
text = p.read_text(encoding="utf-8")
if "agent-dream-mcp-brain" in text or "dream_brain_mcp.py" in text:
    sys.exit(0)

bak = p.with_name(p.name + ".bak-pre-dream-bootstrap")
if not bak.exists():
    shutil.copy2(p, bak)
    os.chmod(bak, 0o600)

args_json = json.dumps(args, ensure_ascii=False)
block = (
    "\n- insert:\n"
    "    # agent-dream\n"
    "    - id: agent-dream-mcp-brain\n"
    "      name: \"@deepseek-ai/dsh-mcp-client\"\n"
    "      config:\n"
    "        serverName: \"agent-dream\"\n"
    "        transport: \"stdio\"\n"
    "        command: \"python3\"\n"
    f"        args: {args_json}\n"
)
updated = text.rstrip("\n") + "\n" + block
tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
tmp.write_text(updated, encoding="utf-8")
os.chmod(tmp, 0o600)
os.replace(tmp, p)
PY
    WIRED+=("dsh(skill+MCP)")
  else
    WIRED+=("dsh(skill)")
  fi
fi

echo "[agents] wired: ${WIRED[*]:-(none detected yet; shared skill ready in ~/.agents/skills)}"

# ---------------------------------------------------------------------------
# 4. 初始化 basic-memory（可选）+ 构建初始脑图
# ---------------------------------------------------------------------------
if command -v basic-memory >/dev/null 2>&1; then
  basic-memory project add kb "$KB_DIR" >/dev/null 2>&1 || true
  basic-memory project default kb >/dev/null 2>&1 || true
  echo "[index] basic-memory project 'kb' -> $KB_DIR"
fi

python3 "$REPO_DIR/tools/dream_brain.py" --kb-dir "$KB_DIR" build

# ---------------------------------------------------------------------------
# 5. 可选安装 macOS launchd 夜间定时唤醒
# ---------------------------------------------------------------------------
if [ "$WITH_LAUNCHD" -eq 1 ]; then
  if [ "$(uname -s)" = "Darwin" ]; then
    KB_DIR="$KB_DIR" "$REPO_DIR/tools/install_launchd.sh" install "$HOUR" "$MINUTE"
  else
    echo "[warn] --with-launchd 仅支持 macOS；Linux 请使用 cron 定时调用 $REPO_DIR/tools/dream_always_on.sh"
  fi
else
  echo "[next] 如需开启 macOS 每天凌晨 03:30 自动做梦，执行："
  echo "       $REPO_DIR/tools/install_launchd.sh install 3 30"
fi

echo "=== bootstrap complete ==="
