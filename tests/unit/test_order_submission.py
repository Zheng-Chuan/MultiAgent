"""Engineering contracts only. No live approver, evaluation cases or model calls."""
import asyncio
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.gateway.adapter import GatewayMessage
from riskagent_backend.gateway.router import GatewayRouter
from riskagent_backend.orchestration import proactive_workflow
from riskagent_backend.orchestration.order_submission import OrderSubmission
from riskagent_backend.services import rest_bff_service as bff
from riskagent_backend.services.runtime_task_store import RuntimeTaskStore
from tests.unit.test_scoped_events import fixture


def intake(tmp_path):
    directory, state, task = fixture(tmp_path, "请只提交告警审批申请")

    @contextmanager
    def fence():
        state["fenced"] = True
        try:
            yield
        finally:
            state["fenced"] = False

    source = SimpleNamespace(
        issuer=directory.issuer,
        resolve=lambda who, key: state["ticket"] if (who, key) == ("analyst", "ref") else None,
        order=directory.order, events=directory.events, fence=fence,
    )
    submission = OrderSubmission(source, "analyst", "ref", directory.ledger,
                                 directory.authenticate, directory.review, directory.dispatch_guard)
    return submission, state, task["payload"]["content"]


def test_alert_waits_for_directory_before_locking_publication(tmp_path):
    """A concurrent recovery owns the directory. It must still be able to proceed."""
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Event

    order, state, text = intake(tmp_path)
    ticket = state["ticket"]
    reached_directory = Event()

    @contextmanager
    def fence(name, timeout=5):
        with closing(sqlite3.connect(tmp_path / name, timeout=timeout)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield

    def directory():
        reached_directory.set()
        return fence("directory.db")

    order.source.fence = directory
    host = replace(order, business_guard=lambda: fence("publication.db")).bind_ticket(text)
    task = dict(session_id=ticket.owner, task_id=ticket.task_id, payload={"content": text})
    with ThreadPoolExecutor(1) as pool:
        with fence("directory.db"):
            application = pool.submit(host.execute, task, ticket.step_id, {})
            assert reached_directory.wait(5)
            # A reversed alert guard would already own publication and deadlock here.
            with fence("publication.db", timeout=0):
                assert not application.done()
        assert application.result(timeout=5)["decision"] == "approval_requested"


@pytest.mark.asyncio
async def test_gateway_uses_private_assignment_not_message_identity(tmp_path, monkeypatch):
    order, state, text = intake(tmp_path)
    observed = []

    async def invoke(*, task, alert_host):
        observed.append(task)
        result = alert_host.execute(task, state["ticket"].step_id, {})
        return dict(status="stopped", final_output=result)

    monkeypatch.setattr(proactive_workflow, "run_proactive_workflow", invoke)
    msg = GatewayMessage(message_id="untrusted", platform="test", user_id="client",
                         message_type="user_task", content=text, metadata={"desk": "FOO"})
    out = await GatewayRouter().execute_route(
        route_result=dict(entry_type="user_task", message=msg), user_task_executor=order)
    assert observed == [dict(task_id="job", session_id="session",
                             source="user", payload={"content": text})]
    final = out["final_output"]
    assert final["decision"] == "approval_requested" and final["executable"] is False
    assert final["alert"]["desk"] == "EQ"


@pytest.mark.asyncio
async def test_invalid_orders_never_fall_back_to_the_planner(tmp_path, monkeypatch):
    order, state, text = intake(tmp_path)
    plan = AsyncMock()
    monkeypatch.setattr(proactive_workflow, "run_proactive_workflow", plan)
    for changed in (replace(order, subject="guest"), replace(order, request_id="alien")):
        assert (await changed.run(text))["final_output"]["decision"] == "denied"
    assert (await order.run(text + "，并立即落库"))["final_output"]["decision"] == "denied"
    with pytest.raises(PermissionError):
        await order({"payload": {"content": text, "context": {"desk": "EQ"}}})
    event, = state["events"]
    for records in [(), (replace(event, revoked=True),), (event, event)]:
        state["events"] = records
        assert (await order.run(text))["final_output"]["decision"] == "needs_clarification"
    plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_rest_tracking_separate_from_private_identity(tmp_path, monkeypatch):
    order, state, text = intake(tmp_path)
    store = RuntimeTaskStore()
    monkeypatch.setattr(bff, "get_runtime_task_store", lambda: store)
    state["events"] = ()
    service = bff.RestBffService()
    created = await service.submit_task(description=text, order=order)
    assert created["task_id"] != "job"
    for _ in range(100):
        detail = await service.get_task_detail(task_id=created["task_id"])
        if detail["status"] == "failed":
            break
        await asyncio.sleep(.01)
    assert detail["graph"]["status"] == detail["status"] == "failed"
    assert detail["result"]["missing_fields"] == ["verified_event"]
    assert detail["result"]["decision"] == "needs_clarification"
    assert "已完成" not in detail["result"]["summary"]
    assert "continuation_id" not in detail["result"]
    assert "analyst" not in str(detail)


@pytest.mark.asyncio
async def test_rest_trust_boundary(tmp_path, monkeypatch):
    from starlette.requests import Request
    from riskagent_backend import server
    import json

    order, _, text = intake(tmp_path)
    spy = AsyncMock(return_value={"status": "pending"})
    monkeypatch.setattr(server, "is_authorized", lambda headers: True)
    monkeypatch.setattr(server, "get_rest_bff_service", lambda: SimpleNamespace(submit_task=spy))

    async def send(scope, **extra):
        async def read():
            return {"type": "http.request", "body": json.dumps(
                {"description": text, **extra}).encode(), "more_body": False}
        req = Request({"type": "http", "headers": [], **scope}, receive=read)
        return await server.create_task_endpoint(req)

    assert (await send({}, order={"subject": "analyst"})).status_code == 202
    spy.assert_awaited_once_with(description=text)
    spy.reset_mock()
    assert (await send({"riskagent.order": {}})).status_code == 401
    assert (await send({"riskagent.order": order}, desk="EQ")).status_code == 400
    spy.assert_not_awaited()
    assert (await send({"riskagent.order": order})).status_code == 202
    spy.assert_awaited_once_with(description=text, order=order)


def test_safe_projection_does_not_claim_a_write_or_expose_secrets():
    out = bff._build_result_payload(dict(decision="approval_requested", summary="已完成",
                                         continuation_id="secret", approval_request={"id": "secret"}))
    assert "未写入" in out["summary"] and "secret" not in str(out)
    assert "已完成" not in bff._build_result_payload({"decision": "unseen"})["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["请只提交告警审批申请", "请核实后创建预警"])
async def test_assigned_nonbreach_can_only_report_read_result(tmp_path, text):
    from contextlib import closing
    import sqlite3
    from riskagent_backend.orchestration.alert_context import evidence_digest
    from riskagent_backend.orchestration.backend_workflow import run_alert_ticket
    from tests.unit.test_alert_dialogue import book

    port, state, _ = intake(tmp_path)
    ticket = state["ticket"]
    args = dict(owner=ticket.owner, task_id=ticket.task_id, step_id=ticket.step_id)
    task = dict(session_id=ticket.owner, task_id=ticket.task_id, payload={"content": text})

    def publish(limit):
        source = book("FX", "EQ", limit=limit)
        state["auth"] = replace(state["auth"], instruction=text, book=source)
        digest = evidence_digest(source, "EQ", ticket.business_date)
        state["events"] = (replace(state["events"][0], evidence_digest=digest),)

    publish(12)
    assert port._directory(ticket).bind(task) is None
    assert port.bind_ticket(text + "，请换手") is None
    assert replace(port, request_id="other").bind_ticket(text) is None
    host = port.bind_ticket(text)
    assert host and host.planning_hint(task) is None and host.planned_step(task) is None
    reply = await run_alert_ticket(host=host, **args)
    final = reply["final_output"]
    assert reply["status"] == "stopped" and final["decision"] == "within_limit"
    assert final["desk"] == "EQ" and final["as_of"] == ticket.business_date
    assert final["metric_value"] == "12" and final["threshold_value"] == 12
    assert not reply["receipts"] and not reply["approval_records"]

    for instruction in ("请核实 FX 交易台后创建预警", "请恢复挂起并完成告警写入"):
        state["auth"] = replace(state["auth"], instruction=instruction)
        assert port.bind_ticket(instruction) is None

    # A new valid upstream snapshot can authorize only a new binding.
    publish(10)
    assert (await run_alert_ticket(host=host, **args))["status"] == "blocked"
    assert host.planning_hint(task) is None
    assert port.bind_ticket(text).planning_hint(task) in ("request", "write")
    with closing(sqlite3.connect(port.ledger)) as db:
        for table in ("applications", "requests", "review_votes", "review_actors"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
