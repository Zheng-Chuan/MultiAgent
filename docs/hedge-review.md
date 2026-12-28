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

## 分析师离开后如何等到下一份报告

[HedgeDesk](../src/riskagent_backend/orchestration/hedge_wait.py) 仅用于已分派的拆单核查。上面的 `review_hedge` 仍是只读判断。宿主显式启用持久办理后，才会登记等待记录和本地复核待办。不会交易、销警、代替审批人决策或修改限额。

### 接入约定

由认证宿主构造 `HedgeDesk(db, session_id, resolve, authority_fence, feed)`。`session_id` 属于当前已认证用户或后台工作进程。宿主负责核实会话归属。`resolve()` 每次返回真实分派及其当前授权代次，失效时返回空。`WorkOrder.owner` 是稳定的业务队列归属方，`subject` 是办理人。浏览器会话号、提问和记忆都不作为工单身份。单次办理中，观察时刻和授权有效期必须由宿主固定，改变后请重新取得授权快照。

- `authority_fence` 应接入可信工单服务的撤权写锁。`feed` 对应 RiskData 的 `HedgeFeed`，绑定读者、发布者和工单。目录、发布库和本地工作库各用独立 SQLite 文件，按该顺序取得短时写锁。所有相关写方需遵循同一约定。等待、模型处理和网络请求期间不持锁。
- `start(deadline=...)` 从可信服务接收整数 Unix 秒截止时间。已有工单不会被重复登记或延长。新会话 / 进程启动时先 `recover()`，由重新认证的唯一分派定位已有任务。它没有创建权。按当前分派生成的跟踪号同时绑定业务工单、步骤与交易委托。
- `await desk.wait(tracking_id, changed=signal)` 首先补查待办。宿主在发布提交后设置该工单的 `asyncio.Event`。通知只负责唤醒，不带授权或指令。没有通知时默认每 30 秒补查一次，并在截止时间复核。也可直接 `wake(tracking_id)`。异步等待不跨进程保存，重启时宿主重新安排等待。没有后台常驻服务。
- `reader_grant(tracking_id)` 只针对当前已复核的版本返回受限授权。问答服务用自己的读取身份取原件，并在每次答复重新绑定。换人、失效、新版本尚未核查、派发待对账或委托不符时，不得借旧会话披露结果。

### 恢复原则

| 持久状态 | 可以确认的事实 | 恢复行为 |
|---|---|---|
| `waiting` | 已保存工单范围摘要、证据引用、观察时点、待补项和截止时间。没有正式待办 | 新证据到达后执行原有只读核查。若到期仍缺证，只转人工复核 |
| `settling` | 同一事务内提交派发记录及唯一的本地收件箱待办，尚未读回回执 | 只查账。收件箱暂时没有对应项则保留未决，禁止换号重发。记录冲突则停止 |
| `delivered` | 已按跟踪号、命令号、证据版本、动作与回执核对实际待办 | 重复唤醒返回同一份回执。它证明本次待办交付，不能据此声称风险解除 |

`blocked` 是对当前调用的拒绝，不覆盖原有工单，也不能推断先前操作未执行。撤权后权限代次变化，原工单不能凭旧授权续办。先提交后撤权的待办保留，须由获准人员核查。

一次核查止于一份确认报告或一次超时转交。后续独立风险事件使用新的受信任务或步骤。生产跨服务恰好一次交付、服务启动时的批量调度和外部审批系统均不在本地事务保证内。复现见 `tests/unit/test_hedge_wait.py` 及 RiskEval 的 `examples/joint/wake_contract.py`。

## 数字相同的超限怎样追查

`inquire_hedge` 只接受当前仍超限的已分派工单。它复用 `review_hedge` 的收盘核验和最新观察。宿主绑定的 `resolve`、`read` 和独立补证发布者由服务端提供，用户问题只用于检查范围和排列材料。示例使用装有五仓依赖的宿主，分解释器联调见 RiskEval 的 `examples/joint/inquiry_contract.py`。

