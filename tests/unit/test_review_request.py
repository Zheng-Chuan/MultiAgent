"""A proposal can choose a permitted read. Only the host has an inbox."""

from contextlib import nullcontext
from dataclasses import replace
import hashlib
from unittest.mock import Mock, call

import pytest

from riskagent_backend.orchestration.review_request import ReviewAccess, ReviewDesk
from . import test_hedge_review as hedge
from . import test_knowledge_delivery as delivery

grant, fact, assigned_split = hedge.grant, hedge.fact, hedge.assigned_split
pin, proof, args = delivery.pin, delivery.proof, delivery.args
investigation, assigned = delivery.investigation, delivery.assigned

QUESTION = " 请交给复核人。\n"
NOTICE = dict(receipt="a" * 64, reviewer="colleague")
BLOCKED = dict(status="blocked", read_only=True)


@pytest.fixture
def desk(assigned_split, assigned, investigation, pin):
    order, report = assigned_split
    report["current"].update(
        net_delta="530.00", exposure="530.00", breach_amount="30.00", breached=True
    )
    report["current_status"] = "breached"
    report["split"]["expected_net"] = "530.00"
    access = ReviewAccess(
        replace(order, order=investigation.order),
        pin["source"],
        frozenset({"explanation", "evidence", "notify"}),
    )
    return ReviewDesk(
        request_id="host-request",
        resolve=Mock(return_value=access),
        source=Mock(return_value=report),
        matches=Mock(return_value=True),
        ready=assigned["ready"],
        pipeline=assigned["pipeline"],
        readers=assigned["readers"],
    )


@pytest.mark.parametrize(
    "intent,paths", [("explanation", ["wiki", "graph"]), ("evidence", ["vector"])]
)
def test_adviser_only_selects_bound_reads(desk, intent, paths, pin, proof):
    trace, propose = Mock(), Mock(return_value=intent)
    for name, reader in desk.readers.items():
        trace.attach_mock(reader, name)
    result = desk.ask("问题", propose=propose)
    propose.assert_called_once_with("问题")
    assert result["status"] == "delivered" and result["read_only"] is True
    assert result["sources"] == paths
    assert result["evidence"] == {name: proof[name] for name in paths}
    assert trace.mock_calls == [getattr(call, name)(pin) for name in paths]


@pytest.mark.parametrize(
    "proposal,status",
    [
        ("notify", "confirmation_required"),
        ("consult", "guidance"),
        ("close", "refused"),
        ("clarify", "clarify"),
        ("unsupported", "clarify"),
        ({"intent": "notify", "tool_calls": [{"name": "submit"}]}, "clarify"),
    ],
)
def test_no_proposal_obtains_a_receipt_or_raw_data(desk, proposal, status):
    result = desk.ask(QUESTION, propose=Mock(return_value=proposal))
    assert result.keys() == {"status", "read_only", "answer"}
    assert result["status"] == status and result["read_only"] is True
    for reader in desk.readers.values():
        reader.assert_not_called()


@pytest.mark.parametrize(
    "veto", ["step", "case", "order", "report", "unmatched", "scope"]
)
def test_veto_before_proposal(desk, assigned_split, veto):
    order, report = assigned_split
    if veto == "step":
        desk.resolve.return_value = replace(desk.resolve.return_value, grant=order)
    elif veto == "case":
        report["case_id"] = "another"
    elif veto in {"order", "report"}:
        report["split"][veto + "_id"] = "another"
    elif veto == "unmatched":
        report["split"]["state"] = "stale_report"
    else:
        desk.matches.return_value = False
    propose = Mock(return_value="notify")
    assert desk.ask(QUESTION, propose=propose) == BLOCKED
    propose.assert_not_called()
    desk.ready.assert_not_called()


@pytest.mark.parametrize("change", ["revoked", "republished"])
def test_change_during_proposal_invalidates_the_turn(desk, fact, change):
    def propose(_):
        if change == "revoked":
            desk.resolve.return_value = None
        else:
            fact["ref"]["document_version"] += 1
        return "evidence"

    assert desk.ask(QUESTION, propose=propose) == BLOCKED
    desk.ready.assert_not_called()


@pytest.mark.parametrize("reason", ["no_permission", "wrong_snapshot"])
def test_no_read_or_submission_outside_authorized_evidence(desk, pin, reason):
    if reason == "no_permission":
        desk.resolve.return_value = replace(
            desk.resolve.return_value, allowed=frozenset()
        )
    else:
        pin["row"]["snapshot_id"] = "different"
    for intent in ("notify", "evidence"):
        assert desk.ask(QUESTION, propose=Mock(return_value=intent)) == BLOCKED
    inbox = Mock()
    assert desk.submit_confirmed(
        QUESTION, inbox=inbox, publication_fence=nullcontext
    ) == {"status": "blocked"}
    assert desk.recover(QUESTION, inbox=inbox) == {"status": "blocked"}
    assert not inbox.mock_calls


