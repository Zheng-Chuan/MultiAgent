"""Pause an actionable alert request before planning if its scope is incomplete."""

from __future__ import annotations

import os

from riskagent_backend.services.alert_preflight import clarify, missing_context
from .alert_continuation import AlertJournal, requested_goal
from .workflow_agent_results import new_placeholder_result
from .workflow_result_builder import build_workflow_result


def unresolved_alert(task: dict, intent: dict) -> dict | None:
    """The classifier helps route the request. It cannot supply authoritative fields."""
    payload = task.get("payload") if isinstance(task.get("payload"), dict) else task
    text = payload.get("content")
    if not isinstance(text, str) or not any(
        k in text for k in ("告警", "预警", "警报")
    ):
        return None
    goal = requested_goal(text)
    if goal not in ("write", "request", "resume"):
        return None
    action = intent.get("primary_intent_type")
    if action not in {
        "create_alert",
        "request_approval",
        "conditional_action",
        "recover",
    }:
        return None
    missing = missing_context(task)
    if not missing:
        return None
    result = clarify(*missing)
    # A recovery cannot be converted into a new alert command.
    result["requested_goal"] = goal
    result["requested_action"] = action
    result["task_graph_completed"] = False
    if goal == "resume":
        result["summary"] += " 恢复操作还需核对原挂起命令。"
    return result


async def pause_before_planning(state, runtime_task_store, decision):
    """Record the unmet precondition. No action, evidence, approval or success is invented."""
    path = os.getenv("RISKAGENT_ALERT_JOURNAL")
    step_id = "alert_context"
    if path:
        token = AlertJournal(path).pause(
            task=state.task,
            step_id=step_id,
            missing=decision["missing_fields"],
            completed=[],
            receipts=[],
        )
        if token:
            decision["continuation_id"] = token
    result = dict(
        status="blocked",
        final_output=decision,
        receipts=[],
        task_graph_execution=dict(
            status="blocked",
            blocked_step_id=step_id,
            completed_steps=[],
            errors=["needs_clarification"],
        ),
    )

    def skipped(name):
        return new_placeholder_result(output={"status": "not_started"}, agent_name=name)

    await runtime_task_store.set_current_agent(task_id=state.task_id, agent_id=None)
    return build_workflow_result(
        run_id=state.run_id,
        task=state.task,
        run_context=state.run_context,
        memory_enabled=state.memory_enabled,
        private_memory_enabled=state.private_memory_enabled,
        planning_memory=state.planning_memory,
        resume_request=state.resume_request,
        persisted_memory={},
        intent_result=state.intent_result,
        orchestrator_result=skipped("orchestrator"),
        critic_result=skipped("critic"),
        critic_final_result=skipped("critic"),
        engineer_result=skipped("system_engineer"),
        analyst_result=skipped("risk_analyst"),
        execution_result=result,
        replan_details=None,
        route_decision=state.route_decision,
        start_time=state.start_time,
    )
