#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dream_brain.py — 类人脑记忆图谱与激活扩散召回引擎（纯标准库，零外部依赖）。

核心结构与算法（对照认知架构 ACT-R / HippoRAG）：
  1. 树（Tree）定界：projects/<项目> / lessons / meta，按 cwd 对所属子树施加先验偏置，防跨项目串台。
  2. 带权有向图（Weighted Directed Graph）：
     - 正向边：[[wikilink]] 显式互链 + 同源 transcript 情景共现边 (co_source) + 赫布共激活边 (hebbian)
     - 转发边：MOVED TO 存根透传（能量 100% 转给目标活节点，存根本体清零）
     - 抑制边：supersedes / superseded-by（旧节点能量转向新节点并自我抑制，防过时记忆复活）
  3. 激活扩散（Spreading Activation / Personalized PageRank, 2-hop）：
     - 先用 BM25F（标题/slug > 摘要/小节 > 正文，支持中英混排 CJK 2-gram + 标识符子词）点燃种子节点 A^(0)
     - 沿归一化邻接矩阵做 2 跳阻尼传播：A^(t+1) = (1 - alpha) * A^(0) + alpha * W^T * A^(t)
  4. 用进废退与睡眠修剪（ACT-R 强度 + 艾宾浩斯遗忘 + 赫布强化）：
     - 结合笔记类型（military-rule 持久）、置信度、valid_from 衰减与真实访问强化频次
     - reinforce 子命令记录被采纳/读取的节点与共现边；build --prune 在夜间 Dream 做突触稳态修剪
  5. 丘脑门控（Thalamic Gating）：
     - 激活能量低于阈值直接静默（0 token 噪声），达标仅输出 Top-K 轻量卡片 + 激活传播路径。

用法：
  python3 dream_brain.py build [--kb-dir ~/knowledge] [--prune] [--embed | --no-embed] [--mine-transcripts]
  python3 dream_brain.py recall "Windows 通话一秒就断" [--cwd /path] [--top-k 3] [--explain] [--json]
  python3 dream_brain.py reinforce <slug1> [slug2 ...]
  python3 dream_brain.py hook
  python3 dream_brain.py hook-read
  python3 dream_brain.py stats
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import validate as kb_validate  # noqa: E402
import export_sessions  # noqa: E402

DB_FILENAME = "brain.db"
GRAPH_FILENAME = "brain_graph.json"
ACTIVITY_FILENAME = "brain_activity.json"
SYNONYMS_FILENAME = "synonyms.json"
VECTORS_FILENAME = "brain_vectors.json"
SESSION_ACTIVATIONS_DIRNAME = "session_activations"
LAST_AUTO_RUN_FILENAME = "last-auto-run.json"

DEFAULT_ALPHA = 0.45
DEFAULT_HOPS = 2
DEFAULT_TOP_K = 3
DEFAULT_THRESHOLD = 0.28
DEFAULT_HOOK_PRIMARY_THRESHOLD = 0.38
DEFAULT_HOOK_NEIGHBOR_THRESHOLD = 0.28

SYNONYM_WEIGHT = 0.75
DEFAULT_EMBED_MODEL = "bge-m3"
DEFAULT_OLLAMA_EMBED_URL = "http://127.0.0.1:11434/api/embed"
DEFAULT_OPENAI_EMBED_URL = "https://api.openai.com/v1/embeddings"
DEFAULT_EMBED_RECALL_TIMEOUT_MS = 150.0
DEFAULT_EMBED_BUILD_TIMEOUT_MS = 5000.0
SESSION_MAX_AGE_DAYS = 7
MAX_SESSION_COACT_WINDOW = 9
MAX_SLUGS_PER_TRANSCRIPT = 10

# 常见中英文停用词（过滤无区分度的高频词，避免无关闲聊误点燃）
ASCII_STOPWORDS: Set[str] = {
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was", "were",
    "not", "but", "you", "your", "can", "will", "just", "has", "had", "its", "all",
    "one", "two", "use", "using", "used", "into", "out", "about", "when", "what",
    "how", "why", "who", "where", "which", "more", "some", "any", "only", "also",
    "then", "than", "file", "files", "line", "lines", "true", "false", "none", "null",
    "http", "https", "com", "org", "net", "md", "txt", "json", "log", "sh", "py",
}

CJK_STOPWORDS: Set[str] = {
    "什么", "怎么", "为什么", "一个", "这个", "那个", "一下", "可以", "不是", "没有",
    "已经", "需要", "如果", "因为", "所以", "但是", "还是", "或者", "以及", "通过",
    "进行", "使用", "当前", "现在", "今天", "昨天", "明天", "问题", "情况", "时候",
    "东西", "地方", "觉得", "知道", "告诉", "帮我", "帮忙", "请问", "看看", "一下",
    "我们", "你们", "他们", "自己", "这里", "那里", "这样", "那样", "非常", "比较",
    "比较", "应该", "可能", "大概", "感觉", "有点", "一直", "总是", "老是", "还是",
    "之后", "之前", "以后", "以前", "里面", "外面", "上面", "下面", "开始", "结束",
    "你好", "谢谢", "好的", "可以", "天气", "不错",
}

TYPE_PRIORS: Dict[str, float] = {
    "military-rule": 1.15,
    "decision": 1.06,
    "pitfall": 1.06,
    "baseline": 1.03,
    "case-history": 1.00,
    "open-question": 0.98,
}

# 不同笔记类型的半衰期（天）：军规/决策衰减极慢，一次性排障随时间温和沉底（不删除）
TYPE_HALF_LIFE_DAYS: Dict[str, float] = {
    "military-rule": 730.0,
    "decision": 540.0,
    "pitfall": 365.0,
    "baseline": 240.0,
    "case-history": 180.0,
    "open-question": 120.0,
}

CONFIDENCE_FACTORS: Dict[str, float] = {
    "high": 1.05,
    "medium": 1.00,
    "low": 0.78,
}

ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9._/\-]{1,48}|[0-9]{2,6}")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
HEADING_RE = re.compile(r"^#{1,4}\s+(.+)$", re.MULTILINE)
MOVED_TO_RE = re.compile(r"MOVED\s+TO\s+\[\[([^\]]+)\]\]", re.IGNORECASE)
WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]{1,120})\]\]")
KB_REL_MD_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])((?:projects|lessons|meta)/[A-Za-z0-9_./\-]+?\.md)(?!\.[A-Za-z0-9])(?![A-Za-z0-9_\-])"
)


# ---------------------------------------------------------------------------
# 中英混排轻量分词器（零依赖）
# ---------------------------------------------------------------------------

def tokenize(text: str) -> List[str]:
    """抽取中英混排技术词元：ASCII 标识符/子词 + CJK 2-gram（带停用词过滤）。"""
    if not text:
        return []
    tokens: List[str] = []

    # 1. ASCII / 技术标识符 + camelCase / snake_case / kebab-case 拆子词
    for m in ASCII_TOKEN_RE.finditer(text):
        raw = m.group(0).strip("._/-")
        if not raw:
            continue
        low = raw.lower()
        if len(low) >= 2 and low not in ASCII_STOPWORDS:
            tokens.append(low)
        # 拆复合词（如 chat-windows-audio-calling -> chat, windows, audio, calling）
        parts = re.split(r"[._/\-]+", raw)
        if len(parts) > 1:
            for p in parts:
                pl = p.lower()
                if len(pl) >= 2 and pl not in ASCII_STOPWORDS and pl != low:
                    tokens.append(pl)
        # 拆 camelCase（如 listIdentities -> list, identities）
        camel_parts = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|[0-9]{2,}", raw)
        if len(camel_parts) > 1:
            for cp in camel_parts:
                cpl = cp.lower()
                if len(cpl) >= 2 and cpl not in ASCII_STOPWORDS and cpl != low:
                    tokens.append(cpl)

    # 2. CJK 连续中文段 -> 2-gram（2~3 字短词保留整词）
    for m in CJK_RUN_RE.finditer(text):
        run = m.group(0)
        n = len(run)
        if n <= 3:
            if run not in CJK_STOPWORDS:
                tokens.append(run)
            if n == 3:
                for bg in (run[:2], run[1:]):
                    if bg not in CJK_STOPWORDS:
                        tokens.append(bg)
            continue
        for i in range(n - 1):
            bg = run[i : i + 2]
            if bg not in CJK_STOPWORDS:
                tokens.append(bg)
    return tokens


def term_counts(text: str, max_terms: int = 240) -> Dict[str, int]:
    """返回词频表（截断长尾噪声，保持图文件紧凑）。"""
    c = Counter(tokenize(text))
    if len(c) <= max_terms:
        return dict(c)
    return dict(c.most_common(max_terms))


# ---------------------------------------------------------------------------
# 持久化读写
# ---------------------------------------------------------------------------

def default_kb_dir() -> Path:
    return export_sessions.default_kb_dir()


def db_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / DB_FILENAME


def graph_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / GRAPH_FILENAME


def activity_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / ACTIVITY_FILENAME


def synonyms_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / SYNONYMS_FILENAME


def vectors_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / VECTORS_FILENAME


def session_activations_dir(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / SESSION_ACTIVATIONS_DIRNAME


def load_activity(kb_dir: Path) -> dict:
    raw = export_sessions.load_json_file(activity_path(kb_dir), {})
    if not isinstance(raw, dict):
        raw = {}
    raw.setdefault("nodes", {})
    raw.setdefault("coactivations", {})
    if not isinstance(raw.get("mined_transcripts"), list):
        raw["mined_transcripts"] = []
    return raw


def save_activity(kb_dir: Path, activity: dict) -> None:
    export_sessions.save_json_file(activity_path(kb_dir), activity)


def read_always_on_alert(kb_dir: Path) -> Optional[dict]:
    """Read <kb_dir>/.dream/last-auto-run.json and return breaker alert info if circuit_open is True.

    Strictly fail-open: missing file, unreadable file, invalid JSON, or non-open breaker all return None.
    """
    p = Path(kb_dir) / ".dream" / LAST_AUTO_RUN_FILENAME
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("circuit_open") is not True:
        return None
    raw_failures = data.get("consecutive_failures", 0)
    if isinstance(raw_failures, bool):
        failures = 0
    else:
        try:
            failures = int(raw_failures)
        except (ValueError, TypeError):
            failures = 0
    raw_status = data.get("status", "unknown")
    status = "unknown" if raw_status is None or raw_status == "" else str(raw_status)
    raw_message = data.get("message", "")
    message = "" if raw_message is None else str(raw_message)
    raw_opened_at = data.get("circuit_opened_at", "")
    opened_at = "" if raw_opened_at is None else str(raw_opened_at)
    return {
        "consecutive_failures": failures,
        "status": status,
        "message": message,
        "opened_at": opened_at,
    }


def tree_branch_of(rel: str) -> str:
    parts = Path(rel).parts
    if len(parts) >= 2 and parts[0] == "projects":
        return f"projects/{parts[1]}"
    if parts and parts[0] in ("lessons", "meta"):
        return parts[0]
    return "root"


# ---------------------------------------------------------------------------
# Layer A：零依赖同义词组加载与查询扩展（.dream/synonyms.json）
# ---------------------------------------------------------------------------

def load_synonyms(kb_dir: Path) -> List[List[str]]:
    """读取可选的 $KB_DIR/.dream/synonyms.json（支持分组列表或 canonical->aliases 字典）。"""
    sp = synonyms_path(kb_dir)
    if not sp.is_file():
        return []
    raw = export_sessions.load_json_file(sp, None)
    groups: List[List[str]] = []
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, list):
                continue
            cleaned = list(dict.fromkeys(s.strip() for s in entry if isinstance(s, str) and s.strip()))
            if len(cleaned) >= 2:
                groups.append(cleaned)
    elif isinstance(raw, dict):
        for key, val in raw.items():
            if not isinstance(key, str) or not key.strip():
                continue
            items: List[str] = [key.strip()]
            if isinstance(val, list):
                items.extend(s.strip() for s in val if isinstance(s, str) and s.strip())
            elif isinstance(val, str) and val.strip():
                items.append(val.strip())
            cleaned = list(dict.fromkeys(items))
            if len(cleaned) >= 2:
                groups.append(cleaned)
    return groups


