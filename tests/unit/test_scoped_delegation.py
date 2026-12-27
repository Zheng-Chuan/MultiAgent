"""Exercise the real dispatcher and inspect worker prompts without a provider."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.orchestration.node_executors import NodeExecutor
from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
from riskagent_backend.proactive_agents import ProactiveAgentResult, roles


def step(sid, *parents):
    return dict(
        kind="delegate",
        step_id=sid,
        target_agent="risk_analyst",
        instruction="核对指定时点敞口，不得执行",
        depends_on=list(parents),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role,worker",
    [
        ("risk_analyst", roles.ProactiveRiskAnalystAgent),
        ("system_engineer", roles.ProactiveSystemEngineerAgent),
    ],
)
@pytest.mark.parametrize("guard_first", [False, True])
async def test_long_exposure_inputs_survive_ordering_and_resume(
    role, worker, guard_first
):
    agent = worker()
    agent._base_agent.ask_json = AsyncMock(
        return_value=SimpleNamespace(
            ok=True,
            output=dict(
                report="已核实", summary="已核实", evidence={"fields": ["task"]}
            ),
            usage={},
        )
    )
    agent._decide_action = AsyncMock(side_effect=AssertionError("unexpected read"))
    data, rule = ("a", "z") if not guard_first else ("z", "a")
    values = {
        data: {
            "report": "逐笔持仓" + "x" * 4400 + "净额 -709.50",
            "snapshot_id": "close@32",
        },
        rule: {
            "report": "生效限额 500.00，超出 209.50，尚未批准",
            "rule_version": "policy@7",
        },
        "other": {"summary": "PRIVATE_other_branch"},
    }
    saved = dict(completed_steps=list(values), node_outputs=values)
    resume = dict(
        run_id="old",
        resume_from_step_id="check",
        execution_state=saved,
        private_memory_state={"system_engineer": [{"text": "PRIVATE_note"}]},
    )
    task = dict(
        task_id="exposure",
        session_id="next",
        resume=resume,
        resume_context=resume,
        payload={
            "content": "核实净 Delta",
            "context": {"desk": "Index Options", "private": "PRIVATE_task"},
        },
    )
    check = dict(
        step("check", data, rule),
        target_agent=role,
        params=dict(
            as_of="2025-08-14",
            approval={"token": "PRIVATE_token"},
        ),
    )
    graph = dict(nodes=[dict(step(k), target_agent=role) for k in values] + [check])
    out = await TaskGraphExecutor(delegate_handlers={role: agent.analyze_task}).execute(
        task=task, task_graph=graph, execution_state=saved, resume_from_step_id="check"
    )
    assert out["status"] == "completed"
    trace = out["task_graph_execution"]["trace"]
    assert len(trace) == 1 and trace[0]["input_sources"] == ["a", "z"]
    agent._base_agent.ask_json.assert_awaited_once()
    prompt = agent._base_agent.ask_json.await_args.kwargs["user_prompt"]
    assert all(
        x in prompt
        for x in (
            "Index Options",
            "2025-08-14",
            "close@32",
            "policy@7",
            "净额 -709.50",
            "超出 209.50，尚未批准",
            "不得执行",
        )
    )
    assert "PRIVATE_" not in prompt and "[truncated]" not in prompt
    agent._decide_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_overflow_stops_before_model_dispatch():
    agent = roles.ProactiveRiskAnalystAgent()
    agent._base_agent.ask_json = AsyncMock()
    agent._decide_action = AsyncMock()
    result = await NodeExecutor(
        delegate_handlers={"risk_analyst": agent.analyze_task}
    ).execute_once(
        task={},
        node=step("verify", "p"),
        node_outputs={"p": {"report": "x" * 20_000 + "未批准"}},
    )
    assert result["status"] == "failed"
    assert result["error"] == "delegation_input_too_large"
    agent._base_agent.ask_json.assert_not_awaited()
    agent._decide_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_evidence_does_not_expand_to_scheduling_edge():
    outputs = {
        "risk": {"report": "净额 -709.50", "facts": {"limit": "500.00"}},
        "schedule": {"summary": "PRIVATE_sibling"},
    }

    async def check(*, task, context):
        assert "PRIVATE_" not in str((task, context))
        assert context["resume_context"] == {"run_id": "old"}
        assert context["parent_step_ids"] == ["risk"]
        context["upstream_outputs"]["risk"]["facts"]["limit"] = "0.00"
        return ProactiveAgentResult(ok=True, output={"report": "只读核验"})

    runner = NodeExecutor(delegate_handlers={"risk_analyst": check})
    result = await runner.execute_once(
        task={"resume_context": {"run_id": "old", "memory_state": "PRIVATE_history"}},
        node=step("verify", "risk"),
        node_outputs=outputs,
        direct_parent_ids=set(outputs),
    )
    assert result["status"] == "completed"
    assert outputs["risk"]["facts"]["limit"] == "500.00"


@pytest.mark.asyncio
async def test_same_role_both_reports_and_recovery_replaces_only_invalidated_steps():
    graph = {"nodes": [step("rates"), step("equity", "rates")]}
    reports = {"rates": "利率台未超限", "equity": "股票台超限 209.50"}

    async def analyze(*, task, context):
        key = context["step_id"]
        return ProactiveAgentResult(
            ok=True, output={"report": reports[key]}, llm_interactions=[{"step": key}]
        )

    runner = TaskGraphExecutor(delegate_handlers={"risk_analyst": analyze})
    first = await runner.execute(task={}, task_graph=graph)
    assert first["status"] == "completed"
    assert first["final_output"]["sources"] == ["rates", "equity"]
    assert all(value in first["final_output"]["summary"] for value in reports.values())
    role = first["delegate_results"]["risk_analyst"]
    assert all(value in role.output["report"] for value in reports.values())
    assert role.output["by_step"] == first["task_graph_execution"]["node_outputs"]
    assert role.llm_interactions == [{"step": "rates"}, {"step": "equity"}]
    old = first["task_graph_execution"]
    old["delegate_outputs"] = {"risk_analyst": {"report": "STALE_CACHE"}}
    reports["equity"] = "股票台证据已过期"
    resumed = await runner.execute(
        task={}, task_graph=graph, execution_state=old, resume_from_step_id="equity"
    )
    assert resumed["status"] == "completed"
    assert all(
        value in resumed["final_output"]["summary"] for value in reports.values()
    )
    assert "STALE_CACHE" not in str(resumed["final_output"])
    assert "209.50" not in str(resumed["final_output"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        {},
        {"report": " "},
        {"summary": "伪成功", "degraded": True},
        {"report": "伪成功", "error": "read_failed"},
    ],
)
async def test_undelivered_steps_cannot_complete_even_on_resume(output):
    runner = TaskGraphExecutor(
        delegate_handlers={
            "risk_analyst": AsyncMock(
                return_value=ProactiveAgentResult(ok=True, output=output)
            )
        }
    )
    graph = dict(nodes=[step("risk")])
    for state in [None, dict(completed_steps=["risk"], node_outputs={"risk": output})]:
        out = await runner.execute(task={}, task_graph=graph, execution_state=state)
        assert out["status"] == "failed"
        assert not out["final_output"]["task_graph_completed"]
        assert not out["task_graph_execution"]["completed_steps"]
        assert not out["delegate_results"]


@pytest.mark.asyncio
async def test_duplicate_delivery_key_and_authority_guess_blocked():
    worker = AsyncMock()
    runner = TaskGraphExecutor(delegate_handlers={"risk_analyst": worker})
    for graph in [
        dict(nodes=[step("desk"), step("desk")]),
        dict(nodes=[dict(step("review"), target_agent="approval_reviewer")]),
    ]:
        out = await runner.execute(task={}, task_graph=graph)
        assert out["status"] == "failed"
        assert out["final_output"]["task_graph_completed"] is False
    worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_role_changes_on_recovery_do_not_relabel_another_workers_evidence():
    stored = dict(
        completed_steps=["facts"],
        node_outputs={"facts": {"report": "private to prior role"}},
        trace=[
            dict(
                step_id="facts",
                kind="delegate",
                target_agent="system_engineer",
                status="completed",
            )
        ],
    )
    worker = AsyncMock()
    runner = TaskGraphExecutor(delegate_handlers={"risk_analyst": worker})
    out = await runner.execute(
        task={},
        task_graph={"nodes": [step("facts"), step("resume", "facts")]},
        execution_state=stored,
        resume_from_step_id="resume",
    )
    assert out["status"] == "failed"
    assert "invalid_restored_delegation" in out["task_graph_execution"]["errors"]
    assert "private to prior role" not in str(out["final_output"])
    worker.assert_not_awaited()
