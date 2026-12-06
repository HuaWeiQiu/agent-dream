#!/usr/bin/env bash
# bootstrap.sh — 一键部署 agent-dream（零公司硬编码、幂等、自动备份）。
# 用法: ./tools/bootstrap.sh [--kb-dir ~/knowledge] [--with-launchd] [--hour 3] [--minute 30]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
KB_DIR="${KB_DIR:-$HOME/knowledge}"
WITH_LAUNCHD=0 HOUR=3 MINUTE=30

while [ "$#" -gt 0 ]; do
  case "$1" in
    --kb-dir) [ "$#" -ge 2 ] || { echo "缺少 --kb-dir 参数值" >&2; exit 2; }; KB_DIR="$2"; shift 2 ;;
    --with-launchd) WITH_LAUNCHD=1; shift ;;
    --hour) [ "$#" -ge 2 ] || { echo "缺少 --hour 参数值" >&2; exit 2; }; HOUR="$2"; shift 2 ;;
    --minute) [ "$#" -ge 2 ] || { echo "缺少 --minute 参数值" >&2; exit 2; }; MINUTE="$2"; shift 2 ;;
    -h|--help) sed -n '2,4p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

KB_DIR="${KB_DIR/#\~/$HOME}"
export KB_DIR
echo "=== agent-dream bootstrap ==="
echo "REPO_DIR: $REPO_DIR | KB_DIR: $KB_DIR | HOME: $HOME"

# 1. 初始化目录 + always-on.env（其余骨架、Skill 与本地 Agent 挂载由单次 Python 统一完成）
mkdir -p "$KB_DIR/projects" "$KB_DIR/lessons" "$KB_DIR/meta" "$KB_DIR/.dream/transcripts" "$KB_DIR/.dream/logs"

if [ ! -f "$KB_DIR/.dream/always-on.env" ]; then
  cat > "$KB_DIR/.dream/always-on.env" << 'EOF'
# agent-dream Always-On 本机运行参数（:= 赋值允许命令行临时覆盖）
: "${DREAM_RUNNER:=auto}"
: "${DREAM_DISTILL_MODE:=legacy}"  # legacy | compiler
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
: "${MAX_SINGLE_SESSION_TOKENS:=25000}"
: "${MAX_BYTES:=120000}"
: "${DREAM_EMBED_PROVIDER:=off}"   # off | ollama | openai
: "${DREAM_EMBED_MODEL:=bge-m3}"
: "${DREAM_EMBED_URL:=http://127.0.0.1:11434/api/embed}"
: "${DREAM_EMBED_TIMEOUT_MS:=150}"
: "${DREAM_BASIC_MEMORY_REINDEX:=0}"
: "${TRANSCRIPT_COMPRESS_DAYS:=30}"
: "${TRANSCRIPT_DELETE_DAYS:=90}"
EOF
  chmod 600 "$KB_DIR/.dream/always-on.env"
  echo "[init] created $KB_DIR/.dream/always-on.env"
fi

# 2. 单次 Python：初始化骨架文件、写入共享 Skill、幂等挂载本机已安装的 Agent
python3 - "$REPO_DIR" "$KB_DIR" << 'PY'
import json, os, re, shutil, sys
from pathlib import Path

repo_dir, kb_dir, home = Path(sys.argv[1]), Path(sys.argv[2]), Path.home()
sys.path.insert(0, str(repo_dir / "tools"))
from dream_io import atomic_write_text, now_iso, save_json

starters = {
    kb_dir / "_index.md": (
        "# 项目知识库索引\n\n"
        "> 所有本地 Agent 动手前先读此目录，按需只展开相关 1–3 篇笔记；若实机/最新代码与旧笔记矛盾，以实机为准。\n\n"
        "## 跨项目通用 (lessons)\n\n## 元记忆与自进化 (meta)\n"
    ),
    kb_dir / ".dream" / "ignore": "# 忽略临时测试目录或不想入库的 session_id（支持子串或 glob）\n/tmp/\n/private/tmp/\n",
    kb_dir / ".dream" / "projects.json": "{}\n",
    kb_dir / ".dream" / "synonyms.json": json.dumps([
        ["mic", "microphone", "麦克风", "麦", "audioInputs"],
        ["disconnect", "offline", "isolated", "断连", "掉线", "断网"],
        ["cache", "stale", "缓存", "去重", "不刷新"],
        ["auth", "token", "pat", "鉴权", "权限", "凭据"],
    ], ensure_ascii=False, indent=2) + "\n",
}
for p, text in starters.items():
    if not p.is_file():
        atomic_write_text(p, text)
        print(f"[init] created {p}")
