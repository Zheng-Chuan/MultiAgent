"""
工作流阶段 3: 规划 (Orchestrator + Critic + Replan).

从 proactive_workflow._run_internal 提取:
- Orchestrator 上下文构建 (含 Skill 注入与使用跟踪)
- Critic 计划评审调用 (兼容旧签名的逐级降级)
- 首次规划 / resume 占位 / Critic 拒绝后的 replan
"""

from __future__ import annotations

import logging
from typing import Any

from riskagent_backend.contracts.task_graph import append_replan_subgraph
from riskagent_backend.orchestration.ticket_intent import current_operation
from riskagent_backend.orchestration.workflow_agent_results import (
    ensure_proactive_result,
    extend_orchestrator_context,
    new_placeholder_result,
    normalize_orchestrator_result,
    sync_planned_task_graph,
)
from riskagent_backend.orchestration.workflow_memory import persist_plan_memory
from riskagent_backend.orchestration.workflow_resume import (
    build_replan_reason,
    should_replan,
)
from riskagent_backend.orchestration.workflow_state import WorkflowRunState
from riskagent_backend.skills import SkillInjector

logger = logging.getLogger(__name__)


def _ensure_governed_side_effect_step(
    *,
    task: dict[str, Any],
    plan_output: dict[str, Any],
) -> dict[str, Any]:
    """Ensure side-effect alert tasks route through deterministic write_alert HITL gating."""
    if not isinstance(plan_output, dict):
        return plan_output
    payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
    has_side_effect = payload.get("has_side_effect") is True or task.get("has_side_effect") is True
    if not has_side_effect:
        return plan_output
    content = str(payload.get("content") or task.get("content") or "").strip()
    lowered = content.lower()
    if not any(tok in lowered for tok in ("告警", "alert", "write_alert", "submit_alerts")):
        return plan_output

    graph = plan_output.get("task_graph") if isinstance(plan_output.get("task_graph"), dict) else plan_output
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else None
    if nodes is None:
        return plan_output
    if any(
        isinstance(n, dict)
        and str(n.get("kind") or "") == "tool_call"
        and str(n.get("tool_name") or "") in {"write_alert", "submit_alerts"}
        for n in nodes
    ):
        return plan_output

    existing_ids = {str(n.get("step_id") or "") for n in nodes if isinstance(n, dict)}
    hitl_step_id = "step_hitl_write_alert"
    suffix = 1
    while hitl_step_id in existing_ids:
        hitl_step_id = f"step_hitl_write_alert_{suffix}"
        suffix += 1

    hitl_node: dict[str, Any] = {
        "step_id": hitl_step_id,
        "kind": "tool_call",
        "tool_name": "write_alert",
        "target_agent": "manager",
        "reason": "Governed HITL side-effect gate for alert write",
        "params": {
            "reason": content[:200] or "side_effect_alert_write",
        },
    }
    hitl_plan_step = {
        "step_id": hitl_step_id,
        "kind": "tool_call",
        "tool_name": "write_alert",
        "target_agent": "manager",
        "reason": "Governed HITL side-effect gate for alert write",
        "params": dict(hitl_node["params"]),
    }

    finalize_idx = next(
        (i for i, n in enumerate(nodes) if isinstance(n, dict) and str(n.get("kind") or "") == "finalize"),
        None,
    )
    edges = graph.get("edges") if isinstance(graph.get("edges"), list) else []

    if finalize_idx is not None:
        fin_node = nodes[finalize_idx]
        fin_id = str(fin_node.get("step_id") or "")
        fin_parent = fin_node.get("parent_id")
        if isinstance(fin_parent, str) and fin_parent.strip():
            hitl_node["parent_id"] = fin_parent.strip()
        fin_node["parent_id"] = hitl_step_id
        updated_edges = []
        redirected = False
        for edge in edges:
            if isinstance(edge, dict) and str(edge.get("to_step_id") or "") == fin_id:
                src = str(edge.get("from_step_id") or "")
                if src:
                    updated_edges.append({**edge, "to_step_id": hitl_step_id})
                    redirected = True
            else:
                updated_edges.append(edge)
        if not redirected and finalize_idx > 0:
            prev_id = str(nodes[finalize_idx - 1].get("step_id") or "")
            if prev_id:
                updated_edges.append({"from_step_id": prev_id, "to_step_id": hitl_step_id})
        updated_edges.append({"from_step_id": hitl_step_id, "to_step_id": fin_id})
        graph["edges"] = updated_edges
        nodes.insert(finalize_idx, hitl_node)
    else:
        if nodes:
            prev_id = str(nodes[-1].get("step_id") or "")
            if prev_id:
                hitl_node["parent_id"] = prev_id
                edges.append({"from_step_id": prev_id, "to_step_id": hitl_step_id})
        graph["edges"] = edges
        nodes.append(hitl_node)

    plan_steps = plan_output.get("plan_steps")
    if isinstance(plan_steps, list):
        p_idx = next(
            (i for i, s in enumerate(plan_steps) if isinstance(s, dict) and str(s.get("kind") or "") == "finalize"),
            None,
        )
        if p_idx is not None:
            plan_steps.insert(p_idx, hitl_plan_step)
        else:
            plan_steps.append(hitl_plan_step)

    return plan_output


