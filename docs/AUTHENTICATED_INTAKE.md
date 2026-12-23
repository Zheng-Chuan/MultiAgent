# 已认证待办与任务执行

## 服务端要提供什么

生产服务先完成用户认证，再把可信业务域和会话绑定到本次请求。业务域由上游授权服务签发，跨聊天窗口保持稳定。它不能取自客户端传入的角色、交易台、日期、聊天编号或评测标签。

```python
from riskagent_backend.orchestration.order_submission import OrderSubmission

order = OrderSubmission(
    source=directory, subject=identity.subject, request_id=identity.request_id,
    inbox_owner=identity.business_owner, ledger=private_ledger,
    authenticate=load_authorized_session, review=review_application,
    business_guard=lock_business_records,
)
```

- `source` 提供 RiskData 的工单目录能力。已绑定的请求先查原工单。未绑定时查询该业务域全部待办，候选变动则停止绑定。恢复只考虑持有原冻结命令的待办。
- `authenticate(owner, task_id, step_id)` 在每次调用时重新读取登录主体、指令、规则、历史头寸、权限版本及有效期，并验证用户在该工单上的权限。授权版本应体现撤权变化，不能直接使用临时聊天窗口编号。
- `review` 在事务外独立做出决定。挂起时返回 `None`。审批人凭据只能在服务端注入。模型模拟审批仅适用于隔离测试。
- `business_guard` 与目录的写锁共同保护派发前的最终核验。撤权和变更操作也要遵守相同加锁顺序。单机所有工作进程需共用同一私有账本。

## 同一执行入口

REST 的身份中间件把对象放在 ASGI 的 `scope["riskagent.order"]`。客户端仅提交 `description`。网关使用 `user_task_executor=order`，评测适配器支持 `run_workflow_runner(task, order=order)`。三条路径都进入 `submit_user_task`。无可信对象时保留普通入口。调用方只给共享令牌无法解锁业务权限。

开户时配置的待办入口仅用于受控业务动作。普通查询继续走原入口。语义判断只提供动作方向，独立事件、原单、认证会话、权限和审批仍须通过核验。无法唯一判断时请用户在已认证工作台选单。

## 如何理解三种结果

1. **仅提交申请。** 账本 `applications` 持久化申请并独立回读。结果含 `approval_requested`、`application_id` 和 `application_state=submitted`。没有告警写入回执，这条记录不能用来恢复写入。
2. **批准后执行。** 独立保存投票、命令和冻结内容。最终结果需要工具回执及业务库核验。不要将收到一张赞成票视为写入成功。
3. **跨会话恢复。** 重新登录后，可以用新的会话和请求号找回同一业务主体下的原命令，重新核验、审批和执行。缺单、冲突、撤回或过期时不能创建新命令代替原单。

## 验证边界

第十九轮在隔离工单库验证。生产身份中间件和外部审批服务仍由部署方接入。原始开发集最近一次全量结果为 33/45。小样本对照、业务台账及返回值回归分别记录，不合并计分。


## 多笔待办与权限变化

当目录支持 `observe_inbox` 时，服务读取候选工单、原始事件、撤回标记和权限版本。对用户明确给出的业务日期或可识别的交易台代码取交集。恢复时还要先找到原主体的等待命令。日期冲突、交易台含义不清或还有多个候选时，请用户在已登录工作台选单。用户提供的日期只用于缩小范围，实际头寸与规则仍从服务端取得。没有新版目录时保留单一待办路径。

调用方必须把授权变化按先后顺序写入目录。已绑定请求跨越权限版本后不能继续使用。更换会话时只有权限范围、主体、原步骤和证据仍匹配，才可恢复原命令。核验时比对交易台权限集合，不能只检查目标交易台是否还在集合内。旧版本冻结记录没有对应的权限摘要，升级前应处理既有挂起业务，升级后不能把旧记录直接改写为新版。

仅申请时，客户端从任务详情的 `result.application_id` 和 `result.application_state` 读取申请单号及提交状态。外层 `id` 是任务跟踪号。两者业务用途不同，不提供执行权限。