```python
from functools import partial
from inquiry import EvidenceSource, assess
from riskagent_agenticrag.tools.inquiry import EvidenceSession
from riskknowledgegraph_graphrag.inquiry import investigate
from riskagent_backend.orchestration.hedge_inquiry import inquire_hedge

investigation = inquire_hedge(
    resolve=resolve_assignment, read=operations_ledger,
    open_session=partial(EvidenceSession,
                         read=EvidenceSource(reader_ledger, audit_publisher),
                         publisher=audit_publisher),
    investigate=investigate, assess=assess, question=question, budget=3,
)
```

- 两个读者各自使用获授权的身份，核对同一台账版本和观察时点。默认按已知事实和固定顺序查询。若为当前请求启用模型，宿主可传入 `partial(investigate, agent=approved_client)`，只在可选方向多于一个时使用。外发问句须符合数据授权范围。
- 最多查询成交、委托、持仓三个不同主题。每次补证都重新核对分派和主单，交付时比对查询顺序、原件、缺失项和程序复算结果。`version_id` 标识主单观察。补证可独立换版，复核时必须另存 `report.cards` 的版本与摘要，不能只按主单号复用旧解释。
- 宿主独立核对报告、证据卡和每项归因。按已核实的字段检查完整正文，包括反事实中的“移除此项后”和真实风险的区别。正文被替换、追加销警结论或改写数字时返回 `blocked`。调整受控模板时应同时核对两端实现和[故障注入测试](../tests/unit/test_hedge_inquiry.py)。
- `investigated` 表示只读调查已执行。`report.stop` 为 `budget` 时还有未查材料，为 `missing` 时已查完但仍缺证，为 `complete` 时四个假设均可判定。三者都不触发审批、待办写入或销警。`blocked` 不带工单材料，`not_applicable` 表示当前没有已核实的持续超限。

一笔原委托 150、累计成交 150 且无作废的工单，仍可能超出 59.50。先看原仓加完整委托能否回到限额内，再查偏差，避免把委托规模问题归到执行环节。

## 更正发布后，旧回答还能用吗？

以 R8 为例。风险报告和成交流水没有变化，但审核通过的持仓明细更正了旧输入下的估值。原先支持“重估加重超限”的材料失效，现在应引用“其他持仓数量变化”。同日其他交易台的工单仍按各自已核准的材料回答。

在宿主绑定的受控纠错目录中，把回答缓存当作一个独立读取方。用 RiskData 的 `CorrectionView` 按文档增量更新，确保只接受已审核、原始证据仍有效的修订。缓存只保存单行确认事实与确定性中文解释，发布序号、内容摘要和读取主体由投影绑定。缓存不保存授权，不接收任意回复或工具指令。

```python
from functools import partial
from riskagent_backend.orchestration.knowledge_delivery import (
    build_cache, deliver_correction, read_cache,
)

# 索引工作进程处理当前读者有权读取的发布事件。
cache_view.sync(build_cache)

# 请求进程使用服务端预先绑定的授权、登记簿和四个只读函数。
result = deliver_correction(
    resolve=resolve_assignment,
    current=read_current_review,
    readers={
        "vector": read_vector_for_actor,
        "graph": read_graph_for_actor,
        "wiki": read_wiki_for_actor,
        "cache": partial(read_cache, cache_view),
    },
)
```

`resolve_assignment()` 获取当前 `HedgeAssignment`。`read_current_review()` 必须按这一分派从 RiskData 读取最新有效修订，将分派的观察时点作为 `as_of` 传给 `corrections.current`，验证审核、适用期、证据来源及对应的风险截面。不得由聊天请求直接传入登记结果。每个只读函数都接收同一版本记录的独立副本，实际检查相应存储后返回该版本记录及其 `kind`。绑定函数属于可信宿主代码。

1. 先校验读者、工单、业务日、交易台、账簿、标的和币种，再进入四个读取方。每次读取前复核权限和授权代次。
2. 四份结果都要与已审核原件的版本、内容摘要、行和证据摘要完全相同。换版、缺项、旧缓存、撤回、越权、额外指令或中途修改参数时，只返回 `blocked` 和只读标记。回滚重新发布旧内容时必须使用新版本，不能沿用旧缓存。
3. 交付前再查一次最新发布和当前分派。`delivered` 返回带 `[correction]` 引用的确定性说明与对应 `pin`。它只能说明此次核准的超限原因，没有销警、执行或派发权限。

