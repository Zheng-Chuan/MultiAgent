"""Run the planner contract, graph, final review, and local skill store without a provider."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from riskagent_backend.orchestration import tool_executor
from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
from riskagent_backend.orchestration.watchdog import ToolCallWatchdog
from riskagent_backend.orchestration.workflow_agent_results import (
    normalize_orchestrator_result,
)
from riskagent_backend.orchestration.workflow_finalization import run_finalization_stage
from riskagent_backend.orchestration.workflow_planning import build_orchestrator_context
from riskagent_backend.orchestration.workflow_state import WorkflowRunState
from riskagent_backend.proactive_agents import (
    ProactiveAgentResult,
    ProactiveCriticAgent,
)
from riskagent_backend.skills import SkillInjector, SkillStore, SkillUsageTracker
from riskagent_backend.tools import skill_view_tool

TASK = dict(
    task_id="desk-42",
    session_id="work",
    run_id="run",
    payload=dict(content="check delta PRIVATE_DESK"),
)
STEPS = [
    dict(description="risk_analyst", kind="delegate", depends_on=[]),
    dict(description="finalize", kind="finalize", depends_on=[0]),
]


def plan(role="risk_analyst", adopted=None, check=False):
    evidence = dict(fields=["task"])
    if adopted:
        evidence.update(adopted_skill_id=adopted)
    actions = [
        dict(
            kind="delegate",
            step_id="PRIVATE_STEP",
            reason="review PRIVATE_DESK",
            target_agent=role,
        ),
        dict(kind="finalize", step_id="end", reason="summarize"),
    ]
    if check:
        actions[0]["depends_on"] = ["read"]
        actions.insert(
            0,
            dict(
                kind="tool_call",
                step_id="read",
                tool_name="monitor_desk_exposure",
                target_agent="risk_analyst",
                reason="measure risk",
                params=dict(
                    desk="PRIVATE_DESK",
                    abs_delta_limit=500,
                    as_of="2025-03-18",
                    market_snapshot=dict(prices={"X": 20}, as_of="2025-03-18"),
                ),
            ),
        )
    return normalize_orchestrator_result(
        ProactiveAgentResult(ok=True, output=dict(plan_steps=actions, evidence=evidence))
    )


@pytest.fixture
def host():
    store = SkillStore()
    store._set_persistence(AsyncMock())
    return SimpleNamespace(store=store, tracker=SkillUsageTracker(store), memory=AsyncMock())


async def inject(host):
    with patch.object(SkillInjector, "_rewrite_query", AsyncMock(return_value="check delta")):
        result = await build_orchestrator_context(
            skill_store=host.store,
            skill_usage_tracker=host.tracker,
            phase="plan",
            task=TASK,
            intent={},
            memory_enabled=True,
            planning_memory={},
            run_id="run",
        )
    return result["skills"]["injected_skill_ids"]


async def execute(active, *, ok=True):
    async def worker(**kwargs):
        return ProactiveAgentResult(
            ok=ok,
            output={
                "report": "PRIVATE_DESK reports excess 209.50",
                "evidence": {"fields": ["task"]},
            },
        )

    return await TaskGraphExecutor(
        delegate_handlers={"risk_analyst": worker, "system_engineer": worker}
    ).execute(task=TASK, task_graph=active.output)


async def finish(host, active, execution, *, memory=True, prior=None):
    state = WorkflowRunState(
        task=TASK,
        task_id=TASK["task_id"],
        run_id="run",
        run_context={},
        memory_enabled=memory,
        intent_result=ProactiveAgentResult(ok=True, output={}),
        orchestrator_result=prior or active,
        active_task_graph=active.output,
        critic_result=ProactiveAgentResult(ok=True, output=dict(ok=True)),
        execution_result=execution,
    )
    host.memory.persist_run_artifacts.return_value = {"run_summary": {}}
    return await run_finalization_stage(
        state=state,
        runtime_task_store=AsyncMock(),
        memory_store=host.memory,
        critic_agent=ProactiveCriticAgent(),
        skill_store=host.store,
        skill_usage_tracker=host.tracker,
    )


async def skill(host, origin="manual", steps=STEPS):
    record = await host.store.create(
        dict(
            name="check delta",
            summary="check delta",
            steps=steps,
            write_origin=origin,
            confidence=0.9,
            source_run_id="previous",
        )
    )
    return record["skill_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "failure",
        "unassigned",
        "degraded",
        "empty",
        "empty_sources",
        "failed_receipt",
        "stopped",
        "blocked",
    ],
)
async def test_failed_delivery_never_becomes_a_lesson(host, case):
    active = plan("unknown_worker" if case == "unassigned" else "risk_analyst")
    result = await execute(active, ok=case != "failure")
    if case == "degraded":
        result["task_graph_execution"]["node_outputs"]["PRIVATE_STEP"]["degraded"] = True
    if case == "empty":
        result["final_output"] = {}
    if case == "empty_sources":
        result["final_output"]["sources"] = []
    if case == "failed_receipt":
        result["receipts"] = [dict(status="failed", ok=False, command_id="x")]
    if case in ("stopped", "blocked"):
        result["status"] = case
    final = await finish(host, active, result)
    assert final["critic_final"]["ok"] is False
    assert final["skill_learning"]["status"] == "ineligible"
    host.memory.persist_run_artifacts.assert_not_awaited()
    assert not await host.store.list_all()


@pytest.mark.asyncio
async def test_replan_collects_only_active_structure_without_original_text(host):
    active = plan()
    final = await finish(host, active, await execute(active), prior=plan("system_engineer"))
    assert final["orchestrator_plan"] == active.output
    assert final["skill_learning"] == {
        "status": "pending_review",
        "candidate": {"steps": STEPS},
    }
    assert not await host.store.list_all()
    assert (
        host.memory.save_run_context.await_args.kwargs["data"]["skill_learning"] == final["skill_learning"]
    )


@pytest.mark.asyncio
async def test_disabled_memory_prevents_candidates_and_feedback(host):
    key = await skill(host)
    assert key in await inject(host)
    active = plan(adopted=key)
    final = await finish(host, active, await execute(active), memory=False)
    assert "skill_learning" not in final
    assert (await host.store.get(key))["usage_count"] == 0
    host.memory.save_run_context.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "shown",
        "failed",
        "changed_plan",
        "changed_version",
        "explicit",
        "new_attempt",
        "not_shown",
    ],
)
async def test_only_adopted_current_method_gets_credit(host, case):
    key = await skill(host)
    if case != "not_shown":
        assert key in await inject(host)
        assert host.tracker.get_tracked_skills("run") == []
        assert (
            await host.tracker.update_after_execution(run_id="run", execution_success=True, critic_ok=True)
            == []
        )
    if case == "new_attempt":
        host.tracker.track_injection("run", {})
    if case == "changed_version":
        await host.store.update(key, {"summary": "a different read procedure"})
    active = plan(
        role="system_engineer" if case == "changed_plan" else "risk_analyst",
        adopted=None if case == "shown" else key,
    )
    final = await finish(host, active, await execute(active, ok=case != "failed"))
    actual = await host.store.get(key)
    expected = case == "explicit"
    assert actual["usage_count"] == int(expected)
    assert actual["confidence"] == pytest.approx(0.95 if expected else 0.9)
    assert (final["skill_learning"]["status"] == "verified_use") == expected
    assert not host.tracker.get_tracked_skills("run")


@pytest.mark.asyncio
async def test_feedback_is_bound_to_confirmed_version_even_during_store_update(host, monkeypatch):
    key = await skill(host)
    assert key in await inject(host)
    host.tracker.track_usage(key, run_id="run", phase="planning")
    assert host.tracker.get_tracked_skills("run") == []
    assert await host.tracker.confirm_method("run", key, STEPS)
    original = host.store.update_confidence

    async def replace_before_update(*args, **kwargs):
        await host.store.update(key, {"summary": "another procedure, same ID"})
        return await original(*args, **kwargs)

    monkeypatch.setattr(host.store, "update_confidence", replace_before_update)
    assert await host.tracker.update_after_execution(
        run_id="run", execution_success=True, critic_ok=True,
    ) == []
    assert (await host.store.get(key))["usage_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["auto", "revision"])
async def test_unreviewed_skill_is_retained_but_not_injected_or_viewable(host, origin, monkeypatch):
    key = await skill(host, origin)
    assert await host.store.get(key)
    assert key not in await inject(host)
    monkeypatch.setattr(skill_view_tool, "_skill_store", host.store)
    for query in [dict(skill_id=key), dict(skill_name="check delta")]:
        with pytest.raises(KeyError):
            skill_view_tool.skill_view_handler(query)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bound", "different_command", "different_run", "missing", "unusable", "same_ticket"])
async def test_real_exposure_read_bound_to_delegate_and_receipt(host, case, monkeypatch):
    p = dict(security_id="X", currency="USD", quantity=1, delta=-709.5)
    monkeypatch.setattr(
        tool_executor.positions_repository,
        "fetch_positions_by_desk_for_monitoring",
        lambda desk: [] if case == "unusable" else [p],
    )
    watchdog = ToolCallWatchdog()
    monkeypatch.setattr(tool_executor, "get_tool_call_watchdog", lambda: watchdog)
    active = plan(check=True)
    if case == "same_ticket":
        monkeypatch.setitem(TASK, "run_context", {"run_id": "run"})
        monkeypatch.setitem(TASK, "run_id", "previous-attempt")
    result = await execute(active)
    assert result["status"] == "completed"
    if case == "different_command":
        result["receipts"][0]["command_id"] = "other"
    elif case == "different_run":
        result["receipts"][0]["run_id"] = "prior"
    elif case == "missing":
        result["receipts"].clear()
    final = await finish(host, active, result)
    learning = final["skill_learning"]
    if case in ("bound", "same_ticket"):
        assert result["receipts"][0]["run_id"] == "run"
        assert result["receipts"][0]["outputs"]["result"]["breaches"]
        assert learning["candidate"]["steps"] == [
            dict(description="monitor_desk_exposure", kind="tool_call", depends_on=[]),
            dict(description="risk_analyst", kind="delegate", depends_on=[0]),
            dict(description="finalize", kind="finalize", depends_on=[0, 1]),
        ]
    else:
        assert learning["status"] == "ineligible"
