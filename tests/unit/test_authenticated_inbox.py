"""Engineering contracts, independent of the model and the benchmark."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
import sqlite3

import pytest

from riskagent_backend.orchestration import order_submission, proactive_workflow
from riskagent_backend.orchestration.alert_host import waiting_orders
from riskagent_backend.services.alert_goal import bounded_interpretation, requested_goal, instruction_scope
from riskagent_backend.services.rest_bff_service import _build_result_payload
from tests.unit.test_order_submission import intake
from tests.unit.test_scoped_events import fixture


def inbox(tmp_path):
    adapter, state, text = intake(tmp_path)
    adapter = replace(adapter, inbox_owner="session", request_id="unbound-request")
    candidates = [state["ticket"]]
    keys = {}
    adapter.source.inbox = lambda subject, owner: tuple(candidates)
    adapter.source.resolve = lambda subject, request: keys.get((subject, request))

    def bind(subject, owner, request, *, selected, observed):
        assert observed == tuple(candidates)
        return keys.setdefault((subject, request), selected)

    adapter.source.bind_inbox = bind
    return adapter, state, candidates, text


@pytest.mark.asyncio
async def test_reconnect_after_private_request_id_rotation(tmp_path, monkeypatch):
    adapter, state, candidates, _ = inbox(tmp_path)
    adapter = replace(adapter, review=lambda _: None)
    initial = "请核实后创建预警"
    state["auth"] = replace(state["auth"], instruction=initial)
    ticket = state["ticket"]
    task = dict(task_id=ticket.task_id, session_id=ticket.owner, payload=dict(content=initial))
    old = adapter._discover(initial)
    host = adapter._directory(old).bind(task)
    result = host.execute(task, ticket.step_id, {})
    assert result["decision"] == "awaiting_approval"
    candidates.append(replace(ticket, task_id="other"))
    assert waiting_orders(adapter.ledger, candidates) == (ticket,)
    new = replace(adapter, request_id="next-login")
    resume = "请恢复挂起并完成告警写入"
    state["auth"] = replace(state["auth"], instruction=resume)
    monkeypatch.setattr(order_submission, "interpret_instruction", AsyncMock(return_value="resume"))

    async def workflow(*, task, alert_host):
        step = alert_host.pending_step(task)
        assert step == ticket.step_id and task["task_id"] == ticket.task_id
        return alert_host.execute(task, step, {})

    monkeypatch.setattr(proactive_workflow, "run_proactive_workflow", workflow)
    resumed = await new.run(resume)
    assert resumed["command_id"] == result["command_id"]
    assert resumed["digest"] == result["digest"]
    assert not waiting_orders(adapter.ledger, [replace(ticket, subject="another")])


def test_must_not_guess_or_switch_subject(tmp_path):
    adapter, state, candidates, text = inbox(tmp_path)
    candidates.append(replace(candidates[0], task_id="z"))
    assert adapter._discover(text) is None
    candidates.pop()
    assert replace(adapter, subject="stranger")._discover(text) is None
    assert adapter._discover(text + "附加条件") is None
    assert adapter._discover(text) == state["ticket"]


def test_filed_application_is_readable_after_restart_without_execution_rights(tmp_path):
    directory, state, task = fixture(tmp_path, "仅提交审批申请")
    host = directory.bind(task)
    step = state["ticket"].step_id
    a = host.execute(task, step, {})
    b = directory.bind(task).execute(task, step, {})
    assert a["application"]["id"] == b["application"]["id"]
    assert a["application"]["verified"] and b["application"]["duplicate"]
    assert "receipt" not in a and "digest" not in a and not a["executable"]
    assert _build_result_payload(a)["application_id"] == a["application"]["id"]
    with sqlite3.connect(host.path) as db:
        assert db.execute("SELECT count(*) FROM applications").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM requests").fetchone() == (0,)
    assert not waiting_orders(host.path, [state["ticket"]])
    text = "请立即创建警报"
    state["auth"] = replace(state["auth"], instruction=text)
    task["payload"]["content"] = text
    assert directory.bind(task).execute(task, step, {})["decision"] == "stale_or_replayed"


@pytest.mark.parametrize("text", [
    "只提交申请，请别创建告警", "撤销创建告警", "可以创建告警吗？",
    "请撤销创建告警", "请模拟创建告警", "如果条件成立再创建告警", "请恢复旧单并创建告警",
])
def test_semantic_proposal_cannot_override_limits(text):
    assert bounded_interpretation(text, dict(goal="write", quote="创建告警")) == "uncertain"


@pytest.mark.asyncio
async def test_interpretation_is_scoped_per_request_and_thread():
    async def interpreted(value):
        with instruction_scope("相同输入", value):
            await asyncio.sleep(0)
            assert requested_goal("无关") == "uncertain"
            return await asyncio.to_thread(requested_goal, "相同输入")

    assert await asyncio.gather(interpreted("write"), interpreted("request")) == ["write", "request"]
    assert requested_goal("相同输入") == "uncertain"


@pytest.mark.asyncio
async def test_eval_uses_same_intake_without_passing_labels(tmp_path, monkeypatch):
    from eval.cli import run_workflow_runner
    from riskagent_backend.orchestration import backend_workflow
    order, _, _, text = inbox(tmp_path)
    mock = AsyncMock(return_value={"status": "blocked"})
    monkeypatch.setattr(backend_workflow, "submit_user_task", mock)
    await run_workflow_runner({"payload": {"content": text, "context": {"scenario": "label"}},
                               "task_id": "benchmark-id"}, order=order)
    mock.assert_awaited_once_with(task={"payload": {"content": text}}, order=order)


@pytest.mark.asyncio
async def test_finalize_preserves_live_filing_without_fabricating_a_write(tmp_path):
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
    directory, _, task = fixture(tmp_path, "请只发起一笔风险审批申请")
    host = directory.bind(task)
    graph = dict(nodes=[
        dict(kind="tool_call", tool_name="write_alert", step_id="desk-hold", target_agent="manager"),
        dict(kind="finalize", step_id="report", instruction="生成短摘要"),
    ], edges=[dict(from_step_id="desk-hold", to_step_id="report")])
    result = await TaskGraphExecutor(delegate_handlers={}, alert_host=host).execute(
        task=task, task_graph=graph,
    )
    assert result["status"] == "completed"
    assert not result["receipts"]
    outcome = result["final_output"]
    assert outcome["decision"] == "approval_requested" and not outcome["executable"]
    public = _build_result_payload(outcome)
    with sqlite3.connect(host.path) as db:
        assert db.execute("SELECT application_id FROM applications").fetchone()[0] == public["application_id"]
    assert public["application_state"] == "submitted" and "binding" not in public
