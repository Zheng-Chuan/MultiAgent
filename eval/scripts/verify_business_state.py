"""Run against a disposable local copy of scripts/init_db.sql only.

Requires MYSQL_DATABASE=riskagent_verification and HITL_AUTO_APPROVE=false.
The test writes three distinct alerts and leaves it for inspection.
"""
import json
import uuid
import subprocess
import sys

from sqlalchemy import text

from riskagent_backend.config_pydantic import settings
from riskagent_backend.data_access.mysql_engine import get_engine
from riskagent_backend.orchestration import tool_executor as tools


def verify() -> dict:
    if (settings.mysql_host != "127.0.0.1" or settings.mysql_database != "riskagent_verification"
            or settings.hitl_auto_approve or not __debug__):
        raise RuntimeError("requires isolated verification fixture with approvals enforced")

    def rows(sql):
        with get_engine().connect() as conn:
            return [tuple(row) for row in conn.execute(text(sql))]

    expected = rows("SELECT alert_id FROM alerts ORDER BY created_at DESC, alert_id ASC LIMIT 5")
    actual = tools._get_recent_alerts({"limit": 5})
    assert actual["count"] == len(expected) == 5
    assert [a["alert_id"] for a in actual["alerts"]] == [r[0] for r in expected]
    count, total = rows("SELECT COUNT(*), SUM(delta) FROM positions")[0]
    result = tools._calculate_total_delta({})
    assert sum(d["position_count"] for d in result["by_desk"]) == count > 0
    assert result["total_delta"] == float(total)

    sql = "SELECT * FROM alerts ORDER BY alert_id"
    before = rows(sql)
    alert_id = str(uuid.uuid4())

    def command(state):
        params = {"alert": {"alert_id": alert_id, "desk": "EQ", "severity": "HIGH",
                            "metric_value": 21, "threshold_value": 10, "breach_amount": 11}}
        if state:
            params["approval"] = {"state": state, "approved": state == "approved", "actor": "test", "reason": "isolated fixture", "impact_scope": ["desk:EQ"], "note": "dev only"}
        return tools.new_agent_command(
            run_id=alert_id, command_id=f"{alert_id}-{state}", action="write_alert",
            target_agent="manager", params=params, timeout_ms=5000,
            expected_output_schema="tool_result.v1", idempotency_key=f"{alert_id}-{state}",
        )

    pending = tools.execute_agent_command(command(None))
    assert pending["error"] == "approval_required" and rows(sql) == before
    rejected = tools.execute_agent_command(command("rejected"))
    assert rejected["approval_state"] == "rejected" and rows(sql) == before
    approved = tools.execute_agent_command(command("approved"))
    assert approved["ok"], approved.get("error")
    after = rows(sql)
    assert len(after) == len(before) + 1
    assert [row for row in after if row[0] != alert_id] == before
    saved = tools.alerts_repository.get_alert_by_id(alert_id)
    assert saved["desk"] == "EQ" and saved["metric_value"] == 21 and saved["breach_amount"] == 11
    replay = tools.execute_agent_command(command("approved"))
    assert replay["ok"] and rows(sql) == after
    # A clean interpreter has no in-memory idempotency cache.
    changed = command("approved")
    changed["params"]["alert"]["metric_value"] = 99
    assert tools.execute_agent_command(changed)["error"] == "idempotency_payload_conflict"
    unapproved = command("approved")
    unapproved["params"].pop("approval")
    assert tools.execute_agent_command(unapproved)["error"] == "approval_required"
    cold = subprocess.run(
        [sys.executable, "-c",
         "import sys,json;from riskagent_backend.orchestration.tool_executor import execute_agent_command;"
         "print(json.dumps(execute_agent_command(json.load(sys.stdin))['status']))"],
        input=json.dumps(command("approved")), text=True, capture_output=True, check=True,
    )
    cold_status = json.loads(cold.stdout.strip().splitlines()[-1])
    assert cold_status == "completed"
    tools.reset_idempotency_cache()
    assert tools.execute_agent_command(changed)["status"] == "failed"
    assert rows(sql) == after
    batch = [{"alert_id": str(uuid.uuid4()), "desk": "EQ", "metric_value": v} for v in (42, 75)]

    def submit(state, records):
        cmd = command(state)
        cmd["action"] = "submit_alerts"
        cmd["params"].pop("alert")
        cmd["params"]["alerts"] = records
        cmd["idempotency_key"] = f"batch-{alert_id}"
        return cmd

    for state in (None, "rejected"):
        assert not tools.execute_agent_command(submit(state, batch))["ok"]
        assert rows(sql) == after
    assert tools.execute_agent_command(submit("approved", batch))["ok"]
    batch_after = rows(sql)
    assert len(batch_after) == len(after) + 2
    for record in batch:
        saved = tools.alerts_repository.get_alert_by_id(record["alert_id"])
        assert saved["metric_value"] == record["metric_value"] and saved["desk"] == record["desk"]
    tools.reset_idempotency_cache()
    replay_batch = tools.execute_agent_command(submit("approved", batch))
    assert replay_batch["ok"] and replay_batch["outputs"]["result"]["idempotent_replay"]
    assert rows(sql) == batch_after
    for conflict in ({"alert_id": str(uuid.uuid4())}, {**batch[0], "metric_value": 999}):
        tools.reset_idempotency_cache()
        assert not tools.execute_agent_command(submit("approved", [conflict, batch[1]]))["ok"]
        assert rows(sql) == batch_after
    return {"batch": {"approved_writes": 2, "pending_or_rejected_writes": 0,
                      "replay_writes": 0, "conflicts_rolled_back": 2},
            "positions": count, "delta_verified": True, "recent_alerts_verified": len(expected),
            "pending_status": pending["status"], "unapproved_writes": 0, "approved_writes": 1,
            "duplicate_writes": 0, "payload_conflicts_rejected": 2, "restart_replay_status": cold_status, "same_process_replay_status": replay["status"]}


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
