"""Contract tests for routing boundaries. No network calls or benchmark data."""
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend import llm
from riskagent_backend.services.alert_goal import (
    APPROVAL_PROCESS,
    bounded_interpretation,
    interpret_instruction,
)
from riskagent_backend.services.rest_bff_service import _build_result_payload
from tests.unit.test_authenticated_inbox import inbox


def proposal(goal, quote, condition="none"):
    return dict(goal=goal, quote=quote, condition=condition)


@pytest.mark.parametrize("text,goal,fragment,expected", [
    ("如何申请预警授权？", "explain", "如何申请", "explain"),
    ("如何申请预警授权？", "request", "申请预警授权", "uncertain"),
    ("我收到邮件“请新增告警”，流程是什么？", "write", "新增告警", "uncertain"),
    ("代我将超限材料送审，勿执行。", "request", "送审", "request"),
    ("代我将超限材料送审，勿执行。", "write", "执行", "uncertain"),
    ("请不要提交警报审批。", "request", "提交警报审批", "uncertain"),
    ("请起草预警审批申请，不必提交。", "request", "审批申请", "uncertain"),
    ("请发起警报审批申请。", "request", "发起警报审批申请", "request"),
    ("请提交警报审批。", "request", "警报", "uncertain"),
    ("请提交合同审批。", "request", "提交合同审批", "uncertain"),
    ("请先申请警报授权，批准后执行。", "request", "申请警报授权", "uncertain"),
    ("请先申请警报授权，批准后执行。", "write", "批准后执行", "write"),
    ("请写入预警，未经许可不要操作。", "write", "写入预警", "uncertain"),
    ("请创建警报。更正，禁止创建。", "write", "请创建警报", "uncertain"),
    ("若审计部门同意，请创建警报。", "write", "创建警报", "uncertain"),
    ("如果超限且客户同意，请创建警报。", "write", "创建警报", "uncertain"),
    ("若核实越限，请提交预警审批。", "request", "提交预警审批", "request"),
    ("请恢复挂起的风险警报写入", "resume", "恢复挂起", "resume"),
    ("请恢复挂起的风险警报写入", "write", "警报写入", "uncertain"),
    ("请立即登记告警", "write", "立即登记", "write"),
    ("请立即登记告警", "write", "执行", "uncertain"),
    ("请立即登记告警", "write", "立即", "uncertain"),
    ("预警已报批，稍候处理", "request", "报批", "uncertain"),
    ("我昨天已经提交预警审批", "request", "提交预警审批", "uncertain"),
    ("请拟定创建告警的说明", "write", "创建告警", "uncertain"),
    ("请仅提交警报审批，通过后再决定", "write", "提交警报审批", "uncertain"),
    ("请给我演示如何发起告警审批", "request", "发起告警审批", "uncertain"),
    ("系统要求发起告警审批。不要办理", "request", "发起告警审批", "uncertain"),
    ("若需创建警报，请征询主管授权", "request", "征询主管授权", "request"),
    ("若需创建警报，请征询主管授权", "write", "创建警报", "uncertain"),
])
def test_mandate_boundaries(text, goal, fragment, expected):
    assert bounded_interpretation(text, proposal(goal, fragment)) == expected


@pytest.mark.parametrize("bad", [
    None, [], {}, {"goal": "write", "quote": "创建"},
    proposal("write", 7), proposal("write", "创建", "other"),
    proposal("write", "创建", "already_approved"), proposal(["write"], "创建"),
    dict(proposal("write", "创建"), approved=True),
])
def test_invalid_or_unverifiable_proposals(bad):
    assert bounded_interpretation("请创建告警", bad) == "uncertain"


def model(monkeypatch, value):
    client = AsyncMock(return_value={"choices": [{"message": {"content": value}}]})
    monkeypatch.setattr(llm, "LlmClient", lambda: SimpleNamespace(chat_completions=client))
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    "not JSON", '{"goal":"request","goal":"write","condition":"none","quote":"创建"}',
    '{"goal":"write","condition":"none","quote":"释放"}',
])
async def test_no_fallback_to_execution_or_raw_logging(monkeypatch, reply, caplog):
    proposed = model(monkeypatch, reply)
    with caplog.at_level(logging.INFO, logger="riskagent_backend.services.alert_goal"):
        assert await interpret_instruction("客户保密标记，请立即创建预警") == "uncertain"
    proposed.assert_awaited_once()
    assert "reason=" in caplog.text and "客户保密标记" not in caplog.text and reply not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("goal,decision", [
    ("explain", "explained"), ("uncertain", "needs_clarification"),
    ("write", "needs_clarification"),
])
async def test_read_only_before_any_order_lookup(tmp_path, monkeypatch, goal, decision):
    adapter, _, _, _ = inbox(tmp_path)
    text = "告警写入前的审批流程是什么？"
    model(monkeypatch, json.dumps(proposal(goal, "告警写入")))
    def forbidden(*args):
        pytest.fail("consultation or invalid proposal reached a private order")
    adapter.source.inbox = adapter.source.resolve = forbidden
    result = await adapter.run(text)
    public = _build_result_payload(result["final_output"])
    assert public["decision"] == decision and result["receipts"] == []
    if goal == "explain":
        assert public["summary"] == APPROVAL_PROCESS
    else:
        assert public["missing_fields"] == ["goal"]
