"""Exercise orthogonal subject, document, and condition boundaries."""
import pytest

from riskagent_backend.services.alert_goal import resolve_mandate


def resolve(text, *, actor="agent", quote=None, condition="approval"):
    return resolve_mandate(text, dict(mode="operate", executor=actor, submit=True, resume=False,
                                       condition=condition, quote=quote or text))[0]


@pytest.mark.parametrize("prefix", ["复验金额无误则", "登记之后务必", "核完交易流水请", ""])
@pytest.mark.parametrize("address", ["本人", "我", "我本人", "我自己"])
def test_actor_scope_survives_modifiers(prefix, address):
    text = f"请报批风险警报。核准通过后由你登记并{prefix}将当日原始回单交给{address}。"
    assert resolve(text) == "write"
    assert resolve(text.replace("由你", "由我")) == "uncertain"


@pytest.mark.parametrize("bad", [
    "回单转交给我的经理", "入库凭证发给我同组人员", "写入工作交给本人",
    "回执交给我并转交给他人", "客户同意后再把登记工作交给我", "回执交给本人，另行通知",
    "不要执行但把办理结果交给我",
])
def test_clauses_cannot_mask_new_recipients_or_limits(bad):
    assert resolve("请提交警报申请。获批后由你落库，" + bad) == "uncertain"


@pytest.mark.parametrize("action", ["登记", "执行", "入库"])
@pytest.mark.parametrize("party", ["交由结算岗办理", "留给本人", "归交易团队负责"])
def test_postposed_executor_requires_two_consistent_sources(action, party):
    text = f"请先报批风险预警，通过以后的{action}{party}。"
    assert resolve(text, actor="other", quote=text[:-1]) == "request"
    assert resolve(text, actor="other", quote="报批风险预警") == "uncertain"
    assert resolve(text, actor="none") == "uncertain"
    assert resolve(text) == "uncertain"


@pytest.mark.parametrize("subject", ["头寸", "组合", "敞口", "期货台"])
def test_bare_business_subject_does_not_swallow_external_requirement(subject):
    text = f"若{subject}超限，请把警报送交值班负责人审核。批准后由你执行登记。"
    assert resolve(text, condition="breach") == "write"
    assert resolve(text.replace("若", "若客户同意且"), condition="breach") == "uncertain"
    assert resolve(text.replace("若", "若收到回函且"), condition="breach") == "uncertain"
