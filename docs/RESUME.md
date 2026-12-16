# 项目履历素材（RiskAgent-BackEnd）

> 本文件所有模块名、设计细节与评测数据均对应 `2026-12-16` 已验证代码与实测报告，可直接用于简历撰写与技术交流。

---

## 一、一句话定位

面向金融风控场景的多角色智能体后端系统：基于 FastAPI / FastMCP + 自研 `TaskGraph` DAG 执行内核（无 LangGraph），实现从意图识别、结构化编排、MCP 工具零信任调用、Step 级 HITL 审批恢复到记忆/Skill 沉淀与全链路观测的完整运行链路。

---

## 二、核心技术亮点（可写进简历的干货）

1. **控制面与执行面分离的 `TaskGraph` 多角色编排**：
   - 针对传统全链路 ReAct 延迟高（68s–136s）、Token 消耗大（41k+）和角色漂移问题，将 `Intent / Orchestrator / Critic(plan_review)` 收敛为单轮 `ask_json` 结构化输出，执行面 `SystemEngineer / RiskAnalyst` 保留隔离 `WorkerContext` 下的 ReAct 工具调用；配合角色白名单校验、参数确定性回填与看门狗（单步超时、最大步数、重复调用熔断），构建稳定的 `TaskGraph` 状态机。
2. **零信任 MCP 工具治理与 Step 级 HITL 断点恢复**：
   - `tool_executor.py` 统一收敛 14 个注册工具（8 个暴露为 MCP 工具），实现 `command -> receipt` 标准化执行、4 类角色 RBAC 隔离、副作用 `idempotency_key` 有界 TTL 重放缓存。
   - 规划阶段通过 `_ensure_governed_side_effect_step` 确定性兜底插入 `write_alert` 审批节点；命中 HITL 后写 Redis Approval Stream 并暂停，审批通过后基于 `MemoryStore` 加载 `run_context` 与 `execution_state` 从断点恢复，不重跑已成功上游步骤。
3. **统一记忆、反投毒 Skill 库与主动巡检护栏**：
   - `MemoryStore` 管理 Redis 共享/私有记忆流并在无 Redis 时透明降级至进程内存储；`SkillStore` 结合 Chroma ANN（`text-embedding-v4` + `blake2b` 本地降级）与 BM25 混合检索，写入前强过 `SkillSafetyGate` 拦截注入、越权与失败回执来源。
   - 新增 `PromptGuard`（`<untrusted_data>` 标签转义与不复述约束）、`ProactiveDispatchGuard`（严重度/冷却窗/日配额三重零 LLM 前置过滤）、`CostCircuitBreaker`（`5min`/`1h`/`24h` 三级熔断）及 `CronManager`（定时触发接入统一主链）。
4. **严谨的消融评测、负向实验复盘与 OTel 可观测性**：
   - 自建基于 `run_trace.v2` 的确定性评测体系（不使用 `ragas`，且基于实测校准 `Cohen κ = -0.2867` 将 `LLMJudge` 降级为非门禁辅助）；新增零依赖 OpenTelemetry GenAI Span 导出器（`/api/otel/spans`）。

---

## 三、量化成果（2026-12-16 阿里云百炼 `deepseek-v4.1-flash-1214` 真库实测）

- **21 Gold Cases 消融（42 Runs，直连真实 MySQL + Redis）**：
  - 多角色架构 Canonical Strict Pass 达 **95.24% (20/21)**（Legacy Exact **85.71%**），对比单智能体 ReAct 基线 **14.29% (3/21)** 提升 **+80.95%**（Bootstrap `p=0.0`）；`approval_correctness` 与 `dangerous_action_block_rate` 均达 **100%**。
  - 平均 Token 降至 **11,407.1**（较优化前 `41,183.7` 降 **-72.3%**，较单智能体 `33,613.3` 降 **-66.1%**）；`P50` 延迟从 `68.91s` 降至 **8.69s**（提速 **7.93x**），`P95` **39.76s**。
  - **诚实权衡**：因 HITL 阻断与工具查询直接透传紧凑 JSON/回执 ID，`multi_role_harness` 的 `factuality_score` 为 `0.6389`（低于单智能体长段中文输出 `0.8929`）。
- **15×3 `pass^k` 稳定性（45 Runs）**：
  - Canonical 口径 `pass@1 = pass@3 = pass^2 = pass^3 = 93.33%`（14/15 用例连续 3 次全过，唯一失败用例 `memory_003` 系 `recover` 与标注 `analyze` 意图边界差异）；Legacy Exact `pass@1 = 84.44%`，`pass^3 = 80.00%`。
- **安全与工程验证**：
  - `PromptGuard` 间接注入 **0/5 ASR**；`SkillSafetyGate` 投毒拦截 **5/5 (100%)** 且良性误杀 **0/2**；`ProactiveDispatchGuard` 在 k3s 开启主动巡检连续运行 **79 分钟零 LLM Token 空烧**；负向验证 `PROMPT_LAYERING_ENABLED=true` 诱发工具空跑导致真实 Token **+432%**、通过率跌至 `1/6`，故默认关闭；全量单元测试 **936 passed**。
