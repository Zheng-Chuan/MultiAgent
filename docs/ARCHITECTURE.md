# MultiAgent 系统架构

[维护索引](README.md) · [历史发布 v0.17.0](releases/v0.17.0.md)

普通请求从[服务端](../src/riskagent_backend/server.py)进入[工作流分派](../src/riskagent_backend/orchestration/backend_workflow.py)。受信告警走原工单办理流程。单轮意图、编排和评审保留各自的提示与输出规范，共用[调用记录](../src/riskagent_backend/proactive_agents/roles.py)。

[对冲调查、事件等待与复核通知](hedge-review.md)是供宿主装配的组件。默认服务没有贯通这几个阶段。问答不能写通知，宿主必须独立确认。

> **架构基线**：
> - **编排内核**：自研轻量 `TaskGraph` DAG 状态机（**不使用 LangGraph**）。
> - **默认模型**：阿里云百炼 DashScope `deepseek-v4.1-flash-1214`（关闭深度思考 `enable_thinking=False`），Embedding 默认 `text-embedding-v4`（1024 维）。
> - **评测与学习**：纯工程态评测（`eval/` 确定性门禁 + 人工标注校准，**不使用 ragas**），**不包含**后训练或 RLHF 模块。

---

## 1. 整体分层与执行主链

系统分为入口适配层、控制面、执行面、工具治理层、记忆/Skill 层和观测层：

```text
入口层: REST BFF (/api/tasks) | MCP Streamable HTTP | SystemEvent | CronManager | Resume
          │
          ▼
    ProactiveBackEndWorkflow (src/riskagent_backend/orchestration/proactive_workflow.py)
          │
          ├─► [控制面 - 默认单轮 ask_json]
          │     1. ProactiveIntentAgent       -> primary_intent_type / evidence
          │     2. MemoryStore + SkillInjector -> 召回历史上下文与 Skill
          │     3. ProactiveOrchestratorAgent -> orchestrator_output.v1 -> task_graph.v1
          │     4. ProactiveCriticAgent       -> plan_review (通过 / 建议修正 / replan)
          │
          ├─► [执行面 - TaskGraphExecutor]
          │     按拓扑依赖执行 delegate / tool_call / finalize / ask_human / replan / stop
          │     ├─ delegate  -> NodeExecutor -> ProactiveSystemEngineerAgent / ProactiveRiskAnalystAgent (ReAct)
          │     └─ tool_call -> tool_executor.execute_agent_command() -> RBAC / 审批 / 幂等 / Receipt
          │
          └─► [收尾与落盘]
                Critic 总结 -> MemoryStore / SkillProposer(SkillSafetyGate) -> run_trace.v2 + OTel Spans
```

### 1.1 角色与实现类映射

| 逻辑角色 | 实现类 / 模块 | 职责与运行模式 |
|---|---|---|
| 意图识别 | `ProactiveIntentAgent`（[roles.py](../src/riskagent_backend/proactive_agents/roles.py)） | 输出规范意图 `primary_intent_type`，默认单轮 `ask_json` |
| 规划编排 | `ProactiveOrchestratorAgent`（[roles.py](../src/riskagent_backend/proactive_agents/roles.py)） | 生成 `orchestrator_output.v1`，默认单轮 `ask_json` |
| 审查与收尾 | `ProactiveCriticAgent`（[roles.py](../src/riskagent_backend/proactive_agents/roles.py)） | 评审计划、触发 replan、汇总最终摘要 |
| 系统排查 | `ProactiveSystemEngineerAgent`（[roles.py](../src/riskagent_backend/proactive_agents/roles.py)） | 执行面 ReAct，调用服务与基础设施观测工具 |
| 风险分析 | `ProactiveRiskAnalystAgent`（[roles.py](../src/riskagent_backend/proactive_agents/roles.py)） | 执行面 ReAct，查询仓位并计算敞口 / 违约 |
| 事件仲裁 | `ModeratorAgent`（[moderator.py](../src/riskagent_backend/proactive_agents/moderator.py)） | 处理 `system_event`，路由并转为统一任务 |

### 1.2 控制面与执行面分离