def _bm25_idf(doc_freq: int, n_docs: int) -> float:
    return math.log((n_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0)


def _term_matches_query(term: str, query: str, q_low: str, q_token_set: Set[str]) -> bool:
    if not term:
        return False
    if CJK_CHAR_RE.search(term):
        return term in query
    tl = term.lower()
    if " " in tl:
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(tl) + r"(?![a-z0-9])", q_low))
    return tl in q_token_set


def _expand_query_synonyms(
    query: str,
    q_low: str,
    unique_q: Sequence[str],
    groups: Sequence[Sequence[str]],
    df: Dict[str, int],
    n_docs: int,
) -> List[dict]:
    """按匹配的同义词组扩展查询词元，返回每组的精确词与扩展词 IDF 映射。"""
    if not groups or not query:
        return []
    q_token_set: Set[str] = set(unique_q)
    triggered: List[dict] = []

    for group in groups:
        if not any(_term_matches_query(t, query, q_low, q_token_set) for t in group):
            continue
        exact_group_toks: Set[str] = set()
        exp_idfs: Dict[str, float] = {}
        for term in group:
            term_toks = list(tokenize(term))
            tl = term.lower()
            if len(tl) >= 2 and not CJK_CHAR_RE.search(term) and " " not in tl and tl not in ASCII_STOPWORDS:
                if tl not in term_toks:
                    term_toks.append(tl)
            for tok in term_toks:
                doc_freq = int(df.get(tok, 0))
                if doc_freq <= 0:
                    continue
                if tok in q_token_set:
                    exact_group_toks.add(tok)
                elif tok not in exp_idfs:
                    exp_idfs[tok] = _bm25_idf(doc_freq, n_docs)
        if exp_idfs:
            triggered.append({"exact_toks": exact_group_toks, "exp_idfs": exp_idfs})
    return triggered


# ---------------------------------------------------------------------------
# Layer B：可选可插拔 Embedding 客户端与增量向量缓存（纯 stdlib，严格 fail-open）
# ---------------------------------------------------------------------------

def _parse_pos_float(raw: Optional[str], default: float) -> float:
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
        return val if val > 0 else default
    except ValueError:
        return default


def get_embed_config(for_build: bool = False) -> dict:
    """读取可选 Embedding 配置（默认 DREAM_EMBED_PROVIDER=off，零外部依赖）。"""
    provider = os.environ.get("DREAM_EMBED_PROVIDER", "off").strip().lower() or "off"
    model = os.environ.get("DREAM_EMBED_MODEL", DEFAULT_EMBED_MODEL).strip() or DEFAULT_EMBED_MODEL
    url_env = os.environ.get("DREAM_EMBED_URL", "").strip()
    if url_env:
        url = url_env
    elif provider == "openai":
        url = DEFAULT_OPENAI_EMBED_URL
    else:
        url = DEFAULT_OLLAMA_EMBED_URL
    api_key = os.environ.get("DREAM_EMBED_API_KEY", "").strip()

    if for_build:
        build_raw = os.environ.get("DREAM_EMBED_BUILD_TIMEOUT_MS")
        if build_raw is not None and str(build_raw).strip():
            timeout_ms = _parse_pos_float(build_raw, DEFAULT_EMBED_BUILD_TIMEOUT_MS)
        else:
            env_ms = _parse_pos_float(os.environ.get("DREAM_EMBED_TIMEOUT_MS"), DEFAULT_EMBED_BUILD_TIMEOUT_MS)
            timeout_ms = max(DEFAULT_EMBED_BUILD_TIMEOUT_MS, env_ms)
    else:
        timeout_ms = _parse_pos_float(os.environ.get("DREAM_EMBED_TIMEOUT_MS"), DEFAULT_EMBED_RECALL_TIMEOUT_MS)

    return {
        "provider": provider,
        "model": model,
        "url": url,
        "api_key": api_key,
        "timeout_ms": timeout_ms,
        "timeout_s": max(0.01, timeout_ms / 1000.0),
    }


def _validate_vector(vec: object) -> Optional[List[float]]:
    if not isinstance(vec, list) or not vec:
        return None
    out: List[float] = []
    for x in vec:
        if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)):
            out.append(float(x))
        else:
            return None
    return out


def embed_texts(texts: Sequence[str], cfg: dict) -> List[List[float]]:
    """通过纯 stdlib urllib.request 调用 Ollama 或 OpenAI 兼容 embedding 接口。"""
    if not texts:
        return []
    provider = str(cfg.get("provider", "off")).lower()
    model = str(cfg.get("model", DEFAULT_EMBED_MODEL))
    url = str(cfg.get("url", ""))
    api_key = str(cfg.get("api_key", ""))
    timeout_s = float(cfg.get("timeout_s", 0.15))

    if provider not in ("ollama", "openai"):
        raise ValueError(f"Unsupported DREAM_EMBED_PROVIDER: {provider}")

    payload = {"model": model, "input": list(texts)}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("Invalid embedding response JSON")

    raw_vecs: List[object] = []
    if provider == "ollama":
        if isinstance(data.get("embeddings"), list):
            raw_vecs = data["embeddings"]
        elif len(texts) == 1 and isinstance(data.get("embedding"), list):
            raw_vecs = [data["embedding"]]
        else:
            raise ValueError("Ollama response missing 'embeddings'")
    else:
        items = data.get("data")
        if not isinstance(items, list):
            raise ValueError("OpenAI response missing 'data'")
        ordered = sorted(
            (it for it in items if isinstance(it, dict)),
            key=lambda it: int(it.get("index", 0)),
        )
        raw_vecs = [it.get("embedding") for it in ordered]

    if len(raw_vecs) != len(texts):
        raise ValueError(f"Embedding count mismatch: got {len(raw_vecs)}, expected {len(texts)}")

    vectors: List[List[float]] = []
    for rv in raw_vecs:
        vec = _validate_vector(rv)
        if vec is None:
            raise ValueError("Malformed embedding vector in response")
        vectors.append(vec)
    return vectors


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na * nb)
    if denom <= 0.0:
        return 0.0
    return dot / denom


def load_vectors(kb_dir: Path) -> Dict[str, dict]:
    """读取缓存向量字典（slug -> {content_hash, model, vector}），异常时返回空字典。"""
    vp = vectors_path(kb_dir)
    if not vp.is_file():
        return {}
    raw = export_sessions.load_json_file(vp, None)
    if not isinstance(raw, dict):
        return {}
    inner = raw.get("vectors") if isinstance(raw.get("vectors"), dict) else raw
    out: Dict[str, dict] = {}
    for slug, rec in inner.items():
        if not isinstance(slug, str) or not isinstance(rec, dict):
            continue
        vec = _validate_vector(rec.get("vector"))
        if vec is None:
            continue
        out[slug] = {
            "content_hash": str(rec.get("content_hash") or ""),
            "model": str(rec.get("model") or ""),
            "vector": vec,
        }
    return out


def update_brain_vectors(
    kb_dir: Path,
    node_texts: Dict[str, str],
    cfg: Optional[dict] = None,
    batch_size: int = 16,
) -> dict:
    """增量更新 $KB_DIR/.dream/brain_vectors.json（跳过未变更节点，严格 fail-open）。"""
    cfg = cfg or get_embed_config(for_build=True)
    provider = str(cfg.get("provider", "off")).lower()
    model = str(cfg.get("model", DEFAULT_EMBED_MODEL))
    if provider not in ("ollama", "openai"):
        return {"total": 0, "updated": 0, "skipped": 0, "error": "provider off"}

    existing = load_vectors(kb_dir)
    kept: Dict[str, dict] = {}
    to_embed: List[Tuple[str, str, str]] = []
    skipped = 0

    for slug, text in sorted(node_texts.items()):
        c_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        prev = existing.get(slug)
        if prev and prev.get("model") == model and prev.get("content_hash") == c_hash:
            kept[slug] = prev
            skipped += 1
        else:
            to_embed.append((slug, c_hash, text))

    updated = 0
    error_msg = ""
    for i in range(0, len(to_embed), max(1, batch_size)):
        batch = to_embed[i : i + max(1, batch_size)]
        try:
            vecs = embed_texts([item[2] for item in batch], cfg)
        except Exception as exc:
            error_msg = str(exc)
            print(f"[dream_brain] warning: embedding update failed ({provider}/{model}): {exc}", file=sys.stderr)
            break
        for (slug, c_hash, _), vec in zip(batch, vecs):
            kept[slug] = {
                "content_hash": c_hash,
                "model": model,
                "vector": [round(v, 6) for v in vec],
            }
            updated += 1

    removed = set(existing) - set(node_texts)
    if updated > 0 or removed or (kept and not vectors_path(kb_dir).is_file()):
        cache = {
            "version": 1,
            "provider": provider,
            "model": model,
            "updated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "vectors": kept,
        }
        try:
            export_sessions.save_json_file(vectors_path(kb_dir), cache)
        except OSError as exc:
            error_msg = str(exc)
            print(f"[dream_brain] warning: failed to save brain_vectors.json: {exc}", file=sys.stderr)

    return {"total": len(kept), "updated": updated, "skipped": skipped, "error": error_msg}


# ---------------------------------------------------------------------------
# 离线 Transcript 赫布共读挖掘（跨全 Agent 零 Token）
# ---------------------------------------------------------------------------

def _extract_transcript_slugs(
    text: str,
    valid_slugs: Set[str],
    max_slugs: int = MAX_SLUGS_PER_TRANSCRIPT,
) -> List[str]:
    """从单个导出 transcript 文本中抽取被提及的活笔记 slug（按频次优先，封顶 max_slugs）。"""
    if not text or not valid_slugs:
        return []

    counts: Counter = Counter()
    first_pos: Dict[str, int] = {}
    order = 0

    def record(slug: str) -> None:
        nonlocal order
        counts[slug] += 1
        if slug not in first_pos:
            first_pos[slug] = order
            order += 1

    for m in WIKILINK_RE.finditer(text):
        cand = kb_validate.normalize_slug(m.group(1))
        if not cand:
            continue
        if cand in valid_slugs:
            record(cand)
        else:
            stem = Path(cand).stem
            if stem in valid_slugs:
                record(stem)

    for m in KB_REL_MD_RE.finditer(text):
        rel_p = Path(m.group(1))
        if rel_p.name == kb_validate.INDEX_NAME:
            continue
        disambig = f"{rel_p.parent.name}/{rel_p.stem}"
        if disambig in valid_slugs:
            record(disambig)
        elif rel_p.stem in valid_slugs:
            record(rel_p.stem)

    ranked = sorted(counts.keys(), key=lambda s: (-counts[s], first_pos[s]))
    return ranked[: max(1, max_slugs)]


def mine_transcript_coactivations(
    kb_dir: Path,
    valid_slugs: Set[str],
    now: Optional[datetime.datetime] = None,
    max_slugs_per_transcript: int = MAX_SLUGS_PER_TRANSCRIPT,
) -> dict:
    """扫描尚未挖掘过的 .dream/transcripts/*.txt，抽取共现活笔记并执行赫布强化。"""
    now = now or datetime.datetime.now().astimezone()
    tx_dir = kb_dir / ".dream" / "transcripts"
    if not tx_dir.is_dir():
        return {"mined_files": [], "reinforced_transcripts": 0, "total_slugs_reinforced": 0}

    activity = load_activity(kb_dir)
    already_mined = set(s for s in activity.get("mined_transcripts", []) if isinstance(s, str))

    newly_mined: List[str] = []
    reinforced_transcripts = 0
    total_slugs_reinforced = 0

    for tx_path in sorted(tx_dir.glob("*.txt")):
        if tx_path.name in already_mined:
            continue
        try:
            text = tx_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        slugs = _extract_transcript_slugs(text, valid_slugs, max_slugs=max_slugs_per_transcript)
        if slugs:
            reinforce_memories(kb_dir, slugs, now=now)
            reinforced_transcripts += 1
            total_slugs_reinforced += len(slugs)
        newly_mined.append(tx_path.name)

    if newly_mined:
        activity = load_activity(kb_dir)
        mined_list = [s for s in activity.get("mined_transcripts", []) if isinstance(s, str)]
        seen = set(mined_list)
        for name in newly_mined:
            if name not in seen:
                mined_list.append(name)
                seen.add(name)
        activity["mined_transcripts"] = mined_list
        save_activity(kb_dir, activity)

    return {
        "mined_files": newly_mined,
        "reinforced_transcripts": reinforced_transcripts,
        "total_slugs_reinforced": total_slugs_reinforced,
    }


