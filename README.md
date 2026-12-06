# agent-dream

[中文](README.md) | [English](README.en.md)

面向**多 Agent 协作的全局记忆蒸馏机制**：把本机所有 AI Agent（Alma / Claude Code / Codex / Antigravity / Kimi Code / DeepSeek Harness / ZCode / Cursor 等）干活的过程，自动蒸馏成一份**分类清晰、不会过期、可溯源、所有 Agent 共读**的项目知识库，并参照 Google **SIM（Self-Improvement Memory, arXiv:2611.18856）** 的记录格式维护一本可审计的规则/Skill 自进化**提案账本**（只提案、人工审批、不自动闭环）。

目标很简单：**让每个新开的 Agent 开工前读一遍全局库就知道当前项目现状、决策理由和踩过的坑；平时 0 token 休眠，攒够新会话或到点自动唤醒增量沉淀，不重复、不烧钱、不泄密、不越权。**

## 它是什么（以及不是什么）

* ✅ **多源增量导出 + 蒸馏流水线 + 硬闸门**：按游标增量采集各 Agent 会话 → 脱敏与自动分片 → 并发蒸馏归入指定目录 → 原文溯源/凭证/断链硬校验 → 全局索引
* ✅ **内容与成本纪律**：只记「为什么」不记「是什么」；冷静期防半成品；Token 预算 + 低价值过滤防烧钱
* ❌ **不是重型总线或记忆引擎**：零外部依赖、默认不常驻后台服务（仅按需打开本地 `dream_dashboard` HTTP 状态面板）；主力检索基于内置 SQLite `brain.db` 与零依赖 stdio MCP，[basic-memory](https://github.com/basicmachines-co/basic-memory) 降级为可选外接索引（`DREAM_BASIC_MEMORY_REINDEX=0`）。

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
    ├── runtime.db                      #   统一 SQLite WAL 运行态持久库（状态/游标/队列/账本/赫布/打捞/快照 11 表）
    ├── state.json                      #   兼容态/镜像：全局窗口 + 每会话游标（turn_count + sha256）
    ├── pending.json                    #   待蒸馏队列（部分失败时只重试未完成项）
    ├── always-on.env                   #   可选：Always-On 唤醒阈值、分级模型、编译器开关与 Embedding 配置
    ├── last-auto-run.json              #   最近一次自动唤醒状态报告（含持久保留的 last_success 与熔断状态）
    ├── runs.jsonl                      #   结构化运行账本（最近 200 次：分阶段耗时 / usage & cost / 是否回滚）
    ├── quarantine/                     #   Compiler 模式逐条隔离区（失败 PatchBatch JSON 与原因，支持 list|show|replay|dismiss）
    ├── projects.json                   #   可选：本地路径 → 标准项目名映射（防串台）
    ├── synonyms.json                   #   可选：Layer A 概念同义词组（零依赖，bootstrap 自动生成起步模板）
    ├── brain.db                        #   SQLite 原生 FTS5 Schema v3 倒排与邻接索引（O(1) 词元点查 + 2-stage 分词）
    ├── brain_activity.json             #   赫布强化计数、共激活边与已挖掘 transcript 游标
    ├── brain_vectors.json              #   可选：Layer B 节点语义向量增量缓存（仅开启 Embedding 时生成）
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
  dream_store.py           统一 SQLite WAL 运行态持久库（.dream/runtime.db，收口 11 张状态/游标/队列/账本/赫布/打捞/快照表，平滑迁移并支持纯 SQLite 模式）
  dream_compiler.py        Patch/Claim IR 确定性蒸馏编译器（逐条溯源/脱敏/军规/负知识查重预检、彩色 Diff 预览、`quarantine list|show|replay|dismiss` 闭环、规范 Markdown 渲染与确定性 _index.md 维护）
  dream_correct.py         三态事实纠错引擎（Write-Correctness Laws：唯一权威页更新 / 活笔记复述转 `[[wikilink]]` / 军规锁人工复核 / 历史冻结 + SHA-256 CAS + 自动校验回滚 + 接入 `undo` 账本）
  dream_governance.py      防退化治理引擎：snapshot(CAS 去重) / check-diff / undo / history / salvage（锁定军规防删、25% 缩减上限、90 天回滚）
  dream_brain.py           类人脑记忆图谱与激活扩散召回引擎（SQLite 原生 FTS5 Schema v3 + 两级标识符感知分词 + `<untrusted-snippet>` 防注入围栏 + `since/until` 日期窗口 + `next_clues` 线索导引 + Hybrid Seed + 2 跳 PPR + SAG 2.0 + 受控原文钻取 `evidence` + 三路赫布 + `eval` 召回基准评测）
  dream_brain_mcp.py       跨 Agent 零依赖 stdio MCP 服务（暴露 brain_recall / brain_read 含 `<untrusted-snippet>` 分级防注入围栏 / brain_evidence 关联归档原文按需钻取 / brain_stats 含熔断与图谱质检 / brain_brief 开工简报 / brain_recent 近 48h 跨工具热上下文 / brain_dashboard 状态快照）
  dream_dashboard.py       状态面板：一份 collect() 三种出口（--json 快照 / --serve 本地 HTTP / MCP brain_dashboard），含知识库图谱质检卡、「编译器 & 隔离区」试放行 Diff / 重放 / 忽略、SIM 审批与负知识账本、可编辑蒸馏配置页
  dream-panel/             macOS WKWebView 原生壳（main.swift + build.sh → /Applications/dream.app）
  dream_http_chat.py       http runner 的 OpenAI 兼容沙箱工具循环客户端（纯标准库，5 文件工具，乐观锁 sha256 + 历史读折叠 + token 统计）
  install_launchd.sh       macOS launchd 定时唤醒一键安装/卸载/状态查询
  export_sessions.py       多源增量导出器（Alma / Claude / Codex / Antigravity / Kimi / DSH / ZCode / Cursor，turn 头标自动注入 [trust=...] 信任层级，支持 `--gc-transcripts` 分级保留）
  dream.sh                 手动按 thread-id 导出单条 Alma 对话的辅助脚本（日常增量/脱敏导出由 export_sessions.py 统一承接）
  dream_yaml.py            validate.py 与 dream_governance.py 共享的 frontmatter 与笔记原语（唯一真源，两模块只做再导出）
  dream_io.py              零兄弟依赖共享基础层（原子写 / fcntl.flock / Py3.9 ISO 时间 / 安全 SQLite URI / 17 类脱敏快速路径 / 路径边界项目推断）
  dream_config.py          导出/唤醒默认值、KB_DIR 回退顺序与 always-on.env 解析的唯一来源（Python import，Bash 用 --kb-dir / --shell）
  dream_env.sh             共享环境加载器：命令行变量 > always-on.env > 默认值（env 文件写成普通赋值也不会覆盖显式传入值）
  dream_ledger.py          Always-On 状态与结构化账本工具（原子写 last-auto-run.json 保留 last_success、追加 runs.jsonl、聚合 usage）
  dream_sim.py             SIM 提案账本与非对称回滚负知识引擎（`open-count` / `list` / `decide` / `negative-context`，负知识永久保留并反哺编译器去重）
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
  analyzer.zh.md           分析员（legacy 模式）：一份 transcript → 项目笔记 + 可选 SIM 规则/Skill 改进提案
  extractor_ir.zh.md       只读抽取器（compiler 模式）：零磁盘写权限，仅输出结构化 PatchBatch v1 JSON 交 dream_compiler.py 编译
  organizer.zh.md          收尾员（legacy 模式）：去重 / 合并 / 归位目录 / 维护 SIM 账本与 _index.md
  orchestration.zh.md      多角色编排规范（auto-review 三铁律 + 预算闸门）
```

## 类人脑记忆图谱与跨 Agent MCP（三项核心升级）

1. **Hybrid Seed 点火（零依赖同义词层 + 可选本地/远程 Embedding 插槽）**
   * **Layer A（常开、零外部依赖、`<1ms`）**：构图时自动解析笔记 frontmatter 中可选的 `aliases` / `symptoms`（口语表达与报错签名）并赋予高 BM25F 权重；召回时结合 `$KB_DIR/.dream/synonyms.json` 中的概念同义词组展开查询，即使未来提问换了措辞也能精准点火。
   * **SAG 2.0 查询期动态实体超边（SQLite FTS5）**：强种子点燃后，自动从 `brain.db` 的 `notes_fts_vocab` / `notes_fts_inst` 提取高稀有度实体词元（`2 <= df <= 8%`），实时桥接共享同一实体的未显式互链笔记（`hyperedge:<entity>`）；同时支持可选 `since` / `until` 日期窗口过滤 `valid_from`，并在 `explain=True` 时吐出 `next_clues` 供主 Agent 发起 2 跳定向追查。
   * **Layer B（可选插槽，默认 `DREAM_EMBED_PROVIDER=off`）**：纯标准库 `urllib.request` 对接本地 Ollama（如 `ollama pull bge-m3` 并在 `always-on.env` 设置 `DREAM_EMBED_PROVIDER=ollama`）或 OpenAI 兼容接口（`DREAM_EMBED_PROVIDER=openai`），节点向量按内容哈希增量缓存在 `.dream/brain_vectors.json`；查询期受 `DREAM_EMBED_TIMEOUT_MS=150` 严格超时保护，任何网络/服务异常均静默回退到 Layer A（strict fail-open）。
2. **三路全自动赫布强化（用进废退）**
   * **Claude Code `PostToolUse(Read)`**：读取知识库笔记时通过 `dream_brain.py hook-read`（`<10ms`、静默 fail-open）自动记录同会话共读并强化节点与共现边。
   * **MCP `brain_read` 自动记账**：任意接入 MCP 的 Agent 通过 `brain_read` 展开笔记时，自动在同一会话内累计读过的节点并建立/加强赫布共现边。
   * **夜间 `build --prune` 离线挖掘与修剪**：遍历新导出的全量 transcript（覆盖 8 类 Agent、0 额外 token），从 `[[slug]]` 与笔记路径引用中离线挖掘共读边，同时按艾宾浩斯遗忘曲线修剪低活跃弱边。
3. **跨 Agent 零依赖 stdio MCP（`tools/dream_brain_mcp.py`）**
   * 纯 Python 标准库 JSON-RPC 2.0 over stdio，提供 **7 个轻量工具**：`brain_recall`（返回指针卡片、激活扩散路径与 `next_clues` 多跳线索，支持可选 `since`/`until` 日期过滤，不倾倒正文）、`brain_read`（严格路径防穿越校验读正文、附分级 `<untrusted-snippet>` 防注入围栏并自动赫布强化）、`brain_evidence`（仅按笔记声明的 `source_document` 及可选 1 跳邻居白名单钻取 `.dream/transcripts/` 脱敏原文片段，强制 `raw-transcript-evidence` 围栏）、`brain_stats`（查看图谱拓扑、强化统计、图谱漂移摘要与 Always-On 熔断告警）、`brain_brief`（开工简报：传 `cwd` 一行调用，按路径映射推断项目，返回必读笔记 / 近 7 天改动 / 待闭环 SIM 提案与 `_index.md` 指针）、`brain_recent`（0–14 天跨 8 工具未蒸馏热上下文脱敏索引，默认 `<500ms`）、`brain_dashboard`（只读状态快照，与状态面板同一份数据，见下文「状态面板」）。
   * `tools/bootstrap.sh` 已自动为检测到的 **Claude Code (`~/.claude.json`)、Antigravity (`~/.gemini/config/mcp_config.json`)、Codex (`~/.codex/config.toml`)、Cursor (`~/.cursor/mcp.json`)、Kimi Code (`~/.kimi-code/mcp.json`)、DeepSeek Harness (`~/.dsh/profiles/desktop/cordis.patch.yml`)** 幂等挂接 `agent-dream` MCP。

## 防重复、控 Token 与多场景机制

* **防重复**：`state.json` 记录每个会话的 `turn_count + sha256`——内容未变直接跳过；长会话跨天续聊**只导出新增轮次**（`.turnsN-M.txt`，附 1 轮前文锚点）；自动跳过自蒸馏会话、Claude `isSidechain` 子代理与 Codex `forked_from_id` 已蒸馏父前缀。
* **防半成品**：默认 **30 分钟冷静期**（`MIN_IDLE_MINUTES=30`），正在进行中的活跃会话先不导。
* **控 Token 与防大长会话饥饿**：停跑很久重启默认最多回看 **7 天**（`MAX_LOOKBACK_DAYS=7`）；单次受 `MAX_SESSIONS=6`、`MAX_EST_TOKENS=100000` 与单会话公平上限 `MAX_SINGLE_SESSION_TOKENS=25000` 预算保护（默认值唯一来源 `tools/dream_config.py`，手动 `dream_gate.sh export` 与夜间 Always-On 同口径，均读取 `always-on.env` 覆盖）；**遇到超大长会话不再整段饿死**，自动按预算滑动游标切出前段完整 turns 导出并停在切点，剩余 turns 下次唤醒无缝续吃；自动跳过过短/纯 429 报错会话；工具输出折叠重复行并截断；超大 transcript 按 turn 边界自动切分为 `.part1ofN`（默认 `MAX_BYTES=120000` 字节/片）。
* **Always-On 零消耗唤醒 + 并发加速**：`tools/dream_always_on.sh` + `tools/install_launchd.sh` 遵循 Anthropic Always-On 蓝图——平时 0 token 休眠，唤醒后先做零 token 预检（间隔 + 新增会话/token 阈值），未达阈值直接退出；达标后采用分级模型（Analyzer 轻量快模型支持 `ANALYZER_CONCURRENCY=2` 并发槽位 + Organizer 强模型），且 LLM 阶段禁用 Bash 工具防止提示词注入越权。
* **按角色 runner + 沙箱 HTTP 工具循环**：`ANALYZER_RUNNER` / `ORGANIZER_RUNNER` 可分别为分析员与收尾员指定各自的执行器（`auto | claude | codex | kimi | http`），未设置回落 `DREAM_RUNNER`，老配置无感。选择 `http` 时，[dream_http_chat.py](tools/dream_http_chat.py) 以纯 Python 标准库直连任意 OpenAI 兼容网关（`DREAM_HTTP_URL` / `DREAM_HTTP_KEY`），提供严格锁死在 `$KB_DIR` 内的 **5 个沙箱文件工具**（`glob` / `grep` / `read_file` / `edit_file` / `write_file`，禁 Bash、禁路径穿越、禁写 `.dream/`、仅允许只读 `.dream/transcripts/`），支持 **`read_file` 返回 `sha256` + `write_file` 可选 `expected_sha256` 乐观锁**、**≥2 轮前的大段 `read_file` 输出自动折叠省 token**（`--no-fold-reads` 可关）以及 `--usage-file` 汇总 token/费用。
* **`_index.md` 单写者 + 结构化运行账本**：并发 Analyzer 阶段仅可只读 `_index.md` 并在 JSON 输出中汇报 `index_entries`，由单线程 Organizer 统一维护 `_index.md`（从根上消除并发竞态覆盖）；每次真实运行均通过 [dream_ledger.py](tools/dream_ledger.py) 向 `.dream/runs.jsonl` 写入分阶段耗时（`preflight / analyze / organize / validate / govern`）、token/费用汇总、召回评测与回滚标记，并在 `last-auto-run.json` 中持久保留 `last_success`（不被后续 `idle_interval` 覆盖）。
* **索引收敛、召回基准评测与 Transcript 分级保留**：主力检索索引收敛到自研 `brain.db`（配合可选 Ollama `bge-m3` 插槽），`basic-memory reindex` 降级为可选开关（默认 `DREAM_BASIC_MEMORY_REINDEX=0`，需启用时设 `1`）；在 `$KB_DIR/.dream/eval/recall.jsonl` 放置「查询 → 期望 slug」基准集后，可用 `dream_brain.py eval` 或夜间建图后自动产出 Hit@1/3/5 与 MRR 并对退步（`>0.05`）告警；未获任何笔记 `source_document` 引用且不在 `pending.json` 中的旧 transcript 按 `TRANSCRIPT_COMPRESS_DAYS=30` 自动 gzip 压缩、按 `TRANSCRIPT_DELETE_DAYS=90` 自动清理（被引用的原文永不动，保障 `validate.py --mode deep` 长期可溯源）。
* **SIM 风格自进化提案账本**：借用 Google《Self-Improvement Memory》的记录格式（假设 → 预期 → 实测结果 → 验证上下文）以便跨模型迁移，但不复刻其自动评估闭环——本项目没有 benchmark，实测结果由人工回填；对反复出现的 Agent 规则/Skill 失效问题仅写入 `meta/sim-proposals.md`（状态 `pending_review`），绝不自动修改全局规则或 Skill，人工审批后再合并并回填验证结果。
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
git clone https://github.com/HuaWeiQiu/agent-dream.git ~/Projects/agent-dream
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

# 4. 蒸馏：对 pending.json 里每份 transcript 运行 Always-On（compiler 或 legacy 模式）
./tools/dream_always_on.sh --force --preview-compiler   # 无损预览 compiler 补丁与 Diff
./tools/dream_always_on.sh --force                      # 正式执行（或手跑 prompts/analyzer.zh.md + organizer.zh.md）

# 5. 过硬闸门（deep 档回查原文、支持跨源合并引文、检查断链/目录规范/瞬态噪声/反僵尸/漂移/未链接提及）
python3 tools/validate.py --check --mode deep --strict-layout --strict-readd --mentions --root "$KB_DIR"

# 6. 标记完成、编译隔离区、SIM 审批与三态纠错
./tools/dream_gate.sh mark-done
./tools/dream_gate.sh quarantine list                   # 查看/重放被隔离补丁：quarantine show|replay|dismiss
./tools/dream_gate.sh sim list                          # 审批提案：sim decide <SIM-ID> --status accepted|rejected ...
./tools/dream_gate.sh correct --slug <auth-slug> --old "<旧说法>" --new "<新说法>"   # 默认 dry-run 预览，加 --apply 落盘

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
