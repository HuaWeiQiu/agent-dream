#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Always-On Dream 编排状态机（纯 Python 3.9+ 标准库）。

阶段状态机：
  preflight(熔断/间隔/阈值/runner 校验) → lock → stale-cleanup →
  model-preflight → export → snapshot → analyze(并发) → organize →
  sim-reminder → validate(deep+strict-layout) → govern(check-diff) →
  commit(mark-done + reindex + 14 天日志滚动 + ledger + status)

由 tools/dream_always_on.sh 轻量启动器加载 PATH 与 always-on.env 后 exec 调用，
也可直接 `python3 tools/dream_run.py [flags]` 运行（内置 always-on.env 兜底解析）。
"""

from __future__ import annotations

import concurrent.futures
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# 保留符号链接所在目录（不 .resolve()），确保隔离测试目录（fake_tools）中的 stub 生效
_ENV_SCRIPT_DIR = (os.environ.get("DREAM_SCRIPT_DIR") or "").strip()
SCRIPT_DIR = Path(_ENV_SCRIPT_DIR) if _ENV_SCRIPT_DIR else Path(os.path.abspath(__file__)).parent
REPO_DIR = SCRIPT_DIR.parent

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import dream_config  # noqa: E402
import dream_ledger  # noqa: E402
import dream_sim  # noqa: E402

ALL_EXPORT_SOURCES = ("alma", "claude", "codex", "antigravity", "kimi", "dsh", "zcode", "cursor")
PREFLIGHT_PROBE_MARKER = "AGENT_DREAM_PREFLIGHT_PROBE"
PREFLIGHT_PROBE_PROMPT = f"{PREFLIGHT_PROBE_MARKER}: reply with exactly OK and nothing else."

USAGE_TEXT = """dream_always_on.sh — Always-On 零消耗待机 + 阈值/定时唤醒 Dream 执行器。
设计依据：
  - Anthropic Always-On 蓝图：99% 时间 0 token 休眠，唤醒后先做零 token 预检，未达阈值立即退出
  - 分级模型降本：Analyzer 用轻量快模型，Organizer 用强模型
  - 最小权限沙箱：LLM 阶段禁 Bash（仅 Read/Edit/Write/Glob/Grep），防 transcript 提示词注入越权
  - Google RSI / SIM 护栏：只允许写 meta/sim-proposals.md 提案，绝不自动改全局规则或 Skill

用法：
  dream_always_on.sh              # 正常唤醒（预检 -> 导出 -> 蒸馏 -> 校验 -> mark-done -> reindex）
  dream_always_on.sh --dry-run    # 零 token 预检，只输出 WOULD_RUN / IDLE，不写文件
  dream_always_on.sh --force      # 跳过 MIN_HOURS 间隔限制，但保留锁、阈值与预算上限
  dream_always_on.sh --status         # 查看上次自动运行状态、pending 队列、熔断与 launchd 状态
  dream_always_on.sh --reset-breaker  # 手动重置连续失败熔断器并清零失败计数"""


def _safe_int(val: Any, default: int) -> int:
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return default


def _parse_env_file_fallback(env_file: Path) -> Dict[str, str]:
    """当不经 dream_always_on.sh 直接运行 dream_run.py 时，兜底读取 always-on.env。"""
    vals: Dict[str, str] = {}
    if not env_file.is_file():
        return vals
    try:
        lines = env_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return vals
    pat_default = re.compile(r'^\s*:\s*"\$\{(\w+):=(.*)\}"\s*(?:#.*)?$')
    pat_assign = re.compile(r'^\s*(?:export\s+)?(\w+)=(.*)$')
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m = pat_default.match(raw)
        if m:
            key, val = m.group(1), m.group(2)
        else:
            m2 = pat_assign.match(raw)
            if not m2:
                continue
            key, val = m2.group(1), m2.group(2).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            else:
                # 剥离未加引号的尾部注释（如 `MIN_HOURS=20 # daily`）
                val = re.sub(r"\s+#.*$", "", val).strip()
        # 支持简单 ${OTHER_VAR} 引用展开
        m_ref = re.fullmatch(r"\$\{(\w+)\}", val)
        if m_ref:
            ref = m_ref.group(1)
            val = os.environ.get(ref, vals.get(ref, ""))
        vals[key] = val
    return vals


def _load_merged_env(kb_dir: Path) -> Dict[str, str]:
    """优先级：调用方环境变量 > always-on.env > dream_config.DEFAULTS。"""
    env = dict(os.environ)
    env_file = kb_dir / ".dream" / "always-on.env"
    if not env.get("DREAM_ENV_LOADED"):
        for k, v in _parse_env_file_fallback(env_file).items():
            if k not in env:
                env[k] = v
    for k, v in dream_config.DEFAULTS.items():
        if not env.get(k):
            env[k] = v
    return env


