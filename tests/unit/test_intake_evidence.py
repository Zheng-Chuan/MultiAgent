import time
from unittest.mock import AsyncMock, MagicMock
import pytest

from riskagent_backend.orchestration.alert_intake import unresolved_alert
from riskagent_backend.orchestration.alert_continuation import AlertJournal
from riskagent_backend.orchestration.workflow_state import WorkflowRunState
from riskagent_backend.orchestration.workflow_intent import (
    recognize_intent_and_retrieve_memory,
)
from riskagent_backend.proactive_agents import ProactiveAgentResult
from riskagent_backend.proactive_agents.base import BaseProactiveAgent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,intent,goal",
    [
        ("请立即创建预警", "create_alert", "write"),
        ("请发起警报审批", "request_approval", "request"),
        ("请恢复待处理告警并完成写入", "recover", "resume"),
        ("请先申请批准后执行告警登记", "request_approval", "write"),
    ],
)
async def test_intake_preserves_unresolved_operation(
    text, intent, goal, tmp_path, monkeypatch
):
    path = tmp_path / "continuations"
    monkeypatch.setenv("RISKAGENT_ALERT_JOURNAL", str(path))
    task = dict(task_id="incident-log", session_id="owner", payload={"content": text})
    state = WorkflowRunState(
        task=task, run_context={}, task_id=task["task_id"], start_time=time.time()
    )
    agent = MagicMock()
    agent.recognize = AsyncMock(
        return_value=ProactiveAgentResult(
            ok=True,
            output={
                "primary_intent_type": intent,
                "slots": {"desk": "inferred", "as_of": "current"},
            },
        )
    )
    memory = AsyncMock()
    out = await recognize_intent_and_retrieve_memory(
        state=state,
        intent_agent=agent,
        runtime_task_store=AsyncMock(),
        memory_store=memory,
    )
    agent.recognize.assert_awaited_once()
    memory.retrieve_for_planning.assert_not_awaited()
    assert out["status"] == "blocked"
    assert not out["receipts"] and not out["approval_trace"]
    decision = out["final_output"]
    assert decision["requested_goal"] == goal
    assert decision["decision"] == "needs_clarification"
    assert decision["task_graph_completed"] is False
    saved = AlertJournal(path).inspect(decision["continuation_id"], owner="owner")
    assert (
        saved["request"] == text
        and not saved["prior_commands"]
        and not saved["completed_steps"]
    )
    assert set(saved["missing_fields"]) == {"metric_name", "desk", "as_of"}
    with pytest.raises(PermissionError):
        AlertJournal(path).inspect(decision["continuation_id"], owner="other")


@pytest.mark.parametrize(
    "text,intent",
    [
        ("分析写入告警的异常原因", "analyze"),
        ("请解释应如何申请告警审批", "explain"),
        ("查询告警创建记录", "query_alerts"),
        ("请勿写入预警", "create_alert"),
        ("可以写入告警吗", "request_approval"),
        ("请恢复数据同步", "recover"),
    ],
)
def test_unrelated_or_read_only_request_is_not_an_alert_action(text, intent):
    assert unresolved_alert({"content": text}, {"primary_intent_type": intent}) is None


def test_complete_business_scope_passes_to_existing_preflight_without_reading_database():
    task = {
        "content": "请立即创建预警",
        "context": {"desk": "DV", "as_of": "current", "metric_name": "abs_delta"},
    }
    assert unresolved_alert(task, {"primary_intent_type": "create_alert"}) is None


@pytest.mark.asyncio
async def test_assigned_evidence_never_starts_unplanned_tool_request():
    agent = BaseProactiveAgent(
        name="risk_analyst", system_prompt="test", enable_background_monitor=False
    )
    agent._decide_action = AsyncMock(
        side_effect=AssertionError("unplanned supplemental action")
    )
    seen = []

    async def synthesize(task, history):
        seen.append(agent._analysis_inputs(history))
        return {"report": "read"}

    agent._generate_final_answer = synthesize
    inputs = {"seen": {"amount": "observed"}, "hidden": {"amount": "secret-sibling"}}
    ctx = {
        "task_graph_node": {"depends_on": ["seen"]},
        "worker_budget": {"timeout_s": 1},
        "upstream_outputs": inputs,
        "parent_step_ids": ["seen"],
    }
    result = await agent.run_with_react(task={}, context=ctx)
    assert result.ok and "observed" in seen[0] and "secret-sibling" not in seen[0]
    agent._decide_action.assert_not_awaited()
    bad = await agent.run_with_react(task={}, context={**ctx, "upstream_outputs": {}})
    assert not bad.ok and len(seen) == 1