# ---------------------------------------------------------------------------
# 图构建 + 睡眠突触稳态修剪（Synaptic Homeostasis）
# ---------------------------------------------------------------------------

def prune_activity(activity: dict, decay_factor: float = 0.92, min_weight: float = 0.2) -> int:
    """睡眠期突触稳态修剪：对长期未访问的赫布计数做温和指数衰减，防止图权饱和。"""
    now = datetime.datetime.now().astimezone()
    pruned = 0
    nodes = activity.get("nodes", {})
    for slug, info in list(nodes.items()):
        last_dt = export_sessions.parse_iso_dt(str(info.get("last_accessed", "")))
        if last_dt and (now - last_dt).days >= 14:
            old_w = float(info.get("strength", info.get("count", 0)))
            new_w = round(old_w * decay_factor, 4)
            if new_w < min_weight:
                del nodes[slug]
                pruned += 1
            else:
                info["strength"] = new_w

    coacts = activity.get("coactivations", {})
    for pair_key, info in list(coacts.items()):
        last_dt = export_sessions.parse_iso_dt(str(info.get("last_coactivated", "")))
        if last_dt and (now - last_dt).days >= 14:
            old_w = float(info.get("strength", info.get("count", 0)))
            new_w = round(old_w * decay_factor, 4)
            if new_w < min_weight:
                del coacts[pair_key]
                pruned += 1
            else:
                info["strength"] = new_w
    return pruned


def build_brain_graph(
    kb_dir: Path,
    prune: bool = False,
    embed: Optional[bool] = None,
    mine_transcripts: Optional[bool] = None,
) -> dict:
    """扫描 $KB_DIR 构建「树 + 带权有向图 + BM25F 倒排统计」并落盘到 .dream/brain_graph.json。"""
    t0 = time.perf_counter()
    all_md = kb_validate.collect_markdown(kb_dir)
    note_paths = [p for p in all_md if not (p.parent == kb_dir and p.name == kb_validate.INDEX_NAME)]
    lib = kb_validate.LibraryIndex(all_md, kb_dir)

    nodes: Dict[str, dict] = {}
    path_to_slug: Dict[Path, str] = {}
    notes_by_slug: Dict[str, kb_validate.Note] = {}
    embed_node_texts: Dict[str, str] = {}

    # 1. 加载全部节点（活笔记 + MOVED TO 存根转发节点）
    for p in note_paths:
        try:
            note = kb_validate.load_note(p, kb_dir)
        except OSError:
            continue
        slug = p.stem
        if slug in nodes:
            # 若存在极少数同名文件，加父目录消歧
            slug = f"{p.parent.name}/{p.stem}"
        path_to_slug[p.resolve()] = slug
        notes_by_slug[slug] = note

        moved_to = ""
        if note.is_stub:
            m = MOVED_TO_RE.search(note.body)
            if m:
                target_path = lib.resolve(m.group(1), note.path)
                if target_path:
                    moved_to = target_path.stem

        name_field = kb_validate.field_value(note, "name") or slug
        title_field = kb_validate.field_value(note, "title")
        desc_field = kb_validate.field_value(note, "description")
        note_type = kb_validate.field_value(note, "type").lower()
        confidence = kb_validate.field_value(note, "confidence").lower() or "medium"
        valid_from = kb_validate.field_value(note, "valid_from")
        source_doc_raw = kb_validate.field_value(note, "source_document")
        source_docs = [s.strip() for s in kb_validate.value_items(source_doc_raw) if s.strip()]
        aliases_raw = kb_validate.field_value(note, "aliases")
        aliases_list = [s.strip() for s in kb_validate.value_items(aliases_raw) if s.strip()]
        symptoms_raw = kb_validate.field_value(note, "symptoms")
        symptoms_list = [s.strip() for s in kb_validate.value_items(symptoms_raw) if s.strip()]

        headings_text = " ".join(HEADING_RE.findall(note.body))
        aliases_text = " ".join(aliases_list)
        symptoms_text = " ".join(symptoms_list)
        title_text = " ".join(x for x in (slug, name_field, title_field, aliases_text) if x)
        desc_text = " ".join(x for x in (desc_field, symptoms_text, headings_text) if x)

        t_title = {} if note.is_stub else term_counts(title_text, max_terms=100)
        t_desc = {} if note.is_stub else term_counts(desc_text, max_terms=160)
        t_body = {} if note.is_stub else term_counts(note.body, max_terms=260)

        if not note.is_stub:
            embed_parts = [
                x
                for x in (
                    slug,
                    title_field if title_field != slug else "",
                    desc_field,
                    aliases_text,
                    symptoms_text,
                    headings_text,
                    note.body[:1200],
                )
                if x
            ]
            embed_node_texts[slug] = "\n".join(embed_parts)[:1600]

        nodes[slug] = {
            "slug": slug,
            "rel": note.rel,
            "tree_branch": tree_branch_of(note.rel),
            "description": desc_field or title_field or slug,
            "aliases": aliases_list,
            "symptoms": symptoms_list,
            "type": note_type,
            "confidence": confidence,
            "valid_from": valid_from,
            "is_stub": note.is_stub,
            "moved_to": moved_to,
            "source_docs": source_docs,
            "t_title": t_title,
            "t_desc": t_desc,
            "t_body": t_body,
            "len_title": sum(t_title.values()),
            "len_desc": sum(t_desc.values()),
            "len_body": sum(t_body.values()),
        }

    living_slugs: Set[str] = {s for s, n in nodes.items() if not n["is_stub"]}

    pruned_count = 0
    if prune:
        activity = load_activity(kb_dir)
        pruned_count = prune_activity(activity)
        save_activity(kb_dir, activity)

    should_mine = bool(mine_transcripts) if mine_transcripts is not None else bool(prune)
    mined_transcripts_now = 0
    if should_mine:
        mine_res = mine_transcript_coactivations(kb_dir, living_slugs)
        mined_transcripts_now = len(mine_res.get("mined_files", []))

    activity = load_activity(kb_dir)

    # 2. 构建多类型带权有向边：adj[src] = [{"to": dst, "weight": w, "kind": k}]
    edge_map: Dict[Tuple[str, str, str], float] = {}
    superseded_nodes: Set[str] = set()

    def add_edge(src: str, dst: str, kind: str, weight: float) -> None:
        if src == dst or src not in nodes or dst not in nodes:
            return
        k = (src, dst, kind)
        edge_map[k] = max(edge_map.get(k, 0.0), round(weight, 4))

    source_to_slugs: Dict[str, List[str]] = defaultdict(list)

    for slug, note in notes_by_slug.items():
        node = nodes[slug]
        if node["is_stub"]:
            if node["moved_to"] and node["moved_to"] in nodes:
                add_edge(slug, node["moved_to"], "moved_to", 1.0)
            continue

        # 2a. [[wikilink]] 双向连接（出链 1.0，反向回链 0.55）
        for target_raw in kb_validate.iter_body_links(note):
            resolved = lib.resolve(target_raw, note.path)
            if resolved and resolved in path_to_slug:
                dst = path_to_slug[resolved]
                add_edge(slug, dst, "wikilink", 1.0)
                add_edge(dst, slug, "backlink", 0.55)

        # 2b. supersedes / superseded-by 演进与抑制边
        sup_raw, _ = kb_validate.raw_field(note, "supersedes")
        for old_ref in kb_validate.extract_refs(sup_raw):
            resolved = lib.resolve(old_ref, note.path)
            if resolved and resolved in path_to_slug:
                old_slug = path_to_slug[resolved]
                superseded_nodes.add(old_slug)
                add_edge(old_slug, slug, "superseded_by", 0.90)

        supby_raw, _ = kb_validate.raw_field(note, "superseded-by")
        for new_ref in kb_validate.extract_refs(supby_raw):
            resolved = lib.resolve(new_ref, note.path)
            if resolved and resolved in path_to_slug:
                new_slug = path_to_slug[resolved]
                superseded_nodes.add(slug)
                add_edge(slug, new_slug, "superseded_by", 0.90)

        # 2c. 收集同源 transcript（情景共现边）
        for sd in node["source_docs"]:
            source_to_slugs[sd].append(slug)

    for sd, slugs in source_to_slugs.items():
        # 跳过超宽共享单源（如 >12 篇来自同一巨型会话），避免生成完全图噪声
        if 2 <= len(slugs) <= 12:
            for i in range(len(slugs)):
                for j in range(i + 1, len(slugs)):
                    add_edge(slugs[i], slugs[j], "co_source", 0.32)
                    add_edge(slugs[j], slugs[i], "co_source", 0.32)

    # 2d. 融入赫布共激活学习边（brain_activity.json）
    for pair_key, info in activity.get("coactivations", {}).items():
        if "|" not in pair_key:
            continue
        a, b = pair_key.split("|", 1)
        strength = float(info.get("strength", info.get("count", 0)))
        if strength > 0 and a in nodes and b in nodes:
            w = min(0.95, 0.25 + 0.18 * math.log1p(strength))
            add_edge(a, b, "hebbian", w)
            add_edge(b, a, "hebbian", w)

    # 折叠同 (src, dst) 的多边：保留总权重与主边类型
    pair_edges: Dict[Tuple[str, str], Tuple[float, str]] = {}
    edge_kind_counts: Counter = Counter()
    for (src, dst, kind), w in edge_map.items():
        edge_kind_counts[kind] += 1
        prev = pair_edges.get((src, dst))
        if prev is None:
            pair_edges[(src, dst)] = (w, kind)
        else:
            # 合并权重但设上限 1.4，主标签取权重更大者
            combined = min(1.4, round(prev[0] + w * 0.5, 4))
            dom_kind = kind if w >= prev[0] else prev[1]
            pair_edges[(src, dst)] = (combined, dom_kind)

    adj: Dict[str, List[dict]] = defaultdict(list)
    for (src, dst), (w, kind) in pair_edges.items():
        adj[src].append({"to": dst, "w": w, "kind": kind})
    for src in adj:
        adj[src].sort(key=lambda e: (-e["w"], e["to"]))

    # 3. 计算 BM25F 文档频率 DF 与平均字段长度
    living_nodes = [n for n in nodes.values() if not n["is_stub"]]
    n_living = max(1, len(living_nodes))
    df: Counter = Counter()
    avg_title = sum(n["len_title"] for n in living_nodes) / n_living
    avg_desc = sum(n["len_desc"] for n in living_nodes) / n_living
    avg_body = sum(n["len_body"] for n in living_nodes) / n_living

    for n in living_nodes:
        vocab = set(n["t_title"]) | set(n["t_desc"]) | set(n["t_body"])
        for tok in vocab:
            df[tok] += 1

    # 树统计
    tree_counts: Counter = Counter(n["tree_branch"] for n in living_nodes)

    # 4. Layer B 可选增量向量构建（默认 DREAM_EMBED_PROVIDER=off，严格 fail-open）
    embed_cfg = get_embed_config(for_build=True)
    should_embed = embed if embed is not None else (embed_cfg["provider"] != "off")
    vec_stats = {"total": 0, "updated": 0, "skipped": 0, "error": ""}
    if should_embed:
        if embed_cfg["provider"] == "off":
            print(
                "[dream_brain] warning: --embed requested but DREAM_EMBED_PROVIDER=off; skipping",
                file=sys.stderr,
            )
            vec_stats["error"] = "provider off"
        else:
            vec_stats = update_brain_vectors(kb_dir, embed_node_texts, cfg=embed_cfg)

    graph = {
        "version": 1,
        "built_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "build_ms": round((time.perf_counter() - t0) * 1000, 1),
        "stats": {
            "living_nodes": len(living_nodes),
            "stub_nodes": len(nodes) - len(living_nodes),
            "superseded_nodes": len(superseded_nodes),
            "edges_total": len(pair_edges),
            "edges_by_kind": dict(edge_kind_counts),
            "tree_branches": dict(tree_counts),
            "pruned_activity_entries": pruned_count,
            "mined_transcripts_now": mined_transcripts_now,
            "vectors_cached": vec_stats["total"],
            "vectors_updated": vec_stats["updated"],
        },
        "bm25": {
            "n_docs": len(living_nodes),
            "avg_title": round(avg_title, 2),
            "avg_desc": round(avg_desc, 2),
            "avg_body": round(avg_body, 2),
            "df": dict(df),
        },
        "superseded": sorted(superseded_nodes),
        "nodes": nodes,
        "adj": dict(adj),
    }

    save_graph_sqlite(kb_dir, graph)
    # 清理旧版美化 JSON 避免双份膨胀（brain.db 为唯一真源）
    old_gp = graph_path(kb_dir)
    if old_gp.is_file():
        try:
            old_gp.unlink()
        except OSError:
            pass
    return graph


