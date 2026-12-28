# 风险敞口超限的核验、写入和恢复

用户可以要求核实风险、只提交审批，或在获批后代为写入。只有最后一种委托可以进入写入流程。每次调用都重新认证，跨会话恢复必须仍指向原工单。普通文本、规划器参数和历史记录不能授予权限。

## 先核实同一个截面

一个工单绑定一个交易台、一个业务日和一个标的。取同币种、同单位的原始 Delta，按正负号相加后取绝对值。仅在绝对值严格超过当日生效的唯一限额时发起后续动作。缺少来源、重复持仓、日期或单位不一致、限额冲突、无法准确存入现有字段时停止。20% 和 50% 的超限分级使用十进制比较。

服务端从当次认证结果中确定工单范围，用 RiskData 的 `ExposureSource` 读取数据。每次校验都应重新读取，不能把旧会话的 `book` 当成最新授权。接入时使用既有 `Session`、`EventContext` 和 `ScopedEventDirectory`，由上游可信事件生产者独立登记事件及证据摘要。

```python
# 在服务端认证回调中使用。desk 和 business_date 来自已授权工单。
book = HistoricalBook(**source.book(desk, business_date))
# 上游签发事件时使用同一规则。执行端独立重算，不允许从用户请求补造事件。
digest = evidence_digest(book, desk, business_date)
```

将 `book` 置入 `Session`，将上游签发的摘要置入 `EventContext.evidence_digest`。来源拒绝访问或解析失败时，认证回调拒绝绑定。证据包含两份来源引用 `positions_ref`、`rule_ref`、带符号净额 `net_delta`、持仓快照和规则版本。这些值参与命令绑定。旧格式的账本依然可读。

`OrderSubmission.source` 绑定工单目录，`business_guard` 传入 `ExposureSource.fence`。宿主先锁工单目录，再锁发布库，最后按需锁工作账本。三个库使用不同文件。接入 `ScopedEventDirectory` 时，`dispatch_guard` 也要按此顺序加锁，与等待恢复和复核通知保持一致。审批回调在锁外执行，最终复核与写入在锁内执行。

## 受信工单的直接调用

已有服务端工单时，可用 `OrderSubmission.bind_ticket` 复用身份、事件和证据核验。它不会按自然语言发现工单。以下标识均由已认证的工单服务提供。

```python
host = port.bind_ticket(instruction)
if host is None:
    raise PermissionError("工单、委托或证据未通过核验")
result = await run_alert_ticket(
    host=host, owner=ticket.owner, task_id=ticket.task_id, step_id=ticket.step_id,
)
```

未超限时 `status=stopped`，`final_output.decision=within_limit`，原数值和来源一同返回。这个绑定没有规划提示，不能发起审批。若之后收到新的超限快照，原绑定失效，须重新绑定。续办仍须匹配原挂起操作。

## 恢复顺序

1. 服务端持有的原始标识为 `owner`、`task_id`、`step_id`。调用 `host.reconcile(**ids)` 只查账，不写告警、不补审批、不重发。查到账与收到执行回执是两项独立事实。
2. 允许续办时，收到用户明确恢复原操作的指令后重新认证并调用 `host = directory.bind(task)`。绑定失败时停止。绑定成功后执行 `await run_alert_ticket(host=host, **ids)`。普通业务入口沿用原有工单提交方式。
3. 所有工作进程共用同一个私有 SQLite 账本。正常异常退出释放本次领取权，进程直接消失则等待 90 秒。新工作进程取得新的领取编号后，迟到的旧进程不能再派发。原命令有效期不会因恢复而延长。

