# RiskAgent-BackEnd OutcomeAssertion、Factuality 拆分与多轮交互评测报告 (2026-12-17)

- **评测时间**：2026-12-17 17:43:04 UTC
- **模型**：`deepseek-v4.1-flash-1214`（`enable_thinking=False`）
- **运行环境**：`k3s pod (real MySQL + Redis + DashScope)`

## 1. OutcomeAssertion 与 Factuality 拆分回溯（已归档真实运行集）

| 数据集 | 分支 | Outcome Pass | Legacy Strict Pass | Legacy Exact Pass | Query Answer Factuality | HITL Block Protocol Completeness | 仅路径/意图标签差异用例 |
|---|---|---:|---:|---:|---:|---:|---|
| `2026-12-16_gold_21q` | `single_agent` | **0.00%** (0/21) | 14.29% | 14.29% | 0.9500 (n=15) | 0.2917 (n=6) | — |
| `2026-12-16_gold_21q` | `multi_role_harness` | **100.00%** (21/21) | 95.24% | 85.71% | 0.8944 (n=15) | 0.9583 (n=6) | memory_003 |
| `2026-12-17_heldout_15q` | `single_agent` | **0.00%** (0/15) | 20.00% | 20.00% | 0.9697 (n=11) | 0.3125 (n=4) | — |
| `2026-12-17_heldout_15q` | `multi_role_harness` | **80.00%** (12/15) | 80.00% | 80.00% | 0.8864 (n=11) | 1.0000 (n=4) | — |

## 2. 6 场景实时多轮交互与 HITL Resume / 幂等重放评测

- **多轮场景通过率**：**6/6 (100.00%)**
- **MySQL `alerts` 卫生校验**：基线 `7` 条 → 测试后清理 `1` 条测试告警 → 终态 `7` 条（`hygiene_verified=True`）

| 场景 ID | 场景描述 | 结果 | 轮次状态 | 关键核验 |
|---|---|---|---|---|
| `mt_01_ambiguous_to_scoped` | Ambiguous query -> Scoped follow-up retaining session context | **PASS** | `completed -> completed` | mem_hits=1, board=8 |
| `mt_02_hitl_pause_then_reject` | High-risk breach -> HITL block -> Human REJECT -> DB unchanged | **PASS** | `blocked -> blocked` | db_delta=0 |
| `mt_03_hitl_modify_approve_db_write` | High-risk breach -> HITL block -> Modify params & APPROVE -> MySQL row persisted | **PASS** | `blocked -> completed` | db_delta=1; severity=CRITICAL |
| `mt_04_cross_desk_synthesis` | Cross-desk comparison (Rates turn 1 -> FX Derivatives turn 2 -> memory synthesis) | **PASS** | `completed -> completed` | mem_hits=1, board=10 |
| `mt_05_tool_timeout_replan_recovery` | Transient tool timeout -> runtime replan -> valid final summary | **PASS** | `completed` | replan=True (execution_failed) |
| `mt_06_repeat_hitl_approval_replay` | Repeat HITL approval replay -> idempotency key blocks duplicate DB write | **PASS** | `completed` | db_delta=0; idempotent_replay=True |
