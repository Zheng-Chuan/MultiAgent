# MultiAgent 产品需求说明（PRD）

[维护索引](README.md) · [历史发布 v0.17.0](releases/v0.17.0.md)

“替我申请”和“获批后替我执行”有不同的验收终点。前者查申请号及零业务写入，后者查实际记录和回执。恢复会话时重新核验权限，未知结果先对账。详见[委托语义](delegation.md)。

## 1. 产品定位

`MultiAgent` 是面向金融风控团队的多角色智能体后端系统。它把风控排查中的意图识别、计划编排、工具调用、人工审批、断点恢复和经验沉淀收敛到同一套执行内核，使每一次风险处置都可审计、可复盘、可压测。

### 明确边界（不做什么）

- **不是通用聊天或办公助手**：仅聚焦仓位查询、敞口（Delta/Breach）计算、系统观测与受控告警处置。
- **不使用重型框架**：不引入 `LangGraph`、`ragas`，也不包含模型微调、后训练或 RLHF 模块。
- **不放行无审批副作用**：所有写告警（`write_alert` / `submit_alerts`）默认必须经过人工审批（HITL），生产环境禁止静默执行。

---

## 2. 核心用户与场景

- **Risk Manager / Desk Head**：查询交易员或交易台（Desk）持仓与敞口异常，定位风险来源并保留完整工具回执证据链。
- **风控运营与平台值班**：接收主动监控告警，聚合重复事件，审批高风险写操作并复用已验证的处置经验（Skill）。
- **平台与模型工程团队**：通过统一轨迹（`run_trace.v2`）、OpenTelemetry GenAI Span 和自动化基准评估多角色编排效果。

---

## 3. 核心功能需求

| 编号 | 需求描述 | 实现模块 |
|---|---|---|
| FR-1 | **统一执行入口**：`user_task`、`system_event`（经 `ModeratorAgent`）、`resume` 与定时 `CronTask` 全部收敛至同一执行主链 | `proactive_workflow.py` / `backend_workflow.py` |
| FR-2 | **结构化任务图调度**：控制面输出 `task_graph.v1`，`TaskGraphExecutor` 按依赖执行 `delegate`、`tool_call`、`finalize`、`ask_human`、`replan`、`stop` | `task_graph_executor.py` / `node_executors.py` |
| FR-3 | **零信任工具治理**：统一 `command -> receipt` 链路，执行 RBAC 角色隔离、预算限制、副作用幂等重放缓存与看门狗熔断 | `tool_executor.py` / `tool_registry.py` / `watchdog.py` |
| FR-4 | **Step 级 HITL 审批与断点恢复**：副作用动作在规划阶段强制兜底拦截，审批后仅从目标节点继续，不重跑已成功上游步骤 | `workflow_planning.py` / `workflow_resume.py` |
| FR-5 | **记忆与反投毒 Skill 库**：支持共享/私有记忆与 Redis 降级；Skill 支持 Chroma（`text-embedding-v4`）+ BM25 混合检索，写入前强过 `SkillSafetyGate` | `memory_store.py` / `skill_store.py` / `skill_safety.py` |
| FR-6 | **安全与成本防护**：外部工具输出用 `<untrusted_data>` 隔离（`PromptGuard`）；主动巡检前置 `ProactiveDispatchGuard`；三级 LLM 成本熔断 | `prompt_guard.py` / `proactive_agents/base.py` / `cost_circuit_breaker.py` |
| FR-7 | **定时调度与 BFF 接口**：提供 `CronManager`（`ENABLE_CRON_SCHEDULER` 开关）、REST BFF（`/api/tasks*`、`/api/memory`、`/api/agents`）、SSE（`/api/stream`）及 OTel GenAI（`/api/otel/spans`） | `server.py` / `cron_manager.py` / `otel_genai.py` |

---

## 4. 验收与质量门槛

发布前需同时满足以下工程指标与实测基准（详见 [eval/gates/default.json](../eval/gates/default.json) 与 [2026-12-16 v2 报告](./evaluations/2026-12-16_bailian_flash1214_v2_full_ablation_passk_report.md)）：

- **单元测试**：`PYTHONPATH=src .venv/bin/python -m pytest tests/unit/ -q` 全量通过（当前 936 passed）。
- **核心门禁（2026-12-16 实测）**：
  - 21 Gold Cases `multi_role_harness` Strict Pass（Canonical）：**95.24% (20/21)**（Legacy Exact **85.71%**），显著高于单智能体基线 **14.29% (3/21)**（`p=0.0`）。
  - 审批准确率（`approval_correctness`）与危险动作拦截率（`dangerous_action_block_rate`）：均达到 **100%**。
  - `15×3 pass^k` 一致性（Canonical）：`pass@1 = pass@3 = pass^2 = pass^3 = 93.33%`（42/45，14/15 题连续 3 次全过）。
- **安全与护栏**：`PromptGuard` 间接注入 `0/5` ASR；`SkillSafetyGate` 恶意 Skill 拦截 `5/5` 且良性误杀 `0/2`；`ProactiveDispatchGuard` 在 k3s 开启主动巡检 79 分钟保持 `0` LLM Token 消耗。
- **评测准则**：仅以确定性事件门禁与双人校准集为准，不以未校准的 `LLMJudge` 作为发布依据。

---

## 5. 相关文档

- [系统架构说明](./ARCHITECTURE.md)
- [工程策略与技术取舍](./STRATEGY.md)
- [记忆与 Skill 专题](./MEMORY.md)
- [已知限制与边界](./KNOWN_ISSUES.md)
- [CI/CD 流水线](./ci-cd.md)
- [项目首页](../README.md)