state_path = kb_dir / ".dream" / "state.json"
if not state_path.is_file():
    save_json(state_path, {"last_run": now_iso(), "sessions": {}})
    print(f"[init] created {state_path}")

skill_dir = home / ".agents" / "skills" / "agent-dream-memory"
skill_md = skill_dir / "SKILL.md"
atomic_write_text(skill_md, f"""---
name: agent-dream-memory
description: >
  Use before starting work whenever the user mentions a local project, past bugs, performance
  baselines, architecture trade-offs, military rules, or asks "how did we do this before" /
  "what have I been working on recently" / "recent progress", or asks to run dream distillation
  or review SIM proposals.
---

# 全局项目记忆触发规则（agent-dream）

本机所有 AI Agent 共读同一份项目经验库：`{kb_dir}`（由 `{repo_dir}` 维护，Always-On 每日 03:30 自动增量蒸馏，也支持手动触发）。

## 何时主动查记忆（按问题类型选工具）

1. **具体项目 / 历史报错 / 性能基线 / 架构取舍 / 军规红线 / 「之前怎么做的」**：
   - 动手前优先调用 `agent-dream` MCP 的 `brain_recall`（支持可选 `since` / `until` 日期窗口；`explain=True` 时会给出 `next_clues` 供 2 跳定向追查；无 MCP 时回退执行 `python3 "{repo_dir}/tools/dream_brain.py" recall "<关键词/现象>" --cwd "$PWD" --explain` 或读 `{kb_dir}/_index.md`）。
   - 命中相关 `[[slug]]` 后，通过 MCP `brain_read` 展开 1–3 篇笔记（`{kb_dir}/projects/<项目名>/` 或 `{kb_dir}/lessons/`），遵守军规并避开已证伪弯路。
   - 仅当 `brain_read` 编译笔记和 `source_quote` 仍缺少具体命令/报错细节时，按需调用 `brain_evidence(slug, query, include_neighbors=...)` 钻取关联脱敏原文片段（严格隔离于 `raw-transcript-evidence` 围栏内）。
2. **某项目近 7 天动态 / 开工热身**：
   - 调用 `agent-dream` MCP 的 `brain_brief(cwd="<项目目录>")` 获取最新必读笔记、7 天变更和待闭环 SIM。
3. **跨项目泛问「最近在忙什么 / 这两天改了什么 / 近期进展」**：
   - 先调用 `agent-dream` MCP 的 `brain_recent(days=2)`（快速只读热上下文，看近 48h 跨 8 工具未蒸馏/未提交对话动态）与 `brain_dashboard`（看最近蒸馏入库笔记），再按需结合 `git log` 补全代码提交细节。
4. **赫布自动强化**：MCP `brain_read` 或 Claude Code `PostToolUse(Read)` 自动强化；离线回退 `dream_brain.py reinforce <slug1> <slug2>`。
5. **不要把过期细节当现状**：实机/代码与旧笔记矛盾时以实机为准。

## 何时沉淀记忆（Dream）与审核 SIM 提案

1. 本机默认由 Always-On 定时任务每日自动蒸馏；当用户要求**立即跑一次 `dream`** 时，优先执行 `{repo_dir}/tools/dream_always_on.sh --force`（或按 `{repo_dir}/README.md` 手动走导出 → 蒸馏 → `validate.py --check --mode deep --strict-layout` → `mark-done` + `dream_brain.py build --prune`）。
2. 用户审核 SIM 提案时，读取 `{kb_dir}/meta/sim-proposals.md`（或跑 `dream_gate.sh sim list`）列出 `pending_review` / 未回填条目供人工拍板。
""")
print(f"[skill] installed {skill_md}")


def backup_once(p: Path, secure: bool = False) -> None:
    if p.is_file():
        bak = p.with_name(p.name + ".bak-pre-dream-bootstrap")
        if not bak.exists():
            shutil.copy2(p, bak)
            if secure:
                os.chmod(bak, 0o600)


