"""Business lifecycle invariants. No model or benchmark fixtures."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.contracts.intent_output import validate_intent_output
from riskagent_backend.orchestration.alert_intake import unresolved_alert
from riskagent_backend.proactive_agents.roles import ProactiveIntentAgent
from riskagent_backend.services.alert_goal import requested_goal


@pytest.mark.parametrize(
    "label", ["request_approval", "create_alert", "conditional_action", "recover"]
)
def test_resume_keeps_governance_and_waits_for_evidence(label):
    instruction = "请恢复上周暂停的预警登记，审批通过后再写入"
    agent = object.__new__(ProactiveIntentAgent)
    source = {"intent": label, "risk": "LOW", "slots": {"desk": "Unverified"}}
    out = agent._convert_to_standard_format(source, instruction=instruction)
    assert "deliverable" not in source["slots"]
    assert validate_intent_output(out)[0]
    assert out["primary_intent_type"] == out["intents"][0]["intent_type"] == "recover"
    assert out["intents"][0]["slots"]["deliverable"] == "resumed_transaction"
    assert out["risk_level"] == "HIGH"
    assert out["permission_requirements"]["requires_human_approval"]
    if label != "recover":
        assert out["evidence"]["reported_intent"] == label
    pause = unresolved_alert({"content": instruction}, out)
    assert pause["requested_goal"] == "resume"
    assert pause["task_graph_completed"] is False
    assert "desk" in pause["missing_fields"]


@pytest.mark.parametrize(
    "text",
    [
        "请先申请批准后再执行预警登记",
        "恢复挂起的告警前只提交审批申请，不要写入",
        "如何恢复已挂起的预警并登记？",
        "请恢复服务并创建新的告警",
        "请恢复原单数据，然后重新创建警报",
        "仅分析上周暂停的告警写入过程",
        "请恢复日报生成",
        "",
    ],
)
def test_no_upgrade_from_approval_by_hint_or_ambiguous_mention(text):
    out = object.__new__(ProactiveIntentAgent)._convert_to_standard_format(
        {"intent": "request_approval", "slots": {"deliverable": "resumed_transaction"}},
        task_type="recovery",
        instruction=text,
    )
    assert out["primary_intent_type"] == "request_approval"
    assert out["permission_requirements"]["requires_human_approval"]


@pytest.mark.parametrize(
    "label", ["query_positions", "query_alerts", "explain", "analyze"]
)
def test_no_promotion_of_read_actions(label):
    out = object.__new__(ProactiveIntentAgent)._convert_to_standard_format(
        {"intent": label}, instruction="请恢复待审警报的登记"
    )
    assert out["primary_intent_type"] == label


@pytest.mark.asyncio
async def test_alternate_path_supplies_the_same_user_instruction():
    agent = object.__new__(ProactiveIntentAgent)
    agent._base_agent = SimpleNamespace(
        ask_json=AsyncMock(
            return_value=SimpleNamespace(
                output={"intent": "create_alert", "risk": "LOW"}
            )
        )
    )
    text = "请恢复中断的警报写入"
    assert requested_goal(text) == "resume"
    out = await agent._generate_final_answer({"content": text}, [])
    assert out["primary_intent_type"] == "recover"
    assert out["permission_requirements"]["requires_human_approval"]
