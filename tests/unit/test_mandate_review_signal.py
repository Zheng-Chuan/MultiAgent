"""A current request's interpreted handoff is neither a grant nor a credential."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.orchestration import proactive_workflow
from riskagent_backend.orchestration.alert_host import Review
from riskagent_backend.orchestration.ticket_intent import ticket_mandate
from riskagent_backend.services import alert_goal as goals
from riskagent_backend.services.reviewed_alerts import Operator
from riskagent_backend.services.review_authority import Appointment
from tests.unit.test_authenticated_inbox import inbox

ACCEPTED = goals.Intake("write", "accepted", "approval", "agent", True, False)
ORDER = "麻烦把风险警报连同限额记录一并递给值班负责人。获得批准后由你执行登记。"


@pytest.mark.parametrize("invalid", [
    None, ACCEPTED.audit(), replace(ACCEPTED, goal="request"), replace(ACCEPTED, reason="uncertain"),
    replace(ACCEPTED, executor="other"), replace(ACCEPTED, resume=True), replace(ACCEPTED, submit=False),
])
def test_only_verified_write_can_use_submission_signal(invalid):
    with goals.instruction_scope(ORDER, "write", intake=invalid):
        assert not goals.approval_handoff(ORDER)
        assert goals.requested_goal(ORDER) == "write"


@pytest.mark.parametrize("text", [
    "请创建警报。",
    "如何获批后执行告警写入？",
    "请把警报交领导过目，批准后由我完成登记。",
    "请把警报交领导过目，批准后完成登记。先暂停。",
    "请把警报交领导过目，批准后执行登记。还要等到银行来函。",
])
def test_signal_does_not_override_scope_or_prohibitions(text):
    with goals.instruction_scope(text, "write", intake=ACCEPTED):
        assert not goals.approval_handoff(text)


def test_no_signal_leak_across_calls():
    with goals.instruction_scope(ORDER, "write", intake=ACCEPTED):
        assert goals.approval_handoff(ORDER)
        assert not goals.approval_handoff(ORDER + " ")
        with goals.instruction_scope(ORDER, "write"):
            assert not goals.approval_handoff(ORDER)
        assert goals.approval_handoff(ORDER)
    assert not goals.approval_handoff(ORDER)


@pytest.mark.asyncio
async def test_rejected_review_stays_rejected_even_with_an_explicit_handoff(tmp_path, monkeypatch):
    adapter, state, _, _ = inbox(tmp_path)
    appointment = Appointment("roster", "reviewer", state["ticket"].task_id, "EQ",
                              "desk_supervisor", 1, 0, state["auth"].expires, False)
    approver = Operator("reviewer", frozenset({"EQ"}), state["auth"].expires, b"a" * 32, appointment)
    state["auth"] = replace(state["auth"], instruction=ORDER, operators=(approver,), review_issuer="roster")
    parse = AsyncMock(return_value=dict(mode="operate", quote=ORDER, condition="approval",
                                      executor="agent", submit=True, resume=False))
    monkeypatch.setattr(goals, "_parse_instruction", parse)
    votes = []

    def reject(app):
        votes.append(app["request"])
        return Review(app["digest"], False, state["auth"].operators[0].credential, app["assignment_id"])

    async def workflow(*, task, alert_host):
        mandate = await ticket_mandate(task, alert_host)
        assert mandate.operation == "write" and mandate.next_action == "request_approval"
        assert mandate.deliverable == "verified_execution"
        output = alert_host.execute(task, state["ticket"].step_id, {})
        return dict(final_output=output, receipts=[], status="failed")

    monkeypatch.setattr(proactive_workflow, "run_proactive_workflow", workflow)
    result = await replace(adapter, review=reject).run(ORDER)
    assert votes == [ORDER] and result["final_output"]["decision"] == "rejected"
    assert not result["receipts"] and not result["final_output"].get("alert_id")
    assert not goals.approval_handoff(ORDER)
    parse.assert_awaited_once()
