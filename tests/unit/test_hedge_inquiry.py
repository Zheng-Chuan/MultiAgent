"""Read-only delegation. RiskData owns actual exposure calculations."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from riskagent_backend.orchestration.hedge_inquiry import inquire_hedge
from . import test_hedge_review as base

grant, fact, assigned_split = base.grant, base.fact, base.assigned_split
STOP = dict(status="blocked", closed=False, read_only=True, receipts=[])
UNKNOWN = dict(status="unknown", effect=None, without=None, clears=None)


class Session:
    def __init__(self, *, source, **kwargs):
        self.source = source

    def verify(self, trace, cards):
        self.source()
        if trace != ["fills"] or cards:
            raise PermissionError("bad handoff")


@pytest.fixture
def request_args(assigned_split):
    grant, fact = assigned_split
    fact["current"].update(
        net_delta="530.00", exposure="530.00", breach_amount="30.00", breached=True
    )
    fact.update(current_status="breached")
    fact["split"].update(expected_net="530.00")
    results = {
        key: dict(UNKNOWN)
        for key in ("bust", "execution_gap", "inventory", "valuation")
    }
    reply = dict(
        trace=["fills"],
        cards={},
        choices=["fills"],
        hypotheses=deepcopy(results),
        answer="待核，缺少成交流水。",
        stop="budget",
    )
    return dict(
        resolve=Mock(return_value=grant),
        read=Mock(return_value=fact),
        open_session=Mock(side_effect=Session),
        investigate=Mock(return_value=reply),
        assess=Mock(return_value=results),
        question="请核对交易回报",
        budget=1,
    )


def test_read_only_delivery_contains_no_commands_or_embedded_grant(request_args):
    out = inquire_hedge(**request_args)
    assert out["status"] == "investigated"
    assert out["read_only"] and not out["closed"] and out["receipts"] == []
    assert out["report"] == request_args["investigate"].return_value
    assert set(request_args["investigate"].call_args.kwargs) == {
        "question",
        "fact",
        "fetch",
        "assess",
        "budget",
    }
    assert out["case_ref"] == request_args["read"].return_value["ref"]


def test_cleared_risk_never_starts_investigation(assigned_split):
    grant, fact = assigned_split
    disabled = Mock(side_effect=AssertionError)
    out = inquire_hedge(
        resolve=lambda: grant,
        read=lambda: fact,
        open_session=disabled,
        investigate=disabled,
        assess=disabled,
        question="",
    )
    assert out == dict(STOP, status="not_applicable")


@pytest.mark.parametrize("budget", [0, 4, True, 1.0, None])
def test_invalid_budget_never_reaches_source(request_args, budget):
    request_args["budget"] = budget
    assert inquire_hedge(**request_args) == STOP
    request_args["read"].assert_not_called()


@pytest.mark.parametrize(
    "patch",
    [
        {"command": "close"},
        {"hypotheses": {}},
        {"trace": []},
        {"trace": ["fills", "fills"]},
        {"choices": ["positions"]},
        {"choices": ["fills", "fills"]},
        {"choices": "fills"},
        {"answer": " "},
        {"stop": "complete"},
        {"stop": "missing"},
        {"cards": {"fills": {}}},
    ],
)
def test_inconsistent_or_extended_handoff_is_blocked(request_args, patch):
    request_args["investigate"].return_value.update(patch)
    assert inquire_hedge(**request_args) == STOP


@pytest.mark.parametrize(
    "change", ["withdraw", "revision", "hash", "expiry", "evidence"]
)
def test_change_during_inquiry_withholds_everything(request_args, change):
    resolver = request_args["resolve"]
    response = request_args["investigate"].return_value

    def changed(**kwargs):
        if change == "withdraw":
            resolver.return_value = None
        elif change == "revision":
            resolver.return_value = replace(resolver.return_value, revision="new")
        elif change == "hash":
            request_args["read"].return_value["ref"]["content_hash"] = "e" * 64
        elif change == "expiry":
            resolver.return_value = replace(resolver.return_value, expires=1)
        else:
            raise PermissionError("withdrawn auxiliary document")
        return response

    request_args["investigate"].side_effect = changed
    assert inquire_hedge(**request_args) == STOP
    request_args["investigate"].assert_called_once()


def test_check_authority_after_recomputing_findings(request_args):
    def revoke(*args):
        request_args["resolve"].return_value = None
        return request_args["assess"].return_value

    request_args["assess"].side_effect = revoke
    assert inquire_hedge(**request_args) == STOP
    request_args["assess"].assert_called_once()
