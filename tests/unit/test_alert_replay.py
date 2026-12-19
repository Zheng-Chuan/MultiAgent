"""A duplicate ID is successful only if the stored business fields agree."""
from decimal import Decimal

import pymysql
import pytest
from sqlalchemy.exc import IntegrityError

from riskagent_backend.data_access import alerts_repository as repo
from riskagent_backend.data_access.errors import DataAccessError
from riskagent_backend.orchestration import tool_executor as tools


def test_duplicate_alert_requires_exact_record(monkeypatch):
    stored = tools._normalize_alert_record({"alert_id": "a", "metric_value": 0.3})
    stored["metric_value"] = Decimal("0.30")

    def duplicate(_):
        raise DataAccessError("DB_ERROR", False, "duplicate", IntegrityError(
            "INSERT", {}, pymysql.err.IntegrityError(1062, "duplicate key")
        ))

    monkeypatch.setattr(repo, "save_alert", duplicate)
    monkeypatch.setattr(repo, "get_alert_by_id", lambda _: stored)
    alert = {"alert_id": "a", "metric_value": 0.3}
    assert tools._write_alert({"alert": alert})["idempotent_replay"]
    for change in ({"desk": "other"}, {"metric_value": 0.31}, {"message": "changed"}):
        with pytest.raises(ValueError, match="alert_payload_conflict"):
            tools._write_alert({"alert": {**alert, **change}})


def test_timeout_cannot_be_replayed(monkeypatch):
    def timeout(_):
        raise DataAccessError("DB_TIMEOUT", True, "timeout")

    monkeypatch.setattr(repo, "save_alert", timeout)
    with pytest.raises(DataAccessError):
        tools._write_alert({"alert": {"alert_id": "a"}})


@pytest.mark.parametrize("status, error, expected", [
    ("blocked", "approval_required", "paused_for_approval"),
    ("blocked", "approval_rejected", "blocked"),
    ("failed", "DB_TIMEOUT", "failed"),
    ("completed", None, "completed"),
])
def test_fallback_matches_receipt(status, error, expected):
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
    output = TaskGraphExecutor(delegate_handlers={})._build_fallback_final_output(
        task={}, delegate_results={}, receipts=[{
            "command_id": "a", "tool_name": "write_alert", "status": status,
            "error": error, "ok": status == "completed",
        }],
    )
    assert output["summary"] == f"tool write_alert {expected} cmd:a"
    assert output["task_graph_completed"] == (status == "completed")


@pytest.mark.parametrize("ids", [["a", "A"], ["x", "x"], [None], [""], ["a" * 37]])
def test_batch_requires_unambiguous_ids(ids, monkeypatch):
    monkeypatch.setattr(repo, "save_batch_once", lambda *_: pytest.fail("unexpected write"))
    with pytest.raises(ValueError):
        tools._submit_alerts({"alerts": [{"alert_id": i} for i in ids]})
