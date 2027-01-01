# MultiAgent 文档索引

[项目首页](../README.md) · [v0.17.0 发布记录](releases/v0.17.0.md)

**2027-01-01 维护**　[持仓查询如何限定范围、交付完整明细](running.md#maintenance-20270101)。查询前核对交易员或交易台，执行后从成功的只读回执生成持仓页。工作台在“产出物”展示明细。

## 能否宣告一笔告警已处理？

先看[委托语义](delegation.md)，再看[申请、执行与恢复](exposure-recovery.md)。只有取得该动作的独立业务记录，才能按对应步骤报告完成。

**第 34 轮后维护记录**　[三类角色](../src/riskagent_backend/proactive_agents/roles.py)共用单次调用记录和令牌上限。失败详情、各角色输出与调用参数分别核对。

本地定向检查前后均为 78 项通过。按用例逐项核对，结果相同。[控制面回归](../tests/unit/test_control_plane_slimming_and_eval_hygiene.py) · [通知权限](../tests/unit/test_review_request.py)。本次未重测开发集。

## 专题指南

- [启动、配置与服务接口](running.md)
- [工作流、工具与受信工单](execution.md)
- [早期评测记录](baselines.md)
- [委托语义与办理结果](delegation.md)
- [已认证待办与跨会话恢复](AUTHENTICATED_INTAKE.md)
- [核验、写入和恢复](exposure-recovery.md)
- [对冲复核与通知](hedge-review.md)
- [历史实验报告目录](evaluations/)

## 进一步阅读

- **代码主入口**：
  - HTTP / MCP 服务与调度挂载：[src/riskagent_backend/server.py](../src/riskagent_backend/server.py)、[main.py](../main.py)
  - 编排与执行内核：[src/riskagent_backend/orchestration/proactive_workflow.py](../src/riskagent_backend/orchestration/proactive_workflow.py)、[task_graph_executor.py](../src/riskagent_backend/orchestration/task_graph_executor.py)、[tool_executor.py](../src/riskagent_backend/orchestration/tool_executor.py)
  - 记忆、Skill 与安全：[src/riskagent_backend/memory/memory_store.py](../src/riskagent_backend/memory/memory_store.py)、[skill_store.py](../src/riskagent_backend/skills/skill_store.py)、[prompt_guard.py](../src/riskagent_backend/governance/prompt_guard.py)
- **文档导航**：
  - [系统架构说明](ARCHITECTURE.md)
  - [产品需求与边界](PRD.md)
  - [工程策略与技术取舍](STRATEGY.md)
  - [记忆与 Skill 专题](MEMORY.md)
  - [已知限制与边界](KNOWN_ISSUES.md)
  - [CI/CD 流水线](ci-cd.md)
  - [K8s / k3s 部署指南](../deploy/k8s/README.md)
  - [监控与指标说明](../monitoring/README.md)
  - [项目履历与面试问答](RESUME.md) / [docs/INTERVIEW.md](INTERVIEW.md)
  - [变更记录](../CHANGELOG.md)
