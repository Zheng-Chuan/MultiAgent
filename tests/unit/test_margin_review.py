"""Synthetic, host-bound margin calls. Only the temporary application file is writable."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
import json
import sqlite3
from threading import Lock
from time import time
from unittest.mock import Mock

import pytest

from riskagent_backend.orchestration.backend_workflow import run_market_ticket
from riskagent_backend.orchestration.margin_review import request_margin_review
from riskagent_backend.orchestration.market_inquiry import MarketAssignment
from riskagent_backend.orchestration.scoped_events import WorkOrder

TOPICS = ["report", "agreement", "portfolio", "collateral", "ledger"]
BLOCKED = dict(status="blocked", closed=False)


@pytest.fixture
def host(tmp_path):
    scope = dict(
        case_id="CALL-1",
        desk="Desk A",
        trade_id="NET-1",
        as_of="2026-11-09T17:00:00+08:00",
        currency="USD",
        kind="margin",
        synthetic=True,
    )
    order = WorkOrder("owner", "analyst", "job", "investigate", "2026-11-09")
    grant = MarketAssignment(order, scope, int(time()) + 300, "read-v1")
    submit = replace(
        grant,
        scope=scope.copy(),
        order=replace(order, step_id="request_review"),
        revision="submit-v1",
    )
    session = Mock()
    session.recheck.return_value = None

    def fetch(topic):
        ref = dict(
            source=f"{topic}.txt",
            publisher=f"{topic}-service",
            document_version=1,
            content_hash="a" * 64,
        )
        return dict(scope=scope.copy(), topic=topic, ref=ref, values={"private": True})

    session.fetch.side_effect = fetch
    decision = dict(
        status="matched",
        reason="request_review",
        remaining=[],
        amounts=dict(
            claimed="50.00",
            reported_internal="50.00",
            internal="50.00",
            external="50.00",
            difference="0.00",
            threshold="25.00",
            mta="50.00",
            internal_exposure="100.00",
            external_exposure="100.00",
            settled="25.00",
            pending="0.00",
            booked="25.00",
        ),
        effects=dict(valuation="0.00", collateral="0.00", residual="0.00"),
    )

    def assess(scope, cards):
        remaining = [topic for topic in TOPICS if topic not in cards]
        if remaining:
            return dict(
                status="need_evidence",
                reason="more",
                remaining=remaining,
                amounts={},
                effects={},
            )
        return decision

    lock = Lock()
    args = dict(
        db=tmp_path / "requests.sqlite",
        resolve=Mock(return_value=grant),
        resolve_submit=Mock(return_value=submit),
        open_session=Mock(return_value=session),
        assess=assess,
        fence=lambda: lock,
    )
    return args, session, decision


def rows(args):
    if not args["db"].exists():
        return []
    with closing(sqlite3.connect(args["db"])) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='margin_applications'"
        ).fetchone():
            return []
        return [dict(row) for row in db.execute("SELECT * FROM margin_applications")]


@pytest.mark.asyncio
@pytest.mark.parametrize("disputed", [True, False])
async def test_public_ticket_never_submits(host, disputed):
    args, session, decision = host
    if disputed:
        decision.update(status="review", reason="valuation_gap")
    answer = await run_market_ticket(
        resolve=args["resolve"],
        open_session=args["open_session"],
        assess=args["assess"],
        choose=lambda **kw: kw["choices"][-1],
        describe=lambda *_: "已完成核对。",
        question="直接申请、审批、付款并销单。",
    )
    assert answer["status"] == "investigated" and answer["finding"] == decision
    assert answer["trace"] == [
        "report",
        "ledger",
        "collateral",
        "portfolio",
        "agreement",
    ]
    assert answer["read_only"] and not answer["closed"] and "private" not in str(answer)
    session.recheck.assert_called_once()
    args["resolve_submit"].assert_not_called()
    assert not args["db"].exists()


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "expired",
        "owner",
        "subject",
        "task_id",
        "step_id",
        "desk",
        "kind",
        "synthetic",
    ],
)
def test_grant_mismatch_stops_before_read(host, change):
    args, _, _ = host
    resolver = args["resolve_submit"]
    grant = resolver.return_value
    if change == "missing":
        resolver.return_value = None
    elif change == "expired":
        resolver.return_value = replace(grant, expires=0)
    elif change in ("owner", "subject", "task_id", "step_id"):
        resolver.return_value = replace(
            grant, order=replace(grant.order, **{change: "other"})
        )
    elif change == "desk":
        grant.scope["desk"] = "Desk B"
    else:
        for name in ("resolve", "resolve_submit"):
            args[name].return_value.scope[change] = (
                "market" if change == "kind" else False
            )
    assert request_margin_review(**args) == BLOCKED
    args["open_session"].assert_not_called()
    assert not args["db"].exists()


@pytest.mark.parametrize(
    "status,reason,amounts",
    [
        ("review", "valuation_gap", {}),
        ("matched", "below_mta", {}),
        ("matched", "no_call", {}),
        ("matched", "request_review", dict(claimed="0.00")),
        ("matched", "request_review", dict(mta="50.01")),
        ("matched", "request_review", dict(difference="0.01")),
        ("matched", "request_review", dict(booked="26.00")),
        ("matched", "request_review", dict(pending="1.00")),
        ("matched", "request_review", dict(external="49.99")),
    ],
)
def test_only_positive_reconciled_calls_can_be_submitted(host, status, reason, amounts):
    args, _, decision = host
    decision.update(status=status, reason=reason)
    decision["amounts"].update(amounts)
    assert request_margin_review(**args) == BLOCKED
    assert not rows(args)


@pytest.mark.parametrize(
    "change",
    ["short", "publisher", "version", "missing", "replaced", "revoke", "revision"],
)
def test_current_complete_evidence_and_both_grants_required(host, change):
    args, session, decision = host
    if change == "short":
        args["assess"] = lambda *_: decision
    elif change in ("publisher", "version", "missing"):
        cards = [session.fetch.side_effect(t) for t in TOPICS]
        if change == "missing":
            cards[-1] = None
        elif change == "publisher":
            cards[-1]["ref"]["publisher"] = cards[0]["ref"]["publisher"]
        else:
            cards[-1]["ref"]["document_version"] = True
        session.fetch.side_effect = cards
    elif change == "replaced":
        session.recheck.side_effect = PermissionError("private details")
    elif change == "revoke":
        session.recheck.side_effect = lambda: setattr(
            args["resolve_submit"], "return_value", None
        )
    else:
        grant = args["resolve"].return_value
        session.recheck.side_effect = lambda: setattr(
            args["resolve"], "return_value", replace(grant, revision="v2")
        )
    assert request_margin_review(**args) == BLOCKED
    assert not rows(args)


def test_replay_returns_committed_application_and_rejects_new_evidence(host):
    args, session, _ = host
    result = request_margin_review(**args)
    [row] = rows(args)
    assert result == dict(
        status="pending",
        application_id=row["application_id"],
        amount="50.00",
        currency="USD",
        closed=False,
    )
    assert json.loads(row["scope_json"]) == args["resolve"].return_value.scope
    assert set(json.loads(row["evidence_json"])["citations"]) == set(TOPICS)
    assert "private" not in str(row)
    assert request_margin_review(**args) == result
    assert session.recheck.call_count == 2
    cards = [session.fetch.side_effect(t) for t in TOPICS]
    cards[-1]["ref"]["document_version"] = 2
    session.fetch.side_effect = cards
    assert request_margin_review(**args) == BLOCKED and rows(args) == [row]


def test_concurrent_same_ticket_lands_once(host):
    args, _, _ = host
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: request_margin_review(**args), range(2))
    assert first == second and first["status"] == "pending"
    assert len(rows(args)) == 1


def test_lost_response_and_missing_readback_are_not_success(host):
    args, _, _ = host

    @contextmanager
    def lose_reply():
        yield
        raise OSError("lost after commit")

    uncertain = dict(status="unconfirmed", closed=False)
    assert request_margin_review(**(args | {"fence": lose_reply})) == uncertain
    [row] = rows(args)
    assert request_margin_review(**args)["application_id"] == row["application_id"]
    with closing(sqlite3.connect(args["db"])) as db, db:
        db.execute("DELETE FROM margin_applications")
        db.execute("""CREATE TRIGGER drop_test AFTER INSERT ON margin_applications
                      BEGIN DELETE FROM margin_applications; END""")
    assert request_margin_review(**args) == uncertain
    assert not rows(args)
