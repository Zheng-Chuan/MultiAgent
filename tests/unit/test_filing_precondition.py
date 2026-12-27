"""Host invariants for a conflicting first interpretation, without benchmark fixtures."""
import json
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.services import alert_goal as scope


def conflicting(text, condition="approval"):
    return dict(mode="explain", submit=False, resume=False, executor="none",
                condition=condition, quote=text)


@pytest.mark.asyncio
@pytest.mark.parametrize("clause,action,condition,quote", [
    ("如确需记录超限警报", "代我附上依据再呈报", "necessity", "呈报"),
    ("一旦期权组合超出限额", "请为风险预警列明数据并征求主管批准", "breach", "征求主管批准"),
    ("若需发出风险预警或者进行其他有状态变更的操作", "请提请合规审批", "necessity", "提请合规审批"),
    ("若经核实有必要新增这项警报或涉及其他有副作用的行为", "麻烦报批", "necessity", "报批"),
])
async def test_approval_as_object_requires_independent_evidence(
    monkeypatch, clause, action, condition, quote,
):
    text = clause + "，" + action
    second = dict(quote=quote, condition=condition, goal="request")
    parse = AsyncMock(side_effect=[conflicting(text), second])
    monkeypatch.setattr(scope, "_parse_instruction", parse)
    with scope.observe_intake() as audit:
        assert await scope.interpret_instruction(text) == "request"
    assert [call.args[2] for call in parse.await_args_list] == ["intent", "filing_review"]
    assert json.loads(parse.await_args.args[1]) == dict(condition_clause=clause, action_clause=action)
    record, = audit
    assert record.reason == "filing_rechecked" and record.condition == condition
    assert record.submit and record.executor == "none" and not record.resume
    assert scope.instruction_for(text).bound_goal is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "若需发出警报且风控同意，请报批",
    "若需发出警报或转走保证金，请送审",
    "若需发出警报或执行冻结账户操作，请送审",
    "若需发出警报，请等经理批准后送审",
    "若需发出警报，请在上级确认后送审",
    "若需发出警报，请获批再报批",
    "若需发出警报，请在主管审批以后再报批",
    "若需发出警报，请先征求授权，随后再呈报",
    "若需发出警报，请通知风控岗送审",
    "若需发出警报，请转告组长代我报批",
    "若需发出警报，请告诉我如何送审",
    "若需发出警报，请只起草材料勿送审",
    "若需发出警报，请先登记再报批",
    "若需发出警报，请代我提交扣款申请",
    "若获批，请将预警送审",
    "一旦期权组合超出限额，请列明数据并征求主管批准",
    "如确需新增信用证，请先说明再送审",
])
async def test_cannot_resolve_prior_consent_or_another_business_object(monkeypatch, text):
    parse = AsyncMock(return_value=conflicting(text))
    monkeypatch.setattr(scope, "_parse_instruction", parse)
    assert await scope.interpret_instruction(text) in ("uncertain", "explain")
    parse.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {"goal": "uncertain", "condition": "necessity", "quote": "报批"},
    {"goal": "request", "condition": "breach", "quote": "报批"},
    {"goal": "request", "condition": "other", "quote": "报批"},
    {"goal": "write", "condition": "necessity", "quote": "新增警报"},
    {"goal": "request", "condition": "necessity", "quote": "申请授权"},
    TimeoutError(),
])
async def test_approval_disagreement_never_creates_a_grant(monkeypatch, response):
    text = "若确需新增警报，请附上敞口明细再报批"
    parse = AsyncMock(side_effect=[conflicting(text), response])
    monkeypatch.setattr(scope, "_parse_instruction", parse)
    with scope.observe_intake() as audit:
        assert await scope.interpret_instruction(text) == "uncertain"
    assert parse.await_count == 2 and not audit[0].submit
