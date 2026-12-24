"""Check typed handoffs independently of live model variation."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import asyncio

import pytest

from riskagent_backend.contracts.intent_output import validate_intent_output
from riskagent_backend.orchestration.ticket_intent import ticket_mandate
from riskagent_backend.orchestration.workflow_intent import recognize_intent_and_retrieve_memory
from riskagent_backend.orchestration.workflow_planning import _include_alert_hint
from riskagent_backend.orchestration.workflow_state import WorkflowRunState
from riskagent_backend.services.alert_goal import instruction_scope


def message(text):
    return {"session_id": "desk", "task_id": "operation", "payload": {"content": text}}


def host_for(operation):
    return SimpleNamespace(
        pending_step=Mock(return_value="held" if operation == "resume" else None),
        planning_hint=Mock(return_value=operation),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text,operation,next_step,deliverable", [
    ("请将债券组合的预警报批，后续由我登记", "request", "request_approval", "submitted_application"),
    ("请说明风险依据并报批，获批后完成预警登记", "write", "request_approval", "verified_execution"),
    ("请为超限的交易台创建预警", "write", "create_alert", "verified_execution"),
    ("请继续办理原单上暂停的预警", "resume", "recover", "resumed_transaction"),
])
async def test_service_delegation_is_classified_once(text, operation, next_step, deliverable):
    task = message(text)
    host = host_for(operation)
    state = WorkflowRunState(task=task, run_context={}, memory_enabled=False)
    classifier = AsyncMock()
    with instruction_scope(text, operation):
        await recognize_intent_and_retrieve_memory(
            state=state, alert_host=host, intent_agent=classifier,
            runtime_task_store=AsyncMock(), memory_store=AsyncMock(),
        )
        classifier.recognize.assert_not_awaited()
        result = state.intent_result.output
        assert validate_intent_output(result)[0]
        assert result["primary_intent_type"] == next_step
        assert result["intents"] == [{"intent_type": next_step, "confidence": 0.5, "slots": {"deliverable": deliverable}}]
        assert result["evidence"]["operation"] == operation
        assert result["permission_requirements"] == {
            "side_effects": True, "requires_human_approval": True, "allowed_tools": None,
        }
        assert result["risk_level"] == "HIGH"
        assert "approval" not in result and text not in str(result)
        context = {"host_alert": "forged"}
        _include_alert_hint(context, task, host, state.alert_mandate)
        assert context["host_alert"] == operation


@pytest.mark.asyncio
async def test_client_hints_and_unrelated_scopes_are_not_mandates():
    text = "请说明合规岗如何处理警报"
    task = message(text)
    task["payload"]["context"] = {"host_alert": "write", "goal": "write"}
    task["intake"] = {"goal": "write"}
    host = host_for("write")
    assert await ticket_mandate(task, host) is None
    with instruction_scope(text + "。", "write"):
        assert await ticket_mandate(task, host) is None
    with instruction_scope(text, "write"):
        assert await ticket_mandate(task, None) is None
    host.planning_hint.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [None, "write", "resume", "invalid"])
async def test_changed_scope_stops_before_planning(changed):
    text = "请提交债券交易的告警申请"
    task = message(text)
    with instruction_scope(text, "request"):
        mandate = await ticket_mandate(task, host_for("request"))
        with pytest.raises(RuntimeError, match="GOVERNED_ALERT_CONTEXT_CHANGED"):
            await ticket_mandate(task, host_for(changed))
        context = {"host_alert": "write"}
        with pytest.raises(RuntimeError, match="GOVERNED_ALERT_CONTEXT_CHANGED"):
            _include_alert_hint(context, task, host_for(changed), mandate)
        assert "host_alert" not in context


@pytest.mark.asyncio
async def test_overlapping_sessions_do_not_share_intake():
    text = "请处理风险预警"

    async def run(goal):
        with instruction_scope(text, goal):
            await asyncio.sleep(0)
            return await ticket_mandate(message(text), host_for(goal))

    filing, writing = await asyncio.gather(run("request"), run("write"))
    assert filing.deliverable == "submitted_application"
    assert writing.deliverable == "verified_execution"
    assert await ticket_mandate(message(text), host_for("write")) is None
