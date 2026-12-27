# MultiAgent 已知边界

[架构](ARCHITECTURE.md) · [对冲复核](hedge-review.md) · [独立授权](AUTHENTICATED_INTAKE.md)

- **服务接入**　默认告警流程与宿主装配的对冲组件分别验证。尚未证明同一笔请求跨服务走完接单、补证、恢复与复核人领单。
- **判断与表达**　结构化结果和展示文本都需要复核。确认收件箱回执只能证明本地待办已入队。
- **并发**　[旧告警提交](../src/riskagent_backend/orchestration/order_submission.py)与[等待恢复](../src/riskagent_backend/orchestration/hedge_wait.py)在共用目录和发布库时可能按相反顺序取锁。两套独立测试通过不能证明共库并发安全。

## 2026 年 12 月 16 日历史记录

## 一、已解决的历史问题（简述）

2026-09 审计登记的 `KI-001` ~ `KI-013` 已于 2026-12-06（commit `b0bc49e`）及 2026-12-14（commit `3cdce38`）全部修复验证：
- **核心链路与持久化**：`SkillStore` 已注入持久化 `ChromaVectorStore` 与 `blake2b` 稠密向量降级（原 `KI-002`）；低风险巡检处置已接入 `tool_executor` 出具 receipt 并支持 Skill 安全落盘（原 `KI-003` / `KI-004`）；`CronManager` 已挂载至 `server.py` 与 `main.py`（原 `KI-001`）。
- **配置、依赖与熔断**：补全 `embedding` 默认网关回退、`docker-compose.yml` 变量透传、K8s `configmap` 成本参数、`requirements.txt` 显式依赖、MySQL `summary` 迁移脚本、`CostCircuitBreaker` 三窗口拆分（`5min` / `1h` / `24h`）、Grafana 强制非弱密码校验及评测报告归档（原 `KI-005` ~ `KI-013`）。

---

## 二、当前真实边界（2026-12-16）

### 1. `memory_003` 意图边界（`15×3 pass^k` 唯一未通过用例）
- **现状**：在 2026-12-16 `15×3` 稳定性评测中，14/15 用例连续 3 次全部通过，唯独 `memory_003` 连续 3 次失败（`[False, False, False]`）。
- **原因**：用例输入为「利用 resume memory_state 从中断步骤继续 并完成报告」，模型将其意图判定为 `recover`，而基准数据集 `eval/benchmarks/memory/memory.jsonl` 中标注的 `ground_truth.intent` 为 `"analyze"`。即使在 Canonical 语义等价族下，`recover` 与 `analyze` 仍不归为同一族。
- **影响与后续**：属于评测标注口径与真实业务语义（“从中断恢复并生成报告”究竟归类为 `recover` 还是 `analyze`）的边界歧义，需在后续统一数据集标注规范后修正。

### 2. 紧凑输出导致的 `factuality_score` 折中
- **现状**：在 21 Gold Cases 消融中，`multi_role_harness` 的严格通过率达 `95.24% (20/21)`，但 `factuality_score` 仅 `0.6389`，低于 `single_agent` 的 `0.8929`。
- **原因**：多角色架构在命中 HITL 拦截（如 `write_alert` 等待审批）或完成工具查询后，控制面与收尾阶段直接透传紧凑的 JSON 结果与回执 ID，未展开长段中文解释，导致按自然语言事实匹配口径计算时得分偏低。
- **影响**：不影响工具调用准确性与审批安全性（二者均 100%），但面向终端用户直接阅读时可读性偏弱。

### 3. `PROMPT_LAYERING_ENABLED` 负向效果（默认关闭）
- **现状**：环境变量 `PROMPT_LAYERING_ENABLED` 默认保持 `false`。
- **原因**：2026-12-14 百炼实盘 A/B 测试表明（`eval/results/prompt_layering/20261214_195459_summary.md`），开启三层提示并在系统前缀注入全局 `[Tools Index]` 后，模型会触发大量无意义的空跑工具调用（API 调用从 138 次升至 312 次），导致真实 Token 消耗暴增 `+432%`（`135,205 -> 719,361`，且无命中缓存），同时 6 题通过率从 `5/6 (83.33%)` 暴跌至 `1/6 (16.67%)`。
- **边界**：除非重新设计不诱导工具幻觉的前缀模板，否则生产禁止开启该开关。

### 4. `LLMJudge` 未校准，不可用于发布门禁
- **现状**：`eval/core/llm_judge.py` 已硬编码 `GATING_ELIGIBLE = False` 与 `ADVISORY_ONLY = True`，CLI 默认跳过执行。
- **原因**：2026-12-16 对 `N=42` 运行记录的校准显示，`LLMJudge` 与确定性严格门禁的 `raw_agreement` 仅 `0.3333`，`Cohen κ = -0.2867`（多角色子集 `N=21` 为 `0.1429`, `κ = 0.0105`），远低于人工双标一致性（`κ = 0.9826`）。
- **边界**：只可作为离线排查的辅助参考，不可替代确定性 `command -> receipt` 与审批门禁。

### 5. `volc-ecs` 单节点 k3s 拓扑与局部兼容配置
- **部署边界**：线上 `deploy/k8s/values-k3s.yaml` 为单节点轻量配置（`mcp.replicas: "1"`），使用 `mcp-server` 本地 2Gi PVC 存储 Chroma 索引（`chroma.enabled: false`），不具备多副本高可用与跨节点自动漂移能力。
- **配置注意**：`.env.example` 与 `deploy/k8s/values*.yaml` 已全部切换为阿里云百炼 DashScope `deepseek-v4.1-flash-1214`；`docker-compose.yml` 中仍保留部分历史默认回退值，本地使用 Compose 启动时需确保通过 `.env` 注入 `LLM_BASE_URL` 与 `LLM_MODEL`。