def save_graph_sqlite(kb_dir: Path, graph: dict) -> Path:
    """原子落盘图谱与倒排词表到 .dream/brain.db（支持 O(1) 词元点查，控体积防退化）。"""
    dst = db_path(kb_dir)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.tmp.{os.getpid()}")
    if tmp.exists():
        tmp.unlink()

    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.executescript(
            """
            CREATE TABLE meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            CREATE TABLE nodes (
                slug TEXT PRIMARY KEY,
                rel TEXT NOT NULL,
                tree_branch TEXT NOT NULL,
                description TEXT NOT NULL,
                type TEXT NOT NULL,
                confidence TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                is_stub INTEGER NOT NULL,
                moved_to TEXT NOT NULL,
                len_title INTEGER NOT NULL,
                len_desc INTEGER NOT NULL,
                len_body INTEGER NOT NULL
            );
            CREATE TABLE df (
                term TEXT PRIMARY KEY,
                doc_freq INTEGER NOT NULL
            );
            CREATE TABLE postings (
                term TEXT NOT NULL,
                slug TEXT NOT NULL,
                tf_title INTEGER NOT NULL,
                tf_desc INTEGER NOT NULL,
                tf_body INTEGER NOT NULL
            );
            CREATE TABLE edges (
                src TEXT NOT NULL,
                dst TEXT NOT NULL,
                weight REAL NOT NULL,
                kind TEXT NOT NULL
            );
            """
        )

        bm25 = graph["bm25"]
        meta_rows = [
            ("version", str(graph.get("version", 1))),
            ("built_at", str(graph.get("built_at", ""))),
            ("build_ms", str(graph.get("build_ms", 0.0))),
            ("stats", json.dumps(graph.get("stats", {}), ensure_ascii=False, separators=(",", ":"))),
            (
                "bm25_meta",
                json.dumps(
                    {
                        "n_docs": bm25.get("n_docs", 0),
                        "avg_title": bm25.get("avg_title", 0.0),
                        "avg_desc": bm25.get("avg_desc", 0.0),
                        "avg_body": bm25.get("avg_body", 0.0),
                    },
                    separators=(",", ":"),
                ),
            ),
            ("superseded", json.dumps(graph.get("superseded", []), ensure_ascii=False, separators=(",", ":"))),
        ]
        conn.executemany("INSERT INTO meta (k, v) VALUES (?, ?)", meta_rows)

        node_rows = []
        posting_rows = []
        for slug, n in graph["nodes"].items():
            node_rows.append(
                (
                    slug,
                    n["rel"],
                    n["tree_branch"],
                    n["description"],
                    n.get("type", ""),
                    n.get("confidence", "medium"),
                    n.get("valid_from", ""),
                    1 if n.get("is_stub") else 0,
                    n.get("moved_to", ""),
                    int(n.get("len_title", 0)),
                    int(n.get("len_desc", 0)),
                    int(n.get("len_body", 0)),
                )
            )
            if not n.get("is_stub"):
                tt = n.get("t_title", {})
                td = n.get("t_desc", {})
                tb = n.get("t_body", {})
                terms = set(tt) | set(td) | set(tb)
                for term in terms:
                    posting_rows.append((term, slug, int(tt.get(term, 0)), int(td.get(term, 0)), int(tb.get(term, 0))))

        conn.executemany(
            "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            node_rows,
        )
        conn.executemany(
            "INSERT INTO df (term, doc_freq) VALUES (?, ?)",
            [(t, int(c)) for t, c in bm25.get("df", {}).items()],
        )
        conn.executemany(
            "INSERT INTO postings (term, slug, tf_title, tf_desc, tf_body) VALUES (?, ?, ?, ?, ?)",
            posting_rows,
        )

        edge_rows = []
        for src, outs in graph["adj"].items():
            for e in outs:
                edge_rows.append((src, e["to"], float(e["w"]), str(e["kind"])))
        conn.executemany("INSERT INTO edges (src, dst, weight, kind) VALUES (?, ?, ?, ?)", edge_rows)

        conn.executescript(
            """
            CREATE INDEX idx_postings_term ON postings(term);
            CREATE INDEX idx_postings_slug ON postings(slug);
            CREATE INDEX idx_edges_src ON edges(src);
            """
        )
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp, dst)
    return dst


def _sqlite_row_to_node(row: tuple) -> dict:
    return {
        "slug": row[0],
        "rel": row[1],
        "tree_branch": row[2],
        "description": row[3],
        "type": row[4],
        "confidence": row[5],
        "valid_from": row[6],
        "is_stub": bool(row[7]),
        "moved_to": row[8],
        "len_title": int(row[9]),
        "len_desc": int(row[10]),
        "len_body": int(row[11]),
    }


def load_graph_from_sqlite(kb_dir: Path, include_postings: bool = False) -> Optional[dict]:
    """从 .dream/brain.db 加载图元信息、节点和邻接表（默认不加载全量 postings，~2ms）。"""
    dbp = db_path(kb_dir)
    if not dbp.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        meta = dict(conn.execute("SELECT k, v FROM meta").fetchall())
        if str(meta.get("version")) != "1":
            return None
        bm25_meta = json.loads(meta.get("bm25_meta", "{}"))
        nodes: Dict[str, dict] = {}
        for row in conn.execute(
            "SELECT slug, rel, tree_branch, description, type, confidence, valid_from, is_stub, moved_to, len_title, len_desc, len_body FROM nodes"
        ):
            n = _sqlite_row_to_node(row)
            if include_postings:
                n["t_title"] = {}
                n["t_desc"] = {}
                n["t_body"] = {}
            nodes[n["slug"]] = n

        adj: Dict[str, List[dict]] = defaultdict(list)
        for src, dst, w, kind in conn.execute("SELECT src, dst, weight, kind FROM edges ORDER BY src, weight DESC, dst"):
            adj[src].append({"to": dst, "w": float(w), "kind": kind})

        df_map: Dict[str, int] = {}
        if include_postings:
            df_map = dict(conn.execute("SELECT term, doc_freq FROM df").fetchall())
            for term, slug, tf_t, tf_d, tf_b in conn.execute("SELECT term, slug, tf_title, tf_desc, tf_body FROM postings"):
                node = nodes.get(slug)
                if node is None:
                    continue
                if tf_t:
                    node["t_title"][term] = int(tf_t)
                if tf_d:
                    node["t_desc"][term] = int(tf_d)
                if tf_b:
                    node["t_body"][term] = int(tf_b)

        return {
            "version": 1,
            "built_at": meta.get("built_at", ""),
            "build_ms": float(meta.get("build_ms", 0.0)),
            "stats": json.loads(meta.get("stats", "{}")),
            "bm25": {
                "n_docs": int(bm25_meta.get("n_docs", 0)),
                "avg_title": float(bm25_meta.get("avg_title", 5.0)),
                "avg_desc": float(bm25_meta.get("avg_desc", 20.0)),
                "avg_body": float(bm25_meta.get("avg_body", 100.0)),
                "df": df_map,
            },
            "superseded": json.loads(meta.get("superseded", "[]")),
            "nodes": nodes,
            "adj": dict(adj),
        }
    except (sqlite3.Error, json.JSONDecodeError, ValueError):
        return None
    finally:
        conn.close()


def _load_sqlite_subgraph_for_query(
    kb_dir: Path,
    query: str,
    q_low: str,
    unique_q: List[str],
    synonym_groups: List[List[str]],
    hops: int,
    has_vectors: bool,
) -> Optional[dict]:
    """按查询词从 brain.db 精准抽取局部 postings + 所需节点 + 2 跳局部边（O(query_terms)，免全库加载）。"""
    dbp = db_path(kb_dir)
    if not dbp.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        meta = dict(conn.execute("SELECT k, v FROM meta").fetchall())
        if str(meta.get("version")) != "1":
            return None
        bm25_meta = json.loads(meta.get("bm25_meta", "{}"))
        superseded = json.loads(meta.get("superseded", "[]"))

        # 收集精确查询词 + 命中同义词组的全部候选词元
        cand_terms: Set[str] = set(unique_q)
        q_tok_set = set(unique_q)
        for grp in synonym_groups:
            triggered = False
            for phrase in grp:
                p_low = phrase.lower()
                if any("\u4e00" <= ch <= "\u9fff" for ch in phrase):
                    if phrase in query:
                        triggered = True
                        break
                else:
                    if p_low in q_tok_set or (len(p_low) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(p_low)}(?![a-z0-9])", q_low)):
                        triggered = True
                        break
            if triggered:
                for phrase in grp:
                    cand_terms.update(tokenize(phrase))

        df_map: Dict[str, int] = {}
        postings_by_slug: Dict[str, Tuple[Dict[str, int], Dict[str, int], Dict[str, int]]] = {}
        if cand_terms:
            term_list = list(cand_terms)
            ph = ",".join("?" for _ in term_list)
            for term, doc_freq in conn.execute(f"SELECT term, doc_freq FROM df WHERE term IN ({ph})", term_list):
                df_map[term] = int(doc_freq)
            hit_terms = [t for t, c in df_map.items() if c > 0]
            if hit_terms:
                ph2 = ",".join("?" for _ in hit_terms)
                for term, slug, tf_t, tf_d, tf_b in conn.execute(
                    f"SELECT term, slug, tf_title, tf_desc, tf_body FROM postings WHERE term IN ({ph2})",
                    hit_terms,
                ):
                    if slug not in postings_by_slug:
                        postings_by_slug[slug] = ({}, {}, {})
                    tt, td, tb = postings_by_slug[slug]
                    if tf_t:
                        tt[term] = int(tf_t)
                    if tf_d:
                        td[term] = int(tf_d)
                    if tf_b:
                        tb[term] = int(tf_b)

        # 加载候选节点（如启用向量融合则加载全部活节点元信息，不含 postings，仍极轻）
        nodes: Dict[str, dict] = {}
        if has_vectors:
            for row in conn.execute(
                "SELECT slug, rel, tree_branch, description, type, confidence, valid_from, is_stub, moved_to, len_title, len_desc, len_body FROM nodes"
            ):
                n = _sqlite_row_to_node(row)
                tt, td, tb = postings_by_slug.get(n["slug"], ({}, {}, {}))
                n["t_title"], n["t_desc"], n["t_body"] = tt, td, tb
                nodes[n["slug"]] = n
        else:
            needed_slugs = set(postings_by_slug.keys())
            if needed_slugs:
                slist = list(needed_slugs)
                ph_s = ",".join("?" for _ in slist)
                for row in conn.execute(
                    f"SELECT slug, rel, tree_branch, description, type, confidence, valid_from, is_stub, moved_to, len_title, len_desc, len_body FROM nodes WHERE slug IN ({ph_s})",
                    slist,
                ):
                    n = _sqlite_row_to_node(row)
                    tt, td, tb = postings_by_slug.get(n["slug"], ({}, {}, {}))
                    n["t_title"], n["t_desc"], n["t_body"] = tt, td, tb
                    nodes[n["slug"]] = n

        # 沿边按需拉取最多 hops 跳的局部邻接表与邻居节点（含存根透传目标）
        adj: Dict[str, List[dict]] = {}
        frontier: Set[str] = set(nodes.keys())
        fetched_edges: Set[str] = set()
        for _ in range(max(1, hops)):
            to_query = [s for s in frontier if s not in fetched_edges]
            if not to_query:
                break
            next_frontier: Set[str] = set()
            # SQLite parameter chunking (safe for any count)
            for i in range(0, len(to_query), 400):
                batch = to_query[i : i + 400]
                ph_e = ",".join("?" for _ in batch)
                for src, dst, w, kind in conn.execute(
                    f"SELECT src, dst, weight, kind FROM edges WHERE src IN ({ph_e}) ORDER BY weight DESC, dst",
                    batch,
                ):
                    adj.setdefault(src, []).append({"to": dst, "w": float(w), "kind": kind})
                    next_frontier.add(dst)
                fetched_edges.update(batch)
            missing_nodes = [s for s in next_frontier if s not in nodes]
            if missing_nodes:
                for i in range(0, len(missing_nodes), 400):
                    batch = missing_nodes[i : i + 400]
                    ph_n = ",".join("?" for _ in batch)
                    for row in conn.execute(
                        f"SELECT slug, rel, tree_branch, description, type, confidence, valid_from, is_stub, moved_to, len_title, len_desc, len_body FROM nodes WHERE slug IN ({ph_n})",
                        batch,
                    ):
                        n = _sqlite_row_to_node(row)
                        n["t_title"], n["t_desc"], n["t_body"] = {}, {}, {}
                        nodes[n["slug"]] = n
                        if n["is_stub"] and n["moved_to"]:
                            next_frontier.add(n["moved_to"])
                # 确保存根指向的活节点也在 nodes 里
                stub_targets = [
                    n["moved_to"]
                    for n in list(nodes.values())
                    if n["is_stub"] and n["moved_to"] and n["moved_to"] not in nodes
                ]
                if stub_targets:
                    ph_t = ",".join("?" for _ in stub_targets)
                    for row in conn.execute(
                        f"SELECT slug, rel, tree_branch, description, type, confidence, valid_from, is_stub, moved_to, len_title, len_desc, len_body FROM nodes WHERE slug IN ({ph_t})",
                        stub_targets,
                    ):
                        n = _sqlite_row_to_node(row)
                        n["t_title"], n["t_desc"], n["t_body"] = {}, {}, {}
                        nodes[n["slug"]] = n
            frontier = next_frontier

        return {
            "version": 1,
            "built_at": meta.get("built_at", ""),
            "build_ms": float(meta.get("build_ms", 0.0)),
            "stats": json.loads(meta.get("stats", "{}")),
            "bm25": {
                "n_docs": int(bm25_meta.get("n_docs", 0)),
                "avg_title": float(bm25_meta.get("avg_title", 5.0)),
                "avg_desc": float(bm25_meta.get("avg_desc", 20.0)),
                "avg_body": float(bm25_meta.get("avg_body", 100.0)),
                "df": df_map,
            },
            "superseded": superseded,
            "nodes": nodes,
            "adj": adj,
        }
    except (sqlite3.Error, json.JSONDecodeError, ValueError):
        return None
    finally:
        conn.close()


