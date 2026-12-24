"""A receipt destination must never supply a new execution delegation."""
import pytest
from riskagent_backend.services.alert_goal import Intake, instruction_scope, instruction_for, resolve_mandate


def parse(text, resume=False):
    return resolve_mandate(text, dict(mode="operate", quote=text, submit=True, executor="agent",
                                      resume=resume, condition="approval"))[0]


@pytest.mark.parametrize("suffix", [
    "办理回单交给本人", "然后把流水号提供给我", "最后将本次执行的回执转交给我",
    "再把操作凭证交还给我", "请把登记结果交给我",
])
@pytest.mark.parametrize("resume", [False, True])
def test_recipient_is_not_the_operator(suffix, resume):
    prefix = "请续办原单" if resume else "请准备金额说明"
    text = prefix + "，向风控主管申请授权，获批后由你执行风险警报登记。" + suffix + "。"
    goal = parse(text, resume)
    assert goal == ("resume" if resume else "write")
    evidence = Intake(goal, "accepted", "approval", "agent", True, resume)
    with instruction_scope(text, goal, intake=evidence):
        mandate = instruction_for(text)
        assert mandate.handoff is (not resume)
        assert mandate.resumes_pending is resume


@pytest.mark.parametrize("tail", [
    "把执行权交给我", "把原工单交给我", "回执交给我同事", "回执交给我后由我登记",
    "将回执发给外部顾问", "把执行结果转交给另一位同事", "把确认单交给第三方", "把回单交给我，禁止执行", "回单交给我并把登记交给他",
    "回单交给我，等到外部指示", "把回执交给我再决定是否执行", "操作交给我",
])
def test_mixed_actor_or_third_party_is_still_restricted(tail):
    assert parse("请先将警报申请送审，批准后由你登记，" + tail) == "uncertain"


def test_a_receipt_is_not_authorization():
    assert parse("检查风险警报，随后请把写入回执交给我") == "uncertain"
    assert parse("请看看原警报，写入回执交给本人") == "uncertain"
    assert parse("请请求许可，获批后由我登记预警，再把回单交给我") == "uncertain"