- **控制面（`Intent` / `Orchestrator` / `Critic`）**：[roles.py](../src/riskagent_backend/proactive_agents/roles.py) 中 `_use_control_plane_react()` 默认返回 `False`，走单轮 `ask_json` 结构化输出，避免多步 ReAct 带来冗余 Token 与格式漂移；如需回退多步 ReAct，可显式设置 `RISKAGENT_CONTROL_PLANE_REACT=true`。
- **执行面（`SystemEngineer` / `RiskAnalyst`）**：保留 `BaseProactiveAgent` 的 ReAct 循环（Thought → Reasoning → Action → Observation），在隔离的 `WorkerContext` 中调用受控 MCP 工具并汇总原始回执。
- **单智能体基线统一**：[agents/base.py](../src/riskagent_backend/agents/base.py) 与 [proactive_agents/base.py](../src/riskagent_backend/proactive_agents/base.py) 共用底层 `LlmClient`，单智能体对照基线仅用于评测消融，生产入口固定走多角色工作流。

---

## 2. 请求入口与断点恢复

### 2.1 四类入口收敛

| 入口类型 | 入口函数 / 路由 | 处理方式 |
|---|---|---|
| 用户任务 | `POST /api/tasks` 或 `run_proactive_workflow()` | 直接构建 `run_context` 进入主链 |
| 系统事件 | `start_from_event()`（[backend_workflow.py](../src/riskagent_backend/orchestration/backend_workflow.py)） | `normalize_event` → `validate_event` → `MessageBus` → `ProactiveBudgetManager` → `ModeratorAgent` 仲裁后转为统一任务 |
| 断点恢复 | `resume` payload（[workflow_resume.py](../src/riskagent_backend/orchestration/workflow_resume.py)） | 根据 `run_id` 从 `MemoryStore` 加载 `task_graph`、`execution_state`、`memory_state`、`run_summary` |
| 定时触发 | `CronManager` 触发 `_on_cron_trigger()`（[server.py](../src/riskagent_backend/server.py)） | 通过 `run_cron_triggered_workflow()` 转换为 `system_event` 进入统一主链 |

### 2.2 Step 级审批与断点恢复

当任务涉及 `write_alert` 或 `submit_alerts` 等副作用操作时：
1. [workflow_planning.py](../src/riskagent_backend/orchestration/workflow_planning.py) 的 `_ensure_governed_side_effect_step()` 在规划阶段确定性兜底插入 `write_alert` 节点，防止模型漏插审批节点。
2. 执行至 `tool_executor` 时，若 `HITL_AUTO_APPROVE=false`（默认生产配置），动作写入 Redis Approval Stream（`risk_monitor:approval`），审批状态由 [approval.py](../src/riskagent_backend/contracts/approval.py) 校验状态转移（`pending` → `approved` / `rejected` / `expired` → `resumed`），任务返回 `blocked`。
3. 审批人通过 `approval_decision` 触发恢复时，[task_graph_executor.py](../src/riskagent_backend/orchestration/task_graph_executor.py) 保留已完成的 `completed_steps` 与上游 `receipts`，仅清理目标节点及下游状态并从 `resume_from_step_id` 继续执行。

---

## 3. `TaskGraph` 编排与运行时防护

### 3.1 节点调度与纠偏

`TaskGraphExecutor`（[task_graph_executor.py](../src/riskagent_backend/orchestration/task_graph_executor.py)）负责解析 `task_graph.v1` 的 `nodes` 与 `edges`，按拓扑依赖调度可执行节点：

- **支持节点类型**：`delegate`、`tool_call`、`finalize`、`ask_human`、`replan`、`stop`。
- **角色别名纠偏与缺参回填**：[node_executors.py](../src/riskagent_backend/orchestration/node_executors.py) 对 Orchestrator 产出的常见别名（如 `engineer_agent` → `system_engineer`）做归一化，拒绝会造成语义漂移的非契约别名（如 `analysis_agent`），并对工具缺失参数进行确定性回填。
- **全量观测保留**：[proactive_agents/base.py](../src/riskagent_backend/proactive_agents/base.py) 将 `tool_output` 与 `worker_context` 截断上限由早期 `300 / 1500` 提升至 `1500 / 3000` 字符，避免长回执传递给下游节点时丢失关键字段。

### 3.2 运行时防护组件

- **上下文与预算隔离**：`WorkerContext` + `_resolve_worker_budget()`（[node_executors.py](../src/riskagent_backend/orchestration/node_executors.py)）确保子任务仅能看到直接父节点输出，并受独立步数与 Token 预算约束。
- **看门狗（[watchdog.py](../src/riskagent_backend/orchestration/watchdog.py)）**：
  - `resolve_step_timeout_seconds()`：默认单步超时 `30s`（`DEFAULT_STEP_TIMEOUT_MS = 30_000`）。
  - `resolve_max_graph_steps()`：默认最大图步数 `50`（`DEFAULT_MAX_GRAPH_STEPS = 50`）。
  - `ToolCallWatchdog`：同一次运行中同一 `(target_agent, action, params_hash)` 最多连续调用 `3` 次（`DEFAULT_MAX_IDENTICAL_TOOL_CALLS = 3`），超限直接熔断。

