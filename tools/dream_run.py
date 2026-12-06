#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Always-On Dream orchestration state machine (Python 3.9+ stdlib-only)."""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import importlib
import io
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
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

# Preserve symlink dir (do not .resolve()) so fake_tools stubs stay isolated
_ENV_SCRIPT_DIR = (os.environ.get("DREAM_SCRIPT_DIR") or "").strip()
SCRIPT_DIR = Path(_ENV_SCRIPT_DIR) if _ENV_SCRIPT_DIR else Path(os.path.abspath(__file__)).parent
REPO_DIR = SCRIPT_DIR.parent
_REAL_TOOLS_DIR = Path(__file__).resolve().parent
for _p in (str(SCRIPT_DIR), str(_REAL_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dream_config  # noqa: E402
import dream_io  # noqa: E402
import dream_ledger  # noqa: E402
import dream_sim  # noqa: E402
import dream_store  # noqa: E402

ALL_EXPORT_SOURCES = ("alma", "claude", "codex", "antigravity", "kimi", "dsh", "zcode", "cursor")
PREFLIGHT_PROBE_MARKER = "AGENT_DREAM_PREFLIGHT_PROBE"
PREFLIGHT_PROBE_PROMPT = f"{PREFLIGHT_PROBE_MARKER}: reply with exactly OK and nothing else."
USAGE_TEXT = (
    "dream_always_on.sh — Always-On 零消耗待机 + 阈值/定时唤醒 Dream 执行器。\n"
    "用法：\n"
    "  dream_always_on.sh                        # 正常唤醒（预检 -> 导出 -> 蒸馏 -> 校验 -> mark-done -> reindex）\n"
    "  dream_always_on.sh --dry-run              # 零 token 预检，只输出 WOULD_RUN / IDLE，不写文件\n"
    "  dream_always_on.sh --force                # 跳过 MIN_HOURS 间隔限制，但保留锁、阈值与预算上限\n"
    "  dream_always_on.sh --status               # 查看上次自动运行状态、pending 队列、隔离区、熔断与 launchd 状态\n"
    "  dream_always_on.sh --reset-breaker        # 手动重置连续失败熔断器并清零失败计数\n"
    "  dream_always_on.sh --preview-compiler [=file]  # 无损影子试跑编译器模式（只读提取 + 彩色 Diff 预览，不写盘不改 pending）"
)
_parse_env_file_fallback = dream_config.parse_env_file


def _load_merged_env(kb_dir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    if not env.get("DREAM_ENV_LOADED"):
        for k, v in _parse_env_file_fallback(kb_dir / ".dream" / "always-on.env", env=env).items():
            env.setdefault(k, v)
    for k, v in dream_config.DEFAULTS.items():
        if not env.get(k):
            env[k] = v
    return env


def _snapshot_md_fingerprints(kb_dir: Path) -> Dict[Path, Tuple[int, int, str]]:
    out: Dict[Path, Tuple[int, int, str]] = {}
    for root, dirs, files in os.walk(kb_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in files:
            if fn.startswith(".") or not fn.lower().endswith(".md"):
                continue
            p = Path(root) / fn
            with contextlib.suppress(OSError):
                st = p.stat()
                out[p] = (st.st_mtime_ns, st.st_size, dream_io.sha256_bytes(p.read_bytes()))
    return out


def _diff_touched_md(kb_dir: Path, baseline: Dict[Path, Tuple[int, int, str]], exclude_index: bool = False) -> List[Path]:
    idx_path = kb_dir / "_index.md"
    return sorted(
        p for p, fp in _snapshot_md_fingerprints(kb_dir).items()
        if not (exclude_index and p == idx_path) and (p not in baseline or baseline[p][2] != fp[2] or baseline[p][0] != fp[0])
    )


def _load_pending_list(dream_dir: Path, *, readonly: bool = True) -> List[str]:
    data = dream_store.load_pending(dream_dir.parent, readonly=readonly)
    return [str(x).strip() for x in data if str(x).strip()] if isinstance(data, list) else []


def _budget_is_nonzero(budget: str) -> bool:
    s = (budget or "").strip()
    if not s: return False
    try: return float(s) > 0.0
    except ValueError: return s not in ("0", "0.0", "0.00")


def _read_project_hint(tpath: Path) -> str:
    with contextlib.suppress(OSError):
        with tpath.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(25):
                ln = fh.readline()
                if not ln: break
                if ln.startswith("PROJECT_HINT:"):
                    return ln.split(":", 1)[1].strip() or "general"
    return "general"


def _kill_proc_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        with contextlib.suppress(OSError):
            proc.kill() if sig == signal.SIGKILL else proc.terminate()


@dataclass
class RunConfig:
    kb_dir: Path
    script_dir: Path
    repo_dir: Path
    env: Dict[str, str]
    dry_run: bool = False
    force: bool = False
    mode: str = "run"
    preview_transcript: str = ""
    dream_sources: str = ""
    min_hours: str = "20"
    min_idle_minutes: str = "30"
    max_lookback_days: str = "7"
    min_new_sessions: int = 1
    min_new_tokens: int = 1500
    max_sessions: str = "6"
    max_est_tokens: str = "100000"
    max_single_session_tokens: str = "25000"
    max_bytes: str = "120000"
    dream_runner: str = "auto"
    distill_mode: str = "legacy"
    analyzer_runner: str = "auto"
    organizer_runner: str = "auto"
    analyzer_model: str = ""
    organizer_model: str = ""
    http_url: str = "http://127.0.0.1:3425/v1/chat/completions"
    http_key: str = ""
    http_max_turns: int = 36
    analyzer_max_budget_usd: str = "10.00"
    organizer_max_budget_usd: str = "10.00"
    analyzer_timeout_sec: int = 900
    organizer_timeout_sec: int = 900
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
        cls, dry_run: bool = False, force: bool = False, mode: str = "run",
        script_dir: Path = SCRIPT_DIR, preview_transcript: str = "",
    ) -> "RunConfig":
        kb_dir = dream_config.resolve_kb_dir()
        env, d = _load_merged_env(kb_dir), dream_config.DEFAULTS
        g = lambda k, dv="": env[k] if env.get(k) else dv
        gi = lambda k, dv, lo=0: max(lo, dream_io.safe_int(g(k, d.get(k, str(dv))), dv))
        dr, ep = g("DREAM_RUNNER", "auto"), g("DREAM_EMBED_PROVIDER", "off")
        eurl = g("DREAM_EMBED_URL", "https://api.openai.com/v1/embeddings" if ep == "openai" else "http://127.0.0.1:11434/api/embed")
        child_env = {k: v for k, v in env.items() if k != "DREAM_HTTP_KEY"}
        child_env.update({"KB_DIR": str(kb_dir), "DREAM_EMBED_PROVIDER": ep, "DREAM_EMBED_MODEL": g("DREAM_EMBED_MODEL", "bge-m3"), "DREAM_EMBED_URL": eurl, "DREAM_EMBED_API_KEY": g("DREAM_EMBED_API_KEY", ""), "DREAM_EMBED_TIMEOUT_MS": g("DREAM_EMBED_TIMEOUT_MS", "150")})
        return cls(
            kb_dir=kb_dir, script_dir=script_dir, repo_dir=script_dir.parent, env=child_env, dry_run=dry_run, force=force, mode=mode, preview_transcript=preview_transcript,
            dream_sources=g("DREAM_SOURCES", d["DREAM_SOURCES"]), min_hours=g("MIN_HOURS", d["MIN_HOURS"]),
            min_idle_minutes=g("MIN_IDLE_MINUTES", d["MIN_IDLE_MINUTES"]), max_lookback_days=g("MAX_LOOKBACK_DAYS", d["MAX_LOOKBACK_DAYS"]),
            min_new_sessions=gi("MIN_NEW_SESSIONS", 1), min_new_tokens=gi("MIN_NEW_TOKENS", 1500),
            max_sessions=g("MAX_SESSIONS", d["MAX_SESSIONS"]), max_est_tokens=g("MAX_EST_TOKENS", d["MAX_EST_TOKENS"]),
            max_single_session_tokens=g("MAX_SINGLE_SESSION_TOKENS", d["MAX_SINGLE_SESSION_TOKENS"]), max_bytes=g("MAX_BYTES", d["MAX_BYTES"]),
            dream_runner=dr, distill_mode=g("DREAM_DISTILL_MODE", "legacy").strip().lower(),
            analyzer_runner=g("ANALYZER_RUNNER", dr), organizer_runner=g("ORGANIZER_RUNNER", dr),
            analyzer_model=env.get("ANALYZER_MODEL") or "", organizer_model=env.get("ORGANIZER_MODEL") or "",
            http_url=g("DREAM_HTTP_URL", "http://127.0.0.1:3425/v1/chat/completions"), http_key=env.get("DREAM_HTTP_KEY") or "",
            http_max_turns=gi("DREAM_HTTP_MAX_TURNS", 36, 1),
            analyzer_max_budget_usd=g("ANALYZER_MAX_BUDGET_USD", "10.00"), organizer_max_budget_usd=g("ORGANIZER_MAX_BUDGET_USD", "10.00"),
            analyzer_timeout_sec=gi("ANALYZER_TIMEOUT_SEC", 900, 1), organizer_timeout_sec=gi("ORGANIZER_TIMEOUT_SEC", 900, 1),
            analyzer_concurrency=gi("ANALYZER_CONCURRENCY", 2, 1), max_consecutive_failures=gi("MAX_CONSECUTIVE_FAILURES", 5),
            max_shrink_ratio=g("MAX_SHRINK_RATIO", "0.25"), dream_notify=g("DREAM_NOTIFY", "1") == "1",
            preflight_models=g("DREAM_PREFLIGHT_MODELS", "1") == "1", preflight_timeout_sec=gi("DREAM_PREFLIGHT_TIMEOUT_SEC", 90, 1),
            preflight_budget_usd=g("DREAM_PREFLIGHT_BUDGET_USD", "0.50"), heartbeat_thread=env.get("HEARTBEAT_THREAD") or "",
            embed_provider=ep, embed_model=child_env["DREAM_EMBED_MODEL"], embed_url=eurl,
            embed_api_key=child_env["DREAM_EMBED_API_KEY"], embed_timeout_ms=child_env["DREAM_EMBED_TIMEOUT_MS"],
            basic_memory_reindex=g("DREAM_BASIC_MEMORY_REINDEX", "0").strip().lower() in ("1", "true", "on", "yes"),
            transcript_compress_days=gi("TRANSCRIPT_COMPRESS_DAYS", 30), transcript_delete_days=gi("TRANSCRIPT_DELETE_DAYS", 90),
        )

    @property
    def dream_dir(self) -> Path: return self.kb_dir / ".dream"
    @property
    def logs_dir(self) -> Path: return self.dream_dir / "logs"
    @property
    def lock_dir(self) -> Path: return self.dream_dir / ".run.lock"
    @property
    def status_file(self) -> Path: return self.dream_dir / dream_ledger.STATUS_FILENAME
    @property
    def env_file(self) -> Path: return self.dream_dir / "always-on.env"

    def local_sources(self) -> str:
        enabled = {s.strip() for s in self.dream_sources.split(",") if s.strip()}
        return ",".join(s for s in ALL_EXPORT_SOURCES if s in enabled)

    def export_common_args(self, local_sources: str) -> List[str]:
        return ["--kb-dir", str(self.kb_dir), "--sources", local_sources, "--min-idle-minutes", self.min_idle_minutes,
                "--max-lookback-days", self.max_lookback_days, "--max-sessions", self.max_sessions,
                "--max-est-tokens", self.max_est_tokens, "--max-single-session-tokens", self.max_single_session_tokens, "--max-bytes", self.max_bytes]


class RunLogger:
    def __init__(self, log_path: Optional[Path] = None) -> None:
        self._lock, self._fh = threading.Lock(), None
        if log_path is not None: self.open_log(log_path)

    def open_log(self, log_path: Path) -> None:
        with self._lock:
            if self._fh is not None: self._fh.close()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = log_path.open("a", encoding="utf-8")

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                with contextlib.suppress(OSError):
                    self._fh.flush()
                    self._fh.close()
                self._fh = None

    def info(self, msg: str) -> None: self.raw(msg + "\n", err=False)
    def error(self, msg: str) -> None: self.raw(msg + "\n", err=True)

    def raw(self, text: str, err: bool = False) -> None:
        if not text: return
        with self._lock:
            stream = sys.stderr if err else sys.stdout
            stream.write(text)
            stream.flush()
            if self._fh is not None:
                self._fh.write(text)
                self._fh.flush()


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
    stage_sec: Dict[str, int] = field(default_factory=lambda: {"preflight": 0, "analyze": 0, "organize": 0, "validate": 0, "govern": 0})
    _last_analyzer_outputs: Dict[str, str] = field(default_factory=dict, repr=False)
    _procs_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _active_procs: Set[subprocess.Popen] = field(default_factory=set, repr=False)

    def write_status(self, status: str, message: str, extra: Optional[Dict[str, Any]] = None) -> None:
        newly = dream_ledger.write_status(self.cfg.status_file, status, message, extra=extra or {}, max_failures=self.cfg.max_consecutive_failures)
        if newly and self.cfg.dream_notify and platform.system() == "Darwin" and shutil.which("osascript", path=self.cfg.env.get("PATH")):
            with contextlib.suppress(OSError):
                subprocess.Popen(
                    ["osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "agent-dream"',
                     "-e", "end run", "--", f"Circuit breaker opened after {status}. Fix root cause then run --reset-breaker."],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=self.cfg.env, start_new_session=True,
                )

    def record_run_ledger(
        self, status: str, message: str, analyzed_ok: int = 0, analyzed_fail: int = 0,
        validated_files: int = 0, sim_open: int = 0, recall_eval: Optional[Dict[str, Any]] = None,
        compiler: Optional[Dict[str, Any]] = None,
    ) -> None:
        rec: Dict[str, Any] = {
            "run_id": self.run_ts, "status": status, "message": message,
            "duration_sec": max(0, int(time.time() - self.run_start_ts)) if self.run_start_ts else 0,
            "analyzer": {"runner": self.runner_analyzer, "model": self.cfg.analyzer_model},
            "organizer": {"runner": self.runner_organizer, "model": self.cfg.organizer_model},
            "analyzed_ok": analyzed_ok, "analyzed_fail": analyzed_fail, "validated_files": validated_files,
            "rolled_back": self.rolled_back, "sim_open": sim_open,
            "log_file": str(self.log_file) if self.log_file else "", "stage_sec": dict(self.stage_sec),
        }
        usage = self._collect_usage()
        if usage: rec["usage"] = usage
        if recall_eval: rec["recall_eval"] = recall_eval
        if compiler is not None: rec["compiler"] = compiler
        with contextlib.suppress(Exception):
            dream_ledger.append_run(self.cfg.kb_dir, rec)

    def _collect_usage(self) -> Dict[str, Any]:
        return dream_ledger.aggregate_usage_files(sorted(self.run_tmp_dir.glob("usage-*.json"))) if (self.run_tmp_dir and self.run_tmp_dir.is_dir()) else {}

    def _abort_stage(
        self, status: str, msg: str, log_msg: str = "", *,
        analyzed_ok: int = 0, analyzed_fail: int = 0, validated_files: int = 0, sim_open: int = 0,
        compiler: Optional[Dict[str, Any]] = None,
    ) -> int:
        if log_msg: self.log.error(log_msg)
        self.rollback_snapshot_if_taken()
        self.record_run_ledger(status, msg, analyzed_ok, analyzed_fail, validated_files, sim_open, compiler=compiler)
        self.write_status(status, msg, extra={"compiler": compiler} if compiler is not None else None)
        return 1

    # ---- Sibling in-process & subprocess execution ----
    def _is_real_tool(self, name: str) -> bool:
        try:
            p = self.cfg.script_dir / name
            return self.cfg.script_dir.resolve() == _REAL_TOOLS_DIR and p.is_file() and p.resolve() == (_REAL_TOOLS_DIR / name).resolve()
        except OSError:
            return False

    def _run_py_tool(
        self, script_name: str, args: Sequence[str], *, env: Optional[Dict[str, str]] = None, stream_to_log: bool = True
    ) -> Tuple[int, str, str]:
        if not self._is_real_tool(script_name):
            return self._run_proc([sys.executable, str(self.cfg.script_dir / script_name), *args], env=env, stream_to_log=stream_to_log)
        run_env, mod = (self.cfg.env if env is None else env), importlib.import_module(Path(script_name).stem)
        out_buf, err_buf, saved = io.StringIO(), io.StringIO(), {}
        for k, v in run_env.items():
            if os.environ.get(k) != v: saved[k], os.environ[k] = os.environ.get(k), v
        for k in list(os.environ):
            if k not in run_env: saved[k] = os.environ.pop(k)
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                try:
                    rc_raw = mod.main(list(args))
                    rc = 0 if rc_raw is None else int(rc_raw)
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
                except Exception:
                    import traceback
                    traceback.print_exc(file=err_buf)
                    rc = 1
        finally:
            for k, old_v in saved.items():
                if old_v is None: os.environ.pop(k, None)
                else: os.environ[k] = old_v
        out, err = out_buf.getvalue(), err_buf.getvalue()
        if stream_to_log:
            self.log.raw(out, err=False)
            self.log.raw(err, err=True)
        return rc, out, err

    def _terminate_active_procs(self) -> None:
        with self._procs_lock:
            procs = list(self._active_procs)
        for p in procs: _kill_proc_group(p, signal.SIGTERM)
        deadline = time.monotonic() + 0.5
        for p in procs:
            try: p.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired: _kill_proc_group(p, signal.SIGKILL)

    def _run_proc(
        self, cmd: Sequence[str], *, cwd: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
        input_text: Optional[str] = None, timeout: Optional[float] = None, stream_to_log: bool = True,
    ) -> Tuple[int, str, str]:
        try:
            proc = subprocess.Popen(
                list(cmd), cwd=str(cwd) if cwd else None, env=self.cfg.env if env is None else env,
                stdin=subprocess.PIPE if input_text is not None else None,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT if stream_to_log else subprocess.PIPE,
                text=True, errors="replace", bufsize=1 if stream_to_log else -1, start_new_session=True,
            )
        except OSError as exc:
            msg = f"ERROR: failed to execute {cmd[0]}: {exc}\n"
            if stream_to_log: self.log.raw(msg, err=True)
            return 127, "", msg

        with self._procs_lock:
            self._active_procs.add(proc)
        try:
            if not stream_to_log:
                try:
                    out, err = proc.communicate(input=input_text, timeout=timeout)
                    return proc.returncode, out or "", err or ""
                except subprocess.TimeoutExpired:
                    _kill_proc_group(proc, signal.SIGTERM)
                    try: out, err = proc.communicate(timeout=0.3)
                    except subprocess.TimeoutExpired:
                        _kill_proc_group(proc, signal.SIGKILL)
                        out, err = proc.communicate()
                    return 124, out or "", (err or "") + f"\nERROR: command timed out after {timeout}s\n"
            timed_out, timer, writer = [False], None, None
            if timeout is not None:
                def _on_tmo() -> None:
                    timed_out[0] = True
                    _kill_proc_group(proc, signal.SIGTERM)
                    try: proc.wait(timeout=0.2)
                    except subprocess.TimeoutExpired: _kill_proc_group(proc, signal.SIGKILL)
                timer = threading.Timer(timeout, _on_tmo)
                timer.daemon = True
                timer.start()
            if input_text is not None and proc.stdin is not None:
                def _feed(fh: Any, data: str) -> None:
                    with contextlib.suppress(OSError): fh.write(data)
                    with contextlib.suppress(OSError): fh.close()
                writer = threading.Thread(target=_feed, args=(proc.stdin, input_text), daemon=True)
                writer.start()
            chunks: List[str] = []
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    chunks.append(line)
                    self.log.raw(line, err=False)
            finally:
                with contextlib.suppress(OSError):
                    if proc.stdout: proc.stdout.close()
                if writer: writer.join(timeout=2.0)
                rc = proc.wait()
                if timer: timer.cancel()
            err = f"\nERROR: command timed out after {timeout}s\n" if timed_out[0] else ""
            if err: self.log.raw(err, err=True); rc = 124
            return rc, "".join(chunks), err
        finally:
            with self._procs_lock: self._active_procs.discard(proc)

    def _lock_state(self) -> Tuple[bool, int]:
        ldir = self.cfg.lock_dir
        if not ldir.is_dir(): return False, 0
        pid = 0
        with contextlib.suppress(OSError): pid = dream_io.safe_int((ldir / "pid").read_text(encoding="utf-8").strip(), 0)
        if pid > 0: return dream_io.pid_alive(pid), pid
        try: return (time.time() - ldir.stat().st_mtime) < 5.0, 0
        except OSError: return False, 0

    def acquire_lock(self, quiet: bool = False) -> bool:
        ldir = self.cfg.lock_dir
        for attempt in range(2):
            try:
                os.mkdir(ldir); (ldir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
                self.lock_owned = True
                return True
            except FileExistsError:
                if attempt > 0: break
            active, old_pid = self._lock_state()
            if active:
                if not quiet: self.log.info(f"SKIP lock-held (pid={old_pid})" if old_pid > 0 else "SKIP lock-held (race)")
                return False
            stale_tmp = ldir.with_name(f".run.lock.stale.{os.getpid()}.{int(time.time() * 1000)}")
            try: os.rename(ldir, stale_tmp)
            except OSError: break
            shutil.rmtree(stale_tmp, ignore_errors=True)
        if not quiet: self.log.info("SKIP lock-held (race)")
        return False

    def release_lock(self) -> None:
        if self.lock_owned: shutil.rmtree(self.cfg.lock_dir, ignore_errors=True); self.lock_owned = False

    def cleanup_resources(self) -> None:
        if self.run_tmp_dir and self.run_tmp_dir.exists(): shutil.rmtree(self.run_tmp_dir, ignore_errors=True)
        self.release_lock(); self.log.close()

    # ---- Runner resolution & command builder ----
    def resolve_runner(self, role: str) -> str:
        want, path_val = (self.cfg.analyzer_runner if role == "analyzer" else self.cfg.organizer_runner), self.cfg.env.get("PATH")
        if want != "auto":
            return "http" if want == "http" else (want if shutil.which(want, path=path_val) else "")
        return next((c for c in ("claude", "codex", "kimi") if shutil.which(c, path=path_val)), "")

    def runner_for_role(self, role: str) -> str:
        return self.runner_organizer if role == "organizer" else self.runner_analyzer

    def _build_http_cmd(self, model: str, timeout_sec: int, extra_args: Sequence[str]) -> Tuple[List[str], Dict[str, str]]:
        return (
            [sys.executable, str(self.cfg.script_dir / "dream_http_chat.py"), "--url", self.cfg.http_url, "--model", model, "--timeout", str(timeout_sec), *extra_args],
            {**self.cfg.env, "DREAM_HTTP_KEY": self.cfg.http_key},
        )

    def _build_runner_cmd(
        self, role: str, model: str, budget: str, prompt_text: str, *, probe: bool = False, job_idx: int = 0, read_only: bool = False
    ) -> Tuple[Optional[List[str]], Optional[Path], Dict[str, str], Optional[str], float, Optional[str]]:
        runner, env = self.runner_for_role(role), dict(self.cfg.env)
        is_ro = read_only or (not probe and role == "analyzer" and self.cfg.distill_mode == "compiler")
        tmo = float(self.cfg.preflight_timeout_sec if probe else (self.cfg.organizer_timeout_sec if role == "organizer" else self.cfg.analyzer_timeout_sec))
        if runner == "claude":
            if probe:
                cl_mode = ["--output-format", "text"]
            elif is_ro:
                cl_mode = ["--allowed-tools", "Read,Glob,Grep", "--add-dir", str(self.cfg.kb_dir)]
            else:
                cl_mode = ["--permission-mode", "acceptEdits", "--allowed-tools", "Read,Edit,Write,Glob,Grep", "--add-dir", str(self.cfg.kb_dir)]
            cmd = ["claude", "-p", "--no-session-persistence"] + cl_mode + (["--max-budget-usd", budget] if _budget_is_nonzero(budget) else []) + (["--model", model] if model else [])
            env["AGENT_DREAM_NO_HOOK"] = "1"
            return cmd, (None if probe else self.cfg.kb_dir), env, prompt_text, tmo, None
        if runner == "codex":
            cmd = ["codex", "exec"] + ([] if probe else ["-C", str(self.cfg.kb_dir)]) + ["--skip-git-repo-check", "-s", "read-only" if (probe or is_ro) else "workspace-write"] + (["-m", model] if model else []) + ["-"]
            return cmd, None, env, prompt_text, tmo, None
        if runner == "kimi":
            cmd = ["kimi", "-y"] + ([] if probe else ["--add-dir", str(self.cfg.kb_dir)]) + (["-m", model] if model else [])
            return cmd, self.cfg.kb_dir, env, prompt_text, tmo, None
        if runner == "http":
            if not model: return None, None, env, None, tmo, "http runner requires model"
            extra = ["--probe-tools"] if probe else ["--kb-dir", str(self.cfg.kb_dir), "--max-turns", str(self.cfg.http_max_turns)]
            if not probe and is_ro:
                extra.append("--read-only")
            if not probe and self.run_tmp_dir and self.run_tmp_dir.is_dir():
                extra += ["--usage-file", str(self.run_tmp_dir / f"usage-{role}-{job_idx}-{os.getpid()}.json")]
            cmd, http_env = self._build_http_cmd(model, int(tmo), extra)
            return cmd, None, http_env, prompt_text, tmo + 5.0, None
        return None, None, env, None, tmo, f"ERROR: unsupported runner '{runner}' for role {role}"

    # ---- Stale snapshot cleanup (C3) & pending sanitization (H9) ----
    def cleanup_stale_snapshots(self, i_hold_lock: bool = False) -> None:
        if not (self.cfg.script_dir / "dream_governance.py").is_file(): return
        def _query() -> List[str]:
            rc, out, _ = self._run_py_tool("dream_governance.py", ["--kb-dir", str(self.cfg.kb_dir), "stale-active"], stream_to_log=False)
            return [s.strip() for s in out.splitlines() if s.strip()] if rc == 0 else []
        def _undo_all(ids: Sequence[str]) -> None:
            self.log.info("--- Stale snapshot cleanup (interrupted previous run) ---")
            cleanup_log = self.cfg.logs_dir / "stale-cleanup.log"
            for sr in ids:
                self.log.info(f"stale active snapshot from an interrupted run: run_id={sr} (rolling back)")
                with contextlib.suppress(OSError):
                    with cleanup_log.open("a", encoding="utf-8") as fh:
                        fh.write(f"{datetime.datetime.now().astimezone().strftime('%Y-%m-%dT%H:%M:%S%z')} stale-cleanup run_id={sr}\n")
                if self._run_py_tool("dream_governance.py", ["--kb-dir", str(self.cfg.kb_dir), "undo", "--run-id", sr, "--force"], stream_to_log=True)[0] != 0:
                    self.log.error(f"WARN: stale rollback failed for {sr}; continuing (manual 'dream_gate.sh undo {sr}' may be needed)")
        stale_ids = _query()
        if not stale_ids: return
        if i_hold_lock:
            _undo_all(stale_ids)
            return
        if not self.acquire_lock(quiet=True):
            self.log.info("stale snapshot(s) present but lock held; deferring cleanup to the running process: " + " ".join(stale_ids))
            return
        try:
            stale_ids = _query()
            if stale_ids: _undo_all(stale_ids)
        finally:
            self.release_lock()

    def rollback_snapshot_if_taken(self) -> None:
        if self.snapshot_taken and (self.cfg.script_dir / "dream_governance.py").is_file():
            self.log.error(f"Rolling back governance snapshot (run_id={self.run_ts})...")
            self._run_py_tool("dream_governance.py", ["--kb-dir", str(self.cfg.kb_dir), "undo", "--run-id", self.run_ts, "--force"], stream_to_log=True)
            self.snapshot_taken, self.rolled_back = False, True

    def _sanitize_pending(self, *, prune_disk: bool = False) -> List[str]:
        raw, tr_dir = _load_pending_list(self.cfg.dream_dir), (self.cfg.dream_dir / "transcripts").resolve()
        valid, seen = [], set()
        for fn in raw:
            if not fn or "/" in fn or "\\" in fn or "\x00" in fn or fn in (".", "..") or fn.startswith(".") or Path(fn).name != fn:
                self.log.info(f"WARN: invalid pending transcript entry rejected and pruned: {fn!r}")
                continue
            tpath = self.cfg.dream_dir / "transcripts" / fn
            if not dream_io.is_within(tpath, tr_dir):
                self.log.info(f"WARN: pending transcript escapes transcripts/ and pruned: {fn!r}")
            elif not tpath.is_file():
                self.log.info(f"WARN: pending transcript missing on disk, pruning: {tpath}")
            elif fn not in seen:
                seen.add(fn)
                valid.append(fn)
        if prune_disk and valid != raw:
            try: dream_store.save_pending(self.cfg.kb_dir, valid)
            except (OSError, dream_store.sqlite3.Error) as exc: self.log.error(f"WARN: failed to rewrite pruned pending queue: {exc}")
        return valid

    # ---- Mode: --status & --reset-breaker ----
    def cmd_status(self) -> int:
        c = self.cfg
        print(f"=== agent-dream Always-On Status ===\nKB_DIR:   {c.kb_dir}\nREPO_DIR: {c.repo_dir}\nENV_FILE: {c.env_file} ({'present' if c.env_file.is_file() else 'default'})")
        print(f"ANALYZER: {c.analyzer_runner}/{c.analyzer_model or '<default>'}   ORGANIZER: {c.organizer_runner}/{c.organizer_model or '<default>'}   DISTILL: {c.distill_mode}")
        if "http" in (c.analyzer_runner, c.organizer_runner):
            print(f"HTTP:     {c.http_url} (key={'set' if c.http_key else 'none'}, max_turns={c.http_max_turns})")
        print(f"PREFLIGHT: on (timeout={c.preflight_timeout_sec}s budget=${c.preflight_budget_usd})" if c.preflight_models else "PREFLIGHT: off")
        pid_s = "?"
        if c.lock_dir.is_dir():
            with contextlib.suppress(OSError): pid_s = (c.lock_dir / "pid").read_text(encoding="utf-8").strip() or "?"
        print(f"LOCK:     ACTIVE (pid={pid_s})" if c.lock_dir.is_dir() else "LOCK:     free")
        raw_st = dream_store.load_status(c.kb_dir, readonly=True)
        data = raw_st if isinstance(raw_st, dict) and raw_st else None
        consec = dream_io.safe_int(data.get("consecutive_failures", 0), 0) if data else 0
        print(f"BREAKER: {'open' if (data and data.get('circuit_open')) else 'closed'} (consecutive_failures={consec}/{c.max_consecutive_failures})")
        if data and isinstance(data.get("last_success"), dict):
            ls = data["last_success"]
            dur = f" {ls['duration_sec']}s" if ls.get("duration_sec") is not None else ""
            print(f"LAST_OK:  {ls.get('timestamp', '?')} ({ls.get('status', 'success')}{dur}) — {ls.get('message', '')}")
        print(f"pending: {len(_load_pending_list(c.dream_dir, readonly=True))} file(s)")
        if data and isinstance(data.get("compiler"), dict):
            cs = data["compiler"]
            cd = data.get("compiler_detail") if isinstance(data.get("compiler_detail"), dict) else {}
            rsum = ""
            if cd.get("reason_counts"):
                with contextlib.suppress(Exception):
                    import dream_compiler as _dc
                    rsum = _dc.format_reason_summary(cd["reason_counts"])
            print(f"COMPILER: applied={cs.get('applied', 0)} quarantined={cs.get('quarantined', 0)}" + (f" [{rsum}]" if rsum else ""))
        with contextlib.suppress(Exception):
            import dream_compiler as _dc
            qinv = _dc.list_quarantine(c.kb_dir, limit=5)
            if qinv["total_items"] > 0:
                qsum = _dc.format_reason_summary(qinv.get("reason_counts") or {})
                print(f"QUARANTINE: {qinv['total_items']} item(s) across {qinv['runs_count']} run(s)" + (f" [{qsum}]" if qsum else "") + " — run 'dream_gate.sh quarantine list'")
            elif c.distill_mode == "compiler":
                print("QUARANTINE: clean (0 items)")
        if c.status_file.is_file():
            st_raw = c.status_file.read_text(encoding="utf-8", errors="replace")
            print("--- last-auto-run.json ---"); sys.stdout.write(st_raw + ("" if not st_raw or st_raw.endswith("\n") else "\n"))
        elif data:
            print("--- last-auto-run (runtime.db) ---"); print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print("last-auto-run: (none yet)")
        if data and data.get("status") == "model_unavailable" and isinstance(data.get("model_probe"), dict):
            probe = data["model_probe"]; bad = [k for k, v in probe.items() if v != "ok"]
            print("MODEL_PROBE: " + ", ".join(f"{k}={v}" for k, v in probe.items()) + ("  <-- FAILED: " + ", ".join(bad) if bad else ""))
        if shutil.which("launchctl", path=c.env.get("PATH")):
            print("--- launchd ---")
            rc, out, _ = self._run_proc(["launchctl", "print", f"gui/{os.getuid()}/com.agent-dream.always-on"], stream_to_log=False)
            matched = [ln for ln in out.splitlines() if any(t in ln for t in ("state =", "last exit code", "path ="))][:6] if rc == 0 else []
            print("\n".join(matched) if matched else "not loaded")
        return 0

    def cmd_reset_breaker(self) -> int:
        self.write_status("breaker_reset", "circuit breaker reset manually"); print("BREAKER_RESET consecutive_failures=0 circuit_open=false"); return 0

    def cmd_preview_compiler(self) -> int:
        """Non-destructive shadow preview of compiler mode (read-only extract + unified diff, zero disk writes)."""
        import dream_compiler

        c = self.cfg
        c.distill_mode = "compiler"
        tr_dir = (c.dream_dir / "transcripts").resolve()
        if c.preview_transcript:
            fn = c.preview_transcript.strip()
            if not fn or "/" in fn or "\\" in fn or "\x00" in fn or fn in (".", "..") or fn.startswith(".") or Path(fn).name != fn:
                print(f"ERROR: invalid transcript filename: {fn!r}", file=sys.stderr)
                return 2
            tpath = c.dream_dir / "transcripts" / fn
            if not dream_io.is_within(tpath, tr_dir) or not tpath.is_file():
                print(f"ERROR: transcript not found under {tr_dir}: {fn}", file=sys.stderr)
                return 2
            targets = [fn]
        else:
            targets = self._sanitize_pending(prune_disk=False)
            if not targets:
                print("没有待处理的 pending transcript 可预览。")
                print("提示：可先运行 `dream_gate.sh export` 导出新会话，或使用 `dream_always_on.sh --preview-compiler=<文件名>` 指定已有 transcript 试跑。")
                return 0
        self.runner_analyzer = self.resolve_runner("analyzer")
        if self.runner_analyzer in ("none", "invalid"):
            print("ERROR: 未检测到可用 runner（请安装 claude/codex/kimi 或配置 DREAM_RUNNER=http）", file=sys.stderr)
            return 1
        if self.runner_analyzer == "http" and not c.analyzer_model:
            print("ERROR: http runner 需要设置 ANALYZER_MODEL", file=sys.stderr)
            return 1
        use_color = sys.stdout.isatty()
        print(f"=== Compiler Shadow Preview (read-only, 0 disk writes) ===")
        print(f"KB_DIR={c.kb_dir} | runner={self.runner_analyzer}/{c.analyzer_model or '<default>'} | transcripts={len(targets)}")
        analyzed_ok, analyzed_fail = self._stage_analyze(targets)
        if not analyzed_ok:
            print(f"ERROR: Extractor failed on all {len(targets)} transcript(s): {', '.join(analyzed_fail)}", file=sys.stderr)
            return 1
        preview_rid = "preview-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        max_shrink = dream_io.safe_float(c.max_shrink_ratio, 0.25)
        any_valid = False
        for fn in analyzed_ok:
            raw_out = self._last_analyzer_outputs.get(fn, "")
            batch, err = dream_compiler.extract_patch_batch(raw_out)
            print(f"\n--- Transcript: {fn} ---")
            if batch is None:
                print(f"ERROR: PatchBatch parse failed: {err}", file=sys.stderr)
                continue
            any_valid = True
            rep = dream_compiler.compile_patch_batch(
                c.kb_dir, batch, preview_rid, max_shrink_ratio=max_shrink,
                dry_run=True, include_diff=True, write_quarantine=False,
            )
            print(dream_compiler.format_compile_report({**rep, "dry_run": True}, color=use_color, show_diff=True))
        if not any_valid:
            return 1
        print("\n提示：以上为只读预览，未修改任何知识库文件或 pending 队列。")
        print("确认效果后，可在 always-on.env 设置 DREAM_DISTILL_MODE=compiler 或在 Dashboard「蒸馏配置」一键切换。")
        return 0

    def probe_model(self, role: str, model: str) -> bool:
        cmd, cwd, env, stdin_text, tmo, err_msg = self._build_runner_cmd(role, model, self.cfg.preflight_budget_usd, PREFLIGHT_PROBE_PROMPT, probe=True)
        if err_msg or cmd is None: self.log.error(err_msg or f"ERROR: invalid runner for {role}"); return False
        rc, out, err = self._run_proc(cmd, cwd=cwd, env=env, input_text=stdin_text, timeout=tmo, stream_to_log=False)
        if rc != 0:
            self.log.error(f"MODEL_PROBE_FAIL role={role} model={model or '<default>'} rc={rc}")
            for ln in (out + "\n" + err).strip().splitlines()[-3:]: self.log.error("    " + ln)
            return False
        self.log.info(f"MODEL_PROBE_OK role={role} model={model or '<default>'}")
        return True

    def stage_preflight_models(self) -> bool:
        if not self.cfg.preflight_models: self.log.info("model preflight disabled (DREAM_PREFLIGHT_MODELS=0)"); return True
        t0, probe_results, seen, failed = time.time(), {}, set(), False
        self.log.info("--- Model Preflight ---")
        roles = (("analyzer", self.cfg.analyzer_model),) if self.cfg.distill_mode == "compiler" else (("analyzer", self.cfg.analyzer_model), ("organizer", self.cfg.organizer_model))
        for role, model in roles:
            key = (self.runner_for_role(role), model or "<default>")
            if key not in seen:
                seen.add(key); ok = self.probe_model(role, model)
                probe_results[role] = "ok" if ok else "fail"; failed = failed or (not ok)
        self.stage_sec["preflight"] = max(0, int(time.time() - t0))
        if failed:
            self.log.error("ERROR: model preflight failed; aborting BEFORE export/snapshot/analyzer. pending.json untouched.")
            self.record_run_ledger("model_unavailable", "model preflight failed; no tokens spent on analyzer")
            self.write_status("model_unavailable", "model preflight failed; no tokens spent on analyzer", {"model_probe": probe_results})
            return False
        return True

    def run_llm_prompt(self, role: str, model: str, budget: str, prompt_text: str, *, job_idx: int = 0, stream_to_log: bool = True) -> Tuple[int, str]:
        cmd, cwd, env, stdin_text, tmo, err_msg = self._build_runner_cmd(role, model, budget, prompt_text, probe=False, job_idx=job_idx)
        if err_msg or cmd is None:
            msg = (err_msg or "ERROR: invalid runner") + "\n"
            if stream_to_log: self.log.raw(msg, err=True)
            return 1, msg
        rc, out, err = self._run_proc(cmd, cwd=cwd, env=env, input_text=stdin_text, timeout=tmo, stream_to_log=stream_to_log)
        return rc, out + err

    def _check_interval_gate(self) -> Tuple[int, bool, str]:
        c = self.cfg
        if self._is_real_tool("dream_gate.sh"):
            st = dream_store.load_state(c.kb_dir, readonly=True)
            last_run = st.get("last_run", "") if isinstance(st, dict) else ""
            if not last_run: return 0, False, "unknown"
            lr = dream_io.parse_iso_dt(last_run)
            if lr is None:
                print(f"ERROR: invalid last_run in state.json: {last_run!r}", file=sys.stderr)
                return 1, False, "unknown"
            hours = (datetime.datetime.now().astimezone() - lr).total_seconds() / 3600.0
            return 0, hours >= dream_io.safe_float(c.min_hours, 20.0), f"{hours}"
        rc, out, err = self._run_proc(
            ["/bin/bash", str(c.script_dir / "dream_gate.sh"), "check"],
            env={**c.env, "KB_DIR": str(c.kb_dir), "MIN_HOURS": c.min_hours, "DREAM_SOURCES": c.dream_sources}, stream_to_log=False,
        )
        if rc != 0:
            if err: sys.stderr.write(err)
            return rc, False, "unknown"
        m_hr = re.search(r"hours_since=([^ \n]+)", out)
        return 0, not any(ln.startswith("SKIP ") for ln in out.splitlines()), (m_hr.group(1) if m_hr else "unknown")

    def _run_export(self) -> int:
        c = self.cfg
        if self._is_real_tool("dream_gate.sh") and self._is_real_tool("export_sessions.py"):
            st = dream_store.load_state(c.kb_dir, readonly=True)
            if not (isinstance(st, dict) and st.get("last_run")):
                self.log.info(f"SKIP no-state ({c.dream_dir / 'state.json'})")
                return 0
            local_sources, exported_any = c.local_sources(), False
            if local_sources:
                args = c.export_common_args(local_sources) + (["--exclude", c.heartbeat_thread] if c.heartbeat_thread else [])
                rc, out, _ = self._run_py_tool("export_sessions.py", args, env={**c.env, "HEARTBEAT_THREAD": c.heartbeat_thread}, stream_to_log=True)
                if rc != 0: return rc
                exported_any = not any(ln.startswith("total: 0 session(s)") for ln in out.splitlines())
            if not exported_any:
                self.log.info(f"RUN no-new-sessions (sources={c.dream_sources}) — 若 pending 为空则推进窗口避免空转")
                self._run_py_tool("export_sessions.py", ["--kb-dir", str(c.kb_dir), "--complete"], stream_to_log=False)
            return 0
        exp_env = {**c.env, "KB_DIR": str(c.kb_dir), "MIN_HOURS": "0", "DREAM_SOURCES": c.dream_sources, "HEARTBEAT_THREAD": c.heartbeat_thread,
                   "MIN_IDLE_MINUTES": c.min_idle_minutes, "MAX_LOOKBACK_DAYS": c.max_lookback_days, "MAX_SESSIONS": c.max_sessions,
                   "MAX_EST_TOKENS": c.max_est_tokens, "MAX_SINGLE_SESSION_TOKENS": c.max_single_session_tokens, "MAX_BYTES": c.max_bytes}
        return self._run_proc(["/bin/bash", str(c.script_dir / "dream_gate.sh"), "export"], env=exp_env, stream_to_log=True)[0]

    def _run_mark_done(self, analyzed_ok: List[str], has_fail: bool) -> int:
        c, extra = self.cfg, (analyzed_ok if has_fail else [])
        if self._is_real_tool("dream_gate.sh") and self._is_real_tool("export_sessions.py"):
            return self._run_py_tool("export_sessions.py", ["--kb-dir", str(c.kb_dir), "--complete", *extra], stream_to_log=True)[0]
        return self._run_proc(["/bin/bash", str(c.script_dir / "dream_gate.sh"), "mark-done", *extra], env={**c.env, "KB_DIR": str(c.kb_dir)}, stream_to_log=True)[0]

    # ---- Stages: analyze, validate, post-commit ----
    def _stage_analyze(self, pending_files: List[str]) -> Tuple[List[str], List[str]]:
        c, t0 = self.cfg, time.time()
        is_compiler = c.distill_mode == "compiler"
        prompt_name = "extractor_ir.zh.md" if is_compiler else "analyzer.zh.md"
        tmpl = (c.repo_dir / "prompts" / prompt_name).read_text(encoding="utf-8")
        self._last_analyzer_outputs = {}
        self.log.info(f"analyzer_concurrency={c.analyzer_concurrency} pending_files={len(pending_files)} distill_mode={c.distill_mode}")
        groups: Dict[str, List[Tuple[int, str, Path]]] = {}
        for idx, fn in enumerate(pending_files, 1):
            tpath = c.dream_dir / "transcripts" / fn
            groups.setdefault(_read_project_hint(tpath), []).append((idx, fn, tpath))

        neg_sim_ctx = ""
        try:
            import dream_sim
            neg_sim_ctx = dream_sim.render_negative_knowledge_prompt(c.kb_dir)
        except Exception:
            neg_sim_ctx = ""

        def _exec_one(jidx: int, fn: str, tpath: Path, stream: bool) -> Tuple[int, str, int, str, str]:
            suffix = (
                f"\n\n现在开始执行：只读分析 {tpath}，共享记忆目录在 {c.kb_dir}。严禁直接修改任何文件，仅输出 PatchBatch v1 JSON。\n"
                if is_compiler
                else f"\n\n现在开始执行：只处理 {tpath}，共享记忆目录在 {c.kb_dir}。严禁修改知识库目录之外的任何文件。\n"
            )
            prompt = (
                tmpl.replace("{transcript_path}", str(tpath))
                .replace("{mem_dir}", str(c.kb_dir))
                .replace("{sim_negative_knowledge}", neg_sim_ctx)
                + suffix
            )
            if stream: self.log.info(f"--- Analyzer: {fn} ---")
            rc_a, combined = self.run_llm_prompt("analyzer", c.analyzer_model, c.analyzer_max_budget_usd, prompt, job_idx=jidx, stream_to_log=stream)
            log_out = combined
            if rc_a != 0:
                if stream: self.log.error(f"ERROR: Analyzer failed on {fn}")
                else: log_out += f"ERROR: Analyzer failed on {fn}\n"
            return jidx, fn, rc_a, ("" if stream else f"--- Analyzer [{jidx}/{len(pending_files)}]: {fn} ---\n" + log_out), combined

        analyzed_ok, analyzed_fail, group_list = [], [], list(groups.values())
        if c.analyzer_concurrency <= 1 or len(group_list) <= 1:
            for grp in group_list:
                for jidx, fn, tpath in grp:
                    _, _, rc_a, _, raw_out = _exec_one(jidx, fn, tpath, True)
                    if rc_a == 0:
                        analyzed_ok.append(fn)
                        self._last_analyzer_outputs[fn] = raw_out
                    else:
                        analyzed_fail.append(fn)
        else:
            results: Dict[int, Tuple[str, int, str, str]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(c.analyzer_concurrency, len(group_list))) as pool:
                for fut in concurrent.futures.as_completed([pool.submit(lambda g: [_exec_one(i, f, p, False) for i, f, p in g], grp) for grp in group_list]):
                    for jidx, fn, rc_a, output, raw_out in fut.result(): results[jidx] = (fn, rc_a, output, raw_out)
            for jidx in sorted(results):
                fn, rc_a, output, raw_out = results[jidx]
                self.log.raw(output, err=False)
                if rc_a == 0:
                    analyzed_ok.append(fn)
                    self._last_analyzer_outputs[fn] = raw_out
                else:
                    analyzed_fail.append(fn)
        self.stage_sec["analyze"] = max(0, int(time.time() - t0))
        return analyzed_ok, analyzed_fail

    def _stage_validate(self, touched: List[Path]) -> List[str]:
        c, t0, failed = self.cfg, time.time(), []
        self.log.info("--- Validate (deep + strict-layout) ---")
        if touched:
            base = ["--check", "--mode", "deep", "--strict-layout", "--root", str(c.kb_dir)]
            rc_b, out_b, err_b = self._run_py_tool("validate.py", [*base, "--files", *[str(p) for p in touched]], stream_to_log=False)
            if rc_b == 2 and "--files" in err_b and "unrecognized" in err_b.lower():
                failed = [str(p) for p in touched if self._run_py_tool("validate.py", [*base, "--file", str(p)], stream_to_log=True)[0] != 0]
            else:
                self.log.raw(out_b, err=False)
                self.log.raw(err_b, err=True)
                if rc_b != 0:
                    failed = [str(p) for p in touched if os.path.relpath(str(p), str(c.kb_dir)) in out_b] or [str(p) for p in touched]
        self.stage_sec["validate"] = max(0, int(time.time() - t0))
        return failed

    def _stage_post_commit(self) -> Optional[Dict[str, Any]]:
        c, recall_eval = self.cfg, None
        if c.basic_memory_reindex and shutil.which("basic-memory", path=c.env.get("PATH")):
            if self._run_proc(["basic-memory", "reindex"], stream_to_log=True)[0] != 0:
                self.log.error("WARN: basic-memory reindex returned non-zero")
        if (c.script_dir / "dream_brain.py").is_file():
            if self._run_py_tool("dream_brain.py", ["--kb-dir", str(c.kb_dir), "build", "--prune"], stream_to_log=True)[0] != 0:
                self.log.error("WARN: dream_brain.py build returned non-zero")
            if (c.dream_dir / "eval" / "recall.jsonl").is_file():
                rc_ev, ev_out, ev_err = self._run_py_tool("dream_brain.py", ["--kb-dir", str(c.kb_dir), "eval", "--json"], stream_to_log=False)
                if rc_ev != 0:
                    self.log.error(f"WARN: dream_brain.py eval returned rc={rc_ev}: {ev_err.strip()[:200]}")
                elif ev_out.strip():
                    try:
                        ev = json.loads(ev_out)
                        if isinstance(ev, dict) and int(ev.get("cases") or 0) > 0:
                            recall_eval = {k: (int(ev[k]) if k == "cases" else float(ev.get(k, 0.0))) for k in ("cases", "hit_at_1", "hit_at_3", "hit_at_5", "mrr")}
                            self.log.info(f"Recall Eval ({recall_eval['cases']} cases): Hit@1={recall_eval['hit_at_1']:.3f} Hit@3={recall_eval['hit_at_3']:.3f} MRR={recall_eval['mrr']:.3f}")
                            for prev in dream_ledger.read_runs(c.kb_dir, limit=100):
                                if prev.get("status") in dream_ledger.PRODUCTIVE_STATUSES and not prev.get("rolled_back") and isinstance(prev.get("recall_eval"), dict) and "mrr" in prev["recall_eval"]:
                                    pmrr, ph3 = dream_io.safe_float(prev["recall_eval"].get("mrr"), 0.0), dream_io.safe_float(prev["recall_eval"].get("hit_at_3"), 0.0)
                                    if (pmrr - recall_eval["mrr"]) > 0.05 or (ph3 - recall_eval["hit_at_3"]) > 0.05:
                                        self.log.error(f"[RECALL_EVAL WARN] recall metrics dropped vs {prev.get('run_id', '?')}: MRR {pmrr:.3f} -> {recall_eval['mrr']:.3f}, Hit@3 {ph3:.3f} -> {recall_eval['hit_at_3']:.3f}")
                                    break
                    except Exception as exc:
                        self.log.error(f"WARN: dream_brain.py eval produced invalid JSON: {exc}")
        if (c.script_dir / "export_sessions.py").is_file() and (c.transcript_compress_days > 0 or c.transcript_delete_days > 0):
            gc_args = ["--kb-dir", str(c.kb_dir), "--gc-transcripts", "--compress-days", str(c.transcript_compress_days), "--delete-days", str(c.transcript_delete_days)]
            if self._run_py_tool("export_sessions.py", gc_args, stream_to_log=True)[0] != 0:
                self.log.error("WARN: transcript GC returned non-zero")
        cutoff = time.time() - 14 * 86400
        for lp in c.logs_dir.glob("dream-*.log"):
            with contextlib.suppress(OSError):
                if lp.is_file() and lp.stat().st_mtime < cutoff: lp.unlink()
        return recall_eval

    # ---- Main state machine ----
    def _exit_idle(self, status: str, msg: str, line: str, extra: Optional[Dict[str, Any]] = None) -> int:
        if not self.cfg.dry_run: self.cleanup_stale_snapshots()
        print(line)
        if not self.cfg.dry_run: self.write_status(status, msg, extra)
        return 0

    def run(self) -> int:
        c = self.cfg
        if c.distill_mode not in ("legacy", "compiler"):
            print(f"ERROR: invalid DREAM_DISTILL_MODE={c.distill_mode!r} (expected 'legacy' or 'compiler')", file=sys.stderr)
            return 2
        c.dream_dir.mkdir(parents=True, exist_ok=True); c.logs_dir.mkdir(parents=True, exist_ok=True)
        if c.mode == "status": return self.cmd_status()
        if c.mode == "reset_breaker": return self.cmd_reset_breaker()
        if c.mode == "preview_compiler": return self.cmd_preview_compiler()
        if not c.force:
            st = dream_store.load_status(c.kb_dir, readonly=True)
            if isinstance(st, dict) and st.get("circuit_open"):
                print(f"CIRCUIT_OPEN consecutive_failures={dream_io.safe_int(st.get('consecutive_failures', 0), 0)} max={c.max_consecutive_failures} last_status={st.get('status') or 'unknown'} — fix root cause then run --reset-breaker or --force")
                return 0
        local_sources, pending_count = c.local_sources(), len(_load_pending_list(c.dream_dir))
        if not c.force and pending_count == 0:
            rc_chk, due, hours_since = self._check_interval_gate()
            if rc_chk != 0:
                print(f"ERROR: dream_gate.sh check failed with rc={rc_chk}", file=sys.stderr); return rc_chk
            if not due:
                return self._exit_idle("idle_interval", f"hours_since={hours_since} < min={c.min_hours}", f"IDLE interval (hours_since={hours_since} < min={c.min_hours}, pending=0)")
        preflight_extra, new_sessions, new_tokens = {}, 0, 0
        if pending_count == 0 and local_sources:
            rc_pf, pf_out, pf_err = self._run_py_tool("export_sessions.py", [*c.export_common_args(local_sources), "--dry-run", "--json-summary"], env={**c.env, "HEARTBEAT_THREAD": c.heartbeat_thread}, stream_to_log=False)
            if rc_pf != 0:
                if pf_err: sys.stderr.write(pf_err)
                print(f"ERROR: export_sessions.py --dry-run failed with rc={rc_pf}", file=sys.stderr); return rc_pf
            try:
                pf_data = json.loads(pf_out)
                if not isinstance(pf_data, dict): raise ValueError("expected JSON object")
                preflight_extra, new_sessions, new_tokens = pf_data, dream_io.safe_int(pf_data.get("sessions", 0), 0), dream_io.safe_int(pf_data.get("est_tokens", 0), 0)
            except Exception as exc:
                print(f"ERROR: export_sessions.py --dry-run produced invalid JSON: {exc}", file=sys.stderr); return 1
        if pending_count == 0 and (new_sessions < c.min_new_sessions or new_tokens < c.min_new_tokens):
            return self._exit_idle("idle_below_threshold", f"sessions={new_sessions} tokens={new_tokens}", f"IDLE below-threshold (sessions={new_sessions}<{c.min_new_sessions} or tokens={new_tokens}<{c.min_new_tokens})", preflight_extra)
        self.runner_analyzer = self.resolve_runner("analyzer")
        self.runner_organizer = "compiler" if c.distill_mode == "compiler" else self.resolve_runner("organizer")
        req_roles = (
            (("analyzer", self.runner_analyzer, c.analyzer_runner, c.analyzer_model, "glm-5.3-flash"),)
            if c.distill_mode == "compiler"
            else (
                ("analyzer", self.runner_analyzer, c.analyzer_runner, c.analyzer_model, "glm-5.3-flash"),
                ("organizer", self.runner_organizer, c.organizer_runner, c.organizer_model, "glm-5.3"),
            )
        )
        for role, resolved, want, model, example in req_roles:
            if not resolved:
                print(f"ERROR: {role} runner not found ({role.upper()}_RUNNER={want}; need claude/codex/kimi/http)", file=sys.stderr)
                if role == "analyzer" and want == "auto": self.write_status("error_no_runner", "no headless runner (claude/codex/kimi) in PATH")
                return 1
            if resolved == "http" and not model:
                print(f"ERROR: {role.upper()}_RUNNER=http requires {role.upper()}_MODEL (e.g. {example})", file=sys.stderr); return 1
        if c.dry_run:
            print(f"WOULD_RUN analyzer={self.runner_analyzer}/{c.analyzer_model or '<default>'} organizer={self.runner_organizer}/{c.organizer_model or '<default>'} pending={pending_count} new_sessions={new_sessions} new_tokens={new_tokens}"); return 0
        if not self.acquire_lock(): return 0

        def _sig_handler(signum: int, _frame: Any) -> None:
            for p in list(self._active_procs): _kill_proc_group(p, signal.SIGTERM)
            raise SystemExit(128 + signum)
        in_main = threading.current_thread() is threading.main_thread()
        prev_term = signal.signal(signal.SIGTERM, _sig_handler) if in_main else None
        prev_int = signal.signal(signal.SIGINT, _sig_handler) if in_main else None
        try:
            return self._execute_locked(pending_count, new_sessions, new_tokens)
        except BaseException:
            self._terminate_active_procs()
            if self.snapshot_taken:
                with contextlib.suppress(Exception): self.rollback_snapshot_if_taken()
            raise
        finally:
            if in_main and prev_term is not None: signal.signal(signal.SIGTERM, prev_term)
            if in_main and prev_int is not None: signal.signal(signal.SIGINT, prev_int)
            self.cleanup_resources()

    def _stage_compile(self, analyzed_ok: List[str], analyzed_fail: List[str]) -> Tuple[List[str], List[str], Dict[str, int], Optional[Tuple[str, str]]]:
        """Parse Extractor stdout and deterministically compile PatchBatch objects."""
        import dream_compiler

        c = self.cfg
        self.log.info("--- Compiler (Patch/Claim IR) ---")
        valid_batches: List[Tuple[str, Dict[str, Any]]] = []
        kept_ok: List[str] = []
        updated_fail = list(analyzed_fail)
        for fn in analyzed_ok:
            raw_out = self._last_analyzer_outputs.get(fn, "")
            batch, err = dream_compiler.extract_patch_batch(raw_out)
            if batch is None:
                self.log.error(f"ERROR: Extractor output for {fn} failed PatchBatch parse: {err}")
                updated_fail.append(fn)
            else:
                kept_ok.append(fn)
                valid_batches.append((fn, batch))
        if not valid_batches:
            return kept_ok, updated_fail, {"applied": 0, "quarantined": 0}, (
                "analyzer_failed", "compiler mode: 0 valid PatchBatch objects extracted from analyzer output",
            )
        total_applied = 0
        total_quarantined = 0
        total_idx = 0
        merged_reasons: Dict[str, int] = {}
        q_file = ""
        max_shrink = dream_io.safe_float(c.max_shrink_ratio, 0.25)
        for fn, batch in valid_batches:
            rep = dream_compiler.compile_patch_batch(c.kb_dir, batch, self.run_ts, max_shrink_ratio=max_shrink)
            total_applied += int(rep.get("applied", 0))
            total_quarantined += int(rep.get("quarantined", 0))
            total_idx += int(rep.get("index_updated", 0))
            for cat, cnt in (rep.get("reason_counts") or {}).items():
                merged_reasons[cat] = merged_reasons.get(cat, 0) + int(cnt)
            if rep.get("quarantine_file"):
                q_file = str(rep["quarantine_file"])
            r_str = dream_compiler.format_reason_summary(rep.get("reason_counts") or {})
            self.log.info(
                f"Compiler [{fn}]: applied={rep['applied']} quarantined={rep['quarantined']} index_updated={rep['index_updated']}"
                + (f" [{r_str}]" if r_str else "")
            )
        self._last_compiler_detail = {
            "index_updated": total_idx,
            "reason_counts": dict(sorted(merged_reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
            "quarantine_run_id": self.run_ts if total_quarantined else "",
        }
        if q_file:
            summary_str = dream_compiler.format_reason_summary(merged_reasons)
            self.log.info(f"Compiler quarantine saved: {q_file}" + (f" ({summary_str})" if summary_str else ""))
            self.log.info(f"Inspect quarantined patches: dream_gate.sh quarantine show {self.run_ts}")
        stats = {"applied": total_applied, "quarantined": total_quarantined}
        if total_applied == 0 and total_quarantined > 0:
            summary_str = dream_compiler.format_reason_summary(merged_reasons)
            return kept_ok, updated_fail, stats, (
                "validation_failed",
                f"compiler quarantined all {total_quarantined} patch(es)" + (f" [{summary_str}]" if summary_str else "") + " (0 applied)",
            )
        return kept_ok, updated_fail, stats, None

    def _execute_locked(self, pending_count: int, new_sessions: int, new_tokens: int) -> int:
        c = self.cfg
        self.run_ts, self.run_start_ts = datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S"), time.time()
        self.log_file = c.logs_dir / f"dream-{self.run_ts}.log"; self.log.open_log(self.log_file)
        self.log.info(f"=== Always-On Dream Wakeup ({self.run_ts}) ===")
        self.log.info(f"analyzer={self.runner_analyzer}/{c.analyzer_model or '<default>'} organizer={self.runner_organizer}/{c.organizer_model or '<default>'} distill_mode={c.distill_mode}")
        self.log.info(f"pending_before={pending_count} preflight_sessions={new_sessions} preflight_tokens={new_tokens}")
        self.cleanup_stale_snapshots(i_hold_lock=True)
        pending_files: List[str] = []
        if pending_count > 0:
            pending_files = self._sanitize_pending(prune_disk=True)
            if not pending_files:
                self.log.info("All pending transcripts were invalid or missing on disk; pruned pending.json and exiting cleanly.")
                self.write_status("idle_empty_export", "pruned invalid/missing pending transcripts"); return 0
        if not self.stage_preflight_models(): return 1
        if not pending_files:
            rc_exp = self._run_export()
            if rc_exp != 0: self.log.error(f"ERROR: dream_gate.sh export failed with rc={rc_exp}"); return rc_exp
            pending_files = self._sanitize_pending(prune_disk=True)
            if not pending_files:
                self.log.info("No pending transcripts after export; exiting cleanly.")
                self.write_status("idle_empty_export", "export produced 0 pending files"); return 0
        self.run_tmp_dir = c.dream_dir / f".run-tmp.{os.getpid()}"; self.run_tmp_dir.mkdir(parents=True, exist_ok=True)
        baseline_fps, has_gov = _snapshot_md_fingerprints(c.kb_dir), (c.script_dir / "dream_governance.py").is_file()
        if has_gov:
            self.log.info(f"--- Snapshot (run_id={self.run_ts}) ---")
            if self._run_py_tool("dream_governance.py", ["--kb-dir", str(c.kb_dir), "snapshot", "--run-id", self.run_ts], stream_to_log=True)[0] != 0:
                return self._abort_stage("governance_failed", f"governance snapshot failed for run {self.run_ts}", f"ERROR: Governance snapshot failed for run {self.run_ts}; aborting before Analyzer.")
            self.snapshot_taken = True
        analyzed_ok, analyzed_fail = self._stage_analyze(pending_files)
        if not analyzed_ok:
            return self._abort_stage("analyzer_failed", f"0/{len(pending_files)} transcripts analyzed", "ERROR: All analyzer runs failed; keeping pending.json intact.", analyzed_fail=len(analyzed_fail))
        compiler_stats: Optional[Dict[str, int]] = None
        self._last_compiler_detail: Optional[Dict[str, Any]] = None
        if c.distill_mode == "compiler":
            t_org = time.time()
            analyzed_ok, analyzed_fail, compiler_stats, comp_err = self._stage_compile(analyzed_ok, analyzed_fail)
            self.stage_sec["organize"] = max(0, int(time.time() - t_org))
            if comp_err is not None:
                st_code, err_msg = comp_err
                return self._abort_stage(st_code, err_msg, f"ERROR: {err_msg}; rolling back snapshot.", analyzed_ok=len(analyzed_ok), analyzed_fail=len(analyzed_fail), compiler=compiler_stats)
            self.log.info("--- Organizer (skipped in compiler mode) ---")
        else:
            t_org = time.time(); self.log.info("--- Organizer ---")
            org_prompt = (c.repo_dir / "prompts" / "organizer.zh.md").read_text(encoding="utf-8").replace("{mem_dir}", str(c.kb_dir))
            analyzer_touched = _diff_touched_md(c.kb_dir, baseline_fps, exclude_index=True)
            if analyzer_touched:
                org_prompt += "\n\n本轮并发分析员新建/改动的笔记清单（请确保它们均已在 `_index.md` 收录且符合 ≤200 字节指针卡约束）：\n" + "\n".join(f"- {os.path.relpath(str(p), str(c.kb_dir))}" for p in analyzer_touched)
            org_prompt += f"\n\n现在开始整理共享记忆目录 {c.kb_dir}。严禁修改知识库目录之外的任何文件。\n"
            rc_org, _ = self.run_llm_prompt("organizer", c.organizer_model, c.organizer_max_budget_usd, org_prompt, job_idx=0, stream_to_log=True)
            self.stage_sec["organize"] = max(0, int(time.time() - t_org))
            if rc_org != 0:
                return self._abort_stage("organizer_failed", "organizer returned non-zero", "ERROR: Organizer failed; keeping pending.json intact.", analyzed_ok=len(analyzed_ok), analyzed_fail=len(analyzed_fail))
        sim_open = 0
        if (c.kb_dir / "meta" / "sim-proposals.md").is_file():
            with contextlib.suppress(Exception):
                open_props = dream_sim.open_sim_proposals(c.kb_dir); sim_open = len(open_props)
                if open_props:
                    self.log.error("\n".join([f"[SIM 提醒] 共 {sim_open} 条待闭环提案（accepted/proposed 但 actual_outcome 未回填）："] + [f"  - {p['id']} ({p['status']}): {p['title']}" for p in open_props]))
        touched, idx_path = _diff_touched_md(c.kb_dir, baseline_fps, exclude_index=False), c.kb_dir / "_index.md"
        if idx_path.is_file() and idx_path not in touched: touched.append(idx_path)
        failed_files = self._stage_validate(touched)
        if failed_files:
            return self._abort_stage("validation_failed", "failed files: " + " ".join(failed_files), f"ERROR: Validation failed on {len(failed_files)} file(s): {' '.join(failed_files)}", analyzed_ok=len(analyzed_ok), analyzed_fail=len(analyzed_fail), validated_files=len(touched), sim_open=sim_open, compiler=compiler_stats)
        t_gov = time.time()
        if has_gov:
            self.log.info(f"--- Governance check-diff (run_id={self.run_ts}, max_shrink_ratio={c.max_shrink_ratio}) ---")
            rc_g = self._run_py_tool("dream_governance.py", ["--kb-dir", str(c.kb_dir), "check-diff", "--run-id", self.run_ts, "--max-shrink-ratio", c.max_shrink_ratio, "--apply-salvage"], stream_to_log=True)[0]
            self.stage_sec["govern"] = max(0, int(time.time() - t_gov))
            if rc_g != 0:
                return self._abort_stage("governance_failed", f"governance check-diff blocked and rolled back run {self.run_ts}", f"ERROR: Governance check-diff blocked run {self.run_ts}; rolling back snapshot...", analyzed_ok=len(analyzed_ok), analyzed_fail=len(analyzed_fail), validated_files=len(touched), sim_open=sim_open, compiler=compiler_stats)
        else:
            self.stage_sec["govern"] = max(0, int(time.time() - t_gov))
        rc_md = self._run_mark_done(analyzed_ok, bool(analyzed_fail))
        if rc_md != 0:
            msg = f"dream_gate.sh mark-done failed with rc={rc_md}"; self.log.error(f"ERROR: {msg}")
            self.record_run_ledger("mark_done_failed", msg, len(analyzed_ok), len(analyzed_fail), len(touched), sim_open, compiler=compiler_stats)
            self.write_status("mark_done_failed", msg, extra={"compiler": compiler_stats} if compiler_stats is not None else None); return rc_md
        self.snapshot_taken = False
        recall_eval = self._stage_post_commit()
        extra: Dict[str, Any] = {"run_id": self.run_ts, "analyzed_ok": len(analyzed_ok), "analyzed_fail": len(analyzed_fail), "validated_files": len(touched), "log_file": str(self.log_file), "sim_open": sim_open, "duration_sec": max(0, int(time.time() - self.run_start_ts))}
        usage = self._collect_usage()
        if usage: extra["usage"] = usage
        if recall_eval: extra["recall_eval"] = recall_eval
        if compiler_stats is not None: extra["compiler"] = compiler_stats
        if self._last_compiler_detail is not None: extra["compiler_detail"] = self._last_compiler_detail
        status = "partial_success" if analyzed_fail else "success"
        final_msg = f"ok={len(analyzed_ok)} fail={len(analyzed_fail)}, remaining kept in pending.json" if analyzed_fail else f"distilled {len(analyzed_ok)} transcript(s), validated {len(touched)} file(s)"
        if compiler_stats is not None and compiler_stats.get("quarantined", 0) > 0:
            r_hint = ""
            if self._last_compiler_detail and self._last_compiler_detail.get("reason_counts"):
                with contextlib.suppress(Exception):
                    import dream_compiler as _dc
                    r_hint = _dc.format_reason_summary(self._last_compiler_detail["reason_counts"])
            final_msg += f" | compiler: applied={compiler_stats['applied']} quarantined={compiler_stats['quarantined']}" + (f" ({r_hint})" if r_hint else "")
        self.record_run_ledger(status, final_msg, len(analyzed_ok), len(analyzed_fail), len(touched), sim_open, recall_eval=recall_eval, compiler=compiler_stats)
        self.write_status(status, final_msg, extra); self.log.info("=== Always-On Dream Complete ==="); return 0


def parse_cli_args(argv: Sequence[str]) -> Tuple[Optional[Tuple[bool, bool, str, str]], int]:
    dry_run, force, mode, preview_tr = False, False, "run", ""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--dry-run": dry_run = True
        elif arg == "--force": force = True
        elif arg == "--status": mode = "status"
        elif arg == "--reset-breaker": mode = "reset_breaker"
        elif arg == "--preview-compiler":
            mode = "preview_compiler"
            if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                preview_tr = argv[i + 1]
                i += 1
        elif arg.startswith("--preview-compiler="):
            mode = "preview_compiler"
            preview_tr = arg.split("=", 1)[1]
        elif arg in ("-h", "--help"):
            print(USAGE_TEXT)
            return None, 0
        else:
            print(f"未知参数: {arg}", file=sys.stderr)
            return None, 2
        i += 1
    return (dry_run, force, mode, preview_tr), 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parsed, rc = parse_cli_args(sys.argv[1:] if argv is None else argv)
    if parsed is None: return rc
    dry_run, force, mode, preview_tr = parsed
    return DreamOrchestrator(cfg=RunConfig.from_env(dry_run=dry_run, force=force, mode=mode, preview_transcript=preview_tr)).run()


if __name__ == "__main__":
    sys.exit(main())
