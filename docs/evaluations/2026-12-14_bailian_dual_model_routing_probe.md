# RiskAgent-BackEnd RED-06 双模型路由与防空输出实测探针 (2026-12-14)

- **评测时间**：2026-12-14 19:27:32 CST
- **主模型 / 轻量模型**：`deepseek-v4-pro` / `deepseek-v4.1-flash`（轻量阶段传 `enable_thinking=False`）

| Probe | Agent / Stage | Routed Model | Non-Empty | Duration (s) | Completion / Reasoning Tokens |
|---|---|---|:---:|---:|---:|
| `fast_critic` | `critic` / `critic` | `deepseek-v4.1-flash` | True | 0.65 | 7 / 0 |
| `fast_intent` | `intent` / `intent` | `deepseek-v4.1-flash` | True | 0.85 | 37 / 0 |
| `pro_orchestrator` | `orchestrator` / `final_answer` | `deepseek-v4-pro` | True | 8.83 | 280 / 249 |
| `pro_synthesis` | `analyst` / `final_answer` | `deepseek-v4.1-flash` | True | 15.36 | 58 / 0 |
