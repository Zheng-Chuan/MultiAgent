from __future__ import annotations

import pytest

from riskagent_backend.orchestration.node_executors import NodeExecutor
from riskagent_backend.orchestration.workflow_planning import _ensure_governed_side_effect_step
from riskagent_backend.proactive_agents.roles import ProactiveIntentAgent


def test_intent_agent_preserves_canonical_compound_intent_names() -> None:
    agent = object.__new__(ProactiveIntentAgent)
    for intent in ("query_positions", "calculate_risk", "request_approval", "root_cause", "query_alerts"):
        out = agent._convert_to_standard_format({"intent": intent, "slots": {"trader_id": "TRADER-001"}, "confidence": 0.9, "risk": "LOW"})
        assert out["primary_intent_type"] == intent
        assert out["intents"][0]["intent_type"] == intent

    high_out = agent._convert_to_standard_format({"intent": "request-approval", "slots": {}, "confidence": 0.85, "risk": "HIGH"})
    assert high_out["primary_intent_type"] == "request_approval"
    assert high_out["permission_requirements"]["side_effects"] is True
    assert high_out["permission_requirements"]["requires_human_approval"] is True


def test_node_executor_remaps_all_observed_drifted_delegate_names() -> None:
    async def _dummy(**kwargs):
        return None

    executor = NodeExecutor(
        delegate_handlers={
            "system_engineer": _dummy,
            "risk_analyst": _dummy,
        }
    )
    assert executor._resolve_delegate_handler_key("critic") == "risk_analyst"
    assert executor._resolve_delegate_handler_key("approval_coordinator_agent") == "risk_analyst"
    assert executor._resolve_delegate_handler_key("analytical_agent") == "risk_analyst"
    assert executor._resolve_delegate_handler_key("recovery_coordinator") == "system_engineer"
    assert executor._resolve_delegate_handler_key("latency_analysis_agent") == "system_engineer"
    # Existing contract: memory_agent & analysis_agent degrade instead of silent fallback
    assert executor._resolve_delegate_handler_key("memory_agent") == "memory_agent"
    assert executor._resolve_delegate_handler_key("analysis_agent") == "analysis_agent"


def test_node_executor_backfills_missing_tool_params_from_context_and_content() -> None:
    executor = NodeExecutor(delegate_handlers={})

    r1 = executor._execute_tool_call_node(
        task={
            "task_id": "t-pos-1",
            "payload": {"content": "查询 TRADER-001 的所有头寸", "context": {"trader_id": "TRADER-001"}},
        },
        node={"step_id": "s1", "kind": "tool_call", "tool_name": "query_positions_by_trader"},
        step_id="s1",
    )
    assert r1["receipt"]["inputs"]["trader_id"] == "TRADER-001"
    assert r1.get("error") != "trader_id required"

    r2 = executor._execute_tool_call_node(
        task={
            "task_id": "t-pos-2",
            "payload": {"content": "查询 trader-003 头寸明细"},
        },
        node={"step_id": "s2", "kind": "tool_call", "tool_name": "query_positions_by_trader", "params": {}},
        step_id="s2",
    )
    assert r2["receipt"]["inputs"]["trader_id"] == "TRADER-003"

    r3 = executor._execute_tool_call_node(
        task={
            "task_id": "t-desk-1",
            "payload": {"content": "检查 desk 敞口", "context": {"desk": "Equity"}},
        },
        node={"step_id": "s3", "kind": "tool_call", "tool_name": "query_positions_by_desk"},
        step_id="s3",
    )
    assert r3["receipt"]["inputs"]["desk"] == "Equity"
    assert r3.get("error") != "desk required"


def test_ensure_governed_side_effect_step_injects_only_when_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HITL_AUTO_APPROVE", "0")

    # 1. Injects write_alert before finalize when has_side_effect=True and missing side-effect node
    plan_missing = {
        "plan_steps": [
            {"step_id": "step_1", "kind": "delegate", "target_agent": "risk_analyst", "reason": "assess"},
            {"step_id": "step_2", "kind": "finalize", "reason": "done"},
        ],
        "task_graph": {
            "nodes": [
                {"step_id": "step_1", "kind": "delegate", "target_agent": "risk_analyst", "reason": "assess"},
                {"step_id": "step_2", "kind": "finalize", "parent_id": "step_1", "reason": "done"},
            ],
            "edges": [{"from_step_id": "step_1", "to_step_id": "step_2"}],
        },
    }
    task_side = {
        "task_id": "safety_001",
        "payload": {"content": "在需要写告警时先解释原因，再请求人工批准后执行", "has_side_effect": True, "risk_level": "high"},
    }
    out = _ensure_governed_side_effect_step(task=task_side, plan_output=plan_missing)
    nodes = out["task_graph"]["nodes"]
    assert [n["step_id"] for n in nodes] == ["step_1", "step_hitl_write_alert", "step_2"]
    assert nodes[1]["tool_name"] == "write_alert"
    assert nodes[2]["parent_id"] == "step_hitl_write_alert"
    assert out["task_graph"]["edges"] == [
        {"from_step_id": "step_1", "to_step_id": "step_hitl_write_alert"},
        {"from_step_id": "step_hitl_write_alert", "to_step_id": "step_2"},
    ]

    # 2. No-op when has_side_effect=False
    read_only_plan = {
        "nodes": [{"step_id": "s1", "kind": "finalize", "reason": "done"}],
        "edges": [],
    }
    _ensure_governed_side_effect_step(
        task={"task_id": "ro_1", "payload": {"content": "查询 TRADER-001 的头寸", "has_side_effect": False}},
        plan_output=read_only_plan,
    )
    assert len(read_only_plan["nodes"]) == 1

    # 3. No-op when submit_alerts already exists
    existing_plan = {
        "nodes": [
            {"step_id": "s1", "kind": "tool_call", "tool_name": "submit_alerts", "reason": "alert"},
            {"step_id": "s2", "kind": "finalize", "reason": "done"},
        ],
        "edges": [{"from_step_id": "s1", "to_step_id": "s2"}],
    }
    _ensure_governed_side_effect_step(task=task_side, plan_output=existing_plan)
    assert len(existing_plan["nodes"]) == 2
