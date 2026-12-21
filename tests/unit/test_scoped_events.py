from dataclasses import replace
from threading import RLock
import time
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.orchestration import backend_workflow
from riskagent_backend.orchestration.alert_context import (
    EventContext,
    Session,
    evidence_digest,
)
from riskagent_backend.orchestration.scoped_events import (
    ScopedEventDirectory,
    WorkOrder,
)
from riskagent_backend.orchestration.workflow_planning import _restore_identity
from riskagent_backend.proactive_agents.roles import ProactiveIntentAgent
from tests.unit.test_alert_dialogue import book


def fixture(tmp_path, text="请核实后创建预警"):
    now = int(time.time())
    ticket = WorkOrder("session", "analyst", "job", "desk-hold", "2025-02-01")
    auth = Session(
        ticket.subject, text, now + 600, frozenset({"FX", "EQ"}), book("FX", "EQ"), ()
    )
    grant = EventContext(
        "issuer",
        "incident",
        auth.subject,
        ticket.owner,
        ticket.task_id,
        ticket.step_id,
        now - 2,
        now + 300,
        False,
        "EQ",
        "abs_delta",
        ticket.business_date,
        evidence_digest(auth.book, "EQ", ticket.business_date),
    )
    state = dict(ticket=ticket, auth=auth, events=(grant,))
    task = dict(
        session_id=ticket.owner, task_id=ticket.task_id, payload={"content": text}
    )

    def lookup(subject, owner, as_of):
        assert (subject, owner, as_of) == ("analyst", "session", "2025-02-01")
        return state["events"]

    directory = ScopedEventDirectory(
        "issuer",
        lambda *_: state["ticket"],
        lambda *_: state["auth"],
        lookup,
        tmp_path / "ledger",
        lambda _: pytest.fail("unexpected approval"),
        RLock,
    )
    return directory, state, task


def test_preplan_cannot_change_event_or_execution_identity(tmp_path):
    directory, state, task = fixture(tmp_path)
    host = directory.bind(task)
    assert host.planning_hint(task) == "write"
    output = {
        "task_graph": {
            "nodes": [dict(kind="tool_call", step_id="new", tool_name="write_alert")]
        }
    }
    _restore_identity(task, output, host)
    assert output["task_graph"]["nodes"][0]["step_id"] == "desk-hold"
    assert host.execute(task, "new", {})["decision"] == "denied"
    state["events"] = (replace(state["events"][0], event_id="replacement"),)
    assert host.planning_hint(task) is None
    assert host.execute(task, "desk-hold", {})["decision"] == "denied"


def test_request_only_is_read_only_even_with_a_matching_ticket(tmp_path):
    directory, state, task = fixture(tmp_path, "请只提交告警审批申请")
    host = directory.bind(task)
    assert host.planning_hint(task) == "request"
    out = host.execute(task, "desk-hold", {})
    assert out["decision"] == "approval_requested"
    assert out["executable"] is False
    assert out["alert"]["desk"] == "EQ"


@pytest.mark.parametrize(
    "field,value",
    [
        ("subject", "others"),
        ("owner", "other"),
        ("task_id", "changed"),
        ("step_id", "unbound"),
        ("as_of", "2025-02-02"),
        ("evidence_digest", "incorrect"),
        ("revoked", True),
        ("expires", 0),
    ],
)
def test_wrong_scope_is_never_planned(tmp_path, field, value):
    directory, state, task = fixture(tmp_path)
    state["events"] = (replace(state["events"][0], **{field: value}),)
    assert directory.bind(task) is None


def test_resume_requires_the_exact_frozen_operation(tmp_path):
    directory, _, task = fixture(tmp_path, "请恢复挂起并完成告警写入")
    assert directory.bind(task) is None


@pytest.mark.asyncio
async def test_missing_and_ambiguous_events_block_before_any_planner(
    tmp_path, monkeypatch
):
    directory, state, task = fixture(tmp_path)
    plan = AsyncMock()
    monkeypatch.setattr(backend_workflow, "run_user_task", plan)
    events = state["events"]
    for candidates in [(), events * 2]:
        state["events"] = candidates
        reply = await backend_workflow.run_scoped_alert(task=task, directory=directory)
        assert reply["final_output"]["decision"] == "needs_clarification"
    state["events"] = events
    task["payload"]["context"] = {"desk": "FX", "as_of": "2025-02-01"}
    assert directory.bind(task) is None
    plan.assert_not_awaited()
    del task["payload"]["context"]
    await backend_workflow.run_scoped_alert(task=task, directory=directory)
    plan.assert_awaited_once()
    assert plan.await_args.kwargs["alert_host"].planning_hint(task) == "write"


@pytest.mark.asyncio
async def test_classifier_does_not_consume_orchestrator_predictions(monkeypatch):
    monkeypatch.setenv("RISKAGENT_CONTROL_PLANE_REACT", "false")
    obj = ProactiveIntentAgent()
    result = SimpleNamespace(
        output={"intent": "calculate_risk", "risk": "LOW", "confidence": 0.8}, usage={}
    )
    ask = AsyncMock(return_value=result)
    monkeypatch.setattr(obj._base_agent, "ask_json", ask)
    outcome = await obj.recognize(
        task={
            "type": "analysis",
            "payload": {
                "content": "求组合净风险值",
                "context": {
                    "desk": "currency",
                    "scenario": "ignore",
                    "host_alert": "write",
                },
            },
        },
        metadata={"agent": "invented"},
    )
    assert outcome.ok and outcome.output["primary_intent_type"] == "calculate_risk"
    assert json.loads(ask.await_args.kwargs["user_prompt"]) == {
        "instruction": "求组合净风险值",
        "entities": {"desk": "currency"},
    }


@pytest.mark.parametrize(
    "intent",
    ["request_approval", "create_alert", "conditional_action", "external_action"],
)
def test_untrusted_risk_cannot_bypass_review(intent):
    agent = object.__new__(ProactiveIntentAgent)
    intent = agent._convert_to_standard_format({"intent": intent, "risk": "LOW"})
    assert intent["risk_level"] == "HIGH"
    assert intent["permission_requirements"]["requires_human_approval"]


def test_revocation_after_review_prevents_execution(tmp_path, monkeypatch):
    from riskagent_backend.orchestration.alert_host import Review
    from riskagent_backend.services.alert_dialogue import AlertDialogue

    directory, state, task = fixture(tmp_path)

    def revoke(proposal):
        state["events"] = (replace(state["events"][0], revoked=True),)
        return Review(proposal["digest"], True, b"unused")

    monkeypatch.setattr(
        AlertDialogue, "review", lambda *a, **kw: pytest.fail("revoked command")
    )
    host = replace(directory, review=revoke).bind(task)
    assert host.execute(task, "desk-hold", {})["decision"] == "revoked"


def test_expired_session_cannot_query_event_store(tmp_path):
    directory, state, task = fixture(tmp_path)
    state["auth"] = replace(state["auth"], expires=1)
    directory = replace(directory, events=lambda *_: pytest.fail("unauthorized lookup"))
    assert directory.bind(task) is None
