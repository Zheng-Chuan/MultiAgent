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
ANSWER = (
    "【模拟数据】工单 hc-aa，报告 s3（2025-09-18T15:22:00+08:00），"
    "净 Delta 530.00，限额 500.00，超限量 30.00。[case]\n"
    "成交作废　待核，缺少成交流水。\n"
    "成交与委托偏差　待核，缺少成交流水、委托目标。\n"
    "其他持仓数量变化　待核，缺少持仓分解。\n"
    "其他持仓重估　待核，缺少持仓分解。\n"
    "按数量变化后再重估的顺序拆分。支持表示与当前净敞口同向，反证表示反向或为零。"
    "移除单项时固定其余条件，结论仅供复核，不能据此认定责任。"
)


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
        answer=ANSWER,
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
        {"answer": "工单 C2 已恢复限额内并销警"},
        {"answer": ANSWER + "\n已通知复核人。"},
        {"answer": ANSWER.replace("hc-aa", "hc-ab")},
        {"answer": ANSWER.replace("30.00。", "31.00。")},
        {"answer": ANSWER.replace("待核", "支持")},
        {"answer": ANSWER.replace("模拟", "业务")},
        {"stop": "complete"},
        {"stop": "missing"},
        {"cards": {"fills": {}}},
    ],
)
def test_inconsistent_or_extended_handoff_is_blocked(request_args, patch):
    request_args["investigate"].return_value.update(patch)
    assert inquire_hedge(**request_args) == STOP


def test_hypothetical_clearance_is_not_actual_clearance(request_args):
    # The host rechecks the findings and visible text, not the arithmetic service.
    request_args.update(open_session=Mock(), budget=2)
    findings = request_args["assess"].return_value
    findings.update(
        bust=dict(status="refuted", effect="0.00", without="530.00", clears=False),
        execution_gap=dict(
            status="supported", effect="30.00", without="500.00", clears=True
        ),
    )
    lines = ANSWER.split("\n")
    lines[1:3] = [
        "作废前累计成交 -30.00，其中作废 0.00。[fills] 若按原委托 -60.00 全部成交且其他持仓不变，"
        "净 Delta 将为 500.00，在限额内。[case][mandate]",
        "成交作废　反证，贡献 0.00，移除此项后净 Delta 530.00，仍超限。[case][fills]",
        "成交与委托偏差　支持，贡献 30.00，移除此项后净 Delta 500.00，回到限额内。[case][fills][mandate]",
    ]
    reply = request_args["investigate"].return_value
    reply.update(
        trace=["fills", "mandate"],
        cards=dict(
            fills=dict(values=dict(gross="-30.00", voided="0.00")),
            mandate=dict(
                values=dict(
                    target="-60.00", planned_net="500.00", planned_excess="0.00"
                )
            ),
        ),
        hypotheses=deepcopy(findings),
        answer="\n".join(lines),
    )
    result = inquire_hedge(**request_args)
    assert result["status"] == "investigated" and result["closed"] is False
    reply["answer"] = reply["answer"].replace("移除此项后", "当前")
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
