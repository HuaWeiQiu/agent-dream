# agent-dream

[中文](README.md) | [English](README.en.md)

面向**多 Agent 协作的全局记忆蒸馏机制**：把本机所有 AI Agent（Alma / Claude Code / Codex / Antigravity / Kimi Code / DeepSeek Harness / ZCode / Cursor 等）干活的过程，自动蒸馏成一份**分类清晰、不会过期、可溯源、所有 Agent 共读**的项目知识库，并参照 Google **SIM（Self-Improvement Memory, arXiv:2611.18856）** 的记录格式维护一本可审计的规则/Skill 自进化**提案账本**（只提案、人工审批、不自动闭环）。

目标很简单：**让每个新开的 Agent 开工前读一遍全局库就知道当前项目现状、决策理由和踩过的坑；平时 0 token 休眠，攒够新会话或到点自动唤醒增量沉淀，不重复、不烧钱、不泄密、不越权。**

## 它是什么（以及不是什么）

* ✅ **多源增量导出 + 蒸馏流水线 + 硬闸门**：按游标增量采集各 Agent 会话 → 脱敏与自动分片 → 并发蒸馏归入指定目录 → 原文溯源/凭证/断链硬校验 → 全局索引
* ✅ **内容与成本纪律**：只记「为什么」不记「是什么」；冷静期防半成品；Token 预算 + 低价值过滤防烧钱
* ❌ **不是重型总线或记忆引擎**：零外部依赖、默认不常驻后台服务（仅按需打开本地 `dream_dashboard` HTTP 状态面板）；主力检索基于内置 SQLite `brain.db` 与零依赖 stdio MCP，[basic-memory](https://github.com/basicmachines-co/basic-memory) 降级为可选外接索引（`DREAM_BASIC_MEMORY_REINDEX=0`）。

## 系统架构

```mermaid
flowchart LR
  subgraph S1["1. 多源增量采集 (Zero-Token L0)"]
    A1["8 类本地 Agent 会话<br/>(Alma / Claude / Codex / Antigravity / Kimi / DSH / ZCode / Cursor)"] --> E1["export_sessions.py<br/>(游标增量 · 17 类脱敏 · trust 标签 · 15k 切片 · GC)"]
  end

  subgraph S2["2. 夜间蒸馏写链 (Write Path)"]
    E1 --> R1["dream_run.py + dream_http_chat.py<br/>(低信号跳过 · 15ms 预召回 · 4 路只读 SSE 提取)"]
    R1 -->|PatchBatch JSON| C1["dream_compiler.py<br/>(唯一写盘口 · .kb-write.lock · 引文自愈 · quarantine)"]
  end

  subgraph S3["3. 双库核心 ($KB_DIR)"]
    C1 --> MD["Markdown 知识体<br/>(_index.md · projects/ · lessons/ · sim-proposals.md)"]
    MD -->|build --prune| DB["brain.db (Schema v4)<br/>(BM25F + SAG 2.0 超边 + 可选 Dense RRF + Z-Mem L0)"]
    E1 -.->|原文全量索引| DB
    C1 & R1 --> RT["runtime.db (SQLite WAL 12 表)<br/>(游标 / 队列 / 账本 / 赫布 / 打捞 / 快照 / 召回遥测)"]
  end

  subgraph S4["4. 读链、治理与自进化 (Read / Gov / SIM)"]
    DB --> MCP["dream_brain_mcp.py (7 工具) + Claude Hooks<br/>(防注入围栏 · 条件精排 · L0 兜底 · [meter] 转化回填)"]
    MCP -->|brain_read 赫布强化| RT
    MD --> GOV["validate.py + dream_governance.py<br/>(Deep 校验 · CAS 快照/undo · 25% 缩减熔断)"]
    MD & E1 --> SIM["dream_sim.py (7d 审计 & 负知识账本) + dream_dashboard.py"]
  end
```

## 知识库目录结构（落在 `$KB_DIR`，不进代码仓）

```text
$KB_DIR/                                # 默认 ~/knowledge，可用 KB_DIR 覆盖
├── _index.md                           # 全局入口（所有 Agent 开工先读）
├── projects/                           # 按项目分文件夹隔离
│   ├── <project-a>/                    #   项目 A 笔记（带项目前缀）
│   └── <project-b>/                    #   项目 B 笔记
├── lessons/                            # 跨项目通用经验 / 工程军规 / 排障方法
├── meta/                               # 元记忆与自进化提案账本（参照 Google SIM 记录格式）
│   └── sim-proposals.md                #   规则/Skill 自进化提案（只提案，人工审核合并）
└── .dream/                             # 机制运行态（不入知识检索）
    ├── runtime.db                      #   统一 SQLite WAL 运行态持久库（状态/游标/队列/账本/赫布/打捞/快照/召回遥测 12 表）
    ├── state.json                      #   兼容态/镜像：全局窗口 + 每会话游标（turn_count + sha256）
    ├── pending.json                    #   待蒸馏队列（部分失败时只重试未完成项）
    ├── always-on.env                   #   可选：Always-On 唤醒阈值、分级模型、编译器开关与 Embedding 配置
    ├── last-auto-run.json              #   最近一次自动唤醒状态报告（含持久保留的 last_success 与熔断状态）
    ├── runs.jsonl                      #   结构化运行账本（最近 200 次：分阶段耗时 / usage & cost / 是否回滚）
    ├── quarantine/                     #   Compiler 模式逐条隔离区（失败 PatchBatch JSON 与原因，支持 list|show|replay|dismiss）
    ├── projects.json                   #   可选：本地路径 → 标准项目名映射（防串台）
    ├── synonyms.json                   #   可选：Layer A 概念同义词组（零依赖，bootstrap 自动生成起步模板）
    ├── brain.db                        #   SQLite 原生 FTS5 Schema v4 倒排/向量/L0 全文图谱库（notes_fts + node_vectors + raw_traces_fts）
    ├── brain_activity.json             #   赫布强化计数、共激活边与已挖掘 transcript 游标
    ├── ignore                          #   可选：排除目录或 session_id（类似 .gitignore）
    ├── history/                        #   蒸馏前快照与变更审计（90 天滚动，最多 100 次，支持 undo）
    ├── salvage.json                    #   被删减/移除段落的打捞区（支持 list / restore / dismiss）
    ├── logs/                           #   自动运行日志（自动滚动保留 14 天）
    └── transcripts/                    #   导出并脱敏的增量/分片 transcript
```

每篇笔记同时带 **物理分类**（`projects/<项目名>/`、`lessons/` 或 `meta/`）和 **类型标签**（`metadata.type`: `decision` / `case-history` / `military-rule` / `pitfall` / `baseline` / `open-question`）。

## 仓库结构

```text
tools/
  bootstrap.sh             新机器一键部署（初始化空白知识库与同义词表、挂接各 Agent 规则/Skill/stdio MCP 与 Claude 自动联想/赫布强化 Hook）
  dream_gate.sh            触发闸门：窗口检查 / 多源导出 / pending 队列 / mark-done 推进 / history / undo / salvage / quarantine / sim / correct
  dream_always_on.sh       Always-On 轻量 Bash 启动器（加载 PATH 与 always-on.env 后 exec 转交 dream_run.py，兼容 launchd；支持 `--preview-compiler` 无损试跑）
  dream_run.py             Always-On Python 阶段状态机（熔断/预检/锁/并发 Analyzer 或 Patch IR 编译器模式/影子预览/负知识注入/校验/治理回滚/召回评测/GC）
  dream_store.py           统一 SQLite WAL 运行态持久库（.dream/runtime.db，收口 12 张状态/游标/队列/账本/赫布/打捞/快照/召回遥测表，平滑迁移并支持纯 SQLite 模式）
  dream_compiler.py        Patch/Claim IR 确定性蒸馏编译器（逐条溯源/3-gram 引文自愈/脱敏/军规/负知识查重预检、彩色 Diff 预览、`quarantine list|show|replay|dismiss`、规范 Markdown 与 _index.md 维护）
  dream_correct.py         三态事实纠错引擎（Write-Correctness Laws：唯一权威页更新 / 活笔记复述转 `[[wikilink]]` / 军规锁人工复核 / 历史冻结 + SHA-256 CAS + 自动校验回滚 + 接入 `undo` 账本）
  dream_governance.py      防退化治理引擎：snapshot(CAS 去重) / check-diff / undo / history / salvage（锁定军规防删、25% 缩减上限、90 天回滚）
  dream_brain.py           类人脑记忆图谱与激活扩散召回引擎（SQLite FTS5 Schema v4 + 增量 `node_vectors` 混合 RRF + 条件精排 + Z-Mem L0 全文索引/兜底 + `<untrusted-snippet>` 围栏 + `next_clues` + 动态剪枝 + SAG 2.0 + 三路赫布 + `eval`）
  dream_brain_mcp.py       跨 Agent 零依赖 stdio MCP 服务（暴露 brain_recall 含遥测 meter 与 L0 兜底 / brain_read 含防注入围栏与转化回填 / brain_evidence 支持 slug="*" L0 跨会话检索 / brain_stats / brain_brief / brain_recent / brain_dashboard）
  dream_dashboard.py       状态面板：一份 collect() 三种出口（--json / --serve / MCP brain_dashboard），含图谱质检/遥测/卫生卡片、Compiler 隔离区、SIM 审批与 7 天审计、可编辑蒸馏配置页
  dream-panel/             macOS WKWebView 原生壳（main.swift + build.sh → /Applications/dream.app）
  dream_http_chat.py       http runner 的 OpenAI 兼容沙箱只读 SSE 工具循环客户端（纯标准库，流式传输 + 429/5xx/524 退避重试，3 只读工具 `glob` / `grep` / `read_file`，豁免 transcripts 折叠）
  install_launchd.sh       macOS launchd 定时唤醒一键安装/卸载/状态查询
  export_sessions.py       多源增量导出器（Alma / Claude / Codex / Antigravity / Kimi / DSH / ZCode / Cursor，turn 头标自动注入 [trust=...] 信任层级，支持 `--gc-transcripts` 分级保留）
  dream.sh                 手动按 thread-id 导出单条 Alma 对话的辅助脚本（日常增量/脱敏导出由 export_sessions.py 统一承接）
  dream_yaml.py            validate.py 与 dream_governance.py 共享的 frontmatter 与笔记原语（唯一真源，两模块只做再导出）
  dream_io.py              零兄弟依赖共享基础层（原子写 / fcntl.flock / Py3.9 ISO 时间 / 安全 SQLite URI / 17 类脱敏快速路径 / 路径边界项目推断）
  dream_config.py          导出/唤醒默认值、KB_DIR 回退顺序与 always-on.env 解析的唯一来源（Python import，Bash 用 --kb-dir / --shell）
  dream_env.sh             共享环境加载器：命令行变量 > always-on.env > 默认值（env 文件写成普通赋值也不会覆盖显式传入值）
  dream_ledger.py          Always-On 状态与结构化账本工具（原子写 last-auto-run.json 保留 last_success、追加 runs.jsonl、聚合 usage）
  dream_sim.py             SIM 提案账本与非对称回滚负知识引擎（`open-count` / `list` / `decide` / `audit` 7 天复发审计 / `negative-context`）
  redact_existing.py       一次性重脱敏脚本（用新版 REDACT_PATTERNS 全量清洗存量 transcripts，--dry-run 预览）
  validate.py              硬闸门：溯源字段 / 跨源原文回查 / 凭证 / 断链 / 目录规范 / 瞬态噪声 / 反僵尸复生 / 陈旧度 / 综合笔记漂移（`--strict-drift`）/ 未链接提及（`--mentions`）/ `verified_at` & `stale_after` fail-closed / `--json`
  test_dream_brain.py      图谱构建/SQLite FTS5 v3/标识符分词/防注入围栏/混合点火/激活扩散/抑制/赫布强化/`eval` 评测单测
  test_dream_brain_mcp.py  零依赖 stdio MCP 协议、`<untrusted-snippet>` 围栏防逃逸与端到端单测
  test_dream_compiler.py   Patch/Claim IR 编译器、单条隔离 quarantine、SIM 负知识查重与确定性 `_index.md` 维护单测
  test_dream_correct.py    三态事实纠错引擎（语法屏障 / 军规保护 / CAS 漂移中止 / validate 自动回滚 / `undo` 撤销）单测
  test_dream_core.py       dream_config / dream_sim / dream_ledger / 解析器单一真源的一致性单测
  test_dream_dashboard.py  状态面板单测（collect 只读性 / XSS & CSP 防护 / 配置写回白名单 / SIM 负知识 / runs.jsonl 融合）
  test_dream_governance.py 防退化治理引擎（CAS snapshot/check-diff/undo/salvage/瞬态噪声/反僵尸复生）单测
  test_dream_http_chat.py  沙箱 HTTP 工具循环客户端单测（5 工具 / 路径防穿越与 .dream 隔离 / 乐观锁 / 历史读折叠 / usage）
  test_dream_run.py        Always-On Python 状态机与 `DREAM_DISTILL_MODE=compiler` 端到端单测
  test_dream_store.py      统一 SQLite WAL `runtime.db` 迁移、纯 SQLite 模式与 20 线程/10 进程并发赫布写入单测
  test_always_on_governance.py Always-On 治理闭环、自动回滚与熔断器端到端单测
  test_export_sessions.py  导出器全边界单测（含 Alma 分页与 transcript GC 保护）
  test_validate.py         硬闸门、未链接提及、综合漂移与 OKF 信任校验单测
prompts/
  extractor_ir.zh.md       只读抽取器（唯一核心蒸馏入口）：零磁盘写权限，输出结构化 PatchBatch v1 JSON 交 dream_compiler.py 编译与维护 _index.md
```

## 类人脑记忆图谱与跨 Agent MCP（三项核心升级 + P0/P1/Z-Mem L0/P2）

1. **Hybrid BM25F + Dense 向量 + 条件精排与相对峰值动态剪枝（Schema v4）**
   * **Layer A + Z-Mem L0 零额外 Token 索引**：构图时自动解析笔记 frontmatter `aliases` / `symptoms` 并在 `brain.db` Schema v4 维护 `notes_fts`，同时确定性索引 `.dream/transcripts/*.txt(.gz)` 原始轮次到 `raw_traces` / `raw_traces_fts`（L0 层，零 LLM 消耗）；召回时结合 `.dream/synonyms.json` 同义词展开，并在 L1 笔记未命中时自动降级返回脱敏 L0 原文线索。
   * **可选双路 RRF + 条件精排**：配置自带 OpenAI/Ollama Embedding（`DREAM_EMBED_PROVIDER=openai|ollama|off`、`DREAM_EMBED_URL`、`DREAM_EMBED_API_KEY`、`DREAM_EMBED_MODEL`）后增量缓存归一化 `float32` 向量到 `node_vectors` 并执行 BM25 + 向量 RRF 融合；启用 `DREAM_RERANK_PROVIDER=llm` 时仅在 MCP/CLI 召回遇到零词汇命中或高分胶着时触发阶段二精排（`hook` 快路径强制关闭以保 `<20ms` 延迟）。
   * **SAG 2.0 查询期动态实体超边（SQLite FTS5）**：强种子点燃后从 `notes_fts_vocab` / `notes_fts_inst` 提取高稀有度实体词元（`2 <= df <= 8%`）动态桥接未显式互链笔记（`hyperedge:<entity>`）；支持可选 `since` / `until` 日期窗口、`next_clues` 2 跳追查导引，以及**相对峰值动态剪枝**（`score < top1 * 0.22`，`military-rule` 豁免）。
2. **三路全自动赫布强化（用进废退）**
   * **Claude Code `PostToolUse(Read)`**：通过 `dream_brain.py hook-read`（`<10ms`、静默 fail-open）自动记录共读并强化。
   * **MCP `brain_read` 自动记账 & 在线遥测**：通过 `brain_read` 展开笔记时自动加强赫布共现边并在 `runtime.db` `recall_events` 回填阅读转化率；`brain_recall` 末尾附带单行 `[meter: ...]` 遥测摘要。
   * **夜间 `build --prune` 离线挖掘与修剪**：遍历全部导出 transcript 离线挖掘共读边并按艾宾浩斯遗忘曲线修剪低活跃弱边。
3. **跨 Agent 零依赖 stdio MCP（`tools/dream_brain_mcp.py`）**
   * 纯 Python 标准库 JSON-RPC 2.0 over stdio，提供 **7 个轻量工具**：`brain_recall`（返回指针卡片、`next_clues`、L0 兜底命中与 `[meter: ...]` 遥测，支持 `since`/`until`）、`brain_read`（路径防穿越校验 + 分级 `<untrusted-snippet>` 防注入围栏 + 赫布强化与转化回填）、`brain_evidence`（传特定 `slug` 按 `source_document` 白名单钻取，或传 `slug="*"` 跨全部 L0 归档 transcript 检索并附日期过滤）、`brain_stats`（图谱、缓存向量数、L0 条数、7 天召回命中/转化遥测、图谱漂移摘要与熔断告警）、`brain_brief`、`brain_recent`、`brain_dashboard`。
   * `tools/bootstrap.sh` 自动为 **Claude Code、Antigravity、Codex、Cursor、Kimi Code、DeepSeek Harness** 幂等挂接 `agent-dream` MCP。

### 可选：语义向量与条件精排配置（Layer B）

不配置任何向量模型时，内置 `BM25F + 实体超边 + Z-Mem L0` 已可零成本独立工作。如需进一步补齐「同义改写、零字面重叠」场景下的稠密向量检索，可在 `$KB_DIR/.dream/always-on.env` 中二选一开启：

```bash
# 方式 A：自带任意 OpenAI 兼容 /v1/embeddings 接口（OpenAI / 硅基流动 / 智谱等）
: "${DREAM_EMBED_PROVIDER:=openai}"
: "${DREAM_EMBED_URL:=https://api.openai.com/v1/embeddings}"   # 传到 .../v1 也会自动补 /embeddings
: "${DREAM_EMBED_API_KEY:=sk-your-key-here}"
: "${DREAM_EMBED_MODEL:=text-embedding-3-small}"                # 如 BAAI/bge-m3、embedding-3
: "${DREAM_EMBED_TIMEOUT_MS:=2000}"

# 方式 B：本机 Ollama（零 API 费用，先执行 `ollama pull bge-m3`）
# : "${DREAM_EMBED_PROVIDER:=ollama}"
# : "${DREAM_EMBED_URL:=http://127.0.0.1:11434/api/embed}"
# : "${DREAM_EMBED_MODEL:=bge-m3}"
# : "${DREAM_EMBED_TIMEOUT_MS:=800}"

# 可选条件二段精排（复用现有聊天网关；仅 MCP/CLI 遇到零词汇命中或高分胶着时触发）
: "${DREAM_RERANK_PROVIDER:=llm}"
: "${DREAM_RERANK_MODEL:=auto/glm-5.3-flash}"
: "${DREAM_RERANK_TIMEOUT_MS:=8000}"
```

说明：
* 修改后运行一次 `python3 tools/dream_brain.py build`（如有评测集再跑 `eval`）即可把归一化 `float32` 向量增量写入 `brain.db` 的 `node_vectors`；未修改的笔记在后续 rebuild 时复用缓存不重复扣费，切换 `DREAM_EMBED_MODEL` 会自动重算。
* 仅提供 `/v1/chat/completions` 的纯聊天中转网关通常不提供 `/v1/embeddings`（需使用支持 Embeddings 的后端或本机 Ollama）。

## 防重复、控 Token 与多场景机制

* **防重复与低信号预过滤**：`state.json` 记录 `turn_count + sha256` 增量切分；启用 `DREAM_SKIP_LOW_SIGNAL=1` 时零 Token 跳过无决策/无报错且 `<6 turns` 的纯寒暄短会话；自动跳过自蒸馏、Claude `isSidechain` 与 Codex `forked_from_id` 父前缀。
* **防半成品与分片并发预算**：默认 **30 分钟冷静期**（`MIN_IDLE_MINUTES=30`）；停跑重启默认回看 **7 天**；单次默认 `MAX_SESSIONS=10`、`MAX_EST_TOKENS=150000`、`MAX_SINGLE_SESSION_TOKENS=15000`、`MAX_BYTES=120000`（单一默认值来源 `tools/dream_config.py`）。超大长会话按预算滑动游标切分续吃。
* **Always-On 零消耗唤醒 + Compiler 单轨并发**：`tools/dream_always_on.sh` 平时 0 token 休眠；达标后先对每条 slice 注入 `~15ms` 本地 `brain_recall` 预召回去重上下文，再以只读 Extractor 全并发提取（`ANALYZER_CONCURRENCY=4`）→ `dream_compiler.py` 确定性编译（含 `source_quote` 3-gram Dice 模糊自动修复 `repaired_quotes`）并受统一写锁 `.kb-write.lock` 保护，LLM 阶段完全零磁盘写权限。
* **只读 HTTP SSE 工具循环**：`ANALYZER_RUNNER=http` 时，[dream_http_chat.py](tools/dream_http_chat.py) 以纯 Python 标准库走 SSE 流式传输（`DREAM_HTTP_STREAM=1`、`User-Agent: agent-dream/1.0`）直连 OpenAI 兼容网关，内置 `429/500/502/503/504/524`/超时的指数退避重试，暴露锁定在 `$KB_DIR` 内的 **3 个只读工具**（`glob` / `grep` / `read_file`）及大段 read 折叠。
* **结构化运行账本**：每次真实运行均通过 [dream_ledger.py](tools/dream_ledger.py) 向 `.dream/runs.jsonl` 写入分阶段耗时（`preflight / analyze / organize / validate / govern`）、token/费用汇总、召回评测与回滚标记，并在 `last-auto-run.json` 中持久保留 `last_success`（不被后续 `idle_interval` 覆盖）。
* **索引收敛、召回基准评测与 Transcript 分级保留**：主力检索索引收敛到内置 SQLite `brain.db`，`basic-memory reindex` 默认关闭（`DREAM_BASIC_MEMORY_REINDEX=0`）；在 `$KB_DIR/.dream/eval/recall.jsonl` 放置基准集后，可用 `dream_brain.py eval` 产出 Hit@1/3/5、MRR 及非 Top-1 失败归因；旧 transcript 按 `TRANSCRIPT_COMPRESS_DAYS=30` 压缩、`TRANSCRIPT_DELETE_DAYS=90` 清理（被引用原文永保可溯源）。
* **SIM 提案账本与 7 天自动审计**：对反复出现的 Harness/Skill 失效写入 `meta/sim-proposals.md`（永不自动改全局规则）；可用 `dream_gate.sh sim audit` 自动扫描采用 7 天以上且跨 ≥3 篇新 transcript 的悬置提案，标记 `[建议验证]` / `[检测到复发]` / `[观察中]` 并辅助决策闭环。
* **安全与重试**：导出期自动掩码 `sk-` / `ghp_` / `AKIA` / `PRIVATE KEY`；待蒸馏文件记入 `.dream/pending.json`，部分失败只重试未完成项。
* **精准分类**：可选在 `$KB_DIR/.dream/projects.json` 配置路径映射，例如：
  ```json
  {
    "/Users/alice/workspace/payment-svc": "payment-svc",
    "chat-adapter-": "chat-platform"
  }
  ```
  导出器自动在 transcript 头部注入 `PROJECT_HINT` 与 `TARGET_DIR`，引导分析员准确落盘。
* **脱敏形态扩充**：导出期自动掩码的 `REDACT_PATTERNS` 共 **17 类凭证形态**——涵盖私钥块、JWT（`eyJ` 三段式及截断两段形态）、Bearer、GitHub 全家族（`ghp_` / `gho_` / `ghu_` / `ghs_` / `ghr_` / `github_pat_`）、GitLab `glpat-`、Slack（`xox*` token 与 webhook URL）、Google `AIza`、Stripe `sk_live_` / `rk_live_`、`sk-ant-` / `sk-` 系列、AWS `AKIA`/`ASIA`、带密码 URI、Basic Auth 与 `x-api-key`；存量 transcripts 用 `tools/redact_existing.py` 一次性重脱敏（`--dry-run` 预览）。
* **SIM 待闭环提醒**：organizer 收尾后自动扫 `meta/sim-proposals.md`，把 `accepted` / `proposed` 且 `actual_outcome` 为空或仍是占位符的条目列到日志，条数计入 status 的 `sim_open` 字段（只提醒不阻塞，退出码不变）；`brain_brief` 同口径，两处计数永不打架。
* **`_index.md` 指针卡纪律**：索引是新 agent 开工先读的指针卡，条目只写「是什么 + 何时读」；`validate.py` 在 strict-layout 档对超过 **200 UTF-8 字节**的条目判 FAIL（中文一字约 3 字节，取更严一侧口径），organizer 提示词带同一条硬约束，蒸馏期当场压缩。

## 防退化治理与安全边界

* **快照、缩减保护与打捞回滚（`tools/dream_governance.py`）**：提供 `snapshot` / `check-diff` / `undo` / `history` / `salvage [list|dismiss|restore]`，写入 `.dream/history/`（90 天滚动，最多 100 次）与 `.dream/salvage.json`；默认单篇活笔记单次正文缩减上限为 `25%`（`MAX_SHRINK_RATIO=0.25`），并锁定 `type: military-rule` 与 `locked: true` 笔记不可静默删除或大幅缩减。
* **Always-On 治理闭环与连续失败熔断**：`tools/dream_always_on.sh` 在蒸馏前自动 `snapshot`、校验后自动 `check-diff`；凡发生 `analyzer_failed` / `organizer_failed` / `validation_failed` / `governance_failed` 任一失败路径均自动 `undo --force` 回滚快照并保留 `pending.json`（不留脏基线）；连续失败默认达 `5` 次（`MAX_CONSECUTIVE_FAILURES=5`）自动熔断，修复后用 `--reset-breaker` 重置恢复。
* **启动前模型预检**：导出/快照/Analyzer 之前，先用同一 runner + model 对 analyzer 与 organizer 各发一个最小请求（`DREAM_PREFLIGHT_MODELS=1` 默认开，同模型去重只探一次，单次预算 `DREAM_PREFLIGHT_BUDGET_USD=0.50`、超时 `DREAM_PREFLIGHT_TIMEOUT_SEC=90`）。任一失败即以 `model_unavailable` 退出：不导出、不建快照、不烧 analyzer token、`pending.json` 原样保留，且计入熔断器。`--status` 会高亮上次哪个模型探测失败，避免"模型在网关下线后每晚白白烧 analyzer 再回滚"。
* **残留快照自动收尾**：运行若被外力中断（脚本运行中被修改导致 bash 解释器崩溃、机器重启、`kill -9`），`EXIT trap` 不可靠，快照会永远停在 `active` 且知识库处于半成品。下次启动（含 idle 退出前）会用 `dream_governance.py stale-active` 找出"创建时间晚于上次状态写入"的未回滚快照并自动 `undo`，收尾动作记入 `.dream/logs/stale-cleanup.log`；锁被持有时跳过，交由正在运行的进程处理。
* **信任层级标注与分级防注入外壳**：`tools/export_sessions.py` 将混在 `role="user"` 中的 `tool_result` 拆为独立 `tool_result [trust=tool]` 轮次，并在每个 turn 头标自动标注 `[trust=owner]` / `[trust=owner+quoted]` / `[trust=assistant]` / `[trust=tool]`（正文零改动）；`tools/dream_brain.py` 与 `tools/dream_brain_mcp.py` 对读出笔记施加分级防提示词注入外壳（`military-rule` 标 `[硬约束]` / `[BINDING]`，普通笔记标参考非指令），并在 Hook 与 `brain_stats` 透出 Always-On 熔断告警。
* **瞬态噪声与反僵尸复生检测（`tools/validate.py`）**：新增瞬态进度噪声 WARN 检测（PR 号 / SHA / CI 状态 / `pending` 等复合命中 ≥ 2 项），并在 `--mode deep` 下对照 `status: superseded` 与近 30 天打捞条目检测废弃方案复生（默认 WARN，加 `--strict-readd` 判为 FAIL）。

## 状态面板

`tools/dream_dashboard.py` 用一份 `collect()` 喂三种出口，口径永远一致：

* `--json`：吐一份状态快照 JSON（脚本 / 其他 agent 直接吃）；
* `--serve [port]`（默认 `8765`）：本地 HTTP，浏览器开一个页面（零外部依赖，标准库 `http.server`）——深色主题，项目卡可折叠、运行行可展开、表格/卡片视图切换；
* `brain_dashboard` MCP 工具：接入 MCP 的 agent 一行调用，拿到同一份数据（只读）。

快照内容：最近一次运行状态与年龄、pending 队列、熔断器、launchd 调度、各项目 KB 体量、`_index.md` 指针卡纪律、知识库图谱质检卡（断链/未链接提及/综合漂移）、待闭环 SIM 与负知识账本、Compiler 隔离区（试放行 Diff / 重放 / 忽略）、零依赖 2D Canvas 脑图可视化（含滑出式笔记阅读抽屉）与最近 10 次运行（含回滚标记）。面板还带一页**可编辑蒸馏配置**：改 runner / model / 预算阈值后直接写回 `$KB_DIR/.dream/always-on.env`（仅白名单键、严禁换行/引号/`$`/`}` 等 shell 注入字符、写前自动原子备份保留 5 份；`POST /api/config` 强制校验同源 `Origin` 与 `Content-Type: application/json` 防跨站 CSRF）。

macOS 用户可用 `tools/dream-panel/build.sh` 把 WKWebView 原生壳编成独立 `/Applications/dream.app`——启动时自动拉起 `--serve`（随机空闲端口），关窗即收子进程，零第三方依赖（只需 Xcode Command Line Tools）。

## 新电脑一键部署（零数据耦合）

本仓库**只含机制代码，不含任何个人或公司知识数据**。换新电脑/新公司时只需两行命令：

```bash
git clone https://github.com/AI-WT-NT/agent-dream.git ~/Projects/agent-dream
~/Projects/agent-dream/tools/bootstrap.sh --with-launchd   # 自动初始化空白 ~/knowledge、挂接已装 Agent 与 Claude 联想 Hook，并开启每日 03:30 定时做梦
```

## 日常用法

```bash
# 1. （可选）挂载 basic-memory 外接索引（默认已使用内置 brain.db，无需额外安装）
# uv tool install basic-memory && basic-memory project add kb ~/knowledge

# 2. 检查窗口与待蒸馏队列
./tools/dream_gate.sh check
./tools/dream_gate.sh pending

# 3. 预览或执行多源增量导出（默认导出不推进 last_run）
python3 tools/export_sessions.py --dry-run --verbose
./tools/dream_gate.sh export

# 4. 蒸馏：对 pending.json 里每份 transcript 运行 Always-On（只读提取 + 确定性 Compiler 模式）
./tools/dream_always_on.sh --force --preview-compiler   # 无损预览 compiler 补丁与 Diff
./tools/dream_always_on.sh --force                      # 正式执行（只读 Extractor -> 确定性 Compiler）

# 5. 过硬闸门（deep 档回查原文、支持跨源合并引文、检查断链/目录规范/瞬态噪声/反僵尸/漂移/未链接提及）
python3 tools/validate.py --check --mode deep --strict-layout --strict-readd --mentions --root "$KB_DIR"

# 6. 标记完成、编译隔离区、SIM 审批与三态纠错
./tools/dream_gate.sh mark-done
./tools/dream_gate.sh quarantine list                   # 查看/重放被隔离补丁：quarantine show|replay|dismiss
./tools/dream_gate.sh sim list                          # 审批或 7 天审计提案：sim audit | sim decide <SIM-ID> --status ...
./tools/dream_gate.sh correct --slug <auth-slug> --old "<旧说法>" --new "<新说法>"   # 默认 dry-run 预览，加 --apply 落盘
python3 tools/dream_brain.py evidence "*" --query "<关键词>" --since 2026-12-01  # L0 跨会话原文全文检索

# 7. Always-On 夜间自动唤醒（macOS launchd，默认每天 03:30，0 token 预检）
./tools/dream_always_on.sh --dry-run         # 零 token 预检试跑
./tools/install_launchd.sh install 3 30      # 安装并激活每天 03:30 唤醒
./tools/dream_always_on.sh --status          # 查看上次运行结果、熔断器状态与模型预检结果
./tools/dream_always_on.sh --reset-breaker   # 连续失败 5 次熔断后手动重置

# 8. 历史快照、一键回滚与打捞区管理（.dream/history/ 与 .dream/salvage.json）
./tools/dream_gate.sh history                # 查看最近蒸馏快照（90 天滚动，最多 100 次）
./tools/dream_gate.sh undo [--run-id ID] [--force]  # 回滚最近一次或指定快照（也支持直接传位置参数 <ID>）
./tools/dream_gate.sh salvage list           # 查看打捞条目（亦支持 restore / dismiss）

# 9. 类人脑记忆图谱构建、日期窗口召回、受控原文钻取与零依赖 stdio MCP（<20ms、0 模型 token）
python3 tools/dream_brain.py build --prune                         # 构图 + 跨 Agent transcript 离线共读挖掘 + 艾宾浩斯修剪
python3 tools/dream_brain.py recall "socket timeout" --since 2026-12-01 --explain
python3 tools/dream_brain.py evidence <slug> --query "apply_defaults" --include-neighbors
python3 tools/dream_brain.py eval                                  # 40+ 用例 Hit@1/3/5 & MRR 基准评测
python3 tools/dream_brain.py reinforce <slug1> <slug2> --rebuild   # 手动赫布强化与共现建边（日常由 MCP/Hook 自动完成）
python3 tools/dream_brain_mcp.py                                   # 启动零依赖 stdio MCP 服务（bootstrap.sh 自动接入各 Agent）
# Claude Code 双钩子（bootstrap.sh 自动挂接，均严格 fail-open）：
#   UserPromptSubmit: python3 ~/Projects/agent-dream/tools/dream_brain.py hook
#   PostToolUse(Read): python3 ~/Projects/agent-dream/tools/dream_brain.py hook-read
```

## 测试

```bash
python3 -m unittest discover -s tools -p 'test_*.py' -v
```

## 设计来源

提示词与纪律改编自 Anthropic 的 [CMA dreaming cookbook](https://github.com/anthropics/claude-cookbooks)（MIT）与 Always-On Agent 零消耗待机蓝图；溯源字段参考 [Cognee](https://github.com/topoteretes/cognee) 与 [Graphiti](https://github.com/getzep/graphiti)；跨模型可迁移溯源与规则自进化提案账本（含非对称不可回滚负知识）参考 Google（Cloud AI 为主、DeepMind 参与）《Self-Improvement Memory Enables Continual Recursive Self-Improvement》(arXiv:2611.18856)，仅借 schema 不借自动闭环；三态事实纠错律与漂移门禁吸收自 [Google Knowledge Compiler](https://github.com/GoogleCloudPlatform/knowledge-compiler)（OKF v0.3）；无嵌入词法超边、`next_clues` 多跳线索与受控原文证据钻取受 Zleap **SAG2 / SAG-Mem**（`arXiv:2610.22588`）及 **PRO-LONG**（`arXiv:2607.20064`）启发；长期运行防退化治理（反僵尸复生、误杀打捞、连续失败熔断与信任边界隔离）参考 [Orca](https://github.com/stablyai/orca) Bot 记忆工程实践。

## License

MIT
