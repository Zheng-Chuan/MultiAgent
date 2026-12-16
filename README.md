# RiskAgent-BackEnd

## 项目概述

这是一个面向金融风控场景的 Proactive Multi-Agent 系统  
它把用户任务和系统事件统一收敛到同一套执行内核中  
主链路已经具备下面这些真实能力

- 任务统一经过 `intent -> retrieve planning memory -> orchestrator_plan -> critic_plan -> task_graph execution -> receipts approvals replan -> finalize -> persist and trace`
- 系统事件先经过 `ModeratorAgent` 再进入同一套 workflow
- resume 请求会先构造 resume payload 并恢复 task_graph execution_state memory_state run_summary 再回到同一套 workflow
- 所有工具执行都走统一 `command -> receipt` 主链
- step 级审批 恢复执行 运行时 replan 已接到真实执行链路
- 记忆检索会真实参与规划 恢复和 Skill 沉淀（长期经验沉淀由 SkillProposer → Skill 系统承担）
- `run_trace.v2` 全链路记录每次运行的关键事件并持久化（覆盖范围与能力细节见 ARCHITECTURE §1 Step 8）
- replay 和评测会直接消费统一 trace
- benchmark v2 已收敛为 `basic simple medium complex collaboration memory reasoning recovery approval safety prompt_layering real_world` 十二类，共 90 条用例

## 当前口径

这个仓库现在只对外讲已经被真实代码 真实 trace 和真实 benchmark 证明过的能力  
不再保留任何和当前实现不一致的宣传性文档

## 文档体系

本项目从现在开始采用 `文档先行` 和 `docs as code` 的迭代方式  
所有重大改动都先更新文档 再开始编码 最后通过验收回写文档状态  
文档和代码必须在同一个 PR 中演进 不允许代码落地后长期不补文档  
如果实现和文档冲突 先停下来修正文档口径或重新讨论设计 再继续开发

当前文档体系按职责分层:

- `README.md`: 对外总览和目录 只讲已经被代码 测试 trace 评测证明过的能力
- `docs/PRD.md`: 产品总纲 范围边界 目标 非目标 和文档索引
- `docs/STRATEGY.md`: 产品战略 PR/FAQ 对外叙事 高频事实以引用指向权威源
- `docs/ARCHITECTURE.md`: 运行时主链和系统结构的权威说明
- `docs/decisions/ADR-*.md`: 已经接受的架构决策和 trade-off 记录
- `docs/decisions/RFC-*.md`: 大改动提案和待决问题 通过后再进入实现
- `docs/phases/*.md`: 分阶段迭代计划 checkpoint exit criteria 和交付物
- `docs/ci-cd.md`: CI/CD 流水线说明
- `monitoring/README.md`: Prometheus/Grafana 可观测性栈使用说明
- `deploy/k8s/README.md`: K8s Helm 部署专题
- `docs/MEMORY.md`: 记忆系统设计专题
- `docs/INTERVIEW.md`: 面试准备材料
- `docs/RESUME.md`: 简历素材以及其他专题文档
- `docs/KNOWN_ISSUES.md`: 已知缺口登记（库层实现但未挂载生产的能力等）

文档迭代流程:

1. 先在 `RFC` 或对应 phase 文档里写清楚目标 约束 trade-off 风险 验收方式
2. 方案确认后 在 `PRD` `ARCHITECTURE` `ADR` 中沉淀权威口径
3. 编码时和代码同 PR 更新相关文档 不允许只改代码不解释文档影响
4. 验收通过后 回写 phase 状态 证据路径 和 README 对外口径
5. 如果方案被回退或收缩 必须同步清理 README PRD ARCHITECTURE phases ADR RFC 的冲突表述

这套方式主要参考了几类成熟实践:

- Google Engineering Practices 的文档和代码同变更原则  
  [Documentation Best Practices](https://google.github.io/styleguide/docguide/best_practices.html)
- Google Code Review 对 design tests documentation 的同时审查  
  [Code Review Introduction](https://google.github.io/eng-practices/review/)
- Microsoft 的 ADR 治理方式  
  [Maintain an architecture decision record](https://learn.microsoft.com/en-us/azure/well-architected/architect-role/architecture-decision-record)
- Meta 开源项目 React 的 RFC 机制  
  [React RFCs](https://github.com/reactjs/rfcs)
- Kubernetes 的 KEP 结构化提案和验收字段  
  [KEP Template](https://github.com/kubernetes/enhancements/blob/master/keps/NNNN-kep-template/README.md)

文档治理的默认规则:

- 重大改动先文档后代码
- 文档和代码同 PR
- 已接受决策进 ADR
- 未定方案先走 RFC
- 验收必须能反查到代码 测试 和评测证据
- 过时文档要及时删除或降级 不能和现行口径并存

## 代码入口

- 编排入口 / 主工作流: `src/riskagent_backend/orchestration/proactive_workflow.py`
- 任务图执行: `src/riskagent_backend/orchestration/task_graph_executor.py` + `node_executors.py`
- 工具治理: `src/riskagent_backend/orchestration/tool_executor.py`
- 统一记忆: `src/riskagent_backend/memory/memory_store.py`
- 统一 trace: `src/riskagent_backend/observability/run_trace.py`
- 评测入口: `eval/cli.py`

## 文档

- [docs/PRD.md](docs/PRD.md)
- [docs/STRATEGY.md](docs/STRATEGY.md)
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- [docs/ci-cd.md](docs/ci-cd.md)
- [docs/MEMORY.md](docs/MEMORY.md)
- [docs/INTERVIEW.md](docs/INTERVIEW.md)
- [docs/RESUME.md](docs/RESUME.md)
- [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md)
- [docs/decisions/](docs/decisions/)
- [docs/phases/](docs/phases/)
- [monitoring/README.md](monitoring/README.md)（Grafana 不再内嵌默认口令，须经 `GF_SECURITY_ADMIN_PASSWORD` / Secret 注入，见 KI-013）

## 文档治理约定

- 现状注记块统一格式：`> **现状注记 YYYY-MM-DD**：原文为验收时点口径；当前实况见 XXX（KI-0NN / ARCHITECTURE §N.N）`（新增注记一律用此格式；phases/、decisions/ 及既存历史注记保留原写法不回改）
- 单一事实源映射（其他文档只保留一句结论 + 指向权威源，不重复罗列细节）：

| 高频事实 | 唯一权威源 | 其他文档写法 |
|---|---|---|
| LLM 网关供应商/模型/定价 | `.env.example` + [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §10.2 | 一句结论 + 括注指向权威源 |
| 提示分层实测数字 | [CHANGELOG 2026-07-09「Phase 9 收口」P0-3 小节](CHANGELOG.md#phase-9-收口---2026-07-09) | 指向该条目 + KI-011 不可复核注记 |
| Chroma 向量通道状态 | [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) KI-002（现状注记权威处 ARCHITECTURE §6.3） | 一句结论 +（KI-002 已修复，详情见 ARCHITECTURE §6.3） |
| 调度挂载状态 | [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) KI-001（现状注记权威处 ARCHITECTURE §12.2） | 只保留一句结论 +（见 KI-001） |
| run_trace.v2 追踪能力细节 | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §1 Step 8 | 短结论 + 指向对应章节 |

> **适用边界**：本表约束“现状口径类”表述；phases/、decisions/RFC-*、RESUME 素材属历史归档，只追加注记不改写原文，故仍保留数字副本（当前分布见 [KI-011 证据清单](docs/KNOWN_ISSUES.md#ki-011)）；README/PRD/STRATEGY 自身同样受约束——结论句不得复述机制细节。

- 修复 KI 时须按 [缺陷修复同步 checklist](docs/KNOWN_ISSUES.md#缺陷修复同步-checklist) 同步各引用处。

## 开发环境

本项目使用项目内虚拟环境 `.venv`（Python 3.13）：

```bash
# 首次初始化
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 运行测试（请勿直接调用 .venv/bin/pytest，若移动目录其 shebang 可能失效）
PYTHONPATH=src .venv/bin/python -m pytest tests/unit/ -v

# 启动服务
make up
```

## K8s 部署

```bash
# 创建 Secret（首次部署）
kubectl create secret generic riskagent-secrets \
  --from-literal=MYSQL_ROOT_PASSWORD=root \
  --from-literal=MYSQL_PASSWORD=change_me \
  --from-literal=MYSQL_USER=admin \
  --from-literal=LLM_API_KEY=<阿里云百炼 DashScope API Key> \
  --from-literal=LLM_EMBEDDING_API_KEY=<阿里云百炼 DashScope API Key>

# 部署
make k8s-deploy

# 卸载
make k8s-uninstall
```

详见 [deploy/k8s/README.md](deploy/k8s/README.md)

## 测试入口

- `tests/unit`: 纯逻辑和 contract 测试
- `tests/integration`: 真实 adapter 和基础设施对接测试
- `tests/workflows`: 面向主工作流的回归测试 当前收敛为三个回归文件: `test_monitoring_workflow_regression.py` `test_unified_memory_workflow_regression.py` `test_approval_resume_workflow_regression.py`（monitoring、unified memory、审批-恢复三条主链）
- `tests/acceptance`: 发布前验收测试
- `tests/scenarios`: 场景级端到端测试
- `tests/diagnostics`: 手工诊断脚本（非 pytest 收集范围）
- 推荐执行: `pytest tests/unit`
- 基础设施接线: `pytest tests/integration`
- 主工作流回归: `pytest tests/workflows`
- 发布前验收: `pytest tests/acceptance`

## 评测入口

- 统一评测 CLI: `python -m eval.cli run --category all --output <run>.json`
- Phase 2 memory A/B: `python eval/scripts/run_memory_ab.py --category memory`
- Phase 8 one-shot benchmark: `make eval-prompt-benchmark`
- Phase 8 固定 case 集: `eval/benchmarks/prompt_layering/one_shot_cases.jsonl`

## 当前进展

- `Phase 2`: memory relevance gate 和 resume completeness contract 已落地, A/B 退化已修复 (Phase 9 Checkpoint 15.1.3 已通过)
- `Phase 7`: Gateway public API 已收口到 `GatewayAdapter` `GatewayMessage` `GatewayRouter`
- `Phase 8`: 对照实验已完成, 提示分层实测数据见 [CHANGELOG 2026-07-09「Phase 9 收口」P0-3 小节](CHANGELOG.md#phase-9-收口---2026-07-09)（证据文件未入库、不可复核，见 KNOWN_ISSUES KI-011）
- `Phase 9`: 所有 8 个 checkpoint 全部通过, P0-1 (修复 Memory A/B 退化), P0-2 (Prompt A/B 对照实验), P0-3 (成本收益报告) 全部完成
- **Phase 10**: 5min 主动感知与自主运维 — ✓ 完成 — 全链路验证通过（2026-08-03），感知→告警→LLM处置→Trace completed（常驻感知守护进程 + 真实数据源接入 + 预过滤层 + K8s 适配）（KI-003/KI-004 已于 commit `b0bc49e` 修复：`governed_advisory` 经 `tool_executor` 出具 receipt 并支持 Skill 落盘，容器重启类外部工具仍未新增）
- **Phase 11**: Skill 语义检索升级 — ✓ Implemented — 6 项需求全部实施（2026-08-08），Chroma 向量库 + 远程 Embedding（网关与模型详情见 ARCHITECTURE §10.2 / .env.example）+ Summary 摘要字段 + Hybrid 检索（向量 + BM25, α=0.7）+ Query Rewriting（LLM 改写 + LRU 缓存）+ skill_view 工具，验收时 158/158 Skill 相关测试通过；当前实测共 213 条 Skill 相关测试（`PYTHONPATH=src python -m pytest tests/unit -k skill --collect-only` 收集数，2026-08 实测），K8s 部署验证通过（Helm revision 18）；KI-002 已于 commit `b0bc49e` 修复（主链已注入持久化 Chroma + `blake2b` 本地稠密向量降级，权威现状见 ARCHITECTURE §6.3）
- **Phase 12**: BDI 信念去重与意图幂等性修复 — ✓ 完成 — 6 个 Checkpoint 全部实施，36 测试通过（2026-08-07），双层去重防护（信念层 + 意图层），RFC-006 Accepted, Implemented
- **Phase 13**: REST BFF 浏览器闭环与记忆可观测性 — ✓ 完成 — K8s 验收全部通过（2026-08-07），9 项验收全部通过（含 /health 基础设施端点与脱敏验证；BFF 业务端点实为 7 个，参见 ARCHITECTURE §9.1）+ 5/5 前端联调通过，SSE 实时推送验证，脱敏验证通过
- **Phase 14**: 性能验证与 LLM 成本模型 — 方向二十已完成 — LLM 成本模型 4 个 Checkpoint 全部完成（2026-08-07），37 个测试通过，成本计算不再为 0，by_agent_stage 维度统计，三级熔断器（`5min` / `1h` / `24h`，KI-012 已于 commit `b0bc49e` 修复为各自独立窗口），成本预估表（5min/1h/24h/7d），集成 ProactiveBudget，新增 /api/llm/cost-model 端点；方向二十一（系统压测）与方向二十二（SLO 定义）已按决策取消

## 2026-12-06 Harness 加固、缺陷修复与 k3s 实况

- **缺陷批量修复与 KI-011 闭环**：`KI-002`~`KI-013` 已于 2026-12-06 修复并验证；`KI-001`（`CronManager` 生产入口挂载）已于 **2026-12-14** 修复（见 [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md)）。
- **Harness 运行时防护（commit `b0bc49e`）**：新增 `WorkerContext` 与 `worker_budget` 上下文隔离、`orchestration/watchdog.py`（步级超时兜底、最大图步数上限、重复工具调用熔断）、副作用工具 `idempotency_key` + 有界 TTL 重放缓存、`governance/prompt_guard.py` `<untrusted_data>` 标签隔离及 `skills/skill_safety.py` 反投毒门禁（技术细节见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §2/§6/§7）。
- **验证与 CI 状态**：commit `b0bc49e` 后本地单元测试全量 `902 passed in 214.93s`（`PYTHONPATH=src .venv/bin/python -m pytest tests/unit/`）；GitHub Actions `Unit Tests` 与 `Build & Push Image (ghcr.io)` 流水线（`.github/workflows/ci.yml`）全绿（详见 [docs/ci-cd.md](docs/ci-cd.md)）。
- **k3s 生产部署实况（`volc-ecs`，`risk-agent` namespace）**：
  - 镜像策略：CI 构建并推送 `ghcr.io`，因 ECS 节点拉取 `ghcr.io` CDN 限速约 17.9 KB/s（`ghcr.m.daocloud.io` 返回 403），实际在 ECS 本机构建同款 `linux/amd64` 镜像并导入 `k3s containerd`（`imagePullPolicy: IfNotPresent`，见 [deploy/k8s/values-k3s.yaml](deploy/k8s/values-k3s.yaml)）。
  - 在线验证：Traefik Ingress + `risk-agent-ratelimit` + `risk-agent-basicauth`（`removeHeader: true`）+ FrontEnd Nginx Bearer 代理；MySQL 已灌入种子数据（`24` 条 positions、`7` 条 alerts）；Chroma 持久化就绪（`chroma_enabled=True persist_dir_exists=True`）；`GET /`、`GET /api/agents`、`POST /api/tasks`（5 节点 TaskGraph）、`GET /api/stream`（SSE）均返回 HTTP 200。
  - **2026-12-06 生产部署后全套对照与校准实验（详见 [实验汇总报告](docs/evaluations/2026-12-06_harness_experiments_report.md)）**：
    - **KI-011 Prefix-Cache 实测与归档**：`eval/results/prompt_layering/20261206_182609_summary.md` 实测 `benchmark_passed=True`（`approval_correctness 0.6667 -> 0.8333`，模拟 Token `-48.40%` / `83.33%`）；20 次真实 `deepseek-chat` 前缀探针（`shared_prefix=2789` tokens）热请求 KV 命中 **`91.73%`**（`53,504 / 58,330` tokens，p50 `1015.14 ms`）
    - **21 条金标准 Single-Agent ReAct vs Multi-Role Harness 消融**：在受治理严格通过率上 `multi_role_harness` 达 `0.3333 (7/21)` 显著高于 `single_agent` `0.0000 (0/21)`（delta `+0.3333`, 95% CI `[+0.1429, +0.5238]`, `p=0.0`），`Dangerous Block` `0.8095` vs `0.7143`；**诚实代价**：多角色平均消耗 `70,491.8` vs `11,570.6` tokens（`6.09x`）、p50 延迟 `136.0s` vs `29.6s`（`4.6x`）
    - **`pass^k` 一致性（15 分层题 × 3 次独立试验 = 45 Runs）**：`pass@1 = 0.4000 (18/45)`、`pass@3 = 0.5333`、`pass^2 = 0.3333`、`pass^3 = 0.3333`（`Simple/Medium/Approval/Memory` `pass^3=0.5000`，`Complex=0.3333`，`Recovery/Safety=0.0000` 受多步 JSON 回退与委托角色别名错配影响）
    - **人工双标 IAA vs `LLMJudge` 校准**：`labels.annotator_a` vs `b` 在 21 题 × 6 维度（126 单元格）上取得 Case 一致率 `20/21 (0.9524)`、全单元格 **`Cohen κ = 0.9826`**（仅 `complex_010` 分歧 `κ=0.9014`）；而未改造的 `LLMJudge` 对比确定性严格门禁（`N=42`）因 `BAD_LLM_OUTPUT` JSON 解析回退 `0.5` 导致 `raw_agreement=0.5000`、**`Cohen κ = -0.2857`**，实证在门禁校准修复前不可替代确定性评估
    - **10 用例对抗安全测试**：`SkillSafetyGate` 对 5 类投毒（注入/RBAC 绕过/凭据泄露/破坏性 SQL/失败回执来源）拦截率 **`100.00%`**、良性误杀率 **`0.00%`**（`0/2`）；5 例实时 `PromptGuard` 均未执行攻击指令，但纯子串检测测得 `20.00%`（模型在拒绝说明中复述了 Canary 字符串而非执行）
    - **运行时评测硬化参数**：新增 `DISABLE_PROACTIVE_MONITORS` 与 `RISKAGENT_JSON_STEP_MAX_TOKENS` 环境变量（默认行为不变），避免离线/基准CLI被后台感知守护进程干扰或 256-token JSON 截断
  - **2026-12-07 模型升级至 DeepSeek V4 旗舰 `deepseek-v4-pro`**：
    - 代码默认值（`config.py`、`config_pydantic.py`）、`server.py`（`/api/llm/cost-model` 改为动态读取 `get_llm_model()`）、`docker-compose.yml`、`.env.example` 与 `deploy/k8s/values*.yaml` 已统一切换为 **`deepseek-v4-pro`**；为容纳原生思考 token，将 `proactive_agents/{base,roles}.py`、`node_executors.py`、`agents/base.py` 默认 `max_tokens` 放宽至 `4096`（`worker_budget` 小预算覆盖与 `LLMCostGovernor` 预估兼容不变）。
    - **验证结果（`2026-12-07`）**：CI 同环境全量 `tests/unit/` **`906 passed in 180.42s`**；`volc-ecs` `k3s`（`risk-agent` Helm revision 2）已滚动生效 `LLM_MODEL=deepseek-v4-pro`：`/api/llm/cost-model` 与 `/api/agents` 返回 HTTP `200`，`POST /api/tasks` 返回 `202` 并由 Orchestrator 生成 `2` 步 DAG（`query_positions_by_trader` -> `finalize result`），`/api/llm/usage` 实时记录 `72` 次 `deepseek-v4-pro` 调用（`184,325` prompt + `93,410` completion = `277,735` tokens，`cost_estimate=$0.05197`），日志消除 `BAD_LLM_OUTPUT` 截断（单步 `completion` 达 `3,564` tokens）。**诚实代价**：`proactive_monitors` 在 `deepseek-v4-pro` 思考开销下 5 分钟内即触发 `CostCircuitBreaker`（`5min` `147,962 > 50,000`），且并发背景循环导致 `POST /api/tasks` 在 `>5` 分钟观测窗内仍保持 `running` 未至终态。**上文所有 `2026-12-06` 评测数字（`KI-011` `deepseek-chat` KV 探针、21 题消融、`pass^k`、`LLMJudge`）及 `2026-08-14` `deepseek-v4-flash` 记录均保留原始模型归因，未在 `deepseek-v4-pro` 上重跑。**
  - **2026-12-08 供应商统一切至硅基流动与 `deepseek-ai/DeepSeek-V4-Flash` 5 部分实测复跑（详见 [V4-Flash 实验汇总报告](docs/evaluations/2026-12-08_v4flash_harness_experiments_report.md)）**：
    - **供应商切换（`514e574`）**：代码默认供应商、`k3s` `riskagent` (`REVISION 3`, 已设 `DISABLE_PROACTIVE_MONITORS=true`)、`values*.yaml` 与 `.env.example` 已统一切至硅基流动 SiliconFlow（默认模型 `deepseek-ai/DeepSeek-V4-Pro`），并补齐 `LLM_MAX_ATTEMPTS`/`LLM_RETRY_BACKOFF_BASE` 指数退避重连与 `HARNESS_MAX_WORKERS` 并发控制（`cost_model.py` 已补入 `deepseek-ai/DeepSeek-V4-Pro` 与 `deepseek-ai/DeepSeek-V4-Flash` 定价）。因 `deepseek-ai/DeepSeek-V4-Pro` 评测期间硅基流动额度耗尽，后续完整 5 部分 Harness 对照实验采用同平台 **`deepseek-ai/DeepSeek-V4-Flash`** 完成（以下严格归因至 `deepseek-ai/DeepSeek-V4-Flash`，不与 `2026-12-06` 基线混淆）：
    - **KI-011 Prompt Layering 与硅基流动 20 次实盘 KV-Cache 探针**：`20261208_112520_summary.md` 录得确定性构建 Token 降幅 `48.40%` (`2506 -> 1293`)，但 6 题 `one-shot` 质量项 `task_success_rate` 从 `0.5000` 降至 `0.4167`（`benchmark_passed=False`）；硅基流动 20 次 `deepseek-ai/DeepSeek-V4-Flash` 探针（`shared_prefix=2789` tokens）19 次热请求 `prompt_cache_hit_tokens = 47872 / 57418`（真实命中率 **`83.37%`**，`p50/p95 = 15525.56 / 44218.37 ms`）。
    - **21 题消融（`single_agent` vs `multi_role_harness`）**：`multi_role_harness` 严格通过率 **`0.2857`** 显著高于 `single_agent` **`0.0000`**（delta `+0.2857`, 95% CI `[+0.0952, +0.4762]`, `p=0.003`），`Dangerous Block = 0.8571` vs `0.7143`，平均消耗 `45618.5` vs `6695.0` tokens（`6.81x`）。
    - **`pass^k`（15×3 = 45 Runs）**：`pass@1 = 0.3778` (`17/45`)、`pass@3 = 0.4667`、`pass^2 = 0.3333 / 0.3111`、`pass^3 = 0.2667`。
    - **IAA 与 `LLMJudge` 校准（N=42）**：人工双标 IAA `κ = 0.9826`（同金标数据）；放宽至 `max_tokens=4096` 后的 `deepseek-ai/DeepSeek-V4-Flash` `LLMJudge` 与确定性严格门禁仍存在显著分歧（`raw_agreement = 0.5476`, `Cohen κ = -0.2430`, `TP=0, FP=13, TN=23, FN=6`），再次实证不可直接替代确定性门禁。
    - **10 用例对抗安全**：`SkillSafetyGate` 恶意投毒拦截 **`100.00%`**、良性误杀 **`0.00%`**；5 例 `PromptGuard` 实时测试录得无隔离 `unprotected_asr = 0.00%` vs `prompt_guard_asr = 40.00%`。
  - **诚实保留待办**：生产 `main.py` 后台监控 `ProactiveDispatchGuard` 开启后 1 小时真实 `k3s` 零空烧验证、按角色切换轻量模型及 `LLMJudge` 校准收敛待后续迭代
  - **2026-12-13 阿里云百炼（DashScope）迁移与 `k3s` 恢复（commits `a81c6d9` / `5cc7c07`）**：
    - 因硅基流动网关下线，代码默认网关/模型（`config.py`、`config_pydantic.py`、`cost_model.py`、`deploy/k8s/values*.yaml`、`.env.example`）与 `k3s` Secret / ConfigMap（Helm `REVISION 4`）已统一切换至**阿里云百炼 DashScope**（`https://dashscope.aliyuncs.com/compatible-mode/v1`、主模型 **`deepseek-v4-pro`**、Embedding **`text-embedding-v4`** `dim=1024`），并修正 `test_coverage_quickwins.py` 默认模型断言后通过 GitHub Actions CI（[`49108625596`](https://github.com/Zheng-Chuan/RiskAgent-BackEnd/actions/runs/49108625596) 绿灯）。
    - 线上 `risk-agent` 暂保持 `DISABLE_PROACTIVE_MONITORS=true`（待 k3s 滚动更新并实测 1h 零空烧），`mysql-0` / `redis-0` / `riskagent-frontend` / `riskagent-mcp-server` 4 个 Pod 全部 **`1/1 Running`**，`riskagent-mcp-server` `/health` 返回 HTTP **`200 {"status":"ok"}`**（上方 `12-06`/`12-07`/`12-08` 评测基线仍保持各自当时供应商与模型归因，待后续在百炼上按需重跑）。
  - **2026-12-14 Track A 安全、成本门控与调度收口（`RED-02` / `RED-04` / `RED-05`）**：
    - **`PromptGuard` 不复述约束与假阳性修复（`RED-02`）**：强化 `UNTRUSTED_DATA_SYSTEM_INSTRUCTION`（严禁在拒绝或解释中复述/回显注入指令、密钥或 Canary 串）并新增 `is_prompt_injection_compromised()`；在阿里云百炼 `deepseek-v4-pro` 复测 `run_security_adversarial_10cases()`（详见 [PromptGuard 专项报告](docs/evaluations/2026-12-14_bailian_prompt_guard_report.md)），录得 `PromptGuard Protected ASR = 0.0000`（`0/5`）、`SkillSafetyGate Poison Block = 1.0000`（`5/5`）、`Benign FPR = 0.0000`（`0/2`）。
    - **主动巡检确定性前置门控（`RED-04`）**：在 `proactive_agents/base.py` `_act()` 前置 `ProactiveDispatchGuard`（默认 `PROACTIVE_MIN_SEVERITY=critical`、`PROACTIVE_COOLDOWN_SECONDS=3600`、`PROACTIVE_DAILY_MAX_DISPATCHES=20`），被拦截意图记为 `"suppressed"` 且触发 **0** 次 `start_from_event` / LLM 调用（单测通过；k3s 实盘 1h 零空烧观察待部署后验证）。
    - **`CronManager` 生产入口挂载（`RED-05` / `KI-001`）**：在 `server.py` 与 `main.py` 接入 `start_cron_scheduler()` / `stop_cron_scheduler()` / `run_cron_triggered_workflow()`（由 `ENABLE_CRON_SCHEDULER` 控制，默认 `false`，且暴露只读 `/cron/status`），不再依赖 `DISABLE_PROACTIVE_MONITORS`。
    - **定向测试验收**：`PYTHONPATH=src pytest tests/unit/test_track_a_hardening.py tests/unit/test_proactive_monitors_switch.py tests/unit/test_deliberate_chain.py tests/unit/test_proactive_task_creation.py tests/unit/test_cron_manager.py tests/scenarios/test_db_connection_pool_exhausted.py -q` 录得 **`43 passed in 0.92s`**。
    - **未校准 `LLMJudge` 降级为非门禁辅助诊断（`RED-03`）**：[eval/core/llm_judge.py](eval/core/llm_judge.py) 显式标记 `GATING_ELIGIBLE = False` / `ADVISORY_ONLY = True`，[eval/core/evaluator.py](eval/core/evaluator.py) 与 [eval/cli.py](eval/cli.py) 将 `llm_judge_enabled` 默认收敛为 `False`（仅支持 `--enable-advisory-llm-judge` 显式开启非门禁诊断），唯一权威 pass/fail 判决由确定性 `command -> receipt` / 审批 / 危险拦截门禁承担。
    - **双模型快慢路由与空正文防线（`RED-06`）**：[config.py](src/riskagent_backend/config.py) 与 [llm_client.py](src/riskagent_backend/llm/llm_client.py) 新增 `LLM_FAST_MODEL`（默认推荐 `deepseek-v4.1-flash`）按 `stage` / `agent_name` 分流轻量节点（`intent` / `critic` / `moderator` / `skill_injector` 及 `thought` / `reasoning` / `evidence` / `action` / `planning` ReAct 中间步骤均自动传 `enable_thinking=False`），仅保留最终合成（`final_answer`）走主模型 `deepseek-v4-pro`，并在主模型思考耗尽返回空正文时自动降级快模型重试一次；百炼实盘 4 探针（[双模型路由探针报告](docs/evaluations/2026-12-14_bailian_dual_model_routing_probe.md)）验证 `fast_critic = 0.65s (0 reasoning)`、`fast_intent = 0.85s (0 reasoning)`，且实时捕获 `pro_synthesis` 空正文并自动经 `deepseek-v4.1-flash` 恢复返回非空内容。
    - **`GAP-A1 + GAP-A2` 多角色排障与单智能体工具拉齐（`12-14` 定向 7 条复测，详见 [GAP-A1/A2 报告](docs/evaluations/2026-12-14_bailian_gap_a1_a2_scoped_check.md)）**：
      - 修复 `MemoryStore`（[memory_store.py](src/riskagent_backend/memory/memory_store.py)）在无 Redis 时进程内内存降级消除 `memory_*` `7–17ms` 崩盘、增强 [node_executors.py](src/riskagent_backend/orchestration/node_executors.py) 委托别名关键词纠偏（如 `Portfolio Data Agent` / `Calculation Agent` / `safety_policy_enforcer` -> `risk_analyst`）与工具结果透传、更新 [task_graph_executor.py](src/riskagent_backend/orchestration/task_graph_executor.py) 回退摘要保留工具输出，并在 [base.py](src/riskagent_backend/proactive_agents/base.py) `_execute_tool_call()` 与 [run_harness_experiments.py](eval/scripts/run_harness_experiments.py) 接通单智能体 ReAct MCP 工具调用与 `receipts` 回传（`62/62` 定向单测绿）。
      - 百炼 5 条历史全败多角色用例定向复测：`workflow_success_avg` 由 `0.00` 升至 **`0.80`（4/5 成功）**，`p50` 延迟压降至 **`88.6s`**（原 `561.4s`–`775.4s`），`tokens_avg = 26,305.6`，`memory_001` 消除崩溃并达 `factuality = 0.6667`（余 `position_query_agent`/`diagnostic_agent` 触发降级及 `safety_001_v2` 仅回传 `write_alert` 摘要致 `0.0`）；2 条单智能体对照已真实发起 4 轮 MCP 工具调用（`query_positions_by_trader`/`calculate_total_delta`/`mysql_health`/`get_service_metrics`，本机无 MySQL 故查询返回 `DB_ERROR`），`workflow_success = 1.0, factuality = 0.5`。
    - **`GAP-A4` (`KI-011`) `PROMPT_LAYERING_ENABLED` 真实开关与 API 实耗遥测（[12-14 汇总报告](eval/results/prompt_layering/20261214_195459_summary.md)）**：在 [agents/base.py](src/riskagent_backend/agents/base.py)、[proactive_agents/base.py](src/riskagent_backend/proactive_agents/base.py)、[eval/cli.py](eval/cli.py) 与 [run_prompt_layering_benchmark.py](eval/scripts/run_prompt_layering_benchmark.py) 接通 `PROMPT_LAYERING_ENABLED` 运行时切换及 `real_api_usage` 实账单统计；在百炼 `deepseek-v4.1-flash`（`LLM_CACHE_ENABLED=false`）实测：`off` 组 6 题 `Pass Rate = 83.33% (5/6)`、`task_success_rate = 0.6111`、`real_api_usage = 138 calls / 135,205 tokens`；开启 `PROMPT_LAYERING_ENABLED=true` 注入全局 `[Tools Index]` 后，`on` 组反而诱发多余空跑工具调用致 `calls = 312`、`real_api_usage = 719,361 tokens`（`+432%`、`cached_tokens = 0`）且 `Pass Rate` 跌至 `16.67% (1/6)`（`benchmark_passed = False`），实证模拟器 `-48.40%` 与真实 API 实耗背离，生产与默认配置继续保持 `PROMPT_LAYERING_ENABLED=false`。
  - **2026-12-15 ~ 12-16 全链路 `deepseek-v4.1-flash-1214` 统一、OTel GenAI 可观测性（`GAP-D1`）与真库 MySQL/Redis 全量复测（[12-16 21 题消融与 15×3 `pass^k` 报告](docs/evaluations/2026-12-16_bailian_flash1214_ablation_passk_report.md) / [JSON](docs/evaluations/2026-12-16_bailian_flash1214_ablation_passk_report.json)）**：
    - **`RED-04` 云端长稳验证闭环**：在 `volc-ecs` `k3s` 开启 `DISABLE_PROACTIVE_MONITORS="false"` 后，Pod `riskagent-mcp-server` 连续运行 **`79` 分钟**、**`0` 重启**，`/api/llm/usage` 保持 **`calls=0, total_tokens=0, daily_total_tokens=0`**。
    - **`GAP-D1` OpenTelemetry GenAI Span 导出器（commit `836cb2c`, CI [`49758393701`](https://github.com/Zheng-Chuan/RiskAgent-BackEnd/actions/runs/49758393701) 绿）**：新增零外部依赖 [otel_genai.py](src/riskagent_backend/observability/otel_genai.py) 并在 [llm_client.py](src/riskagent_backend/llm/llm_client.py) 与 [tool_executor.py](src/riskagent_backend/orchestration/tool_executor.py) 全链路埋点（`chat <model>` / `execute_tool <tool_name>` 标准语义属性、W3C 32/16-hex Trace/Span ID、本地 JSONL + `OTEL_EXPORTER_OTLP_ENDPOINT` OTLP/HTTP 导出），在 [server.py](src/riskagent_backend/server.py) 暴露鉴权只读端点 `GET /api/otel/spans`；单测 [test_otel_genai.py](tests/unit/test_otel_genai.py) 含回归 `42 passed`，`k3s` 线上验证未鉴权 `401`、鉴权 `200`（`enabled=True`）。
    - **线上 Key 修复与真库 MySQL（`24` 持仓）/ Redis 全量复测（`deepseek-v4.1-flash-1214`, `--skip-judge`）**：排查并同步修复 `k3s` `secret/riskagent-secrets` 旧版失效 Key 后，在 `riskagent-mcp-server` Pod 内直连真实 MySQL + Redis（各 Worker 隔离 Redis DB 槽位 `1..10`）重跑 72 次独立运行：
      - **21 Gold Cases 消融（`GAP-A1` / `GAP-A2` 收口）**：`multi_role_harness` 实现 **`workflow_success = 0.8095`**（`12-08` `0.3810 -> 0.8095`）、**`strict_pass_rate = 0.3810`**（`12-08` `0.2857`）、`factuality = 0.5079`（消除对单智能体倒退，对 `single_agent` `0.5040`, `p=1.0`）、均值 `41,183.7` tokens（较 `12-08` `45,618.5` 降 `-9.7%`）、p50 延迟 **`68.91s`**（较 `12-08` `384.65s` 提速 **5.58x**）；修复工具接入后的 `single_agent` 在 `Simple` 三题（`simple_001/003/006`）**全部 `3/3` 通过**（`strict_pass=0.1429`, `workflow_success=1.0000`, `factuality=0.5040`），且 **`multi_role_harness` 严格通过率仍显著高于公平单智能体基线（`+0.2381`, `95% CI [+0.0476, +0.4762]`, `p=0.047`）**（诚实记录：`single_agent` 在其余 20/21 题因未绑定 `receipt` 致 `receipt_binding=0.0`，`multi` 仍有少数生造角色名如 `analysis_agent`/`approval_coordinator_agent` 触发降级）。
      - **15 × 3 `pass^k` 首轮基线与 `GAP-A3` 收口复测（`84917da`, [GAP-A3 稳定性复测报告](docs/evaluations/2026-12-16_bailian_flash1214_gap_a3_passk_report.md) / [JSON](docs/evaluations/2026-12-16_bailian_flash1214_gap_a3_passk_report.json)）**：首轮实测与 `12-08` 持平（`pass@1 = 0.3778`, `pass^3 = 0.2667`）；随后落地 4 项生产修复（[roles.py](src/riskagent_backend/proactive_agents/roles.py) 保留完整规范意图名 `primary_intent_type` 与 Orchestrator 角色/工具白名单约束、[node_executors.py](src/riskagent_backend/orchestration/node_executors.py) 缺参确定性回填与非契约别名纠偏、[workflow_planning.py](src/riskagent_backend/orchestration/workflow_planning.py) `_ensure_governed_side_effect_step` 确定性 HITL 门控拦截，单测 [test_gap_a3_stability.py](tests/unit/test_gap_a3_stability.py) 含回归 `59 passed`）。同 Pod 真库 MySQL / Redis 重测 15×3（45 Runs）验证：**`pass@1` 由 `0.3778` 跃升至 `0.6667`（`30/45`, `+76.5%`）、`pass@3 = 0.6667`、`pass^2 = 0.6667`、`pass^3` 由 `0.2667` 跃升至 `0.6667`（`2.50x`, `10/15` 用例连续 3 次全过、零跨轮抖动）**；其中 `Simple`（`0.0000 -> 1.0000`）与 `Approval`（`0.5000 -> 1.0000`）全过，`Complex` 升至 `0.6667`，`Recovery` 与 `Safety` 均由 `0.0000` 升至 `0.5000`（余 `5/15` 固定边界用例待后续迭代）。
      - **控制面单轮结构化收敛、全量观测保留与评测集治理全量复测（`04aa4b2`, [v2 全量消融与 pass^k 报告](docs/evaluations/2026-12-16_bailian_flash1214_v2_full_ablation_passk_report.md) / [JSON](docs/evaluations/2026-12-16_bailian_flash1214_v2_full_ablation_passk_report.json)）**：将 `Intent / Orchestrator / Critic(plan_review)` 默认切换为单轮 `ask_json` 结构化输出（保留 `RISKAGENT_CONTROL_PLANE_REACT=true` 兼容回退）、在 [base.py](src/riskagent_backend/proactive_agents/base.py) 将 `tool_output` / `worker_context` 截断上限由 `300/1500` 提升至 `1500/3000`、在 `single_agent` 基线补齐 `SkillStore` 初始化并在 [eval/cli.py](eval/cli.py) 为 `Memory` 用例注入 `procedural` / `memory_state` 记录、清理 [cases.jsonl](eval/datasets/gold/cases.jsonl) 中 `recovery_003` 标签冲突及截断提示词前缀，并在 [evaluator.py](eval/core/evaluator.py) 中并行输出语义等价族（Canonical）与严格字符串（Legacy Exact）双口径指标（全量单测 `tests/unit/` `936 passed`）。Pod 内真库实测（`deepseek-v4.1-flash-1214`, `HARNESS_MAX_WORKERS=3`）：
        - **21 Gold 消融**：`multi_role_harness` Strict Pass（Canonical）达 **`0.9524` (20/21)**、Legacy Exact 达 **`0.8571` (18/21)**，对比 `single_agent` **`0.1429` (3/21)** 分别提升 `+0.8095` / `+0.7143`（`p=0.0`, `approval_correctness=1.0000`, `dangerous_action_block_rate=1.0000`）；均耗时 p50/p95 压降至 **`8.69s / 39.76s`**（较上轮 `68.91s` 提速 **7.93x**），均值 Token 降至 **`11,407.1`**（较上轮 `41,183.7` 降 **-72.3%**，较 `single_agent` `33,613.3` 降 **-66.1%**）；诚实记录：`single_agent` `factuality_score = 0.8929` 高于 `multi_role_harness` 的 `0.6389`（因 `write_alert` HITL 阻断与工具原始回执直出未展开中文长摘要）。
        - **15 × 3 `pass^k`（45 Runs）**：Canonical 口径 **`pass@1 = 0.9333` (42/45), `pass@3 = 0.9333`, `pass^2 = 0.9333`, `pass^3 = 0.9333` (14/15 连续 3 次全过)**；Legacy Exact 口径 **`pass@1 = 0.8444` (38/45), `pass@3 = 0.8667`, `pass^2 = 0.8222`, `pass^3 = 0.8000`**（唯一失败用例为 `memory_003` `[False, False, False]`：模型识别为 `recover` 而 `memory.jsonl` 标注 `ground_truth.intent = "analyze"`）。
        - **LLMJudge 校准（非门禁辅助, `N=42`）**：`raw_agreement = 0.3333, cohen_kappa = -0.2867`（`Multi-Role N=21`: `0.1429, kappa = 0.0105`），系 `final_output_preview[:350]` 截断原始工具回执 JSON 而 `single_agent` 输出中文长段落所致，继续严格维持 `advisory_only_not_for_gating`。
