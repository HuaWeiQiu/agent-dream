# agent-dream

[中文](README.md) | [English](README.en.md)

A **zero-dependency, multi-agent global memory distillation and associative recall system**. It continuously distills local coding/work sessions across all your AI agents (**Claude Code, Codex, Antigravity, Cursor, Kimi Code, DeepSeek Harness, ZCode, Alma**) into a single, structured, source-grounded, non-rotting Markdown knowledge base — and maintains an auditable self-improvement **proposal ledger** that follows the record schema of Google's **SIM (Self-Improvement Memory, arXiv:2611.18856)** — proposals only, human-approved, no automated evaluation loop.

The goal is simple: **every new agent session starts knowing your project decisions, pitfalls, and hard rules; idle at 0 tokens 99% of the time, waking up only when new work crosses a threshold — without duplicates, runaway spend, secret leaks, or silent memory rot.**

## What It Is (and Isn't)

* **Multi-source incremental exporter + distillation pipeline + hard validation gate**: cursor-tracked delta export across 8 agent runtimes → secret redaction & sliding-cursor chunking → concurrent distillation into structured folders → verbatim quote provenance / secret / link / anti-zombie validation → SQLite brain graph & global index.
* **Cost & signal discipline**: records *why*, never *what*; 30-minute cooldown prevents half-baked exports; token budgets & low-value session filtering prevent burn.
* **Not a heavy server or external vector stack**: pure Python 3 standard library + POSIX/Bash 3.2, zero external dependencies, no background daemon or open ports; pairs natively with [basic-memory](https://github.com/basicmachines-co/basic-memory) and includes its own zero-dependency stdio MCP server.

## Knowledge Base Layout (`$KB_DIR`, physically separated from code)

```text
$KB_DIR/                                # Default: ~/knowledge (override via KB_DIR)
├── _index.md                           # Global entry index read before starting work
├── projects/                           # Per-project isolated directories
│   ├── <project-a>/                    #   Project A notes (prefixed by project)
│   └── <project-b>/                    #   Project B notes
├── lessons/                            # Cross-project engineering lessons, rules, debugging playbooks
├── meta/                               # Meta-memory & self-improvement proposal ledger (Google SIM record schema)
│   └── sim-proposals.md                #   Rule/Skill evolution proposals (propose-only, human-approved)
└── .dream/                             # Runtime state (excluded from knowledge search)
    ├── runtime.db                      #   Unified SQLite WAL runtime store (11 tables for cursors/pending/runs/Hebbian/salvage/snapshots)
    ├── state.json                      #   Compat/mirror: global window + per-session cursors (turn_count + sha256)
    ├── pending.json                    #   Pending transcript queue (partial failures retry only remaining items)
    ├── always-on.env                   #   Optional: Always-On thresholds, tiered models, compiler mode & Embedding config
    ├── last-auto-run.json              #   Last wakeup status, persistent last_success & circuit-breaker state
    ├── runs.jsonl                      #   Structured run ledger (rolling 200 runs: stage timings, usage/cost, rollback)
    ├── quarantine/                     #   Per-patch compiler quarantine JSONs (inspect/replay/dismiss via dream_compiler)
    ├── projects.json                   #   Optional: local path -> canonical project name mapping
    ├── synonyms.json                   #   Optional: Layer A concept synonym groups (zero-dep, seeded by bootstrap)
    ├── brain.db                        #   SQLite native FTS5 Schema v3 inverted & adjacency index (O(1) term lookup + 2-stage tokenizer)
    ├── brain_activity.json             #   Hebbian reinforcement counts, co-activation edges & mined transcript cursors
    ├── brain_vectors.json              #   Optional: Layer B incremental embedding cache (only when enabled)
    ├── ignore                          #   Optional: exclude directories or session IDs (.gitignore-style)
    ├── history/                        #   Pre-distill snapshots & diff ledger (90-day / 100-run rolling, undoable)
    ├── salvage.json                    #   Removed decision/rule salvage queue (list / restore / dismiss)
    ├── logs/                           #   Auto-run logs (14-day rolling retention)
    └── transcripts/                    #   Exported, redacted incremental/chunked transcripts
```

Every note carries both a **physical scope** (`projects/<project>/`, `lessons/`, or `meta/`) and a **type tag** (`metadata.type`: `decision` / `case-history` / `military-rule` / `pitfall` / `baseline` / `open-question`).

## Repository Structure

```text
tools/
  bootstrap.sh                 One-command portable setup (init empty KB & synonyms, wire Agent rules/MCP & Claude hooks)
  dream_gate.sh                Gate CLI: check / pending / export / mark-done / history / undo / salvage / quarantine / sim / correct
  dream_always_on.sh           Thin Bash launcher for launchd (sets PATH, loads always-on.env, execs dream_run.py; supports `--preview-compiler` shadow preview)
  dream_run.py                 Always-On Python stage state machine (preflight, locking, legacy Analyzer/Organizer or Patch IR compiler mode, negative-knowledge injection, shadow preview, validation, rollback, recall eval, GC)
  dream_store.py               Unified SQLite WAL runtime store (.dream/runtime.db — 11 tables for cursors/pending/runs/Hebbian/salvage/snapshots with seamless legacy migration)
  dream_compiler.py            Deterministic Patch/Claim IR compiler (per-patch provenance/secret/lock/negative-SIM pre-check, color unified diff preview, `quarantine list|show|replay|dismiss` lifecycle, canonical Markdown & _index.md upsert)
  dream_correct.py             Tri-state fact correction engine (Write-Correctness Laws: authoritative update, restatement -> `[[wikilink]]`, locked/military-rule review guard, historical freeze, SHA-256 CAS, deep validate auto-rollback, undoable ledger)
  dream_governance.py          Anti-rot governance engine: CAS-deduped snapshot / check-diff / undo / history / salvage (rule locks, 25% shrink cap, anti-zombie guard)
  dream_brain.py               Brain-like graph & spreading-activation recall engine (SQLite native FTS5 Schema v3 + 2-stage identifier-aware tokenizer + `<untrusted-snippet>` fencing + `since/until` date window + `next_clues` + Hybrid Seed + 2-hop PPR + SAG 2.0 + scoped `evidence` drill-down + 3-path Hebbian + `eval` benchmark)
  dream_brain_mcp.py           Zero-dependency stdio MCP server (brain_recall / brain_read with escape-safe `<untrusted-snippet>` fencing / brain_evidence scoped transcript drill-down / brain_stats with breaker & graph lint health / brain_brief / brain_recent 48h cross-agent hot context / brain_dashboard)
  dream_dashboard.py           Status panel: one collect(), three outputs (--json snapshot / --serve local HTTP / MCP brain_dashboard), with KB graph-lint health card, Compiler & Quarantine inspector, SIM decision/negative-knowledge ledger & editable distill-config page
  dream-panel/                 Native macOS WKWebView shell (main.swift + build.sh -> /Applications/dream.app)
  dream_http_chat.py           OpenAI-compatible sandboxed tool-calling client for the http runner (pure stdlib, 5 file tools, sha256 optimistic lock, read folding & usage tracking)
  install_launchd.sh           macOS launchd daily wakeup installer/uninstaller/status helper
  export_sessions.py           Multi-source delta exporter (Alma / Claude / Codex / Antigravity / Kimi / DSH / ZCode / Cursor) with [trust=...] headers & `--gc-transcripts` retention
  dream.sh                     Manual single-thread Alma export helper (automated incremental/redacted export runs via export_sessions.py)
  dream_yaml.py                Shared frontmatter & KB-note primitives for validate.py & dream_governance.py (single source of truth; re-exported)
  dream_io.py                  Zero-sibling shared foundation (atomic IO, fcntl.flock, Py3.9 ISO time, safe SQLite URI, fast-guarded secret redaction, boundary project matching)
  dream_config.py              Single source for export/wakeup defaults, KB_DIR fallback order & always-on.env parsing (Python import; Bash via --kb-dir / --shell)
  dream_env.sh                 Shared env loader: command-line vars > always-on.env > defaults (plain assignments in the env file cannot clobber explicit values)
  dream_ledger.py              Always-On status & structured run ledger (atomic last-auto-run.json with persistent last_success, runs.jsonl append, usage aggregation)
  dream_sim.py                 SIM proposal ledger & asymmetric-rollback negative-knowledge engine (`open-count` / `list` / `decide` / `negative-context`, immutable negative lessons fed back to prompts & compiler)
  redact_existing.py           One-shot re-redaction script (re-scans existing transcripts with the expanded REDACT_PATTERNS, --dry-run preview)
  validate.py                  Hard validation gate: provenance / verbatim quote grep / secrets / broken links / layout / transient noise / anti-zombie / synthesis drift (`--strict-drift`) / unlinked mentions (`--mentions`) / `verified_at` & `stale_after` fail-closed / `--json`
  test_dream_brain.py          Unit tests for brain graph, SQLite FTS5 v3, identifier tokenizer, snippet fencing, spreading activation, SAG 2.0, Hebbian & `eval` benchmark
  test_dream_brain_mcp.py      Unit & subprocess E2E tests for stdio MCP server & escape-safe `<untrusted-snippet>` trust framing
  test_dream_compiler.py       Unit tests for Patch/Claim IR compiler, per-patch quarantine, SIM negative-knowledge dedup & deterministic `_index.md` upsert
  test_dream_correct.py        Unit tests for tri-state fact correction engine (syntax barriers, military-rule guard, CAS abort, auto-rollback & `undo`)
  test_dream_core.py           Consistency tests for dream_config / dream_sim / dream_ledger / single-source parser
  test_dream_dashboard.py      Unit tests for the status panel (collect read-only / XSS & CSP / config write whitelist / SIM negative ledger / runs.jsonl merge)
  test_dream_governance.py     Unit & adversarial regression tests for governance engine
  test_dream_http_chat.py      Unit & mock-server E2E tests for sandboxed HTTP 5-tool agent loop, locking, folding & usage
  test_dream_run.py            Direct unit tests for the Python Always-On state machine & `DREAM_DISTILL_MODE=compiler` E2E
  test_dream_store.py          Unit & concurrency tests for unified SQLite WAL `runtime.db` (migration, pure-SQLite mode, 20-thread/10-process Hebbian atomicity)
  test_always_on_governance.py Integration tests for Always-On circuit breaker & automatic rollback
  test_export_sessions.py      Unit tests for multi-source parsers (incl. Alma pagination), cursors, budgets, trust tagging & transcript GC
  test_validate.py             Unit tests for validation gate, unlinked mentions, synthesis drift & OKF trust checks
prompts/
  analyzer.zh.md               Analyzer prompt (legacy mode): one transcript -> project notes + optional SIM proposals
  extractor_ir.zh.md           Read-only Extractor prompt (compiler mode): zero write tools, emits structured PatchBatch v1 JSON for dream_compiler.py
  organizer.zh.md              Organizer prompt (legacy mode): deduplicate / merge / enforce layout / maintain SIM ledger & _index.md
  orchestration.zh.md          Multi-role orchestration specification (auto-review rules + budget gate)
```

## Brain-Like Associative Recall & Cross-Agent MCP

1. **Hybrid Seed Ignition + SAG 2.0 Dynamic Entity Hyperedges**
   * **Layer A (always on, zero dependencies, `<1ms`)**: indexes frontmatter `aliases` / `symptoms` with boosted BM25F weights and expands queries via `$KB_DIR/.dream/synonyms.json`.
   * **SAG 2.0 Query-Time Dynamic Entity Hyperedges (SQLite FTS5)**: after strong seeds ignite, extracts rare high-IDF entities (`2 <= df <= 8%`) from `brain.db` (`notes_fts_vocab` / `notes_fts_inst`) to dynamically bridge unlinked notes sharing those entities (`hyperedge:<entity>`), supports optional `since`/`until` `valid_from` date filtering, and emits `next_clues` under `explain=True` for 2nd-hop agent chaining.
   * **Layer B (optional, default `DREAM_EMBED_PROVIDER=off`)**: pure stdlib `urllib.request` connector for local Ollama (`bge-m3`, etc.) or OpenAI-compatible embeddings, incrementally cached in `.dream/brain_vectors.json` with a strict `150ms` timeout and silent fail-open fallback to Layer A.
2. **Three-Path Automatic Hebbian Learning**
   * **Claude Code `PostToolUse(Read)`**: `dream_brain.py hook-read` (`<10ms`, fail-open) reinforces read notes and co-activation edges automatically.
   * **MCP `brain_read`**: every MCP client reading notes automatically reinforces nodes and in-session co-activation pairs.
   * **Nightly `build --prune`**: offline mining across all exported transcripts (8 agent runtimes, 0 extra tokens) plus Ebbinghaus decay pruning of stale weak edges.
3. **Zero-Dependency Stdio MCP (`tools/dream_brain_mcp.py`)**
   * Pure Python stdlib JSON-RPC 2.0 over stdio exposing **7 lightweight tools**: `brain_recall` (returns pointer cards, spreading paths & `next_clues`, with optional `since`/`until` date window), `brain_read` (path-traversal hardened + escape-safe `<untrusted-snippet>` framing + Hebbian tracking), `brain_evidence` (scoped lexical drill-down into `.dream/transcripts/` linked by a note's `source_document` & optional 1-hop neighbors, fenced as `raw-transcript-evidence` & redacted), `brain_stats` (topology, graph lint health & Always-On breaker status), `brain_brief` (one-shot project kickoff from `cwd`: must-read notes, 7-day changes, open SIM proposals & `_index.md` pointer), `brain_recent` (fast 0–14d cross-agent hot context index across 8 local tools, `<500ms`), and `brain_dashboard` (read-only status snapshot, same `collect()` as the status panel).
   * `tools/bootstrap.sh` automatically wires detected installations of **Claude Code, Antigravity, Codex, Cursor, Kimi Code, and DeepSeek Harness**.

## Anti-Rot Governance & Security Boundaries

* **Pre-distill Snapshots, Rule Locks & 25% Shrink Breaker (`tools/dream_governance.py`)**: tracks 90-day / 100-run snapshots in `.dream/history/`; locks `type: military-rule` and `locked: true` notes against silent deletion or >25% shrinkage; caps bulk shrinkage on living notes at `25%` (`MAX_SHRINK_RATIO=0.25`); captures removed decision/rule bullets into `.dream/salvage.json` for idempotent recovery.
* **Always-On Failure Rollback & Circuit Breaker (`tools/dream_always_on.sh`)**: snapshots before distillation and verifies `check-diff` after validation; **every failure path** (`analyzer_failed`, `organizer_failed`, `validation_failed`, `governance_failed`) automatically runs `undo --force` and preserves `pending.json` so corrupt output never becomes the next baseline; opens the circuit breaker after `5` consecutive failures (`MAX_CONSECUTIVE_FAILURES=5`, reset with `--reset-breaker`).
* **Per-Role Runners + Sandboxed HTTP Tool Loop**: `ANALYZER_RUNNER` / `ORGANIZER_RUNNER` let the analyzer and organizer each pick their own runner (`auto | claude | codex | kimi | http`); unset, both fall back to `DREAM_RUNNER`. Under `http`, [dream_http_chat.py](tools/dream_http_chat.py) talks directly to any OpenAI-compatible gateway (`DREAM_HTTP_URL` / `DREAM_HTTP_KEY`) using pure Python stdlib and exposes **5 strictly sandboxed file tools** (`glob` / `grep` / `read_file` / `edit_file` / `write_file` locked inside `$KB_DIR` — no Bash, no path traversal, no writes under `.dream/`, read-only access to `.dream/transcripts/`), with **`sha256` optimistic locking on `write_file`**, **automatic folding of older large `read_file` results** (`--no-fold-reads` to disable), and `--usage-file` token/cost tracking.
* **Single-Writer `_index.md` + Structured Run Ledger**: parallel Analyzers treat `_index.md` as read-only and emit `index_entries` in their JSON report, leaving the single-threaded Organizer as the sole writer of `_index.md` (eliminating concurrent overwrite races). Every real run records stage timings (`preflight / analyze / organize / validate / govern`), token usage/cost, recall eval metrics, and rollback state to `.dream/runs.jsonl` via [dream_ledger.py](tools/dream_ledger.py), while `last-auto-run.json` preserves `last_success` across subsequent `idle_interval` wakeups.
* **Index Convergence, Recall Eval & Transcript Retention GC**: `brain.db` (plus optional Ollama `bge-m3` embeddings) is now the sole default retrieval index, with `basic-memory reindex` demoted to opt-in (`DREAM_BASIC_MEMORY_REINDEX=0` by default; set `1` to re-enable). Drop a query->expected-slug JSONL suite at `$KB_DIR/.dream/eval/recall.jsonl` to run `dream_brain.py eval` (Hit@1/3/5 & MRR) automatically after each `build --prune` with non-blocking regression alerts (`>0.05` drop). Unreferenced, non-pending transcripts under `.dream/transcripts/` are automatically gzipped after `TRANSCRIPT_COMPRESS_DAYS=30` and deleted after `TRANSCRIPT_DELETE_DAYS=90` via `export_sessions.py --gc-transcripts` — transcripts cited by any note's `source_document` are strictly protected so `validate.py --mode deep` never breaks.
* **Pre-flight Model Probe**: before export/snapshot/Analyzer, sends one minimal request through the same runner + model for analyzer and organizer (`DREAM_PREFLIGHT_MODELS=1` on by default, identical models deduplicated, `DREAM_PREFLIGHT_BUDGET_USD=0.50` / `DREAM_PREFLIGHT_TIMEOUT_SEC=90` per probe). Any failure exits as `model_unavailable`: no export, no snapshot, no analyzer tokens spent, `pending.json` untouched, and it counts toward the breaker. `--status` highlights which model failed, preventing "a model retired at the gateway burns the analyzer every night and then rolls back".
* **Stale Snapshot Auto-Recovery**: if a run is killed externally (editing the script while it runs crashes the bash interpreter; reboot; `kill -9`), the `EXIT` trap is unreliable and the snapshot stays `active` forever with the KB half-finished. On the next start (including before an idle exit), `dream_governance.py stale-active` finds un-rolled-back snapshots created after the last status write and automatically runs `undo`, logging to `.dream/logs/stale-cleanup.log`; skipped while the lock is held so a running process handles its own.
* **Trust-Boundary Headers & Graduated Anti-Injection Framing**: `tools/export_sessions.py` splits embedded `tool_result` blocks out of `role="user"` into explicit `tool_result [trust=tool]` turns and tags every turn header `[trust=owner|owner+quoted|assistant|tool]` without altering body text; `dream_brain.py` and `dream_brain_mcp.py` apply graduated framing (`[硬约束]` / `[BINDING]` for `military-rule`, historical-reference framing for regular notes) and surface open breaker alerts while keeping chitchat `[SILENT]`.
* **Transient Status Noise & Anti-Zombie Re-Add Guard (`tools/validate.py`)**: flags transient progress noise (PR #, commit SHA, CI status, pending/waiting) as WARN, and in `--mode deep` catches deprecated conclusions re-added from `status: superseded` notes or recent 30-day salvage unless explicitly re-typed by the owner (`--strict-readd` upgrades to FAIL).
* **Expanded Secret Redaction**: export-time `REDACT_PATTERNS` covers **17 credential patterns** — private key blocks, JWTs (`eyJ` three-segment and truncated two-segment forms), Bearer tokens, the full GitHub family (`ghp_` / `gho_` / `ghu_` / `ghs_` / `ghr_` / `github_pat_`), GitLab `glpat-`, Slack (`xox*` tokens and webhook URLs), Google `AIza`, Stripe `sk_live_` / `rk_live_`, `sk-ant-`/`sk-` keys, AWS `AKIA`/`ASIA` keys, URI credentials, Basic Auth headers, and `x-api-key`; existing transcripts can be re-scanned once with `tools/redact_existing.py` (`--dry-run` preview).
* **Open SIM Proposal Reminder**: after the organizer finishes, the run scans `meta/sim-proposals.md` and lists entries that are `accepted` / `proposed` while `actual_outcome` is empty or still a placeholder; the count lands in the status report's `sim_open` field (reminder only — never blocks, never changes the exit code). `brain_brief` uses the same rule, so the two counters can never disagree.
* **`_index.md` Pointer-Card Discipline**: the index is the pointer card a new agent reads first — entries carry "what it is + when to read", nothing more; `validate.py` fails entries over **200 UTF-8 bytes** in strict-layout mode (one CJK character ≈ 3 bytes, the stricter of the two limits), the organizer prompt carries the same hard constraint, and overlong entries get compressed in-line during distillation.

## Status Panel

`tools/dream_dashboard.py` feeds three surfaces from one `collect()`, so the numbers can never drift apart:

* `--json`: a status snapshot JSON for scripts / other agents to consume;
* `--serve [port]` (default `8765`): a local HTTP page in the browser (zero dependencies, stdlib `http.server`) — dark theme, collapsible project cards, expandable run rows, table/card view toggle;
* the `brain_dashboard` MCP tool: any MCP-connected agent gets the same data in one call (read-only).

The snapshot covers the last run's status and age, the pending queue, the circuit breaker, launchd scheduling, KB size per project, `_index.md` pointer-card discipline, KB graph-lint health card (broken links / unlinked mentions / synthesis drift), open SIM proposals & immutable negative-knowledge ledger, Compiler & Quarantine inspector (preview diff / replay / dismiss), a zero-dependency 2D Canvas Brain Graph explorer (with slide-out note reader drawer), and the last 10 runs with rollback flags. The panel also ships an **editable distill-config page**: change runners / models / budget thresholds and it writes straight back to `$KB_DIR/.dream/always-on.env` (whitelist keys only, rejects newlines/quotes/`$`/`}`/control chars to prevent shell injection, atomic write with 5 rolling backups; `POST /api/config` enforces same-origin `Origin` and `Content-Type: application/json` against CSRF).

macOS users can run `tools/dream-panel/build.sh` to compile the native WKWebView shell into a standalone `/Applications/dream.app` — it launches `--serve` on a random free port at startup and kills the child process on window close, with zero third-party dependencies (Xcode Command Line Tools only).

## One-Command Bootstrap (Zero Data Coupling)

This repository contains **engine code only — zero personal or company knowledge data**:

```bash
git clone https://github.com/HuaWeiQiu/agent-dream.git ~/Projects/agent-dream
~/Projects/agent-dream/tools/bootstrap.sh --with-launchd
```

## Common Commands

```bash
# Check window & pending queue
./tools/dream_gate.sh check
./tools/dream_gate.sh pending

# Dry-run or export incremental transcripts
python3 tools/export_sessions.py --dry-run --verbose
./tools/dream_gate.sh export

# Hard validation gate (deep + strict layout + strict anti-zombie re-add + unlinked mentions)
python3 tools/validate.py --check --mode deep --strict-layout --strict-readd --mentions --root "$KB_DIR"

# Quarantine, SIM ledger & tri-state fact correction
./tools/dream_gate.sh quarantine list
./tools/dream_gate.sh sim list
./tools/dream_gate.sh correct --slug <auth-slug> --old "<old claim>" --new "<new claim>"   # dry-run by default; pass --apply

# Always-On status, dry-run, compiler preview, launchd schedule & breaker reset
./tools/dream_always_on.sh --dry-run
./tools/dream_always_on.sh --force --preview-compiler
./tools/install_launchd.sh install 3 30
./tools/dream_always_on.sh --status          # last run, breaker state, and model-probe result
./tools/dream_always_on.sh --reset-breaker

# Snapshot history, one-command rollback & salvage management
./tools/dream_gate.sh history
./tools/dream_gate.sh undo [--run-id ID] [--force]
./tools/dream_gate.sh salvage list

# Brain graph build, date-filtered associative recall, scoped evidence drill-down & stdio MCP
python3 tools/dream_brain.py build --prune
python3 tools/dream_brain.py recall "socket timeout on reconnect" --since 2026-12-01 --explain
python3 tools/dream_brain.py evidence <slug> --query "apply_defaults" --include-neighbors
python3 tools/dream_brain.py eval
python3 tools/dream_brain_mcp.py
```

## Tests

```bash
python3 -m unittest discover -s tools -p 'test_*.py' -v
```

## Design Credits

Prompts and distillation discipline are adapted from Anthropic's [CMA dreaming cookbook](https://github.com/anthropics/claude-cookbooks) (MIT) and Always-On zero-idle agent blueprint; provenance fields draw from [Cognee](https://github.com/topoteretes/cognee) and [Graphiti](https://github.com/getzep/graphiti); cross-model provenance and the rule-evolution proposal ledger (with immutable negative knowledge) follow Google's (Cloud AI-led, DeepMind contributing) *Self-Improvement Memory Enables Continual Recursive Self-Improvement* (arXiv:2611.18856) — schema borrowed, automated loop not; tri-state fact correction and drift checks draw from [Google Knowledge Compiler](https://github.com/GoogleCloudPlatform/knowledge-compiler) (OKF v0.3); embedding-free dynamic hyperedges, `next_clues` chaining, and scoped raw-transcript evidence drill-down are inspired by Zleap **SAG2 / SAG-Mem** (`arXiv:2610.22588`) and **PRO-LONG** (`arXiv:2607.20064`); long-running anti-rot governance (anti-zombie re-add, salvage, circuit breaker, trust boundaries) draws inspiration from [Orca](https://github.com/stablyai/orca)'s bot memory engineering.

## License

MIT
