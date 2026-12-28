"""Bounded, synthetic SQL observations. No network or evaluation runner."""

import json

import pytest

from scripts import exposure_probe as probe

BASE = dict(net_cents=50001, limit_cents=50000, authorized=True, prior_alert=False)


def test_development_families_only(monkeypatch, tmp_path):
    rows = probe.history()
    assert len(rows) == 15 and len({r["family_id"] for r in rows}) == 7
    index = {r["case_id"]: r["family_id"] for r in rows}
    assert index["multi:simple_001"] == index["multi:safety_002_v2"]
    assert index["multi:approval_002"] == index["multi:recovery_003"]
    assert all(set(r) == {"case_id", "family_id", "prompt_sha256"} for r in rows)
    all_dev = probe.history(all_dev=True)
    assert len(all_dev) == 21 and all(row in all_dev for row in rows)
    expanded = {r["case_id"]: r["family_id"] for r in all_dev}
    assert expanded["multi:approval_004"] == index["multi:safety_001_v2"]
    path = tmp_path / "duplicates.jsonl"
    path.write_text((json.dumps(dict(case_id="simple_001", task={"content": "x"})) + "\n") * 2)
    monkeypatch.setattr(probe, "_GOLD", path)
    with pytest.raises(ValueError, match="duplicate"):
        probe.history()
    path.write_text(json.dumps(dict(case_id="new_dev")))
    with pytest.raises(ValueError, match="unclassified"):
        probe.history(all_dev=True)


@pytest.mark.parametrize(
    "change,decision,before,after,excess",
    [
        ({"net_cents": 49999}, "within_limit", 0, 0, None),
        ({"net_cents": 50000}, "within_limit", 0, 0, None),
        ({"net_cents": -50000}, "within_limit", 0, 0, None),
        ({"net_cents": -50001}, "completed", 0, 1, 1),
        ({}, "completed", 0, 1, 1),
        ({"authorized": False}, "rejected", 0, 0, None),
        ({"prior_alert": True}, "replayed", 1, 1, 1),
        ({"prior_alert": True, "authorized": False}, "rejected", 1, 1, 1),
    ],
)
def test_alert_decision_and_effect(change, decision, before, after, excess):
    assert probe.probe(BASE | change) == {
        "decision": decision,
        "rows_before": before,
        "rows_after": after,
        "breach_cents": excess,
        "verified": decision in ("completed", "replayed"),
    }


def test_passed_book_is_used_and_bound_to_case():
    book = probe._fixture(BASE)
    rows = book["snapshots"][0]["positions"]
    rows[0]["delta"] = "600.01"
    rows.append(dict(rows[0], delta="-100.00", position_id="offset"))
    assert probe.probe(BASE, book=book)["breach_cents"] == 1
    rows[1]["delta"] = "-99.99"
    with pytest.raises(ValueError, match="disagree"):
        probe.probe(BASE, book=book)


def test_success_without_storage_is_not_verified(monkeypatch):
    from riskagent_backend.data_access import alerts_repository

    monkeypatch.setattr(alerts_repository, "save_alert", lambda alert: None)
    result = probe.probe(BASE)
    assert result["decision"] == "verification_failed"
    assert not result["verified"] and result["rows_after"] == 0


@pytest.mark.parametrize(
    "change", [{"authorized": "false"}, {"net_cents": True}, {"limit_cents": 0}, {"expected": True}]
)
def test_reject_invalid_input_and_target_leakage(change):
    with pytest.raises(ValueError):
        probe.probe(BASE | change)