def upsert_rule(p: Path) -> None:
    start, end = "<!-- agent-dream:start -->", "<!-- agent-dream:end -->"
    block = (
        f"{start}\n# 全局项目记忆触发规则（agent-dream）\n\n"
        f"本机所有 AI Agent 共读同一份项目经验库：`{kb_dir}`（由 `{repo_dir}` 维护，Always-On 自动蒸馏）。\n\n"
        f'- **动手前查记忆**：具体项目/报错/基线/军规优先调用 `agent-dream` MCP 的 `brain_recall`（可带 `since`/`until` 及用 `next_clues` 多跳）/`brain_read`（缺原话细节再按需 `brain_evidence`；无 MCP 回退 `python3 "{repo_dir}/tools/dream_brain.py" recall "<现象>" --cwd "$PWD"` 或 `{kb_dir}/_index.md`）；查近 48h 跨工具动态用 `brain_recent(days=2)` + `brain_dashboard` / `brain_brief(cwd)`；仅展开 1–3 篇，实机优先。\n'
        f"- **沉淀记忆（Dream）**：每日自动蒸馏，手动立即触发用 `{repo_dir}/tools/dream_always_on.sh --force`。\n"
        f"{end}\n"
    )
    existing = p.read_text(encoding="utf-8") if p.is_file() else ""
    if start in existing and end in existing:
        pre, post = existing.split(start, 1)[0], existing.split(end, 1)[1].lstrip("\n")
        updated = (pre.rstrip("\n") + "\n\n" if pre.strip() else "") + block + ("\n" + post if post else "")
    elif "全局项目记忆触发规则（agent-dream）" in existing:
        return
    else:
        updated = (existing.rstrip("\n") + "\n\n" if existing.strip() else "") + block
    atomic_write_text(p, updated)


def upsert_json_mcp(p: Path, name: str, cmd: str, args: list, secure: bool = False) -> None:
    if p.is_file():
        if secure:
            backup_once(p, secure=True)
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
    else:
        data = {}
    if not isinstance(data, dict):
        data = {}
    servers = data.setdefault("mcpServers", {})
    if name not in servers:
        servers[name] = {"command": cmd, "args": args}
        save_json(p, data, mode=0o600 if secure else None)


def upsert_codex_mcp(p: Path, name: str, cmd: str, args: list) -> None:
    existing = p.read_text(encoding="utf-8") if p.is_file() else ""
    esc = re.escape(name)
    if re.search(rf'(?m)^\s*\[mcp_servers\.(?:{esc}|"{esc}"|\'{esc}\')\]', existing):
        return
    backup_once(p)
    block = f"[mcp_servers.{name}]\ncommand = {json.dumps(cmd, ensure_ascii=False)}\nargs = {json.dumps(args, ensure_ascii=False)}\n"
    atomic_write_text(p, (existing.rstrip("\n") + "\n\n" + block) if existing.strip() else block)


def wire_claude_hooks(p: Path, brain_py: Path, custom_kb: bool) -> None:
    backup_once(p, secure=True)
    raw = p.read_text(encoding="utf-8") if p.is_file() else ""
    data = json.loads(raw) if raw.strip() else {}
    hooks = data.setdefault("hooks", {})
    kb_flag = f' --kb-dir "{kb_dir}"' if custom_kb else ""
    changed = False
    for event, cmd, matcher in (
        ("UserPromptSubmit", f'python3 "{brain_py}"{kb_flag} hook', ""),
        ("PostToolUse", f'python3 "{brain_py}"{kb_flag} hook-read', "Read"),
    ):
        arr = hooks.setdefault(event, [])
        if not any(
            isinstance(e, dict) and (not matcher or e.get("matcher") == matcher)
            and any(isinstance(h, dict) and h.get("command") == cmd for h in e.get("hooks", []))
            for e in arr
        ):
            entry = {"hooks": [{"type": "command", "command": cmd, "timeout": 5}]}
            if matcher:
                entry["matcher"] = matcher
            arr.append(entry)
            changed = True
    if changed:
        save_json(p, data, mode=0o600)


