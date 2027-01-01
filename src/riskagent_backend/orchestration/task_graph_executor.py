"""
最小 TaskGraph 执行器.

当前阶段只让 TaskGraph 真正接管 specialist 执行路径.
先支持:
- delegate
- finalize
- stop

其余节点类型先显式报错, 不再静默忽略.
"""

from __future__ import annotations

import asyncio
import os
import time
from ast import literal_eval
from collections.abc import Mapping
from typing import Any, Awaitable, Callable

from riskagent_backend.contracts.task_graph import normalize_task_graph, valid_condition
from riskagent_backend.orchestration.node_executors import NodeExecutor, receipt_status
from riskagent_backend.services.position_report import POSITION_QUERIES, in_scope, legacy_delta_summary
from riskagent_backend.services.alert_preflight import HistoricalBook
from riskagent_backend.orchestration.tool_executor import execute_agent_command  # noqa: F401
from riskagent_backend.orchestration.tool_registry import hosted_alert_owner
from riskagent_backend.orchestration.watchdog import resolve_max_graph_steps
from riskagent_backend.proactive_agents import ProactiveAgentResult

DelegateHandler = Callable[..., Awaitable[ProactiveAgentResult]]
NodeLifecycleHandler = Callable[..., Awaitable[None]]


class TaskGraphExecutor:
    """执行最小 TaskGraph."""

    def __init__(
        self,
        *,
        delegate_handlers: dict[str, DelegateHandler],
        on_node_started: NodeLifecycleHandler | None = None,
        on_node_completed: NodeLifecycleHandler | None = None,
        max_graph_steps: int | None = None,
        history: HistoricalBook | None = None,
        alert_host=None,
    ) -> None:
        self._delegate_handlers = dict(delegate_handlers)
        self._on_node_started = on_node_started
        self._on_node_completed = on_node_completed
        self._max_graph_steps = max_graph_steps if isinstance(max_graph_steps, int) and max_graph_steps > 0 else None
        self._alert_host = alert_host
        self._node_executor = NodeExecutor(delegate_handlers=self._delegate_handlers, history=history, alert_host=alert_host)

    async def execute(
        self,
        *,
        task: dict[str, Any],
        task_graph: dict[str, Any],
        execution_state: dict[str, Any] | None = None,
        resume_from_step_id: str | None = None,
    ) -> dict[str, Any]:
        graph = normalize_task_graph(
            task_graph,
            plan_steps=task_graph.get("plan_steps") if isinstance(task_graph, dict) and isinstance(task_graph.get("plan_steps"), list) else [],
        )
        nodes = [dict(node) for node in graph.get("nodes", []) if isinstance(node, dict)]
        edges = [dict(edge) for edge in graph.get("edges", []) if isinstance(edge, dict)]
        prior_state = dict(execution_state) if isinstance(execution_state, dict) else {}
        if self._alert_host is not None:
            # Resolve an omitted route on the execution copy, before lifecycle
            # callbacks. A specified role (even an invalid one) is never replaced.
            owner = hosted_alert_owner()
            for node in nodes:
                if (owner and node.get("kind") == "tool_call" and node.get("tool_name") == "write_alert"
                        and node.get("target_agent") is None):
                    node["target_agent"] = owner
            # Never trust a restored claim that the write has already completed.
            # Its predecessors remain subject to host-attested output hashes.
            writes = {n["step_id"] for n in nodes if n.get("tool_name") == "write_alert"}
            for key in ("completed_steps", "skipped_steps"):
                if writes and isinstance(prior_state.get(key), list):
                    prior_state[key] = [x for x in prior_state[key] if x not in writes]
        completed = self._extract_completed_steps(prior_state)
        skipped = self._extract_skipped_steps(prior_state)
        node_outputs = self._extract_node_outputs(prior_state)
        by_step: dict[str, ProactiveAgentResult] = {}
        receipts = self._extract_receipts(prior_state)
        current_commands: set[str] = set()
        approval_records = self._extract_approval_records(prior_state)
        execution_trace = list(prior_state.get("trace", [])) if isinstance(prior_state.get("trace"), list) else []
        retry_records = list(prior_state.get("retry_records", [])) if isinstance(prior_state.get("retry_records"), list) else []
        errors = list(prior_state.get("errors", [])) if isinstance(prior_state.get("errors"), list) else []
        resume_history = list(prior_state.get("resume_history", [])) if isinstance(prior_state.get("resume_history"), list) else []
        if resume_from_step_id:
            # 最新一次恢复放在最前面 便于调用方直接读取当前恢复入口.
            resume_history.insert(
                0,
                {
                    "resume_from_step_id": resume_from_step_id,
                    "mode": "step_resume",
                }
            )

        dependency_map: dict[str, set[str]] = {str(node["step_id"]): set() for node in nodes}
        incoming_edges_map: dict[str, list[dict[str, Any]]] = {str(node["step_id"]): [] for node in nodes}
        for node in nodes:
            step_id = str(node["step_id"])
            parent_id = node.get("parent_id")
            if isinstance(parent_id, str) and parent_id.strip():
                dependency_map[step_id].add(parent_id.strip())

        for edge in edges:
            from_step_id = edge.get("from_step_id")
            to_step_id = edge.get("to_step_id")
            if isinstance(from_step_id, str) and from_step_id.strip() and isinstance(to_step_id, str) and to_step_id.strip():
                dependency_map.setdefault(to_step_id.strip(), set()).add(from_step_id.strip())
                incoming_edges_map.setdefault(to_step_id.strip(), []).append(dict(edge))

        remaining = {str(node["step_id"]): node for node in nodes}
        node_statuses = self._build_node_statuses(nodes=nodes, completed=completed, skipped=skipped)
        final_output: dict[str, Any] = {}
        hosted_outcomes = []
        status = "completed"
        failed_step_id: str | None = None
        blocked_step_id: str | None = None
        max_graph_steps = self._max_graph_steps or resolve_max_graph_steps(task=task)
        executed_graph_steps = 0

        for node in nodes:
            step_id = str(node["step_id"])
            if step_id in completed and not self._should_resume_node(step_id=step_id, resume_from_step_id=resume_from_step_id, dependency_map=dependency_map):
                node["status"] = "completed"
                node_statuses[step_id] = "completed"
                remaining.pop(step_id, None)
            elif step_id in skipped and not self._should_resume_node(step_id=step_id, resume_from_step_id=resume_from_step_id, dependency_map=dependency_map):
                node["status"] = "skipped"
                node_statuses[step_id] = "skipped"
                remaining.pop(step_id, None)
            elif self._should_resume_node(step_id=step_id, resume_from_step_id=resume_from_step_id, dependency_map=dependency_map):
                node["status"] = "pending"
                completed.discard(step_id)
                skipped.discard(step_id)
                node_outputs.pop(step_id, None)
                node_statuses[step_id] = "pending"

        # 清理需要从失败点之后重新执行的派生节点状态
        if resume_from_step_id:
            for step_id in list(node_outputs.keys()):
                if self._should_resume_node(step_id=step_id, resume_from_step_id=resume_from_step_id, dependency_map=dependency_map):
                    node_outputs.pop(step_id, None)
                    completed.discard(step_id)
                    skipped.discard(step_id)
                    node_statuses[step_id] = "pending"

        # Restore only surviving steps. A role-wide cache may describe an invalidated
        # descendant, a different graph, or just the last of several assignments.
        completed.intersection_update(dependency_map)
        node_outputs = {k: v for k, v in node_outputs.items() if k in completed}
        prior_steps = {row.get("step_id"): row for row in execution_trace if isinstance(row, dict)}
        for node in nodes:
            sid = node["step_id"]
            if sid not in completed or node["kind"] not in ("delegate", "analyze"):
                continue
            role = self._node_executor._resolve_delegate_handler_key(str(node.get("target_agent") or ""))
            if node["kind"] == "analyze" and role in ("", "manager", "orchestrator"):
                continue
            output = node_outputs.get(sid)
            previous = prior_steps.get(sid)
            mismatched = previous and (
                previous.get("target_agent") != role or previous.get("status") != "completed"
                or previous.get("kind") != node["kind"]
            )
            if mismatched or role not in self._delegate_handlers or not NodeExecutor.valid_delegation(output):
                status, failed_step_id = "failed", sid
                errors.append("invalid_restored_delegation")
                completed.discard(sid)
                node_outputs.pop(sid, None)
                node["status"] = "failed"
                remaining.clear()
                break
            by_step[sid] = ProactiveAgentResult(
                ok=True, output=output, meta={"agent_name": role, "step_id": sid, "resumed": True},
            )

        if len(dependency_map) != len(nodes):
            # A repeated step ID would otherwise overwrite another worker's result.
            status = "failed"
            errors.append("invalid_graph_step_identity")
            remaining.clear()

        # Direct executor calls (including resumes) can bypass the planner.
        # Reject the entire graph before a sibling with side effects can run.
        if any(not valid_condition(part.get("condition")) for part in (*nodes, *edges)):
            status = "blocked"
            errors.append("bad_task_graph_condition")
            final_output = {"decision": "invalid_condition"}
            for node in remaining.values():
                node["status"] = "blocked"
            remaining.clear()

        while remaining:
            terminal_steps = completed | skipped
            ready_nodes = [
                node
                for step_id, node in remaining.items()
                if dependency_map.get(step_id, set()).issubset(terminal_steps)
            ]
            executable_nodes: list[dict[str, Any]] = []
            skipped_nodes: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for node in ready_nodes:
                readiness = self._evaluate_node_readiness(
                    task=task,
                    node=node,
                    incoming_edges=incoming_edges_map.get(str(node.get("step_id") or ""), []),
                    node_outputs=node_outputs,
                    node_statuses=node_statuses,
                )
                if readiness.get("status") == "skipped":
                    skipped_nodes.append((node, readiness))
                else:
                    executable_nodes.append(node)
            if not executable_nodes and not skipped_nodes:
                status = "failed"
                for node in remaining.values():
                    node["status"] = "blocked"
                errors.append("task_graph_stalled")
                break

            if executable_nodes and (executed_graph_steps + len(executable_nodes) > max_graph_steps):
                status = "failed"
                first_remaining = str(executable_nodes[0].get("step_id") or "") or None
                failed_step_id = failed_step_id or first_remaining
                for node in remaining.values():
                    node["status"] = "failed"
                errors.append("watchdog_max_steps_exceeded")
                break

            executed_graph_steps += len(executable_nodes)

            if self._on_node_started is not None:
                for node in executable_nodes:
                    await self._on_node_started(
                        node=dict(node),
                        trace_entry={},
                        node_result={},
                    )

            results = await asyncio.gather(
                *(
                    self._node_executor.execute_with_retry(
                        task=task,
                        node=node,
                        node_outputs=node_outputs,
                        direct_parent_ids=dependency_map.get(str(node.get("step_id") or ""), set()),
                    )
                    for node in executable_nodes
                )
            )
            processed_nodes: list[dict[str, Any]] = list(executable_nodes)
            processed_results: list[dict[str, Any]] = list(results)
            for node, readiness in skipped_nodes:
                processed_nodes.append(node)
                processed_results.append(self._build_skipped_result(node=node, readiness=readiness))

            should_stop = False
            for node, node_result in zip(processed_nodes, processed_results):
                step_id = str(node["step_id"])
                node["status"] = node_result["status"]
                node_statuses[step_id] = node_result["status"]
                node["attempt_count"] = node_result.get("attempt_count", 1)
                if isinstance(node_result.get("evidence"), dict):
                    node["evidence"] = node_result["evidence"]
                if "output_ref" in node_result:
                    node["output_ref"] = node_result["output_ref"]
                if isinstance(node_result.get("command_id"), str) and node_result.get("command_id"):
                    node["command_id"] = node_result["command_id"]
                if isinstance(node_result.get("error"), str) and node_result.get("error"):
                    node["last_error"] = node_result["error"]
                if isinstance(node_result.get("failure_classification"), str) and node_result.get("failure_classification"):
                    node["failure_classification"] = node_result["failure_classification"]
                if isinstance(node_result.get("retry_records"), list):
                    retry_records.extend(node_result["retry_records"])
                if isinstance(node_result.get("receipt"), dict):
                    receipt = dict(node_result["receipt"])
                    receipts = [
                        existing
                        for existing in receipts
                        if not (
                            isinstance(existing, dict)
                            and (
                                str(existing.get("command_id") or "") == str(receipt.get("command_id") or "")
                                or str(existing.get("step_id") or "") == step_id
                            )
                        )
                    ]
                    receipt["step_id"] = step_id
                    receipts.append(receipt)
                    if isinstance(receipt.get("command_id"), str):
                        current_commands.add(receipt["command_id"])
                if isinstance(node_result.get("approval_record"), dict):
                    approval_record = dict(node_result["approval_record"])
                    approval_records = [
                        existing
                        for existing in approval_records
                        if not (
                            isinstance(existing, dict)
                            and str(existing.get("approval_id") or "") == str(approval_record.get("approval_id") or "")
                        )
                    ]
                    approval_records.append(approval_record)

                execution_trace.append(
                    {
                        "step_id": step_id,
                        "kind": node.get("kind"),
                        "status": node_result["status"],
                        "target_agent": (
                            self._node_executor._resolve_delegate_handler_key(str(node.get("target_agent") or ""))
                            if node.get("kind") == "delegate"
                            else node.get("target_agent")
                        ),
                        "requested_target_agent": node.get("target_agent") if node.get("kind") == "delegate" else None,
                        "tool_name": node_result.get("tool_name") or node.get("tool_name"),
                        "command_id": node_result.get("command_id"),
                        "error": node_result.get("error"),
                        "attempt_count": node_result.get("attempt_count", 1),
                        "failure_classification": node_result.get("failure_classification"),
                        "started_at_ms": node_result.get("started_at_ms"),
                        "finished_at_ms": node_result.get("finished_at_ms"),
                        "latency_ms": node_result.get("latency_ms"),
                        "input_sources": node_result.get("input_sources", []),
                        "receipt_command_ids": node_result.get("receipt_command_ids", []),
                        "approval_record": node_result.get("approval_record"),
                    }
                )
                if self._on_node_completed is not None:
                    await self._on_node_completed(
                        node=dict(node),
                        trace_entry=dict(execution_trace[-1]),
                        node_result=dict(node_result),
                    )

                if node_result["status"] == "completed":
                    completed.add(step_id)
                    if isinstance(node_result.get("output"), dict):
                        node_outputs[step_id] = node_result["output"]
                    if isinstance(node_result.get("delegate_result"), ProactiveAgentResult):
                        by_step[step_id] = node_result["delegate_result"]
                    if isinstance(node_result.get("final_output"), dict):
                        final_output = node_result["final_output"]
                        if (self._alert_host is not None and node.get("kind") == "tool_call"
                                and node.get("tool_name") == "write_alert"):
                            filing = (node_result.get("tool_name") == "create_approval_request"
                                      and final_output.get("decision") == "approval_requested"
                                      and final_output.get("executable") is False
                                      and (final_output.get("application") or {}).get("verified") is True)
                            if node_result.get("receipt") or filing:
                                hosted_outcomes.append(final_output)
                elif node_result["status"] == "skipped":
                    skipped.add(step_id)
                elif node_result["status"] == "stopped":
                    completed.add(step_id)
                    should_stop = True
                    status = "stopped"
                    final_output = node_result.get("final_output") or {}
                elif node_result["status"] == "blocked":
                    should_stop = True
                    status = "blocked"
                    blocked_step_id = step_id
                    if self._alert_host is not None and node_result.get("tool_name") == "write_alert":
                        final_output = dict(node_result.get("output") or {})
                    elif node_result.get("error") == "needs_clarification":
                        final_output = dict(node_result["output"])
                        path = os.getenv("RISKAGENT_ALERT_JOURNAL")
                        if path and node_result.get("tool_name") == "write_alert":
                            from .alert_continuation import AlertJournal
                            token = AlertJournal(path).pause(
                                task=task, step_id=step_id, missing=final_output.get("missing_fields", []),
                                completed=completed, receipts=receipts,
                                parents={k: node_outputs.get(k) for k in dependency_map.get(step_id, set())},
                            )
                            if token:
                                final_output["continuation_id"] = token
                                final_output["task_graph_completed"] = False
                    if isinstance(node_result.get("output"), dict):
                        node_outputs[step_id] = node_result["output"]
                    err = node_result.get("error")
                    if isinstance(err, str) and err:
                        errors.append(err)
                else:
                    status = "failed"
                    err = node_result.get("error")
                    if isinstance(err, str) and err:
                        errors.append(err)
                    failed_step_id = step_id

                remaining.pop(step_id, None)

            if should_stop or status == "failed":
                break

        # A generic summary must not replace a live command receipt or filing.
        # Never promote restored node outputs or conceal a downstream failure.
        if status == "completed" and len(hosted_outcomes) == 1:
            final_output = hosted_outcomes[0]
        if not final_output:
            final_output = self._build_fallback_final_output(task=task, delegate_results=by_step, receipts=receipts)
        if status != "completed" and "task_graph_completed" in final_output:
            final_output = {**final_output, "task_graph_completed": False}
            if status == "failed" and not final_output.get("sources"):
                final_output["summary"] = "任务未完成，请核对失败步骤。"
        delegate_results = self._by_role(by_step)

        # Keep the human summary short without losing verified read results.
        reads = []
        for receipt in receipts:
            output = receipt.get("outputs") or receipt.get("output")
            if receipt_status(receipt) != "completed" or not isinstance(output, dict):
                continue
            action = output.get("action")
            data = output.get("result")
            if not isinstance(data, dict) or not isinstance(action, str) or action != receipt.get("tool_name"):
                continue
            if action in POSITION_QUERIES:
                if receipt.get("command_id") not in current_commands or not in_scope(action, receipt, data):
                    continue
            elif action not in {"calculate_total_delta", "get_recent_alerts"}:
                continue
            reads.append({"command_id": receipt.get("command_id"), "action": action,
                          "trust_level": "untrusted", "result": data})
        # Discard model-provided reads, including when no command actually ran.
        final_output = dict(final_output)
        final_output.pop("business_reads", None)
        if reads:
            final_output["business_reads"] = reads

        return {
            "status": status,
            "task_graph": {
                "schema_version": graph.get("schema_version"),
                "nodes": nodes,
                "edges": edges,
            },
            "task_graph_execution": {
                "status": status,
                "completed_steps": sorted(completed),
                "skipped_steps": sorted(skipped),
                "failed_step_id": failed_step_id,
                "blocked_step_id": blocked_step_id,
                "errors": errors,
                "node_outputs": node_outputs,
                "delegate_outputs": {
                    agent_name: result.output
                    for agent_name, result in delegate_results.items()
                    if isinstance(result.output, dict)
                },
                "retry_records": retry_records,
                "resume_history": resume_history,
                "resume_ready": failed_step_id is not None,
                "receipts": receipts,
                "approval_records": approval_records,
                "trace": execution_trace,
            },
            "delegate_results": delegate_results,
            "receipts": receipts,
            "approval_records": approval_records,
            "final_output": final_output,
        }

    def _extract_completed_steps(self, state: dict[str, Any]) -> set[str]:
        raw = state.get("completed_steps")
        if not isinstance(raw, list):
            return set()
        return {str(step_id) for step_id in raw if isinstance(step_id, str) and step_id.strip()}

    def _extract_skipped_steps(self, state: dict[str, Any]) -> set[str]:
        raw = state.get("skipped_steps")
        if not isinstance(raw, list):
            return set()
        return {str(step_id) for step_id in raw if isinstance(step_id, str) and step_id.strip()}

    def _extract_node_outputs(self, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
        raw = state.get("node_outputs")
        if not isinstance(raw, Mapping):
            return {}
        return {
            str(step_id): dict(payload)
            for step_id, payload in raw.items()
            if isinstance(step_id, str) and isinstance(payload, dict)
        }

    def _extract_receipts(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        raw = state.get("receipts")
        if not isinstance(raw, list):
            return []
        return [dict(receipt) for receipt in raw if isinstance(receipt, dict)]

    def _extract_approval_records(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        raw = state.get("approval_records")
        if not isinstance(raw, list):
            return []
        return [dict(record) for record in raw if isinstance(record, dict)]

    @staticmethod
    def _by_role(by_step: dict[str, ProactiveAgentResult]) -> dict[str, ProactiveAgentResult]:
        """Preserve the role API, including all steps and model traces for repeated workers."""
        groups: dict[str, dict[str, ProactiveAgentResult]] = {}
        for step_id, result in by_step.items():
            groups.setdefault(result.meta["agent_name"], {})[step_id] = result
        roles = {}
        for role, steps in groups.items():
            if len(steps) == 1:
                roles[role] = next(iter(steps.values()))
                continue
            field = "report" if role in ("risk_analyst", "analyst") else "summary"
            combined = "\n".join(
                f"{sid}: {r.output.get('report') or r.output.get('summary')}" for sid, r in steps.items()
            )
            roles[role] = ProactiveAgentResult(
                ok=True, output={field: combined, "by_step": {sid: r.output for sid, r in steps.items()}},
                meta={"agent_name": role, "step_ids": list(steps)},
                react_steps=[s for r in steps.values() for s in r.react_steps],
                llm_interactions=[i for r in steps.values() for i in r.llm_interactions],
                bdi_state={sid: r.bdi_state for sid, r in steps.items()},
            )
        return roles

    def _build_node_statuses(
        self,
        *,
        nodes: list[dict[str, Any]],
        completed: set[str],
        skipped: set[str],
    ) -> dict[str, str]:
        statuses: dict[str, str] = {}
        for node in nodes:
            if not isinstance(node, dict):
                continue
            step_id = str(node.get("step_id") or "")
            if not step_id:
                continue
            if step_id in completed:
                statuses[step_id] = "completed"
            elif step_id in skipped:
                statuses[step_id] = "skipped"
            else:
                statuses[step_id] = str(node.get("status") or "pending")
        return statuses

    def _should_resume_node(
        self,
        *,
        step_id: str,
        resume_from_step_id: str | None,
        dependency_map: dict[str, set[str]],
    ) -> bool:
        if not isinstance(resume_from_step_id, str) or not resume_from_step_id.strip():
            return False
        target = resume_from_step_id.strip()
        if step_id == target:
            return True
        return self._depends_on(step_id=step_id, target_step_id=target, dependency_map=dependency_map)

    def _depends_on(
        self,
        *,
        step_id: str,
        target_step_id: str,
        dependency_map: dict[str, set[str]],
    ) -> bool:
        stack = list(dependency_map.get(step_id, set()))
        visited: set[str] = set()
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            if current == target_step_id:
                return True
            stack.extend(dependency_map.get(current, set()))
        return False

    def _evaluate_node_readiness(
        self,
        *,
        task: dict[str, Any],
        node: dict[str, Any],
        incoming_edges: list[dict[str, Any]],
        node_outputs: dict[str, dict[str, Any]],
        node_statuses: dict[str, str],
    ) -> dict[str, Any]:
        node_condition = node.get("condition")
        if node_condition is not None:
            passed = self._evaluate_condition(
                condition=node_condition,
                context={
                    "task": task,
                    "upstream_outputs": node_outputs,
                    "upstream_statuses": node_statuses,
                },
                parent_step_id=None,
                node_statuses=node_statuses,
            )
            if not passed:
                return {
                    "status": "skipped",
                    "reason": f"node_condition_false:{str(node.get('step_id') or '')}",
                }

        for edge in incoming_edges:
            parent_step_id = str(edge.get("from_step_id") or "").strip()
            if not parent_step_id:
                continue
            passed = self._evaluate_condition(
                condition=edge.get("condition"),
                context=self._build_condition_context(
                    parent_step_id=parent_step_id,
                    node_outputs=node_outputs,
                    node_statuses=node_statuses,
                ),
                parent_step_id=parent_step_id,
                node_statuses=node_statuses,
            )
            if not passed:
                return {
                    "status": "skipped",
                    "reason": f"edge_condition_false:{parent_step_id}->{str(node.get('step_id') or '')}",
                }
        return {"status": "ready"}

    def _evaluate_condition(
        self,
        *,
        condition: Any,
        context: dict[str, Any],
        parent_step_id: str | None,
        node_statuses: dict[str, str],
    ) -> bool:
        if condition is None or condition is True:
            return True
        if condition is False or not valid_condition(condition):
            return False
        if isinstance(condition, dict):
            op = condition["op"].strip().lower()
            if op == "always":
                return True
            if op == "status_in":
                values = condition.get("value") or condition.get("values") or []
                allowed = {str(item).strip().lower() for item in values if isinstance(item, str)}
                current = str(context.get("status") or "").strip().lower()
                return current in allowed
            path = str(condition.get("path") or "").strip()
            actual = self._resolve_condition_value(context=context, path=path)
            if actual is None:
                return False
            if op == "truthy":
                return bool(actual)
            if op == "falsy":
                return not bool(actual)
            expected = condition.get("value")
            if op == "equals":
                return actual == expected
            if op == "not_equals":
                return actual != expected
            return False

        raw = str(condition).strip()
        if not raw:
            return True
        lowered = raw.lower()
        if lowered == "always":
            return True
        if lowered in {"critic_rejected", "manual_resume", "new_evidence"}:
            return True
        if lowered in {"on_success", "success", "completed"}:
            if parent_step_id is None:
                return True
            return str(node_statuses.get(parent_step_id) or "").lower() == "completed"
        if lowered in {"on_skipped", "skipped"}:
            if parent_step_id is None:
                return False
            return str(node_statuses.get(parent_step_id) or "").lower() == "skipped"
        if lowered in {"on_failure", "failure", "failed"}:
            if parent_step_id is None:
                return False
            return str(node_statuses.get(parent_step_id) or "").lower() == "failed"
        if ":" in raw:
            op, _, rest = raw.partition(":")
            path, expected = self._split_condition_path_and_value(rest)
            return self._evaluate_condition(
                condition={"op": op, "path": path, "value": self._parse_condition_value(expected)},
                context=context, parent_step_id=parent_step_id, node_statuses=node_statuses,
            )
        return bool(self._resolve_condition_value(context=context, path=raw))

    def _build_condition_context(
        self,
        *,
        parent_step_id: str,
        node_outputs: dict[str, dict[str, Any]],
        node_statuses: dict[str, str],
    ) -> dict[str, Any]:
        payload = dict(node_outputs.get(parent_step_id) or {})
        return {
            "status": node_statuses.get(parent_step_id),
            "step_id": parent_step_id,
            "output": payload,
            **payload,
        }

    @staticmethod
    def _split_condition_path_and_value(raw: str) -> tuple[str, str]:
        path, _, expected = raw.partition(":")
        return path.strip(), expected.strip()

    @staticmethod
    def _parse_condition_value(raw: str) -> Any:
        lowered = raw.lower()
        if lowered in {"true", "false", "none", "null"}:
            return {"true": True, "false": False, "none": None, "null": None}[lowered]
        try:
            return literal_eval(raw)
        except (ValueError, SyntaxError):
            return raw

    @staticmethod
    def _resolve_condition_value(*, context: dict[str, Any], path: str) -> Any:
        if not path:
            return context
        current: Any = context
        for part in path.split("."):
            key = part.strip()
            if not key:
                return None
            if isinstance(current, Mapping) and key in current:
                current = current[key]
                continue
            return None
        return current

    def _build_skipped_result(
        self,
        *,
        node: dict[str, Any],
        readiness: dict[str, Any],
    ) -> dict[str, Any]:
        now_ms = time.time() * 1000
        reason = str(readiness.get("reason") or "condition_false")
        summary = str(node.get("reason") or node.get("instruction") or "条件不满足 已跳过")
        return {
            "status": "skipped",
            "output": {
                "summary": f"{summary} | skipped:{reason}",
            },
            "error": None,
            "failure_classification": None,
            "started_at_ms": now_ms,
            "finished_at_ms": now_ms,
            "latency_ms": 0.0,
            "input_sources": [str(edge.get("from_step_id") or "") for edge in readiness.get("incoming_edges", []) if isinstance(edge, dict)],
            "evidence": {
                "task_graph_step_id": str(node.get("step_id") or ""),
                "skip_reason": reason,
            },
        }

    def _build_fallback_final_output(
        self,
        *,
        task: dict[str, Any],
        delegate_results: dict[str, ProactiveAgentResult],
        receipts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        node_outputs = {
            name: result.output
            for name, result in delegate_results.items()
            if isinstance(result.output, dict)
        }
        for receipt in receipts:
            if not isinstance(receipt, dict):
                continue
            command_id = receipt.get("command_id")
            if isinstance(command_id, str) and command_id:
                tool_name = receipt.get("tool_name")
                outputs = receipt.get("outputs") if receipt.get("outputs") is not None else receipt.get("output")
                summary_text = f"tool {tool_name} {receipt_status(receipt)} cmd:{command_id}"
                legacy = legacy_delta_summary(receipt)
                if legacy:
                    summary_text = f"{legacy} cmd:{command_id}"
                node_outputs[command_id] = {
                    "summary": summary_text,
                    "receipt_status": receipt_status(receipt),
                    "tool_name": tool_name,
                    "tool_result": outputs,
                    "receipt_command_ids": [command_id],
                }
        return self._node_executor._build_finalize_output(
            task=task,
            node={"reason": "自动生成最终结论"},
            node_outputs=node_outputs,
        )

__all__ = ["TaskGraphExecutor"]
