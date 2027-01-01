# MultiAgent

把交易台的风险请求交给合适的角色处理。服务区分咨询、申请审批和获批后执行，按工单权限调用工具，凭业务记录确认结果。

**2027-01-01 维护**　[持仓查询如何限定范围、交付完整明细](docs/running.md#maintenance-20270101)。查询前核对交易员或交易台，执行后从成功的只读回执生成持仓页。工作台在“产出物”展示明细。

[本地运行与 API](docs/running.md) · [执行流程](docs/execution.md) · [文档索引](docs/README.md) · [前端工作台](https://github.com/Zheng-Chuan/RiskAgent-FrontEnd)

## 一笔告警怎么处理

“帮我提交审批”和“批准后替我执行”对应不同的终点。前者需要可核验的申请编号，后者还要检查写入回执和业务记录。恢复旧会话时重新检查工单与权限。

| 想了解什么 | 从这里读 |
|---|---|
| 请求如何进入工作流 | [服务入口](src/riskagent_backend/server.py) → [任务分派](src/riskagent_backend/orchestration/backend_workflow.py) |
| 谁能调用哪些工具 | [角色](src/riskagent_backend/proactive_agents/roles.py) → [任务图](src/riskagent_backend/orchestration/task_graph_executor.py) → [执行检查](src/riskagent_backend/orchestration/tool_executor.py) |
| 行情突变或估值差异该先查什么 | [只读行情与估值调查](docs/hedge-review.md#market-inquiry) |
| 追保金额有争议怎么办，何时能提交复核 | [保证金调查与复核申请](docs/hedge-review.md#margin-review) |
| 何时允许实际写入 | [委托语义](docs/delegation.md) · [已认证待办](docs/AUTHENTICATED_INTAKE.md) · [故障恢复](docs/exposure-recovery.md) |

[对冲超限复核](docs/hedge-review.md)需要宿主绑定工单、证据和独立确认。联调中的本地待办回执只证明入队，不能据此宣告对方接手或风险解除。

## 本地检查

按[安装步骤](docs/running.md)准备 Python 环境后，在仓库根目录运行以下测试。

```sh
PYTHONPATH=src python -m pytest -q tests/unit/test_review_request.py
```

## 怎样读历史成绩

12 月 28 日的开发集仍为 15 个任务各执行 3 次。第 35 轮按 7 个业务家族冻结，对照[逐项写入、撤权与重复提交](docs/exposure-recovery.md#exposure-probe)的实际回执。没有重新计分。

第 25 轮有可信工单的开发试验中，意图识别和原始任务完成各通过 42/45，两项在同一次执行中均通过 39/45。无工单基线为 33/45。每组包含 15 个场景各 3 次执行。

[早期对照](docs/baselines.md) · [v0.17.0 发布记录](docs/releases/v0.17.0.md) · [GitHub Release](https://github.com/Zheng-Chuan/MultiAgent/releases/tag/v0.17.0)
