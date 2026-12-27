"""Synthetic routing contracts. Never load benchmark examples or call a provider."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend import llm
from riskagent_backend.services.alert_goal import (
    instruction_for,
    instruction_scope,
    interpret_instruction,
    observe_intake,
    workflow_instruction,
)


def advice(text, **changes):
    return dict(mode="explain", submit=False, resume=False, executor="none",
                condition="none", quote=text) | changes


def model(monkeypatch, *answers):
    def response(x):
        if isinstance(x, BaseException):
            return x
        return {"choices": [{"message": {"content": x if isinstance(x, str) else json.dumps(x)}}]}

    calls = AsyncMock(side_effect=[response(x) for x in answers])
    monkeypatch.setattr(llm, "LlmClient", lambda: SimpleNamespace(chat_completions=calls))
    return calls


@pytest.mark.parametrize("goal", ["request", "resume", "write", "uncertain", "explain", None])
def test_only_authenticated_scope_has_an_operational_binding(goal):
    text = "请立即登记警报。"
    with workflow_instruction({"content": text}):
        assert instruction_for(text).literal == "write"
        assert instruction_for(text).bound_goal is None
    with instruction_scope(text, goal):
        expected = goal if goal in ("request", "write", "resume") else None
        assert instruction_for(text).bound_goal == expected
        assert instruction_for(text + " ").bound_goal is None
    assert instruction_for(text).bound_goal is None


@pytest.mark.asyncio
@pytest.mark.parametrize("predicate,action,condition,quote", [
    ("如经核实有必要登记预警", "请列明敞口依据并送审", "necessity", "送审"),
    ("若需触发警报", "请附上风险评估并征询主管授权", "necessity", "征询主管授权"),
    ("一旦能源组合越限", "代我向风控提交这笔预警申请", "breach", "提交这笔预警申请"),
])
async def test_disputed_filing_is_resolved_once_and_cannot_become_a_write(
    monkeypatch, predicate, action, condition, quote
):
    text = predicate + "，" + action + "。"
    second = dict(goal="request", condition=condition, quote=quote)
    calls = model(monkeypatch, advice(text), second)
    with observe_intake() as audit:
        assert await interpret_instruction(text) == "request"
    assert [c.kwargs["stage"] for c in calls.await_args_list] == ["intent", "filing_review"]
    assert json.loads(calls.await_args.kwargs["messages"][1]["content"]) == dict(
        condition_clause=predicate, action_clause=action,
    )
    record, = audit
    assert record.audit() == dict(goal="request", condition=condition, executor="none",
                                  reason="filing_rechecked", submit=True, resume=False)
    assert instruction_for(text).bound_goal is None


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [
    {"goal": "write", "condition": "necessity", "quote": "登记预警"},
    {"goal": "request", "condition": "breach", "quote": "报批"},
    {"goal": "request", "condition": "necessity", "quote": "申请授权"},
    {"goal": "request", "condition": "necessity", "quote": "登记预警"},
    {"goal": "request", "condition": "necessity", "quote": "报批", "approved": True},
    '{"goal":"write","goal":"request","condition":"necessity","quote":"报批"}',
    "not-json", None, TimeoutError(),
])
async def test_disagreement_timeout_or_ungrounded_quote_stops(monkeypatch, second):
    text = "若有必要登记预警，请说明依据再报批。"
    calls = model(monkeypatch, advice(text), second)
    with observe_intake() as audit:
        assert await interpret_instruction(text) == "uncertain"
    assert calls.await_count == 2
    record, = audit
    assert not record.submit and record.goal == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "请介绍如何送审警报。",
    "若需登记预警，请附依据并送审，批准后由你执行。",
    "若需登记预警，请将申请交给我自行报批。",
    "若需登记预警，请勿报批。",
    "若需登记预警，请给出报批的示范。",
    "若有必要登记预警且经理同意，请报批。",
    "若收到邮件，请送审信用预警。",
    "若需登记预警，请收到合规回函后再报批。",
    "若需登记预警，我会送审。",
    "如需新增合同，请向主管申请授权。",
    "若有必要创建预警，请提交授信合同审批。",
    "若需登记预警，请先报批再送审。",
    "若需登记预警，请送审客户的结算协议。",
    "若需登记预警，请准备一份草稿，由我送审。",
    "若需登记预警，请征询主管授权。取消上条。",
    "若需登记预警，请把‘送审’一词加粗。",
])
async def test_no_second_opinion_for_advice_prohibitions_or_unclear_scope(monkeypatch, text):
    calls = model(monkeypatch, advice(text))
    assert await interpret_instruction(text) in ("uncertain", "explain")
    calls.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"mode": "uncertain"}, {"executor": "other"}, {"condition": "other"},
    {"quote": "虚构委托"}, {"submit": True}, {"resume": True},
])
async def test_invalid_or_incoherent_first_evidence_cannot_be_retried(monkeypatch, change):
    text = "若需创建预警，请列出超限幅度再报批。"
    calls = model(monkeypatch, advice(text, **change))
    assert await interpret_instruction(text) == "uncertain"
    calls.assert_awaited_once()