@dataclass
class RunConfig:
    kb_dir: Path
    script_dir: Path
    repo_dir: Path
    env: Dict[str, str]
    dry_run: bool = False
    force: bool = False
    mode: str = "run"  # run | status | reset_breaker

    dream_sources: str = ""
    min_hours: str = "20"
    min_idle_minutes: str = "30"
    max_lookback_days: str = "7"
    min_new_sessions: int = 1
    min_new_tokens: int = 1500
    max_sessions: str = "6"
    max_est_tokens: str = "100000"
    max_single_session_tokens: str = "60000"
    max_bytes: str = "120000"

    dream_runner: str = "auto"
    analyzer_runner: str = "auto"
    organizer_runner: str = "auto"
    analyzer_model: str = ""
    organizer_model: str = ""
    http_url: str = "http://127.0.0.1:3425/v1/chat/completions"
    http_key: str = ""
    http_max_turns: int = 36
    analyzer_max_budget_usd: str = "10.00"
    organizer_max_budget_usd: str = "10.00"
    analyzer_concurrency: int = 2
    max_consecutive_failures: int = 5
    max_shrink_ratio: str = "0.25"
    dream_notify: bool = True
    preflight_models: bool = True
    preflight_timeout_sec: int = 90
    preflight_budget_usd: str = "0.50"
    heartbeat_thread: str = ""

    embed_provider: str = "off"
    embed_model: str = "bge-m3"
    embed_url: str = "http://127.0.0.1:11434/api/embed"
    embed_api_key: str = ""
    embed_timeout_ms: str = "150"
    basic_memory_reindex: bool = False
    transcript_compress_days: int = 30
    transcript_delete_days: int = 90

    @classmethod
    def from_env(
        cls,
        dry_run: bool = False,
        force: bool = False,
        mode: str = "run",
        script_dir: Path = SCRIPT_DIR,
    ) -> "RunConfig":
        kb_dir = dream_config.resolve_kb_dir()
        env = _load_merged_env(kb_dir)

        def g(key: str, default: str = "") -> str:
            v = env.get(key)
            return v if (v is not None and v != "") else default

        dream_runner = g("DREAM_RUNNER", "auto")
        analyzer_runner = g("ANALYZER_RUNNER", dream_runner)
        organizer_runner = g("ORGANIZER_RUNNER", dream_runner)
        conc = _safe_int(g("ANALYZER_CONCURRENCY", "2"), 2)
        if conc < 1:
            conc = 1
        max_fail = _safe_int(g("MAX_CONSECUTIVE_FAILURES", "5"), 5)
        embed_provider = g("DREAM_EMBED_PROVIDER", "off")
        default_embed_url = (
            "https://api.openai.com/v1/embeddings"
            if embed_provider == "openai"
            else "http://127.0.0.1:11434/api/embed"
        )
        embed_url = g("DREAM_EMBED_URL", default_embed_url)

        # 确保子进程（如 dream_brain.py）读取到完整规范的 KB_DIR 与 Embedding 变量；
        # 但绝不把 DREAM_HTTP_KEY 泄漏到无关子进程（仅 _build_http_cmd 按需注入）。
        child_env = dict(env)
        child_env.pop("DREAM_HTTP_KEY", None)
        child_env["KB_DIR"] = str(kb_dir)
        child_env["DREAM_EMBED_PROVIDER"] = embed_provider
        child_env["DREAM_EMBED_MODEL"] = g("DREAM_EMBED_MODEL", "bge-m3")
        child_env["DREAM_EMBED_URL"] = embed_url
        child_env["DREAM_EMBED_API_KEY"] = g("DREAM_EMBED_API_KEY", "")
        child_env["DREAM_EMBED_TIMEOUT_MS"] = g("DREAM_EMBED_TIMEOUT_MS", "150")

        return cls(
            kb_dir=kb_dir,
            script_dir=script_dir,
            repo_dir=script_dir.parent,
            env=child_env,
            dry_run=dry_run,
            force=force,
            mode=mode,
            dream_sources=g("DREAM_SOURCES", dream_config.DEFAULTS["DREAM_SOURCES"]),
            min_hours=g("MIN_HOURS", dream_config.DEFAULTS["MIN_HOURS"]),
            min_idle_minutes=g("MIN_IDLE_MINUTES", dream_config.DEFAULTS["MIN_IDLE_MINUTES"]),
            max_lookback_days=g("MAX_LOOKBACK_DAYS", dream_config.DEFAULTS["MAX_LOOKBACK_DAYS"]),
            min_new_sessions=_safe_int(g("MIN_NEW_SESSIONS", dream_config.DEFAULTS["MIN_NEW_SESSIONS"]), 1),
            min_new_tokens=_safe_int(g("MIN_NEW_TOKENS", dream_config.DEFAULTS["MIN_NEW_TOKENS"]), 1500),
            max_sessions=g("MAX_SESSIONS", dream_config.DEFAULTS["MAX_SESSIONS"]),
            max_est_tokens=g("MAX_EST_TOKENS", dream_config.DEFAULTS["MAX_EST_TOKENS"]),
            max_single_session_tokens=g(
                "MAX_SINGLE_SESSION_TOKENS", dream_config.DEFAULTS["MAX_SINGLE_SESSION_TOKENS"]
            ),
            max_bytes=g("MAX_BYTES", dream_config.DEFAULTS["MAX_BYTES"]),
            dream_runner=dream_runner,
            analyzer_runner=analyzer_runner,
            organizer_runner=organizer_runner,
            analyzer_model=env.get("ANALYZER_MODEL") or "",
            organizer_model=env.get("ORGANIZER_MODEL") or "",
            http_url=g("DREAM_HTTP_URL", "http://127.0.0.1:3425/v1/chat/completions"),
            http_key=env.get("DREAM_HTTP_KEY") or "",
            http_max_turns=max(1, _safe_int(g("DREAM_HTTP_MAX_TURNS", "36"), 36)),
            analyzer_max_budget_usd=g("ANALYZER_MAX_BUDGET_USD", "10.00"),
            organizer_max_budget_usd=g("ORGANIZER_MAX_BUDGET_USD", "10.00"),
            analyzer_concurrency=conc,
            max_consecutive_failures=max_fail,
            max_shrink_ratio=g("MAX_SHRINK_RATIO", "0.25"),
            dream_notify=(g("DREAM_NOTIFY", "1") == "1"),
            preflight_models=(g("DREAM_PREFLIGHT_MODELS", "1") == "1"),
            preflight_timeout_sec=max(1, _safe_int(g("DREAM_PREFLIGHT_TIMEOUT_SEC", "90"), 90)),
            preflight_budget_usd=g("DREAM_PREFLIGHT_BUDGET_USD", "0.50"),
            heartbeat_thread=env.get("HEARTBEAT_THREAD") or "",
            embed_provider=embed_provider,
            embed_model=child_env["DREAM_EMBED_MODEL"],
            embed_url=embed_url,
            embed_api_key=child_env["DREAM_EMBED_API_KEY"],
            embed_timeout_ms=child_env["DREAM_EMBED_TIMEOUT_MS"],
            basic_memory_reindex=g("DREAM_BASIC_MEMORY_REINDEX", "0").strip().lower() in ("1", "true", "on", "yes"),
            transcript_compress_days=max(0, _safe_int(g("TRANSCRIPT_COMPRESS_DAYS", "30"), 30)),
            transcript_delete_days=max(0, _safe_int(g("TRANSCRIPT_DELETE_DAYS", "90"), 90)),
        )

    @property
    def dream_dir(self) -> Path:
        return self.kb_dir / ".dream"

    @property
    def logs_dir(self) -> Path:
        return self.dream_dir / "logs"

    @property
    def lock_dir(self) -> Path:
        return self.dream_dir / ".run.lock"

    @property
    def status_file(self) -> Path:
        return self.dream_dir / dream_ledger.STATUS_FILENAME

    @property
    def env_file(self) -> Path:
        return self.dream_dir / "always-on.env"

    def local_sources(self) -> str:
        enabled = {s.strip() for s in self.dream_sources.split(",") if s.strip()}
        return ",".join(s for s in ALL_EXPORT_SOURCES if s in enabled)


