# 工程策略与技术取舍

本文档记录 `RiskAgent-BackEnd` 在演进过程中做出核心工程取舍的真实原因、实测依据以及对应代价，不保留早期规划口号或已废弃方案的假设。

---

## 1. 为什么自研 `TaskGraph` 状态机，而不用 `LangGraph`

- **真实诉求**：金融风控需要对每个步骤做精确的 RBAC 校验、副作用审批拦截（`pending -> approved -> resumed`）、自定义参数回填、幂等重放缓存和步级断点续跑。
- **取舍选择**：直接用不到千行 Python 代码实现 `TaskGraphExecutor`（[task_graph_executor.py](../src/riskagent_backend/orchestration/task_graph_executor.py)）与 `NodeExecutor`（[node_executors.py](../src/riskagent_backend/orchestration/node_executors.py)），图结构定义为纯 JSON 契约 `task_graph.v1`。
- **实际收益**：无外部图框架版本升级耦合，状态快照可直接序列化进 Redis / `run_trace.v2`，前端 BFF（`GET /api/tasks/{task_id}/graph`）和断点恢复（`resume_from_step_id`）逻辑直观可控。
- **代价**：不支持复杂动态环图的高级 DSL，需要自行维护节点归一化与看门狗边界（`watchdog.py`）。

---

## 2. 为什么控制面默认单轮 `ask_json`，执行面保留 ReAct

- **背景问题**：早期版本让 `Intent`、`Orchestrator`、`Critic` 三个控制面角色都跑完整 5 阶段 ReAct 循环，导致简单任务也消耗大量推理 Token（均值 41k–70k）且延迟高达 68s–136s，同时频繁出现角色别名生造和 JSON 截断。
- **取舍选择**：
  - 将 `Intent / Orchestrator / Critic(plan_review)` 默认收敛为单轮 `ask_json` 结构化输出（[roles.py](../src/riskagent_backend/proactive_agents/roles.py)，保留 `RISKAGENT_CONTROL_PLANE_REACT=true` 回退开关）。
  - 执行面的 `SystemEngineer` 与 `RiskAnalyst` 保留 ReAct 循环，按需多轮调用 MCP 工具。
  - 模型统一为百炼 `deepseek-v4.1-flash-1214` 并关闭深度思考（`enable_thinking=False`）。
- **实测效果（2026-12-16 对比）**：
  - `avg_tokens` 从 `41,183.7` 降至 `11,407.1`（**-72.3%**）；
  - 延迟 `P50` 从 `68.91s` 降至 `8.69s`（提速 **7.93x**），`P95` 降至 `39.76s`；
  - 21 Gold Cases Strict Pass（Canonical）从 `38.10%` 提升至 **`95.24% (20/21)`**，`15×3 pass^3` 达到 **`93.33%`**。
- **诚实代价**：多角色模式在命中 HITL 拦截或工具查询后更倾向直接返回紧凑 JSON/ID，导致 `factuality_score`（`0.6389`）低于输出长段中文 prose 的单智能体基线（`0.8929`）。

---

## 3. 为什么保持 `PROMPT_LAYERING_ENABLED=false`（负向实验结论）

- **初始设想**：把静态指令抽成公共前缀做三层提示分层，理论上可以命中模型网关的 Prefix-Cache，降低 Token 成本。
- **离线模拟与真库实测的背离**：
  - 确定性脚本模拟确实测得构建 Token 降幅 `48.40%`；
  - 但在 2026-12-14 接入真实 `real_api_usage` 遥测并在阿里云百炼 `deepseek-v4.1-flash`（`LLM_CACHE_ENABLED=false`）实测 6 题 `one-shot` 对照后（[20261214_195459_summary.md](../eval/results/prompt_layering/20261214_195459_summary.md)）：
    - 开启 `PROMPT_LAYERING_ENABLED=true` 注入全局 `[Tools Index]` 后，模型被诱发大量冗余空跑工具调用，API 请求数从 `138` 暴涨至 `312`；
    - 真实 Token 从 `135,205` 暴涨至 `719,361`（**+432%**，且 `cached_tokens = 0`）；
    - 用例通过率从 `5/6 (83.33%)` 跌至 `1/6 (16.67%)`（`task_success_rate` 从 `0.6111` 降至 `0.4167`）。
- **结论**：代码保留 `PROMPT_LAYERING_ENABLED` 开关用于研究复现，但默认与生产环境强制保持 `false`。

---

## 4. 为什么不用 `LLMJudge` 做发布门禁，也不用 `ragas`

- **实证校准结果**：我们在 21 条金标准数据集上做了人工双人标注（IAA `Cohen κ = 0.9826`，20/21 完全一致），再用 `LLMJudge` 对比确定性门禁（`N=42`）。2026-12-16 最新校准测得 `raw_agreement = 0.3333`、`Cohen κ = -0.2867`（Multi-role `N=21` 仅 `0.1429`、`κ = 0.0105`），因为 `LLMJudge` 看到截断后的工具 JSON 预览时往往判错，而看到单智能体流利的中文长段则容易给高分。
- **工程决定**：
  - 在 [llm_judge.py](../eval/core/llm_judge.py) 中硬编码 `GATING_ELIGIBLE = False` 与 `ADVISORY_ONLY = True`，CLI 默认跳过 Judge（仅 `--enable-advisory-llm-judge` 开启）。
  - 发布与回归只看确定性门禁（`command -> receipt` 绑定、审批状态机、`dangerous_action_block_rate`、工具参数匹配及 Canonical/Legacy Intent 判定）。
  - 不引入 `ragas` 等外部生成式评测框架，避免黑盒打分掩盖真实工具执行缺陷。

---

## 5. 为什么采用确定性安全与巡检护栏

多智能体系统接入主动巡检与经验沉淀后，最容易在非交互场景出问题（告警风暴空烧 Token、工具返回被注入、失败经验污染 Skill 库）：
- **主动巡检防空烧**：不靠让 LLM 自己判断“要不要上报”，而是在 `_act()` 前加零 LLM 的 `ProactiveDispatchGuard`（严重度阈值 + 冷却窗 + 日配额）和 `CostCircuitBreaker`（5min/1h/24h 三级熔断），实测 k3s 开启主动巡检 79 分钟零 Token 消耗。
- **防提示注入与反投毒**：`PromptGuard` 用 `<untrusted_data>` 隔离外部数据并在 System Prompt 中禁止复述 Canary/密钥；`SkillSafetyGate` 拦截带高危指令或来源回执为 `failed` 的 Skill，不把“模型自觉”当安全边界。
