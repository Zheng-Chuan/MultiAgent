"""Incomplete valuations must never imply a safe limit check."""
import pytest

from riskagent_backend.orchestration import tool_executor
from riskagent_backend.services.exposure_service import exposure_report

EUR = dict(currency="EUR", quantity=10, security_id="X", delta=0)
USD = dict(EUR, currency="USD", delta=12)


@pytest.mark.parametrize("prices,fx,pv", [
    ({}, 1.2, None), ({"X": 20}, None, None), ({"X": 0}, 1.2, 0),
    ({"X": 20}, 1.2, 240), ({"X": float("nan")}, 1.2, None),
    ({"X": 20}, 0, None),
])
def test_pv(prices, fx, pv):
    report = exposure_report([EUR], {"prices": prices, "fx_rates": {"EUR": fx}})
    assert report["pv_usd"] == pv
    assert report["coverage"]["pv_usd"] == int(pv is not None)
    assert report["total_delta"] == 0
    assert report["total_vega"] is None


def test_currency_collision_and_partial_coverage():
    snapshot = {"prices": {"X": 20}, "fx_rates": {"EUR": 1.2}}
    assert exposure_report([EUR, USD], snapshot)["pv_usd"] is None
    snapshot["prices"]["X"] = {"EUR": 20}
    partial = exposure_report([EUR, USD], snapshot)
    assert partial["pv_usd"] is None
    assert partial["by_currency"]["EUR"]["pv_usd"] == 240
    assert partial["coverage"]["pv_usd"] == 1
    snapshot["prices"]["X"]["USD"] = 30
    report = exposure_report([EUR, dict(USD, delta=None)], snapshot)
    assert report["pv_usd"] == 540
    assert report["total_delta"] is None


@pytest.mark.parametrize("date", [None, "2020-01-01", "2026-01-01"])
def test_limit_requires_matching_snapshot(monkeypatch, date):
    monkeypatch.setattr(tool_executor.positions_repository,
                        "fetch_positions_by_desk_for_monitoring", lambda desk: [USD])
    result = tool_executor._monitor_desk_exposure({
        "desk": "desk", "as_of": "2026-01-01", "abs_delta_limit": 5,
        "market_snapshot": {"prices": {"X": 0}, "as_of": date},
    })
    if date == "2026-01-01":
        assert result["breaches"]
    else:
        assert result["limits"]["status"] == "indeterminate"
        assert result["breaches"] is None


@pytest.mark.parametrize("limit", [-1, float("inf"), float("nan")])
def test_reject_invalid_limit(limit):
    with pytest.raises(ValueError, match="abs_delta_limit"):
        tool_executor._monitor_desk_exposure({"desk": "EQ", "abs_delta_limit": limit})


def test_null_delta_in_page(monkeypatch):
    monkeypatch.setattr(tool_executor.positions_repository,
                        "fetch_positions_by_desk", lambda **kw: [EUR, dict(USD, delta=None)])
    assert tool_executor._query_positions_by_desk({"desk": "EQ"})["total_delta"] is None
