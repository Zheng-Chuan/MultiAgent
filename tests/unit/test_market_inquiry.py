"""Service boundary tests with synthetic evidence and no model, network or writes."""

import asyncio
from dataclasses import replace
from threading import Event
from time import time
from unittest.mock import Mock

import pytest

from riskagent_backend.orchestration.backend_workflow import run_market_ticket
from riskagent_backend.orchestration.market_inquiry import (
    MarketAssignment,
    inquire_market,
)
from riskagent_backend.orchestration.scoped_events import WorkOrder

BLOCKED = {"status": "blocked", "read_only": True, "closed": False}


def finding(status, remaining=()):
    return dict(
        status=status, reason="test", remaining=list(remaining), amounts={}, effects={}
    )


@pytest.fixture
def request_args():
    scope = dict(
        case_id="MK-8",
        desk="Options A",
        trade_id="T-06",
        as_of="2026-11-09T00:30:00+08:00",
        currency="USD",
        kind="market",
        synthetic=True,
    )
    order = WorkOrder("owner", "analyst", "job", "investigate", "2026-11-09")
    grant = MarketAssignment(order, scope, int(time()) + 60, "R1")
    session = Mock()
    session.recheck.return_value = None

    def fetch(topic):
        return dict(
            topic=topic,
            scope=scope.copy(),
            values={"private": "not for planner"},
            ref=dict(
                source=f"market-MK-8-{topic}.txt",
                content_hash="a" * 64,
                document_version=1,
                publisher=topic + "-service",
            ),
        )

    session.fetch.side_effect = fetch

    def assess(current, cards):
        rest = (
            ["positions", "quote", "peer", "fx"]
            if current["kind"] == "market"
            else ["terms", "front", "risk"]
        )
        todo = [t for t in rest if t not in cards]
        return finding("need_evidence", todo) if todo else finding("explained")

    return dict(
        resolve=Mock(return_value=grant),
        open_session=Mock(return_value=session),
        choose=Mock(side_effect=lambda **kw: kw["choices"][-1]),
        assess=Mock(side_effect=assess),
        describe=Mock(return_value="已核对。"),
        question="本次差异来自汇率吗？",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,topics",
    [
        ("market", ["report", "fx", "peer", "quote", "positions"]),
        ("valuation", ["report", "risk", "front", "terms"]),
    ],
)
async def test_host_bound_ticket_reassesses_after_each_read(request_args, kind, topics):
    request_args["resolve"].return_value.scope["kind"] = kind
    result = await run_market_ticket(**request_args)
    assert (
        result["status"] == "investigated"
        and result["read_only"]
        and not result["closed"]
    )
    assert result["trace"] == list(result["citations"]) == topics
    assert result["answer"] == "已核对。" + "".join(f"[{t}]" for t in topics)
    assert "not for planner" not in str(result)
    assert request_args["assess"].call_count == len(topics)
    choices = request_args["choose"].call_args_list
    assert len(choices) == len(topics) - 2
    for i, call in enumerate(choices):
        assert call.kwargs == dict(
            question=request_args["question"], kind=kind, choices=topics[i + 1 :][::-1]
        )
    request_args["open_session"].return_value.recheck.assert_called_once_with()


@pytest.mark.parametrize("budget", [1, 2, 3, 4])
def test_budget_counts_report_and_never_invents_missing_facts(request_args, budget):
    result = inquire_market(**request_args, budget=budget)
    assert result["finding"]["status"] == "need_evidence"
    assert len(result["trace"]) == budget
    assert request_args["choose"].call_count == budget - 1


@pytest.mark.parametrize("budget", [0, False, 1.0, 6, None])
def test_invalid_budget_no_access(request_args, budget):
    assert inquire_market(**request_args, budget=budget) == BLOCKED
    request_args["resolve"].assert_not_called()


@pytest.mark.parametrize("decision", ["report", "terms", "write_alert", None, {}, True])
def test_choice_cannot_expand_evidence_or_trigger_a_write(request_args, decision):
    def inject(**kwargs):
        kwargs["choices"].append(decision)
        return decision

    request_args["choose"].side_effect = inject
    assert inquire_market(**request_args) == BLOCKED
    request_args["open_session"].return_value.fetch.assert_called_once_with("report")


