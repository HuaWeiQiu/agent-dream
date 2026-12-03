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
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        from dream_sim import open_sim_proposals  # 与 always_on / brain_brief 同一实现

        open_p = open_sim_proposals(root)
        return {
            "exists": True,
            "open_count": len(open_p),
            "titles": [f"{p['id']}: {p['title']}"[:80] for p in open_p[:5]],
        }
    except Exception as e:  # 解析失败不该拖垮 dashboard
        return {"exists": True, "open_count": None, "titles": [], "error": str(e)[:80]}


def _run_history(kb: Path, limit: int = 10) -> List[Dict[str, Any]]:
    idx = _load_json(kb / ".dream" / "history" / "index.json", {})
    runs = idx.get("runs", []) if isinstance(idx, dict) else []
    ledger_by_id: Dict[str, Dict[str, Any]] = {}
    ledger_list: List[Dict[str, Any]] = []
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        from dream_ledger import read_runs  # 结构化运行账本

        ledger_list = read_runs(kb, limit=max(limit * 2, 20))
        for lr in ledger_list:
            rid = lr.get("run_id")
            if isinstance(rid, str) and rid and rid not in ledger_by_id:
                ledger_by_id[rid] = lr
    except Exception:
        pass

    out: List[Dict[str, Any]] = []
    seen_ids = {str(r.get("run_id")) for r in runs if isinstance(r, dict) and isinstance(r.get("run_id"), str) and r.get("run_id")}
    for r in runs[-limit:][::-1]:
        rid = r.get("run_id")
        led = ledger_by_id.get(rid) if isinstance(rid, str) else None
        entry: Dict[str, Any] = {
            "run_id": rid,
            "created_at": r.get("created_at"),
            "undone": r.get("undone"),
            "added": len(r.get("added") or []),
            "modified": len(r.get("modified") or []),
            "deleted": len(r.get("deleted") or []),
            "violations": len(r.get("violations") or []),
            "salvaged": r.get("salvaged_count"),
            "files": {
                "added": [str(x) for x in (r.get("added") or [])][:30],
                "modified": [str(x) for x in (r.get("modified") or [])][:30],
                "deleted": [str(x) for x in (r.get("deleted") or [])][:30],
                "violations": [str(x) for x in (r.get("violations") or [])][:10],
            },
        }
        if led:
            for k in ("status", "duration_sec", "stage_sec", "usage", "rolled_back", "analyzer", "organizer"):
                if k in led:
                    entry[k] = led[k]
        out.append(entry)

    # 补入未建快照即失败的账本记录（如 model_unavailable）
    for lr in ledger_list:
        rid = lr.get("run_id")
        if isinstance(rid, str) and rid:
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
        row: Dict[str, Any] = {
            "run_id": rid,
            "created_at": lr.get("timestamp"),
            "undone": bool(lr.get("rolled_back")),
            "status": lr.get("status"),
            "duration_sec": lr.get("duration_sec"),
            "stage_sec": lr.get("stage_sec"),
            "usage": lr.get("usage"),
            "rolled_back": bool(lr.get("rolled_back")),
            "added": 0,
            "modified": 0,
            "deleted": 0,
            "violations": 0,
            "salvaged": 0,
            "files": {"added": [], "modified": [], "deleted": [], "violations": []},
        }
        for k in ("analyzer", "organizer"):
            if k in lr:
                row[k] = lr[k]
        out.append(row)
    out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return out[:limit]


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


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _lock_held(kb: Path) -> bool:
    for name in (".run.lock", ".lock", "lock"):
        ldir = kb / ".dream" / name
        if not ldir.is_dir():
            continue
        pid_file = ldir / "pid"
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                return True
            if _pid_alive(pid):
                return True
            continue
        return True
    return False


def _last_productive(kb: Path) -> Optional[Dict[str, Any]]:
    """最近一次有产出的运行。当前 last_run 是 idle 时，前端用它展示"上一轮真正干了什么"。"""
    cur = _load_json(kb / ".dream" / "last-auto-run.json", {}) or {}
    if (cur.get("analyzed_ok") or 0) > 0:
        return None  # 当前轮本身就有产出，前端直接用 last_run
    runs = _run_history(kb, limit=20)
    # 优先使用 dream_ledger 持久保留的 last_success（不会被 03:30 的 idle_interval 覆盖）
    ls = cur.get("last_success")
    if isinstance(ls, dict) and ls.get("timestamp"):
        out: Dict[str, Any] = {
            "run_id": ls.get("run_id"),
            "created_at": ls.get("timestamp"),
            "status": ls.get("status"),
            "message": ls.get("message"),
            "analyzed_ok": ls.get("analyzed_ok"),
            "validated_files": ls.get("validated_files"),
            "duration_sec": ls.get("duration_sec"),
            "usage": ls.get("usage"),
            "source": "last_success",
        }
        rid = ls.get("run_id")
        if rid:
            for r in runs:
                if r.get("run_id") == rid and not r.get("undone"):
                    out["added"] = r.get("added")
                    out["modified"] = r.get("modified")
                    break
        return out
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
        for line in env.read_text(encoding="utf-8", errors="replace").split("\n"):
            line = line.rstrip("\r")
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
        "http_url": g("DREAM_HTTP_URL") if (ar == "http" or orr == "http") else None,
        "raw_http_url": g("DREAM_HTTP_URL") or "",
        "concurrency": g("ANALYZER_CONCURRENCY") or "1",
        "budget_usd": {"analyzer": g("ANALYZER_MAX_BUDGET_USD") or "0", "organizer": g("ORGANIZER_MAX_BUDGET_USD") or "0"},
        "min_hours": g("MIN_HOURS") or "20",
        "min_idle": g("MIN_IDLE_MINUTES") or "30",
    }