async def build_orchestrator_context(
    *,
    skill_store: Any,
    skill_usage_tracker: Any,
    phase: str,
    task: dict[str, Any],
    intent: dict[str, Any],
    memory_enabled: bool,
    planning_memory: dict[str, Any],
    run_id: str | None = None,
) -> dict[str, Any]:
    """构建编排上下文: phase/intent + 规划记忆摘要 + Skill 注入."""
    context: dict[str, Any] = {"phase": phase, "intent": intent}
    if memory_enabled:
        context["memory"] = planning_memory.get("summary", {})
    # Skill 注入: 以结构化 few-shot 形式增强规划能力
    try:
        # Do not credit an earlier attempt if re-planning fails to load skills.
        if run_id is not None and skill_usage_tracker is not None:
            skill_usage_tracker.clear_tracking(run_id)
        skill_injector = SkillInjector(skill_store)
        intent_str: str | None = None
        if isinstance(intent, dict):
            intent_str = intent.get("primary_intent_type") or intent.get("type")
        skill_payload = await skill_injector.retrieve_applicable_skills(
            task=task,
            intent=intent_str if isinstance(intent_str, str) else None,
            skill_enabled=memory_enabled,
        )
        context["skills"] = skill_payload
        if run_id is not None and skill_usage_tracker is not None:
            skill_usage_tracker.track_injection(run_id, skill_injector.last_injected_versions)
    except Exception as exc:
        logger.warning("Skill injection failed: %s", exc)
        context["skills"] = {
            "skill_enabled": memory_enabled,
            "skills": [],
            "skill_count": 0,
            "injection_summary": f"Skill injection error: {exc}",
        }
    return context


async def call_critic_review(
    *,
    critic_agent: Any,
    task: dict[str, Any],
    orchestrator: dict[str, Any],
    receipts: list[dict[str, Any]] | None = None,
    final_output: dict[str, Any] | None = None,
    phase: str = "plan_review",
) -> Any:
    """兼容旧签名并统一向 critic 透传 receipt 上下文."""
    try:
        return ensure_proactive_result(
            await critic_agent.review(
                task=task,
                orchestrator=orchestrator,
                receipts=receipts,
                final_output=final_output,
                phase=phase,
            ),
            agent_name="critic",
        )
    except TypeError as exc:
        if "unexpected keyword argument" not in str(exc):
            raise
        try:
            return ensure_proactive_result(
                await critic_agent.review(
                    task=task,
                    orchestrator=orchestrator,
                    receipts=receipts,
                ),
                agent_name="critic",
            )
        except TypeError as inner_exc:
            if "unexpected keyword argument" not in str(inner_exc):
                raise
            return ensure_proactive_result(
                await critic_agent.review(
                    task=task,
                    orchestrator=orchestrator,
                ),
                agent_name="critic",
            )


