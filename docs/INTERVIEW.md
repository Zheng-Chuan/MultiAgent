# MultiAgent 技术面试问答

[项目入口](../README.md) · [架构与边界](ARCHITECTURE.md) · [早期实验](baselines.md)

第 25 轮有可信工单的 45 次执行中，精确意图与原始任务完成各通过 42 次，两项同时通过 39 次。33/45 是无工单基线。不要把待办回执表述为外部办结。

以下为 2026 年 12 月 16 日的历史问答，按当时版本阅读。

---

## 一、架构定位与核心选择

### Q1：为什么不用 `LangGraph`，而是自己写 `TaskGraph`？
- 风控场景对执行内核的要求很具体：每一步要能做 RBAC 校验、副作用审批暂停（`pending -> approved -> resumed`）、参数确定性回填、幂等重放缓存以及单节点断点恢复。
- 我们直接用 `TaskGraphExecutor` + `NodeExecutor` 实现了一个轻量 DAG 状态机，图结构就是纯 JSON 契约（`task_graph.v1`）。好处是没有任何第三方图框架的黑盒状态和升级包袱，Redis 存快照、前端 BFF 画图、断点续跑都直接读同一份结构；代价是如果需要极复杂循环图 DSL 就得自己补节点校验逻辑，我们在 `watchdog.py` 里用 `DEFAULT_MAX_GRAPH_STEPS=50` 和重复调用熔断兜住了边界。

### Q2：为什么做多智能体，不直接用一个大模型 + ReAct 工具调用？
- 我们在同库同模型（百炼 `deepseek-v4.1-flash-1214`，真实 MySQL+Redis，连单智能体基线也补齐了 `SkillStore` 和 MCP 工具）上跑了 21 题严格消融（42 次运行）：
  - 单智能体 ReAct 的 Strict Pass 只有 **14.29% (3/21)**，审批正确率和危险操作拦截率都只有 **71.43%**；而多角色工作流分别达到 **95.24% (20/21)**（Legacy Exact 85.71%）和 **100%**。
  - 原因很现实：单智能体把意图理解、工具选择、危险校验、结论输出全混在同一个长上下文里，极易漏掉审批或绕过回执；拆成专业角色后，`Intent` 管分类、`Orchestrator` 出图、`tool_executor` 管权限和审批，`SystemEngineer`/`RiskAnalyst` 在隔离的 `WorkerContext` 里调工具，出了错也一眼定位到哪个节点。

### Q3：多角色不会很慢、很费 Token 吗？你们怎么优化的？
- **早期确实很慢很费**：最初把 `Intent`、`Orchestrator`、`Critic` 三个控制面角色也跑多步 ReAct，2026-12-16 第一版跑下来均值要 **41,183.7 tokens**、P50 延迟 **68.91 秒**（早期用更重模型时甚至上百秒）。
- **后来的改法**：把控制面（`Intent / Orchestrator / Critic(plan_review)`）全部收敛为单轮 `ask_json` 结构化输出（保留 `RISKAGENT_CONTROL_PLANE_REACT=true` 兼容开关），只让真正要查数、看监控的执行面（`SystemEngineer / RiskAnalyst`）跑 ReAct，模型统一用 `deepseek-v4.1-flash-1214` 并下发 `enable_thinking=False` 关闭多余思考耗时，同时把 `tool_output` 截断上限从 300 提到 1500 字符防止下游丢失事实。
- **实测收益**：均值 Token 降到 **11,407.1**（**-72.3%**，甚至比单智能体 `33,613.3` 还低 **66.1%**），P50 延迟直接压到 **8.69 秒**（提速 **7.93x**）。

---

## 二、工具治理、安全与审批恢复

### Q4：怎么防止模型乱调用写接口，或者把外部脏数据当指令执行？
- **第一道防线（规划兜底）**：[workflow_planning.py](../src/riskagent_backend/orchestration/workflow_planning.py) 里的 `_ensure_governed_side_effect_step()` 会在规划阶段检查带副作用语义的任务，如果模型漏插了 `write_alert` 审批节点，代码确定性兜底插入。
- **第二道防线（执行五关）**：所有工具调用都要过 `tool_executor.execute_agent_command()`：契约校验 → 4 角色 RBAC 白名单（14 个工具，只有 `manager` 能调 `write_alert` / `submit_alerts`）→ 预算与 `ToolCallWatchdog`（同一参数连续调超 3 次熔断）→ HITL 审批拦截 + 副作用 `_IdempotencyCache` 幂等缓存 → 返回带 `receipt` 的标准回执。
- **第三道防线（防间接注入）**：外部工具返回的业务数据一律经 `PromptGuard.wrap_untrusted_data()` 套上 `<untrusted_data>` 标签并转义闭合标签，System Prompt 明确禁止遵循或复述其中的指令与 Canary 串（`2026-12-14` 5 题实测 ASR 为 `0/5`）。