# 允许从面板改的键：只开 runner/model/并发/预算/间隔，不开路径类（KB_DIR 等）
CONFIG_EDITABLE = {
    "DREAM_RUNNER", "ANALYZER_RUNNER", "ORGANIZER_RUNNER",
    "ANALYZER_MODEL", "ORGANIZER_MODEL",
    "DREAM_HTTP_URL", "DREAM_HTTP_KEY", "DREAM_HTTP_MAX_TURNS",
    "ANALYZER_CONCURRENCY", "ANALYZER_MAX_BUDGET_USD", "ORGANIZER_MAX_BUDGET_USD",
    "MIN_HOURS", "MIN_IDLE_MINUTES", "MAX_SESSIONS", "MAX_EST_TOKENS",
}
_VALID_RUNNER = {"auto", "claude", "codex", "kimi", "http"}
_INT_KEYS = {
    "ANALYZER_CONCURRENCY", "MIN_HOURS", "MIN_IDLE_MINUTES",
    "MAX_SESSIONS", "MAX_EST_TOKENS", "DREAM_HTTP_MAX_TURNS",
}
_FLOAT_KEYS = {"ANALYZER_MAX_BUDGET_USD", "ORGANIZER_MAX_BUDGET_USD"}
_FORBIDDEN_ENV_CHARS = set('"$`\\}<>\n\r\t\x00\u0085\u2028\u2029')


def _is_safe_env_value(val: str) -> bool:
    # 拒绝首尾空白、shell 元字符、HTML 标签符、控制字符（含 C0/C1/DEL）以及非 ASCII 空白/Unicode 行分隔符；
    # 允许模型 id 中合法的内部普通空格（如 "provider/GLM 5.3"），由双引号赋值包裹安全承载。
    if val != val.strip():
        return False
    for c in val:
        cp = ord(c)
        if c in _FORBIDDEN_ENV_CHARS or cp < 32 or (0x7F <= cp <= 0x9F):
            return False
        if c.isspace() and c != " ":
            return False
    return True


def write_config(kb: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    """把 patch 写回 always-on.env 的 := 默认值。只改 CONFIG_EDITABLE 白名单内的键。

    - 行格式固定：`: "${KEY:=value}"`；不存在则追加到文件末尾
    - 严防 shell 注入与存储型 XSS：拒绝非字符串、首尾空白、引号/$ /反引号/反斜杠/右花括号/<>/控制字符与 Unicode 行分隔符
    - 写前备份到 .dream/always-on.env.bak-<ts>（最多留 5 份；无改动时不写盘）
    - 返回 {"changed": [...], "skipped": [...], "backup": path|None}
    """
    env = kb / ".dream" / "always-on.env"
    if not env.is_file():
        return {"changed": [], "skipped": list(patch), "error": "env file missing"}
    raw_text = env.read_text(encoding="utf-8")
    lines = [ln.rstrip("\r") for ln in raw_text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    changed: List[str] = []
    skipped: List[str] = []
    for key, val in patch.items():
        if key not in CONFIG_EDITABLE or not isinstance(val, str):
            skipped.append(key)
            continue
        if key.endswith("_RUNNER") and val not in _VALID_RUNNER:
            skipped.append(key)
            continue
        if not _is_safe_env_value(val):
            skipped.append(key)
            continue
        if key in _INT_KEYS and not re.fullmatch(r"[0-9]+", val):
            skipped.append(key)
            continue
        if key in _FLOAT_KEYS and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", val):
            skipped.append(key)
            continue
        if key == "DREAM_HTTP_URL" and val and not re.fullmatch(r"https?://[^\s]+", val):
            skipped.append(key)
            continue
        if key == "DREAM_HTTP_KEY" and any(c.isspace() for c in val):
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
    if not changed:
        return {"changed": [], "skipped": skipped, "backup": None}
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
    tmp = env.with_name(f".always-on.env.tmp.{os.getpid()}")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, env)
    return {"changed": changed, "skipped": skipped, "backup": str(bak)}


def gateway_models(url: str, timeout: float = 3.0) -> List[str]:
    """从 OpenAI 兼容网关 /v1/models 拉模型 id 列表；端点不可达返回空。"""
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
            # 形态："项目: my-app(描述)" / "跨项目经验(lessons/)" / "meta(SIM 提案账本)"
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


def _resolve_kb_dir() -> Path:
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    from dream_config import resolve_kb_dir  # KB 路径回退顺序唯一来源

    return resolve_kb_dir()


def collect(kb_dir: Optional[Path] = None) -> Dict[str, Any]:
    kb = Path(kb_dir).expanduser() if kb_dir else _resolve_kb_dir()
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
        "last_run": {k: last.get(k) for k in ("status", "message", "analyzed_ok", "analyzed_fail", "validated_files", "sim_open", "log_file", "duration_sec", "usage")},
        "last_success": last.get("last_success") if isinstance(last.get("last_success"), dict) else None,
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
:root{
--bg:#1b1b1d;--panel:#242427;--panel-2:#2c2c30;--panel-3:#333338;
--fg:#f2f2f4;--fg-2:#c8c8cc;--muted:#8a8a92;--line:#2e2e33;--line-2:#404046;
--accent:#5bb8a0;--accent-2:#3d8f7a;
--green:#4cc38a;--green-soft:rgba(76,195,138,.14);
--yellow:#e0a72e;--yellow-soft:rgba(224,167,46,.14);
--red:#e5635a;--red-soft:rgba(229,99,90,.14);
--gray:#6e6e76;--gray-soft:rgba(110,110,118,.18);
--blue:#7c9cf5;--purple:#a78bfa;
}
*{box-sizing:border-box;-webkit-font-smoothing:antialiased}
html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--fg);font:13px/1.5 -apple-system,"PingFang SC","Helvetica Neue",sans-serif;user-select:none;display:flex;flex-direction:column}
::selection{background:var(--accent-2);color:#fff}
.mono,kbd{font-family:ui-monospace,Menlo,monospace;font-size:12px;user-select:text}
kbd{background:var(--panel-3);border-radius:5px;padding:1px 6px}

/* 顶部:标题 + 主导航 + 右侧工具 */
header{height:52px;display:flex;align-items:center;padding:0 18px;gap:14px;border-bottom:1px solid var(--line);background:var(--bg);position:sticky;top:0;z-index:5}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px;letter-spacing:-.01em}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--gray);box-shadow:0 0 0 3px var(--gray-soft)}
.dot.green{background:var(--green);box-shadow:0 0 0 3px var(--green-soft)}
.dot.yellow{background:var(--yellow);box-shadow:0 0 0 3px var(--yellow-soft)}
.dot.red{background:var(--red);box-shadow:0 0 0 3px var(--red-soft)}
nav{display:flex;gap:4px;margin-left:10px}
.nav{padding:6px 13px;border-radius:8px;cursor:pointer;color:var(--muted);font-size:13px;font-weight:500;display:flex;align-items:center;gap:7px}
.nav:hover{color:var(--fg-2);background:var(--panel)}
.nav.on{color:var(--fg);background:var(--panel-3)}
.nav svg{width:14px;height:14px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.nav .badge{font-size:10px;font-weight:700;padding:1px 7px;border-radius:10px;background:var(--yellow-soft);color:var(--yellow)}
.nav .badge.zero{background:var(--green-soft);color:var(--green)}
.tools{margin-left:auto;display:flex;gap:6px;align-items:center;color:var(--muted);font-size:12px}
.tools .ic{width:28px;height:28px;border-radius:7px;display:flex;align-items:center;justify-content:center;cursor:pointer}
.tools .ic:hover{background:var(--panel-2);color:var(--fg)}
.tools .ic svg{width:15px;height:15px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}

main{flex:1;overflow:auto;padding:18px 18px 40px}
h2{font-size:12px;font-weight:600;color:var(--muted);margin:22px 0 10px 2px;display:flex;align-items:center;gap:8px}
h2 .r{margin-left:auto;font-weight:400;font-size:11px}
.section{display:none}.section.on{display:block}

/* 卡片容器 */
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:inset 0 1px 0 rgba(255,255,255,.025)}
.card .hd{display:flex;align-items:center;gap:10px;padding:13px 16px 0}
.card .hd .t{font-weight:600;font-size:13px}
.card .hd .sub{color:var(--muted);font-size:11px}
.card .hd .r{margin-left:auto;display:flex;gap:8px;align-items:center;color:var(--muted);font-size:11px}
.card .bd{padding:12px 16px 14px}
.card .ft{border-top:1px solid var(--line);padding:9px 16px;display:flex;gap:16px;color:var(--muted);font-size:11px}
.card .ft b{color:var(--fg-2);font-weight:600}