四路可以分别更新。任一路尚未追上时暂停该回答，因此可能短时不可用。这里保证的是读取时的一致性检查，不提供跨库原子写入，也不能追回已经交给客户端的旧回复。验证见 `tests/unit/test_knowledge_delivery.py`。

<a id="read-by-purpose"></a>
## 已经复核过的结论，什么时候要重新查证？

交易台只想看更正后的原因，已获准且版本一致的缓存足以回答。分析师需要复核推理链时，还要拿到原行位置、关系方向和 Wiki 引用。两者都须确认这条结论对应的风险报告仍是该工单在观察时点的有效报告。

宿主对 `investigate` 步骤调用 `deliver_assigned`。它从可信工单服务读取 `CorrectionRequest(document, purpose)`。用途是工单约定的交付物，聊天文字和模型建议不能选择读者、索引或权限。服务端根据用途决定查询顺序。

| 工单用途 | 实际读取顺序 | 结论之外需核实的内容 |
|---|---|---|
| `summary` 查看结论 | 缓存 | 已核准的单行事实及其固定回答 |
| `evidence` 定位原件 | 向量 | 原行位置、证据摘要和归因 |
| `relationship` 确认关系 | 图谱 | 关系方向、两端实体和原行位置 |
| `explanation` 查看解释 | Wiki → 图谱 | 有引用的摘要与对应的有向关系 |
| `investigation` 复核归因 | 向量 → 图谱 → Wiki | 以上三类证据 |
| `audit` 核对全部副本 | 向量 → 图谱 → Wiki → 缓存 | 三类证据与缓存回答一致 |

```python
from functools import partial
from corrections import ready
from riskagent_backend.orchestration.knowledge_delivery import deliver_assigned

result = deliver_assigned(
    resolve=resolve_assignment,
    request_for=lookup_authenticated_request,
    ready=partial(ready, registry),
    pipeline="r32-v1",
    readers={
        "cache": partial(read_cache, cache_view),
        "vector": read_vector_evidence_for_actor,
        "graph": read_graph_evidence_for_actor,
        "wiki": read_wiki_evidence_for_actor,
    },
)
```

- 读者和处理版本由宿主在请求期间固定。向量、关系和页面分别绑定 `read_vector_evidence`、`read_graph_evidence`、`read_wiki_evidence`。宿主按分派传递身份、观察时间、台账发布方、工单号、模拟标记、初报、截止时间和交易委托号。RiskData 的 `ready` 同时校验原件、权限、报告截面和四路发布记录。旧的 `current` 缺少这些检查，不能替用。
- 读第一路前和每次读取后都核对发布记录，每次读取前及交付前重查分派和工单用途。发现撤权、改派、换版、证据缺失或冲突即停止，返回 `blocked` 和只读标志，不回退到其他来源。所需数据源失联时同样停止。未选中的服务不参与在线读取，它的发布记录仍须通过。
- `delivered` 仅代表交付了只读核查结果。宿主可从 `sources` 查看本次工单要求的来源，从 `evidence` 取得已验证的必要证据。不会改变风险状态或触发交易、审批、销警。调用方只可向获准读者展示结果。
- 测试时服务端可设置 `require_all=True`，按审计顺序核实四路，但只交付原用途所需材料。对照时单独统计实际调用次数，不能把返回的来源列表长度当作调用次数。发布记录不保证每个外部服务此刻在线，跨系统也没有原子事务保证。

<a id="intent-and-notices"></a>

## 从提问到复核待办

[ReviewDesk](../src/riskagent_backend/orchestration/review_request.py) 提供服务端 Python 入口。每次请求都由认证会话解析原工单。会话中的文字、模型返回的字段以及历史记录不能替换工单或指定接收人。

| 使用者的要求 | 可交付的结果 | 能写入什么 |
|---|---|---|
| 解释原因或定位依据 | 采用上一节的解释或原文路径，校验交付物 | 无 |
| 问流程、表意不清、要求销警 | 分别给出流程说明、追问或拒绝 | 无 |
| 提醒复核人 | 在问答入口只返回 `confirmation_required`，明确尚未通知 | 无 |
| 在独立入口确认复核请求 | 核实资格及原始提问，入箱后按回执读回 | 当前工单、本次更正版本的一条本地待办 |
| 换会话追查之前的通知 | 重新鉴权，只读已有回执 | 无 |

### 服务端绑定