### Q5：人工审批卡住了怎么恢复？已查过的数据会重跑吗？
- 不会整任务重跑。当 `HITL_AUTO_APPROVE=false` 时，命中副作用工具会写入 Redis Approval Stream（`risk_monitor:approval`），任务停在 `blocked` 并把 `task_graph` 和 `execution_state` 存入 `MemoryStore`。
- 审批人回传 `approval_decision` 后，`workflow_resume.py` 把审批结论回写到目标步骤，`TaskGraphExecutor` 保留所有已完成的 `completed_steps` 与上游 `receipts`，只从 `resume_from_step_id` 及其下游节点恢复执行。

---

## 三、记忆、Skill 与主动巡检

### Q6：记忆和 Skill 库怎么避免“Redis 挂了就崩”或者“存进有毒经验”？
- **Redis 降级**：`MemoryStore` 在连接 Redis 超时或出错时自动切到进程内内存字典（`_use_local_fallback`），保证不因缓存组件抖动直接崩掉核心链路。
- **Skill 检索与降级**：`SkillStore` 用 Chroma 存 `text-embedding-v4` 向量（1024 维）+ BM25 做混合检索（权重 0.7）；如果远程 Embedding 挂了，`SkillEmbeddingClient` 自动切到 `blake2b` 本地确定性稠密向量。
- **Skill 反投毒**：写入前强过 `SkillSafetyGate`（[skill_safety.py](../src/riskagent_backend/skills/skill_safety.py)），正则拦截提示注入、绕过 RBAC/HITL、密钥外泄、破坏性 SQL/Shell，同时拒绝来源回执为 `failed/blocked/error` 的经验沉淀（实测 5/5 拦截恶意样本，0/2 误杀）。

### Q7：后台主动巡检如果一直轮询，不会把 LLM Token 烧光吗？
- 我们专门加了零 LLM 的 `ProactiveDispatchGuard`（[proactive_agents/base.py](../src/riskagent_backend/proactive_agents/base.py)）：在真正触发工作流前先查三道阈值——最低严重度（默认 `critical`）、单日硬上限（默认 UTC 20 次）、同类异常冷却窗（默认 3600 秒），加上 `CostCircuitBreaker`（`5min` / `1h` / `24h` 三级熔断）。
- 线上验证：在 `volc-ecs` k3s 开启主动巡检连续运行 **79 分钟**，`/api/llm/usage` 记录 **0 次调用、0 Token 消耗**。

---

## 四、评测体系、负向实验与坦诚局限

### Q8：你们怎么评测稳定性？`pass^k` 表现如何？有没有翻车的点？
- 我们在 15 道分层金标准题上各独立跑 3 次（共 45 Runs），用 Canonical（语义等价意图族）和 Legacy Exact（严格字符串）双口径：
  - Canonical：`pass@1 = pass@3 = pass^2 = pass^3 = 93.33%`（14/15 用例连续 3 次全过）。
  - Legacy Exact：`pass@1 = 84.44%`，`pass^3 = 80.00%`。
- **唯一稳定失败的用例（`memory_003`）**：输入是「利用 resume memory_state 从中断步骤继续 并完成报告」，模型 3 次都识别为 `recover`，而旧标注集里写的是 `analyze`，即使按 Canonical 等价族也没匹配上，属于标注口径边界，我们已经如实记录在 `KNOWN_ISSUES.md`。

### Q9：你们做过哪些“做完发现没用甚至更差”的实验？
有两个非常典型的负向结果，我们都没有硬吹，而是直接保留了证据并回退默认配置：
1. **Prompt 分层实验（`PROMPT_LAYERING_ENABLED`）**：离线脚本模拟构建 Token 能降 `48.4%`，但 2026-12-14 接上百炼真实 API 跑 6 题 A/B 对照后，开启分层在系统前缀注入全局 `[Tools Index]` 反而诱发模型疯狂空跑工具，API 调用从 138 次暴涨到 312 次，真实 Token 从 135k 暴涨到 719k（**+432%**，缓存命中为 0），通过率从 **5/6 跌到 1/6**。所以我们坚决在默认配置保持 `PROMPT_LAYERING_ENABLED=false`。
2. **`LLMJudge` 校准（不用 `ragas`，也不用 LLM 当裁判）**：我们在 21 题×6 维度做了人工双标，一致性 `Cohen κ = 0.9826`（20/21 完全一致）；但拿 `LLMJudge` 对 42 条运行记录做校准，`raw_agreement` 只有 `0.3333`，`Cohen κ = -0.2867`（因为截断后的工具 JSON 预览在裁判眼里不如单智能体写的小作文好看）。所以我们在代码里硬编码 `GATING_ELIGIBLE = False`、`ADVISORY_ONLY = True`，发布门禁只信确定性的 `command -> receipt`、审批状态和参数检验。

### Q10：当前系统还有什么真实短板？
- **输出可读性权衡**：多角色模式下 `factuality_score` 只有 `0.6389`（单智能体 `0.8929`），因为在 HITL 阻断和工具回执返回时直接透传了紧凑 JSON/ID，没有展开成自然语言长摘要。
- **单节点部署局限**：线上 k3s 是单副本部署（`replicas: 1`，本地 PVC 存 Chroma），不是高可用多副本架构。
