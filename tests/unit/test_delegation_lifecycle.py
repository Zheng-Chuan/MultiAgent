"""Contract tests with synthetic events. No provider grades or dataset inputs."""
from copy import deepcopy
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend import llm
from riskagent_backend.orchestration import proactive_workflow
from riskagent_backend.proactive_agents.roles import ProactiveIntentAgent
from riskagent_backend.services.alert_goal import (
    bounded_interpretation, instruction_scope, requested_goal,
)
from riskagent_backend.services.alert_outcome import annotate, describe, matches_order
from riskagent_backend.services.rest_bff_service import _public_outcome
from tests.unit.test_authenticated_inbox import inbox
from tests.unit.test_order_submission import intake
from tests.unit.test_scoped_events import fixture


def classify(text, label):
    agent = object.__new__(ProactiveIntentAgent)
    return agent._convert_to_standard_format(
        {"intent": label, "slots": {}, "risk": "LOW"}, instruction=text,
    )


@pytest.mark.parametrize("label", ["create_alert", "conditional_action"])
def test_one_handoff_for_ordinary_and_authenticated_paths(label):
    text = "若核实越限，请附证据报批这笔警报。"
    plain = classify(text, label)
    with instruction_scope(text, "request"):
        scoped = classify(text, label)
    assert plain == scoped
    assert scoped["primary_intent_type"] == "request_approval"
    assert scoped["evidence"]["reported_intent"] == label
    assert scoped["permission_requirements"]["requires_human_approval"]
    assert "approved" not in scoped["intents"][0]["slots"]


@pytest.mark.parametrize("label,obj", [
    ("query", "unspecified"), ("query_positions", "positions"), ("query_alerts", "alerts"),
])
def test_read_only_has_a_separate_axis_and_keeps_original_label(label, obj):
    result = classify("查询已提交审批的预警记录", label)
    assert result["primary_intent_type"] == label
    assert result["evidence"]["operation"] == "read"
    assert result["evidence"]["object"] == obj
    assert not result["permission_requirements"]["side_effects"]


@pytest.mark.parametrize("text", [
    "收到会计回函后请送审预警", "这笔告警准备送审，不要提交审批",
    "如经核实需要新增告警，待收到指示后请提交申请", "谁可以发起告警审批？",
    "预警审批申请由中台接收", "请草拟警报报批材料", "请转述“提请批准写入告警”",
])
def test_publication_authority_cannot_be_inferred(text):
    assert bounded_interpretation(text, dict(goal="request", quote=text, condition="none")) == "uncertain"


@pytest.mark.parametrize("goal,expected", [("write", "uncertain"), ("request", "request")])
def test_necessity_is_a_predicate_on_submission_only(goal, expected):
    text = "如经核实需要新增告警，请把风险理由写清楚并送审。"
    assert bounded_interpretation(text, dict(goal=goal, quote=text, condition="necessity")) == expected


@pytest.mark.asyncio
async def test_early_stop_preserves_reason_and_does_not_invent_an_intent(tmp_path, monkeypatch):
    adapter, _, _, _ = inbox(tmp_path)
    text = "请向法务报批该预警，待收到对方的回函再提交审批。"
    proposal = dict(mode="operate", submit=True, resume=False, executor="none",
                    condition="other", quote=text)
    fake = AsyncMock(return_value={"choices": [{"message": {"content": json.dumps(proposal)}}]})
    monkeypatch.setattr(llm, "LlmClient", lambda: SimpleNamespace(chat_completions=fake))
    adapter.source.resolve = lambda *_: pytest.fail("premature order lookup")
    result = await adapter.run(text)
    assert not result.get("intent") and not result["intake"]["workflow_classified"]
    assert result["intake"]["reason"] == "unverified_condition"
    assert result["business_outcome"]["business_state"] == "condition_unverified"
    assert result["business_outcome"]["next_action"] == "verify_condition"
    assert text not in str(result) and result["receipts"] == []
    fake.assert_awaited_once()


@pytest.mark.asyncio
async def test_filing_requires_matching_ledger_and_is_not_an_execution(tmp_path, monkeypatch):
    adapter, state, text = intake(tmp_path)

    async def workflow(*, task, alert_host):
        final = alert_host.execute(task, state["ticket"].step_id, {})
        return dict(final_output=final, status="completed", receipts=[])

    monkeypatch.setattr(proactive_workflow, "run_proactive_workflow", workflow)
    result = await adapter.run(text)
    assert result["business_outcome"]["business_state"] == "application_submitted"
    assert result["business_outcome"]["execution_status"] == "not_requested"
    assert result["receipts"] == [] and "intent" not in result
    output = result["final_output"]
    assert matches_order(adapter.ledger, state["ticket"], text, result, "application_submitted")
    assert not matches_order(adapter.ledger, replace(state["ticket"], subject="other"),
                             text, result, "application_submitted")
    assert not matches_order(adapter.ledger, state["ticket"], text+"!", result, "application_submitted")
    altered = deepcopy(result)
    altered["final_output"]["application"]["id"] = "f" * 32
    assert not matches_order(adapter.ledger, state["ticket"], text, altered, "application_submitted")
    assert describe(dict(result, receipts=[{"side_effect": True}]), "request")["business_state"] == "unverified"
    blocked = _public_outcome({"result": output, "business_state": "unverified"})
    assert "application_id" not in blocked and blocked["next_action"] == "reconcile"