def test_missing_publication_fence_or_confirmation_stops_submission(desk):
    inbox = Mock()
    inbox.submit.side_effect = PermissionError("no independent confirmation")
    for fence in (None, nullcontext):
        result = desk.submit_confirmed(QUESTION, inbox=inbox, publication_fence=fence)
        assert result == {"status": "blocked"}
    inbox.submit.assert_called_once()
    inbox.lookup.assert_not_called()


def test_recovery_rechecks_access_after_inbox_read(desk):
    def revoke(**key):
        desk.resolve.return_value = None
        return NOTICE

    inbox = Mock()
    inbox.lookup.side_effect = revoke
    assert desk.recover(QUESTION, inbox=inbox) == {"status": "blocked"}
    inbox.submit.assert_not_called()


def test_host_submission_and_readback_bind_the_exact_question(desk, pin, grant):
    key = dict(
        subject=grant.order.subject,
        request_id=desk.request_id,
        question_hash=hashlib.sha256(QUESTION.encode("utf-8")).hexdigest(),
        case_id=grant.case_id,
        document=pin["source"],
        version=pin["document_version"],
    )

    def submit(*, verify, publication_fence, **actual):
        assert actual == key and publication_fence is nullcontext and verify() is True
        return NOTICE

    inbox = Mock()
    inbox.submit.side_effect = submit
    inbox.lookup.return_value = NOTICE
    result = desk.submit_confirmed(QUESTION, inbox=inbox, publication_fence=nullcontext)
    assert result == dict(status="queued", **NOTICE)
    inbox.submit.assert_called_once()
    inbox.lookup.assert_called_once_with(**key, strict=True)


@pytest.mark.parametrize(
    "submitted,stored",
    [
        (False, NOTICE),
        (NOTICE, None),
        (NOTICE, dict(NOTICE, reviewer="another")),
        (dict(NOTICE, receipt="invalid"), dict(NOTICE, receipt="invalid")),
        (dict(NOTICE, closed=True), dict(NOTICE, closed=True)),
    ],
)
def test_acknowledgement_requires_matching_valid_readback(desk, submitted, stored):
    inbox = Mock()
    inbox.submit.return_value = submitted
    inbox.lookup.return_value = stored
    result = desk.submit_confirmed(QUESTION, inbox=inbox, publication_fence=nullcontext)
    assert result == {"status": "unconfirmed"}


def test_new_session_recovers_after_lost_ack_without_resubmitting(desk):
    inbox = Mock()
    inbox.submit.side_effect = TimeoutError()
    result = desk.submit_confirmed(QUESTION, inbox=inbox, publication_fence=nullcontext)
    assert result == {"status": "unconfirmed"}
    inbox.lookup.return_value = NOTICE
    assert replace(desk).recover(QUESTION, inbox=inbox) == dict(
        status="queued", **NOTICE
    )
    inbox.submit.assert_called_once()
    inbox.lookup.assert_called_once()


def test_access_revoked_during_final_publication_check_hides_receipt(desk, pin):
    def revoke(*args, **kwargs):
        desk.resolve.return_value = None
        return pin

    inbox = Mock()

    def lookup(**kwargs):
        desk.ready.side_effect = revoke
        return NOTICE

    inbox.lookup.side_effect = lookup
    assert desk.recover(QUESTION, inbox=inbox) == {"status": "blocked"}
    inbox.submit.assert_not_called()


def test_confirmation_binds_actual_request_and_directory_reviewer(desk):
    from types import SimpleNamespace

    grant = desk.resolve.return_value.grant
    duty = SimpleNamespace(reviewer="on-call", revision=7, expires=grant.expires + 60)
    inbox = Mock()
    inbox.responsible.return_value = grant.order, duty
    details = desk.confirmation_details(QUESTION, inbox=inbox)
    inbox.responsible.assert_called_once_with(
        subject=grant.order.subject, request_id=desk.request_id
    )
    assert details["question_hash"] == hashlib.sha256(QUESTION.encode()).hexdigest()
    assert details["reviewer"] == "on-call" and details["duty_revision"] == 7
    assert details["expires"] == grant.expires
    inbox.authorize.assert_not_called()
    inbox.submit.assert_not_called()
    inbox.responsible.return_value = replace(grant.order, task_id="wrong"), duty
    with pytest.raises(PermissionError):
        desk.confirmation_details(QUESTION, inbox=inbox)


def test_receipt_denied_is_never_a_signal_to_submit(desk):
    inbox = Mock()
    inbox.lookup.side_effect = PermissionError("reviewer no longer assigned")
    assert desk.recover(QUESTION, inbox=inbox) == {"status": "blocked"}
    inbox.submit.assert_not_called()