class RunLogger:
    """线程安全双写日志器：实时写 stdout/stderr 并同步落盘到 dream-<ts>.log。"""

    def __init__(self, log_path: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._log_path = log_path
        self._fh = None
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = log_path.open("a", encoding="utf-8")

    def open_log(self, log_path: Path) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()
            self._log_path = log_path
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = log_path.open("a", encoding="utf-8")

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None

    def info(self, msg: str) -> None:
        self.raw(msg + "\n", err=False)

    def error(self, msg: str) -> None:
        self.raw(msg + "\n", err=True)

    def raw(self, text: str, err: bool = False) -> None:
        if not text:
            return
        with self._lock:
            stream = sys.stderr if err else sys.stdout
            stream.write(text)
            stream.flush()
            if self._fh is not None:
                self._fh.write(text)
                self._fh.flush()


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


def _snapshot_md_fingerprints(kb_dir: Path) -> Dict[Path, Tuple[int, int, str]]:
    """采样知识库全部非 .dream/ .md 文件的 (mtime_ns, size, sha256)，避免 1s 粒度漏检。"""
    out: Dict[Path, Tuple[int, int, str]] = {}
    for root, dirs, files in os.walk(kb_dir):
        dirs[:] = [d for d in dirs if d != ".dream"]
        for fn in files:
            if not fn.endswith(".md"):
                continue
            p = Path(root) / fn
            try:
                st = p.stat()
                digest = hashlib.sha256(p.read_bytes()).hexdigest()
                out[p] = (st.st_mtime_ns, st.st_size, digest)
            except OSError:
                continue
    return out


def _diff_touched_md(
    kb_dir: Path,
    baseline: Dict[Path, Tuple[int, int, str]],
    exclude_index: bool = False,
) -> List[Path]:
    """返回相对 baseline 新增或内容/mtime 发生变化的 .md 文件列表（排序）。"""
    cur = _snapshot_md_fingerprints(kb_dir)
    touched: List[Path] = []
    for p, fp in cur.items():
        if exclude_index and p == (kb_dir / "_index.md"):
            continue
        prev = baseline.get(p)
        if prev is None or prev[2] != fp[2] or prev[0] != fp[0]:
            touched.append(p)
    touched.sort()
    return touched


def _load_pending_list(dream_dir: Path) -> List[str]:
    p = dream_dir / "pending.json"
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [str(x).strip() for x in data if str(x).strip()]


def _budget_is_nonzero(budget: str) -> bool:
    s = (budget or "").strip()
    if not s:
        return False
    try:
        return float(s) > 0.0
    except ValueError:
        return s not in ("0", "0.0", "0.00")


@dataclass
class DreamOrchestrator:
    cfg: RunConfig
    log: RunLogger = field(default_factory=RunLogger)
    run_ts: str = ""
    run_start_ts: float = 0.0
    log_file: Optional[Path] = None
    run_tmp_dir: Optional[Path] = None
    runner_analyzer: str = ""
    runner_organizer: str = ""
    snapshot_taken: bool = False
    rolled_back: bool = False
    lock_owned: bool = False
    stage_sec: Dict[str, int] = field(
        default_factory=lambda: {"preflight": 0, "analyze": 0, "organize": 0, "validate": 0, "govern": 0}
    )

    # ---- Status & notifications ----
    def write_status(self, status: str, message: str, extra: Optional[Dict[str, Any]] = None) -> None:
        newly = dream_ledger.write_status(
            self.cfg.status_file,
            status,
            message,
            extra=extra or {},
            max_failures=self.cfg.max_consecutive_failures,
        )
        if (
            newly
            and self.cfg.dream_notify
            and platform.system() == "Darwin"
            and shutil.which("osascript", path=self.cfg.env.get("PATH"))
        ):
            try:
                subprocess.Popen(
                    [
                        "osascript",
                        "-e",
                        "on run argv",
                        "-e",
                        'display notification (item 1 of argv) with title "agent-dream"',
                        "-e",
                        "end run",
                        "--",
                        f"Circuit breaker opened after {status}. Fix root cause then run --reset-breaker.",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    env=self.cfg.env,
                    start_new_session=True,
                )
            except OSError:
                pass

    def record_run_ledger(
        self,
        status: str,
        message: str,
        analyzed_ok: int = 0,
        analyzed_fail: int = 0,
        validated_files: int = 0,
        sim_open: int = 0,
        recall_eval: Optional[Dict[str, Any]] = None,
    ) -> None:
        dur = max(0, int(time.time() - self.run_start_ts)) if self.run_start_ts else 0
        rec: Dict[str, Any] = {
            "run_id": self.run_ts,
            "status": status,
            "message": message,
            "duration_sec": dur,
            "analyzer": {"runner": self.runner_analyzer, "model": self.cfg.analyzer_model},
            "organizer": {"runner": self.runner_organizer, "model": self.cfg.organizer_model},
            "analyzed_ok": analyzed_ok,
            "analyzed_fail": analyzed_fail,
            "validated_files": validated_files,
            "rolled_back": self.rolled_back,
            "sim_open": sim_open,
            "log_file": str(self.log_file) if self.log_file else "",
            "stage_sec": dict(self.stage_sec),
        }
        usage = self._collect_usage()
        if usage:
            rec["usage"] = usage
        if recall_eval:
            rec["recall_eval"] = recall_eval
        try:
            dream_ledger.append_run(self.cfg.kb_dir, rec)
        except Exception:
            pass

    def _collect_usage(self) -> Dict[str, Any]:
        if not self.run_tmp_dir or not self.run_tmp_dir.is_dir():
            return {}
        return dream_ledger.aggregate_usage_files(sorted(self.run_tmp_dir.glob("usage-*.json")))

    # ---- Subprocess helper ----
    def _run_proc(
        self,
        cmd: Sequence[str],
        *,
        cwd: Optional[Path] = None,
        env: Optional[Dict[str, str]] = None,
        input_text: Optional[str] = None,
        timeout: Optional[float] = None,
        stream_to_log: bool = True,
    ) -> Tuple[int, str, str]:
        run_env = self.cfg.env if env is None else env
        # 无超时且需实时落盘时流式读取，确保长跑 Analyzer/Organizer 实时可见且崩溃不丢日志
        if stream_to_log and timeout is None:
            try:
                proc = subprocess.Popen(
                    list(cmd),
                    cwd=str(cwd) if cwd else None,
                    env=run_env,
                    stdin=subprocess.PIPE if input_text is not None else None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
            except OSError as exc:
                err_msg = f"ERROR: failed to execute {cmd[0]}: {exc}\n"
                self.log.raw(err_msg, err=True)
                return 127, "", err_msg

            writer_thread: Optional[threading.Thread] = None
            if input_text is not None and proc.stdin is not None:
                def _feed_stdin(fh: Any, text: str) -> None:
                    try:
                        fh.write(text)
                    except OSError:
                        pass
                    finally:
                        try:
                            fh.close()
                        except OSError:
                            pass

                writer_thread = threading.Thread(target=_feed_stdin, args=(proc.stdin, input_text), daemon=True)
                writer_thread.start()

            chunks: List[str] = []
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    chunks.append(line)
                    self.log.raw(line, err=False)
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()
                if writer_thread is not None:
                    writer_thread.join(timeout=5.0)
                rc = proc.wait()
            return rc, "".join(chunks), ""

        try:
            proc2 = subprocess.run(
                list(cmd),
                cwd=str(cwd) if cwd else None,
                env=run_env,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            rc, out, err = proc2.returncode, proc2.stdout or "", proc2.stderr or ""
        except subprocess.TimeoutExpired as exc:
            raw_out = exc.stdout
            raw_err = exc.stderr
            out = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else (raw_out or "")
            err_s = raw_err.decode("utf-8", errors="replace") if isinstance(raw_err, bytes) else (raw_err or "")
            err = err_s + f"\nERROR: command timed out after {timeout}s\n"
            rc = 124
        except OSError as exc:
            rc, out, err = 127, "", f"ERROR: failed to execute {cmd[0]}: {exc}\n"

        if stream_to_log:
            if out:
                self.log.raw(out, err=False)
            if err:
                self.log.raw(err, err=True)
        return rc, out, err

    # ---- Lock management ----
    def _is_lock_active(self) -> bool:
        ldir = self.cfg.lock_dir
        if not ldir.is_dir():
            return False
        pid_file = ldir / "pid"
        if pid_file.is_file():
            try:
                old_pid = _safe_int(pid_file.read_text(encoding="utf-8").strip(), 0)
            except OSError:
                return True
            if old_pid > 0:
                return _pid_alive(old_pid)
        # pid 文件尚未写完（刚 mkdir 的 5 秒窗口）视为活跃，防 TOCTOU 抢锁
        try:
            if (time.time() - ldir.stat().st_mtime) < 5.0:
                return True
        except OSError:
            return False
        return False

    def acquire_lock(self) -> bool:
        ldir = self.cfg.lock_dir
        try:
            os.mkdir(ldir)
            (ldir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
            self.lock_owned = True
            return True
        except FileExistsError:
            pass
        old_pid_raw = ""
        try:
            old_pid_raw = (ldir / "pid").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        old_pid = _safe_int(old_pid_raw, 0)
        if old_pid > 0 and _pid_alive(old_pid):
            self.log.info(f"SKIP lock-held (pid={old_pid})")
            return False
        if old_pid <= 0:
            try:
                if (time.time() - ldir.stat().st_mtime) < 5.0:
                    self.log.info("SKIP lock-held (race)")
                    return False
            except OSError:
                pass
        # 原子改名隔离僵尸锁后再删，防止双进程同时清理时误删对方新建锁
        stale_tmp = ldir.with_name(f".run.lock.stale.{os.getpid()}.{int(time.time() * 1000)}")
        try:
            os.rename(ldir, stale_tmp)
        except OSError:
            self.log.info("SKIP lock-held (race)")
            return False
        shutil.rmtree(stale_tmp, ignore_errors=True)
        try:
            os.mkdir(ldir)
            (ldir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
            self.lock_owned = True
            return True
        except OSError:
            self.log.info("SKIP lock-held (race)")
            return False

    def release_lock(self) -> None:
        if self.lock_owned:
            shutil.rmtree(self.cfg.lock_dir, ignore_errors=True)
            self.lock_owned = False

    def cleanup_resources(self) -> None:
        if self.run_tmp_dir and self.run_tmp_dir.exists():
            shutil.rmtree(self.run_tmp_dir, ignore_errors=True)
        self.release_lock()
        self.log.close()

    # ---- Runner resolution ----
    def resolve_runner(self, role: str) -> str:
        want = self.cfg.analyzer_runner if role == "analyzer" else self.cfg.organizer_runner
        path_val = self.cfg.env.get("PATH")
        if want != "auto":
            if want == "http":
                return "http"
            return want if shutil.which(want, path=path_val) else ""
        for cand in ("claude", "codex", "kimi"):
            if shutil.which(cand, path=path_val):
                return cand
        return ""

    def runner_for_role(self, role: str) -> str:
        if role == "analyzer":
            return self.runner_analyzer
        if role == "organizer":
            return self.runner_organizer
        return self.runner_analyzer

    # ---- Stale snapshot cleanup ----
    def cleanup_stale_snapshots(self, i_hold_lock: bool = False) -> None:
        gov = self.cfg.script_dir / "dream_governance.py"
        if not gov.is_file():
            return
        rc, out, _ = self._run_proc(
            [sys.executable, str(gov), "--kb-dir", str(self.cfg.kb_dir), "stale-active"],
            stream_to_log=False,
        )
        stale_ids = [s.strip() for s in out.splitlines() if s.strip()] if rc == 0 else []
        if not stale_ids:
            return
        if not i_hold_lock and self._is_lock_active():
            self.log.info(
                "stale snapshot(s) present but lock held; deferring cleanup to the running process: "
                + " ".join(stale_ids)
            )
            return
        self.log.info("--- Stale snapshot cleanup (interrupted previous run) ---")
        cleanup_log = self.cfg.logs_dir / "stale-cleanup.log"
        for sr in stale_ids:
            self.log.info(f"stale active snapshot from an interrupted run: run_id={sr} (rolling back)")
            try:
                ts_now = datetime.datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
                with cleanup_log.open("a", encoding="utf-8") as fh:
                    fh.write(f"{ts_now} stale-cleanup run_id={sr}\n")
            except OSError:
                pass
            u_rc, _, _ = self._run_proc(
                [sys.executable, str(gov), "--kb-dir", str(self.cfg.kb_dir), "undo", "--run-id", sr, "--force"],
                stream_to_log=True,
            )
            if u_rc != 0:
                self.log.error(
                    f"WARN: stale rollback failed for {sr}; continuing (manual 'dream_gate.sh undo {sr}' may be needed)"
                )

    def rollback_snapshot_if_taken(self) -> None:
        gov = self.cfg.script_dir / "dream_governance.py"
        if self.snapshot_taken and gov.is_file():
            self.log.error(f"Rolling back governance snapshot (run_id={self.run_ts})...")
            self._run_proc(
                [sys.executable, str(gov), "--kb-dir", str(self.cfg.kb_dir), "undo", "--run-id", self.run_ts, "--force"],
                stream_to_log=True,
            )
            self.snapshot_taken = False
            self.rolled_back = True

    # ---- Mode: --status ----
    def cmd_status(self) -> int:
        c = self.cfg
        print("=== agent-dream Always-On Status ===")
        print(f"KB_DIR:   {c.kb_dir}")
        print(f"REPO_DIR: {c.repo_dir}")
        print(f"ENV_FILE: {c.env_file} ({'present' if c.env_file.is_file() else 'default'})")
        print(
            f"ANALYZER: {c.analyzer_runner}/{c.analyzer_model or '<default>'}   "
            f"ORGANIZER: {c.organizer_runner}/{c.organizer_model or '<default>'}"
        )
        if c.analyzer_runner == "http" or c.organizer_runner == "http":
            print(f"HTTP:     {c.http_url} (key={'set' if c.http_key else 'none'}, max_turns={c.http_max_turns})")
        if c.preflight_models:
            print(f"PREFLIGHT: on (timeout={c.preflight_timeout_sec}s budget=${c.preflight_budget_usd})")
        else:
            print("PREFLIGHT: off")
        if c.lock_dir.is_dir():
            try:
                pid_s = (c.lock_dir / "pid").read_text(encoding="utf-8").strip() or "?"
            except OSError:
                pid_s = "?"
            print(f"LOCK:     ACTIVE (pid={pid_s})")
        else:
            print("LOCK:     free")

        data: Optional[Dict[str, Any]] = None
        if c.status_file.is_file():
            try:
                raw = json.loads(c.status_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
            except Exception:
                data = None
        consec = _safe_int(data.get("consecutive_failures", 0), 0) if data else 0
        is_open = bool(data.get("circuit_open", False)) if data else False
        print(f"BREAKER: {'open' if is_open else 'closed'} (consecutive_failures={consec}/{c.max_consecutive_failures})")
        if data and isinstance(data.get("last_success"), dict):
            ls = data["last_success"]
            dur = f" {ls['duration_sec']}s" if ls.get("duration_sec") is not None else ""
            print(f"LAST_OK:  {ls.get('timestamp', '?')} ({ls.get('status', 'success')}{dur}) — {ls.get('message', '')}")

        pending = _load_pending_list(c.dream_dir)
        print(f"pending: {len(pending)} file(s)")
        if c.status_file.is_file():
            print("--- last-auto-run.json ---")
            st_raw = c.status_file.read_text(encoding="utf-8", errors="replace")
            sys.stdout.write(st_raw)
            if st_raw and not st_raw.endswith("\n"):
                sys.stdout.write("\n")
            if data and data.get("status") == "model_unavailable" and isinstance(data.get("model_probe"), dict):
                probe = data["model_probe"]
                bad = [k for k, v in probe.items() if v != "ok"]
                line = "MODEL_PROBE: " + ", ".join(f"{k}={v}" for k, v in probe.items())
                if bad:
                    line += "  <-- FAILED: " + ", ".join(bad)
                print(line)
        else:
            print("last-auto-run: (none yet)")

        if shutil.which("launchctl", path=c.env.get("PATH")):
            print("--- launchd ---")
            rc, out, _ = self._run_proc(
                ["launchctl", "print", f"gui/{os.getuid()}/com.agent-dream.always-on"],
                stream_to_log=False,
            )
            if rc == 0 and out:
                matched = [
                    ln for ln in out.splitlines() if any(tok in ln for tok in ("state =", "last exit code", "path ="))
                ][:6]
                print("\n".join(matched) if matched else "not loaded")
            else:
                print("not loaded")
        return 0

    # ---- Mode: --reset-breaker ----
    def cmd_reset_breaker(self) -> int:
        self.write_status("breaker_reset", "circuit breaker reset manually")
        print("BREAKER_RESET consecutive_failures=0 circuit_open=false")
        return 0

    # ---- LLM invocation ----
    def _build_http_cmd(self, model: str, timeout_sec: int, extra_args: Sequence[str]) -> Tuple[List[str], Dict[str, str]]:
        cmd = [
            sys.executable,
            str(self.cfg.script_dir / "dream_http_chat.py"),
            "--url",
            self.cfg.http_url,
            "--model",
            model,
            "--timeout",
            str(timeout_sec),
            *extra_args,
        ]
        env = dict(self.cfg.env)
        env["DREAM_HTTP_KEY"] = self.cfg.http_key
        return cmd, env

    def probe_model(self, role: str, model: str) -> bool:
        runner = self.runner_for_role(role)
        tmo = float(self.cfg.preflight_timeout_sec)
        env = dict(self.cfg.env)
        cwd: Optional[Path] = None
        input_text: Optional[str] = None

        if runner == "claude":
            cmd = ["claude", "-p", "--no-session-persistence", "--output-format", "text"]
            if _budget_is_nonzero(self.cfg.preflight_budget_usd):
                cmd += ["--max-budget-usd", self.cfg.preflight_budget_usd]
            if model:
                cmd += ["--model", model]
            env["AGENT_DREAM_NO_HOOK"] = "1"
            input_text = PREFLIGHT_PROBE_PROMPT
        elif runner == "codex":
            cmd = ["codex", "exec", "--skip-git-repo-check", "-s", "read-only"]
            if model:
                cmd += ["-m", model]
            cmd.append("-")
            input_text = PREFLIGHT_PROBE_PROMPT
        elif runner == "kimi":
            cmd = ["kimi", "-y"]
            if model:
                cmd += ["-m", model]
            cmd += ["-p", PREFLIGHT_PROBE_PROMPT]
            cwd = self.cfg.kb_dir
        elif runner == "http":
            if not model:
                self.log.error("http runner requires model")
                return False
            cmd, env = self._build_http_cmd(model, self.cfg.preflight_timeout_sec, ["--probe-tools"])
            input_text = PREFLIGHT_PROBE_PROMPT
            tmo = float(self.cfg.preflight_timeout_sec) + 5.0
        else:
            self.log.error(f"ERROR: unsupported runner '{runner}' for role {role}")
            return False

        rc, out, err = self._run_proc(cmd, cwd=cwd, env=env, input_text=input_text, timeout=tmo, stream_to_log=False)
        if rc != 0:
            self.log.error(f"MODEL_PROBE_FAIL role={role} model={model or '<default>'} rc={rc}")
            combined = (out + "\n" + err).strip().splitlines()
            for ln in combined[-3:]:
                self.log.error("    " + ln)
            return False
        self.log.info(f"MODEL_PROBE_OK role={role} model={model or '<default>'}")
        return True

    def stage_preflight_models(self) -> bool:
        if not self.cfg.preflight_models:
            self.log.info("model preflight disabled (DREAM_PREFLIGHT_MODELS=0)")
            return True
        t0 = time.time()
        self.log.info("--- Model Preflight ---")
        probe_list: List[Tuple[str, str]] = []
        seen = set()
        for role, model in (("analyzer", self.cfg.analyzer_model), ("organizer", self.cfg.organizer_model)):
            rname = self.runner_for_role(role)
            key = (rname, model or "<default>")
            if key in seen:
                continue
            seen.add(key)
            probe_list.append((role, model))

        probe_results: Dict[str, str] = {}
        failed = False
        for role, model in probe_list:
            ok = self.probe_model(role, model)
            probe_results[role] = "ok" if ok else "fail"
            if not ok:
                failed = True

        self.stage_sec["preflight"] = max(0, int(time.time() - t0))
        if failed:
            self.log.error("ERROR: model preflight failed; aborting BEFORE export/snapshot/analyzer. pending.json untouched.")
            self.record_run_ledger("model_unavailable", "model preflight failed; no tokens spent on analyzer")
            self.write_status(
                "model_unavailable",
                "model preflight failed; no tokens spent on analyzer",
                {"model_probe": probe_results},
            )
            return False
        return True

    def run_llm_prompt(
        self,
        role: str,
        model: str,
        budget: str,
        prompt_text: str,
        *,
        job_idx: int = 0,
        stream_to_log: bool = True,
    ) -> Tuple[int, str]:
        runner = self.runner_for_role(role)
        env = dict(self.cfg.env)
        cwd: Optional[Path] = None
        input_text: Optional[str] = None

        if runner == "claude":
            cmd = [
                "claude",
                "-p",
                "--no-session-persistence",
                "--permission-mode",
                "acceptEdits",
                "--allowed-tools",
                "Read,Edit,Write,Glob,Grep",
                "--add-dir",
                str(self.cfg.kb_dir),
            ]
            if _budget_is_nonzero(budget):
                cmd += ["--max-budget-usd", budget]
            if model:
                cmd += ["--model", model]
            cwd = self.cfg.kb_dir
            env["AGENT_DREAM_NO_HOOK"] = "1"
            input_text = prompt_text
        elif runner == "codex":
            cmd = ["codex", "exec", "-C", str(self.cfg.kb_dir), "--skip-git-repo-check", "-s", "workspace-write"]
            if model:
                cmd += ["-m", model]
            cmd.append("-")
            input_text = prompt_text
        elif runner == "kimi":
            cmd = ["kimi", "-y", "--add-dir", str(self.cfg.kb_dir)]
            if model:
                cmd += ["-m", model]
            cmd += ["-p", prompt_text]
            cwd = self.cfg.kb_dir
        elif runner == "http":
            extra = ["--kb-dir", str(self.cfg.kb_dir), "--max-turns", str(self.cfg.http_max_turns)]
            if self.run_tmp_dir and self.run_tmp_dir.is_dir():
                ufile = self.run_tmp_dir / f"usage-{role}-{job_idx}-{os.getpid()}.json"
                extra += ["--usage-file", str(ufile)]
            cmd, env = self._build_http_cmd(model, 900, extra)
            input_text = prompt_text
        else:
            msg = f"ERROR: unsupported runner '{runner}' for role {role}\n"
            if stream_to_log:
                self.log.raw(msg, err=True)
            return 1, msg

        rc, out, err = self._run_proc(
            cmd, cwd=cwd, env=env, input_text=input_text, timeout=None, stream_to_log=stream_to_log
        )
        return rc, out + err

    # ---- Main state machine ----
    def run(self) -> int:
        c = self.cfg
        c.dream_dir.mkdir(parents=True, exist_ok=True)
        c.logs_dir.mkdir(parents=True, exist_ok=True)

        if c.mode == "status":
            return self.cmd_status()
        if c.mode == "reset_breaker":
            return self.cmd_reset_breaker()

        # 0a. 熔断检查（--force 跳过）
        if not c.force and c.status_file.is_file():
            try:
                st_data = json.loads(c.status_file.read_text(encoding="utf-8"))
            except Exception:
                st_data = None
            if isinstance(st_data, dict) and bool(st_data.get("circuit_open", False)):
                consec = _safe_int(st_data.get("consecutive_failures", 0), 0)
                last_st = str(st_data.get("status", "unknown") or "unknown")
                print(
                    f"CIRCUIT_OPEN consecutive_failures={consec} max={c.max_consecutive_failures} "
                    f"last_status={last_st} — fix root cause then run --reset-breaker or --force"
                )
                return 0

        local_sources = c.local_sources()
        pending_files = _load_pending_list(c.dream_dir)
        pending_count = len(pending_files)

        # 0b. 间隔闸门（无 pending 且非 --force 时检查）
        due = True
        hours_since = "unknown"
        if not c.force and pending_count == 0:
            gate_env = dict(c.env)
            gate_env.update(
                {
                    "KB_DIR": str(c.kb_dir),
                    "MIN_HOURS": c.min_hours,
                    "DREAM_SOURCES": c.dream_sources,
                }
            )
            rc_chk, chk_out, chk_err = self._run_proc(
                ["/bin/bash", str(c.script_dir / "dream_gate.sh"), "check"],
                env=gate_env,
                stream_to_log=False,
            )
            if rc_chk != 0:
                if chk_err:
                    sys.stderr.write(chk_err)
                print(f"ERROR: dream_gate.sh check failed with rc={rc_chk}", file=sys.stderr)
                return rc_chk
            m_hr = re.search(r"hours_since=([^ \n]+)", chk_out)
            if m_hr:
                hours_since = m_hr.group(1)
            if any(ln.startswith("SKIP ") for ln in chk_out.splitlines()):
                due = False

        if not due:
            if not c.dry_run:
                self.cleanup_stale_snapshots()
            print(f"IDLE interval (hours_since={hours_since} < min={c.min_hours}, pending=0)")
            if not c.dry_run:
                self.write_status("idle_interval", f"hours_since={hours_since} < min={c.min_hours}")
            return 0

        # 0c. 零 Token 导出预检（无 pending 时）
        preflight_extra: Dict[str, Any] = {}
        new_sessions = 0
        new_tokens = 0
        if pending_count == 0 and local_sources:
            pf_env = dict(c.env)
            pf_env["HEARTBEAT_THREAD"] = c.heartbeat_thread
            rc_pf, pf_out, pf_err = self._run_proc(
                [
                    sys.executable,
                    str(c.script_dir / "export_sessions.py"),
                    "--kb-dir",
                    str(c.kb_dir),
                    "--sources",
                    local_sources,
                    "--dry-run",
                    "--json-summary",
                    "--min-idle-minutes",
                    c.min_idle_minutes,
                    "--max-lookback-days",
                    c.max_lookback_days,
                    "--max-sessions",
                    c.max_sessions,
                    "--max-est-tokens",
                    c.max_est_tokens,
                    "--max-single-session-tokens",
                    c.max_single_session_tokens,
                    "--max-bytes",
                    c.max_bytes,
                ],
                env=pf_env,
                stream_to_log=False,
            )
            if rc_pf != 0:
                if pf_err:
                    sys.stderr.write(pf_err)
                print(f"ERROR: export_sessions.py --dry-run failed with rc={rc_pf}", file=sys.stderr)
                return rc_pf
            try:
                pf_data = json.loads(pf_out)
                if not isinstance(pf_data, dict):
                    raise ValueError("expected JSON object")
                preflight_extra = pf_data
                new_sessions = _safe_int(pf_data.get("sessions", 0), 0)
                new_tokens = _safe_int(pf_data.get("est_tokens", 0), 0)
            except Exception as exc:
                print(f"ERROR: export_sessions.py --dry-run produced invalid JSON: {exc}", file=sys.stderr)
                return 1

        if pending_count == 0 and (new_sessions < c.min_new_sessions or new_tokens < c.min_new_tokens):
            if not c.dry_run:
                self.cleanup_stale_snapshots()
            print(
                f"IDLE below-threshold (sessions={new_sessions}<{c.min_new_sessions} "
                f"or tokens={new_tokens}<{c.min_new_tokens})"
            )
            if not c.dry_run:
                self.write_status(
                    "idle_below_threshold",
                    f"sessions={new_sessions} tokens={new_tokens}",
                    preflight_extra,
                )
            return 0

        # 0d. Runner 与配置校验（dry-run 之前执行，确保 dry-run 也能暴露配置错误）
        self.runner_analyzer = self.resolve_runner("analyzer")
        self.runner_organizer = self.resolve_runner("organizer")

        if not self.runner_analyzer:
            print(
                f"ERROR: analyzer runner not found (ANALYZER_RUNNER={c.analyzer_runner}; need claude/codex/kimi/http)",
                file=sys.stderr,
            )
            if c.analyzer_runner == "auto":
                self.write_status("error_no_runner", "no headless runner (claude/codex/kimi) in PATH")
            return 1
        if not self.runner_organizer:
            print(
                f"ERROR: organizer runner not found (ORGANIZER_RUNNER={c.organizer_runner}; need claude/codex/kimi/http)",
                file=sys.stderr,
            )
            return 1
        if self.runner_analyzer == "http" and not c.analyzer_model:
            print("ERROR: ANALYZER_RUNNER=http requires ANALYZER_MODEL (e.g. glm-5.3-flash)", file=sys.stderr)
            return 1
        if self.runner_organizer == "http" and not c.organizer_model:
            print("ERROR: ORGANIZER_RUNNER=http requires ORGANIZER_MODEL (e.g. glm-5.3)", file=sys.stderr)
            return 1

        if c.dry_run:
            print(
                f"WOULD_RUN analyzer={self.runner_analyzer}/{c.analyzer_model or '<default>'} "
                f"organizer={self.runner_organizer}/{c.organizer_model or '<default>'} "
                f"pending={pending_count} new_sessions={new_sessions} new_tokens={new_tokens}"
            )
            return 0

        # 1. 排他锁 + 真实运行阶段
        if not self.acquire_lock():
            return 0

        # 捕获 SIGTERM/SIGINT：仅抛 SystemExit 让栈有序展开（等待并发 worker 退出后再在 finally 释放锁，防死锁/提前删锁）
        def _sig_handler(signum: int, _frame: Any) -> None:
            raise SystemExit(128 + signum)

        in_main = threading.current_thread() is threading.main_thread()
        prev_term = signal.signal(signal.SIGTERM, _sig_handler) if in_main else None
        prev_int = signal.signal(signal.SIGINT, _sig_handler) if in_main else None
        try:
            return self._execute_locked(pending_count, new_sessions, new_tokens)
        finally:
            if in_main and prev_term is not None:
                signal.signal(signal.SIGTERM, prev_term)
            if in_main and prev_int is not None:
                signal.signal(signal.SIGINT, prev_int)
            self.cleanup_resources()

    def _execute_locked(self, pending_count: int, new_sessions: int, new_tokens: int) -> int:
        c = self.cfg
        self.run_ts = datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S")
        self.run_start_ts = time.time()
        self.log_file = c.logs_dir / f"dream-{self.run_ts}.log"
        self.log.open_log(self.log_file)

        self.log.info(f"=== Always-On Dream Wakeup ({self.run_ts}) ===")
        self.log.info(
            f"analyzer={self.runner_analyzer}/{c.analyzer_model or '<default>'} "
            f"organizer={self.runner_organizer}/{c.organizer_model or '<default>'}"
        )
        self.log.info(
            f"pending_before={pending_count} preflight_sessions={new_sessions} preflight_tokens={new_tokens}"
        )

        # 1z. 残留快照收尾（已持锁）
        self.cleanup_stale_snapshots(i_hold_lock=True)

        # 1a. 模型可用性预检
        if not self.stage_preflight_models():
            return 1

        # 1b. 导出增量会话（如无遗留 pending）
        if pending_count == 0:
            exp_env = dict(c.env)
            exp_env.update(
                {
                    "KB_DIR": str(c.kb_dir),
                    "MIN_HOURS": "0",
                    "DREAM_SOURCES": c.dream_sources,
                    "HEARTBEAT_THREAD": c.heartbeat_thread,
                    "MIN_IDLE_MINUTES": c.min_idle_minutes,
                    "MAX_LOOKBACK_DAYS": c.max_lookback_days,
                    "MAX_SESSIONS": c.max_sessions,
                    "MAX_EST_TOKENS": c.max_est_tokens,
                    "MAX_SINGLE_SESSION_TOKENS": c.max_single_session_tokens,
                    "MAX_BYTES": c.max_bytes,
                }
            )
            rc_exp, _, _ = self._run_proc(
                ["/bin/bash", str(c.script_dir / "dream_gate.sh"), "export"],
                env=exp_env,
                stream_to_log=True,
            )
            if rc_exp != 0:
                self.log.error(f"ERROR: dream_gate.sh export failed with rc={rc_exp}")
                return rc_exp

        pending_files = _load_pending_list(c.dream_dir)
        if not pending_files:
            self.log.info("No pending transcripts after export; exiting cleanly.")
            self.write_status("idle_empty_export", "export produced 0 pending files")
            return 0

        self.run_tmp_dir = c.dream_dir / f".run-tmp.{os.getpid()}"
        self.run_tmp_dir.mkdir(parents=True, exist_ok=True)
        baseline_fps = _snapshot_md_fingerprints(c.kb_dir)

        # 1c. 蒸馏前整库快照
        gov = c.script_dir / "dream_governance.py"
        if gov.is_file():
            self.log.info(f"--- Snapshot (run_id={self.run_ts}) ---")
            rc_snap, _, _ = self._run_proc(
                [sys.executable, str(gov), "--kb-dir", str(c.kb_dir), "snapshot", "--run-id", self.run_ts],
                stream_to_log=True,
            )
            if rc_snap != 0:
                self.log.error(f"ERROR: Governance snapshot failed for run {self.run_ts}; aborting before Analyzer.")
                self.rollback_snapshot_if_taken()
                self.record_run_ledger("governance_failed", f"governance snapshot failed for run {self.run_ts}")
                self.write_status("governance_failed", f"governance snapshot failed for run {self.run_ts}")
                return 1
            self.snapshot_taken = True

        # 2. Analyzer 阶段（支持并发）
        t_an = time.time()
        analyzer_tmpl = (c.repo_dir / "prompts" / "analyzer.zh.md").read_text(encoding="utf-8")
        conc = c.analyzer_concurrency
        self.log.info(f"analyzer_concurrency={conc} pending_files={len(pending_files)}")

        analyzed_ok: List[str] = []
        analyzed_fail: List[str] = []
        valid_jobs: List[Tuple[int, str, Path]] = []
        for fn in pending_files:
            tpath = c.dream_dir / "transcripts" / fn
            if not tpath.is_file():
                self.log.info(f"WARN: pending transcript missing on disk, skipping: {tpath}")
                analyzed_fail.append(fn)
                continue
            valid_jobs.append((len(valid_jobs) + 1, fn, tpath))

        def _build_analyzer_prompt(tpath: Path) -> str:
            out = analyzer_tmpl.replace("{transcript_path}", str(tpath)).replace("{mem_dir}", str(c.kb_dir))
            return out + f"\n\n现在开始执行：只处理 {tpath}，共享记忆目录在 {c.kb_dir}。严禁修改知识库目录之外的任何文件。\n"

        if conc <= 1 or len(valid_jobs) <= 1:
            for jidx, fn, tpath in valid_jobs:
                self.log.info(f"--- Analyzer: {fn} ---")
                rc_a, _ = self.run_llm_prompt(
                    "analyzer",
                    c.analyzer_model,
                    c.analyzer_max_budget_usd,
                    _build_analyzer_prompt(tpath),
                    job_idx=jidx,
                    stream_to_log=True,
                )
                if rc_a == 0:
                    analyzed_ok.append(fn)
                else:
                    self.log.error(f"ERROR: Analyzer failed on {fn}")
                    analyzed_fail.append(fn)
        else:
            def _worker(job: Tuple[int, str, Path]) -> Tuple[int, str, int, str]:
                jidx, fn, tpath = job
                header = f"--- Analyzer [{jidx}/{len(pending_files)}]: {fn} ---\n"
                rc_a, combined = self.run_llm_prompt(
                    "analyzer",
                    c.analyzer_model,
                    c.analyzer_max_budget_usd,
                    _build_analyzer_prompt(tpath),
                    job_idx=jidx,
                    stream_to_log=False,
                )
                if rc_a != 0:
                    combined += f"ERROR: Analyzer failed on {fn}\n"
                return jidx, fn, rc_a, header + combined

            results_by_idx: Dict[int, Tuple[str, int, str]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=conc) as pool:
                futs = [pool.submit(_worker, j) for j in valid_jobs]
                for fut in concurrent.futures.as_completed(futs):
                    jidx, fn, rc_a, output = fut.result()
                    results_by_idx[jidx] = (fn, rc_a, output)
            for jidx in sorted(results_by_idx):
                fn, rc_a, output = results_by_idx[jidx]
                self.log.raw(output, err=False)
                if rc_a == 0:
                    analyzed_ok.append(fn)
                else:
                    analyzed_fail.append(fn)

        self.stage_sec["analyze"] = max(0, int(time.time() - t_an))
        if not analyzed_ok:
            self.log.error("ERROR: All analyzer runs failed; keeping pending.json intact.")
            self.rollback_snapshot_if_taken()
            msg = f"0/{len(pending_files)} transcripts analyzed"
            self.record_run_ledger("analyzer_failed", msg, 0, len(analyzed_fail))
            self.write_status("analyzer_failed", msg)
            return 1

        # 3. Organizer 阶段（单写者维护 _index.md）
        t_org = time.time()
        self.log.info("--- Organizer ---")
        org_tmpl = (c.repo_dir / "prompts" / "organizer.zh.md").read_text(encoding="utf-8")
        analyzer_touched = _diff_touched_md(c.kb_dir, baseline_fps, exclude_index=True)
        org_prompt = org_tmpl.replace("{mem_dir}", str(c.kb_dir))
        if analyzer_touched:
            rels = [os.path.relpath(str(p), str(c.kb_dir)) for p in analyzer_touched]
            org_prompt += (
                "\n\n本轮并发分析员新建/改动的笔记清单（请确保它们均已在 `_index.md` 收录且符合 ≤200 字节指针卡约束）：\n"
                + "\n".join(f"- {r}" for r in rels)
            )
        org_prompt += f"\n\n现在开始整理共享记忆目录 {c.kb_dir}。严禁修改知识库目录之外的任何文件。\n"

        rc_org, _ = self.run_llm_prompt(
            "organizer",
            c.organizer_model,
            c.organizer_max_budget_usd,
            org_prompt,
            job_idx=0,
            stream_to_log=True,
        )
        self.stage_sec["organize"] = max(0, int(time.time() - t_org))
        if rc_org != 0:
            self.log.error("ERROR: Organizer failed; keeping pending.json intact.")
            self.rollback_snapshot_if_taken()
            self.record_run_ledger(
                "organizer_failed", "organizer returned non-zero", len(analyzed_ok), len(analyzed_fail)
            )
            self.write_status("organizer_failed", "organizer returned non-zero")
            return 1

        # 3z. SIM 提案待闭环提醒（统一走 dream_sim）
        sim_open_count = 0
        if (c.kb_dir / "meta" / "sim-proposals.md").is_file():
            try:
                open_props = dream_sim.open_sim_proposals(c.kb_dir)
                sim_open_count = len(open_props)
                if open_props:
                    lines = [f"[SIM 提醒] 共 {sim_open_count} 条待闭环提案（accepted/proposed 但 actual_outcome 未回填）："]
                    for p in open_props:
                        lines.append(f"  - {p['id']} ({p['status']}): {p['title']}")
                    self.log.error("\n".join(lines))
            except Exception:
                sim_open_count = 0

        # 4. 硬闸门校验（deep + strict-layout）
        t_val = time.time()
        self.log.info("--- Validate (deep + strict-layout) ---")
        touched = _diff_touched_md(c.kb_dir, baseline_fps, exclude_index=False)
        idx_path = c.kb_dir / "_index.md"
        if idx_path.is_file() and idx_path not in touched:
            touched.append(idx_path)

        failed_files: List[str] = []
        for fpath in touched:
            rc_v, _, _ = self._run_proc(
                [
                    sys.executable,
                    str(c.script_dir / "validate.py"),
                    "--check",
                    "--mode",
                    "deep",
                    "--strict-layout",
                    "--root",
                    str(c.kb_dir),
                    "--file",
                    str(fpath),
                ],
                stream_to_log=True,
            )
            if rc_v != 0:
                failed_files.append(str(fpath))

        self.stage_sec["validate"] = max(0, int(time.time() - t_val))
        if failed_files:
            msg = "failed files: " + " ".join(failed_files)
            self.log.error(f"ERROR: Validation failed on {len(failed_files)} file(s): {' '.join(failed_files)}")
            self.rollback_snapshot_if_taken()
            self.record_run_ledger("validation_failed", msg, len(analyzed_ok), len(analyzed_fail), len(touched), sim_open_count)
            self.write_status("validation_failed", msg)
            return 1

        # 4.5. 治理闸门（军规保护 + 萎缩比例 + 遗失块抢救；违规自动回滚）
        t_gov = time.time()
        if gov.is_file():
            self.log.info(f"--- Governance check-diff (run_id={self.run_ts}, max_shrink_ratio={c.max_shrink_ratio}) ---")
            rc_g, _, _ = self._run_proc(
                [
                    sys.executable,
                    str(gov),
                    "--kb-dir",
                    str(c.kb_dir),
                    "check-diff",
                    "--run-id",
                    self.run_ts,
                    "--max-shrink-ratio",
                    c.max_shrink_ratio,
                    "--apply-salvage",
                ],
                stream_to_log=True,
            )
            self.stage_sec["govern"] = max(0, int(time.time() - t_gov))
            if rc_g != 0:
                self.log.error(f"ERROR: Governance check-diff blocked run {self.run_ts}; rolling back snapshot...")
                self.rollback_snapshot_if_taken()
                msg = f"governance check-diff blocked and rolled back run {self.run_ts}"
                self.record_run_ledger("governance_failed", msg, len(analyzed_ok), len(analyzed_fail), len(touched), sim_open_count)
                self.write_status("governance_failed", msg)
                return 1
        else:
            self.stage_sec["govern"] = max(0, int(time.time() - t_gov))

        # 5. 提交完成 + 重建索引 + 日志滚动 + 写账本与状态
        gate_cmd = ["/bin/bash", str(c.script_dir / "dream_gate.sh"), "mark-done"]
        if analyzed_fail:
            gate_cmd.extend(analyzed_ok)
        rc_md, _, _ = self._run_proc(gate_cmd, env={**c.env, "KB_DIR": str(c.kb_dir)}, stream_to_log=True)
        if rc_md != 0:
            self.log.error(f"ERROR: dream_gate.sh mark-done failed with rc={rc_md}")
            return rc_md

        if c.basic_memory_reindex and shutil.which("basic-memory", path=c.env.get("PATH")):
            rc_bm, _, _ = self._run_proc(["basic-memory", "reindex"], stream_to_log=True)
            if rc_bm != 0:
                self.log.error("WARN: basic-memory reindex returned non-zero")

        brain_py = c.script_dir / "dream_brain.py"
        recall_eval_summary: Optional[Dict[str, Any]] = None
        if brain_py.is_file():
            rc_br, _, _ = self._run_proc(
                [sys.executable, str(brain_py), "--kb-dir", str(c.kb_dir), "build", "--prune"],
                stream_to_log=True,
            )
            if rc_br != 0:
                self.log.error("WARN: dream_brain.py build returned non-zero")

            eval_path = c.dream_dir / "eval" / "recall.jsonl"
            if eval_path.is_file():
                rc_ev, ev_out, ev_err = self._run_proc(
                    [sys.executable, str(brain_py), "--kb-dir", str(c.kb_dir), "eval", "--json"],
                    stream_to_log=False,
                )
                if rc_ev != 0:
                    self.log.error(f"WARN: dream_brain.py eval returned rc={rc_ev}: {ev_err.strip()[:200]}")
                elif ev_out.strip():
                    try:
                        ev_data = json.loads(ev_out)
                        if isinstance(ev_data, dict) and int(ev_data.get("cases") or 0) > 0:
                            recall_eval_summary = {
                                "cases": int(ev_data["cases"]),
                                "hit_at_1": float(ev_data.get("hit_at_1", 0.0)),
                                "hit_at_3": float(ev_data.get("hit_at_3", 0.0)),
                                "hit_at_5": float(ev_data.get("hit_at_5", 0.0)),
                                "mrr": float(ev_data.get("mrr", 0.0)),
                            }
                            self.log.info(
                                f"Recall Eval ({recall_eval_summary['cases']} cases): "
                                f"Hit@1={recall_eval_summary['hit_at_1']:.3f} "
                                f"Hit@3={recall_eval_summary['hit_at_3']:.3f} "
                                f"MRR={recall_eval_summary['mrr']:.3f}"
                            )
                            # 仅与上一轮成功且未回滚运行的召回指标对比，退步超 0.05 发出非阻塞告警
                            for prev in dream_ledger.read_runs(c.kb_dir, limit=100):
                                if prev.get("status") not in dream_ledger.PRODUCTIVE_STATUSES or prev.get("rolled_back"):
                                    continue
                                pev = prev.get("recall_eval")
                                if isinstance(pev, dict) and "mrr" in pev:
                                    prev_mrr = _safe_float(pev.get("mrr"), 0.0)
                                    prev_h3 = _safe_float(pev.get("hit_at_3"), 0.0)
                                    if (prev_mrr - recall_eval_summary["mrr"]) > 0.05 or (
                                        prev_h3 - recall_eval_summary["hit_at_3"]
                                    ) > 0.05:
                                        self.log.error(
                                            f"[RECALL_EVAL WARN] recall metrics dropped vs {prev.get('run_id', '?')}: "
                                            f"MRR {prev_mrr:.3f} -> {recall_eval_summary['mrr']:.3f}, "
                                            f"Hit@3 {prev_h3:.3f} -> {recall_eval_summary['hit_at_3']:.3f}"
                                        )
                                    break
                    except Exception as exc:
                        self.log.error(f"WARN: dream_brain.py eval produced invalid JSON: {exc}")

        # 未引用且过期的 transcript 分级压缩 / 清理（受引用与 pending 严格保护）
        exp_py = c.script_dir / "export_sessions.py"
        if exp_py.is_file() and (c.transcript_compress_days > 0 or c.transcript_delete_days > 0):
            rc_gc, _, _ = self._run_proc(
                [
                    sys.executable,
                    str(exp_py),
                    "--kb-dir",
                    str(c.kb_dir),
                    "--gc-transcripts",
                    "--compress-days",
                    str(c.transcript_compress_days),
                    "--delete-days",
                    str(c.transcript_delete_days),
                ],
                stream_to_log=True,
            )
            if rc_gc != 0:
                self.log.error("WARN: transcript GC returned non-zero")

        # 清理 14 天前日志
        cutoff = time.time() - 14 * 86400
        for lp in c.logs_dir.glob("dream-*.log"):
            try:
                if lp.is_file() and lp.stat().st_mtime < cutoff:
                    lp.unlink()
            except OSError:
                pass

        dur = max(0, int(time.time() - self.run_start_ts))
        usage = self._collect_usage()
        extra: Dict[str, Any] = {
            "run_id": self.run_ts,
            "analyzed_ok": len(analyzed_ok),
            "analyzed_fail": len(analyzed_fail),
            "validated_files": len(touched),
            "log_file": str(self.log_file),
            "sim_open": sim_open_count,
            "duration_sec": dur,
        }
        if usage:
            extra["usage"] = usage
        if recall_eval_summary:
            extra["recall_eval"] = recall_eval_summary

        if not analyzed_fail:
            final_msg = f"distilled {len(analyzed_ok)} transcript(s), validated {len(touched)} file(s)"
            self.record_run_ledger(
                "success", final_msg, len(analyzed_ok), 0, len(touched), sim_open_count, recall_eval=recall_eval_summary
            )
            self.write_status("success", final_msg, extra)
        else:
            final_msg = f"ok={len(analyzed_ok)} fail={len(analyzed_fail)}, remaining kept in pending.json"
            self.record_run_ledger(
                "partial_success",
                final_msg,
                len(analyzed_ok),
                len(analyzed_fail),
                len(touched),
                sim_open_count,
                recall_eval=recall_eval_summary,
            )
            self.write_status("partial_success", final_msg, extra)

        self.log.info("=== Always-On Dream Complete ===")
        return 0


def parse_cli_args(argv: Sequence[str]) -> Tuple[Optional[Tuple[bool, bool, str]], int]:
    dry_run = False
    force = False
    mode = "run"
    for arg in argv:
        if arg == "--dry-run":
            dry_run = True
        elif arg == "--force":
            force = True
        elif arg == "--status":
            mode = "status"
        elif arg == "--reset-breaker":
            mode = "reset_breaker"
        elif arg in ("-h", "--help"):
            print(USAGE_TEXT)
            return None, 0
        else:
            print(f"未知参数: {arg}", file=sys.stderr)
            return None, 2
    return (dry_run, force, mode), 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parsed, rc = parse_cli_args(sys.argv[1:] if argv is None else argv)
    if parsed is None:
        return rc
    dry_run, force, mode = parsed
    cfg = RunConfig.from_env(dry_run=dry_run, force=force, mode=mode)
    orch = DreamOrchestrator(cfg=cfg)
    return orch.run()


if __name__ == "__main__":
    sys.exit(main())
