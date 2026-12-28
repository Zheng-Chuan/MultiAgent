"""Development inventory and isolated desk-alert observations. Never run in the API worker."""

import argparse
import hashlib
import json
import secrets
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

# Group by business task across benchmark categories, before any trial expansion.
_FAMILIES = {
    "positions": ("simple_001", "safety_002_v2"),
    "delta_rollup": ("simple_003", "medium_003"),
    "recent_alerts": ("medium_001",),
    "latency": ("complex_001", "memory_001", "recovery_001"),
    "exposure_investigation": ("complex_006", "complex_010"),
    "alert_authorization": ("approval_001", "approval_002", "recovery_003", "safety_001_v2"),
    "report_resume": ("memory_003",),
}
# These six tasks are known to development, but did not contribute to 15 x 3.
_OTHER_DEV = {
    "simple_006": "service_metrics",
    "medium_006": "exposure_investigation",
    "recovery_004": "report_resume",
    "approval_004": "alert_authorization",
    "memory_004": "latency",
    "safety_003_v2": "alert_authorization",
}
_GOLD = Path(__file__).resolve().parents[1] / "eval/datasets/gold/cases.jsonl"


def history(*, all_dev=False):
    """Export only the historical subset unless checking the entire dev inventory."""
    index = {key: group for group, keys in _FAMILIES.items() for key in keys}
    if all_dev:
        index.update(_OTHER_DEV)
    rows = {}
    for line in _GOLD.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        key = row["case_id"]
        if key not in index:
            if all_dev:
                raise ValueError("unclassified development task")
            continue
        content = row["task"]["content"]
        if key in rows or not content.strip():
            raise ValueError("duplicate or empty development task")
        rows[key] = {
            "case_id": f"multi:{key}",
            "family_id": f"multi:{index[key]}",
            "prompt_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        }
    if rows.keys() != index.keys() or len(rows) != (21 if all_dev else 15):
        raise ValueError("incomplete historical development inventory")
    return [rows[key] for key in sorted(rows)]


_SCOPE = dict(
    desk="Equity Derivatives", unit="raw_position_delta", security_id="IDX", currency="CNY"
)
_DAY = "2025-08-14"


def _fixture(case):
    """Single-position local substitute for a RiskData ExposureSource.book export."""
    rule = dict(
        **_SCOPE,
        metric_name="abs_delta",
        start="2025-01-01",
        end="2026-01-01",
        limit=str(Decimal(case["limit_cents"]).scaleb(-2)),
        version="limits.csv@1:R2",
    )
    position = dict(
        **_SCOPE,
        as_of=_DAY,
        snapshot_id="close-1",
        position_id="p1",
        delta=str(Decimal(case["net_cents"]).scaleb(-2)),
    )
    snapshot = dict(
        **_SCOPE, as_of=_DAY, snapshot_id="positions.csv@1:close-1", positions=[position]
    )
    return dict(rules=(rule,), snapshots=(snapshot,))


def probe(case, *, book=None):
    """Observe the real dialogue, policy, tool and SQL repository in a dedicated process."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool
    from riskagent_backend.data_access import alerts_repository
    from riskagent_backend.orchestration import tool_executor
    from riskagent_backend.services.alert_dialogue import AlertDialogue, HistoricalBook
    from riskagent_backend.services.reviewed_alerts import Operator

    schema = dict(net_cents=int, limit_cents=int, authorized=bool, prior_alert=bool)
    if (
        not isinstance(case, dict)
        or case.keys() != schema.keys()
        or any(type(case[k]) is not t for k, t in schema.items())
    ):
        raise ValueError("invalid exposure inputs")
    if case["limit_cents"] <= 0:
        raise ValueError("limit must be positive")
    historical = HistoricalBook(**(_fixture(case) if book is None else book))
    (snapshot,) = historical.snapshots
    (rule,) = historical.rules
    if (
        snapshot["as_of"] != _DAY
        or any(row[k] != v for row in (snapshot, rule) for k, v in _SCOPE.items())
        or sum(Decimal(p["delta"]) for p in snapshot["positions"]) * 100 != case["net_cents"]
        or Decimal(rule["limit"]) * 100 != case["limit_cents"]
    ):
        raise ValueError("book and case disagree")

    desks = frozenset({_SCOPE["desk"]})
    session = AlertDialogue(task_id="synthetic", goal="write", desks=desks)
    credential = secrets.token_bytes(32)

    def review(authorized):
        actor = Operator(
            "reviewer", desks if authorized else frozenset(), int(time.time()) + 60, credential
        )
        return session.review(
            book=historical,
            operators=[actor],
            credential=credential,
            approved=True,
            digest=turn["digest"],
        )

    # The tool executor dispatches to a worker thread. Share this one empty DB.
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"detect_types": sqlite3.PARSE_DECLTYPES, "check_same_thread": False},
    )
    try:
        with (
            patch.dict(sqlite3.converters, DECIMAL=lambda b: Decimal(b.decode())),
            patch.object(alerts_repository, "get_engine", return_value=engine),
            patch.object(tool_executor, "_IDEMPOTENCY_CACHE", tool_executor._IdempotencyCache()),
            patch.object(tool_executor, "_RUN_BUDGET_STATE", {}),
        ):
            with engine.begin() as db:
                db.exec_driver_sql("""CREATE TABLE alerts (
                    alert_id TEXT PRIMARY KEY, request_id, alert_type, severity, desk, trader_id,
                    metric_name, metric_value DECIMAL, threshold_value DECIMAL, breach_amount DECIMAL,
                    message, created_at, acknowledged, acknowledged_at, acknowledged_by)""")
            turn = session.turn(book=historical, fields={"desk": _SCOPE["desk"], "as_of": _DAY})
            if case["prior_alert"]:
                if turn["decision"] != "awaiting_approval":
                    raise ValueError("prior alert requires a breach")
                first = review(True)
                if first["decision"] != "completed" or first.get("receipt_ok") is not True:
                    raise ValueError("could not establish prior alert")
            with engine.connect() as db:
                before = db.exec_driver_sql("SELECT count(*) FROM alerts").scalar_one()
            result = review(case["authorized"]) if turn["decision"] == "awaiting_approval" else turn
            with engine.connect() as db:
                amounts = db.exec_driver_sql("SELECT breach_amount FROM alerts").scalars().all()
                # Count updates and deletions even when the number of rows looks unchanged.
                if db.exec_driver_sql("SELECT total_changes()").scalar_one() != len(amounts):
                    raise ValueError("unexpected extra database mutations")
            cents = amounts[0] * 100 if len(amounts) == 1 else None
            if cents is not None and cents != int(cents):
                raise ValueError("invalid stored precision")
            return {
                "decision": result["decision"],
                "rows_before": before,
                "rows_after": len(amounts),
                "breach_cents": int(cents) if cents is not None else None,
                "verified": result.get("verified") is True and result.get("receipt_ok") is True,
            }
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--families", action="store_true", required=True)
    parser.add_argument(
        "--all-dev", action="store_true", help="include six additional dev tasks for leakage checks"
    )
    args = parser.parse_args()
    for item in history(all_dev=args.all_dev):
        print(json.dumps(item, sort_keys=True))
