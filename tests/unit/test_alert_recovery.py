"""Restart the authenticated ticket path with a real ledger and in-memory alert store."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import sqlite3

import pytest

from riskagent_backend.orchestration.alert_host import AlertHost, Review, waiting_orders
from riskagent_backend.orchestration.backend_workflow import run_alert_ticket
from riskagent_backend.services import alert_dialogue as ad
from riskagent_backend.services.reviewed_alerts import Operator
from tests.unit.test_scoped_events import fixture

RESUME = "请恢复执行并完成预警写入"


@pytest.fixture
def ticket_path(tmp_path, monkeypatch):
    directory, state, task = fixture(tmp_path)
    auth = state["auth"]
    signer = Operator("operator", auth.desks, auth.expires, b"x" * 32)
    state.update(auth=replace(auth, operators=(signer,)), packets=[], saved=[])

    def review(packet):
        state["packets"].append(packet)
        if state.get("timeout"):
            raise TimeoutError
        return Review(packet["digest"], True, state["auth"].operators[0].credential)

    saved = state["saved"]
    monkeypatch.setattr(ad.alerts_repository, "save_alert", lambda row: saved.append(deepcopy(row)))
    monkeypatch.setattr(ad.alerts_repository, "get_alert_by_id",
                        lambda key: next((r for r in saved if r["alert_id"] == key), None))
    directory = replace(directory, review=review)
    order = state["ticket"]
    state["args"] = dict(owner=order.owner, task_id=order.task_id, step_id=order.step_id)

    def bind(resume=False):
        if resume:
            task["payload"]["content"] = RESUME
            state["auth"] = replace(state["auth"], instruction=RESUME)
        return directory.bind(task)

    return state, bind


def interrupt_after_vote(monkeypatch):
    seal = AlertHost._seal

    def crash(host, attempt, state):
        if state == "dispatching":
            raise RuntimeError("worker lost before dispatch")
        seal(host, attempt, state)

    monkeypatch.setattr(AlertHost, "_seal", crash)


@pytest.mark.asyncio
@pytest.mark.parametrize("voted", [False, True])
async def test_resume_reauthenticates_original_command_and_writes_once(ticket_path, monkeypatch, voted):
    state, bind = ticket_path
    host = bind()
    args = state["args"]
    with monkeypatch.context() as m:
        if voted:
            interrupt_after_vote(m)
        state["timeout"] = not voted
        original = await run_alert_ticket(host=host, **args)
    assert original["status"] != "completed"
    before = host.reconcile(**args)
    assert before["state"] == ("approval_recorded" if voted else "waiting")
    assert before["next_action"] == ("reconfirm_approval" if voted else "resume_review")
    assert waiting_orders(host.path, [state["ticket"]]) == (state["ticket"],)
    assert not state["saved"]
    with closing(sqlite3.connect(host.path)) as db:
        assert db.execute("SELECT count(*) FROM review_votes").fetchone() == (int(voted),)
    if voted:
        state["timeout"] = True
        retry = await run_alert_ticket(host=bind(True), **args)
        assert retry["final_output"]["decision"] == "approval_recorded"
        assert not state["saved"]
    state["timeout"] = False
    reopened = bind(True)
    reply = await run_alert_ticket(host=reopened, **args)
    assert reply["final_output"]["decision"] == "completed"
    assert reply["final_output"]["verified"] and len(state["saved"]) == 1
    assert reopened.reconcile(**args)["verified"]
    assert bind(True) is None
    assert not waiting_orders(host.path, [state["ticket"]])
    assert {p["command_id"] for p in state["packets"]} == {before["command_id"]}
    assert len({p["digest"] for p in state["packets"]}) == 1
    assert state["packets"][-1].get("reconfirm", False) is voted
    with closing(sqlite3.connect(host.path)) as db:
        assert db.execute("SELECT count(*) FROM review_votes").fetchone() == (1,)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["reviewer", "authority", "source", "principal", "expired"])
async def test_vote_cannot_authorize_another_identity_or_snapshot(ticket_path, monkeypatch, change):
    state, bind = ticket_path
    host = bind()
    with monkeypatch.context() as m:
        interrupt_after_vote(m)
        await run_alert_ticket(host=host, **state["args"])
    auth = state["auth"]
    if change == "reviewer":
        successor = replace(auth.operators[0], subject="other", credential=b"y" * 32)
        state["auth"] = replace(auth, operators=(successor,))
        retry = await run_alert_ticket(host=bind(True), **state["args"])
        assert retry["final_output"]["decision"] == "rejected"
    else:
        if change == "authority":
            state["auth"] = replace(auth, revision="changed")
        elif change == "source":
            auth.book.snapshots[1]["positions"][0]["delta"] = 20
        elif change == "principal":
            state["auth"] = replace(auth, subject="other")
        else:
            with closing(sqlite3.connect(host.path)) as db, db:
                db.execute("UPDATE requests SET expires=0")
        assert bind(True) is None
        assert len(state["packets"]) == 1
    assert not state["saved"]


@pytest.mark.asyncio
async def test_late_worker_fenced_after_lease_reclaim(ticket_path, monkeypatch):
    state, bind = ticket_path
    host = bind()
    args = state["args"]
    with monkeypatch.context() as m:
        interrupt_after_vote(m)
        await run_alert_ticket(host=host, **args)
    with closing(sqlite3.connect(host.path)) as db, db:
        stale = db.execute("SELECT task,token FROM review_attempts").fetchone()
        db.execute("UPDATE review_attempts SET lease_until=lease_until+9999999999")
    assert bind(True) is None
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("UPDATE review_attempts SET lease_until=0")
    fresh = bind(True)
    review = fresh.review

    def check_fence(packet):
        with pytest.raises(RuntimeError, match="superseded"):
            host._seal(stale, "dispatching")
        return review(packet)

    fresh.review = check_fence
    await run_alert_ticket(host=fresh, **args)
    assert len(state["saved"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [False, True])
async def test_lost_ack_never_creates_receipt_or_resends(ticket_path, monkeypatch, commit):
    state, bind = ticket_path
    host = bind()
    dispatch = ad.tool_executor.execute_agent_command
    calls = []

    def lose(*a, **kw):
        calls.append(True)
        if commit:
            dispatch(*a, **kw)
        raise TimeoutError

    monkeypatch.setattr(ad.tool_executor, "execute_agent_command", lose)
    result = await run_alert_ticket(host=host, **state["args"])
    assert result["status"] == "blocked" and not result.get("receipts")
    for _ in range(2):
        check = host.reconcile(**state["args"])
        assert check["verified"] is commit
        assert check["decision"] == ("observed" if commit else "not_observed")
    assert bind(True) is None
    assert len(calls) == 1 and len(state["saved"]) == int(commit)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_pre_vote_crash_and_legacy_claim_policy(ticket_path, legacy):
    state, bind = ticket_path
    host = bind()

    def crash(packet):
        raise RuntimeError("review worker lost")

    host.review = crash
    await run_alert_ticket(host=host, **state["args"])
    if legacy:
        with closing(sqlite3.connect(host.path)) as db, db:
            db.execute("DELETE FROM review_attempts")
    check = host.reconcile(**state["args"])
    assert check["state"] == "claimed"
    assert check["next_action"] == ("manual_review" if legacy else "resume_review")
    assert not state["saved"]
    fresh = bind(True)
    if legacy:
        assert fresh is None
    else:
        await run_alert_ticket(host=fresh, **state["args"])
        assert len(state["saved"]) == 1
        assert state["packets"][0]["command_id"] == check["command_id"]


@pytest.mark.asyncio
async def test_unsure_dispatch_cannot_be_reclaimed_even_with_expired_lease(ticket_path, monkeypatch):
    state, bind = ticket_path
    host = bind()

    def interrupted(*a, **kw):
        raise RuntimeError("delivery unknown")

    monkeypatch.setattr(ad.tool_executor, "execute_agent_command", interrupted)
    await run_alert_ticket(host=host, **state["args"])
    check = host.reconcile(**state["args"])
    assert check["state"] == "dispatching"
    assert not check["verified"] and check["decision"] == "not_observed"
    assert bind(True) is None
    assert not waiting_orders(host.path, [state["ticket"]])
