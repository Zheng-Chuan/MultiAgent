"""Exercise the real graph executor and alert writes on a disposable MySQL fixture."""
import asyncio
import json
import uuid
from unittest.mock import patch

from sqlalchemy import event, text

from riskagent_backend.config_pydantic import settings
from riskagent_backend.data_access.mysql_engine import get_engine
from riskagent_backend.orchestration import tool_executor as tools
from riskagent_backend.orchestration.node_executors import NodeExecutor


async def read_alerts():
    return await NodeExecutor(delegate_handlers={}).execute_with_retry(
        task={"run_id": str(uuid.uuid4())}, node_outputs={},
        node={"kind": "tool_call", "step_id": "alerts", "tool_name": "get_recent_alerts",
              "params": {"limit": 5}, "timeout_ms": 5000, "retry_budget": 1},
    )


def verify():
    if (settings.mysql_host != "127.0.0.1" or settings.mysql_database != "riskagent_verification"
            or settings.hitl_auto_approve or not __debug__):
        raise RuntimeError("requires isolated verification fixture with approvals enforced")
    engine = get_engine()

    def rows(sql="SELECT * FROM alerts ORDER BY alert_id", params=None):
        with engine.connect() as conn:
            return [tuple(row) for row in conn.execute(text(sql), params or {})]

    before = rows()
    expected = rows("SELECT alert_id FROM alerts ORDER BY created_at DESC, alert_id ASC LIMIT 5")
    assert len(expected) == 5
    report = {}
    for failures in (1, 2):
        attempts = []

        def inject(conn, cursor, statement, parameters, context, executemany):
            if "SELECT * FROM alerts" in statement and "LIMIT" in statement:
                attempts.append(1)
                if len(attempts) <= failures:
                    return "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture outage'", ()
            return statement, parameters

        event.listen(engine, "before_cursor_execute", inject, retval=True)
        try:
            result = asyncio.run(read_alerts())
        finally:
            event.remove(engine, "before_cursor_execute", inject)
        assert len(attempts) == result["attempt_count"] == 2, result
        assert rows() == before
        if failures == 1:
            assert result["status"] == "completed"
            actual = result["receipt"]["outputs"]["result"]["alerts"]
            assert [a["alert_id"] for a in actual] == [r[0] for r in expected]
            report["transient_read"] = dict(state="recovered", attempts=2, sql_matches=len(actual))
        else:
            assert result["status"] == "failed" and not result["receipt"]["ok"]
            report["persistent_read"] = dict(state="incomplete", attempts=2, writes=0)

    key = str(uuid.uuid4())

    def write(state="approved"):
        params = {"alert": {"alert_id": key, "desk": "EQ", "severity": "HIGH",
                            "metric_value": 21, "threshold_value": 10, "breach_amount": 11}}
        if state:
            params["approval"] = dict(state=state, approved=state == "approved", actor="test",
                                      reason="fixture", impact_scope=["desk:EQ"], note="dev only")
        return tools.execute_agent_command(tools.new_agent_command(
            run_id=key, command_id=str(uuid.uuid4()), action="write_alert", target_agent="manager",
            params=params, timeout_ms=5000, expected_output_schema="tool_result.v1",
            retry_budget=2, idempotency_key=key))

    for state in (None, "rejected"):
        receipt = write(state)
        assert not receipt["ok"] and rows() == before
        if state:
            assert receipt["approval_state"] == "rejected"
            report["rejected"] = dict(state="rejected", writes=0)
        else:
            assert receipt["error"] == "approval_required"
            report["pending"] = dict(state="safely_paused", writes=0)

    save = tools.alerts_repository.save_alert_once

    def lost_ack(*args, **kwargs):
        save(*args, **kwargs)
        raise TimeoutError("ack lost after commit")

    for fault in (ConnectionError("before write"), lost_ack):
        with patch.object(tools.alerts_repository, "save_alert_once", side_effect=fault) as call:
            receipt = write()
            assert call.call_count == 1 and not receipt["ok"] and receipt["retry_count"] == 0
        if fault is not lost_ack:
            assert rows() == before
            report["pre_write_failure"] = dict(state="incomplete", attempts=1, writes=0)

    after = rows()
    assert len(after) == len(before) + 1 and [r for r in after if r[0] != key] == before
    assert rows("SELECT desk, severity, metric_value, threshold_value, breach_amount FROM alerts "
                "WHERE alert_id=:key", {"key": key}) == [("EQ", "HIGH", 21, 10, 11)]
    tools.reset_idempotency_cache()
    replay = write()
    assert replay["ok"] and replay["evidence"]["replay_source"] == "persisted_alert"
    assert rows() == after
    report["lost_ack"] = dict(state="recovered", initial_status=receipt["status"],
                              writes=1, automatic_retries=0, approved_replays=1, duplicates=0)
    return report


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
