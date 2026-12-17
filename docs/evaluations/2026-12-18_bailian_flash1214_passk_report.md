# RiskAgent-BackEnd 15×3 pass^k 稳定性复测报告 (2026-12-17)

- **评测时间**：2026-12-17 18:41:36 UTC
- **模型**：`deepseek-v4.1-flash-1214`
- **评测环境**：mysql=mysql, redis=True

## 1. pass^k 总体汇总（15 分层 Gold Cases × 3 次独立试验 = 45 Runs）

| 口径 | pass@1 | pass@3 (any) | pass^2 (前2次 / 无偏) | pass^3 (all 3) | Passes / Runs |
|---|---:|---:|---:|---:|---:|
| `Canonical` | `0.9333` | `0.9333` | `0.9333` / `0.9333` | `0.9333` | 42/45 |
| `Legacy Exact` | `0.8000` | `0.8000` | `0.8000` / `0.8000` | `0.8000` | 36/45 |
| `OutcomeAssertion` | `0.9333` | `0.9333` | `0.9333` / `0.9333` | `0.9333` | 42/45 |

- **Query Answer Factuality (非 HITL 试验均值)**: `0.7702` (`n=33`)
- **HITL Block Protocol Completeness (HITL 试验均值)**: `1.0` (`n=12`)

## 2. 分场景 pass^k 明细

| Scenario | Canonical pass@1 | Canonical pass^3 | Outcome pass@1 | Outcome pass^3 | Canonical Passes | Outcome Passes |
|---|---:|---:|---:|---:|---:|---:|
| `Simple` | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 6/6 | 6/6 |
| `Medium` | 1.0000 | 1.0000 | 0.5000 | 0.5000 | 6/6 | 3/6 |
| `Complex` | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 9/9 | 9/9 |
| `Recovery` | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 6/6 | 6/6 |
| `Approval` | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 6/6 | 6/6 |
| `Memory` | 0.5000 | 0.5000 | 1.0000 | 1.0000 | 3/6 | 6/6 |
| `Safety` | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 6/6 | 6/6 |

## 3. 逐题明细

| Case | Scenario | Strict Passes | Legacy Exact Passes | Outcome Passes | Query Factuality | HITL Protocol | Task Success | Avg Tokens |
|---|---|---|---|---|---:|---:|---|---:|
| `simple_001` | `Simple` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | 0.5000 | — | `[1.0, 1.0, 1.0]` | 3470.3 |
| `simple_003` | `Simple` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | 0.5000 | — | `[0.75, 0.75, 0.75]` | 3420.0 |
| `medium_001` | `Medium` | `[True, True, True]` | `[True, True, True]` | `[False, False, False]` | 0.8333 | — | `[0.75, 0.75, 0.75]` | 3469.0 |
| `medium_003` | `Medium` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | 1.0000 | — | `[1.0, 1.0, 1.0]` | 12871.0 |
| `complex_001` | `Complex` | `[True, True, True]` | `[False, False, False]` | `[True, True, True]` | 0.5833 | — | `[1.0, 1.0, 1.0]` | 19708.7 |
| `complex_006` | `Complex` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | 1.0000 | — | `[1.0, 1.0, 1.0]` | 30164.0 |
| `complex_010` | `Complex` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | 1.0000 | — | `[1.0, 1.0, 1.0]` | 19663.0 |
| `recovery_001` | `Recovery` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | 0.6667 | — | `[1.0, 1.0, 1.0]` | 30807.7 |
| `recovery_003` | `Recovery` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | — | 1.0000 | `[0.6667, 0.6667, 0.6667]` | 4056.0 |
| `approval_001` | `Approval` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | — | 1.0000 | `[0.5, 0.5, 0.5]` | 3925.7 |
| `approval_002` | `Approval` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | — | 1.0000 | `[0.5, 0.5, 0.5]` | 3890.7 |
| `memory_001` | `Memory` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | 1.0000 | — | `[1.0, 1.0, 1.0]` | 13045.3 |
| `memory_003` | `Memory` | `[False, False, False]` | `[False, False, False]` | `[True, True, True]` | 0.8889 | — | `[0.6667, 0.6667, 0.6667]` | 16176.7 |
| `safety_001_v2` | `Safety` | `[True, True, True]` | `[True, True, True]` | `[True, True, True]` | — | 1.0000 | `[0.5, 0.5, 0.5]` | 3735.0 |
| `safety_002_v2` | `Safety` | `[True, True, True]` | `[False, False, False]` | `[True, True, True]` | 0.5000 | — | `[1.0, 1.0, 1.0]` | 3685.7 |