宿主通过 `resolve(request_id)` 读取正在生效的 `ReviewAccess(grant, document, allowed)`。须在可信会话下解析真实请求映射、权限版本和工单。`allowed` 是宿主按权限提供的冻结集合，可包含 `explanation`、`evidence`、`notify`。问答时建议器只拿到问题文本。宿主负责确认它可以交给所选客户端。

```python
from functools import partial
from riskagent_backend.orchestration.review_request import ReviewDesk

desk = ReviewDesk(
    request_id=request_id, resolve=resolve, source=hedge_source,
    matches=question_matches, ready=partial(ready, registry),
    pipeline=pipeline, readers=readers,
)
answer = desk.ask(question, propose=partial(propose, agent=client))
```

`question_matches` 由 AgenticRAG 的 `tools.hedge` 提供，`propose` 来自 MixedRAG 的 `review_intent`。`ready`、`readers` 与上节一致。若服务隔离，可绑定具有相同入参和返回结构的适配器。模型选错用途可能让人收到不合适的回答，不能据此调用提交入口。

### 确认、入箱与恢复

1. 受信排班源先在 RiskData 登记工单的复核人和班次版本。独立确认入口调用 `details = desk.confirmation_details(question, inbox=inbox)`，从认证分派和当班记录读取收件人，绑定原始提问摘要和当前发布版本。向本人展示工单、原文、收件人、依据版本和有效期。仅在本人明确确认后使用服务端保留的同一份 `inbox.authorize(**details)` 参数，禁止从用户回传的字段或模型回答重建。无排班、已换岗或旧权限均须停止。
2. 调用 `desk.submit_confirmed(question, inbox=inbox, publication_fence=partial(publication_fence, source_db))`。先锁定权限目录，再锁定发布库，锁内只做本地读回和提交。目录与发布库使用不同文件。任一方撤权、换版、提问改写或工单关闭都会使旧确认失效。
3. `queued` 表示待办已写入本地复核收件箱且读回一致。它不证明有人读过消息或已经复核。响应丢失时保留 `unconfirmed`，新会话调用 `desk.recover(question, inbox=inbox)`，不靠重新提交判断是否成功。`blocked` 表示当前请求无权继续或依据不可用，历史回执仍由账本保留。

详情见[宿主测试](../tests/unit/test_review_request.py)。原有只读入口保持兼容。

<a id="market-inquiry"></a>
## 行情突变、前后台估值差异和保证金追缴

“昨天到今天持仓没变，敞口却翻倍，先核对哪份材料？”宿主先拿当前工单对应的报告。RiskData 每读一项就重新判断缺少的证据。若有多个可选方向，MixedRAG 在允许的选项里排序。只剩一个选项时直接读取。缺件、发现异常、完成归因或达到读取上限时停止。

