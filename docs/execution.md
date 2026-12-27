# 工作流、工具与受信工单

[MultiAgent 首页](../README.md) · [文档索引](README.md)

> **技术栈实况**：
> - **默认模型网关**：阿里云百炼 DashScope（`https://dashscope.aliyuncs.com/compatible-mode/v1`），默认主模型与快模型均为 `deepseek-v4.1-flash-1214`（关闭深度思考 `enable_thinking=False`），Embedding 默认 `text-embedding-v4`（1024 维）。
> - **编排与评测**：自研轻量 `TaskGraph` DAG 状态机（**不使用 LangGraph**）；评测基于确定性事件门禁与人工标注校准（**不使用 ragas**）；**不包含**后训练或 RLHF 模块。

## 核心能力

- **控制面与执行面分离**：`Intent / Orchestrator / Critic(plan_review)` 默认走单轮 `ask_json` 结构化输出（可通过 `RISKAGENT_CONTROL_PLANE_REACT=true` 切回多步 ReAct），执行面 `SystemEngineer / RiskAnalyst` 保留 ReAct 工具调用循环，兼顾延迟与可观测性。
- **确定性 `TaskGraph` 调度与 HITL 恢复**：支持 `delegate`、`tool_call`、`finalize`、`ask_human`、`replan`、`stop` 六类节点；写告警等副作用动作由 `_ensure_governed_side_effect_step` 与 `tool_executor` 强制拦截审批，支持按 `run_id` / `step_id` 断点续跑。
- **零信任工具治理与运行时防护**：`tool_executor.py` 统一校验角色白名单（RBAC，14 个注册工具 / 8 个暴露为 MCP 工具）、预算、副作用幂等重放缓存（`_IdempotencyCache`）；`watchdog.py` 提供步级超时、最大图步数、重复工具调用熔断与 `WorkerContext` 上下文隔离。
- **统一记忆与反投毒 Skill 库**：`MemoryStore` 管理 Redis 共享/私有记忆与进程内内存降级；`SkillStore` 结合 Chroma ANN（`text-embedding-v4` + `blake2b` 本地降级）与 BM25 混合检索，写入前强制经过 `SkillSafetyGate` 反投毒校验。
- **输入安全、主动巡检防护与定时调度**：`PromptGuard` 用 `<untrusted_data>` 隔离外部工具输出；`ProactiveDispatchGuard` 对主动巡检做严重度/冷却窗/日配额三重零 LLM 前置过滤；`CronManager` 已接入 `server.py` 与 `main.py`（默认关闭，`ENABLE_CRON_SCHEDULER=true` 启用）。
- **可观测性与 REST BFF**：提供 FastAPI/FastMCP HTTP 服务（端口 `8000`）、SSE 实时流（`/api/stream`）、Prometheus `/metrics`、Token 成本统计 `/api/llm/*` 以及零依赖 OpenTelemetry GenAI Span 导出（`/api/otel/spans`）。

## 系统流程

```text
[user_task] ──────────────────────────┐
[system_event] ──> ModeratorAgent ────┼─> ProactiveBackEndWorkflow
[resume / cron] ─> Resume / CronTask ─┘
                                              │
        ┌─────────────────────────────────────┘
        ▼
  1. Intent + Memory Retrieval (single-shot ask_json + MemoryStore)
        │
        ▼
  2. Orchestrator + Critic Plan Review (single-shot ask_json + SkillInjector)
        │
        ▼
  3. TaskGraphExecutor (DAG + WorkerContext + Watchdog)
        ├── delegate ──> SystemEngineer / RiskAnalyst (ReAct + MCP tools)
        └── tool_call ─> tool_executor (RBAC / Idempotency / HITL Gate -> Receipt)
        │
        ▼
  4. Finalize & Persist (MemoryStore + SkillProposer/SafetyGate + run_trace.v2 + OTel Spans)
```

### 证据依赖与恢复语义

委派分析步骤用 `depends_on` 明确列出直接输入。任务图把这些声明编译成调度边，保留已有的审批条件，重规划时同步更名。彼此独立的读取可以并发。依赖未满足、上游结果缺失或越出直接父节点时不得拼接全局上下文。被委派步骤只接收其直接上游输出，失败轨迹区分补充读取失败、超时与其他委派失败。

意图模型分别输出动作与 `slots.deliverable`。从检查点续写报告仍以完成分析为目标，修复服务、重试失败操作与续办挂起交易属于业务恢复。交付物只在分析和恢复之间消歧，不能将审批或写入变成只读任务。

### 受信告警的规划与复核

历史限额校验、证据说明、申请审批、批准后的执行和回执由同一服务处理。取证预览通过后，如果规划模型明确选择单项服务，系统将其编译为一条受控操作和一个收尾节点，业务参数留给受信服务按原始快照填充。模型不得指定交易台、凭证或预批状态。用户另有独立操作或前置依赖时走完整计划，单项路由混入额外步骤时拒绝。

