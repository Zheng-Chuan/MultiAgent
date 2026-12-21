"""Authenticated order integration through the public facade, without external services."""

from dataclasses import replace
import asyncio
from threading import Event
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.orchestration import run_user_task, proactive_workflow
from riskagent_backend.orchestration.alert_continuation import AlertJournal
from riskagent_backend.orchestration.alert_host import Review
from riskagent_backend.orchestration.workflow_planning import (
    _check_alert_plan,
    _include_alert_hint,
    _restore_identity,
)
from riskagent_backend.proactive_agents.roles import ProactiveIntentAgent
from tests.unit.test_scoped_events import fixture


@pytest.mark.asyncio
async def test_valid_order_reaches_real_planner_interface_with_frozen_step(
    tmp_path, monkeypatch
):
    directory, state, task = fixture(tmp_path)
    seen = []

    async def invoke(*, task, alert_host):
        output = {
            "nodes": [dict(kind="tool_call", tool_name="write_alert", step_id="plan")]
        }
        _restore_identity(task, output, alert_host)
        seen.append((task, output))
        return {"status": "blocked"}

    monkeypatch.setattr(proactive_workflow, "run_proactive_workflow", invoke)
    # Independent work on the same date must neither shadow nor supply this order.
    event = state["events"][0]
    state["events"] = (replace(event, task_id="other"), event)
    await run_user_task(task=task, event_directory=directory)
    assert seen[0][0] == task and seen[0][0] is not task
    assert seen[0][1]["nodes"][0]["step_id"] == state["ticket"].step_id


@pytest.mark.asyncio
async def test_keyword_only_service_injection_and_no_unscoped_fallback(
    tmp_path, monkeypatch
):
    directory, state, task = fixture(tmp_path)
    plan = AsyncMock()
    monkeypatch.setattr(proactive_workflow, "run_proactive_workflow", plan)
    with pytest.raises(ValueError):
        await run_user_task(task=task, alert_host=object(), event_directory=directory)
    with pytest.raises(ValueError):
        await run_user_task(task=task, continuation_id="hello")
    for task in (
        dict(task, resume={"approval_decision": True}),
        dict(task, session_id="wrong"),
    ):
        result = await run_user_task(task=task, event_directory=directory)
        assert result["final_output"]["decision"] == "denied"
    plan.assert_not_awaited()


async def deferred(tmp_path, instruction="请只提交告警审批申请"):
    directory, state, task = fixture(tmp_path, instruction)
    journal = AlertJournal(tmp_path / "journal")
    events = state["events"]
    state["events"] = ()
    args = dict(task=task, event_directory=directory, journal=journal)
    out = await run_user_task(**args)
    assert out["status"] == "blocked"
    token = out["final_output"]["continuation_id"]
    assert journal.inspect(token, owner="session")["step_id"] == "desk-hold"
    args["continuation_id"] = token
    state["events"] = events
    return args, state


@pytest.mark.asyncio
async def test_cannot_turn_event_pause_into_a_manual_grant_or_write(tmp_path):
    args, state = await deferred(tmp_path)
    with pytest.raises(PermissionError):
        args["journal"].resume(
            args["continuation_id"],
            owner="session",
            goal="request",
            desks=frozenset({"EQ"}),
            book=state["auth"].book,
            fields={},
        )
    outcome = await run_user_task(**args)
    assert outcome["status"] == "stopped" and not outcome["receipts"]
    assert outcome["final_output"]["decision"] == "approval_requested"
    assert not outcome["final_output"]["executable"]
    assert (await run_user_task(**args))["final_output"][
        "decision"
    ] == "stale_or_replayed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation", ["conflict", "revoke", "repeat", "substitution", "expired", "malformed"]
)
async def test_event_pause_preserves_identity(tmp_path, mutation):
    args, state = await deferred(tmp_path)
    e = state["events"][0]
    if mutation == "conflict":
        args["task"]["payload"]["context"] = {"desk": "FX"}
    if mutation == "revoke":
        state["events"] = (replace(e, revoked=True),)
    if mutation == "repeat":
        state["events"] *= 2
    if mutation == "substitution":
        state["auth"] = replace(state["auth"], revision="reissued")
    if mutation == "expired":
        state["auth"] = replace(state["auth"], expires=1)
    if mutation == "malformed":
        args["continuation_id"] = "invalid"
    out = await run_user_task(**args)
    assert out["status"] == "blocked" and not out["receipts"]


@pytest.mark.asyncio
async def test_cancelled_review_cannot_dispatch(tmp_path):
    args, state = await deferred(tmp_path, "请核实后创建预警")
    started, finished = Event(), Event()

    def reviewer(app):
        started.set()
        assert finished.wait(3)
        return Review(app["digest"], True, b"no")

    args["event_directory"] = replace(args["event_directory"], review=reviewer)
    job = asyncio.create_task(run_user_task(**args))
    assert await asyncio.to_thread(started.wait, 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    finished.set()
    for _ in range(80):
        state = args["journal"].inspect(args["continuation_id"], owner="session")
        if state["terminal"]:
            break
        await asyncio.sleep(0.02)
    assert state["terminal"]["decision"] == "revoked"


def test_resume_checks_root_identity_and_does_not_remove_new_dependencies(tmp_path):
    d, state, task = fixture(tmp_path)
    original = replace(d, review=lambda _: None).bind(task)
    step = state["ticket"].step_id
    assert original.execute(task, step, {})["decision"] == "awaiting_approval"
    resume = "请恢复挂起并完成告警写入"
    task["payload"]["content"] = resume
    state["auth"] = replace(state["auth"], instruction=resume)
    host = d.bind(task)
    context = {}
    _include_alert_hint(context, task, host)
    assert context == {"host_alert": "resume"}
    output = dict(
        nodes=[
            dict(
                kind="tool_call",
                tool_name="write_alert",
                step_id="fresh",
                depends_on=["change"],
            )
        ]
    )
    _restore_identity(task, output, host)
    review = {"ok": True}
    _check_alert_plan(context, output, review)
    assert not review["ok"] and output["nodes"][0]["depends_on"] == ["change"]
    assert output["nodes"][0]["step_id"] == "fresh"


@pytest.mark.parametrize(
    "name", ["root_cause", "investigate", "analyze", "recover", "request_approval"]
)
def test_replanning_an_interrupted_operation_is_distinct_from_reporting(name):
    agent = object.__new__(ProactiveIntentAgent)
    out = agent._convert_to_standard_format(
        dict(intent=name, slots={"deliverable": "replanned_operation"}, risk="HIGH")
    )
    assert out["primary_intent_type"] == (
        "request_approval" if name == "request_approval" else "recover"
    )
    assert out["permission_requirements"]["requires_human_approval"]
