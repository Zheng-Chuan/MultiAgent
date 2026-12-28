"""统一多 Agent 工作流门面.

该模块提供与文档口径一致的统一入口, 实际执行仍委托给 proactive workflow.
"""

from __future__ import annotations

from typing import Any


async def submit_user_task(*, task: dict[str, Any], order=None) -> dict[str, Any]:
    """One boundary for REST, gateway and evaluation. Authority is never serialized."""
    if order is None:
        from riskagent_backend.services.alert_outcome import annotate

        result = await run_user_task(task=task)
        final = result.get("final_output") if isinstance(result, dict) else None
        if isinstance(final, dict) and (final.get("requested_goal") or final.get("goal")):
            return annotate(result)
        return result
    from .order_submission import OrderSubmission

    if not isinstance(order, OrderSubmission):
        raise PermissionError("Invalid submission capability")
    payload = task.get("payload")
    if (not isinstance(payload, dict) or payload.get("context", {}) != {}
            or task.get("context", {}) != {} or task.get("resume") is not None
            or task.get("content", payload.get("content")) != payload.get("content")):
        raise PermissionError("Untrusted scope")
    return await order.run(payload.get("content"))


async def run_user_task(
    *,
    task: dict[str, Any],
    alert_host=None,
    event_directory=None,
    journal=None,
    continuation_id: str | None = None,
) -> dict[str, Any]:
    """Route an authenticated work order separately from ordinary user tasks.

    Only the server injects service objects. No client field enables this route.
    """
    if event_directory is not None:
        if alert_host is not None:
            raise ValueError("choose one alert authority")
        from .upstream import run_order

        return await run_order(task, event_directory, journal, continuation_id)
    if journal is not None or continuation_id is not None:
        raise ValueError("event directory required for scoped continuations")

    from riskagent_backend.orchestration.proactive_workflow import (
        run_proactive_workflow,
    )

    if alert_host is not None:
        return await run_proactive_workflow(task=task, alert_host=alert_host)
    return await run_proactive_workflow(task=task)


async def run_scoped_alert(*, task: dict[str, Any], directory) -> dict[str, Any]:
    """Use an authenticated directory before invoking any planner or model.

    An inconclusive lookup cannot fall back to unscoped dispatch. A resume
    requires a matching original frozen operation and an unexpired ticket.
    """
    import asyncio
    from copy import deepcopy

    request = deepcopy(task)
    host = await asyncio.to_thread(directory.bind, request)
    if host is None:
        return {
            "status": "blocked",
            "final_output": {
                "decision": "needs_clarification",
                "missing_fields": ["verified_event"],
            },
        }
    return await run_user_task(task=request, alert_host=host)


async def run_market_ticket(*, resolve, open_session, assess, choose, describe, question, budget=5):
    """Server-bound review only. A client task cannot select a desk or enable this route."""
    import asyncio

    from .market_inquiry import inquire_market

    return await asyncio.to_thread(
        inquire_market, resolve=resolve, open_session=open_session, assess=assess,
        choose=choose, describe=describe, question=question, budget=budget,
    )


async def run_alert_ticket(*, host, owner: str, task_id: str, step_id: str):
    """Dispatch a service-owned ticket, including recovery of an original hold.

    The authenticated adapter provides identifiers and dependencies separately.
    Never reconstruct the ticket from user text, model output or scenario tags.
    """
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor

    session = host.load(owner, task_id, step_id)
    if not session:
        return {"status": "blocked", "final_output": {"decision": "denied"}}
    task = dict(
        task_id=task_id, session_id=owner, payload=dict(content=session.instruction)
    )
    node = dict(
        step_id=step_id,
        kind="tool_call",
        target_agent="manager",
        tool_name="write_alert",
        reason="Authorized alert service ticket",
        status="pending",
        params={},
        timeout_ms=180000,
        retry_budget=0,
    )
    return await TaskGraphExecutor(delegate_handlers={}, alert_host=host).execute(
        task=task,
        task_graph=dict(schema_version="task_graph.v1", nodes=[node], edges=[]),
    )


async def start_from_event(
    *,
    event: dict[str, Any],
    candidate_agents: list[str] | None = None,
) -> dict[str, Any]:
    """执行系统事件入口."""
    from riskagent_backend.orchestration.proactive_workflow import (
        get_proactive_workflow,
    )

    workflow = get_proactive_workflow()
    return await workflow.start_from_event(
        event=event,
        candidate_agents=candidate_agents,
    )


__all__ = ["submit_user_task", "run_user_task", "run_scoped_alert", "run_alert_ticket", "run_market_ticket", "start_from_event"]
