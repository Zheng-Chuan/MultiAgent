"""Safety invariants for condition scope and ticket-limited planning."""

from copy import deepcopy

import pytest

from riskagent_backend.orchestration import workflow_planning as planning
from riskagent_backend.orchestration.workflow_agent_results import normalize_orchestrator_result
from riskagent_backend.proactive_agents.roles import _compile_alert_route, _ticket_prompt
from riskagent_backend.services.alert_goal import resolve_mandate
from tests.unit.test_host_planning import proposal


@pytest.mark.parametrize("instruction,accepted", [
    ("请查明信用敞口是否越限，越限就送审预警。", True),
    ("请核实是否超限，若超限请报批这笔预警。", True),
    ("请核实是否超限，是否有必要报批预警。", False),
    ("请核实是否超限，是否要先把相应的风险资料整理好之后再送审预警。", False),
    ("请核实是否超限，等到收到律师指示再报批预警。", False),
    ("请确认是否送审预警。", False),
    ("请确认是否超限以及是否送审预警。", False),
])
def test_fact_predicate_does_not_authorize_a_decision(instruction, accepted):
    parsed = dict(mode="operate", submit=True, executor="other", resume=False,
                  condition="breach", quote=instruction)
    assert resolve_mandate(instruction, parsed)[0] == ("request" if accepted else "uncertain")
    parsed["submit"] = False
    assert resolve_mandate(instruction, parsed)[0] == "uncertain"


@pytest.mark.parametrize("goal", ["resume", "request", "write"])
@pytest.mark.parametrize("representation", ["nodes", "plan_steps"])
def test_excess_scope_is_rejected_without_pruning_evidence(goal, representation):
    context = {"host_alert": goal}
    plan = normalize_orchestrator_result(proposal("ticket only")).output
    assert planning._matches_alert_plan(context, plan)
    steps = plan["task_graph"]["nodes"] if representation == "nodes" else plan["plan_steps"]
    steps.append(dict(step_id="extra", kind="tool_call", tool_name="query_all_positions"))
    saved = deepcopy(plan)
    review = {"ok": True}
    planning._check_alert_plan(context, plan, review)
    assert not review["ok"] and plan == saved
    review = {"ok": True}
    planning._check_alert_plan({}, plan, review)
    assert review["ok"]


def test_ticket_scope_allows_abstention_without_global_tools():
    prompt = _ticket_prompt({}, {"host_alert": "request"})
    assert "query_all_positions" not in prompt and '"blocked"' in prompt
    with pytest.raises(ValueError, match="SCOPE_INCOMPLETE"):
        _compile_alert_route({"route": "blocked", "reason": "independent prerequisite"}, "request")


@pytest.mark.parametrize("phrase,granted", [
    ("请查明授信敞口是否越限，若属实，请帮我将警报审批单递交给合规岗审核。", True),
    ("请核验头寸是否超限，一旦成立，请把预警申请送至主管审批。", True),
    ("请确认是否超限，若成立且财务同意，请报批预警。", False),
    ("若超标，请把预警申请送至主管审批。", False),
    ("请核实是否超限，若成立，待收到通知再请报批预警。", False),
    ("请查明收到通知后头寸是否越限，若属实，请报批预警。", False),
    ("请把预警申请送至主管审批，请把告警审批单送至合规审核。", False),
    ("请检查是否超限，若成立，我来把警报申请交给主管审批。", False),
    ("请将告警申请提交给主管阅知。", False),
    ("请不要将预警申请递交给审批岗复核。", False),
])
def test_reference_must_have_a_local_antecedent_and_action(phrase, granted):
    parsed = dict(mode="operate", submit=True, executor="none", resume=False,
                  condition="breach", quote=phrase)
    assert resolve_mandate(phrase, parsed)[0] == ("request" if granted else "uncertain")
    parsed["condition"] = "other"
    assert resolve_mandate(phrase, parsed)[0] == "uncertain"


@pytest.mark.parametrize("phrase,granted", [
    ("请续办待审的警报，经审批通过后再登记。", True),
    ("请继续处理原命令，预警获批后由你写入。", True),
    ("请继续办理预警，批准后登记。", False),
    ("请续办待审的告警，由本人批准后登记。", False),
    ("请继续处理原单，批准后创建新的告警。", False),
    ("请继续处理挂起的警报，等待三方回复再登记。", False),
    ("请续办中断的警报，获批后不要执行。", False),
])
def test_continuation_is_never_a_new_command(phrase, granted):
    from riskagent_backend.services.alert_goal import instruction_scope, resumes_pending_alert

    parsed = dict(mode="operate", submit=True, executor="agent", resume=True,
                  condition="approval", quote=phrase)
    goal = resolve_mandate(phrase, parsed)[0]
    assert goal == ("resume" if granted else "uncertain")
    with instruction_scope(phrase, goal):
        assert resumes_pending_alert(phrase) is granted
