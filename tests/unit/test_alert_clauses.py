"""Unseen combinations of speech acts. No case files, prompts or evaluator labels."""
import pytest

from riskagent_backend.services.alert_goal import (
    instruction_for, instruction_scope, resolve_mandate,
)


def propose(text, goal="request", *, quote=None, condition="necessity"):
    fields = dict(mode="operate", submit=True, executor="none" if goal == "request" else "agent",
                  resume=goal == "resume", condition=condition, quote=text if quote is None else quote)
    return resolve_mandate(text, fields)[0]


@pytest.mark.parametrize("predicate", [
    "倘若确实需要生成警报", "经核验有必要触发风险告警时", "确需上报预警的话",
    "若确认确有必要新增告警", "如核实后需要登记超限预警",
])
@pytest.mark.parametrize("ending", [
    "具体怎么做我再决定", "是否写入由我决定", "后续另作决定", "未经批准不得落库",
])
def test_filing_and_future_discretion_are_independent(predicate, ending):
    text = f"检查限额。{predicate}，请附明细并征询负责人许可，{ending}。"
    assert propose(text, quote="征询负责人许可") == "request"
    # The existing filing-only downgrade is allowed for a verified predicate
    # with a separate submission. It must never issue an execution mandate.
    assert propose(text, "write") in ("uncertain", "request")
    assert propose(text, "write", quote="检查限额") == "uncertain"
    assert propose(text, quote="检查限额") == "uncertain"
    no_submission = dict(mode="operate", executor="agent", submit=False, resume=False,
                         quote=text, condition="necessity")
    assert resolve_mandate(text, no_submission)[0] == "uncertain"


@pytest.mark.parametrize("text", [
    "若需要登记告警，请教我如何送审，后续由我决定。",
    "若需要登记告警，请判断是否送审，后续另行决定。",
    "若需要登记告警，请先别送审，是否写入我再决定。",
    "若需要登记告警，请先送审，是否作废另行决定。",
    "若需要登记告警，请等客户同意后送审，如何执行另行决定。",
    "若需要登记告警，收到监管回函再请示送审，如何处理我再决定。",
    "若需要登记告警，请送审，后续再决定是否送审。",
    "若需要登记告警，请送审，如何写入你能否替我决定？",
    "若需要登记告警，请送审，再决定是否请你执行。",
    "若需要登记告警，请送审，获批后执行再决定是否变更。",
    "若需要登记告警，请送审，后续如何处理我再决定，暂不提交。",
    "若需要登记告警，请只起草送审材料。",
    "若需要登记告警，请递交授信合同审批。",
    "若需要登记告警，请征求转账许可。",
    "核验敞口，如何申请风险预警？",
])
def test_deferred_clause_cannot_override_limits(text):
    assert propose(text) == "uncertain"


@pytest.mark.parametrize("verb", ["提交主管审批", "送交合规岗复核", "交给风控审核", "递交审批人核准"])
def test_separate_recipient_requires_independent_execution_mandate(verb):
    text = f"请附上这份警报的测算表，{verb}。审批通过后由你登记。"
    assert propose(text, "write", condition="approval") == "write"
    with instruction_scope(text, "write"):
        assert instruction_for(text).handoff
    assert propose(text.split("。")[0], "write", condition="approval") == "uncertain"
    assert propose(text.replace("由你", "由本人"), "write", condition="approval") == "uncertain"


@pytest.mark.parametrize("ref", ["上次的申请", "原有工单", "仍待审核的申请", "原先的指令"])
def test_pending_reference_is_not_a_new_command(ref):
    text = f"请接着处理{ref}，取得批准后由你执行预警登记。"
    assert propose(text, "resume", condition="approval") == "resume"
    assert propose(text, "resume", condition="approval", quote="执行预警登记") == "uncertain"
    assert propose(text.replace("执行", "另建"), "resume", condition="approval") == "uncertain"
    assert propose(text.replace("由你", "由同事"), "resume", condition="approval") == "uncertain"
    assert propose(text.replace(ref, "一项申请"), "resume", condition="approval") == "uncertain"


def test_no_binding_or_action_conferred_by_review_routing():
    text = "给风险警报补充依据，交给主管审批。"
    assert not instruction_for(text).handoff
    assert instruction_for(text).bound_goal is None
    assert propose(text, "write", condition="approval") == "uncertain"
