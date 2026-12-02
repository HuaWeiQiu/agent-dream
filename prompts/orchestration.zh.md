# 多角色编排规范(auto-review 版)

> 任务级持久的执行纪律:发任务 → 拆 plan → 派角色 → 强制互审 → 落盘闭环。
> 设计参照 OpenAI《Securing persistent agents》的 auto-review + Anthropic《Managed Agents》的 session/手分离。
> 配套:alma plan(plan.json 落盘,状态在库不在记忆)。

## 三条铁律

1. **implementation 块后必挂 review 块**——每个写代码的任务块,后面必须跟一个 `type: review` 块(reviewer 用 evaluator 角色,`maxReviewCycles: 3`)。没有 review 块的 plan 不许开工。这是 OpenAI "第二个 LLM 审第一个 agent 的所有动作"的落地;人类只留给高价值审批,防 review fatigue。
2. **reviewer 三不信**——不信提交者自述(自己跑测试/红绿验证/边界 diff);不信"我没越界"(git diff --stat 对照约束清单);不信"既有失败与我无关"(基线复跑对照)。判 FAIL 必须带 file:line 或命令输出。
3. **预算先于开工**——plan 顶层必填 `budget` 字段(任务预计消耗的子代理数/轮次上限)。超过即停,回来找人类加钱。参照 cookbook 的 BUDGET_USD:估算超限直接拒跑。

## plan.json 模板(最小)

```json
{
  "title": "…",
  "goal": "完成的可验证判据",
  "budget": {"maxSubagentRuns": 12, "maxReviewCycles": 3},
  "tasks": [
    {
      "id": "T1",
      "title": "…",
      "acceptance": ["可验证判据"],
      "blocks": [
        {"id": "B1", "type": "implementation", "agent": "coder", "instructions": "…"},
        {"id": "R1", "type": "review", "agent": "evaluator", "deps": ["B1"], "maxReviewCycles": 3,
         "instructions": "按 acceptance 判据审;三不信;FAIL 带 file:line"}
      ]
    }
  ]
}
```

## 角色分派表

| 块类型 | 角色 | 输出 |
|---|---|---|
| implementation | coder(或 developer,若模型可用) | 改动+自测 |
| review | evaluator | PASS/FAIL+证据,禁止自己修 |
| research | researcher | 结论+file:line,禁止推测 |
| 规划/拆解 | planner(或主线自己) | plan.json |

## 落盘与恢复

- plan 用 `alma plan set --file` 落盘;每块完成更新状态,进度在库,换会话/重启不丢
- 每个块的派发与结果记入该任务 thread;Alma 的 agent_op_traces 已自动留痕(868+ 条在库)
- 任务级闭环 = 全块 PASS + commit 落分支;**合并 PR 归人类**

## 已知边界(如实)

- 子代理借主线身份,commit 作者统一为编排者署名——精确到角色的归责靠 agent_op_traces 查
- 凭证隔离靠纪律(worktree 隔离/密钥用完即弃),非机制