/* 大数字 */
.big{font-size:34px;font-weight:800;letter-spacing:-.035em;line-height:1;font-variant-numeric:tabular-nums}
.big small{font-size:13px;font-weight:500;color:var(--muted);margin-left:4px;letter-spacing:0}
.lbl{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.07em;font-weight:600}

/* 进度条 */
.bar{height:5px;background:var(--panel-3);border-radius:3px;overflow:hidden}
.bar>i{display:block;height:100%;background:var(--accent);border-radius:3px}
.bar>i.green{background:var(--green)}.bar>i.yellow{background:var(--yellow)}.bar>i.red{background:var(--red)}.bar>i.blue{background:var(--blue)}.bar>i.purple{background:var(--purple)}

/* 状态 pill */
.pill{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:20px;font-size:11px;font-weight:600;background:var(--gray-soft);color:var(--muted)}
.pill.green{background:var(--green-soft);color:var(--green)}.pill.red{background:var(--red-soft);color:var(--red)}.pill.yellow{background:var(--yellow-soft);color:var(--yellow)}.pill.blue{background:rgba(124,156,245,.14);color:var(--blue)}

/* KPI 网格 */
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.kpi{padding:14px 16px 13px}
.kpi .lbl{display:flex;align-items:center;gap:7px;margin-bottom:9px}
.kpi .big{margin-bottom:7px;font-size:36px}
.kpi .s{color:var(--muted);font-size:12px}
.kpi.dim .big{color:var(--muted)}

/* 运行卡 */
.run .bd{display:grid;grid-template-columns:1fr auto;gap:16px;align-items:center}
.run .st{font-weight:600;font-size:14px;display:flex;align-items:center;gap:8px;margin-bottom:4px}
.run .msg{color:var(--muted);font-size:12px}
.run .m{display:flex;gap:22px}
.run .m .n{font-size:26px;font-weight:800;letter-spacing:-.02em;font-variant-numeric:tabular-nums;line-height:1}
.run .m .l{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.07em;margin-top:4px;font-weight:600}

