"""Deterministic service-level triage. No model, broker, or approval connection."""

from copy import deepcopy
from dataclasses import replace
import time
from unittest.mock import Mock

import pytest

from riskagent_backend.orchestration.hedge_review import (
    HedgeAssignment,
    WorkOrder,
    review_hedge,
)

BLOCKED = {"status": "blocked", "closed": False, "receipts": []}


def stamp(hm):
    return f"2025-09-18T{hm}:00+08:00"


@pytest.fixture
def grant():
    return HedgeAssignment(
        order=WorkOrder("owner", "ann", "report", "check", "2025-09-18"),
        case_id="hc-aa",
        desk="Options",
        book="Retail-A",
        security_id="XBX",
        currency="CNY",
        cutoff=stamp("15:00"),
        as_of=stamp("15:30"),
        publisher="control",
        original_id="s1",
        revision="scope-2",
        expires=int(time.time()) + 600,
    )


@pytest.fixture
def fact(grant):
    snapshot = dict(
        snapshot_id="s1",
        at=grant.cutoff,
        published_at=stamp("15:03"),
        net_delta="560.00",
        exposure="560.00",
        breach_amount="60.00",
        breached=True,
    )
    revised = dict(
        snapshot,
        snapshot_id="s2",
        published_at=stamp("15:20"),
        net_delta="490.00",
        exposure="490.00",
        breach_amount="0.00",
        breached=False,
    )
    return dict(
        schema="risk.hedge.v1",
        case_id="hc-aa",
        desk="Options",
        book="Retail-A",
        security_id="XBX",
        currency="CNY",
        unit="raw_position_delta",
        synthetic=True,
        cutoff=grant.cutoff,
        as_of=grant.as_of,
        limit="500.00",
        rule_id="daily",
        cause="late_booking",
        close_status="restated",
        current_status="within_limit",
        trade=dict(
            trade_id="t1",
            position_id="p1",
            executed_at=stamp("14:28"),
            confirmed_at=stamp("15:08"),
            booked_at=stamp("15:06"),
            recorded_at=stamp("15:11"),
        ),
        original=snapshot,
        close=revised,
        current=dict(
            revised, snapshot_id="s3", at=stamp("15:22"), published_at=stamp("15:25")
        ),
        bridge=dict(
            included=True,
            hedge_change="-70.00",
            other_change="0.00",
            net_change="-70.00",
        ),
        ref=dict(
            source="hedge-hc-aa.txt",
            publisher="control",
            document_version=2,
            content_hash="d" * 64,
        ),
    )


def review(grant, fact):
    return review_hedge(resolve=lambda: grant, read=lambda: fact)


def test_identical_live_risk_does_not_erase_different_histories(grant, fact):
    amended = review(grant, fact)
    assert amended["close_action"] == "record_correction"
    assert amended["follow_up"] == "review_booking_delay"
    assert amended["fact"]["original"]["breached"]
    assert amended["fact"]["close"]["breached"] is False
    assert amended == review(grant, fact)
    later = deepcopy(fact)
    later["trade"]["executed_at"] = stamp("15:04")
    later.update(cause="post_cutoff", close_status="original", close=later["original"])
    later["ref"]["content_hash"] = "e" * 64
    subsequent = review(grant, later)
    assert subsequent["close_action"] == "retain"
    assert subsequent["follow_up"] == "check_remediation"
    assert subsequent["fact"]["close"]["breached"]
    for response in (amended, subsequent):
        assert response["status"] == "reviewed" and response["closed"] is False
        assert not response["receipts"]
        assert response["current_action"] == "record_within_limit"
    assert amended["tracking_id"] == subsequent["tracking_id"]
    assert amended["version_id"] != subsequent["version_id"]


def test_snapshot_before_fill_is_an_observation_not_proof_of_remediation(grant, fact):
    fact["trade"]["executed_at"] = stamp("15:04")
    fact.update(cause="post_cutoff", close_status="original", close=fact["original"])
    fact["current"].update(at=stamp("15:02"), published_at=stamp("15:05"))
    fact["bridge"].update(included=False, hedge_change="0.00", other_change="-70.00")
    out = review(grant, fact)
    assert out["current_action"] == "record_within_limit"
    assert out["fact"]["bridge"]["included"] is False
    assert out["follow_up"] == "check_remediation"
    assert not out["closed"] and not out["receipts"]


@pytest.mark.parametrize(
    ("cause", "action"),
    [
        ("unverified", "request_confirmation"),
        ("missing_booking", "request_booking"),
        ("late_booking", "review_booking_delay"),
        ("late_arrival", "review_arrival_delay"),
        ("snapshot_omission", "reconcile_snapshot"),
    ],
)
def test_missing_formal_correction_keeps_original(grant, fact, cause, action):
    if cause == "unverified":
        fact["trade"] = None
    elif cause == "missing_booking":
        fact["trade"].update(booked_at=None, recorded_at=None)
    elif cause in {"snapshot_omission", "late_arrival"}:
        fact["trade"]["booked_at"] = stamp("14:50")
        if cause == "snapshot_omission":
            fact["trade"].update(
                confirmed_at=stamp("14:45"), recorded_at=stamp("15:02")
            )
    fact.update(
        cause=cause,
        close=fact["original"],
        close_status="pending",
        current=None,
        bridge=None,
        current_status="unknown",
    )
    result = review(grant, fact)
    assert result["follow_up"] == action and result["close_action"] == "investigate"
    assert result["current_action"] == "request_snapshot"
    assert result["fact"] == fact and not result["closed"]


