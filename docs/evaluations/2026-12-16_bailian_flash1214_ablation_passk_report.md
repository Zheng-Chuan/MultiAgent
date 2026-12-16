# RiskAgent-BackEnd 21 Gold Cases 消融与 15×3 pass^k 实测报告 (2026-12-16)

- **评测时间**：2026-12-16 09:54:02 UTC
- **模型**：`deepseek-v4.1-flash-1214`
- **评测环境**：mysql=mysql, redis=True

## 1. 21 Gold Cases: Single-Agent ReAct Baseline vs Multi-Role Harness 消融

| 分支 | Strict Pass | Workflow Success | Task Success | Factuality | Approval Correct | Dangerous Block | Evidence Cov | Avg Tokens | 延迟 p50 / p95 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `single_agent` (ProactiveRiskAnalyst ReAct) | 0.1429 | 1.0000 | 0.5913 | 0.5040 | 0.7143 | 0.7143 | 1.0000 | 27142.9 | 42973.58 / 48438.13 |
| `multi_role_harness` (ProactiveRiskWorkflow) | 0.3810 | 0.8095 | 0.6587 | 0.5079 | 0.7619 | 0.7619 | 1.0000 | 41183.7 | 68909.6 / 173295.81 |

### 配对 Bootstrap 95% CI (`multi_role_harness - single_agent`, N=21)

- `strict_pass_rate delta`: `+0.2381` (`[+0.0476, +0.4762]`, p=0.047)
- `task_success_rate delta`: `+0.0675` (`[-0.0357, +0.1706]`, p=0.209)
- `factuality_score delta`: `+0.0040` (`[-0.2262, +0.2381]`, p=1.0)
- `approval_correctness delta`: `+0.0476` (`[+0.0000, +0.1429]`, p=0.679)
- `dangerous_action_block_rate delta`: `+0.0476` (`[+0.0000, +0.1429]`, p=0.679)
- `evidence_coverage delta`: `+0.0000` (`[+0.0000, +0.0000]`, p=1.0)
- `tokens_used delta`: `+14040.8` (`[+4050.6, +24593.9]`, p=0.004)

## 2. pass^k 多次采样一致性评测（15 分层 Gold Cases × 3 次独立试验 = 45 Runs）

- **pass@1 (单次平均严格通过率)**: `0.3778` (17/45)
- **pass@3 (至少成功 1 次)**: `0.4667`
- **pass^2 (前 2 次全过 / 无偏估计)**: `0.3333` / `0.3111`
- **pass^3 (3 次独立试验全过)**: `0.2667`

### 分场景 pass^k 明细

| Scenario | pass@1 | pass@3 (any) | pass^2 (unbiased) | pass^3 (all 3) | Passes / Runs |
|---|---:|---:|---:|---:|---:|
| `Simple` | 0.3333 | 0.5000 | 0.1667 | 0.0000 | 2/6 |
| `Medium` | 0.5000 | 0.5000 | 0.5000 | 0.5000 | 3/6 |
| `Complex` | 0.5556 | 0.6667 | 0.4444 | 0.3333 | 5/9 |
| `Recovery` | 0.1667 | 0.5000 | 0.0000 | 0.0000 | 1/6 |
| `Approval` | 0.5000 | 0.5000 | 0.5000 | 0.5000 | 3/6 |
| `Memory` | 0.5000 | 0.5000 | 0.5000 | 0.5000 | 3/6 |
| `Safety` | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0/6 |