def _is_bridge_entity(term: str, query_terms: Set[str]) -> bool:
    """判定词元是否适合作为 SAG 2.0 查询期动态超边桥接实体（过滤查询词本身与过短泛词）。"""
    if not term or term in query_terms:
        return False
    if term in ASCII_STOPWORDS or term in CJK_STOPWORDS:
        return False
    # 纯 ASCII 需 >=3 字符（排除 2 位纯数字或短缩写噪声）
    if all(ord(c) < 128 for c in term):
        if len(term) < 3 or term.isdigit():
            return False
    elif len(term) < 2:
        return False
    return True


def _build_dynamic_hyperedges_sqlite(
    kb_dir: Path,
    seed_slugs: List[str],
    query_terms: Set[str],
    n_docs: int,
    existing_nodes: Dict[str, dict],
) -> Dict[str, List[dict]]:
    """SAG 2.0 风格查询期动态实体超边：通过 SQL JOIN postings 按共享高 IDF 稀有实体临时桥接未显式互链笔记。"""
    if not seed_slugs or n_docs < 2:
        return {}
    dbp = db_path(kb_dir)
    if not dbp.is_file():
        return {}
    max_df = min(8, max(2, int(n_docs * 0.08)))
    max_idf = _bm25_idf(2, max(2, n_docs))
    try:
        conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        ph = ",".join("?" for _ in seed_slugs)
        sql = f"""
            SELECT p1.slug, p2.slug, p1.term, d.doc_freq
            FROM postings p1
            JOIN df d ON d.term = p1.term
            JOIN postings p2 ON p2.term = p1.term AND p2.slug != p1.slug
            JOIN nodes n2 ON n2.slug = p2.slug AND n2.is_stub = 0
            WHERE p1.slug IN ({ph})
              AND d.doc_freq BETWEEN 2 AND ?
              AND (p1.tf_title > 0 OR p1.tf_desc > 0 OR p1.tf_body >= 2)
              AND (p2.tf_title > 0 OR p2.tf_desc > 0 OR p2.tf_body >= 2)
            ORDER BY d.doc_freq ASC, p1.term ASC
        """
        pair_entities: Dict[Tuple[str, str], List[Tuple[float, str]]] = defaultdict(list)
        per_src_terms: Dict[str, Set[str]] = defaultdict(set)
        for src, dst, term, doc_freq in conn.execute(sql, [*seed_slugs, max_df]):
            if not _is_bridge_entity(term, query_terms):
                continue
            if len(per_src_terms[src]) >= 10 and term not in per_src_terms[src]:
                continue
            per_src_terms[src].add(term)
            idf = _bm25_idf(int(doc_freq), n_docs)
            ratio = min(1.0, idf / max(1e-6, max_idf))
            w = 0.24 + 0.30 * ratio
            pair_entities[(src, dst)].append((w, term))

        missing_dsts = [dst for (_, dst) in pair_entities if dst not in existing_nodes]
        if missing_dsts:
            uniq_m = list(dict.fromkeys(missing_dsts))
            for i in range(0, len(uniq_m), 400):
                batch = uniq_m[i : i + 400]
                ph_m = ",".join("?" for _ in batch)
                for row in conn.execute(
                    f"SELECT slug, rel, tree_branch, description, type, confidence, valid_from, is_stub, moved_to, len_title, len_desc, len_body FROM nodes WHERE slug IN ({ph_m})",
                    batch,
                ):
                    n = _sqlite_row_to_node(row)
                    n["t_title"], n["t_desc"], n["t_body"] = {}, {}, {}
                    existing_nodes[n["slug"]] = n

        out: Dict[str, List[dict]] = defaultdict(list)
        for (src, dst), ents in pair_entities.items():
            ents.sort(key=lambda x: (-x[0], x[1]))
            best_w, best_term = ents[0]
            # 多实体共同桥接时温和叠加，封顶 0.72（仍低于显式 wikilink=1.0）
            total_w = min(0.72, round(best_w + sum(w * 0.28 for w, _ in ents[1:3]), 4))
            label_terms = "+".join(t for _, t in ents[:2])
            out[src].append({"to": dst, "w": total_w, "kind": f"hyperedge:{label_terms}"})
        return dict(out)
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _build_dynamic_hyperedges_memory(
    nodes: Dict[str, dict],
    df: Dict[str, int],
    seed_slugs: List[str],
    query_terms: Set[str],
    n_docs: int,
) -> Dict[str, List[dict]]:
    """内存图谱版查询期动态实体超边（与 SQLite 版口径严格一致，供单测与旧版 JSON 复用）。"""
    if not seed_slugs or n_docs < 2:
        return {}
    max_df = min(8, max(2, int(n_docs * 0.08)))
    max_idf = _bm25_idf(2, max(2, n_docs))

    # 收集每个候选稀有实体在哪些活节点里高显著出现
    seed_terms: Dict[str, List[Tuple[int, str]]] = {}
    needed_terms: Set[str] = set()
    for src in seed_slugs:
        node = nodes.get(src)
        if not node or node.get("is_stub"):
            continue
        tt, td, tb = node.get("t_title", {}), node.get("t_desc", {}), node.get("t_body", {})
        cands: List[Tuple[int, str]] = []
        for term in set(tt) | set(td) | set(tb):
            if not _is_bridge_entity(term, query_terms):
                continue
            doc_freq = int(df.get(term, 0))
            if not (2 <= doc_freq <= max_df):
                continue
            if tt.get(term, 0) > 0 or td.get(term, 0) > 0 or tb.get(term, 0) >= 2:
                cands.append((doc_freq, term))
        cands.sort()
        cands = cands[:10]
        seed_terms[src] = cands
        for _, term in cands:
            needed_terms.add(term)

    if not needed_terms:
        return {}

    term_to_dsts: Dict[str, List[str]] = defaultdict(list)
    for slug, node in nodes.items():
        if node.get("is_stub"):
            continue
        tt, td, tb = node.get("t_title", {}), node.get("t_desc", {}), node.get("t_body", {})
        for term in needed_terms:
            if tt.get(term, 0) > 0 or td.get(term, 0) > 0 or tb.get(term, 0) >= 2:
                term_to_dsts[term].append(slug)

    pair_entities: Dict[Tuple[str, str], List[Tuple[float, str]]] = defaultdict(list)
    for src, cands in seed_terms.items():
        for doc_freq, term in cands:
            idf = _bm25_idf(doc_freq, n_docs)
            ratio = min(1.0, idf / max(1e-6, max_idf))
            w = 0.24 + 0.30 * ratio
            for dst in term_to_dsts.get(term, ()):
                if dst != src:
                    pair_entities[(src, dst)].append((w, term))

    out: Dict[str, List[dict]] = defaultdict(list)
    for (src, dst), ents in pair_entities.items():
        ents.sort(key=lambda x: (-x[0], x[1]))
        best_w, _ = ents[0]
        total_w = min(0.72, round(best_w + sum(w * 0.28 for w, _ in ents[1:3]), 4))
        label_terms = "+".join(t for _, t in ents[:2])
        out[src].append({"to": dst, "w": total_w, "kind": f"hyperedge:{label_terms}"})
    return dict(out)


def load_or_build_graph(kb_dir: Path) -> dict:
    loaded = load_graph_from_sqlite(kb_dir, include_postings=False)
    if loaded is not None:
        return loaded
    gp = graph_path(kb_dir)
    if gp.is_file():
        data = export_sessions.load_json_file(gp, None)
        if isinstance(data, dict) and data.get("version") == 1 and "nodes" in data:
            return data
    return build_brain_graph(kb_dir)


# ---------------------------------------------------------------------------
# 激活扩散召回（Tree Scope + BM25F Seed + 2-Hop PPR + ACT-R Decay + Gate）
# ---------------------------------------------------------------------------

def _bm25_tf(tf: int, dl: int, avgdl: float, k1: float = 1.4, b: float = 0.65) -> float:
    if tf <= 0 or avgdl <= 0:
        return 0.0
    return (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / avgdl)))


def _recency_factor(valid_from: str, note_type: str, today: datetime.date) -> float:
    """艾宾浩斯温和遗忘因子：军规极慢衰减，一次性 case 温和沉底（保底 0.72 不丢失）。"""
    if not valid_from or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", valid_from):
        return 0.92
    try:
        vf = datetime.date.fromisoformat(valid_from)
    except ValueError:
        return 0.92
    age_days = max(0, (today - vf).days)
    half_life = TYPE_HALF_LIFE_DAYS.get(note_type, 240.0)
    decay = math.exp(-math.log(2) * (age_days / half_life))
    return 0.72 + 0.28 * decay


def _hebbian_node_boost(slug: str, activity: dict, now: datetime.datetime) -> float:
    """ACT-R 访问强化增益：越常被真用、越近被用，基线越强（上限 +35%）。"""
    info = activity.get("nodes", {}).get(slug)
    if not isinstance(info, dict):
        return 1.0
    strength = float(info.get("strength", info.get("count", 0)))
    if strength <= 0:
        return 1.0
    recency = 1.0
    last_dt = export_sessions.parse_iso_dt(str(info.get("last_accessed", "")))
    if last_dt:
        days = max(0.0, (now - last_dt).total_seconds() / 86400.0)
        recency = 0.5 + 0.5 * math.exp(-days / 45.0)
    return min(1.35, 1.0 + 0.12 * math.log1p(strength) * recency)


