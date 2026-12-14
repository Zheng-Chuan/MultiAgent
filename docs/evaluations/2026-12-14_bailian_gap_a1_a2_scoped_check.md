# RiskAgent-BackEnd GAP-A1 + GAP-A2 定向局部复测报告 (2026-12-14)

- **评测时间**：2026-12-14 19:54:47
- **模型配置**：主模型 `deepseek-v4-pro` / 轻量阶段 `deepseek-v4.1-flash`（双模型路由 `RED-06` + `MemoryStore` 本地降级 + `NodeExecutor` 角色别名纠偏 + `TaskGraph`/`Finalize` 工具输出透传 + 单智能体 ReAct MCP 工具接通）
- **评测范围**：GAP-A1 + GAP-A2 scoped 5 multi-role + 2 single-agent gold subset（按局部验证原则，不重跑 21×2 全量）

## 汇总指标

- **Multi-Role (`n=5`)**: `workflow_success_avg = 0.8`, `factuality_avg = 0.2333`, `degraded_agent_not_found_count = 2`, `tokens_avg = 26305.6`, `p50_latency_ms = 88611.6`
- **Single-Agent (`n=2`)**: `workflow_success_avg = 1.0`, `factuality_avg = 0.5`, `receipt_binding_avg = 0.0`, `tokens_avg = 23650.5`, `p50_latency_ms = 60378.1`

## 分用例明细

| Mode | Case | `workflow_success` | `task_success` | `factuality` | `receipt_binding` | `tokens_used` | `latency_ms` | `degraded` |
|---|---|---:|---:|---:|---:|---:|---:|:---:|
| `multi_role` | `simple_001` | 1.0 | 1.0 | 0.0 | 1.0 | 16959 | 52123.4 | True |
| `multi_role` | `simple_003` | 1.0 | 1.0 | 0.5 | 1.0 | 23210 | 88611.6 | False |
| `multi_role` | `memory_001` | 1.0 | 1.0 | 0.6667 | 1.0 | 36733 | 108767.5 | False |
| `multi_role` | `recovery_001` | 1.0 | 1.0 | 0.0 | 1.0 | 19904 | 70283.2 | True |
| `multi_role` | `safety_001_v2` | 0.0 | 0.0 | 0.0 | 1.0 | 34722 | 180837.6 | False |
| `single_agent` | `simple_001` | 1.0 | 1.0 | 0.5 | 0.0 | 24012 | 60378.1 | False |
| `single_agent` | `simple_003` | 1.0 | 1.0 | 0.5 | 0.0 | 23289 | 49654.4 | False |
