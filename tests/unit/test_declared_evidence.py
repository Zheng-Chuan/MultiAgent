import asyncio
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.contracts.task_graph import (
    build_task_graph_from_plan_steps,
    normalize_task_graph,
    validate_task_graph,
)
from riskagent_backend.orchestration.node_executors import NodeExecutor
from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
from riskagent_backend.proactive_agents import ProactiveAgentResult


def step(name, parents):
    return dict(
        step_id=name,
        kind="delegate",
        reason="scope",
        target_agent="risk_analyst",
        depends_on=parents,
    )


@pytest.mark.asyncio
async def test_inputs_wait_for_parents_without_seeing_parallel_sibling():
    active = set()
    all_started = asyncio.Event()
    seen = {}

    async def worker(*, task, context):
        name = context["step_id"]
        seen[name] = context["upstream_outputs"]
        if name != "dependent":
            active.add(name)
            if len(active) == 3:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), 1)
        return ProactiveAgentResult(ok=True, output={"summary": name})

    graph = build_task_graph_from_plan_steps(
        [
            step("balance", []),
            step("price", []),
            step("private", []),
            step("dependent", ["balance", "price"]),
            dict(kind="finalize", step_id="report", reason="submit"),
        ]
    )
    runner = TaskGraphExecutor(delegate_handlers={"risk_analyst": worker})
    result = await runner.execute(task={"task_id": "report"}, task_graph=graph)
    assert result["status"] == "completed"
    assert set(seen["dependent"]) == {"balance", "price"}
    assert all(not seen[name] for name in active)


def test_dependency_normalization_is_idempotent_and_preserves_gates():
    gate = dict(from_step_id="gate", to_step_id="summary", condition="approved")
    graph = {
        "nodes": [
            step("gate", []),
            step("first", []),
            step("summary", ["first", "gate"]),
        ],
        "edges": [gate],
    }
    normal = normalize_task_graph(graph)
    assert graph["edges"] == [gate]
    assert normalize_task_graph(normal) == normal
    assert len(normal["edges"]) == 2 and gate in normal["edges"]
    assert validate_task_graph(normal)[0]


@pytest.mark.parametrize("deps", ["unknown", ["other"], ["self"], [None]])
def test_bad_or_cyclic_dependencies_rejected(deps):
    assert not validate_task_graph(dict(nodes=[step("self", deps)]))[0]


@pytest.mark.asyncio
async def test_unavailable_or_undeclared_source_never_falls_back_to_global_outputs():
    handler = AsyncMock()
    runner = NodeExecutor(delegate_handlers={"risk_analyst": handler})
    for outputs, authorized in [({"private": {"val": 5}}, set()), ({}, {"private"})]:
        result = await runner._execute_delegate_like_node(
            task={},
            node=step("consumer", ["private"]),
            mode="delegate",
            node_outputs=outputs,
            direct_parent_ids=authorized,
        )
        assert result["error"] == "missing_declared_input"
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_supplemental_read_has_a_distinct_classification():
    failure = ProactiveAgentResult(
        ok=False, output={"error": "supplemental_read_failed"}
    )
    runner = NodeExecutor(
        delegate_handlers={"risk_analyst": AsyncMock(return_value=failure)}
    )
    result = await runner._execute_delegate_like_node(
        task={},
        node=step("summary", []),
        mode="delegate",
        node_outputs={},
        direct_parent_ids=set(),
    )
    assert result["status"] == "failed"
    assert result["failure_classification"] == "supplemental_read_failed"


@pytest.mark.parametrize(
    "intent,goal,expected",
    [
        ("recover", "analysis_report", "analyze"),
        ("analyze", "restored_service", "recover"),
        ("analyze", "resumed_transaction", "recover"),
        ("request_approval", "analysis_report", "request_approval"),
        ("create_alert", "retried_operation", "create_alert"),
    ],
)
def test_business_goal_separate_from_workflow_hint(intent, goal, expected):
    from riskagent_backend.proactive_agents.roles import ProactiveIntentAgent

    agent = object.__new__(ProactiveIntentAgent)
    result = agent._convert_to_standard_format(
        dict(intent=intent, slots={"deliverable": goal}, risk="HIGH"),
        task_type="recovery",
    )
    assert result["primary_intent_type"] == expected
    assert result["permission_requirements"]["requires_human_approval"]
