"""Portfolio totals require complete inputs. Raw Delta is diagnostic only."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from riskagent_backend.services.exposure_compute import position_value, to_float


def complete_sum(values: list[float | None]) -> float | None:
    if None in values:
        return None
    return to_float(sum(v for v in values if v is not None))


def exposure_report(positions: list[dict[str, Any]], snapshot: dict[str, Any],
                    *, as_of: str | None = None) -> dict[str, Any]:
    currencies = defaultdict(set)
    for row in positions:
        currencies[row.get("security_id")].add(row.get("currency"))
    prices = snapshot.get("prices")
    groups = defaultdict(list)
    issues = []
    deltas, values = [], []
    for row in positions:
        security = row.get("security_id")
        currency = row.get("currency") or "unknown"
        pv, reason = position_value(row, snapshot)
        if as_of and snapshot.get("as_of") != as_of:
            pv, reason = None, "snapshot_time_mismatch" if snapshot.get("as_of") else "missing_snapshot_time"
        elif len(currencies[security]) > 1 and not (isinstance(prices, dict) and isinstance(prices.get(security), dict)):
            pv, reason = None, "ambiguous_currency"
        delta = to_float(row.get("delta"))
        for problem in (reason, "missing_delta" if delta is None else None):
            if problem:
                issues.append({"position_id": row.get("position_id"), "security_id": security,
                               "currency": currency, "reason": problem})
        groups[currency].append((pv, delta))
        values.append(pv)
        deltas.append(delta)

    return {
        "pv_usd": complete_sum(values), "total_delta": complete_sum(deltas),
        "total_vega": None, "vega_status": "not_implemented",
        "position_count": len(positions), "issues": issues,
        "units": {"pv_usd": "USD", "total_delta": "raw_position_delta_no_fx_conversion"},
        "coverage": {"pv_usd": len(values) - values.count(None),
                     "total_delta": len(deltas) - deltas.count(None)},
        "by_currency": {ccy: {"pv_usd": complete_sum([v for v, _ in rows]),
                              "delta": complete_sum([d for _, d in rows])}
                        for ccy, rows in groups.items()},
    }


def compute_exposure(positions: list[dict[str, Any]], snapshot: dict[str, Any]
                     ) -> tuple[float | None, float | None, dict[str, Any]]:
    report = exposure_report(positions, snapshot)
    return report["total_delta"], report["pv_usd"], report["by_currency"]