工作流审查与业务审批分别执行。审查拒绝后，旧提案只进入审计记录。新图须经过身份复核和独立复审，复审仍未通过时阻断。服务在实际派发前仍持锁复查权限并校验审批回执。续办已有挂起操作与首次申请分别识别，续办不能免除原有审批。

### 从上游工单进入统一任务入口

受信服务使用 `await run_user_task(task=task, event_directory=directory, journal=journal)`。目录使用下述 `ScopedEventDirectory`，日志使用 `AlertJournal` 实例。仅对有独立告警工单的请求注入这两个参数。普通查询继续使用 `run_user_task(task=task)`，已有服务提供 `alert_host` 时不可同时指定目录。禁止把请求 JSON 展开为服务参数。

1. 先核对会话、原始指令和授权版本。工单分配业务日期和固定步骤，读取同主体、同会话、同日的完整事件列表。其他任务的事件不会被借用。当前任务和步骤匹配多条记录时，即使其中只有一条有效也暂停。
2. 事件已就绪时进入原规划流程。宿主在批准前后核对证据、会话及撤权状态。恢复原审批只能绑定等待中的根操作，规划器新增前置依赖时重新规划或阻断，保留原始依赖。
3. 已认证工单缺少可用事件时返回 `blocked`。若提供日志，读取 `result["final_output"]["continuation_id"]`，事件到达后传回相同参数并加 `continuation_id=token`。服务重新认证，按原步骤恢复，禁止通过手填字段或替换任务目标接管。跨线程的目录回调必须使用安全的数据库连接和与撤权操作共用的互斥协议。
4. 仅申请的结果为 `approval_requested`，不会执行写入。执行中断后查原回执或账本进行对账，禁止换任务编号再次发送。审批回调只返回独立的审批决定，模型、用户提供的状态和规划内容均不构成授权。

恢复分类把执行失败后更换方案并继续办理标记为 `replanned_operation`。仅提交事后分析、从检查点完成报告仍按分析处理。

### 规划前获取受信事件

意图分类使用同一套业务动作定义。分类输入限定为用户指令和业务实体，广义任务类型、调试标签与上游预测不参与模型判断。计算数值、解释算法、分析原因分别处理。请求审批和批准后执行可能出现在同一句中，意图记录当前需要的人工交接，最终可执行范围仍取决于原指令和宿主的独立授权。

受信服务可调用 `backend_workflow.run_scoped_alert(task=task, directory=directory)`。由服务端构建请求级 `ScopedEventDirectory`，接入已认证工单、会话、事件目录、审批回调、私有账本和跨进程撤权锁。普通文本入口不会自动获得这些权限。

1. 先按会话与任务读取上游工单，用登记的主体、会话和业务日期查询事件。工单与事件必须预先指向同一任务和步骤。目录必须返回完整候选集合，禁止挑选第一条。
2. 缺失、歧义、过期、来源冲突均停止。只有已核实的超限事件可以向规划器提示所需动作。根写入节点只能绑定已登记的步骤，不新增执行节点。
3. 申请、写入、恢复沿用各自的业务终态。审批后持锁再次核验工单、事件版本、证据与权限。跨请求恢复必须命中原先冻结的命令。新事件不得接管旧请求。

没有可信工单的开发任务继续按原始输入计分。后续收到事件的续办和规划前已经有事件的试验分别记录。接入方负责验证身份、隔离租户、保证目录完整，以及让撤权操作遵循同一锁协议。

### 缺少执行前提时的处理

普通入口把分类得到的动作与原请求交叉核对。对明确的告警办理请求，先检查交易台、指标与业务时间。缺字段时，在规划、委派、技能检索与审批前暂停。如果配置了私有 `RISKAGENT_ALERT_JOURNAL`，会按原会话保存未执行请求，返回可续办编号。分类给出的槽位不提供授权。受信宿主和已有工作流恢复沿用各自的证据校验。只读查询、工作原理解释与风险分析不会因缺少写入字段被拦截。

有输入依赖的受限分析节点直接归纳父节点证据，不再发起计划外读取。独立节点仍可提出一次受控补充读取。缺少必要字段时不向模型推荐交易台和交易员专属工具，技能详情查询需要可用技能编号。已经执行的失败操作保留原判。

### 可信事件续办

当历史告警缺少交易台、指标或业务日期时，宿主在私有日志保存任务、步骤和直接依赖。由受信服务调用 `AlertJournal.resume_from_events`，传入原会话、EventSessions、共享执行账本、独立审批和与撤权方共用的锁。事件缺失或多义时允许继续澄清。事件必须与原步骤、当前授权、历史快照和上游结果摘要一致。旧日志缺少依赖信息时拒绝自动续办。

审批申请只生成申请。写入必须走独立审批、锁内复核及数据库回读。完成一次事件绑定后禁止切换到手工补参分支。审批等待由宿主账本接管，故障后先按任务标识查账，禁止盲目重发。单轮任务成功率与后续业务终态分开记录。