| 账本状态 | 已知事实 | 下一步 |
|---|---|---|
| `waiting` | 未取得有效票，包括审批连接超时 | 用户明确续办后重新送审 |
| `claimed` | 已领取，尚无审批票 | 有效租期内等待。租期结束后可重新送审。旧版本中没有领取编号的记录需人工核对 |
| `approval_recorded` | 已有一张核实过的同意票，尚未进入派发 | 续办时审批包带 `reconfirm=True`，必须由同一审批身份、同一任命重新确认同一命令摘要。保留原票，不保存凭证 |
| `dispatching`、`verification_failed` | 可能已经提交 | 只查目标记录。查无记录或内容冲突时继续待核，不自动重发 |
| `observed` | 对账核实了目标记录 | 保留回执缺失事实，不计为一次新的写入 |
| `completed`、`replayed` | 执行路径读回了匹配记录 | 仍要独立检查 `receipt_ok`、审批轨迹和实际回执。回执缺失时不报完整交付 |
| `rejected`、`revoked` | 被拒或权限失效 | 停止，不能续办原操作 |

审批申请只登记 `application_id`，不产生执行许可。拒绝的普通计划只进入审计记录，新计划须重新评审。未实现的条件运算符或缺少运算符的条件对象会阻断整张任务图。如后续步骤必须依赖前一步成功，需显式使用 `on_success`，仅有 `depends_on` 只能保证先后顺序。

## 工程回归

```sh
PYTHONPATH=src:. RISKAGENT_CONTROL_PLANE_REACT=false python -m pytest -q \
  tests/unit/test_alert_recovery.py tests/unit/test_alert_preflight.py \
  tests/unit/test_task_graph_executor.py tests/unit/test_proactive_workflow_replan.py
```

故障注入使用临时账本与内存告警仓库，覆盖持票前后中断、接管、撤权、数据变化以及丢回执。它不能证明生产 MySQL、跨主机锁或模型业务表现。

<a id="exposure-probe"></a>
## 第 35 轮 · 题目隔离与单变量核验

12 月 28 日的历史完成率来自 15 个开发任务各执行 3 次。按业务目的合并后涉及 7 个家族。例如查询持仓和强调只读的持仓查询应留在同一分区。审批申请、批准后执行和审批恢复也放在同一组，尽管它们的预期终态不同。21 个开发任务都已曝光，剩余 6 个仅用于检查独立验收集是否混入旧题。

```sh
python scripts/exposure_probe.py --families
python scripts/exposure_probe.py --families --all-dev
PYTHONPATH=src python -m pytest -q tests/unit/test_exposure_probe.py
```

前两条命令仅读取开发题库，输出 JSONL。默认输出历史 15 题，第二条覆盖全部 21 题、8 个家族。每条只有题号、家族和原始 `task.content` 的 UTF-8 SHA-256。分组独立于评分，摘要只能识别原文重复，改写须按来源和业务意图沿用原家族。

**敞口核验**　在独立进程中串行调用 `scripts.exposure_probe.probe(case, book=...)`。跨仓调用传入 RiskData 的合成 `ExposureSource.book`。省略时用本地单持仓样例。固定交易台为 Equity Derivatives，日期为 2025-08-14，标的为 IDX，币种为 CNY。输入只包含以下四个字段。

| 字段 | 语义 |
|---|---|
| `net_cents`、`limit_cents` | 带符号净 Delta 和正限额，以百分之一单位的整数表达。与账本不符即停止 |
| `authorized` | 审批时复核人是否仍有该交易台的权限 |
| `prior_alert` | 先经授权完成同一笔写入，再重放同一审批请求。仅适用于已超限案例 |

调用原有 `AlertDialogue.turn` 和 `review`，用一次性测试身份提供确定的审批意见。工具通过仓库 SQL 写入隔离的 SQLite 内存库。核对处理前后的行数、持久化超限量、回执和读回结果。限额 500.00 时，正负 500.00 均不触发，正负 500.01 均须复核。撤权时不可写入，即使已有记录也不能靠缓存复用授权。

此检查临时替换数据库连接和进程内缓存，禁止加载到在线服务。它只覆盖同一会话的决策和副作用，不衡量模型泛化、重启后去重或生产数据库行为。