def test_wait_is_not_a_vote_or_a_write(tmp_path):
    directory, state, task = fixture(tmp_path)
    host = directory.bind(task)
    host.review = lambda _: None
    outcome = host.execute(task, state["ticket"].step_id, {})
    result = dict(final_output=outcome, receipts=[], status="blocked")
    state_name = describe(result, "write")["business_state"]
    assert state_name == "awaiting_approval"
    instruction = task["payload"]["content"]
    assert matches_order(host.path, state["ticket"], instruction, result, state_name)
    with sqlite3.connect(host.path) as db:
        db.execute("UPDATE requests SET state='revoked'")
    assert not matches_order(host.path, state["ticket"], instruction, result, state_name)


def test_display_text_cannot_assert_verified_commit():
    fake = dict(decision="completed", goal="write", verified=True, receipt_ok=True,
                summary="done", alert_id="unverified", business_state="executed")
    stop = annotate(dict(final_output=fake, receipts=[]))
    assert stop["business_outcome"]["business_state"] == "unverified"
    assert "business_state" not in _public_outcome({"result": fake})
    assert requested_goal("未知范围") == "uncertain"


def test_verified_commit_needs_the_original_vote_receipt_and_frozen_command(tmp_path, monkeypatch):
    from riskagent_backend.services import alert_dialogue as dialogue
    from riskagent_backend.services.reviewed_alerts import Operator
    from riskagent_backend.orchestration.alert_host import Review

    directory, source, task = fixture(tmp_path)
    session = source["auth"]
    operator = Operator("independent", session.desks, session.expires, b"v" * 32)
    source["auth"] = replace(session, operators=(operator,))
    host = directory.bind(task)
    host.review = lambda app: Review(app["digest"], True, operator.credential)
    saved = {}
    monkeypatch.setattr(dialogue.alerts_repository, "save_alert_once",
                        lambda alert, **_: saved.update({alert["alert_id"]: alert}) or False)
    monkeypatch.setattr(dialogue.alerts_repository, "get_alert_by_id", saved.get)
    ticket = source["ticket"]
    final = host.execute(task, ticket.step_id, {})
    wire = final.pop("receipt")
    result = dict(final_output=final, receipts=[wire], status="completed")
    assert describe(result, "write")["business_state"] == "executed"
    assert matches_order(host.path, ticket, session.instruction, result, "executed")
    assert describe(result, "request")["business_state"] == "unverified"
    missing = dict(result, receipts=[])
    assert describe(missing, "write")["business_state"] == "unverified"
    assert matches_order(host.path, ticket, session.instruction, missing, "approval_recorded")
    visible = _public_outcome({"business_state": "approval_recorded", "result": final})
    assert visible["submission_status"] == "approved" and visible["execution_status"] == "not_verified"
    assert visible["next_action"] == "reconcile" and "勿重复提交" in visible["summary"]
    for mutate in (
        lambda r: r["approval_trace"]["history"].pop(1),
        lambda r: r.update(run_id="unrelated"),
        lambda r: r["inputs"]["approval"].update(approved=False),
        lambda r: r["outputs"]["result"].update(saved=False),
        lambda r: r.update(ok=False),
    ):
        damaged = deepcopy(wire)
        mutate(damaged)
        assert describe(dict(result, receipts=[damaged]), "write")["business_state"] == "unverified"
    with sqlite3.connect(host.path) as db:
        db.execute("UPDATE review_votes SET command_id='other'")
    assert not matches_order(host.path, ticket, session.instruction, result, "executed")
    assert not matches_order(host.path, ticket, session.instruction, missing, "approval_recorded")


@pytest.mark.parametrize("text,submit,quote,expected", [
    ("如需新增预警，请向财务主管申请批准。", True, "申请批准", "request"),
    ("如需新增预警，请向财务主管申请批准。", False, "申请批准", "uncertain"),
    ("如需新增预警，请向财务主管申请批准。", True, "新增预警", "uncertain"),
    ("如需新增预警，请向财务主管申请批准。", True, "经理授权", "uncertain"),
    ("如需执行报警操作，请暂不提交审批。", True, "提交审批", "uncertain"),
    ("如需登记警报，请送审，确认后再执行。", True, "请送审", "uncertain"),
    ("如需记录警报，请收到回函后报批。", True, "报批", "uncertain"),
    ("如需创建告警，能否申请批准？", True, "申请批准", "uncertain"),
])
def test_filing_projection_requires_independent_grounding(text, submit, quote, expected):
    from riskagent_backend.services.alert_goal import resolve_mandate

    fields = dict(mode="operate", executor="agent", submit=submit, resume=False,
                  condition="necessity", quote=quote)
    goal, reason = resolve_mandate(text, fields)
    assert goal == expected
    if expected == "request":
        assert reason == "filing_only"


@pytest.mark.parametrize("text,expected", [
    ("请恢复已暂停的警报登记", "resume"),
    ("暂停的告警写入请恢复原单", "resume"),
    ("请暂停原单，不要恢复预警登记", "uncertain"),
    ("请恢复已暂停的警报登记，暂缓执行", "uncertain"),
    ("先暂停告警写入，准备恢复原单", "uncertain"),
])
def test_prior_pause_does_not_cancel_current_recovery(text, expected):
    assert bounded_interpretation(text, dict(goal="resume", quote=text, condition="none")) == expected
