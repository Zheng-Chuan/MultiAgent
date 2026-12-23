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