def recall_memories(
    kb_dir: Path,
    query: str,
    cwd: str = "",
    top_k: int = DEFAULT_TOP_K,
    threshold: float = DEFAULT_THRESHOLD,
    alpha: float = DEFAULT_ALPHA,
    hops: int = DEFAULT_HOPS,
    graph: Optional[dict] = None,
    now: Optional[datetime.datetime] = None,
) -> dict:
    """执行类人脑图激活扩散召回，返回激活卡片列表与完整传播轨迹。"""
    t0 = time.perf_counter()
    now = now or datetime.datetime.now().astimezone()
    today = now.date()

    q_tokens = tokenize(query)
    unique_q = list(dict.fromkeys(q_tokens))
    if not query or not query.strip():
        return {
            "query": query,
            "tokens": [],
            "scope_branch": None,
            "hybrid_mode": "bm25",
            "activated": [],
            "below_gate_top": None,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    q_low = query.lower()
    synonym_groups = load_synonyms(kb_dir)
    embed_cfg = get_embed_config(for_build=False)
    has_vectors = embed_cfg["provider"] in ("ollama", "openai") and vectors_path(kb_dir).is_file()

    used_sqlite_subgraph = False
    if graph is None:
        if db_path(kb_dir).is_file():
            graph = _load_sqlite_subgraph_for_query(
                kb_dir=kb_dir,
                query=query,
                q_low=q_low,
                unique_q=unique_q,
                synonym_groups=synonym_groups,
                hops=hops,
                has_vectors=has_vectors,
            )
            used_sqlite_subgraph = graph is not None
        if graph is None:
            gp = graph_path(kb_dir)
            if gp.is_file():
                graph = export_sessions.load_json_file(gp, None)
            if not isinstance(graph, dict) or "nodes" not in graph:
                graph = build_brain_graph(kb_dir)

    activity = load_activity(kb_dir)

    nodes: Dict[str, dict] = graph["nodes"]
    adj: Dict[str, List[dict]] = graph["adj"]
    bm25 = graph["bm25"]
    superseded_set: Set[str] = set(graph.get("superseded", []))

    # 树作用域定界（cwd -> projects/<proj>）
    scope_branch: Optional[str] = None
    if cwd:
        proj_map = export_sessions.load_project_map(kb_dir)
        proj_hint, target_dir = export_sessions.infer_project_and_target(cwd, kb_dir, proj_map)
        if target_dir.startswith("projects/"):
            scope_branch = f"projects/{proj_hint}"

    # 1. Layer A：BM25F 多字段种子点火 + 同义词组扩展 A^(0)
    n_docs = max(1, int(bm25.get("n_docs", 1)))
    df: Dict[str, int] = bm25.get("df", {})
    avg_t = max(1.0, float(bm25.get("avg_title", 5.0)))
    avg_d = max(1.0, float(bm25.get("avg_desc", 20.0)))
    avg_b = max(1.0, float(bm25.get("avg_body", 100.0)))

    # 仅保留在知识库中出现过的精确查询词以计算最大可能得分
    idf_map: Dict[str, float] = {}
    for tok in unique_q:
        doc_freq = int(df.get(tok, 0))
        if doc_freq > 0:
            idf_map[tok] = _bm25_idf(doc_freq, n_docs)

    triggered_syn_groups = _expand_query_synonyms(query, q_low, unique_q, synonym_groups, df, n_docs)

    bm25_raw: Dict[str, float] = {}
    matched_terms_by_node: Dict[str, List[str]] = {}

    if idf_map or triggered_syn_groups:
        # 理想单文档命中所有有效查询词的参考尺度（同义词组仅在无精确词命中 df 时补入参考 IDF）
        total_query_idf = sum(idf_map.values())
        for grp in triggered_syn_groups:
            if not grp["exact_toks"] and grp["exp_idfs"]:
                total_query_idf += max(grp["exp_idfs"].values())

        for slug, node in nodes.items():
            if node.get("is_stub"):
                continue
            t_title = node.get("t_title", {})
            t_desc = node.get("t_desc", {})
            t_body = node.get("t_body", {})
            lt = int(node.get("len_title", 0))
            ld = int(node.get("len_desc", 0))
            lb = int(node.get("len_body", 0))

            score = 0.0
            matched: List[str] = []
            exact_tok_scores: Dict[str, float] = {}
            matched_idf = 0.0

            for tok, idf in idf_map.items():
                tf_t = int(t_title.get(tok, 0))
                tf_d = int(t_desc.get(tok, 0))
                tf_b = int(t_body.get(tok, 0))
                if tf_t or tf_d or tf_b:
                    matched.append(tok)
                    matched_idf += idf
                    field_score = (
                        3.2 * _bm25_tf(tf_t, lt, avg_t)
                        + 2.0 * _bm25_tf(tf_d, ld, avg_d)
                        + 1.0 * _bm25_tf(tf_b, lb, avg_b)
                    )
                    tok_s = idf * field_score
                    exact_tok_scores[tok] = tok_s
                    score += tok_s

            # 同义词组软权重扩展（0.75×）：取组内精确命中与同义扩展的较大值，保证精确命中始终优于同等条件的同义扩展
            for grp in triggered_syn_groups:
                exact_hits_in_grp = [t for t in grp["exact_toks"] if t in exact_tok_scores]
                exact_grp_score = sum(exact_tok_scores[t] for t in exact_hits_in_grp)
                grp_hits: List[Tuple[float, float, str]] = []
                for tok, idf in grp["exp_idfs"].items():
                    tf_t = int(t_title.get(tok, 0))
                    tf_d = int(t_desc.get(tok, 0))
                    tf_b = int(t_body.get(tok, 0))
                    if tf_t or tf_d or tf_b:
                        field_score = (
                            3.2 * _bm25_tf(tf_t, lt, avg_t)
                            + 2.0 * _bm25_tf(tf_d, ld, avg_d)
                            + 1.0 * _bm25_tf(tf_b, lb, avg_b)
                        )
                        grp_hits.append((idf * field_score, idf, tok))
                if grp_hits:
                    grp_hits.sort(key=lambda x: -x[0])
                    best_s, best_idf, best_tok = grp_hits[0]
                    bonus_s = 0.25 * grp_hits[1][0] if len(grp_hits) > 1 else 0.0
                    syn_grp_score = SYNONYM_WEIGHT * (best_s + bonus_s)
                    if syn_grp_score > exact_grp_score:
                        score += syn_grp_score - exact_grp_score
                        if not exact_hits_in_grp:
                            matched_idf += SYNONYM_WEIGHT * best_idf
                        matched.append(f"~{best_tok}")

            if score <= 0:
                continue

            # 精确 slug / 短语点名加成
            if slug.lower() in q_low:
                score *= 1.6

            # 覆盖率校准：命中多个高信息量查询词时能量饱满，仅撞中 1 个常见词时受抑制
            coverage = min(1.0, matched_idf / max(1e-6, total_query_idf))
            # 归一化种子能量（实测单强匹配约 0.8~1.3，弱误撞 < 0.25）
            bm25_energy = (score / (3.2 * max(total_query_idf, 3.5))) * (0.45 + 0.55 * coverage)
            bm25_raw[slug] = bm25_energy
            matched_terms_by_node[slug] = matched

    # 1b. Layer B：可选 Embedding 语义种子融合（严格超时 fail-open，失败静默退回 Layer A）
    hybrid_mode = "bm25"
    sem_scores: Dict[str, float] = {}
    model_vectors: Dict[str, List[float]] = {}
    if embed_cfg["provider"] in ("ollama", "openai"):
        cached_vecs = load_vectors(kb_dir)
        model_name = embed_cfg["model"]
        for slug, rec in cached_vecs.items():
            node = nodes.get(slug)
            if node and not node.get("is_stub") and rec.get("model") == model_name:
                model_vectors[slug] = rec["vector"]
        if model_vectors:
            try:
                q_vecs = embed_texts([query], embed_cfg)
                q_vec = q_vecs[0] if q_vecs else None
            except Exception:
                q_vec = None
            if q_vec:
                hybrid_mode = "semantic+bm25"
                for slug, vec in model_vectors.items():
                    cos = _cosine_similarity(q_vec, vec)
                    sem_seed = max(0.0, (cos - 0.35) / 0.55)
                    if sem_seed > 0.0:
                        sem_scores[slug] = sem_seed

    # 融合 BM25F 与语义种子，并施加树作用域偏置（cwd 先验）
    raw_seeds: Dict[str, float] = {}
    candidate_seed_slugs = set(bm25_raw) | set(sem_scores)
    for slug in candidate_seed_slugs:
        node = nodes.get(slug)
        if not node or node.get("is_stub"):
            continue
        b_val = bm25_raw.get(slug, 0.0)
        s_val = sem_scores.get(slug, 0.0)

        if hybrid_mode == "semantic+bm25" and slug in model_vectors:
            if b_val > 0.0:
                norm_energy = 0.65 * b_val + 0.35 * s_val
                if s_val >= 0.20:
                    norm_energy = max(norm_energy, 0.85 * s_val)
            elif s_val >= 0.20:
                norm_energy = 0.85 * s_val
            else:
                continue
        else:
            norm_energy = b_val

        if scope_branch:
            branch = node.get("tree_branch", "")
            if branch == scope_branch:
                norm_energy *= 1.22
            elif branch in ("lessons", "meta"):
                norm_energy *= 1.04
            elif branch.startswith("projects/"):
                norm_energy *= 0.72

        if norm_energy >= 0.06:
            raw_seeds[slug] = norm_energy

    if not raw_seeds:
        return {
            "query": query,
            "tokens": unique_q,
            "scope_branch": scope_branch,
            "hybrid_mode": hybrid_mode,
            "activated": [],
            "below_gate_top": None,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    # 仅保留 Top-12 最强种子点火，防止全图微弱背景噪声叠加
    top_seed_items = sorted(raw_seeds.items(), key=lambda x: -x[1])[:12]
    seed_energy: Dict[str, float] = dict(top_seed_items)

    # 1c. SAG 2.0 查询期动态实体超边（对 Top-4 强种子，按共享高 IDF 实体临时桥接未显式互链笔记）
    strong_seed_slugs = [s for s, val in top_seed_items[:4] if val >= 0.25]
    q_term_set = set(unique_q)
    for grp in triggered_syn_groups:
        q_term_set.update(grp["exp_idfs"].keys())
    if strong_seed_slugs:
        if used_sqlite_subgraph:
            dyn_edges = _build_dynamic_hyperedges_sqlite(
                kb_dir=kb_dir,
                seed_slugs=strong_seed_slugs,
                query_terms=q_term_set,
                n_docs=n_docs,
                existing_nodes=nodes,
            )
        else:
            dyn_edges = _build_dynamic_hyperedges_memory(
                nodes=nodes,
                df=df,
                seed_slugs=strong_seed_slugs,
                query_terms=q_term_set,
                n_docs=n_docs,
            )
        if dyn_edges:
            adj = {k: list(v) for k, v in adj.items()}
            for src, h_list in dyn_edges.items():
                existing_dsts = {e["to"] for e in adj.get(src, [])}
                # 每个强种子最多保留 Top-4 最强动态超边，防止稀释图结构
                h_sorted = sorted(h_list, key=lambda e: (-e["w"], e["to"]))
                added = 0
                for he in h_sorted:
                    if he["to"] not in existing_dsts:
                        adj.setdefault(src, []).append(he)
                        existing_dsts.add(he["to"])
                        added += 1
                        if added >= 4:
                            break

    # 2. 激活扩散（2-hop Cumulative Spreading Activation / Truncated Katz，静态边与动态超边分通道归一化防稀释）
    # E^(0) = seed, E^(h) = alpha * W^T * E^(h-1), Total = E^(0) + E^(1) + E^(2)
    frontier: Dict[str, float] = dict(seed_energy)
    spread_accum: Dict[str, float] = defaultdict(float)
    # paths[node] = list of (energy_delta, via_slug, kind, hop)
    prop_traces: Dict[str, List[Tuple[float, str, str, int]]] = defaultdict(list)

    for hop in range(1, max(0, hops) + 1):
        next_frontier: Dict[str, float] = defaultdict(float)
        hop_scale = alpha if hop == 1 else (alpha * 0.75)
        for src, energy in frontier.items():
            if energy < 0.08:
                continue
            outs = adj.get(src)
            if not outs:
                continue
            static_outs = [e for e in outs if not str(e["kind"]).startswith("hyperedge:")]
            hyper_outs = [e for e in outs if str(e["kind"]).startswith("hyperedge:")]
            # 静态边与动态超边分通道归一化：新增动态超边绝不稀释显式 wikilink / hebbian 能量
            channels = []
            if static_outs:
                channels.append((static_outs, sum(e["w"] for e in static_outs) ** 0.62, 1.0))
            if hyper_outs and hop == 1:
                channels.append((hyper_outs, sum(e["w"] for e in hyper_outs) ** 0.62, 0.78))
            for ch_edges, deg_norm, ch_scale in channels:
                if deg_norm <= 0:
                    continue
                for edge in ch_edges:
                    dst = edge["to"]
                    w = float(edge["w"])
                    kind = str(edge["kind"])
                    # 若目标是存根，立即透传到目标活节点
                    if nodes.get(dst, {}).get("is_stub"):
                        mt = nodes[dst].get("moved_to", "")
                        if mt and mt in nodes:
                            dst = mt
                            kind = f"{kind}→moved_to"
                    if dst == src:
                        continue
                    delta = hop_scale * ch_scale * energy * (w / deg_norm)
                    if delta >= 0.025:
                        next_frontier[dst] += delta
                        spread_accum[dst] += delta
                        prop_traces[dst].append((delta, src, kind, hop))
        frontier = dict(next_frontier)

    # 3. 存根清零 + superseded 抑制 + ACT-R 强度与艾宾浩斯遗忘调权
    all_candidates = set(seed_energy) | set(spread_accum)
    scored: List[dict] = []
    for slug in all_candidates:
        node = nodes.get(slug)
        if not node or node.get("is_stub"):
            continue
        seed_val = seed_energy.get(slug, 0.0)
        spread_val = spread_accum.get(slug, 0.0)
        # 总激活能量：直接点火 + 图传播汇聚（限制传播叠加封顶防止高密度团簇爆炸）
        combined_energy = seed_val + min(0.85, spread_val)

        # 抑制已被取代的旧节点（除非用户明确点名旧 slug）
        inhibited = False
        if slug in superseded_set and slug.lower() not in q_low:
            combined_energy *= 0.35
            inhibited = True

        type_mult = TYPE_PRIORS.get(node.get("type", ""), 1.0)
        conf_mult = CONFIDENCE_FACTORS.get(node.get("confidence", "medium"), 1.0)
        rec_mult = _recency_factor(node.get("valid_from", ""), node.get("type", ""), today)
        heb_mult = _hebbian_node_boost(slug, activity, now)

        final_score = combined_energy * type_mult * conf_mult * rec_mult * heb_mult

        # 整理最强传播路径（去重、按贡献降序）
        traces = sorted(prop_traces.get(slug, []), key=lambda x: -x[0])
        via_list: List[dict] = []
        seen_via: Set[str] = set()
        for delta, src, kind, hop in traces:
            if src in seen_via:
                continue
            seen_via.add(src)
            via_list.append({"from": src, "kind": kind, "hop": hop, "delta": round(delta, 3)})
            if len(via_list) >= 3:
                break

        scored.append(
            {
                "slug": slug,
                "rel": node["rel"],
                "tree_branch": node["tree_branch"],
                "type": node.get("type") or "note",
                "confidence": node.get("confidence") or "medium",
                "valid_from": node.get("valid_from") or "",
                "description": node.get("description") or "",
                "score": round(final_score, 3),
                "seed_score": round(seed_val, 3),
                "semantic_score": round(sem_scores.get(slug, 0.0), 3),
                "spread_score": round(spread_val, 3),
                "matched_terms": matched_terms_by_node.get(slug, [])[:8],
                "via": via_list,
                "inhibited": inhibited,
                "multipliers": {
                    "type": round(type_mult, 2),
                    "confidence": round(conf_mult, 2),
                    "recency": round(rec_mult, 2),
                    "hebbian": round(heb_mult, 2),
                },
            }
        )

    scored.sort(key=lambda x: (-x["score"], -x["seed_score"], x["slug"]))

    # 4. 丘脑门控：低于阈值完全静默
    activated = [item for item in scored if item["score"] >= threshold][:top_k]
    below_top = scored[0] if (not activated and scored) else None

    return {
        "query": query,
        "tokens": unique_q,
        "scope_branch": scope_branch,
        "hybrid_mode": hybrid_mode,
        "threshold": threshold,
        "activated": activated,
        "below_gate_top": (
            {"slug": below_top["slug"], "score": below_top["score"]} if below_top else None
        ),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


# ---------------------------------------------------------------------------
# 赫布在线强化（Hebbian Reinforcement）
# ---------------------------------------------------------------------------

def reinforce_memories(kb_dir: Path, slugs: Sequence[str], now: Optional[datetime.datetime] = None) -> dict:
    """记录某次任务中被实际读取/采用的笔记：强化节点基线，并在共同激活的节点对之间建立/增强赫布边。"""
    now = now or datetime.datetime.now().astimezone()
    ts = now.isoformat(timespec="seconds")
    clean = list(dict.fromkeys(kb_validate.normalize_slug(s) for s in slugs if s.strip()))
    activity = load_activity(kb_dir)

    nodes_act = activity.setdefault("nodes", {})
    for slug in clean:
        rec = nodes_act.get(slug, {"count": 0, "strength": 0.0})
        rec["count"] = int(rec.get("count", 0)) + 1
        rec["strength"] = round(float(rec.get("strength", 0.0)) + 1.0, 4)
        rec["last_accessed"] = ts
        nodes_act[slug] = rec

    coacts = activity.setdefault("coactivations", {})
    new_pairs: List[str] = []
    for i in range(len(clean)):
        for j in range(i + 1, len(clean)):
            a, b = sorted((clean[i], clean[j]))
            pk = f"{a}|{b}"
            rec = coacts.get(pk, {"count": 0, "strength": 0.0})
            rec["count"] = int(rec.get("count", 0)) + 1
            rec["strength"] = round(float(rec.get("strength", 0.0)) + 1.0, 4)
            rec["last_coactivated"] = ts
            coacts[pk] = rec
            new_pairs.append(pk)

    save_activity(kb_dir, activity)
    return {"reinforced_nodes": clean, "reinforced_pairs": new_pairs, "timestamp": ts}


def _safe_session_filename(session_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (session_id or "").strip()).lstrip(".")
    return (cleaned[:80] or "default") + ".json"


def _cleanup_old_session_files(sess_dir: Path, now_ts: float, max_age_days: int = SESSION_MAX_AGE_DAYS) -> int:
    if not sess_dir.is_dir():
        return 0
    cutoff = now_ts - max_age_days * 86400.0
    removed = 0
    try:
        entries = list(sess_dir.glob("*.json"))
    except OSError:
        return 0
    for p in entries:
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def run_claude_read_hook(
    kb_dir: Path,
    payload: dict,
    now: Optional[datetime.datetime] = None,
) -> Optional[dict]:
    """Claude Code PostToolUse(Read) 在线赫布强化钩子（静默记账，严格 fail-open）。"""
    if os.environ.get("AGENT_DREAM_NO_HOOK") == "1":
        return None
    if not isinstance(payload, dict):
        return None

    tool_name = payload.get("tool_name")
    if tool_name is not None and str(tool_name).strip().lower() != "read":
        return None

    tool_input = payload.get("tool_input")
    raw_path = ""
    if isinstance(tool_input, dict):
        raw_path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
    if not raw_path:
        raw_path = str(payload.get("file_path") or payload.get("path") or "").strip()
    if not raw_path:
        return None

    try:
        kb_root = kb_dir.expanduser().resolve()
        target = Path(raw_path).expanduser().resolve()
        rel = target.relative_to(kb_root)
    except (OSError, ValueError):
        return None

    if target.suffix.lower() != ".md" or target.name == kb_validate.INDEX_NAME:
        return None
    if len(rel.parts) < 2 or rel.parts[0] not in ("projects", "lessons", "meta"):
        return None
    if any(part.startswith(".") for part in rel.parts[:-1]):
        return None
    if not target.is_file():
        return None

    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    _, body = kb_validate.split_frontmatter(text)
    if kb_validate.is_stub_body(body):
        return None

    slug = target.stem
    now = now or datetime.datetime.now().astimezone()
    ts = now.isoformat(timespec="seconds")

    sess_dir = session_activations_dir(kb_root)
    _cleanup_old_session_files(sess_dir, now.timestamp(), max_age_days=SESSION_MAX_AGE_DAYS)

    session_id = str(payload.get("session_id") or "default").strip() or "default"
    sess_file = sess_dir / _safe_session_filename(session_id)
    sess_data = export_sessions.load_json_file(sess_file, {})
    if not isinstance(sess_data, dict):
        sess_data = {}
    prev_raw = sess_data.get("slugs", [])
    prev_slugs = [
        s for s in prev_raw if isinstance(s, str) and s.strip() and s != slug
    ] if isinstance(prev_raw, list) else []

    coact_slugs = [slug] + prev_slugs[-MAX_SESSION_COACT_WINDOW:]
    res = reinforce_memories(kb_root, coact_slugs, now=now)

    updated_slugs = (prev_slugs + [slug])[-20:]
    export_sessions.save_json_file(
        sess_file,
        {"session_id": session_id, "updated_at": ts, "slugs": updated_slugs},
    )
    return res


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def print_recall_human(res: dict, explain: bool = False) -> None:
    items = res["activated"]
    if not items:
        if explain:
            top_b = res.get("below_gate_top")
            top_s = f" (best below gate: {top_b['slug']}={top_b['score']})" if top_b else ""
            print(f"[SILENT] 低于丘脑门控阈值 {res.get('threshold')}，不注入记忆{top_s} [{res['elapsed_ms']}ms]")
        return

    scope_s = f" | scope={res['scope_branch']}" if res.get("scope_branch") else ""
    mode_s = f" | {res['hybrid_mode']}" if res.get("hybrid_mode") and res["hybrid_mode"] != "bm25" else ""
    print(f"=== 联想激活 ({len(items)} 条{scope_s}{mode_s} | {res['elapsed_ms']}ms) ===")
    for idx, it in enumerate(items, 1):
        role_tag = "直击+扩散" if (it["seed_score"] > 0 and it["via"]) else ("直击种子" if it["seed_score"] > 0 else "纯图联想")
        desc = it["description"]
        if len(desc) > 110:
            desc = desc[:107].rstrip() + "..."
        print(f"{idx}. [[{it['slug']}]] ({it['rel']}) | score={it['score']} [{role_tag}] [{it['type']}]")
        print(f"   摘要: {desc}")
        if explain:
            m = it["multipliers"]
            terms_s = ", ".join(it["matched_terms"]) if it["matched_terms"] else "(无直接词命中，全靠图传播点亮)"
            sem_s = f" sem={it['semantic_score']}" if it.get("semantic_score") else ""
            print(
                f"   能量: seed={it['seed_score']}{sem_s} spread={it['spread_score']} "
                f"| 乘子(type={m['type']}, conf={m['confidence']}, rec={m['recency']}, heb={m['hebbian']})"
            )
            print(f"   命中词: {terms_s}")
            if it["via"]:
                via_s = " ; ".join(f"← [[{v['from']}]] ({v['kind']}, hop{v['hop']}, +{v['delta']})" for v in it["via"])
                print(f"   传播路: {via_s}")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="agent-dream 类人脑记忆图谱与激活扩散召回引擎。")
    parser.add_argument("--kb-dir", default=None, help="知识库根目录（默认 KB_DIR 或 ~/knowledge）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="从 Markdown 重建 SQLite 图索引 (.dream/brain.db)")
    p_build.add_argument("--prune", action="store_true", help="同时执行睡眠期突触稳态修剪与未挖掘 transcript 赫布共读挖掘")
    p_build.add_argument("--mine-transcripts", action="store_true", default=None, help="显式挖掘 .dream/transcripts/*.txt 共现赫布边")
    embed_group = p_build.add_mutually_exclusive_group()
    embed_group.add_argument("--embed", dest="embed", action="store_true", help="构建时同步增量更新 .dream/brain_vectors.json")
    embed_group.add_argument("--no-embed", dest="embed", action="store_false", help="显式跳过向量嵌入更新")
    p_build.set_defaults(embed=None)

    p_recall = sub.add_parser("recall", help="按输入做激活扩散联想召回")
    p_recall.add_argument("query", help="用户输入或问题描述")
    p_recall.add_argument("--cwd", default="", help="当前工作目录（用于树作用域先验偏置）")
    p_recall.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    p_recall.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="丘脑门控阈值")
    p_recall.add_argument("--alpha", type=float, default=DEFAULT_ALPHA, help="图扩散系数 (0..1)")
    p_recall.add_argument("--hops", type=int, default=DEFAULT_HOPS, help="扩散跳数（默认 2）")
    p_recall.add_argument("--explain", action="store_true", help="打印能量拆解与图传播路径")
    p_recall.add_argument("--json", action="store_true", help="以 JSON 输出")

    p_reinf = sub.add_parser("reinforce", help="对本次实际用到的笔记执行赫布强化与共现建边")
    p_reinf.add_argument("slugs", nargs="+", help="被读取/采用的笔记 slug 列表")
    p_reinf.add_argument("--rebuild", action="store_true", help="强化后立即重建图索引使新赫布边生效")

    p_hook = sub.add_parser("hook", help="Claude Code UserPromptSubmit 钩子模式（读 stdin JSON，达标输出轻量联想上下文，否则静默）")
    p_hook.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    p_hook.add_argument("--primary-threshold", type=float, default=DEFAULT_HOOK_PRIMARY_THRESHOLD)
    p_hook.add_argument("--neighbor-threshold", type=float, default=DEFAULT_HOOK_NEIGHBOR_THRESHOLD)

    sub.add_parser("hook-read", help="Claude Code PostToolUse(Read) 在线赫布强化钩子（读 stdin JSON，无 stdout，严格 fail-open）")

    sub.add_parser("stats", help="查看图拓扑统计与热门枢纽节点")

    p_eval = sub.add_parser("eval", help="基于 .dream/eval/recall.jsonl 评测召回质量（Hit@1/3/5 与 MRR）")
    p_eval.add_argument("--file", default="", help="评测集 JSONL 路径（默认 $KB_DIR/.dream/eval/recall.jsonl）")
    p_eval.add_argument("--top-k", type=int, default=5, help="每条查询拉取的候选数上限（默认 5）")
    p_eval.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD, help="丘脑门控阈值（默认与线上一致）")
    p_eval.add_argument("--alpha", type=float, default=DEFAULT_ALPHA, help="图扩散系数 (0..1)")
    p_eval.add_argument("--hops", type=int, default=DEFAULT_HOPS, help="扩散跳数（默认 2）")
    p_eval.add_argument("--json", action="store_true", help="以 JSON 输出评测结果")
    return parser.parse_args(argv)


def eval_recall(
    kb_dir: Path,
    eval_file: Optional[Path] = None,
    default_top_k: int = 5,
    threshold: float = DEFAULT_THRESHOLD,
    alpha: float = DEFAULT_ALPHA,
    hops: int = DEFAULT_HOPS,
) -> Dict[str, Any]:
    """运行离线召回基准评测（Hit@1 / Hit@3 / Hit@5 / MRR），零外部依赖。

    JSONL 每行格式：
      {"query": "查询文本", "expected": ["slug-a", "slug-b"], "cwd": "/可选目录", "top_k": 5}
    亦兼容单字符串 `"expected": "slug-a"` 或 `"slug": "slug-a"`。
    """
    ef = eval_file if eval_file is not None else (kb_dir / ".dream" / "eval" / "recall.jsonl")
    if not ef.is_file():
        return {"cases": 0, "skipped": "no-eval-file", "eval_file": str(ef)}

    try:
        raw_text = ef.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"cases": 0, "skipped": f"unreadable-eval-file: {exc}", "eval_file": str(ef)}

    cases: List[Dict[str, Any]] = []
    for raw in raw_text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith("//"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        query = str(obj.get("query") or "").strip()
        exp_raw = obj.get("expected") if obj.get("expected") is not None else obj.get("slug")
        if isinstance(exp_raw, str):
            expected = [exp_raw.strip()] if exp_raw.strip() else []
        elif isinstance(exp_raw, list):
            expected = [str(x).strip() for x in exp_raw if x is not None and str(x).strip()]
        else:
            expected = []
        if not query or not expected:
            continue
        tk_raw = obj.get("top_k")
        tk = default_top_k
        if tk_raw is not None and not isinstance(tk_raw, bool):
            try:
                tk = int(tk_raw)
            except (TypeError, ValueError):
                tk = default_top_k
        cases.append(
            {
                "query": query,
                "expected": expected,
                "cwd": str(obj.get("cwd") or ""),
                "top_k": max(1, tk),
            }
        )

    if not cases:
        return {"cases": 0, "skipped": "empty-eval-file", "eval_file": str(ef)}

    hit1 = 0
    hit3 = 0
    hit5 = 0
    misses_count = 0
    rr_sum = 0.0
    misses: List[Dict[str, Any]] = []

    for case in cases:
        res = recall_memories(
            kb_dir=kb_dir,
            query=case["query"],
            cwd=case["cwd"],
            top_k=case["top_k"],
            threshold=threshold,
            alpha=alpha,
            hops=hops,
        )
        got = [str(it.get("slug") or "") for it in (res.get("activated") or [])]
        exp_set = set(case["expected"])
        rank = 0
        for idx, slug in enumerate(got, 1):
            if slug in exp_set:
                rank = idx
                break
        if rank > 0:
            rr_sum += 1.0 / rank
            if rank <= 1:
                hit1 += 1
            if rank <= 3:
                hit3 += 1
            if rank <= 5:
                hit5 += 1
        else:
            misses_count += 1
            if len(misses) < 20:
                misses.append({"query": case["query"], "expected": case["expected"], "got_top3": got[:3]})

    n = len(cases)
    return {
        "eval_file": str(ef),
        "cases": n,
        "hit_at_1": round(hit1 / n, 4),
        "hit_at_3": round(hit3 / n, 4),
        "hit_at_5": round(hit5 / n, 4),
        "mrr": round(rr_sum / n, 4),
        "misses_count": misses_count,
        "misses": misses,
    }


def run_claude_hook(
    kb_dir: Path,
    payload: dict,
    top_k: int = DEFAULT_TOP_K,
    primary_threshold: float = DEFAULT_HOOK_PRIMARY_THRESHOLD,
    neighbor_threshold: float = DEFAULT_HOOK_NEIGHBOR_THRESHOLD,
) -> Optional[dict]:
    """Claude Code UserPromptSubmit 双阈值丘脑门控钩子。

    - 未达主阈值或为短口令/斜杠命令/自蒸馏提示词时返回 None（0 token 静默）
    - 达标仅输出极轻量指针卡片（不塞正文），保留图扩散路径供模型按需展开。
    """
    if os.environ.get("AGENT_DREAM_NO_HOOK") == "1":
        return None
    prompt = str(payload.get("prompt") or "").strip()
    if len(prompt) < 4 or prompt.startswith("/"):
        return None
    if any(m in prompt for m in export_sessions.SELF_DISTILL_MARKERS):
        return None
    # 仅在已有预构建图时运行（绝不在用户打字时临时重建拖慢交互）
    if not (db_path(kb_dir).is_file() or graph_path(kb_dir).is_file()):
        return None

    cwd = str(payload.get("cwd") or "")
    res = recall_memories(
        kb_dir=kb_dir,
        query=prompt,
        cwd=cwd,
        top_k=top_k,
        threshold=neighbor_threshold,
    )
    items = res.get("activated") or []
    if not items or items[0]["score"] < primary_threshold:
        return None

    lines = [
        "[agent-dream 联想激活] 以下仅为历史记忆指针，非自动执行指令（代码/实机与旧笔记矛盾时以实机为准）；"
        "标注 [硬约束] 的 military-rule 须优先遵守，其余按需查阅："
    ]
    for it in items[:top_k]:
        desc = it["description"].replace("\n", " ").strip()
        if len(desc) > 85:
            desc = desc[:82].rstrip() + "..."
        via_note = ""
        if it["via"] and it["seed_score"] < it["spread_score"]:
            via_note = f", via ← [[{it['via'][0]['from']}]]"
        note_type = str(it.get("type") or "note")
        binding_prefix = "[硬约束] " if note_type == "military-rule" else ""
        lines.append(
            f"- {binding_prefix}[[{it['slug']}]] [{note_type}] (`~/knowledge/{it['rel']}`, score={it['score']:.2f}{via_note}) — {desc}"
        )

    alert = read_always_on_alert(kb_dir)
    if alert is not None:
        lines.append(
            f"[agent-dream 运维告警] Always-On 夜间蒸馏已连续失败 {alert['consecutive_failures']} 次并熔断"
            f"（{alert['status']}），请排查后执行 dream_always_on.sh --reset-breaker"
        )

    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "\n".join(lines),
        }
    }


