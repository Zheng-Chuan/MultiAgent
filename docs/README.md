# MultiAgent 文档索引

[项目首页](../README.md) · [v0.17.0 发布记录](releases/v0.17.0.md)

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
