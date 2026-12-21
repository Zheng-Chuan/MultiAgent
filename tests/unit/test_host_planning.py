"""A replacement proposal can only execute once, after an independent recheck."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.orchestration import workflow_planning as planning
from riskagent_backend.orchestration.workflow_agent_results import (
    normalize_orchestrator_result,
)
from riskagent_backend.orchestration.workflow_state import WorkflowRunState
from riskagent_backend.proactive_agents import ProactiveAgentResult
from riskagent_backend.proactive_agents.roles import _compile_alert_route
from tests.unit.test_scoped_events import fixture


def proposal(reason):
    return ProactiveAgentResult(
        ok=True,
        output=_compile_alert_route(
            {"route": "alert_service", "reason": reason}, "write"
        ),
    )


def test_service_route_requires_authority_and_no_mixed_actions():
    route = {"route": "alert_service", "reason": "check limit"}
    assert "plan_steps" not in _compile_alert_route(route, None)
    for k in ("plan_steps", "commands", "task_graph", "approved"):
        with pytest.raises(ValueError):
            _compile_alert_route(dict(route, **{k: []}), "write")
    full = {"plan_steps": [{"kind": "tool_call", "depends_on": ["required"]}]}
    assert _compile_alert_route(full, "write") == full


def test_compiled_route_cannot_supply_context_or_approve():
    plan = normalize_orchestrator_result(proposal("check and ask reviewer"))
    op, finish = plan.output["task_graph"]["nodes"]
    assert op["tool_name"] == "write_alert" and op["target_agent"] == "manager"
    assert op["params"] == {} and op["depends_on"] == []
    assert finish["depends_on"] == [op["step_id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_governed_replan_cannot_dispatch_rejected_command(
    tmp_path, monkeypatch, valid
):
    directory, state, task = fixture(tmp_path)
    run = WorkflowRunState(
        task=task,
        task_id="job",
        run_context={},
        memory_enabled=False,
        intent_result=ProactiveAgentResult(
            ok=True, output={"primary_intent_type": "create_alert"}
        ),
    )
    planner = SimpleNamespace(
        orchestrate=AsyncMock(side_effect=[proposal("old"), proposal("new")])
    )
    critic = SimpleNamespace(
        review=AsyncMock(
            side_effect=[
                ProactiveAgentResult(
                    ok=True, output={"ok": False, "issues": ["wrong timing"]}
                ),
                ProactiveAgentResult(ok=True, output={"ok": valid}),
            ]
        )
    )
    monkeypatch.setattr(
        planning, "build_orchestrator_context", AsyncMock(side_effect=[{}, {}])
    )
    monkeypatch.setattr(planning, "sync_planned_task_graph", AsyncMock())

    async def execute():
        await planning.run_planning_stage(
            state=run,
            orchestrator_agent=planner,
            critic_agent=critic,
            runtime_task_store=AsyncMock(),
            skill_store=None,
            skill_usage_tracker=None,
            memory_store=None,
            alert_host=directory.bind(task),
        )

    if valid:
        await execute()
        assert run.replan_details["rejected_plan"]["plan_steps"][0]["reason"] == "old"
        nodes = run.active_task_graph["task_graph"]["nodes"]
        assert [n["reason"] for n in nodes if n.get("tool_name") == "write_alert"] == [
            "new"
        ]
        assert nodes[0]["step_id"] == state["ticket"].step_id
        assert nodes[1]["depends_on"] == [state["ticket"].step_id]
    else:
        with pytest.raises(RuntimeError, match="GOVERNED_ALERT_REPLAN_REJECTED"):
            await execute()
    assert critic.review.await_count == 2