@pytest.mark.asyncio
async def test_host_and_resumed_graph_are_never_preempted_by_initial_intake(
    tmp_path, monkeypatch
):
    path = tmp_path / "journal"
    monkeypatch.setenv("RISKAGENT_ALERT_JOURNAL", str(path))
    for host, resume in [(object(), {}), (None, {"step_id": "existing"})]:
        state = WorkflowRunState(
            task={"content": "请立即写入告警", "task_id": "a", "session_id": "s"},
            run_context={},
            memory_enabled=False,
            resume_request=resume,
        )
        agent = MagicMock()
        agent.recognize = AsyncMock(
            return_value=ProactiveAgentResult(
                ok=True, output={"primary_intent_type": "create_alert"}
            )
        )
        outcome = await recognize_intent_and_retrieve_memory(
            state=state,
            intent_agent=agent,
            memory_store=AsyncMock(),
            runtime_task_store=AsyncMock(),
            alert_host=host,
        )
        assert outcome is None and state.is_resume == bool(resume)
        assert not path.exists()


def test_offer_only_resolvable_inputs_and_keep_generic_reads():
    from riskagent_backend.orchestration.tool_inputs import available_reads

    names = (
        "monitor_desk_exposure",
        "query_positions_by_trader",
        "skill_view",
        "get_recent_alerts",
    )
    assert available_reads(names, {"content": "查风险"}) == ("get_recent_alerts",)
    assert (
        available_reads(
            names,
            dict(context=dict(desk="FixedIncome", trader_id="u")),
            [dict(skill_id="audit")],
        )
        == names
    )


@pytest.mark.asyncio
async def test_original_journal_consumes_intake_ticket_without_escalating_approval(
    tmp_path, monkeypatch
):
    from threading import RLock
    from riskagent_backend.orchestration.alert_context import (
        EventContext,
        EventSessions,
        Session,
        evidence_digest,
    )
    from tests.unit.test_alert_dialogue import book

    journal = tmp_path / "journal"
    monkeypatch.setenv("RISKAGENT_ALERT_JOURNAL", str(journal))
    instruction = "请发起告警审批"
    state = WorkflowRunState(
        task={"session_id": "owner", "task_id": "job", "content": instruction},
        task_id="job",
        run_context={},
        start_time=time.time(),
    )
    agent = MagicMock()
    # The classifier must not grant a write even if its chosen intent is broader.
    agent.recognize = AsyncMock(
        return_value=ProactiveAgentResult(
            ok=True, output={"primary_intent_type": "create_alert"}
        )
    )
    result = await recognize_intent_and_retrieve_memory(
        state=state,
        intent_agent=agent,
        runtime_task_store=AsyncMock(),
        memory_store=AsyncMock(),
    )
    token = result["final_output"]["continuation_id"]
    owner = state.task["session_id"]
    old = AlertJournal(journal)
    saved = old.inspect(token, owner=owner)
    assert (
        saved["task_id"] == "job"
        and saved["step_id"] == result["task_graph_execution"]["blocked_step_id"]
    )
    now = int(time.time())
    auth = Session("analyst", instruction, now + 600, frozenset({"FX"}), book("FX"), ())
    event = EventContext(
        "issuer",
        "evt",
        auth.subject,
        owner,
        saved["task_id"],
        saved["step_id"],
        now,
        now + 600,
        False,
        "FX",
        "abs_delta",
        "2025-02-01",
        evidence_digest(auth.book, "FX", "2025-02-01"),
    )

    def resume(events):
        return old.resume_from_events(
            token,
            owner=owner,
            ledger=tmp_path / "ledger",
            sessions=EventSessions("issuer", lambda *_: auth, lambda *_: events),
            dispatch_guard=RLock,
            review=lambda _: pytest.fail("request only"),
        )

    assert resume(())["decision"] == "needs_clarification"
    complete = resume((event,))
    assert (
        complete["decision"] == "approval_requested" and not complete["write_verified"]
    )
    assert resume((event,))["decision"] == "stale_or_replayed"