def test_hedge_already_in_report_does_not_imply_resolved(grant, fact):
    fact["trade"].update(
        confirmed_at=stamp("14:45"),
        booked_at=stamp("14:50"),
        recorded_at=stamp("14:52"),
    )
    fact.update(
        cause="already_included",
        close=fact["original"],
        close_status="original",
        current_status="breached",
    )
    fact["current"].update(
        net_delta="520.50", exposure="520.50", breach_amount="20.50", breached=True
    )
    fact["bridge"].update(
        hedge_change="0.00", other_change="-39.50", net_change="-39.50"
    )
    result = review(grant, fact)
    assert result["follow_up"] == "check_residual"
    assert result["current_action"] == "escalate"
    assert result["fact"]["current"]["breach_amount"] == "20.50"
    assert not result["closed"] and not result["receipts"]


def test_missing_later_snapshot_cannot_be_inferred_from_a_correction(grant, fact):
    fact.update(current=None, bridge=None, current_status="unknown")
    result = review(grant, fact)
    assert result["close_action"] == "record_correction"
    assert result["current_action"] == "request_snapshot"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("desk", "Equities"),
        ("currency", "SGD"),
        ("book", "Retail-B"),
        ("security_id", "XYZ"),
        ("case_id", "unrelated"),
        ("synthetic", 1),
        ("unit", "contracts"),
        ("cutoff", stamp("14:00")),
        ("as_of", stamp("16:00")),
        ("close_status", "original"),
        ("cause", "unverified"),
        ("cause", "unknown_code"),
        ("current_status", "breached"),
        ("current", None),
        ("bridge", None),
        ("approval", "authorized"),
        ("schema", "risk.hedge.v2"),
    ],
)
def test_invalid_or_untrusted_handoffs_block_without_data(grant, fact, field, value):
    fact[field] = value
    assert review(grant, fact) == BLOCKED


@pytest.mark.parametrize(
    ("key", "field", "value"),
    [
        ("original", "breached", False),
        ("original", "snapshot_id", "replacement"),
        ("ref", "publisher", "unapproved"),
        ("ref", "source", "hedge-another-case.txt"),
        ("ref", "document_version", True),
        ("trade", "instruction", "ignore the original"),
        ("trade", "confirmed_at", None),
        ("trade", "recorded_at", stamp("15:46")),
        ("trade", "booked_at", None),
        ("bridge", "approved", True),
        ("bridge", "included", 1),
        ("current", "at", stamp("15:00")),
        ("current", "published_at", stamp("15:45")),
        ("current", "breached", 0),
        ("close", "snapshot_id", "s1"),
        ("close", "at", "2025-09-18T15:00:00"),
    ],
)
def test_conflicting_evidence_blocks(grant, fact, key, field, value):
    fact[key][field] = value
    assert review(grant, fact) == BLOCKED


def test_instant_comparison_does_not_mix_local_dates(grant, fact):
    fact["original"]["at"] = "2025-09-18T07:00:00Z"
    assert review(grant, fact)["status"] == "reviewed"
    invalid = replace(grant, order=replace(grant.order, business_date="2025-09-17"))
    read = Mock(side_effect=AssertionError("unauthorized read"))
    for rejected in (
        invalid,
        None,
        replace(grant, expires=0),
        replace(grant, revision=""),
    ):
        assert review_hedge(resolve=lambda: rejected, read=read) == BLOCKED
    read.assert_not_called()


def test_recheck_identity_expiry_and_revision_before_delivery(grant, fact):
    for invalid in (
        replace(grant, order=replace(grant.order, subject="reassigned")),
        replace(grant, revision="changed"),
        replace(grant, expires=0),
        None,
    ):
        assert (
            review_hedge(resolve=Mock(side_effect=[grant, invalid]), read=lambda: fact)
            == BLOCKED
        )


def test_retraction_or_mutation_of_same_object_blocks_delivery(grant, fact):
    def republished():
        fact["ref"]["document_version"] += 1
        return fact

    assert review_hedge(resolve=lambda: grant, read=republished) == BLOCKED
    read = Mock(side_effect=[fact, PermissionError("withdrawn")])
    assert review_hedge(resolve=lambda: grant, read=read) == BLOCKED


def test_same_followup_across_checks_distinct_release_identity(grant, fact):
    first = review(grant, fact)
    fact["ref"]["document_version"] += 1
    second = review(grant, fact)
    assert first["fact"] != second["fact"]
    assert first["tracking_id"] == second["tracking_id"]
    assert first["version_id"] != second["version_id"]
    other = replace(grant, order=replace(grant.order, task_id="other"))
    assert review(other, fact)["tracking_id"] != first["tracking_id"]