/* 项目网格:每项一张卡 */
.grid3{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px;align-items:start}
.proj{padding:14px 16px;cursor:pointer;transition:border-color .12s,transform .12s}
.proj:hover{border-color:var(--line-2);transform:translateY(-1px);background:var(--panel-2)}
.proj.on{border-color:var(--accent-2)}
.proj .chev{margin-left:auto;color:var(--muted);font-size:11px;transition:transform .15s;flex-shrink:0}
.proj.open .chev{transform:rotate(90deg)}
.proj .body{display:none;margin-top:12px;padding-top:10px;border-top:1px solid var(--line);max-height:240px;overflow:auto}
.proj.open .body{display:block}
.kpi{transition:background .12s,transform .12s}
.kpi:hover{background:var(--panel-2);transform:translateY(-1px)}
.seg{display:inline-flex;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:2px;gap:2px}
.seg span{padding:4px 11px;border-radius:6px;font-size:12px;color:var(--muted);cursor:pointer;font-weight:500}
.seg span.on{background:var(--panel-3);color:var(--fg)}
.seg span:hover:not(.on){color:var(--fg-2)}
.runrow{cursor:pointer}
.runrow .chev{display:inline-block;color:var(--muted);font-size:10px;transition:transform .15s;margin-right:6px}
.runrow.open .chev{transform:rotate(90deg)}
.rundetail td{background:var(--bg);padding:10px 15px 12px 38px;font-size:12px;color:var(--muted)}
.rundetail .f,.proj .body .f{display:inline-block;margin:2px 8px 2px 0;font-family:ui-monospace,Menlo,monospace;font-size:11px;color:var(--fg-2);line-height:1.6}
.proj .body .f{display:block;margin:1px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rundetail .f.add{color:var(--green)}.rundetail .f.del{color:var(--red)}.rundetail .f.mod{color:var(--yellow)}
.proj .name{display:flex;align-items:center;gap:9px;font-weight:600;font-size:13px;margin-bottom:11px;min-width:0}
.proj .name .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.proj .name .r{flex-shrink:0}
.proj .name .ic{width:26px;height:26px;border-radius:7px;background:var(--panel-3);display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:800;color:var(--accent);letter-spacing:-.02em}
.proj .name .r{margin-left:auto;color:var(--muted);font-weight:400;font-size:11px}
.proj .big{font-size:30px}
.proj .bar{margin-top:10px}

/* 表格 */
table{width:100%;border-collapse:separate;border-spacing:0;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:10px 15px;border-bottom:1px solid var(--line);font-size:13px}
th{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.07em}
tr:last-child td{border-bottom:0}
tr:hover td{background:var(--panel-2)}
.num{font-variant-numeric:tabular-nums;text-align:right}

/* 列表行(单元卡) */
.rowlist{display:flex;flex-direction:column;gap:8px}
.rowitem{display:grid;grid-template-columns:auto 1fr auto;gap:14px;align-items:center;padding:11px 15px;transition:border-color .12s}
.rowitem:hover{border-color:var(--line-2)}
.rowitem .ic{width:32px;height:32px;border-radius:8px;background:var(--panel-3);display:flex;align-items:center;justify-content:center;font-weight:800;font-size:12px;color:var(--accent)}
.rowitem .t{font-weight:600;font-size:13px;display:flex;align-items:center;gap:8px}
.rowitem .s{color:var(--muted);font-size:11px;margin-top:2px}
.rowitem .r{display:flex;gap:14px;align-items:center;color:var(--muted);font-size:12px}

.empty{color:var(--muted);padding:18px;text-align:center;font-size:12px}
.note-list{margin-top:12px}
.note{padding:8px 4px;border-bottom:1px solid var(--line);font-size:12px;user-select:text;display:flex;gap:8px}
.note:last-child{border-bottom:0}
.note b{font-weight:600;color:var(--fg-2)}
.note span{color:var(--muted);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

/* 表单 */
.field{display:grid;grid-template-columns:130px 1fr;gap:10px;align-items:center;margin-bottom:11px}
.field label{color:var(--muted);font-size:12px}
.field select,.field input{font:inherit;font-size:13px;padding:7px 11px;border:1px solid var(--line-2);border-radius:8px;background:var(--bg);color:var(--fg);width:100%;user-select:text}
.field select:focus,.field input:focus{outline:2px solid var(--accent-2);outline-offset:-1px}
.field input[type=number]{width:110px}
.btn{font:inherit;font-size:13px;padding:7px 15px;white-space:nowrap;flex-shrink:0;border-radius:8px;border:1px solid var(--line-2);background:var(--panel-2);cursor:pointer;color:var(--fg);font-weight:500}
.btn:hover{background:var(--panel-3)}
.btn.primary{background:var(--accent);color:#0e1a16;border-color:var(--accent);font-weight:600}
.btn.primary:hover{filter:brightness(1.08)}
.btn:disabled{opacity:.5;cursor:default}
.hint{font-size:11px;color:var(--muted);margin-top:4px;grid-column:2;line-height:1.5}
.toast{position:fixed;bottom:24px;right:24px;background:var(--panel-3);color:var(--fg);padding:10px 18px;border-radius:10px;font-size:12px;font-weight:500;opacity:0;transition:opacity .2s;pointer-events:none;border:1px solid var(--line-2);box-shadow:0 10px 30px rgba(0,0,0,.4)}
.toast.on{opacity:1}
.toggle{width:36px;height:20px;border-radius:12px;background:var(--panel-3);position:relative;cursor:pointer;transition:background .15s}
.toggle.on{background:var(--accent)}
.toggle::after{content:"";position:absolute;top:2px;left:2px;width:16px;height:16px;border-radius:50%;background:#fff;transition:left .15s}
.toggle.on::after{left:18px}
</style></head><body>
<header>
  <div class="brand"><span class="dot" id="light"></span>dream</div>
  <nav>
    <div class="nav on" data-s="overview"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>总览</div>
    <div class="nav" data-s="kb"><svg viewBox="0 0 24 24"><path d="M4 4h7v16H4zM13 4h7v7h-7zM13 13h7v7h-7z"/></svg>知识库</div>
    <div class="nav" data-s="runs"><svg viewBox="0 0 24 24"><path d="M3 12h4l3-8 4 16 3-8h4"/></svg>运行历史</div>
    <div class="nav" data-s="sim"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>SIM 提案 <span id="simBadge" class="badge"></span></div>
    <div class="nav" data-s="config"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M4.9 19.1L7 17M17 7l2.1-2.1"/></svg>蒸馏配置</div>
  </nav>
  <div class="tools">
    <span id="sub"></span>
    <div class="ic" id="refresh" title="刷新"><svg viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.6-6.4M21 3v6h-6"/></svg></div>
  </div>
</header>
<main>

  <div class="section on" id="s-overview">
    <div class="kpis" id="kpis"></div>
    <h2>最近一次运行 <span class="r" id="runAge"></span></h2>
    <div class="card run"><div class="bd" id="lastRun"></div></div>
    <h2>知识库 <span class="r" id="kbTotal"></span></h2>
    <div class="grid3" id="projects"></div>
  </div>

  <div class="section" id="s-kb">
    <div class="kpis" id="kbCards"></div>
    <h2>项目</h2>
    <div class="grid3" id="kbProjects"></div>
  </div>

  <div class="section" id="s-runs">
    <h2 style="margin-top:0">运行历史 <span class="r">来自 history/index.json,每轮蒸馏前建快照,违规自动回滚</span>
      <span class="seg" style="margin-left:12px"><span class="on" data-v="table">表格</span><span data-v="cards">卡片</span></span></h2>
    <div id="runsTable"><table><thead><tr><th>run_id</th><th>状态</th><th class="num">+增</th><th class="num">~改</th><th class="num">−删</th><th class="num">违规</th><th class="num">打捞</th></tr></thead><tbody id="runs"></tbody></table></div>
    <div id="runsCards" class="grid3" style="display:none"></div>
  </div>

  <div class="section" id="s-sim">
    <div class="card"><div class="hd"><div class="t">SIM 提案账本</div><div class="sub">meta/sim-proposals.md</div><div class="r" id="simR"></div></div>
      <div class="bd" id="simCard"></div>
      <div class="ft"><span>status 为 accepted/proposed 且 actual_outcome 为空或"待…回填"的算待闭环</span><span>always_on 第 3z 段每轮提醒</span><span>brain_brief 同口径</span></div>
    </div>
  </div>

  <div class="section" id="s-config">
    <div class="card" style="max-width:680px"><div class="hd"><div class="t">蒸馏配置</div><div class="sub">写回 ~/knowledge/.dream/always-on.env,自动备份 5 份</div></div>
      <div class="bd">
        <div class="field"><label>DREAM_RUNNER</label><select id="f_DREAM_RUNNER">
          <option value="auto">auto（claude &gt; codex &gt; kimi）</option><option value="claude">claude</option><option value="codex">codex</option><option value="kimi">kimi</option><option value="http">http（沙箱工具循环）</option></select>
          <div class="hint">两角色未单独设置时的默认</div></div>
        <h2 style="margin:14px 0 8px">Analyzer</h2>
        <div class="field"><label>runner</label><select id="f_ANALYZER_RUNNER">
          <option value="">（同默认）</option><option value="claude">claude</option><option value="codex">codex</option><option value="kimi">kimi</option><option value="http">http（沙箱工具循环）</option></select>
          <div class="hint">http 通过沙箱 5 文件工具直连 OpenAI 兼容网关</div></div>
        <div class="field"><label>model</label><div style="display:flex;gap:8px"><input id="f_ANALYZER_MODEL" list="modelList" placeholder="留空=CLI 默认;http 必填"><button class="btn" data-pick="f_ANALYZER_MODEL">拉取</button></div>
          <div class="hint">claude 用 CLI 模型 id;http 用网关模型 id;kimi 用 config.toml 别名</div></div>
        <h2 style="margin:14px 0 8px">Organizer</h2>
        <div class="field"><label>runner</label><select id="f_ORGANIZER_RUNNER">
          <option value="">（同默认）</option><option value="claude">claude</option><option value="codex">codex</option><option value="kimi">kimi</option><option value="http">http（沙箱工具循环）</option></select>
          <div class="hint">http 通过沙箱 5 文件工具直连 OpenAI 兼容端点</div></div>
        <div class="field"><label>model</label><div style="display:flex;gap:8px"><input id="f_ORGANIZER_MODEL" list="modelList" placeholder="http 必填"><button class="btn" data-pick="f_ORGANIZER_MODEL">拉取</button></div>
          <div class="hint">http 用网关 raw id（如 auto/glm-5.3）</div></div>
        <datalist id="modelList"></datalist>
        <h2 style="margin:14px 0 8px">预算与节奏</h2>
        <div class="field"><label>并发路数</label><input id="f_ANALYZER_CONCURRENCY" type="number" min="1" max="8"></div>
        <div class="field"><label>analyzer 预算</label><div style="display:flex;gap:10px;align-items:center"><input id="f_ANALYZER_MAX_BUDGET_USD" type="number" min="0" step="0.5"><span class="hint" style="margin:0">USD / 阶段</span></div></div>
        <div class="field"><label>organizer 预算</label><input id="f_ORGANIZER_MAX_BUDGET_USD" type="number" min="0" step="0.5"></div>
        <div class="field"><label>唤醒间隔</label><div style="display:flex;gap:10px;align-items:center"><input id="f_MIN_HOURS" type="number" min="1" max="168"><span class="hint" style="margin:0">小时</span></div></div>
        <div class="field"><label>冷静期</label><div style="display:flex;gap:10px;align-items:center"><input id="f_MIN_IDLE_MINUTES" type="number" min="0" max="240"><span class="hint" style="margin:0">分钟</span></div></div>
        <div style="display:flex;gap:10px;align-items:center;margin-top:18px">
          <button class="btn primary" id="saveCfg">保存</button>
          <button class="btn" id="resetCfg">撤销修改</button>
          <span class="hint" id="cfgStatus" style="margin:0"></span>
        </div>
      </div>
      <div class="ft"><span>下班 launchd 自动用新值</span><span>立即生效 <kbd>dream_always_on.sh --force</kbd></span></div>
    </div>
  </div>

</main>
<script>
const D = __DATA__;
const $ = id => document.getElementById(id);
const ago = m => m==null ? '—' : m>=60 ? (m/60).toFixed(1)+'h 前' : Math.round(m)+'m 前';
const fmt = t => (t||'').replace('T',' ').slice(5,16);

$('light').className = 'dot ' + D.health.light;
$('sub').textContent = '生成于 ' + fmt(D.generated_at) + ' · 下次 03:30 还有 ' + D.scheduler.next_run_in_min + ' 分钟';
$('refresh').onclick = () => location.reload();
document.querySelectorAll('.nav').forEach(n => n.onclick = () => {
  document.querySelectorAll('.nav').forEach(x=>x.classList.remove('on'));
  document.querySelectorAll('.section').forEach(x=>x.classList.remove('on'));
  n.classList.add('on'); $('s-'+n.dataset.s).classList.add('on');
});

const H=D.health, L=D.last_run, Q=D.queue, S=D.scheduler, K=D.kb, I=K.index, LP=D.last_productive;
const statusPill = (st) => {
  const m = {success:'green', partial_success:'yellow', idle_interval:'blue', idle_below_threshold:'blue', idle_empty_export:'blue',
             analyzer_failed:'red', organizer_failed:'red', validation_failed:'red', governance_failed:'red', model_unavailable:'red', error_no_runner:'red'};
  return `<span class="pill ${m[st]||''}">${st||'—'}</span>`;
};
const kpiCard = (label, big, sub, dim) => `<div class="card kpi${dim?' dim':''}"><div class="lbl">${label}</div><div class="big">${big}</div><div class="s">${sub}</div></div>`;

const prodBig = (L.analyzed_ok||0) ? `${L.analyzed_ok}<small>份</small>` : (LP ? (LP.added!=null ? `+${LP.added}<small>笔记</small>` : `${LP.analyzed_ok||0}<small>份</small>`) : '0<small>份</small>');
const prodSub = (L.analyzed_ok||0) ? `${L.validated_files||0} 文件过闸${L.analyzed_fail?` · <span style="color:var(--red)">${L.analyzed_fail} 失败</span>`:''}` : (LP ? `上次产出 ${fmt(LP.created_at)}${LP.modified!=null ? ` · ~${LP.modified}` : (LP.validated_files!=null ? ` · ${LP.validated_files} 过闸` : '')}` : '暂无产出');
$('kpis').innerHTML = [
  `<div class="card kpi" style="display:flex;flex-direction:column;justify-content:space-between"><div class="lbl"><span class="dot ${H.light}"></span>健康</div><div class="big" style="font-size:24px">${H.label}</div><div class="s">${ago(H.last_run_age_min)}</div></div>`,
  kpiCard('待处理', `${Q.pending==null?'—':Q.pending}<small>份</small>`, Q.lock_held?'有进程在跑':'空闲', Q.pending===0),
  kpiCard('本轮产出', prodBig, prodSub, !(L.analyzed_ok||0) && !LP),
  kpiCard('笔记总数', `${K.notes_total}`, `${K.projects.length} 个项目`),
].join('');

$('runAge').textContent = H.last_run ? fmt(H.last_run) : '';
$('lastRun').innerHTML = `<div><div class="st">${statusPill(L.status)} <span style="color:var(--muted);font-weight:400;font-size:12px">${L.message||''}</span></div><div class="msg">${(L.log_file||'').replace(/^\\/Users\\/[^/]+/,'~')}</div></div>
  <div class="m"><div><div class="n">${L.analyzed_ok||0}</div><div class="l">分析</div></div><div><div class="n">${L.validated_files||0}</div><div class="l">过闸</div></div><div><div class="n">${L.analyzed_fail||0}</div><div class="l">失败</div></div><div><div class="n">${L.sim_open!=null?L.sim_open:'—'}</div><div class="l">SIM 待闭环</div></div></div>`;

$('kbTotal').textContent = `${K.notes_total} 篇 · ${I.entries||0} 条索引`;
const maxN = Math.max(1,...K.projects.map(p=>p.notes));
$('projects').innerHTML = K.projects.map(p=>`<div class="card proj" data-p="${p.project}"><div class="name"><span class="ic">${p.project.slice(0,2).toUpperCase()}</span><span class="nm">${p.project}</span><span class="r">${(p.notes/K.notes_total*100).toFixed(0)}%</span><span class="chev">›</span></div><div class="big">${p.notes}<small>篇</small></div><div class="bar"><i style="width:${p.notes/maxN*100}%"></i></div><div class="body"></div></div>`).join('');
const noteCache = {};
function toggleProj(el, listSel) {
  const wasOpen = el.classList.contains('open');
  document.querySelectorAll(listSel+' .proj').forEach(x=>{x.classList.remove('open','on')});
  if (wasOpen) return;
  el.classList.add('open','on');
  const body = el.querySelector('.body');
  const key = el.dataset.p;
  if (noteCache[key]) { body.innerHTML = noteCache[key]; return; }
  body.innerHTML = '<div class="empty">加载中…</div>';
  fetch('/api/notes?project='+encodeURIComponent(key)).then(r=>r.json()).then(n=>{
    const html = n.length ? n.map(x=>`<div class="note"><b>${x.slug}</b><span>${x.one_liner}</span></div>`).join('') : '<div class="empty">该项目在 _index.md 里没有条目</div>';
    noteCache[key] = html; body.innerHTML = html;
  });
}
document.querySelectorAll('#projects .proj').forEach(el => el.onclick = () => toggleProj(el, '#projects'));
document.querySelectorAll('#kbProjects .proj').forEach(el => el.onclick = () => toggleProj(el, '#kbProjects'));

$('kbCards').innerHTML = [
  kpiCard('笔记', K.notes_total, 'projects + lessons + meta'),
  kpiCard('_index 条目', I.entries||'—', `${(I.bytes||0).toLocaleString()} 字节`),
  kpiCard('索引纪律', I.exists?(I.over_200_bytes?`<span style="color:var(--red)">${I.over_200_bytes}</span>`:'<span style="color:var(--green)">全合规</span>'):'—', '≤200 字节/条', false),
  kpiCard('追踪会话', K.sessions_tracked==null?'—':K.sessions_tracked, 'state.json 游标'),
].join('');
$('kbProjects').innerHTML = K.projects.map(p=>`<div class="card proj" data-p="${p.project}"><div class="name"><span class="ic">${p.project.slice(0,2).toUpperCase()}</span><span class="nm">${p.project}</span><span class="chev">›</span></div><div class="big">${p.notes}<small>篇</small></div><div class="bar"><i style="width:${p.notes/maxN*100}%"></i></div><div class="body"></div></div>`).join('');


const FAIL_RUN_ST = new Set(['analyzer_failed','organizer_failed','validation_failed','governance_failed','model_unavailable','error_no_runner']);
const runStatus = r => r.undone ? '<span class="pill red">已回滚</span>' : (FAIL_RUN_ST.has(r.status) ? `<span class="pill red">${r.status}</span>` : (r.status==='partial_success' ? '<span class="pill yellow">部分成功</span>' : '<span class="pill green">生效</span>'));
const fileTags = (r) => {
  const f = r.files||{}; const parts=[];
  if (f.added?.length) parts.push(f.added.map(x=>`<span class="f add">+ ${x.replace(/^projects\\//,'')}</span>`).join(''));
  if (f.modified?.length) parts.push(f.modified.map(x=>`<span class="f mod">~ ${x.replace(/^projects\\//,'')}</span>`).join(''));
  if (f.deleted?.length) parts.push(f.deleted.map(x=>`<span class="f del">− ${x.replace(/^projects\\//,'')}</span>`).join(''));
  if (f.violations?.length) parts.push(f.violations.map(x=>`<span class="f del">! ${x}</span>`).join(''));
  return parts.length ? parts.join('') : '<span style="color:var(--muted)">本轮无文件改动</span>';
};
$('runs').innerHTML = D.runs.map((r,i)=>`<tr class="runrow" data-i="${i}"><td class="mono"><span class="chev">›</span>${r.run_id||''}</td><td>${runStatus(r)}</td><td class="num">${r.added}</td><td class="num">${r.modified}</td><td class="num">${r.deleted}</td><td class="num">${r.violations?`<span style="color:var(--red)">${r.violations}</span>`:0}</td><td class="num">${r.salvaged||0}</td></tr><tr class="rundetail" data-d="${i}" style="display:none"><td colspan="7">${fileTags(r)}</td></tr>`).join('') || '<tr><td colspan="7" class="empty">暂无</td></tr>';
document.querySelectorAll('.runrow').forEach(tr => tr.onclick = () => {
  const d = document.querySelector(`.rundetail[data-d="${tr.dataset.i}"]`);
  const open = d.style.display !== 'none';
  document.querySelectorAll('.rundetail').forEach(x=>x.style.display='none');
  document.querySelectorAll('.runrow').forEach(x=>x.classList.remove('open'));
  if (!open) { d.style.display=''; tr.classList.add('open'); }
});
$('runsCards').innerHTML = D.runs.map(r=>`<div class="card proj" style="cursor:default"><div class="name"><span class="ic">${(r.run_id||'').slice(11,13)}${(r.run_id||'').slice(13,15)}</span><span class="nm mono">${(r.run_id||'').slice(0,10)} ${(r.run_id||'').slice(11,13)}:${(r.run_id||'').slice(13,15)}</span>${runStatus(r)}</div><div class="big" style="font-size:20px">+${r.added} <small>~${r.modified} −${r.deleted}</small></div><div class="body" style="display:block;max-height:none;border-top:none;padding-top:6px;margin-top:6px">${fileTags(r)}</div></div>`).join('') || '<div class="empty">暂无</div>';
document.querySelectorAll('#s-runs .seg span').forEach(sp => sp.onclick = () => {
  document.querySelectorAll('#s-runs .seg span').forEach(x=>x.classList.remove('on')); sp.classList.add('on');
  $('runsTable').style.display = sp.dataset.v==='table' ? '' : 'none';
  $('runsCards').style.display = sp.dataset.v==='cards' ? 'grid' : 'none';
});

const so = D.sim.open_count||0;
$('simBadge').textContent = so; $('simBadge').className = 'badge'+(so?'':' zero');
$('simR').innerHTML = `<span class="pill ${so?'yellow':'green'}">${so?so+' 条待闭环':'全部已闭环'}</span>`;
$('simCard').innerHTML = D.sim.exists ? (so ? `<div class="rowlist">${D.sim.titles.map(t=>`<div class="card rowitem"><div class="ic">◈</div><div><div class="t">${t.split(': ')[0]}</div><div class="s">${t.split(': ').slice(1).join(': ')}</div></div><div class="r"><span class="pill yellow">待回填</span></div></div>`).join('')}</div>` : '<div class="empty">所有提案都已回填 actual_outcome</div>') : '<div class="empty">meta/sim-proposals.md 不存在</div>';

// ---- 配置表单 ----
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
  if (!modelCache) {
    $('cfgStatus').textContent = '拉取模型列表…';
    modelCache = await (await fetch('/api/models')).json();
    const dl = $('modelList'); dl.textContent = '';
    for (const m of modelCache) { const opt = document.createElement('option'); opt.value = m; dl.appendChild(opt); }
  }
  const inp = $(b.dataset.pick); inp.focus();
  if (!inp.value && modelCache.length) inp.value = modelCache[0];
  $('cfgStatus').textContent = modelCache.length ? modelCache.length+' 个模型,可下拉/手输' : '网关不可达,手输模型 id';
});
$('saveCfg').onclick = async () => {
  const g = id => $(id).value.trim();
  const patch = {};
  const pairs = [['f_DREAM_RUNNER','DREAM_RUNNER'],['f_ANALYZER_RUNNER','ANALYZER_RUNNER'],['f_ORGANIZER_RUNNER','ORGANIZER_RUNNER'],['f_ANALYZER_MODEL','ANALYZER_MODEL'],['f_ORGANIZER_MODEL','ORGANIZER_MODEL'],['f_ANALYZER_CONCURRENCY','ANALYZER_CONCURRENCY'],['f_ANALYZER_MAX_BUDGET_USD','ANALYZER_MAX_BUDGET_USD'],['f_ORGANIZER_MAX_BUDGET_USD','ORGANIZER_MAX_BUDGET_USD'],['f_MIN_HOURS','MIN_HOURS'],['f_MIN_IDLE_MINUTES','MIN_IDLE_MINUTES']];
  for (const [id,k] of pairs) { const v = g(id); if (v) patch[k] = v; }
  $('saveCfg').disabled = true; $('cfgStatus').textContent = '保存中…';
  const r = await (await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(patch)})).json();
  $('saveCfg').disabled = false;
  $('cfgStatus').textContent = r.error ? '失败:'+r.error : `已保存 ${r.changed.length} 项${r.skipped.length?`,跳过 ${r.skipped.join(',')}`:''}`;
  toast(r.error ? '保存失败' : '配置已写入 always-on.env');
};
$('resetCfg').onclick = () => location.reload();
function toast(msg){ const t=document.createElement('div'); t.className='toast on'; t.textContent=msg; document.body.appendChild(t); setTimeout(()=>{t.classList.remove('on'); setTimeout(()=>t.remove(),300)},1800); }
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

        def _host_allowed(self) -> bool:
            actual_port = self.server.server_port
            host = (self.headers.get("Host") or "").strip().lower()
            return host in {f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"}

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_allowed():
                self._send(403, b"forbidden host", "text/plain")
                return
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                # 转义 </ 及 Unicode 行分隔符，防止 <script> 内嵌 JSON 逃逸触发 XSS
                data = (
                    json.dumps(collect(kb), ensure_ascii=False)
                    .replace("</", "<\\/")
                    .replace("\u2028", "\\u2028")
                    .replace("\u2029", "\\u2029")
                )
                html = HTML.replace("__DATA__", data)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/status.json":
                self._send(200, json.dumps(collect(kb), ensure_ascii=False, indent=2).encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/models":
                cfg = _distill_config(kb)
                base_url = cfg.get("raw_http_url") or cfg.get("http_url") or "http://127.0.0.1:3425/v1/chat/completions"
                self._send(200, json.dumps(gateway_models(base_url), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/notes":
                from urllib.parse import parse_qs, urlparse

                q = parse_qs(urlparse(self.path).query)
                proj = (q.get("project") or [""])[0]
                self._send(200, json.dumps(notes_of(kb, proj), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            if not self._host_allowed():
                self._send(403, b'{"error":"forbidden host"}', "application/json")
                return
            path = self.path.split("?", 1)[0]
            if path != "/api/config":
                self._send(404, b"not found", "text/plain")
                return
            # 防跨站 CSRF 与 DNS Rebinding：校验 Host、Sec-Fetch-Site、同源 Origin/Referer 并强制 application/json
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in {"same-origin", "none"}:
                self._send(403, b'{"error":"forbidden sec-fetch-site"}', "application/json")
                return
            actual_port = self.server.server_port
            allowed_origins = {f"http://127.0.0.1:{actual_port}", f"http://localhost:{actual_port}"}
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            if origin and origin not in allowed_origins:
                self._send(403, b'{"error":"forbidden origin"}', "application/json")
                return
            referer = (self.headers.get("Referer") or "").strip()
            if not origin and referer and not any(referer.startswith(o + "/") or referer == o for o in allowed_origins):
                self._send(403, b'{"error":"forbidden referer"}', "application/json")
                return
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send(415, b'{"error":"content-type must be application/json"}', "application/json")
                return
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send(400, b'{"error":"bad content-length"}', "application/json")
                return
            if n < 0 or n > 65536:
                self._send(413, b'{"error":"payload too large"}', "application/json")
                return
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
    url = f"http://127.0.0.1:{srv.server_port}/"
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
    ap.add_argument("--kb-dir", default=str(_resolve_kb_dir()))
    ap.add_argument("--json", action="store_true", help="输出状态快照 JSON")
    ap.add_argument("--serve", nargs="?", const=8765, type=int, default=None, metavar="PORT", help="本地 HTTP 服务（默认 8765）")
    ap.add_argument("--no-browser", action="store_true", help="--serve 时不自动开浏览器")
    a = ap.parse_args(argv)
    if a.serve is not None:
        return _serve(Path(a.kb_dir), a.serve, not a.no_browser)
    return emit_json(Path(a.kb_dir))


if __name__ == "__main__":
    sys.exit(main())