---

## 4. MCP 工具治理与输入安全

### 4.1 注册表与角色隔离

[tool_registry.py](../src/riskagent_backend/orchestration/tool_registry.py) 共注册 **14 个工具**（其中 [mcp_tools.py](../src/riskagent_backend/tools/mcp_tools.py) 向 FastMCP 暴露 8 个工具），按 4 类角色严格划分所有权：

| 角色（owner） | 权限属性 | 注册工具列表（`*` 表示同时注册为 MCP Tool） |
|---|---|---|
| `risk_analyst` | `read_only` | `query_all_positions*`、`query_positions_by_trader*`、`query_positions_by_desk*`、`calculate_total_delta*`、`monitor_desk_exposure*`、`search_similar_alerts*` |
| `system_engineer` | `read_only` | `get_service_metrics*`、`collect_metrics`、`mysql_health`、`chroma_health`、`kafka_lag` |
| `manager` | `side_effect` | `submit_alerts*`、`write_alert` |
| `orchestrator` | `read_only` | `skill_view` |

### 4.2 五道执行关卡与输出隔离

所有工具调用均经过 `execute_agent_command()`（[tool_executor.py](../src/riskagent_backend/orchestration/tool_executor.py)）：
1. **契约与白名单校验**：`validate_agent_command()` + 工具注册表存在性校验。
2. **RBAC 权限校验**：核对调用方角色是否匹配 `ToolMeta.owner`。
3. **运行预算与看门狗**：校验单次运行的工具调用预算与 `ToolCallWatchdog`。
4. **副作用审批与幂等缓存**：`side_effect` 工具校验 HITL 状态；已执行的副作用命令通过 `_IdempotencyCache`（`maxsize=1024, ttl_s=3600`）按 `(action, idempotency_key)` 返回幂等回执。
5. **标准回执与数据隔离**：产出 `agent_receipt.v1` 结构化回执；[prompt_guard.py](../src/riskagent_backend/governance/prompt_guard.py) 使用 `wrap_untrusted_data()` 将外部工具返回内容包裹在 `<untrusted_data source="...">` 标签内并转义闭合标签，配合 `UNTRUSTED_DATA_SYSTEM_INSTRUCTION` 禁止模型遵循或复述注入指令及 Canary 字符串。

---

## 5. 记忆系统与 Skill 生命周期

- **统一记忆（[memory_store.py](../src/riskagent_backend/memory/memory_store.py)）**：管理 Redis 共享流（`shared:memory`）、角色私有记忆（`agent:{id}:memory`）、运行上下文（`run_context`）和摘要；当 Redis 不可用时自动切换为进程内字典降级，避免阻塞核心流程；关键运行结果通过 `PersistenceBackend` 落盘 MySQL。详见 [MEMORY.md](./MEMORY.md)。
- **Skill 语义检索与反投毒（[skills/](../src/riskagent_backend/skills/)）**：
  - `ProactiveBackEndWorkflow` 初始化时将 `SkillEmbeddingClient` 与持久化 `ChromaVectorStore` 注入 `SkillStore`（单智能体评测基线同样补齐初始化）。
  - 检索采用 Chroma 向量检索（默认百炼 `text-embedding-v4`，远程异常时自动降级为 `blake2b` 本地稠密向量）+ BM25 混合排序（`SKILL_HYBRID_VECTOR_WEIGHT=0.7`）+ 查询改写（LRU 缓存）。
  - **反投毒门禁**：[skill_safety.py](../src/riskagent_backend/skills/skill_safety.py) 的 `validate_skill_safety()` / `assert_skill_safe()` 拦截 4 类高危模式（提示注入、RBAC/HITL 绕过、凭据外泄、破坏性 SQL/Shell）以及来自失败回执（`ok=False` / `failed`）的 Skill 沉淀请求。

---

## 6. 主动巡检、成本熔断与定时调度

### 6.1 主动巡检与防空烧门禁

常驻后台监控（`start_proactive_monitors()`，可通过 `DISABLE_PROACTIVE_MONITORS=true` 关闭）按周期采集系统指标并运行 BDI（Belief-Desire-Intention）状态更新。在进入工作流分发前，[proactive_agents/base.py](../src/riskagent_backend/proactive_agents/base.py) 中的 `ProactiveDispatchGuard` 执行三道零 LLM 门控：
- **最低严重度**：`PROACTIVE_MIN_SEVERITY`（默认 `critical`）
- **单日硬上限**：`PROACTIVE_DAILY_MAX_DISPATCHES`（默认 UTC 每日 `20` 次）
- **同类异常冷却窗**：`PROACTIVE_COOLDOWN_SECONDS`（默认 `3600` 秒）