def _include_alert_hint(context, task, host, mandate=None):
    """Refresh server scope on every plan. Never downgrade a bound operation."""
    context.pop("host_alert", None)
    goal = current_operation(host, task)
    if mandate is not None and mandate.operation != goal:
        raise RuntimeError("GOVERNED_ALERT_CONTEXT_CHANGED")
    if goal is not None:
        context["host_alert"] = goal


def _has_alert_step(output):
    from riskagent_backend.orchestration.tool_registry import hosted_alert_owner

    graph = output.get("task_graph") or output
    candidates = [
        n for n in graph.get("nodes", [])
        if isinstance(n, dict) and n.get("tool_name") in ("write_alert", "submit_alerts")
    ]
    return (
        len(candidates) == 1 and candidates[0].get("kind") == "tool_call"
        and candidates[0].get("tool_name") == "write_alert"
        and candidates[0].get("target_agent") in (None, hosted_alert_owner())
    )


def bind_pending_step(output, step):
    """Keep the identity of an isolated write on resume, without changing its data or dependencies."""
    from copy import deepcopy

    if not isinstance(step, str) or not step.strip() or not _has_alert_step(output):
        return False
    proposed = deepcopy(output)
    graph = proposed.get("task_graph") or proposed
    nodes = graph["nodes"]
    write = next(n for n in nodes if n.get("tool_name") == "write_alert")
    old = write.get("step_id")
    edges = graph.get("edges") or []
    plans = proposed.get("plan_steps") or []
    if (
        not isinstance(old, str) or not old.strip()
        or sum(n.get("step_id") == old for n in nodes) != 1
        or any(n.get("step_id") == step for n in nodes + plans)
        or any(e.get("to_step_id") == old for e in edges)
        or any(n.get("step_id") == old and (
            n.get("parent_id") or n.get("depends_on")
            or n.get("tool_name") not in (None, "write_alert")
        ) for n in nodes + plans)
    ):
        return False
    for node in nodes + plans:
        for key in ("step_id", "parent_id"):
            if node.get(key) == old:
                node[key] = step
        if isinstance(node.get("depends_on"), list):
            node["depends_on"] = [step if v == old else v for v in node["depends_on"]]
    for edge in edges:
        if edge.get("from_step_id") == old:
            edge["from_step_id"] = step
    output.update(proposed)
    return True


def _restore_identity(task, output, host):
    lookup = getattr(host, "pending_step", None)
    if callable(lookup) and isinstance(output, dict) and _has_alert_step(output):
        step = lookup(task)
        planned = getattr(host, "planned_step", None)
        if not step and callable(planned):
            step = planned(task)
        bind_pending_step(output, step)


def _matches_alert_plan(context, output):
    if not _has_alert_step(output):
        return False
    # A verified ticket only covers the service's own evidence. Reject a
    # broader proposal intact, including extra reads in either representation.
    graph = output.get("task_graph") or output
    action = next(n for n in graph["nodes"] if n.get("tool_name") == "write_alert")
    key = action.get("step_id")
    for steps in (graph["nodes"], output.get("plan_steps") or []):
        operations = [n for n in steps if n.get("kind") != "finalize" or n.get("tool_name")]
        if steps and (len(operations) != 1 or operations[0].get("step_id") != key
                      or operations[0].get("kind") != "tool_call"
                      or operations[0].get("tool_name") != "write_alert"
                      or operations[0].get("params")):
            return False
    return not any(
        n.get("parent_id") or n.get("depends_on")
        for n in graph["nodes"] + (output.get("plan_steps") or [])
        if n.get("step_id") == key
    ) and not any(e.get("to_step_id") == key for e in graph.get("edges") or [])


def _check_alert_plan(context, output, review):
    if not context.get("host_alert") or _matches_alert_plan(context, output):
        return
    # Use the existing one-shot replan. Never manufacture an execution step.
    issues = review.get("issues")
    review.update(ok=False, issues=[
        "Use only the ticket service for its own evidence. Block if any independent operation is required.",
        *(issues if isinstance(issues, list) else []),
    ])


