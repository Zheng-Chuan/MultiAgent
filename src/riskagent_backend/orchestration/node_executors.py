"""
节点执行器 — 从 task_graph_executor.py 提取的节点执行逻辑.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from copy import deepcopy
from threading import Event
from typing import Any, Awaitable, Callable

from riskagent_backend.services import alert_preflight
from riskagent_backend.services.position_report import POSITION_QUERIES
from riskagent_backend.orchestration.position_scope import bind_position_query, trader_ids
from riskagent_backend.contracts.agent_messages import validate_agent_receipt
from riskagent_backend.contracts.approval import (
    build_approval_summary_text,
    normalize_approval_record,
    normalize_approval_request,
)
from riskagent_backend.governance.prompt_guard import tag_untrusted_payload
from riskagent_backend.orchestration.hitl_policy import hitl_auto_approve_enabled
from riskagent_backend.orchestration.tool_executor import execute_agent_command, new_agent_command
from riskagent_backend.orchestration.tool_registry import get_tool_meta, hosted_alert_owner
from riskagent_backend.orchestration.watchdog import hash_tool_params, resolve_step_timeout_seconds
from riskagent_backend.proactive_agents import ProactiveAgentResult
from riskagent_backend.utils.ids import new_command_id, new_run_id

DelegateHandler = Callable[..., Awaitable[ProactiveAgentResult]]


def receipt_status(receipt: dict[str, Any]) -> str:
    """Describe the observed business action, including nonexecuted approvals."""
    if receipt.get("status") == "blocked":
        if receipt.get("error") == "approval_required" or receipt.get("approval_state") == "pending":
            return "paused_for_approval"
        return "blocked"
    return "completed" if receipt.get("ok") is True and receipt.get("status") == "completed" else "failed"


class WorkerContext(dict):
    """Scoped context passed to delegated worker agents (only direct parent outputs + budget)."""

    def __init__(
        self,
        *,
        task_graph_node: dict[str, Any],
        step_id: str,
        upstream_outputs: dict[str, dict[str, Any]],
        parent_step_ids: list[str],
        worker_budget: dict[str, Any],
        resume_context: dict[str, Any],
        run_id: str,
    ) -> None:
        super().__init__(
            task_graph_node=task_graph_node,
            step_id=step_id,
            upstream_outputs=upstream_outputs,
            parent_step_ids=parent_step_ids,
            worker_budget=worker_budget,
            resume_context=resume_context,
            run_id=run_id,
        )


_DELEGATE_TARGET_ALIASES = {
    "risk_analyst_agent": "risk_analyst",
    "engineer_agent": "system_engineer",
    "system_engineer_agent": "system_engineer",
    "orchestrator_agent": "orchestrator",
    "critic_agent": "critic",
    "manager_agent": "manager",
}


class NodeExecutor:
    """执行单个 TaskGraph 节点."""

    def __init__(self, *, delegate_handlers: dict[str, DelegateHandler],
                 history: alert_preflight.HistoricalBook | None = None, alert_host=None) -> None:
        self._alert_host = alert_host
        self._history = history
        self._delegate_handlers = dict(delegate_handlers)

    @staticmethod
    def resolve_delegate_target(target_agent: str) -> str:
        normalized_target = target_agent.strip()
        return _DELEGATE_TARGET_ALIASES.get(normalized_target, normalized_target)

    def _resolve_delegate_handler_key(self, raw_target_agent: str) -> str:
        """Authorize only registered names and explicit aliases, never keyword guesses."""
        if raw_target_agent in self._delegate_handlers:
            return raw_target_agent
        key = raw_target_agent.strip().lower().replace("-", "_").replace(" ", "_")
        return self.resolve_delegate_target(key)

    @staticmethod
    def _business_inputs(params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            return {}
        return {
            k: params[k] for k in (
                "desk", "trader_id", "security_id", "as_of", "metric_name", "currency", "unit",
                "severity", "threshold", "limit", "metric_value",
            ) if type(params.get(k)) in (str, int, float)
        }

    @staticmethod
    def _worker_task(task: dict[str, Any]) -> dict[str, Any]:
        """Project the user objective. Execution state, history and grants stay at the host."""
        payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
        raw = payload.get("context", task.get("context"))
        content = payload.get("content") or payload.get("text") or task.get("content") or task.get("description")
        public = {"content": content if isinstance(content, str) else ""}
        if isinstance(raw, dict):
            public["context"] = NodeExecutor._business_inputs(raw)
        return {"task_id": task.get("task_id") if isinstance(task.get("task_id"), str) else "", "payload": public}

    @staticmethod
    def valid_delegation(output: Any) -> bool:
        # A generic ack, stale degradation or failed report is not a deliverable.
        return (isinstance(output, dict) and not output.get("error") and not output.get("degraded")
                and output.get("ok", True) is True
                and output.get("status", "completed") == "completed"
                and any(isinstance(output.get(k), str) and output[k].strip() for k in ("report", "summary")))

    async def execute_with_retry(
        self,
        *,
        task: dict[str, Any],
        node: dict[str, Any],
        node_outputs: dict[str, dict[str, Any]],
        direct_parent_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        retry_budget = self._resolve_retry_budget(task=task, node=node)
        # This loop owns graph retries. A second budget inside each command
        # would turn N retries into (N + 1) ** 2 calls on persistent faults.
        if node.get("kind") == "tool_call":
            node = {**node, "retry_budget": 0}
        retry_records: list[dict[str, Any]] = []
        last_result: dict[str, Any] | None = None
        for attempt in range(retry_budget + 1):
            result = await self.execute_once(
                task=task,
                node=node,
                node_outputs=node_outputs,
                direct_parent_ids=direct_parent_ids,
            )
            result["attempt_count"] = attempt + 1
            last_result = result
            if result["status"] in {"completed", "stopped"}:
                result["retry_records"] = retry_records
                return result
            failure_classification = str(result.get("failure_classification") or "")
            retryable = failure_classification in {"timeout", "dependency", "runtime"}
            retry_records.append({
                "step_id": str(node.get("step_id") or ""),
                "attempt": attempt + 1,
                "failure_classification": failure_classification or "runtime",
                "error": result.get("error"),
                "retry_scheduled": retryable and attempt < retry_budget,
            })
            if not retryable or attempt >= retry_budget:
                result["retry_records"] = retry_records
                return result
        assert last_result is not None
        last_result["retry_records"] = retry_records
        return last_result

    async def execute_once(
        self,
        *,
        task: dict[str, Any],
        node: dict[str, Any],
        node_outputs: dict[str, dict[str, Any]],
        direct_parent_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = self._resolve_timeout_seconds(task=task, node=node)
        started_at_ms = time.time() * 1000
        try:
            if timeout_seconds is not None:
                result = await asyncio.wait_for(
                    self.execute_node(
                        task=task,
                        node=node,
                        node_outputs=node_outputs,
                        direct_parent_ids=direct_parent_ids,
                    ),
                    timeout=timeout_seconds,
                )
            else:
                result = await self.execute_node(
                    task=task,
                    node=node,
                    node_outputs=node_outputs,
                    direct_parent_ids=direct_parent_ids,
                )
            finished_at_ms = time.time() * 1000
            result["started_at_ms"] = started_at_ms
            result["finished_at_ms"] = finished_at_ms
            result["latency_ms"] = finished_at_ms - started_at_ms
            return result
        except asyncio.TimeoutError:
            finished_at_ms = time.time() * 1000
            return {"status": "failed", "error": f"step_timeout:{str(node.get('step_id') or '')}", "failure_classification": "timeout", "started_at_ms": started_at_ms, "finished_at_ms": finished_at_ms, "latency_ms": finished_at_ms - started_at_ms}
        except Exception as exc:
            finished_at_ms = time.time() * 1000
            return {"status": "failed", "error": str(exc) or exc.__class__.__name__, "failure_classification": self._classify_exception(exc), "started_at_ms": started_at_ms, "finished_at_ms": finished_at_ms, "latency_ms": finished_at_ms - started_at_ms}

    async def execute_node(
        self,
        *,
        task: dict[str, Any],
        node: dict[str, Any],
        node_outputs: dict[str, dict[str, Any]],
        direct_parent_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        kind = str(node.get("kind") or "")
        step_id = str(node.get("step_id") or "")
        # A pending step approval must never be requested for a non-executable draft.
        if kind == "tool_call" and node.get("tool_name") == "write_alert":
            if self._alert_host is not None:
                owner = hosted_alert_owner()
                if not owner or node.get("target_agent") != owner:
                    return {"status": "blocked", "error": "rbac_denied", "failure_classification": "permission"}
                parents = {key: node_outputs.get(key) for key in self._extract_direct_parent_ids(node, direct_parent_ids)}
                cancelled = Event()
                try:
                    outcome = await asyncio.to_thread(self._alert_host.execute, task, step_id, parents, cancelled)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                receipt = outcome.pop("receipt", None)
                decision = outcome["decision"]
                ok = decision == "completed" and outcome.get("verified") is True and bool(
                    receipt and receipt.get("ok") is True and validate_agent_receipt(receipt)[0]
                )
                # A submitted application completes its own operation only.
                # No write_alert receipt or approved state is manufactured.
                application = outcome.get("application") or {}
                if (decision == "approval_requested" and outcome.get("executable") is False
                        and application.get("state") == "submitted" and application.get("id")
                        and application.get("verified") is True and receipt is None):
                    return dict(status="completed", tool_name="create_approval_request",
                                output=outcome, final_output=outcome)
                stopped = decision in {"explained", "approval_requested", "within_limit"}
                result = dict(status="completed" if ok else "stopped" if stopped else "blocked",
                              tool_name="write_alert", output=outcome, final_output=outcome)
                if not ok and not stopped:
                    result.update(error=decision if decision != "completed" else "unverified_receipt",
                                  failure_classification="validation")
                if receipt:
                    command_id = receipt.get("command_id")
                    result.update(receipt=receipt, command_id=command_id, receipt_command_ids=[command_id],
                                  approval_record=self._build_command_approval_record(step_id=step_id, receipt=receipt))
                return result
            return await asyncio.to_thread(self._execute_tool_call_node, task=task, node=node, step_id=step_id)
        step_approval_result = self._check_step_approval(node=node)
        if step_approval_result is not None:
            return step_approval_result
        if kind == "delegate":
            return await self._execute_delegate_like_node(
                task=task,
                node=node,
                node_outputs=node_outputs,
                mode="delegate",
                direct_parent_ids=direct_parent_ids,
            )
        if kind == "tool_call":
            # 工具执行含同步阻塞操作 (pymysql 查询等), 卸载到线程池避免阻塞事件循环
            return await asyncio.to_thread(self._execute_tool_call_node, task=task, node=node, step_id=step_id)
        if kind == "finalize":
            final_output = self._build_finalize_output(task=task, node=node, node_outputs=node_outputs)
            return {"status": "completed", "output": final_output, "final_output": final_output, "output_ref": "final_output", "evidence": {"task_graph_step_id": step_id, "fields": ["delegate_outputs"]}, "input_sources": list(final_output.get("sources") or [])}
        if kind == "analyze":
            from riskagent_backend.services.metric_method import describe_delta, method_requested
            if node.get("params") == {"metric_method": "delta"} and method_requested(task):
                report = await asyncio.to_thread(describe_delta)
                return dict(status="completed", output=report, final_output=report,
                            evidence=report["method_evidence"], output_ref="final_output")
            return await self._execute_analyze_node(
                task=task,
                node=node,
                node_outputs=node_outputs,
                direct_parent_ids=direct_parent_ids,
            )
        if kind == "ask_human":
            return self._execute_ask_human_node(node=node, node_outputs=node_outputs)
        if kind == "replan":
            return {"status": "completed", "output": {"replan": True, "reason": node.get("reason"), "replan_from_step_id": node.get("replan_from_step_id")}, "output_ref": "replan", "evidence": {"task_graph_step_id": step_id, "fields": ["critic_plan.issues"]}}
        if kind == "stop":
            final_output = {"summary": str(node.get("instruction") or "\u4efb\u52a1\u5df2\u505c\u6b62"), "stopped": True, "stop_step_id": step_id}
            return {"status": "stopped", "output": final_output, "final_output": final_output, "output_ref": "stop_output", "evidence": {"task_graph_step_id": step_id}}
        return {"status": "failed", "error": f"unknown_step_kind:{kind or 'unknown'}"}

    def _resolve_retry_budget(self, *, task: dict[str, Any], node: dict[str, Any]) -> int:
        if str(node.get("kind") or "") == "tool_call":
            meta = get_tool_meta(str(node.get("tool_name") or "").strip())
            if meta is not None and meta.capability == "side_effect":
                # 副作用工具禁用盲目重试，防止重复写入或绕过幂等保护
                return 0
        retry_budget = node.get("retry_budget")
        if isinstance(retry_budget, int) and retry_budget >= 0:
            return retry_budget
        policy = task.get("execution_policy") if isinstance(task.get("execution_policy"), dict) else {}
        default_retry_budget = policy.get("default_retry_budget")
        if isinstance(default_retry_budget, int) and default_retry_budget >= 0:
            return default_retry_budget
        return 0

    def _resolve_timeout_seconds(self, *, task: dict[str, Any], node: dict[str, Any]) -> float:
        return resolve_step_timeout_seconds(task=task, node=node)

    def _classify_exception(self, exc: Exception) -> str:
        if isinstance(exc, (ValueError, TypeError)):
            return "validation"
        if isinstance(exc, (ImportError, LookupError, ConnectionError, OSError)):
            return "dependency"
        msg = str(exc).lower()
        if any(token in msg for token in ("invalid", "validation", "missing param", "bad param", "参数")):
            return "validation"
        if any(token in msg for token in ("dependency", "service unavailable", "connection", "unreachable")):
            return "dependency"
        return "runtime"

    @staticmethod
    def _backfill_tool_params(
        *,
        tool_name: str,
        params: dict[str, Any],
        task: dict[str, Any],
        step_id: str,
    ) -> dict[str, Any]:
        """Deterministically backfill missing required tool params from task payload/context."""
        filled = dict(params)
        payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
        ctx = payload.get("context") if isinstance(payload.get("context"), dict) else (
            task.get("context") if isinstance(task.get("context"), dict) else {}
        )
        content = str(payload.get("content") or task.get("content") or "").strip()

        # Capability discovery runs before dispatch, without a database lookup.
        # Binding still checks the selected tool against the original request.
        if tool_name == "query_positions_by_trader" and not str(filled.get("trader_id") or "").strip():
            candidates = trader_ids(content)
            trader = ctx.get("trader_id")
            if isinstance(trader, str) and trader.strip() and not candidates:
                filled["trader_id"] = trader.strip()
            elif len(candidates) == 1 and (not trader or str(trader).strip().upper() in candidates):
                filled["trader_id"] = candidates.pop()
        elif tool_name in {"query_positions_by_desk", "monitor_desk_exposure"} and not str(filled.get("desk") or "").strip():
            desk = ctx.get("desk")
            if isinstance(desk, str) and desk.strip():
                filled["desk"] = desk.strip()
            elif tool_name == "monitor_desk_exposure":
                for cand in ("Equity", "Rates", "FX", "Credit", "Commodities"):
                    if re.search(rf"\b{cand}\b", content, re.IGNORECASE):
                        filled["desk"] = cand
                        break
        elif tool_name == "search_similar_alerts" and not str(filled.get("query") or "").strip():
            q = ctx.get("query")
            filled["query"] = q.strip() if isinstance(q, str) and q.strip() else (content[:200] or "risk alert")
        return filled

    def _execute_tool_call_node(self, *, task: dict[str, Any], node: dict[str, Any], step_id: str) -> dict[str, Any]:
        tool_name = str(node.get("tool_name") or "").strip()
        if not tool_name:
            return {"status": "failed", "error": "missing_tool_name", "failure_classification": "validation"}
        raw_params = dict(node.get("params")) if isinstance(node.get("params"), dict) else {}
        if tool_name in POSITION_QUERIES:
            scoped = bind_position_query(task, tool_name, raw_params)
            if scoped is None:
                return {"status": "blocked", "error": "position_scope_unclear", "failure_classification": "validation"}
            tool_name, raw_params = scoped
        meta = get_tool_meta(tool_name)
        if meta is None:
            return {"status": "failed", "error": f"unknown_tool:{tool_name}", "failure_classification": "dependency"}
        if tool_name == "write_alert":
            if str(node.get("target_agent") or meta.owner).strip() != "manager":
                return {"status": "blocked", "error": "rbac_denied", "failure_classification": "permission"}
            decision = alert_preflight.prepare(task, history=self._history)
            if decision["decision"] != "ready":
                clarify = decision["decision"] == "needs_clarification"
                return {"status": "blocked" if clarify else "stopped", "output": decision,
                        "final_output": decision, "tool_name": tool_name,
                        "error": "needs_clarification" if clarify else None,
                        "failure_classification": "validation" if clarify else None}
            step_approval = self._check_step_approval(node=node)
            if step_approval is not None:
                return step_approval
            # The command approval handler resumes the frozen command. No planner
            # approval, scenario label or inferred numeric value crosses this boundary.
            params = {"alert": decision["alert"], "reason": decision["alert"]["message"],
                      "alert_evidence": decision["evidence"]}
        else:
            params = self._backfill_tool_params(tool_name=tool_name, params=raw_params, task=task, step_id=step_id)
        # 当 HITL_AUTO_APPROVE 显式启用时，自动为 side_effect 工具注入审批
        if meta.capability == "side_effect":
            if tool_name != "write_alert" and hitl_auto_approve_enabled() and not isinstance(params.get("approval"), dict):
                params["approval"] = {"approved": True, "state": "approved"}
        task_budget = task.get("tool_budget") if isinstance(task.get("tool_budget"), dict) else {}
        if task_budget and "_budget" not in params:
            params["_budget"] = dict(task_budget)
        target_agent = str(node.get("target_agent") or meta.owner or "").strip()
        if not target_agent:
            return {"status": "failed", "error": f"missing_target_agent_for_tool:{tool_name}", "failure_classification": "validation"}
        command_id = str(node.get("command_id") or new_command_id())
        run_id = task.get("run_id") if isinstance(task.get("run_id"), str) and task.get("run_id") else None
        # A ticket can have many attempts. Bind read evidence to this workflow
        # without changing the existing idempotency scope of write commands.
        context = task.get("run_context")
        if meta.capability == "read_only" and isinstance(context, dict):
            current = context.get("run_id")
            if isinstance(current, str) and current:
                run_id = current
        if not run_id:
            run_id = task.get("task_id") if isinstance(task.get("task_id"), str) and task.get("task_id") else new_run_id("task_graph")
        timeout_ms = node.get("timeout_ms") if isinstance(node.get("timeout_ms"), int) and node.get("timeout_ms") > 0 else meta.default_timeout_ms
        retry_budget = 0 if meta.capability == "side_effect" else (
            node.get("retry_budget") if isinstance(node.get("retry_budget"), int) and node.get("retry_budget") >= 0 else 0
        )
        idempotency_key: str | None = None
        if meta.capability == "side_effect":
            explicit_key = node.get("idempotency_key") or params.get("idempotency_key")
            if isinstance(explicit_key, str) and explicit_key.strip():
                idempotency_key = explicit_key.strip()
            else:
                raw_seed = f"{run_id}:{step_id}:{tool_name}:{hash_tool_params(params)}"
                idempotency_key = f"idem_{hashlib.blake2b(raw_seed.encode('utf-8'), digest_size=12).hexdigest()}"
            params.setdefault("idempotency_key", idempotency_key)
        expected_output_schema = str(node.get("expected_output_schema")) if isinstance(node.get("expected_output_schema"), str) and node.get("expected_output_schema") else "tool_result.v1"
        command = new_agent_command(
            run_id=str(run_id),
            command_id=command_id,
            target_agent=target_agent,
            action=tool_name,
            params=params,
            timeout_ms=int(timeout_ms),
            expected_output_schema=expected_output_schema,
            retry_budget=int(retry_budget),
            idempotency_key=idempotency_key,
        )
        receipt = execute_agent_command(command)
        ok_receipt, receipt_errors = validate_agent_receipt(receipt)
        if not ok_receipt:
            return {"status": "failed", "error": "invalid_tool_receipt", "failure_classification": "runtime", "command_id": command_id, "tool_name": tool_name, "receipt": {"schema_version": receipt.get("schema_version"), "run_id": receipt.get("run_id"), "command_id": receipt.get("command_id"), "tool_name": tool_name, "status": "failed", "ok": False, "latency_ms": float(receipt.get("latency_ms") or 0.0), "error": "invalid_tool_receipt", "inputs": params, "outputs": None, "output": None, "evidence": {"receipt_errors": receipt_errors}, "artifacts": [], "target_agent": target_agent, "side_effect": bool(meta.capability == "side_effect"), "approval_state": "unknown", "approval_trace": {"required": bool(meta.capability == "side_effect"), "current_state": "unknown", "history": []}, "failure_classification": "runtime", "retry_count": 0, "retry_budget": int(retry_budget), "timeout_ms": int(timeout_ms)}}
        receipt_command_id = str(receipt.get("command_id")) if isinstance(receipt.get("command_id"), str) and receipt.get("command_id") else command_id
        output_payload = tag_untrusted_payload(
            {"tool_name": tool_name, "command_id": receipt_command_id, "receipt_status": receipt_status(receipt), "summary": f"tool {tool_name} {receipt_status(receipt)} cmd:{receipt_command_id}", "receipt_command_ids": [receipt_command_id], "result": receipt.get("outputs"), "approval_state": receipt.get("approval_state"), "approval_trace": receipt.get("approval_trace")},
            source_type="tool_output",
        )
        error = receipt.get("error")
        status = "completed" if receipt.get("ok") is True else ("blocked" if receipt.get("status") == "blocked" else "failed")
        failure_classification = None if status == "completed" else self._classify_receipt_error(receipt)
        approval_record = self._build_command_approval_record(step_id=step_id, receipt=receipt)
        node_evidence = tag_untrusted_payload(
            {"task_graph_step_id": step_id, "receipt_command_ids": [receipt_command_id], "tool_name": tool_name, "approval_state": receipt.get("approval_state")},
            source_type="tool_output",
        )
        return {"status": status, "output": output_payload, "output_ref": command_id, "evidence": node_evidence, "error": error, "failure_classification": failure_classification, "command_id": receipt_command_id, "tool_name": tool_name, "receipt": receipt, "approval_record": approval_record, "receipt_command_ids": [receipt_command_id]}

    @staticmethod
    def _extract_direct_parent_ids(node: dict[str, Any], direct_parent_ids: set[str] | None = None) -> set[str]:
        if direct_parent_ids is not None:
            return {str(pid) for pid in direct_parent_ids if isinstance(pid, str) and pid.strip()}
        parents: set[str] = set()
        parent_id = node.get("parent_id")
        if isinstance(parent_id, str) and parent_id.strip():
            parents.add(parent_id.strip())
        for key in ("depends_on", "input_sources"):
            raw = node.get(key)
            if isinstance(raw, list):
                parents.update(str(item).strip() for item in raw if isinstance(item, str) and item.strip())
        return parents

    def _resolve_worker_budget(self, *, task: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
        task_wb = task.get("worker_budget") if isinstance(task.get("worker_budget"), dict) else {}
        node_wb = node.get("worker_budget") if isinstance(node.get("worker_budget"), dict) else {}
        policy = task.get("execution_policy") if isinstance(task.get("execution_policy"), dict) else {}

        raw_steps = node_wb.get("max_steps") or node.get("max_steps") or task_wb.get("max_steps") or policy.get("max_worker_steps") or 5
        raw_tokens = node_wb.get("max_tokens") or node.get("max_tokens") or task_wb.get("max_tokens") or policy.get("max_worker_tokens") or 4096
        raw_timeout = node_wb.get("timeout_s") or task_wb.get("timeout_s")
        if isinstance(raw_timeout, (int, float)) and float(raw_timeout) > 0:
            timeout_s = float(raw_timeout)
        else:
            timeout_s = self._resolve_timeout_seconds(task=task, node=node)
        return {
            "max_steps": max(1, int(raw_steps)) if isinstance(raw_steps, int) and raw_steps > 0 else 5,
            "max_tokens": max(1, int(raw_tokens)) if isinstance(raw_tokens, int) and raw_tokens > 0 else 4096,
            "timeout_s": timeout_s,
        }

    async def _execute_delegate_like_node(
        self,
        *,
        task: dict[str, Any],
        node: dict[str, Any],
        node_outputs: dict[str, dict[str, Any]],
        mode: str,
        direct_parent_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        step_id = str(node.get("step_id") or "")
        raw_target_agent = str(node.get("target_agent") or "").strip()
        target_agent = self._resolve_delegate_handler_key(raw_target_agent)
        if target_agent not in self._delegate_handlers:
            return dict(status="failed", error="unregistered_delegate", failure_classification="validation")
        handler = self._delegate_handlers[target_agent]
        parent_ids = self._extract_direct_parent_ids(node, direct_parent_ids)
        # A scheduling edge is not permission to widen explicitly named inputs.
        required = node.get("depends_on")
        if required is not None:
            if not isinstance(required, list) or any(not isinstance(k, str) or k not in parent_ids for k in required):
                return dict(status="failed", error="missing_declared_input", failure_classification="dependency")
            parent_ids = set(required)
        if any(not isinstance(node_outputs.get(k), dict) or not node_outputs[k] for k in parent_ids):
            return dict(status="failed", error="missing_declared_input", failure_classification="dependency")
        scoped_outputs = {k: deepcopy(node_outputs[k]) for k in sorted(parent_ids)}
        assignment = {k: deepcopy(node[k]) for k in (
            "step_id", "kind", "target_agent", "reason", "instruction", "depends_on",
        ) if k in node}
        if "params" in node:
            assignment["params"] = self._business_inputs(node["params"])
        resume = task.get("resume_context")
        cursor = {k: resume[k] for k in ("run_id", "resume_from_step_id")
                  if isinstance(resume, dict) and isinstance(resume.get(k), str)}
        run_context = task.get("run_context") if isinstance(task.get("run_context"), dict) else {}
        run_id = str(task.get("run_id") or run_context.get("run_id") or task.get("task_id") or "")
        worker_context = WorkerContext(
            task_graph_node=assignment,
            step_id=step_id,
            upstream_outputs=scoped_outputs,
            parent_step_ids=sorted(parent_ids),
            worker_budget=self._resolve_worker_budget(task=task, node=node),
            resume_context=cursor,
            run_id=run_id,
        )
        result = await handler(task=self._worker_task(task), context=worker_context)
        if not isinstance(result, ProactiveAgentResult) or (
            result.ok is True and not self.valid_delegation(result.output)
        ):
            return dict(status="failed", error="invalid_delegate_output", failure_classification="validation",
                        input_sources=sorted(parent_ids))
        result.meta = dict(result.meta or {})
        result.meta.update(agent_name=target_agent, step_id=step_id)
        output = result.output if isinstance(result.output, dict) else {}
        error = output.get("error")
        classification = {
            "supplemental_read_failed": "supplemental_read_failed",
            "worker_budget_timeout": "timeout",
            "delegation_input_too_large": "validation",
        }.get(error if isinstance(error, str) else None, "delegate")
        success = result.ok is True
        failed = error if error == "delegation_input_too_large" else f"{mode}_failed:{target_agent}"
        return {
            "status": "completed" if success else "failed",
            "output": output, "delegate_result": result, "output_ref": target_agent,
            "input_sources": sorted(scoped_outputs),
            "evidence": {"task_graph_step_id": step_id, f"{mode}_agent": target_agent,
                         "requested_delegate_agent": raw_target_agent, "parent_step_ids": sorted(parent_ids)},
            "error": None if success else failed,
            "failure_classification": None if success else classification,
        }

    async def _execute_analyze_node(
        self,
        *,
        task: dict[str, Any],
        node: dict[str, Any],
        node_outputs: dict[str, dict[str, Any]],
        direct_parent_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        target_agent = str(node.get("target_agent") or "").strip()
        if target_agent and target_agent not in ("manager", "orchestrator"):
            return await self._execute_delegate_like_node(
                task=task,
                node=node,
                node_outputs=node_outputs,
                mode="analyze",
                direct_parent_ids=direct_parent_ids,
            )
        instruction = str(node.get("instruction") or node.get("reason") or "\u6267\u884c\u5206\u6790").strip()
        # Local synthesis must not smuggle unrelated branches into a later delegation.
        parents = self._extract_direct_parent_ids(node, direct_parent_ids)
        if isinstance(node.get("depends_on"), list):
            parents.intersection_update(node["depends_on"])
        node_outputs = {k: v for k, v in node_outputs.items() if k in parents}
        upstream_summaries: list[str] = []
        for step_id, payload in node_outputs.items():
            if not isinstance(payload, dict):
                continue
            summary = payload.get("summary") or payload.get("report")
            if isinstance(summary, str) and summary.strip():
                upstream_summaries.append(f"{step_id}:{summary.strip()}")
        report_lines = [instruction]
        if upstream_summaries:
            report_lines.append("\u53c2\u8003\u4e0a\u6e38\u8f93\u51fa: " + " ; ".join(upstream_summaries))
        return {"status": "completed", "output": {"summary": instruction, "report": "\n".join(report_lines), "input_sources": sorted(node_outputs.keys())}, "output_ref": "analysis_output", "evidence": {"task_graph_step_id": str(node.get("step_id") or ""), "analysis_mode": "internal"}, "input_sources": sorted(node_outputs.keys())}

    def _execute_ask_human_node(self, *, node: dict[str, Any], node_outputs: dict[str, dict[str, Any]]) -> dict[str, Any]:
        params = dict(node.get("params")) if isinstance(node.get("params"), dict) else {}
        approval = dict(node.get("approval")) if isinstance(node.get("approval"), dict) else {}
        response = params.get("human_response")
        if not isinstance(response, str) or not response.strip():
            response = approval.get("response")
        if isinstance(response, str) and response.strip():
            clean_response = response.strip()
            return {"status": "completed", "output": {"summary": f"\u4eba\u5de5\u8f93\u5165\u5df2\u786e\u8ba4: {clean_response}", "human_response": clean_response, "input_sources": sorted(node_outputs.keys())}, "output_ref": "human_response", "evidence": {"task_graph_step_id": str(node.get("step_id") or ""), "question": node.get("instruction") or node.get("reason")}, "input_sources": sorted(node_outputs.keys())}
        request = normalize_approval_request({"level": "step", "approval_id": approval.get("approval_id") or f"human:{node.get('step_id')}", "step_id": node.get("step_id"), "reason": node.get("instruction") or node.get("reason") or "\u9700\u8981\u4eba\u5de5\u8f93\u5165", "risk_level": approval.get("risk_level") or "MEDIUM", "impact_scope": approval.get("impact_scope") or ["human_input"], "recommended_action": approval.get("recommended_action") or "collect_human_input_and_resume"})
        record = normalize_approval_record({"request": request, "state": "pending", "actor": approval.get("actor"), "note": approval.get("note"), "error": "human_input_required"})
        return {"status": "blocked", "output": {"summary": build_approval_summary_text(record), "approval_request": request, "question": node.get("instruction") or node.get("reason")}, "approval_record": record, "error": "human_input_required", "failure_classification": "permission"}

    def _build_finalize_output(self, *, task: dict[str, Any], node: dict[str, Any], node_outputs: dict[str, dict[str, Any]]) -> dict[str, Any]:
        sections: list[str] = []
        sources: list[str] = []
        receipt_command_ids: list[str] = []
        for output_ref, payload in node_outputs.items():
            if not isinstance(payload, dict):
                continue
            summary = payload.get("summary")
            report = payload.get("report")
            tool_result = payload.get("tool_result") if "tool_result" in payload else payload.get("result")
            ids = payload.get("receipt_command_ids")
            if isinstance(ids, list):
                for receipt_id in ids:
                    if isinstance(receipt_id, str) and receipt_id and receipt_id not in receipt_command_ids:
                        receipt_command_ids.append(receipt_id)
            if isinstance(summary, str) and summary.strip():
                section_text = summary.strip()
                if str(payload.get("tool_name")) in POSITION_QUERIES:
                    # Position rows are delivered separately from the bounded narrative.
                    if payload.get("receipt_status") == "completed" and isinstance(tool_result, dict):
                        data = tool_result.get("result")
                        if isinstance(data, dict) and isinstance(data.get("positions"), list):
                            count = len(data["positions"])
                            section_text += f" · 本次查询返回 {count} 笔持仓。"
                            total = data.get("total_delta")
                            if type(total) in (int, float) and data.get("delta_scope") == "raw_page_sum_no_fx_conversion":
                                section_text += f"本页原始 Delta 合计（未折汇）为 {total}。"
                elif tool_result is not None and " -> " not in section_text:
                    try:
                        compact = json.dumps(tool_result, ensure_ascii=False)
                    except Exception:
                        compact = str(tool_result)
                    if compact:
                        section_text = f"{section_text} -> {compact[:500]}"
                sections.append(section_text)
                sources.append(output_ref)
            elif isinstance(report, str) and report.strip():
                sections.append(report.strip())
                sources.append(output_ref)
        if not sections:
            payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
            default_summary = payload.get("content") if isinstance(payload.get("content"), str) else "\u4efb\u52a1\u5df2\u6267\u884c"
            sections.append(default_summary)
        complete = all(p.get("receipt_status", "completed") == "completed"
                       for p in node_outputs.values() if isinstance(p, dict))
        return {"summary": "\n".join(sections), "sources": sources, "receipt_command_ids": receipt_command_ids, "finalize_reason": node.get("reason"), "task_graph_completed": complete}

    def _classify_receipt_error(self, receipt: dict[str, Any]) -> str:
        classification = receipt.get("failure_classification")
        if isinstance(classification, str) and classification:
            return classification
        error = str(receipt.get("error") or "")
        if error in {"approval_required", "approval_reason_required", "rbac_denied", "policy_denied", "watchdog_repeated_tool_call"}:
            return "permission"
        if error in {"approval_rejected", "approval_expired"}:
            return "permission"
        if error == "invalid_command":
            return "validation"
        if error in {"unknown_action", "handler_missing"}:
            return "dependency"
        if error == "tool_timeout":
            return "timeout"
        return "runtime"

    def _check_step_approval(self, *, node: dict[str, Any]) -> dict[str, Any] | None:
        approval = node.get("approval")
        if not isinstance(approval, dict) or approval.get("required") is not True:
            return None
        request = normalize_approval_request({"level": "step", "approval_id": approval.get("approval_id") or f"step:{node.get('step_id')}", "step_id": node.get("step_id"), "reason": approval.get("reason") or node.get("reason"), "risk_level": approval.get("risk_level") or "HIGH", "impact_scope": approval.get("impact_scope") or [str(node.get("target_agent") or node.get("kind") or "system")], "recommended_action": approval.get("recommended_action") or "review_and_resume_step"})
        explicit_state = str(approval.get("state") or "pending").strip().lower()
        actor = approval.get("actor") if isinstance(approval.get("actor"), str) and approval.get("actor") else None
        note = approval.get("note") if isinstance(approval.get("note"), str) and approval.get("note") else None
        if explicit_state in {"approved", "resumed"}:
            return None
        if explicit_state == "rejected":
            record = normalize_approval_record({"request": request, "state": "rejected", "actor": actor, "note": note, "error": "approval_rejected"})
            return {"status": "blocked", "output": {"summary": build_approval_summary_text(record), "approval_request": request}, "approval_record": record, "error": "approval_rejected", "failure_classification": "permission"}
        if explicit_state == "expired":
            record = normalize_approval_record({"request": request, "state": "expired", "actor": actor, "note": note, "error": "approval_expired"})
            return {"status": "blocked", "output": {"summary": build_approval_summary_text(record), "approval_request": request}, "approval_record": record, "error": "approval_expired", "failure_classification": "permission"}
        record = normalize_approval_record({"request": request, "state": "pending", "actor": actor, "note": note, "error": "approval_required"})
        return {"status": "blocked", "output": {"summary": build_approval_summary_text(record), "approval_request": request}, "approval_record": record, "error": "approval_required", "failure_classification": "permission"}

    def _build_command_approval_record(self, *, step_id: str, receipt: dict[str, Any]) -> dict[str, Any] | None:
        approval_trace = receipt.get("approval_trace")
        if not isinstance(approval_trace, dict) or not approval_trace.get("required"):
            return None
        request = receipt.get("approval_request")
        if not isinstance(request, dict):
            request = {"level": "command", "approval_id": f"command:{receipt.get('command_id')}", "step_id": step_id, "command_id": receipt.get("command_id"), "tool_name": receipt.get("tool_name"), "reason": ((receipt.get("evidence") or {}).get("reason") if isinstance(receipt.get("evidence"), dict) else None) or "approval_required", "risk_level": ((((receipt.get("inputs") or {}).get("_event") or {}).get("severity")) if isinstance((receipt.get("inputs") or {}).get("_event"), dict) else None) or "HIGH", "impact_scope": ["system"], "recommended_action": "review_and_confirm_command_execution"}
        record = normalize_approval_record({"request": request, "state": receipt.get("approval_state") or approval_trace.get("current_state") or "pending", "actor": ((receipt.get("inputs") or {}).get("approval") or {}).get("actor") if isinstance((receipt.get("inputs") or {}).get("approval"), dict) else None, "note": ((receipt.get("inputs") or {}).get("approval") or {}).get("note") if isinstance((receipt.get("inputs") or {}).get("approval"), dict) else None, "error": receipt.get("error")})
        record["step_id"] = step_id
        record["command_id"] = receipt.get("command_id")
        record["tool_name"] = receipt.get("tool_name")
        return record