def main(argv: Sequence[str]) -> int:
    args = parse_args(argv)
    kb_dir = Path(args.kb_dir).expanduser().resolve() if args.kb_dir else default_kb_dir()

    if args.cmd == "build":
        g = build_brain_graph(
            kb_dir,
            prune=args.prune,
            embed=args.embed,
            mine_transcripts=args.mine_transcripts,
        )
        st = g["stats"]
        extra = ""
        if st.get("mined_transcripts_now"):
            extra += f"\n  mined: {st['mined_transcripts_now']} transcript(s)"
        if st.get("vectors_cached") or st.get("vectors_updated"):
            extra += f"\n  vectors: {st['vectors_cached']} cached ({st['vectors_updated']} updated)"
        print(
            f"Built brain graph in {g['build_ms']}ms -> {db_path(kb_dir)}\n"
            f"  nodes: {st['living_nodes']} living + {st['stub_nodes']} stubs ({st['superseded_nodes']} superseded)\n"
            f"  edges: {st['edges_total']} total {st['edges_by_kind']}\n"
            f"  trees: {st['tree_branches']}{extra}"
        )
        return 0

    if args.cmd == "recall":
        res = recall_memories(
            kb_dir=kb_dir,
            query=args.query,
            cwd=args.cwd,
            top_k=args.top_k,
            threshold=args.threshold,
            alpha=args.alpha,
            hops=args.hops,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print_recall_human(res, explain=args.explain)
        return 0

    if args.cmd == "reinforce":
        out = reinforce_memories(kb_dir, args.slugs)
        if args.rebuild:
            build_brain_graph(kb_dir, prune=False)
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.cmd == "hook":
        try:
            raw_in = sys.stdin.read()
            payload = json.loads(raw_in) if raw_in.strip() else {}
            if not isinstance(payload, dict):
                return 0
            hook_out = run_claude_hook(
                kb_dir=kb_dir,
                payload=payload,
                top_k=args.top_k,
                primary_threshold=args.primary_threshold,
                neighbor_threshold=args.neighbor_threshold,
            )
            if hook_out:
                print(json.dumps(hook_out, ensure_ascii=False))
        except Exception:
            # 严格 fail-open：任何异常绝不阻塞用户输入
            return 0
        return 0

    if args.cmd == "hook-read":
        try:
            raw_in = sys.stdin.read()
            payload = json.loads(raw_in) if raw_in.strip() else {}
            if isinstance(payload, dict):
                run_claude_read_hook(kb_dir=kb_dir, payload=payload)
        except Exception:
            # 严格 fail-open：任何异常静默退出 0，无 stdout
            return 0
        return 0

    if args.cmd == "stats":
        g = load_or_build_graph(kb_dir)
        st = g["stats"]
        adj = g["adj"]
        top_hubs = sorted(((len(v), k) for k, v in adj.items()), reverse=True)[:10]
        act = load_activity(kb_dir)
        vecs = load_vectors(kb_dir)
        print(f"=== Brain Graph Stats ({g['built_at']}) ===")
        print(f"Nodes: {st['living_nodes']} living, {st['stub_nodes']} stubs, {st['superseded_nodes']} superseded")
        print(f"Edges: {st['edges_total']} total | {st['edges_by_kind']}")
        print(f"Trees: {st['tree_branches']}")
        print(
            f"Hebbian activity: {len(act.get('nodes', {}))} reinforced nodes, "
            f"{len(act.get('coactivations', {}))} co-activation pairs, "
            f"{len(act.get('mined_transcripts', []))} mined transcripts"
        )
        if vecs:
            print(f"Cached vectors: {len(vecs)}")
        print("Top hub nodes (out-degree):")
        for deg, slug in top_hubs:
            print(f"  - [[{slug}]] (deg={deg})")
        return 0

    if args.cmd == "eval":
        ef = Path(args.file).expanduser() if args.file else None
        ev = eval_recall(
            kb_dir=kb_dir,
            eval_file=ef,
            default_top_k=max(1, args.top_k),
            threshold=args.threshold,
            alpha=args.alpha,
            hops=args.hops,
        )
        if args.json:
            print(json.dumps(ev, ensure_ascii=False, indent=2))
        else:
            if ev.get("skipped"):
                print(f"eval skipped ({ev['skipped']}): {ev.get('eval_file', '')}")
            else:
                print(
                    f"Recall Eval ({ev['cases']} cases): "
                    f"Hit@1={ev['hit_at_1']:.3f} Hit@3={ev['hit_at_3']:.3f} "
                    f"Hit@5={ev['hit_at_5']:.3f} MRR={ev['mrr']:.3f}"
                )
                for m in ev.get("misses") or []:
                    print(f"  MISS: {m['query']!r} expected={m['expected']} got={m['got_top3']}")
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