async def run_planning_stage(
    *,
    state: WorkflowRunState,
    orchestrator_agent: Any,
    critic_agent: Any,
    runtime_task_store: Any,
    skill_store: Any,
    skill_usage_tracker: Any,
    memory_store: Any,
    alert_host: Any = None,
) -> None:
    """Step 3: Planning (Orchestrator + Critic + Replan)."""
    task = state.task
    run_id = state.run_id
    task_id = state.task_id
    replan_details: dict[str, Any] | None = None
    state.execution_state = state.resume_request.get("execution_state") if state.is_resume else None
    state.resume_from_step_id = (
        state.resume_request.get("resume_from_step_id")
        or (state.execution_state.get("failed_step_id") if isinstance(state.execution_state, dict) else None)
    ) if state.is_resume else None

    if state.is_resume:
        state.orchestrator_result = new_placeholder_result(
            output=state.resume_request.get("task_graph") if isinstance(state.resume_request.get("task_graph"), dict) else {},
            agent_name="orchestrator",
        )
        state.critic_result = new_placeholder_result(
            output={"ok": True, "resumed": True},
            agent_name="critic",
        )
        state.active_task_graph = state.resume_request.get("task_graph") if isinstance(state.resume_request.get("task_graph"), dict) else {}
        replan_details = {
            "trigger": "manual_resume",
            "reason": f"resume_from_step:{state.resume_from_step_id or 'unknown'}",
        }
    else:
        plan_context = await build_orchestrator_context(
            skill_store=skill_store,
            skill_usage_tracker=skill_usage_tracker,
            phase="plan",
            task=task,
            intent=state.intent_result.output,
            memory_enabled=state.memory_enabled,
            planning_memory=state.planning_memory,
            run_id=run_id,
        )
        _include_alert_hint(plan_context, task, alert_host, state.alert_mandate)
        state.orchestrator_result = normalize_orchestrator_result(
            ensure_proactive_result(
                await orchestrator_agent.orchestrate(
                    task=task,
                    context=extend_orchestrator_context(
                        task=task,
                        base_context=plan_context,
                    ),
                ),
                agent_name="orchestrator",
            )
        )
        _restore_identity(task, state.orchestrator_result.output, alert_host)
        if not plan_context.get("host_alert"):
            _ensure_governed_side_effect_step(task=task, plan_output=state.orchestrator_result.output)
        await sync_planned_task_graph(
            runtime_task_store=runtime_task_store,
            task_id=task_id,
            task_graph=dict(state.orchestrator_result.output.get("task_graph") or {}),
        )
        logger.info(
            "[ProactiveWorkflow] Plan created with %s steps and %s graph nodes",
            len(state.orchestrator_result.output.get("plan_steps", [])),
            len((state.orchestrator_result.output.get("task_graph") or {}).get("nodes", [])),
        )
        if state.memory_enabled:
            try:
                await persist_plan_memory(
                    memory_store=memory_store,
                    run_id=run_id,
                    task=task,
                    orchestrator_output=state.orchestrator_result.output,
                )
            except Exception as exc:
                logger.warning("[ProactiveWorkflow] Persist plan memory degraded: %s", exc)

        state.critic_result = await call_critic_review(
            critic_agent=critic_agent,
            task=task,
            orchestrator=state.orchestrator_result.output,
        )
        logger.info("[ProactiveWorkflow] Review completed: ok=%s", state.critic_result.output.get('ok'))
        await runtime_task_store.set_current_agent(task_id=task_id, agent_id="critic")

        state.active_task_graph = state.orchestrator_result.output
        _check_alert_plan(plan_context, state.active_task_graph, state.critic_result.output)
        if should_replan(state.critic_result.output):
            logger.info("[ProactiveWorkflow] Critic rejected plan. Starting replan")
            replan_base = await build_orchestrator_context(
                skill_store=skill_store,
                skill_usage_tracker=skill_usage_tracker,
                phase="replan",
                task=task,
                intent=state.intent_result.output,
                memory_enabled=state.memory_enabled,
                planning_memory=state.planning_memory,
                run_id=run_id,
            )
            _include_alert_hint(replan_base, task, alert_host, state.alert_mandate)
            if plan_context.get("host_alert") != replan_base.get("host_alert"):
                raise RuntimeError("GOVERNED_ALERT_CONTEXT_CHANGED")
            replan_result = normalize_orchestrator_result(
                ensure_proactive_result(
                    await orchestrator_agent.orchestrate(
                        task=task,
                        context=extend_orchestrator_context(
                            task=task,
                            base_context={
                                "phase": "replan",
                                **replan_base,
                                "critic": state.critic_result.output,
                                "prior_orchestrator_plan": state.orchestrator_result.output,
                                "prior_task_graph": state.active_task_graph,
                            },
                        ),
                    ),
                    agent_name="orchestrator",
                )
            )
            if plan_context.get("host_alert"):
                # No operation has run. The rejected graph is evidence, never a
                # predecessor of the revised command. Keep both proposals in
                # the audit trail but authorize only a fresh, reviewed graph.
                _restore_identity(task, replan_result.output, alert_host)
                if not _matches_alert_plan(replan_base, replan_result.output):
                    raise RuntimeError("GOVERNED_ALERT_STEP_MISSING_OR_AMBIGUOUS")
            else:
                _ensure_governed_side_effect_step(task=task, plan_output=replan_result.output)
            recheck = await call_critic_review(
                critic_agent=critic_agent,
                task=task,
                orchestrator=replan_result.output,
            )
            if not recheck.ok or recheck.output.get("ok") is not True:
                if plan_context.get("host_alert"):
                    raise RuntimeError("GOVERNED_ALERT_REPLAN_REJECTED")
                raise RuntimeError("REPLAN_REJECTED")
            if plan_context.get("host_alert"):
                state.active_task_graph = replan_result.output
            else:
                # Preserve the replan marker for tracing, never the rejected
                # operations. Use the reviewed graph with its original edges.
                state.active_task_graph = append_replan_subgraph(
                    {},
                    replan_result.output["task_graph"],
                    reason=build_replan_reason(state.critic_result.output),
                )
            await sync_planned_task_graph(
                runtime_task_store=runtime_task_store,
                task_id=task_id,
                task_graph=dict(state.active_task_graph.get("task_graph") or state.active_task_graph)
                if plan_context.get("host_alert") else dict(state.active_task_graph),
            )
            replan_details = {
                "trigger": "critic_rejected",
                "reason": build_replan_reason(state.critic_result.output),
                "orchestrator_plan": replan_result.output,
            }
            replan_details["rejected_plan"] = state.orchestrator_result.output
            replan_details["rejected_review"] = state.critic_result.output
            state.orchestrator_result = replan_result
            state.critic_result = recheck
            logger.info(
                "[ProactiveWorkflow] Replan completed with %s nodes",
                len(state.active_task_graph.get("nodes", [])) if isinstance(state.active_task_graph, dict) else 0,
            )
        if isinstance(state.active_task_graph, dict):
            from riskagent_backend.services.metric_method import route_method
            if plan_context.get("host_alert"):
                if not state.critic_result.ok or state.critic_result.output.get("ok") is not True:
                    raise RuntimeError("GOVERNED_ALERT_REVIEW_INCOMPLETE")
            else:
                route_method(task, state.active_task_graph)
            _restore_identity(task, state.active_task_graph, alert_host)
            if plan_context.get("host_alert") and not _matches_alert_plan(plan_context, state.active_task_graph):
                raise RuntimeError("GOVERNED_ALERT_STEP_MISSING_OR_AMBIGUOUS")
            await sync_planned_task_graph(
                runtime_task_store=runtime_task_store,
                task_id=task_id,
                task_graph=dict(state.active_task_graph.get("task_graph") or state.active_task_graph),
            )
    state.replan_details = replan_details