def link_skill(dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or not dst.exists():
        if dst.is_symlink():
            dst.unlink()
        dst.symlink_to(skill_dir)


custom_kb = str(kb_dir) != str(home / "knowledge")
mcp_args = [str(repo_dir / "tools" / "dream_brain_mcp.py")] + (["--kb-dir", str(kb_dir)] if custom_kb else [])
wired = []

if (home / ".claude").is_dir() or (home / ".claude.json").is_file() or shutil.which("claude"):
    upsert_rule(home / ".claude" / "CLAUDE.md")
    wire_claude_hooks(home / ".claude" / "settings.json", repo_dir / "tools" / "dream_brain.py", custom_kb)
    if (home / ".claude.json").is_file() or (home / ".claude").is_dir():
        upsert_json_mcp(home / ".claude.json", "agent-dream", "python3", mcp_args, secure=True)
    wired.append("claude(CLAUDE.md+UserPromptSubmit/PostToolUse hooks+MCP)")

if (home / ".codex").is_dir() or shutil.which("codex"):
    upsert_rule(home / ".codex" / "AGENTS.md")
    upsert_codex_mcp(home / ".codex" / "config.toml", "agent-dream", "python3", mcp_args)
    wired.append("codex(AGENTS.md+MCP)")

for cond, rule_p, mcp_p, label in (
    ((home / ".gemini").is_dir(), home / ".gemini" / "GEMINI.md", home / ".gemini" / "config" / "mcp_config.json", "antigravity(GEMINI.md+MCP)"),
    ((home / ".kimi-code").is_dir() or bool(shutil.which("kimi")), home / ".kimi-code" / "SYSTEM.md", home / ".kimi-code" / "mcp.json", "kimi(SYSTEM.md+MCP)"),
):
    if cond:
        upsert_rule(rule_p)
        upsert_json_mcp(mcp_p, "agent-dream", "python3", mcp_args)
        wired.append(label)

if (home / ".cursor").is_dir():
    link_skill(home / ".cursor" / "skills" / "agent-dream-memory")
    upsert_json_mcp(home / ".cursor" / "mcp.json", "agent-dream", "python3", mcp_args)
    bm = shutil.which("basic-memory")
    if bm:
        upsert_json_mcp(home / ".cursor" / "mcp.json", "basic-memory", bm, ["mcp", "--transport", "stdio", "--project", "kb"])
        wired.append("cursor(skill+agent-dream/basic-memory MCP)")
    else:
        wired.append("cursor(skill+agent-dream MCP)")

if (home / ".dsh").is_dir() or shutil.which("dsh"):
    link_skill(home / ".dsh" / "skills" / "agent-dream-memory")
    dsh_patch = home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
    if dsh_patch.is_file():
        text = dsh_patch.read_text(encoding="utf-8")
        if "agent-dream-mcp-brain" not in text and "dream_brain_mcp.py" not in text:
            backup_once(dsh_patch, secure=True)
            block = (
                '\n- insert:\n    # agent-dream\n    - id: agent-dream-mcp-brain\n'
                '      name: "@deepseek-ai/dsh-mcp-client"\n      config:\n'
                '        serverName: "agent-dream"\n        transport: "stdio"\n'
                f'        command: "python3"\n        args: {json.dumps(mcp_args, ensure_ascii=False)}\n'
            )
            atomic_write_text(dsh_patch, text.rstrip("\n") + "\n" + block, mode=0o600)
        wired.append("dsh(skill+MCP)")
    else:
        wired.append("dsh(skill)")

print("[agents] wired:", " ".join(wired) if wired else "(none detected yet; shared skill ready in ~/.agents/skills)")
PY

# 3. 可选 basic-memory + 初始脑图 + 可选 launchd
if command -v basic-memory >/dev/null 2>&1; then
  basic-memory project add kb "$KB_DIR" >/dev/null 2>&1 || true
  basic-memory project default kb >/dev/null 2>&1 || true
  echo "[index] basic-memory project 'kb' -> $KB_DIR"
fi
python3 "$REPO_DIR/tools/dream_brain.py" --kb-dir "$KB_DIR" build

if [ "$WITH_LAUNCHD" -eq 1 ]; then
  if [ "$(uname -s)" = "Darwin" ]; then
    KB_DIR="$KB_DIR" "$REPO_DIR/tools/install_launchd.sh" install "$HOUR" "$MINUTE"
  else
    echo "[warn] --with-launchd 仅支持 macOS；Linux 请用 cron 调用 $REPO_DIR/tools/dream_always_on.sh"
  fi
else
  echo "[next] macOS 每天 03:30 自动做梦: $REPO_DIR/tools/install_launchd.sh install 3 30"
fi
echo "=== bootstrap complete ==="
