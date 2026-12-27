"""Derive review candidates from complete read-only runs, never from a planner's prose."""

from riskagent_backend.contracts.agent_messages import validate_agent_receipt
from riskagent_backend.orchestration.tool_registry import get_tool_meta


def delivery_issue(execution):
    """An empty list of failed tool receipts is not a positive delivery verdict."""
    graph = execution.get("task_graph_execution") or {}
    final = execution.get("final_output") or {}
    if execution.get("status") != "completed" or graph.get("status") != "completed":
        return "incomplete_execution"
    # Recovered executions keep prior failures for diagnostics. The latest
    # attempt for each step determines delivery. No resumed trace is relearned.
    if (
        (graph.get("errors") and not graph.get("resume_history"))
        or graph.get("failed_step_id")
        or graph.get("blocked_step_id")
    ):
        return "execution_error"
    if (
        not isinstance(final, dict)
        or not final
        or (
            final.get("task_graph_completed") is True
            and (not final.get("sources") or not str(final.get("summary") or "").strip())
        )
        or final.get("task_graph_completed") is False
        or final.get("error")
        or final.get("ok") is False
        or final.get("degraded")
    ):
        return "missing_delivery"
    if any(
        not isinstance(r, dict) or r.get("status") != "completed" or r.get("ok") is not True
        for r in execution.get("receipts") or []
    ):
        return "unsuccessful_receipt"
    rows = graph.get("trace") or []
    if not rows or any(not isinstance(row, dict) or not row.get("step_id") for row in rows):
        return "missing_trace"
    latest = {row["step_id"]: row for row in rows}
    if any(row.get("status") not in ("completed", "skipped") for row in latest.values()):
        return "incomplete_step"
    for row in latest.values():
        if row.get("kind") == "tool_call" and row.get("status") == "completed":
            if row.get("tool_name") == "create_approval_request":
                if not (final.get("application") or {}).get("verified"):
                    return "missing_application"
            else:
                matches = [
                    r
                    for r in execution.get("receipts", [])
                    if r.get("step_id") == row["step_id"]
                    and r.get("tool_name") == row.get("tool_name")
                    and r.get("command_id") == row.get("command_id")
                ]
                if len(matches) != 1 or not validate_agent_receipt(matches[0])[0]:
                    return "missing_receipt"
                result = (matches[0].get("outputs") or {}).get("result")
                if row.get("tool_name") == "monitor_desk_exposure" and (
                    not isinstance(result, dict)
                    or (result.get("limits") or {}).get("status") != "evaluated"
                ):
                    return "indeterminate_exposure"
        if row.get("kind") != "delegate" or row.get("status") == "skipped":
            continue
        output = graph.get("node_outputs", {}).get(row.get("step_id"))
        if (
            row.get("status") != "completed"
            or row.get("error")
            or not isinstance(output, dict)
            or not output
            or output.get("degraded")
            or output.get("error")
            or output.get("ok") is False
        ):
            return "invalid_delegation"
    return None


def observed_method(plan, execution, *, run_id):
    """Project the actual read procedure, erasing arguments, run/step IDs and all text.

    A partial trace, a change of role, or an unaccounted-for command makes the
    method ineligible, even when a particular business outcome was acceptable.
    """
    graph = execution["task_graph_execution"]
    final = execution["final_output"]
    if (
        plan.get("degraded")
        or graph.get("resume_history")
        or graph.get("retry_records")
        or final.get("task_graph_completed") is not True
    ):
        return []
    actual = execution.get("task_graph", {})
    planned = plan.get("task_graph") or plan
    nodes = planned.get("nodes") or []
    trace = graph.get("trace") or []
    receipts = execution.get("receipts") or []
    if (
        not nodes
        or len(nodes) != len(trace)
        or len(nodes) != len(actual.get("nodes", []))
        or planned.get("edges") != actual.get("edges")
        or any(e.get("condition") not in (None, "always") for e in planned.get("edges", []))
        or receipts != graph.get("receipts")
    ):
        return []
    ordered = {n["step_id"]: i for i, n in enumerate(nodes)}
    if len(ordered) != len(nodes) or set(ordered) != set(graph["completed_steps"]):
        return []
    by_id = {row["step_id"]: row for row in trace}
    seen = set()
    steps = []
    for node, result in zip(nodes, actual["nodes"]):
        key, kind = node["step_id"], node["kind"]
        row = by_id.get(key)
        if (
            not row
            or row["kind"] != kind
            or row["status"] != "completed"
            or row.get("error")
            or result.get("status") != "completed"
            or node.get("condition") is not None
            or any(node.get(k) != result.get(k) for k in ("step_id", "kind", "target_agent", "tool_name"))
        ):
            return []
        if kind == "delegate":
            if key not in final["sources"]:
                return []
            name = node.get("target_agent")
            if name not in ("system_engineer", "risk_analyst") or name != row["target_agent"]:
                return []
        elif kind == "tool_call":
            name = node.get("tool_name")
            meta = get_tool_meta(name)
            if not meta or meta.capability != "read_only" or name == "skill_view":
                return []
            receipt = next((r for r in receipts if r.get("step_id") == key), None)
            if (
                not receipt
                or receipt["run_id"] != run_id
                or receipt["target_agent"] != (node.get("target_agent") or meta.owner)
                or receipt["side_effect"]
                or receipt["command_id"] in seen
                or receipt["command_id"] != row.get("command_id")
                or receipt["tool_name"] != name
                or row["tool_name"] != name
                or (receipt.get("outputs") or {}).get("action") != name
                or receipt["outputs"].get("result") is None
                or receipt["command_id"] not in final.get("receipt_command_ids", [])
            ):
                return []
            seen.add(receipt["command_id"])
        elif kind == "finalize":
            name = "finalize"
        else:
            return []
        ids = {e["from_step_id"] for e in planned.get("edges", []) if e["to_step_id"] == key}
        if node.get("parent_id"):
            ids.add(node["parent_id"])
        if kind == "delegate" and set(row.get("input_sources", [])) != ids:
            return []
        parents = sorted(ordered[parent] for parent in ids)
        steps.append(dict(description=name, kind=kind, depends_on=parents))
    if len(seen) != len(receipts) or all(s["kind"] == "finalize" for s in steps):
        return []
    return steps
