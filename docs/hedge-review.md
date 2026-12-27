# 对冲后的超限复核

交易员说已经对冲，风险系统仍然超限。分析师要分别回答三件事。原来的收盘报告需要更正吗？现在能看到的最新一期风险是多少？下一步该向谁核对什么？

## 收盘和后续观察分开看

假设同一账簿 15:00 的净 Delta 为 +560，限额 500，后续观察为 +490。以下是两种互斥的合成历史。

| 证据 | 收盘处理 | 后续跟进 |
|---|---|---|
| 14:28 成交，15:06 才入账，15:20 上游正式更正原报告 | 保留初报，另记更正版 | 检查入账延迟 |
| 15:04 成交 | 原收盘超限仍成立 | 核实处置效果 |

如果只有成交、没有上游更正版，先保留初报待查。不能把交易员口述的数值再加到风险清单上。若最新观察是 15:02，第二种历史中这份观察早于成交，无法证明该笔对冲奏效。即便清单包含该笔对冲，也要区分它的有符号 Delta 变化与其他持仓的变化。

## 服务端接入

使用 [review_hedge](../src/riskagent_backend/orchestration/hedge_review.py) 独立处理已认证的只读核查工单。调用方绑定两个服务回调。模型可提出待核问题，不能提供工单、授予权限、回填事实或执行销警。

- `resolve()` 每次向认证及工单服务核实身份、唯一分派、权限版本和有效期。无权或歧义时返回 `None`。有权时返回 `HedgeAssignment`，包含原 `WorkOrder`、案件编号、交易台、账簿、标的、币种、收盘截止、观察时点、发布者、初报编号、权限版本和过期时间。过期时间使用 Unix 秒。交易日使用工单约定时区的收盘日期。
- `read()` 使用同一授权范围绑定的 RiskData `HedgeSource`，按指定读者和发布版本读取一份核查结果。原件由可信服务发布，禁止把聊天内容或外部 JSON 直接包装成该回调。原始事件排序、有效性、敞口计算及变动分解由 RiskData 完成。

```python
from riskagent_backend.orchestration.hedge_review import review_hedge

review = review_hedge(resolve=load_current_assignment, read=bound_hedge_source)
```

核查入口先认证，再取证。交付前重读全部事实并复核授权。初报未超限、权限变更、来源失效、证据矛盾或版本中途变化时返回 `blocked`，不返回事实。该过程依赖可信宿主并且没有跨服务原子性保证。

## 拆单成交及作废

授权服务指定核查对象。单笔成交沿用 `HedgeAssignment.order_id=None` 和 `risk.hedge.v1`。拆单核查要求分派中的 `order_id` 与 `risk.hedge.v2` 返回的 `split.order_id` 完全相同。工单和交易委托分别标识跟踪事项和被核查的交易指令。相同工单下换一笔委托，跟踪号随之改变。中途改派、缺少委托号或尝试切换版本都会阻止交付。

示例中收盘净 Delta 为 +560，限额为 500，其他持仓保持不变。收盘后两笔成交使风险降到 +490。第二笔随后被作废，RiskData 根据有效成交算出预期值 +530。旧报告仍显示 +490，此时 `current` 为空，不能沿用旧的限额内结论。等到独立报告与有效成交完全相符，才建议升级这次超限。作废只针对已确认的那笔成交。

| RiskData 核对状态 | 编排器的跟进建议 |
|---|---|
| `no_events`、`missing_fill`、`sequence_gap`、`report_ahead` | `request_events`，追查缺失的事件。撤销先到时，原成交仍待核 |
| `stale_report`、`no_report` | `request_snapshot`，等候覆盖最新事件的报告 |
| `mismatch` | `reconcile_snapshot`，核对持仓明细和报告的差异 |
| `matched` | `check_residual`，检查正式报告中的剩余敞口 |

只有 `matched` 可引用当前正式报告。其他拆单状态均为 `current_status=unknown`、`current_action=await_reconciliation`，暂停风险判断。只按 `follow_up` 指明的缺口补证。例如报告领先时应补交易回报，重复索取相同报告无法查清风险。核查入口不接收原始事件，不自行计数成交或重算敞口，没有自动唤醒、交易作废和销警权限。

## 读懂输出

- `status=reviewed` 表示这次证据核查完成。`closed=False`、`receipts=[]`，不会修改预警、提额、审批或下单。
- `close_action` 指定保留初报、继续调查或另记正式更正。保留或更正的报告是否超限见 `fact.close.breached`。
- `current_action` 只针对独立的后续截面。单笔缺报告则请求补充，拆单未对账则待核。确认超限则建议升级，限额内则记录此次观察。不能据此证明风险已恢复或已批准。单笔核查的 `fact.bridge` 记录该截面是否纳入相关持仓及各项有符号变化，无法比较时为空。
- `follow_up` 指定仍需核实的事项。下表列出单笔核查的建议，故障责任和市场原因仍需单独核实。

| 事实标签 | 跟进事项 |
|---|---|
| `unverified` | 向交易台索取成交编号和确认依据 |
| `missing_booking` | 向中台核对账簿和入账记录。截至观察时点还没看见，不能断言从未入账 |
| `late_booking` | 查明收盘前或截止时成交、截止后才入账的原因 |
| `late_arrival` | 截止前或截止时已入账，记录晚于初报可见，核查数据传递延迟 |
| `snapshot_omission` | 初报发布时已有入账证据，核对风险清单为何未覆盖 |
| `post_cutoff` | 截止后成交，保留收盘结论并核实后续处置 |
| `already_included` | 初报已含相关持仓，核查剩余敞口，避免重复抵消 |

重复交接可按服务范围内的 `tracking_id` 归并同一工单步骤和案件。`version_id` 随观察时点或证据版本改变。两者都没有授权能力。该入口不新建队列、不写跟踪表，持久化由已有工单系统负责。

在本仓运行 `PYTHONPATH=src:. python -m pytest -o addopts= -q tests/unit/test_hedge_review.py` 可复核合成输入和授权切换，不使用模型与生产系统。