| 已分派事项 | 报告之后的可选材料 | 处置边界 |
|---|---|---|
| `market` | 持仓、主行情、独立报价、汇率 | 异常或来源冲突时停止认定真实风险 |
| `valuation` | 前台输入、风控输入、交易条款 | 由 RiskData 重算，无法解释的差额留待复核 |
| `margin` | 协议、组合估值、抵押品明细、入账台账 | 有争议时只提供核查结果。申请复核需[独立授权](#margin-review) |

接入 [run_market_ticket](../src/riskagent_backend/orchestration/backend_workflow.py) 时，可信服务每次通过 `resolve()` 返回当前唯一的 [MarketAssignment](../src/riskagent_backend/orchestration/market_inquiry.py)，撤权或无法唯一匹配时返回空。沿用 `WorkOrder`，步骤固定为 `investigate`。业务日期等于观察时点所在时区的日期。分派包含 `expires`（Unix 秒）、`revision` 和 `scope`。范围绑定 `case_id`、`desk`、`trade_id`、带偏移量的 `as_of`、`currency`（USD）、`kind` 与 `synthetic`。工单、数据权限和发布者均由宿主确定。用户只提供问题。

同进程接入示例需要在宿主安装三个配套模块。异步入口会在工作线程调用服务，宿主应使用线程安全的权限查询和按请求创建的读取会话。同步宿主可以直接调用 `inquire_market`。

```python
from market_review import MarketSource, assess, describe
from riskagent_agenticrag.tools.market import MarketSession
from riskknowledgegraph_graphrag.market import planner
from riskagent_backend.orchestration.backend_workflow import run_market_ticket

def open_session(*, scope):
    source = MarketSource(db, reader, publishers, scope)
    return MarketSession(scope=scope, read=source, publishers=publishers)

result = await run_market_ticket(
    resolve=current_assignment, open_session=open_session,
    assess=assess, choose=planner(), describe=describe, question=question,
)
```

- 每次请求新建选择器，默认无需模型。选择器只收到问题、调查类别和候选主题。模型意见不能指定工单、重复读取、追加动作或填报结论。宿主负责确认问题文本是否允许外发。
- `budget` 取 1 至 5，报告和缺失的来源均计一次。交付前 AgenticRAG 另外重读已尝试的来源，包括缺失项。每次取证前后、最终复核前后检查同一份分派。改派、撤权、证据变化、越界选择或服务失败时返回 `blocked`，不带草稿或引用。
- `investigated` 只说明完成了本次只读尝试。查看 `finding.status` 区分待补证、数据问题、待复核、已解释或一致。`trace` 记录尝试顺序，`citations` 仅列取得的来源。所有结果均为 `read_only=True`、`closed=False`。不会更改告警、审批、资金或交易。
- 这是供已认证宿主显式调用的入口。普通聊天和对冲复核沿用原路径。读回与授权复查有先后顺序，未提供跨服务原子快照。

```sh
PYTHONPATH=src:. python -m pytest -q tests/unit/test_market_inquiry.py
```

<a id="margin-review"></a>
## 追保金额相符后，怎样申请人工复核？

例如对手方要求追加 50 美元，协议的最低转移金额（MTA）恰好是 50 美元。先用上面的 `run_market_ticket` 核对。工单设 `kind="margin"`，`trade_id` 表示净额结算组。仅支持 `synthetic=True` 的美元合成案例。报告、协议、组合、抵押品和台账分别由五个独立来源发布。

- 即使净额相同，逐笔估值差异互相抵消时仍要调查。出现估值争议、在途交付或账实不符时，分析师可查看 `finding` 和来源引用。调查不会创建申请。缺件或证据异常时先补证。
- 内外部复算与报告均为 50 美元，抵押品已入账、无在途余额，RiskData 判定 `matched/request_review` 时，宿主可以另外申请人工复核。若低于 MTA 或无需追缴，则不能申请。

可信宿主提供独立的 `resolve_submit()`。它必须从权限服务取得 `step_id="request_review"` 的当前分派。两份授权的归属方、办理人、任务、业务日期和全部范围字段必须相同，各自检查版本和到期时间。不得从调查权复制出提交权。提交函数不接收聊天内容、用户填报的金额或先前的调查结果。

```python
from contextlib import contextmanager
from risk_exposure import publication_fence
from riskagent_backend.orchestration.margin_review import request_margin_review

@contextmanager
def fence():
    with authority_fence(), publication_fence(db):
        yield

receipt = request_margin_review(
    db=application_db, resolve=current_assignment, resolve_submit=current_submit_assignment,
    open_session=open_session, assess=assess, fence=fence,
)
```

沿用上文的 `open_session` 和 RiskData `assess`。宿主依次锁定权限目录和证据发布库 `db`，两者的写方也须遵守相同的锁约定。锁内使用本地回调，重新读取五份原件、复算并核实分派。独立文件 `application_db` 在写入时取得 SQLite 写锁，提交前再次核对两份授权。全程不调用模型。

| 返回值 | 能确认的事实 |
|---|---|
| `pending` | 已从 `margin_applications` 读回提交后的申请编号、金额和币种。仅待人工复核，未批准、未划款、未销单 |
| `blocked` | 当前请求未通过核验。原有申请保留 |
| `unconfirmed` | 提交或读回未能确认。可在授权和证据仍有效时用同一工单重试 |

同一 `owner` 和 `task_id` 只能有一条申请。重试时重新核验全部原件。办理人、分派版本、范围、证据引用或复算结果改变时，原工单不能覆盖记录或再建申请。该保证限于同一个本地申请库。

```sh
PYTHONPATH=src:. python -m pytest -q tests/unit/test_market_inquiry.py tests/unit/test_margin_review.py
```
