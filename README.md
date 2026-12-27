# MultiAgent

[使用与维护](docs/README.md) · [第十七轮变更和验证](docs/releases/v0.17.0.md) · [GitHub Release](https://github.com/Zheng-Chuan/MultiAgent/releases/tag/v0.17.0)

[当前开发版的委托识别与业务终态](docs/delegation.md) 记录何时能送审、何时需要澄清，以及怎样核实是否实际写入。

[风险敞口超限的核验、写入和恢复](docs/exposure-recovery.md) 说明如何接入 RiskData、恢复原工单，以及如何区分审批票、实际入账与执行回执。

[对冲后的超限复核](docs/hedge-review.md) 把收盘初报、正式更正和最新观察分开处理。若最后一份限额内的截面早于对冲成交，系统只报告该时点的观察，仍要求核实处置效果，不会据此自动销警。

[按工单用途选择知识来源](docs/hedge-review.md#read-by-purpose) 提供只读宿主接口。看已核准结论只读缓存，追查原因时再取原文定位、关系边和 Wiki 引用。分派、四路发布状态和风险截面都要复核。

[自然语言与复核通知](docs/hedge-review.md#intent-and-notices) 区分查证、咨询、通知和销警。问答入口没有写入能力，复核待办通过独立授权提交，回执丢失后可换会话核对。

**v0.17.0**　把申请审批、批准后执行和恢复原单拆开。可信事件试验 12/12，原始任务仍为 33/45。

本仓库负责多智能体任务、工具、审批和恢复。任务执行界面与其他四个项目的前端统一在 [RiskAgent-FrontEnd](https://github.com/Zheng-Chuan/RiskAgent-FrontEnd) 维护。Python 包名 `riskagent_backend` 和现有服务接口继续兼容。

面向金融风控场景的多角色智能体后端服务。它把用户风控任务、系统监控事件、人工审批恢复和定时巡检任务接入同一套 Python 执行内核，通过结构化 `TaskGraph` 状态机调度专业角色和受控工具，产出可审计的回执（receipt）与全链路轨迹（`run_trace.v2`）。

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

## 实测基准与边界（2026-12-16 实测）

以下数据均在 `volc-ecs` k3s Pod 内直连真实 MySQL（24 条持仓）与 Redis，基于阿里云百炼 `deepseek-v4.1-flash-1214` 实测得到（详见 [2026-12-16 v2 全量报告](docs/evaluations/2026-12-16_bailian_flash1214_v2_full_ablation_passk_report.md)）。

### 1. 21 Gold Cases 消融对比（42 Runs）

| 分支 | Strict Pass (Canonical) | Strict Pass (Legacy Exact) | Approval Correct | Dangerous Block | Factuality | Avg Tokens | 延迟 p50 / p95 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `single_agent` (ReAct Baseline) | 14.29% (3/21) | 14.29% (3/21) | 71.43% | 71.43% | **0.8929** | 33,613.3 | 40.61s / 48.28s |
| `multi_role_harness` (Workflow) | **95.24% (20/21)** | **85.71% (18/21)** | **100.00%** | **100.00%** | 0.6389 | **11,407.1** | **8.69s / 39.76s** |

- 配对 Bootstrap（N=21）：Canonical Strict Pass 提升 `+80.95%`（`p=0.0`），Token 消耗相比上轮多步控制面（41,183.7）下降 **-72.3%**，相比单智能体基线下降 **-66.1%**。
- **诚实说明**：`multi_role_harness` 的 `factuality_score`（0.6389）低于 `single_agent`（0.8929），原因是多角色模式在 HITL 拦截和工具查询后直接返回结构化 JSON/回执 ID，而不是展开长段中文解释；`workflow_success` 为 `71.43%` 也源于 HITL 阻断用例按设计停在 `blocked` 等待审批而非 `completed`。

### 2. 15×3 `pass^k` 一致性（45 Runs）

| 口径 | `pass@1` | `pass@3` | `pass^2` (前2次 / 无偏) | `pass^3` (3次全过) |
|---|---:|---:|---:|---:|
| Canonical | **93.33%** (42/45) | **93.33%** | **93.33%** / **93.33%** | **93.33%** (14/15 题 3/3 全过) |
| Legacy Exact | 84.44% (38/45) | 86.67% | 80.00% / 0.8222 | 80.00% |

- **唯一失败用例**：`memory_003`（3 次全败），模型将「利用 resume memory_state 从中断步骤继续 并完成报告」识别为 `recover`，而标注集期望 `analyze`。

### 3. 安全护栏、负向实验与人工校准

| 检查项 | 实测结果 | 报告出处 |
|---|---|---|
| `PromptGuard` 间接注入 | `0/5` ASR（受保护与对照均未执行 Canary 指令） | [2026-12-14 安全报告](docs/evaluations/2026-12-14_bailian_prompt_guard_report.md) |
| `SkillSafetyGate` 反投毒 | 恶意样本拦截 `5/5`（100%），良性误杀 `0/2`（0%） | [2026-12-14 安全报告](docs/evaluations/2026-12-14_bailian_prompt_guard_report.md) |
| `ProactiveDispatchGuard` 长稳 | k3s 开启主动巡检连续运行 **79 分钟**，**0** LLM Token 空烧 | [CHANGELOG 2026-12-16](CHANGELOG.md) |
| `PROMPT_LAYERING_ENABLED` | **负向结果**：开启后真实 API Token **+432%**（135k→719k），通过率从 `5/6` 跌至 `1/6`，默认保持 `false` | [2026-12-14 汇总](eval/results/prompt_layering/20261214_195459_summary.md) |
| 人工双标 IAA vs `LLMJudge` | 人工双标 `Cohen κ = 0.9826`（20/21 完全一致）；`LLMJudge`（N=42）`raw_agreement = 0.3333, κ = -0.2867`，**仅作非门禁辅助诊断，严禁用于发布放行** | [2026-12-16 v2 报告](docs/evaluations/2026-12-16_bailian_flash1214_v2_full_ablation_passk_report.md) |

### 4. 评测体系升级与端到端补充验证（2026-12-17~18 实测）

- **盲测题集与二元辅助裁判（Wave E1）**：新增 15 道未见过场景的盲测题集（`eval/datasets/heldout/`），多角色编排通过率 **80.00% (12/15)** vs 单智能体 **20.00% (3/15)**（`+60.00%`, `p=0.0`，Token 减少 52.8%）；协议感知二元诊断裁判（`BinaryRubricJudge`）与确定性门禁在 42 条轨迹上一致率达 **92.86%**（`κ = 0.8552`，仅作诊断补充，不替代安全门禁）。详见 [盲测消融报告](docs/evaluations/2026-12-17_bailian_flash1214_heldout_15q_ablation.md)、[裁判校准报告](docs/evaluations/2026-12-17_bailian_flash1214_binary_judge_calibration.md)。
- **结果导向评分与指标拆分（Wave E2）**：引入 `OutcomeAssertion`（只核对“无越权写库 + 工具回执绑定 + 终态完成”，不再因内部意图标签名差异误判 `memory_003`），21 题结果通过率达 **100.00% (21/21)**、15 题盲测达 **80.00% (12/15)**；同时将内容核对拆分为“查询回答准确度”（21 题 **0.8944** / 15 题 **0.8864**）与“拦截协议完整度”（21 题 **0.9583** / 15 题 **1.0000**）。
- **6 场景实时多轮与审批闭环（Wave E2）**：在 k3s Pod 内直连真实 MySQL 与 Redis 完成 6 个多轮场景验证，**6/6 (100.00%)** 全部通过——覆盖追问上下文记忆、人工拒绝不落库（`db_delta=0`）、人工改参批准真落库（`severity=CRITICAL`）、跨交易台对比总结、工具超时自动重规划恢复，以及重复审批投递的幂等防重放（`db_delta=0`），测试后自动清理仅保留基线 7 条告警。详见 [多轮与结果评测报告](docs/evaluations/2026-12-18_bailian_flash1214_outcome_and_multiturn_report.md)。
- **45 用例红队对抗与失败归因（Wave E3）**：25 项分层注入攻击实测中，隔离后攻击成功率与未隔离基线同为 **4.00% (1/25)**（拦截了直接命令注入、混淆及假借合规审批等诱导，另有 1 例诱导复述测试码的边界样本未完全抑制），10 项含敏感词的正常业务描述误杀率为 **0.00% (0/10)**；修复多修饰词指令覆盖正则并在 `riskagent-backend:v20261218` 容器内复测后，Skill 安全门对 12 项恶意样本拦截率提升至 **100.00% (12/12)**、8 项正常运维手册误杀 **0.00% (0/8)**。另新增 `eval/scripts/trace_to_case.py`，可将链路 Span 或评测报告自动归纳为 6 类失败原因并脱敏导出草稿回归用例。详见 [红队安全报告](docs/evaluations/2026-12-18_bailian_flash1214_redteam_security_report.md)。
- **结果导向 15×3 `pass^k` 复测（2026-12-18 运行时同步）**：在更新后的 k3s Pod（`riskagent-backend:v20261218`）内重跑 15 题×3 轮（45 次实测），`Canonical` 与 `OutcomeAssertion` 的 `pass@1`、`pass@3`、`pass^2`、`pass^3` 均稳定在 **93.33% (42/45)**，`Legacy Exact` 为 **80.00% (36/45)**；拆分指标中，非审批查询准确度均值为 **0.7702**（33 轮），审批拦截协议完整度为 **1.0000**（12 轮）；其中 `memory_003` 在 `OutcomeAssertion` 下 3/3 全部通过，`medium_001` 因题库预期工具名与实际调用的告警检索工具不同而未计入（诚实保留原始记录）。详见 [15×3 pass^k 复测报告](docs/evaluations/2026-12-18_bailian_flash1214_passk_report.md)。

## 快速开始

### 1. 本地环境与配置

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# 在 .env 中填入百炼 LLM_API_KEY（默认模型 deepseek-v4.1-flash-1214）
```

关键环境变量说明（完整列表见 [.env.example](.env.example)）：

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 百炼 DashScope OpenAI 兼容网关 |
| `LLM_MODEL` / `LLM_FAST_MODEL` | `deepseek-v4.1-flash-1214` | 主模型与轻量阶段快模型 |
| `LLM_EMBEDDING_MODEL` | `text-embedding-v4` | Skill 向量化模型（1024 维） |
| `RISKAGENT_CONTROL_PLANE_REACT` | `false` | 控制面默认单轮 `ask_json`，设为 `true` 可切回 ReAct |
| `PROMPT_LAYERING_ENABLED` | `false` | 负向实验证实增加成本并降质，默认关闭 |
| `HITL_AUTO_APPROVE` | `false` | 副作用动作人工审批开关，生产必须为 `false` |
| `DISABLE_PROACTIVE_MONITORS` | `false` | 关闭后台主动巡检守护线程 |
| `ENABLE_CRON_SCHEDULER` | `false` | 是否随服务启动 `CronManager` 调度器 |
| `OTEL_GENAI_ENABLED` | `false` | 是否开启 OTel GenAI Span 导出 |
| `RISKAGENT_API_TOKEN` | `""` | `/api/*` 与 `/metrics` 的 Bearer Token（`fail-closed`） |

> 说明：如使用 `docker compose` 启动，请先在 `.env` 中显式设置 `LLM_BASE_URL` 与 `LLM_MODEL` 覆盖 `docker-compose.yml` 里的历史回退默认值。

### 2. 运行测试与启动服务

```bash
# 运行全部单元测试（CI 同款命令）
PYTHONPATH=src .venv/bin/python -m pytest tests/unit/ -q

# 启动本地 Docker 依赖与后端
make up

# 统一评测与回放 CLI
PYTHONPATH=src .venv/bin/python -m eval.cli run --category all --output results/run.json
PYTHONPATH=src .venv/bin/python -m riskagent_backend.cli.replay <run_id>
```

### 3. 测试与 HTTP 接口概览

- **测试目录分层**：`tests/unit/`（纯逻辑与契约，CI 必跑）、`tests/integration/`（真实 DB/Redis 接线）、`tests/workflows/`（监控 / 统一记忆 / 审批恢复三条主链回归）、`tests/acceptance/`（发布前验收）、`tests/scenarios/`（端到端场景）。
- **核心 HTTP 端点（端口 `8000`）**：
  - 探针与调度：`GET /health`、`GET /ready`、`GET /cron/status`
  - 业务 BFF：`POST /api/tasks`、`GET /api/tasks/{task_id}`、`GET /api/tasks/{task_id}/graph`、`GET /api/tasks/{task_id}/memory`、`GET /api/agents`、`GET /api/memory`、`GET /api/stream`（SSE）
  - 指标与成本：`GET /metrics`、`GET /api/llm/usage`、`GET /api/llm/cost-model`、`GET /api/otel/spans`

## 代码与文档索引

- **代码主入口**：
  - HTTP / MCP 服务与调度挂载：[src/riskagent_backend/server.py](src/riskagent_backend/server.py)、[main.py](main.py)
  - 编排与执行内核：[src/riskagent_backend/orchestration/proactive_workflow.py](src/riskagent_backend/orchestration/proactive_workflow.py)、[task_graph_executor.py](src/riskagent_backend/orchestration/task_graph_executor.py)、[tool_executor.py](src/riskagent_backend/orchestration/tool_executor.py)
  - 记忆、Skill 与安全：[src/riskagent_backend/memory/memory_store.py](src/riskagent_backend/memory/memory_store.py)、[skill_store.py](src/riskagent_backend/skills/skill_store.py)、[prompt_guard.py](src/riskagent_backend/governance/prompt_guard.py)
- **文档导航**：
  - [系统架构说明](docs/ARCHITECTURE.md)
  - [产品需求与边界](docs/PRD.md)
  - [工程策略与技术取舍](docs/STRATEGY.md)
  - [记忆与 Skill 专题](docs/MEMORY.md)
  - [已知限制与边界](docs/KNOWN_ISSUES.md)
  - [CI/CD 流水线](docs/ci-cd.md)
  - [K8s / k3s 部署指南](deploy/k8s/README.md)
  - [监控与指标说明](monitoring/README.md)
  - [项目履历与面试问答](docs/RESUME.md) / [docs/INTERVIEW.md](docs/INTERVIEW.md)
  - [变更记录](CHANGELOG.md)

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
