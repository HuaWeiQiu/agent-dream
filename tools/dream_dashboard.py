#!/usr/bin/env python3
# dream_dashboard.py — agent-dream 的通用状态层（只读）。
#
# 一份聚合，三种出口：
#   --json          吐一份快照 JSON（脚本 / 其他 agent 直接吃）
#   --serve [port]  本地 HTTP，浏览器开一个页面（零外部依赖，标准库 http.server）
#   (MCP)           dream_brain_mcp.py 里 brain_dashboard 工具调用 collect() 返回同一份数据
#
# 设计原则：只读 .dream/ 和 KB 目录，不写任何文件；所有路径以 KB_DIR 为根；
# 数据缺失时给 None 而不是炸——dashboard 的职责是"看见"，不是"判定"。

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

SCRIPT_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------


def _load_json(p: Path, default: Any = None) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _iso_age_minutes(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        dt = _dt.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return round((_dt.datetime.now(_dt.timezone.utc) - dt).total_seconds() / 60, 1)
    except Exception:
        return None


def _count_md(root: Path, subdir: str) -> int:
    d = root / subdir
    if not d.is_dir():
        return 0
    return sum(1 for _ in d.rglob("*.md") if ".dream" not in _.parts)


def _project_distribution(root: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    pdir = root / "projects"
    if not pdir.is_dir():
        return out
    for p in sorted(pdir.iterdir()):
        if p.is_dir():
            out.append({"project": p.name, "notes": _count_md(root, f"projects/{p.name}")})
    out.sort(key=lambda x: -x["notes"])
    return out


def _sim_open(root: Path) -> Dict[str, Any]:
    sim = root / "meta" / "sim-proposals.md"
    if not sim.is_file():
        return {"exists": False, "open_count": 0, "titles": []}
    try:
        sys.path.insert(0, str(SCRIPT_DIR))
        from dream_brain_mcp import _parse_sim_proposals, _is_placeholder_outcome  # type: ignore

        props = _parse_sim_proposals(root)
        open_p = [p for p in props if p["status"] in ("proposed", "accepted") and _is_placeholder_outcome(p["actual_outcome"])]
        return {
            "exists": True,
            "open_count": len(open_p),
            "titles": [f"{p['id']}: {p['title']}"[:80] for p in open_p[:5]],
        }
    except Exception as e:  # MCP 模块导入失败不该拖垮 dashboard
        return {"exists": True, "open_count": None, "titles": [], "error": str(e)[:80]}


def _run_history(kb: Path, limit: int = 10) -> List[Dict[str, Any]]:
    idx = _load_json(kb / ".dream" / "history" / "index.json", {})
    runs = idx.get("runs", []) if isinstance(idx, dict) else []
    out = []
    for r in runs[-limit:][::-1]:
        out.append(
            {
                "run_id": r.get("run_id"),
                "created_at": r.get("created_at"),
                "undone": r.get("undone"),
                "added": len(r.get("added") or []),
                "modified": len(r.get("modified") or []),
                "deleted": len(r.get("deleted") or []),
                "violations": len(r.get("violations") or []),
                "salvaged": r.get("salvaged_count"),
            }
        )
    return out


def _index_entry_lengths(kb: Path) -> Dict[str, Any]:
    idx = kb / "_index.md"
    if not idx.is_file():
        return {"exists": False}
    total = 0
    over = 0
    longest = 0
    for line in idx.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.lstrip()
        if not s.startswith("- [["):
            continue
        total += 1
        n = len(s[2:].encode("utf-8"))
        longest = max(longest, n)
        if n > 200:
            over += 1
    return {"exists": True, "entries": total, "over_200_bytes": over, "longest_bytes": longest, "bytes": idx.stat().st_size}


def _launchd_state() -> Dict[str, Any]:
    import subprocess

    try:
        # launchctl list <label> 新版输出是 JSON 字典（含 PID / LastExitStatus）
        r = subprocess.run(["launchctl", "list", "com.agent-dream.always-on"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return {"loaded": False}
        out = r.stdout.strip()
        if not out:
            return {"loaded": False}
        # 形态 A：old-style plist  "Key" = value;
        if out.startswith("{") and '" = "' in out or '" = ' in out[:200]:
            m_pid = re.search(r'"PID"\s*=\s*(\d+)', out)
            m_exit = re.search(r'"LastExitStatus"\s*=\s*(\d+)', out)
            return {"loaded": True, "pid": int(m_pid.group(1)) if m_pid else None,
                    "last_exit": int(m_exit.group(1)) if m_exit else None}
        # 形态 B：JSON
        try:
            d = json.loads(out)
            return {"loaded": True, "pid": d.get("PID"), "last_exit": d.get("LastExitStatus")}
        except Exception:
            pass
        # 形态 C：tab 分隔 "PID\tStatus\tLabel"
        parts = out.splitlines()[0].split("\t")
        return {"loaded": True, "pid": parts[0] if parts and parts[0] != "-" else None,
                "last_exit": parts[1] if len(parts) > 1 else None}
    except Exception as e:
        return {"loaded": None, "error": str(e)[:60]}


def _next_run_minutes() -> Optional[int]:
    """launchd 每天 03:30 触发；算距下一次还有几分钟。"""
    now = _dt.datetime.now()
    nxt = now.replace(hour=3, minute=30, second=0, microsecond=0)
    if nxt <= now:
        nxt += _dt.timedelta(days=1)
    return round((nxt - now).total_seconds() / 60)


def _lock_held(kb: Path) -> bool:
    return (kb / ".dream" / ".lock").is_dir() or (kb / ".dream" / "lock").is_dir()


def _last_productive(kb: Path) -> Optional[Dict[str, Any]]:
    """最近一次有产出的运行。当前 last_run 是 idle 时，前端用它展示"上一轮真正干了什么"。"""
    cur = _load_json(kb / ".dream" / "last-auto-run.json", {}) or {}
    if (cur.get("analyzed_ok") or 0) > 0:
        return None  # 当前轮本身就有产出，前端直接用 last_run
    runs = _run_history(kb, limit=10)
    for r in runs:
        if not r.get("undone") and (r.get("added") or r.get("modified")):
            return {"run_id": r.get("run_id"), "created_at": r.get("created_at"),
                    "added": r.get("added"), "modified": r.get("modified"), "source": "history"}
    return None


def _distill_config(kb: Path) -> Dict[str, Any]:
    """从 always-on.env 解析两角色的 runner/model（只读文本解析，不 source）。

    env 用 `: "${VAR:=default}"` 展开式；命令行覆盖的值这里看不到（只看文件默认），
    对"面板展示配置"够用——真跑的值在 last-auto-run.log 里。
    """
    env = kb / ".dream" / "always-on.env"
    vals: Dict[str, str] = {}
    if env.is_file():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r'^\s*:\s*"\$\{(\w+):=([^}]*)\}"', line)
            if m:
                v = m.group(2)
                # 嵌套 ${DREAM_RUNNER} 回落
                m2 = re.fullmatch(r"\$\{(\w+)\}", v)
                if m2 and m2.group(1) in vals:
                    v = vals[m2.group(1)]
                vals[m.group(1)] = v
    g = vals.get
    dr = g("DREAM_RUNNER") or "auto"
    ar = g("ANALYZER_RUNNER") or dr
    orr = g("ORGANIZER_RUNNER") or dr
    return {
        "default_runner": dr,
        "analyzer": {"runner": ar, "model": g("ANALYZER_MODEL") or "", "explicit": g("ANALYZER_RUNNER") or ""},
        "organizer": {"runner": orr, "model": g("ORGANIZER_MODEL") or "", "explicit": g("ORGANIZER_RUNNER") or ""},
        "http_url": g("DREAM_HTTP_URL") if orr == "http" else None,
        "concurrency": g("ANALYZER_CONCURRENCY") or "1",
        "budget_usd": {"analyzer": g("ANALYZER_MAX_BUDGET_USD") or "0", "organizer": g("ORGANIZER_MAX_BUDGET_USD") or "0"},
        "min_hours": g("MIN_HOURS") or "20",
        "min_idle": g("MIN_IDLE_MINUTES") or "30",
    }


# 允许从面板改的键：只开 runner/model/并发/预算/间隔，不开路径类（KB_DIR 等）
CONFIG_EDITABLE = {
    "DREAM_RUNNER", "ANALYZER_RUNNER", "ORGANIZER_RUNNER",
    "ANALYZER_MODEL", "ORGANIZER_MODEL",
    "DREAM_HTTP_URL", "DREAM_HTTP_KEY",
    "ANALYZER_CONCURRENCY", "ANALYZER_MAX_BUDGET_USD", "ORGANIZER_MAX_BUDGET_USD",
    "MIN_HOURS", "MIN_IDLE_MINUTES", "MAX_SESSIONS", "MAX_EST_TOKENS",
}
_VALID_RUNNER = {"auto", "claude", "codex", "kimi", "http"}


def write_config(kb: Path, patch: Dict[str, str]) -> Dict[str, Any]:
    """把 patch 写回 always-on.env 的 := 默认值。只改 CONFIG_EDITABLE 白名单内的键。

    - 行格式固定：`: "${KEY:=value}"`；不存在则追加到文件末尾
    - 写前备份到 .dream/always-on.env.bak-<ts>（最多留 5 份）
    - 返回 {"changed": [...], "skipped": [...], "backup": path}
    """
    env = kb / ".dream" / "always-on.env"
    if not env.is_file():
        return {"changed": [], "skipped": list(patch), "error": "env file missing"}
    lines = env.read_text(encoding="utf-8").splitlines()
    changed: List[str] = []
    skipped: List[str] = []
    for key, val in patch.items():
        if key not in CONFIG_EDITABLE:
            skipped.append(key)
            continue
        if key.endswith("_RUNNER") and key != "DREAM_RUNNER" and val not in _VALID_RUNNER:
            skipped.append(key)
            continue
        if key == "DREAM_RUNNER" and val not in {"auto", "claude", "codex", "kimi"}:
            skipped.append(key)
            continue
        if key == "ANALYZER_RUNNER" and val == "http":
            skipped.append(key)  # analyzer 不能 http
            continue
        # 值含 " 或 $ 或 ` 的拒掉（防注入到 bash 文件）
        if any(c in val for c in '"$`\\'):
            skipped.append(key)
            continue
        # 值可以是普通值，或嵌套一层 ${OTHER}；后者要匹配到外层的 }" 而不是嵌套的 }
        pat = re.compile(r'^(\s*:\s*"\$\{' + re.escape(key) + r':=)(\$\{\w+\}|[^}]*)(\}")')
        hit = False
        for i, ln in enumerate(lines):
            m = pat.match(ln)
            if m:
                lines[i] = m.group(1) + val + m.group(3)
                hit = True
                break
        if not hit:
            lines.append(f': "${{{key}:={val}}}"')
        changed.append(key)
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = env.with_name(f"always-on.env.bak-{ts}")
    bak.write_text(env.read_text(encoding="utf-8"), encoding="utf-8")
    # 只留最近 5 份备份
    baks = sorted(env.parent.glob("always-on.env.bak-*"))
    for old in baks[:-5]:
        try:
            old.unlink()
        except OSError:
            pass
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"changed": changed, "skipped": skipped, "backup": str(bak)}


def magpie_models(url: str, timeout: float = 3.0) -> List[str]:
    """从 magpie /v1/models 拉 id 列表；端点不可达返回空。"""
    base = url.rsplit("/v1/", 1)[0] if "/v1/" in url else url.rstrip("/")
    try:
        import urllib.request

        with urllib.request.urlopen(base + "/v1/models", timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", errors="replace"))
        return sorted(m.get("id") for m in d.get("data", []) if m.get("id"))
    except Exception:
        return []


def notes_of(kb: Path, project: str, limit: int = 200) -> List[Dict[str, str]]:
    """从 _index.md 的 '## 项目: <name>' 段里取条目（slug + 一句话）。项目名不合法时返回空。"""
    if not project or "/" in project or project.startswith("."):
        return []
    idx = kb / "_index.md"
    if not idx.is_file():
        return []
    out: List[Dict[str, str]] = []
    in_sec = False
    for line in idx.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("## "):
            title = line[3:].strip()
            # 形态："项目: kt-signal(描述)" / "跨项目经验(lessons/)" / "meta(SIM 提案账本)"
            # 规则：先去尾括号，再按 ": " 切取最后一段，去尾 "/"，与 project 比
            core = re.sub(r"[（(].*$", "", title).strip().rstrip("/")
            name = core.split(": ", 1)[1].strip() if ": " in core else core
            in_sec = name == project or core == project
            continue
        if not in_sec:
            continue
        s = line.lstrip()
        if s.startswith("- [["):
            m = re.match(r"-\s*\[\[([^\]]+)\]\]\s*(?:—|-|–)?\s*(.*)", s)
            if m:
                out.append({"slug": m.group(1).strip(), "one_liner": m.group(2).strip()[:160]})
        if len(out) >= limit:
            break
    return out


def collect(kb_dir: Optional[Path] = None) -> Dict[str, Any]:
    kb = Path(kb_dir or os.environ.get("KB_DIR") or Path.home() / "knowledge").expanduser()
    dream = kb / ".dream"
    last = _load_json(dream / "last-auto-run.json", {}) or {}
    pending = _load_json(dream / "pending.json", []) or []
    state = _load_json(dream / "state.json", {}) or {}

    status = str(last.get("status") or "")
    breaker_open = bool(last.get("circuit_open"))
    consecutive = int(last.get("consecutive_failures") or 0)
    last_age = _iso_age_minutes(last.get("timestamp"))

    # 健康灯：success/idle 绿；连续失败≥2 黄；熔断/长时间无成功 红
    if breaker_open:
        light, label = "red", "熔断"
    elif status in ("success", "partial_success") or status.startswith("idle_"):
        if last_age is not None and last_age > 60 * 36:  # 36h 没跑
            light, label = "yellow", "超 36h 未运行"
        else:
            light, label = "green", "健康"
    elif status in ("analyzer_failed", "organizer_failed", "validation_failed", "governance_failed", "model_unavailable", "error_no_runner"):
        light, label = ("yellow" if consecutive < 3 else "red"), f"最近失败({status})"
    else:
        light, label = "gray", "无记录"

    notes_total = sum(_count_md(kb, d) for d in ("projects", "lessons", "meta"))
    return {
        "generated_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "kb_dir": str(kb),
        "health": {"light": light, "label": label, "status": status, "last_run": last.get("timestamp"), "last_run_age_min": last_age,
                   "consecutive_failures": consecutive, "circuit_open": breaker_open},
        "last_run": {k: last.get(k) for k in ("status", "message", "analyzed_ok", "analyzed_fail", "validated_files", "sim_open", "log_file")},
        "last_productive": _last_productive(kb),
        "queue": {"pending": len(pending) if isinstance(pending, list) else None, "lock_held": _lock_held(kb)},
        "scheduler": {**_launchd_state(), "next_run_in_min": _next_run_minutes(), "trigger": "daily 03:30"},
        "kb": {"notes_total": notes_total, "projects": _project_distribution(kb), "index": _index_entry_lengths(kb),
               "sessions_tracked": len(state.get("sessions", {})) if isinstance(state, dict) else None},
        "sim": _sim_open(kb),
        "config": _distill_config(kb),
        "runs": _run_history(kb),
    }


# ---------------------------------------------------------------------------
# 出口 1：JSON
# ---------------------------------------------------------------------------


def emit_json(kb: Optional[Path]) -> int:
    print(json.dumps(collect(kb), ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# 出口 2：HTTP
# ---------------------------------------------------------------------------

HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<title>dream</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f5f5f3;--panel:#ffffff;--side:#ecebe8;--fg:#1d1d1b;--muted:#7a7a74;--line:#e2e1dd;
--accent:#2f6f5e;--green:#2e9e6a;--yellow:#c9961a;--red:#c8433a;--gray:#a3a39c}
*{box-sizing:border-box;-webkit-font-smoothing:antialiased}
html,body{height:100%;margin:0}
body{display:flex;background:var(--bg);color:var(--fg);font:13px/1.5 -apple-system,"PingFang SC","Helvetica Neue",sans-serif;user-select:none}
aside{width:190px;background:var(--side);border-right:1px solid var(--line);padding:14px 10px;display:flex;flex-direction:column;gap:2px}
.brand{display:flex;align-items:center;gap:8px;padding:6px 10px 14px;font-weight:600;font-size:14px}
.brand .dot{width:9px;height:9px;border-radius:50%;background:var(--gray)}
.dot.green{background:var(--green)}.dot.yellow{background:var(--yellow)}.dot.red{background:var(--red)}
.nav{padding:7px 10px;border-radius:7px;cursor:pointer;color:var(--fg);display:flex;gap:9px;align-items:center}
.nav:hover{background:rgba(0,0,0,.05)}
.nav.on{background:var(--panel);box-shadow:0 1px 2px rgba(0,0,0,.06)}
.nav svg{width:15px;height:15px;stroke:var(--muted);fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.nav.on svg{stroke:var(--fg)}
.side-foot{margin-top:auto;padding:8px 10px;font-size:11px;color:var(--muted);line-height:1.6;user-select:text}
main{flex:1;display:flex;flex-direction:column;min-width:0}
.top{height:44px;display:flex;align-items:center;padding:0 18px;border-bottom:1px solid var(--line);background:var(--bg);gap:4px}
.tab{padding:5px 12px;border-radius:6px;cursor:pointer;color:var(--muted);font-size:13px}
.tab:hover{color:var(--fg)}
.tab.on{background:var(--panel);color:var(--fg);box-shadow:0 1px 2px rgba(0,0,0,.06)}
.top .right{margin-left:auto;color:var(--muted);font-size:12px}
.content{flex:1;overflow:auto;padding:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:18px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:14px 16px}
.card .k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.05em;margin-bottom:6px}
.card .v{font-size:24px;font-weight:600;letter-spacing:-.02em}
.card .s{color:var(--muted);font-size:12px;margin-top:4px}
h2{font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.06em;margin:22px 0 9px 2px}
table{width:100%;border-collapse:separate;border-spacing:0;background:var(--panel);border:1px solid var(--line);border-radius:9px;overflow:hidden}
th,td{text-align:left;padding:9px 14px;border-bottom:1px solid var(--line);font-size:13px}
th{color:var(--muted);font-weight:500;font-size:11px;text-transform:uppercase;letter-spacing:.05em}
tr:last-child td{border-bottom:0}
.mono{font-family:ui-monospace,Menlo,monospace;font-size:12px;user-select:text}
.bar{height:6px;background:var(--line);border-radius:3px;overflow:hidden;min-width:80px;flex:1}
.bar>i{display:block;height:100%;background:var(--accent);border-radius:3px}
ul{margin:0;padding-left:18px}
.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:11px;background:var(--line);color:var(--muted)}
.pill.red{background:#fbe9e7;color:var(--red)}.pill.green{background:#e6f4ee;color:var(--green)}
.pill.yellow{background:#fbf3dc;color:var(--yellow)}
.row{display:flex;align-items:center;gap:10px}
.section{display:none}.section.on{display:block}
.empty{color:var(--muted);padding:14px}
.proj-row{cursor:pointer}.proj-row:hover td{background:rgba(0,0,0,.025)}
.note-list{margin-top:10px}
.note{padding:6px 2px;border-bottom:1px solid var(--line);font-size:12px;user-select:text}
.note:last-child{border-bottom:0}
.note b{font-weight:500}
.note span{color:var(--muted)}
kbd{font-family:inherit;background:var(--line);border-radius:4px;padding:0 5px;font-size:11px}
.field{display:grid;grid-template-columns:120px 1fr;gap:10px;align-items:center;margin-bottom:10px}
.field label{color:var(--muted);font-size:12px}
.field select,.field input{font:inherit;font-size:13px;padding:5px 9px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);width:100%;user-select:text}
.field select:focus,.field input:focus{outline:2px solid var(--accent);outline-offset:-1px}
.field input[type=number]{width:110px}
.btn{font:inherit;font-size:13px;padding:6px 14px;white-space:nowrap;flex-shrink:0;border-radius:7px;border:1px solid var(--line);background:var(--panel);cursor:pointer;color:var(--fg)}
.btn:hover{background:var(--bg)}
.btn.primary{background:var(--accent);color:#fff;border-color:var(--accent)}
.btn.primary:hover{filter:brightness(1.08)}
.btn:disabled{opacity:.5;cursor:default}
.toast{position:fixed;bottom:22px;right:22px;background:var(--fg);color:var(--bg);padding:9px 16px;border-radius:8px;font-size:12px;opacity:0;transition:opacity .2s;pointer-events:none}
.toast.on{opacity:1}
.hint{font-size:11px;color:var(--muted);margin-top:3px;grid-column:2}
</style></head><body>
<aside>
  <div class="brand"><span class="dot" id="light"></span>dream</div>
  <div class="nav on" data-s="overview"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>总览</div>
  <div class="nav" data-s="runs"><svg viewBox="0 0 24 24"><path d="M3 12h4l3-8 4 16 3-8h4"/></svg>运行历史</div>
  <div class="nav" data-s="kb"><svg viewBox="0 0 24 24"><path d="M4 4h7v16H4zM13 4h7v7h-7zM13 13h7v7h-7z"/></svg>知识库</div>
  <div class="nav" data-s="sim"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>SIM 提案 <span id="simBadge" class="pill" style="margin-left:auto"></span></div>
  <div class="nav" data-s="config"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>蒸馏配置</div>
  <div class="side-foot" id="foot"></div>
</aside>
<main>
  <div class="top"><div class="tab on">状态</div><div class="right" id="sub"></div></div>
  <div class="content">

    <div class="section on" id="s-overview">
      <div class="grid" id="cards"></div>
      <h2>最近一次运行</h2>
      <div class="card" id="lastRun"></div>
      <h2>项目分布</h2>
      <table><thead><tr><th>项目</th><th style="width:42%">笔记</th></tr></thead><tbody id="projects"></tbody></table>
    </div>

    <div class="section" id="s-runs">
      <h2 style="margin-top:0">运行历史（最近 10 轮，来自 history/index.json）</h2>
      <table><thead><tr><th>run_id</th><th>状态</th><th>+增</th><th>~改</th><th>−删</th><th>违规</th><th>打捞</th></tr></thead><tbody id="runs"></tbody></table>
      <div class="empty" style="margin-top:10px">每轮蒸馏前建快照，违规/失败自动回滚；"已回滚"=该轮改动已撤销。</div>
    </div>

    <div class="section" id="s-kb">
      <div class="grid" id="kbCards"></div>
      <h2>按项目</h2>
      <table><thead><tr><th>项目</th><th>笔记</th><th style="width:30%"></th></tr></thead><tbody id="kbProjects"></tbody></table>
      <div class="note-list" id="notes"></div>
    </div>

    <div class="section" id="s-sim">
      <div class="card" id="simCard"></div>
      <div class="empty" style="margin-top:10px">提案账本：<kbd>meta/sim-proposals.md</kbd>。status 为 accepted/proposed 且 actual_outcome 为空或"待…回填"的，算待闭环。always_on 第 3z 段每轮提醒，brain_brief 也返回同口径计数。</div>
    </div>

    <div class="section" id="s-config">
      <div class="card" style="max-width:640px">
        <div class="field"><label>DREAM_RUNNER</label><select id="f_DREAM_RUNNER">
          <option value="auto">auto（claude &gt; codex &gt; kimi）</option><option value="claude">claude</option><option value="codex">codex</option><option value="kimi">kimi</option></select>
          <div class="hint">两角色未单独设置时的默认</div></div>
        <h2 style="margin:16px 0 8px">Analyzer</h2>
        <div class="field"><label>runner</label><select id="f_ANALYZER_RUNNER">
          <option value="">（同默认）</option><option value="claude">claude</option><option value="codex">codex</option><option value="kimi">kimi</option></select>
          <div class="hint">必须有文件工具，不能 http</div></div>
        <div class="field"><label>model</label><div style="display:flex;gap:8px"><input id="f_ANALYZER_MODEL" list="modelList" placeholder="留空=CLI 默认"><button class="btn" data-pick="f_ANALYZER_MODEL">拉取</button></div>
          <div class="hint">claude 用 CLI 模型 id；kimi 用 config.toml 别名；留空=默认</div></div>
        <h2 style="margin:16px 0 8px">Organizer</h2>
        <div class="field"><label>runner</label><select id="f_ORGANIZER_RUNNER">
          <option value="">（同默认）</option><option value="claude">claude</option><option value="codex">codex</option><option value="kimi">kimi</option><option value="http">http（magpie）</option></select>
          <div class="hint">http 直接打 OpenAI 兼容端点，不经过 agent</div></div>
        <div class="field"><label>model</label><div style="display:flex;gap:8px"><input id="f_ORGANIZER_MODEL" list="modelList" placeholder="http 必填"><button class="btn" data-pick="f_ORGANIZER_MODEL">拉取</button></div>
          <div class="hint">http 用 magpie raw id（如 auto/glm-5.3）</div></div>
        <datalist id="modelList"></datalist>
        <h2 style="margin:16px 0 8px">预算与节奏</h2>
        <div class="field"><label>并发路数</label><input id="f_ANALYZER_CONCURRENCY" type="number" min="1" max="8"></div>
        <div class="field"><label>analyzer 预算</label><input id="f_ANALYZER_MAX_BUDGET_USD" type="number" min="0" step="0.5"> <span class="hint" style="grid-column:auto">USD / 阶段</span></div>
        <div class="field"><label>organizer 预算</label><input id="f_ORGANIZER_MAX_BUDGET_USD" type="number" min="0" step="0.5"></div>
        <div class="field"><label>唤醒间隔</label><input id="f_MIN_HOURS" type="number" min="1" max="168"> <span class="hint" style="grid-column:auto">小时</span></div>
        <div class="field"><label>冷静期</label><input id="f_MIN_IDLE_MINUTES" type="number" min="0" max="240"> <span class="hint" style="grid-column:auto">分钟，会话静默多久才算结束</span></div>
        <div style="display:flex;gap:10px;align-items:center;margin-top:18px">
          <button class="btn primary" id="saveCfg">保存</button>
          <button class="btn" id="resetCfg">撤销修改</button>
          <span class="hint" id="cfgStatus" style="margin:0"></span>
        </div>
        <div class="hint" style="margin-top:12px">写回 <kbd>~/knowledge/.dream/always-on.env</kbd>，自动备份最近 5 份。下班 launchd 自动用新值；要立即生效 <kbd>dream_always_on.sh --force</kbd>。</div>
      </div>
    </div>
</div>

  </div>
</main>
<script>
const D = __DATA__;
const $ = id => document.getElementById(id);
$('light').className = 'dot ' + D.health.light;
$('sub').textContent = '生成于 ' + D.generated_at.replace('T',' ').slice(5,16) + ' · 下次 03:30 还有 ' + D.scheduler.next_run_in_min + ' 分钟';
$('foot').innerHTML = '<span class="mono">' + D.kb_dir.replace(/^\\/Users\\/[^/]+/, '~') + '</span><br>launchd ' + (D.scheduler.loaded?'已加载':'<b style="color:var(--red)">未加载</b>') + (D.scheduler.last_exit!=null?' · exit '+D.scheduler.last_exit:'');

document.querySelectorAll('.nav').forEach(n => n.onclick = () => {
  document.querySelectorAll('.nav').forEach(x=>x.classList.remove('on'));
  document.querySelectorAll('.section').forEach(x=>x.classList.remove('on'));
  n.classList.add('on'); $('s-'+n.dataset.s).classList.add('on');
});

const H=D.health, L=D.last_run, Q=D.queue, S=D.scheduler, K=D.kb, I=K.index;
const ago = H.last_run_age_min!=null ? (H.last_run_age_min>=60 ? Math.round(H.last_run_age_min/60*10)/10+'h 前' : Math.round(H.last_run_age_min)+'m 前') : '—';
$('cards').innerHTML = [
  ['健康', H.label, ago],
  ['待处理', Q.pending==null?'—':Q.pending+' 份', Q.lock_held?'有进程在跑':'空闲'],
  ['本轮产出', (L.analyzed_ok||0)+' 份', (L.analyzed_ok||0) ? ((L.validated_files||0)+' 文件过闸'+(L.analyzed_fail?' · <span style="color:var(--red)">'+L.analyzed_fail+' 失败</span>':'')) : (D.last_productive ? '上次产出 '+String(D.last_productive.created_at||'').slice(5,16)+' · +'+D.last_productive.added+' ~'+D.last_productive.modified : '暂无')],
  ['笔记总数', K.notes_total, K.projects.length+' 个项目'],
].map(c=>`<div class="card"><div class="k">${c[0]}</div><div class="v">${c[1]}</div><div class="s">${c[2]}</div></div>`).join('');
$('lastRun').innerHTML = `<div class="row" style="justify-content:space-between"><div><b>${L.status||'—'}</b> <span style="color:var(--muted)">${L.message||''}</span></div><span class="mono" style="color:var(--muted)">${(H.last_run||'').replace('T',' ').slice(0,16)}</span></div>` + (L.log_file?`<div class="mono" style="color:var(--muted);margin-top:6px;font-size:11px">${L.log_file.replace(/^\\/Users\\/[^/]+/, '~')}</div>`:'');
const maxN = Math.max(1,...K.projects.map(p=>p.notes));
$('projects').innerHTML = K.projects.map(p=>`<tr><td>${p.project}</td><td><div class="row"><div class="bar"><i style="width:${p.notes/maxN*100}%"></i></div><span class="mono">${p.notes}</span></div></td></tr>`).join('');

$('runs').innerHTML = D.runs.map(r=>`<tr><td class="mono">${r.run_id||''}</td><td>${r.undone?'<span class="pill red">已回滚</span>':'<span class="pill green">生效</span>'}</td><td>${r.added}</td><td>${r.modified}</td><td>${r.deleted}</td><td>${r.violations?'<span style="color:var(--red)">'+r.violations+'</span>':0}</td><td>${r.salvaged||0}</td></tr>`).join('') || '<tr><td colspan="7" class="empty">暂无</td></tr>';

$('kbCards').innerHTML = [
  ['笔记', K.notes_total, 'projects + lessons + meta'],
  ['_index 条目', I.exists?I.entries:'—', I.exists?I.bytes.toLocaleString()+' 字节 · 最长 '+I.longest_bytes+'B':'无'],
  ['索引纪律', I.exists?(I.over_200_bytes?'<span style="color:var(--red)">'+I.over_200_bytes+' 超限</span>':'<span style="color:var(--green)">全合规</span>'):'—', '≤200 字节/条'],
  ['追踪会话', K.sessions_tracked==null?'—':K.sessions_tracked, 'state.json 游标'],
].map(c=>`<div class="card"><div class="k">${c[0]}</div><div class="v">${c[1]}</div><div class="s">${c[2]}</div></div>`).join('');
$('kbProjects').innerHTML = K.projects.map((p,i)=>`<tr class="proj-row" data-p="${p.project}"><td>${p.project}</td><td class="mono">${p.notes}</td><td><div class="bar"><i style="width:${p.notes/maxN*100}%"></i></div></td></tr>`).join('');
document.querySelectorAll('.proj-row').forEach(r => r.onclick = () => showNotes(r.dataset.p));

function showNotes(p){
  document.querySelectorAll('.proj-row').forEach(x=>x.style.background='');
  event.currentTarget.style.background='rgba(47,111,94,.08)';
  fetch('/api/notes?project='+encodeURIComponent(p)).then(r=>r.json()).then(n=>{
    $('notes').innerHTML = n.map(x=>`<div class="note"><b>${x.slug}</b> <span>— ${x.one_liner}</span></div>`).join('') || '<div class="empty">无</div>';
  });
}

const C0 = D.config || {};
const setV = (id, v) => { const el = $(id); if (el) el.value = (v==null) ? '' : String(v); };
setV('f_DREAM_RUNNER', C0.default_runner || 'auto');
setV('f_ANALYZER_RUNNER', (C0.analyzer||{}).explicit || '');
setV('f_ANALYZER_MODEL', (C0.analyzer||{}).model);
setV('f_ORGANIZER_RUNNER', (C0.organizer||{}).explicit || '');
setV('f_ORGANIZER_MODEL', (C0.organizer||{}).model);
setV('f_ANALYZER_CONCURRENCY', C0.concurrency); setV('f_ANALYZER_MAX_BUDGET_USD', (C0.budget_usd||{}).analyzer);
setV('f_ORGANIZER_MAX_BUDGET_USD', (C0.budget_usd||{}).organizer); setV('f_MIN_HOURS', C0.min_hours); setV('f_MIN_IDLE_MINUTES', C0.min_idle);

let modelCache = null;
document.querySelectorAll('[data-pick]').forEach(b => b.onclick = async () => {
  if (!modelCache) { $('cfgStatus').textContent = '拉取模型列表…'; modelCache = await (await fetch('/api/models')).json(); $('modelList').innerHTML = modelCache.map(m=>`<option value="${m}">`).join(''); }
  const inp = $(b.dataset.pick); const cur = inp.value; inp.focus();
  if (!cur && modelCache.length) { inp.value = modelCache[0]; }
  $('cfgStatus').textContent = modelCache.length ? modelCache.length+' 个模型，输入框可下拉/手输' : 'magpie 不可达，手输模型 id';
});
$('saveCfg').onclick = async () => {
  const g = id => { const v = $(id).value.trim(); return v; };
  const patch = {};
  const dr = g('f_DREAM_RUNNER'); if (dr) patch.DREAM_RUNNER = dr;
  const ar = g('f_ANALYZER_RUNNER'); if (ar) patch.ANALYZER_RUNNER = ar;
  const orr = g('f_ORGANIZER_RUNNER'); if (orr) patch.ORGANIZER_RUNNER = orr;
  const am = g('f_ANALYZER_MODEL'); if (am) patch.ANALYZER_MODEL = am;
  const om = g('f_ORGANIZER_MODEL'); if (om) patch.ORGANIZER_MODEL = om;
  for (const [id,k] of [['f_ANALYZER_CONCURRENCY','ANALYZER_CONCURRENCY'],['f_ANALYZER_MAX_BUDGET_USD','ANALYZER_MAX_BUDGET_USD'],['f_ORGANIZER_MAX_BUDGET_USD','ORGANIZER_MAX_BUDGET_USD'],['f_MIN_HOURS','MIN_HOURS'],['f_MIN_IDLE_MINUTES','MIN_IDLE_MINUTES']]) { const v = g(id); if (v) patch[k] = v; }
  $('saveCfg').disabled = true; $('cfgStatus').textContent = '保存中…';
  const r = await (await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(patch)})).json();
  $('saveCfg').disabled = false;
  $('cfgStatus').textContent = r.error ? '失败：'+r.error : `已保存 ${r.changed.length} 项${r.skipped.length?`，跳过 ${r.skipped.join(',')}`:''}`;
  toast(r.error ? '保存失败' : '配置已写入 always-on.env');
};
$('resetCfg').onclick = () => location.reload();

function toast(msg){ const t=document.createElement('div'); t.className='toast on'; t.textContent=msg; document.body.appendChild(t); setTimeout(()=>{t.classList.remove('on'); setTimeout(()=>t.remove(),300)},1800); }

$('simBadge').textContent = D.sim.open_count||0; $('simBadge').className = 'pill '+(D.sim.open_count?'yellow':'green');
$('simBadge').style.marginLeft='auto';
$('simCard').innerHTML = D.sim.exists ? (D.sim.open_count ? `<div><b style="font-size:20px">${D.sim.open_count}</b> <span style="color:var(--muted)">条提案未回填 actual_outcome</span></div><ul style="margin-top:10px">${D.sim.titles.map(t=>`<li style="padding:3px 0">${t}</li>`).join('')}</ul>` : '<span class="pill green">全部已闭环</span>') : '<span style="color:var(--muted)">meta/sim-proposals.md 不存在</span>';
</script></body></html>"""


def _serve(kb: Optional[Path], port: int, open_browser: bool) -> int:
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:  # 安静
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                data = json.dumps(collect(kb), ensure_ascii=False)
                html = HTML.replace("__DATA__", data)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/status.json":
                self._send(200, json.dumps(collect(kb), ensure_ascii=False, indent=2).encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/models":
                cfg = _distill_config(kb)
                base_url = cfg.get("http_url") or "http://127.0.0.1:3425/v1/chat/completions"
                self._send(200, json.dumps(magpie_models(base_url), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/notes":
                from urllib.parse import parse_qs, urlparse

                q = parse_qs(urlparse(self.path).query)
                proj = (q.get("project") or [""])[0]
                self._send(200, json.dumps(notes_of(kb, proj), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/api/config":
                self._send(404, b"not found", "text/plain")
                return
            n = int(self.headers.get("Content-Length", "0"))
            try:
                patch = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                self._send(400, b'{"error":"bad json"}', "application/json")
                return
            if not isinstance(patch, dict):
                self._send(400, b'{"error":"expected object"}', "application/json")
                return
            res = write_config(kb, patch)
            res["config"] = _distill_config(kb)
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    srv = HTTPServer(("127.0.0.1", port), H)
    url = f"http://127.0.0.1:{port}/"
    print(f"agent-dream dashboard → {url}   (Ctrl-C 停)", flush=True)
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="agent-dream 状态层（只读）")
    ap.add_argument("--kb-dir", default=os.environ.get("KB_DIR") or str(Path.home() / "knowledge"))
    ap.add_argument("--json", action="store_true", help="输出状态快照 JSON")
    ap.add_argument("--serve", nargs="?", const=8765, type=int, default=None, metavar="PORT", help="本地 HTTP 服务（默认 8765）")
    ap.add_argument("--no-browser", action="store_true", help="--serve 时不自动开浏览器")
    a = ap.parse_args(argv)
    if a.serve is not None:
        return _serve(Path(a.kb_dir), a.serve, not a.no_browser)
    return emit_json(Path(a.kb_dir))


if __name__ == "__main__":
    sys.exit(main())