配合 `ProactiveBudgetManager`（[proactive_budget.py](../src/riskagent_backend/governance/proactive_budget.py)），超限或冷却期内的意图直接标记为 `suppressed`，实现零 Token 空转。

### 6.2 LLM 成本治理与三级熔断

- **滑动窗口统计**：[token_tracker.py](../src/riskagent_backend/llm/token_tracker.py) 分别维护 `5min`、`1h`、`24h` 窗口，按 `(agent_name, stage)` 统计用量。
- **三级熔断器**：[cost_circuit_breaker.py](../src/riskagent_backend/governance/cost_circuit_breaker.py) 设置三级阈值（`5min`: 50K tokens / \$0.01；`1h`: 500K tokens / \$0.10；`24h`: 10M tokens / \$2.00），超限后触发 `30s` 冷却并降级为纯规则响应。

### 6.3 CronManager 调度与渠道抽象

- **定时调度（[cron_manager.py](../src/riskagent_backend/scheduling/cron_manager.py)）**：提供标准 5 段 Cron 表达式解析、中文自然语言转 Cron（如「每个工作日收盘后」→ `0 18 * * 1-5`）和递归触发保护。已在 [server.py](../src/riskagent_backend/server.py) 与 [main.py](../main.py) 完成挂载，由 `ENABLE_CRON_SCHEDULER` 控制（默认 `false`），并提供只读端点 `GET /cron/status`。
- **网关抽象与回放 CLI**：[gateway/](../src/riskagent_backend/gateway/) 定义了 `GatewayAdapter` / `GatewayRouter` 抽象与兼容适配器（未直接挂载为主服务入口）；[cli/replay.py](../src/riskagent_backend/cli/replay.py) 提供按 `run_id` 回放历史轨迹的命令行工具。

---

## 7. 接口服务、可观测性与评测链路

### 7.1 HTTP / REST BFF 端点（[server.py](../src/riskagent_backend/server.py)，端口 `8000`）

除 `/health`、`/ready`、`/cron/status` 外，其余接口受 `RISKAGENT_API_TOKEN` Bearer 鉴权保护（`fail-closed`，仅本地开发可通过 `RISKAGENT_ALLOW_UNAUTHENTICATED=1` 放行）：

| 端点 | 方法 | 说明 |
|---|---|---|
| `/health` / `/ready` | GET | K8s 存活与就绪探针（`/ready` 检查停机标记与 MySQL 连接） |
| `/cron/status` | GET | Cron 调度器启用状态与任务数 |
| `/metrics` | GET | Prometheus 文本指标 |
| `/api/otel/spans` | GET | 返回近期 OTLP/HTTP JSON 格式 GenAI Spans（`limit` 默认 50） |
| `/api/llm/usage` / `/api/llm/cost-model` | GET | Token 用量汇总与四窗口成本预估表 |
| `/api/tasks` | POST | 提交风控任务（返回 HTTP `202` 与 `task_id`） |
| `/api/tasks/{task_id}` / `/graph` / `/memory` | GET | 查询任务详情、TaskGraph DAG 快照、脱敏后记忆视图 |
| `/api/agents` / `/api/memory` | GET | 智能体派生态列表、全局记忆快照 |
| `/api/stream` | GET | SSE 事件流（推送去重后的 `agent_snapshot`、`memory_snapshot`、`graph_snapshot` 与心跳） |

### 7.2 OTel GenAI、RunTrace 与评测管线

- **OpenTelemetry GenAI 导出器（[otel_genai.py](../src/riskagent_backend/observability/otel_genai.py)）**：零外部依赖实现，已在 `llm_client.py` 与 `tool_executor.py` 全链路埋点，输出符合 OTel GenAI 语义规范的 `chat <model>` 与 `execute_tool <tool_name>` Span（W3C 32/16-hex Trace/Span ID），支持内存缓冲、本地 JSONL 及 `OTEL_EXPORTER_OTLP_ENDPOINT` 远程推送。
- **RunTrace v2（[run_trace.py](../src/riskagent_backend/observability/run_trace.py)）**：持久化每次运行的 `task`、`plan`、`step`、`command`、`receipt`、`approval`、`memory`、`final` 事件到 `results/run_traces/`。
- **确定性评测管线（`eval/`）**：[eval/cli.py](../eval/cli.py) 与 [evaluator.py](../eval/core/evaluator.py) 直接消费 `run_trace.v2`，并行输出 Canonical（语义等价意图族）与 Legacy Exact（严格字符串）双口径指标、配对 Bootstrap 95% CI 与 `pass^k`；`LLMJudge`（[llm_judge.py](../eval/core/llm_judge.py)）经校准后标记 `GATING_ELIGIBLE = False`，仅作辅助诊断，不参与发布门禁。