@pytest.mark.parametrize(
    "amend",
    [
        {"remaining": ["quote", "quote"]},
        {"remaining": ["report"]},
        {"remaining": ["terms"]},
        {"status": "closed"},
        {"command": "trade"},
        {"amounts": {"unverified": "10.00"}},
        {"effects": {"unverified": "10.00"}},
    ],
)
def test_invalid_evidence_request_is_blocked_before_planner(request_args, amend):
    request_args["assess"].side_effect = [finding("need_evidence") | amend]
    assert inquire_market(**request_args) == BLOCKED
    request_args["choose"].assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_absent_or_bad_source_stops_without_retry(request_args, missing):
    session = request_args["open_session"].return_value
    original = session.fetch.side_effect
    session.fetch.side_effect = [
        original("report"),
        None if missing else original("quote"),
    ]
    state = "need_evidence" if missing else "data_issue"
    request_args["assess"].side_effect = [
        finding("need_evidence", ["quote"]),
        finding(state),
    ]
    result = inquire_market(**request_args)
    assert result["trace"] == ["report", "quote"]
    assert list(result["citations"]) == (["report"] if missing else result["trace"])
    assert result["finding"]["status"] == state
    request_args["choose"].assert_not_called()


@pytest.mark.parametrize(
    "mutation", ["expired", "step", "day", "unknown", "no_zone", "wrong_kind"]
)
def test_reject_invalid_grant_before_read(request_args, mutation):
    resolver = request_args["resolve"]
    grant = resolver.return_value
    if mutation == "expired":
        resolver.return_value = replace(grant, expires=1)
    elif mutation == "step":
        resolver.return_value = replace(
            grant, order=replace(grant.order, step_id="write")
        )
    elif mutation == "day":
        resolver.return_value = replace(
            grant, order=replace(grant.order, business_date="2026-11-08")
        )
    elif mutation == "unknown":
        grant.scope["extra"] = "escalate"
    elif mutation == "no_zone":
        grant.scope["as_of"] = "2026-11-09T00:30:00"
    else:
        grant.scope["kind"] = "post"
    assert inquire_market(**request_args) == BLOCKED
    request_args["open_session"].assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_revoke_while_selecting_stops_before_second_read(request_args):
    started, release = Event(), Event()

    def hold(**kw):
        started.set()
        assert release.wait(3)
        return kw["choices"][0]

    request_args["choose"].side_effect = hold
    task = asyncio.create_task(run_market_ticket(**request_args))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        request_args["resolve"].return_value = None
    finally:
        release.set()
    assert await task == BLOCKED
    request_args["open_session"].return_value.fetch.assert_called_once_with("report")


@pytest.mark.parametrize(
    "mutation", ["swap", "revoke", "revision", "correct", "scope_type"]
)
def test_changes_during_delivery_withhold_everything(request_args, mutation):
    resolver = request_args["resolve"]
    grant = resolver.return_value

    def recheck():
        if mutation == "swap":
            grant.scope["desk"] = "other"
        elif mutation == "revoke":
            resolver.return_value = None
        elif mutation == "revision":
            resolver.return_value = replace(grant, revision="R2")
        elif mutation == "scope_type":
            grant.scope["synthetic"] = 1
        else:
            raise PermissionError("private evidence changed")

    request_args["open_session"].return_value.recheck.side_effect = recheck
    assert inquire_market(**request_args) == BLOCKED
    request_args["describe"].assert_called_once()


def test_traded_scope_cannot_change_mid_read(request_args):
    session = request_args["open_session"].return_value
    report = session.fetch.side_effect("report")
    report["scope"]["trade_id"] = "T-7"
    session.fetch.side_effect = [report]
    assert inquire_market(**request_args) == BLOCKED
    request_args["assess"].assert_not_called()


@pytest.mark.parametrize("question", ["  ", "x" * 2049, {"desk": "other"}])
def test_reject_invalid_question_before_any_read(request_args, question):
    request_args["question"] = question
    assert inquire_market(**request_args) == BLOCKED
    request_args["resolve"].assert_not_called()


def test_recheck_must_succeed_without_returning_a_second_report(request_args):
    request_args["open_session"].return_value.recheck.return_value = False
    assert inquire_market(**request_args) == BLOCKED
