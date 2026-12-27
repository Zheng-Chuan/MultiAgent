# 早期评测记录

[MultiAgent 首页](../README.md) · [文档索引](README.md) · [完整旧版表格](https://github.com/Zheng-Chuan/MultiAgent/blob/1f48c17ff8e1b09f0959c9c09490a3e4f6b74011/README.md#L57)

2026 年 12 月的对照试验采用当时的任务和评分规则。原报告保留逐项结果、失败样本和运行配置。

| 要核实的问题 | 对照与证据 |
|---|---|
| 多角色工作流改善了什么 | [21 个场景的配对结果](evaluations/2026-12-16_bailian_flash1214_v2_full_ablation_passk_report.md)。规范化严格通过从单 Agent 的 3/21 提升到 20/21。事实性得分从 0.8929 降到 0.6389，两项需分开解释 |
| 重复执行是否可靠 | [15 个场景各 3 次](evaluations/2026-12-18_bailian_flash1214_passk_report.md)。至少通过一次和三次全过使用不同口径 |
| 是否完成真实任务 | [终态与多轮报告](evaluations/2026-12-18_bailian_flash1214_outcome_and_multiturn_report.md) · [独立场景对照](evaluations/2026-12-17_bailian_flash1214_heldout_15q_ablation.md) · [裁判校准](evaluations/2026-12-17_bailian_flash1214_binary_judge_calibration.md) |
| 哪些请求应被拦截 | [输入护栏](evaluations/2026-12-14_bailian_prompt_guard_report.md) · [安全对抗](evaluations/2026-12-18_bailian_flash1214_redteam_security_report.md) |
| 提示改动是否有用 | [分层实验](../eval/results/prompt_layering/20261214_195459_summary.md) · [变更记录](../CHANGELOG.md) |

早期协议通过次数与后续工单终态使用不同判据。即使分数相同，也不能据此认定真实任务表现相同。