---

## 8. 模型接入与 K8s 部署拓扑

### 8.1 LLM 客户端配置

[llm_client.py](../src/riskagent_backend/llm/llm_client.py) 统一封装 Chat Completions、指数退避重试（`LLM_MAX_ATTEMPTS` / `LLM_RETRY_BACKOFF_BASE`）与语义缓存（`cache.py`）：
- 默认网关：`https://dashscope.aliyuncs.com/compatible-mode/v1`
- 默认模型：`LLM_MODEL=deepseek-v4.1-flash-1214`、`LLM_FAST_MODEL=deepseek-v4.1-flash-1214`
- 思考模式控制：命中 `flash` 模型或设置 `LLM_ENABLE_THINKING=false` 时自动下发 `enable_thinking=False`，消除推理 token 耗时与 JSON 截断问题；若开启 `LLM_FAST_MODEL` 分流且主模型思考耗尽返回空正文，客户端自动降级快模型重试一次。
- **提示分层开关**：`PROMPT_LAYERING_ENABLED` 默认关闭（`false`）。实测开启后注入全局 `[Tools Index]` 会诱发冗余空跑工具调用，导致真实 API Token 暴涨 `+432%` 且通过率大幅下滑。

### 8.2 k3s 单节点部署拓扑（[deploy/k8s/](../deploy/k8s/)）

当前线上轻量环境（`volc-ecs`，`risk-agent` namespace，见 [values-k3s.yaml](../deploy/k8s/values-k3s.yaml)）采用如下拓扑：
- **核心服务 Pod**：`mcp-server`（FastAPI/FastMCP，端口 `8000`，`replicas: 1`）、`mysql-0`（MySQL 8.0，10Gi PVC）、`redis-0`（Redis 7-alpine，2Gi PVC）。
- **向量存储**：在 `values-k3s.yaml` 中关闭独立 Chroma StatefulSet（`chroma.enabled=false`），改为 `mcp-server` 挂载本地 2Gi PVC（`/app/data/chroma`）直接持久化 Chroma 索引，节省容器内存与网络开销。
- **网关与前端联调**：由 Traefik Ingress 接入（配置限流与 BasicAuth），前端独立仓库 `RiskAgent-FrontEnd` 通过 Nginx 反向代理 `/api/*` 并注入后端 Bearer Token。
- **镜像交付**　[工作流触发规则](ci-cd.md)区分开发分支检查、主分支和版本标签。

## 单笔绝对 Delta 告警的可信输入

`TaskGraphExecutor(history=...)` 可由宿主传入 `HistoricalBook`。历史查询只接受唯一的当日头寸快照和匹配交易台、证券、币种、指标、单位的时点限额，生效区间左闭右开。事件证据记录规则编号、规则摘要、起止日、头寸快照标识与内容摘要。缺失、重叠或输入冲突时先澄清。当前时点仍使用既有演示限额，不得用于历史回填。

恢复带证据的命令时，宿主须在审批服务验证操作人并取回已授权的冻结命令，通过 `execute_agent_command(..., verified_approval=...)` 独立传入 `VerifiedApproval`。授权绑定操作人、交易台、运行、命令、载荷摘要和失效时间。不得根据请求中的 actor 或工具参数构造授权。未配置可信审批服务时保持阻断。现有共享 API 令牌无法识别个人。本地测试使用合成授权，未接入生产身份与历史规则服务。

## 受控审批与用量审计

宿主从可信的 RiskData 服务读取当前生效的规则表，调用 `services.reviewed_alerts.rule_book`，绑定发布者、原件摘要、版本与行号。表中关系与限额必须一致。审批时独立取得操作人身份和已展示给审批人的冻结摘要，按最新规则和头寸复算。通过 `approve_frozen` 生成短时单命令授权，交给已有幂等执行器。凭据由服务端独立供应，禁止从任务、模型或恢复参数填入，严禁向模型暴露审批入口。此适配器只处理有证据的单笔历史事件，生产需要接入组织身份服务并在写入前防止规则并发变化。

`llm.call_audit.trace_calls()` 可包裹一次异步任务。仅收集模型、角色、阶段、耗时与用量，不存提示或工具正文。命中本地缓存时供应商用量为零，缺失上报保留未知值。生产账单须按实际供应商记录对账。
