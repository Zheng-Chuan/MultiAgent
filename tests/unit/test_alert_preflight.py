from copy import deepcopy

import pytest

from riskagent_backend.data_access import alerts_repository
from riskagent_backend.services import alert_preflight as pre
from riskagent_backend.orchestration.node_executors import NodeExecutor
from riskagent_backend.orchestration import tool_executor as tools

TASK = {
    "task_id": "td-1",
    "context": {"desk": "FX", "metric_name": "abs_delta", "as_of": "current"},
}
ROW = dict(desk="FX", security_id="X", currency="USD", position_id="p", delta=-1200000)


def execute(task):
    return NodeExecutor(delegate_handlers={})._execute_tool_call_node(
        task=task,
        node={
            "tool_name": "write_alert",
            "target_agent": "manager",
            "params": {
                "alert": {"severity": "CRITICAL"},
                "approval": {"approved": True},
            },
        },
        step_id="s1",
    )


def test_draft_does_not_prompt_for_approval_or_touch_positions(monkeypatch):
    monkeypatch.setattr(
        pre.positions_repository,
        "fetch_positions_by_desk_for_monitoring",
        lambda desk: pytest.fail(),
    )
    result = execute({"content": "Write an alert if necessary"})
    assert result["error"] == "needs_clarification"
    assert (
        "approval_record" not in result and "desk" in result["output"]["missing_fields"]
    )
    assert (
        pre.prepare({"context": {**TASK["context"], "as_of": "2001-01-01"}})["decision"]
        == "needs_clarification"
    )


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [dict(ROW, delta=None)],
        [dict(ROW, delta="NaN")],
        [dict(ROW, delta="1000000.0001")],
        [ROW, ROW],
        [ROW, dict(ROW, security_id="Y", position_id="q")],
    ],
)
def test_incomplete_or_mixed_records_are_indeterminate(monkeypatch, rows):
    monkeypatch.setattr(
        pre.positions_repository,
        "fetch_positions_by_desk_for_monitoring",
        lambda desk: rows,
    )
    assert execute(TASK)["error"] == "needs_clarification"


def test_no_breach_stops_and_approval_is_bound_to_valid_record(monkeypatch):
    rows = [dict(ROW, delta=1000000)]
    monkeypatch.setattr(
        pre.positions_repository,
        "fetch_positions_by_desk_for_monitoring",
        lambda desk: rows,
    )
    assert execute(TASK)["final_output"]["decision"] == "within_limit"
    rows[:] = [ROW]
    saved = []
    monkeypatch.setattr(
        alerts_repository, "save_alert", lambda record: saved.append(record)
    )
    record = execute(TASK)["receipt"]
    assert record["error"] == "approval_required" and not saved
    params = record["inputs"]
    assert params["alert"]["breach_amount"] == 200000
    assert pre.prepare(TASK)["alert"] == params["alert"]
    approval = dict(
        approved=True,
        state="approved",
        actor="ops",
        note="verified",
        impact_scope=["desk:FX"],
        payload_digest=record["approval_request"]["payload_digest"],
    )

    def resume(p):
        return tools.execute_agent_command(
            tools.new_agent_command(
                run_id="td-1",
                command_id=record["command_id"],
                target_agent="manager",
                action="write_alert",
                params=p,
                timeout_ms=2000,
                expected_output_schema="tool_result.v1",
                idempotency_key=p["idempotency_key"],
            )
        )

    original = dict(params, approval=approval)
    for field in ("scope", "message", "evidence", "remove"):
        changed = deepcopy(original)
        if field == "remove":
            changed.pop("alert_evidence")
        if field == "scope":
            changed["approval"]["impact_scope"] = ["desk:OTHER"]
        if field == "message":
            changed["alert"]["message"] = "altered"
        if field == "evidence":
            changed["alert_evidence"]["rule"] = "other"
        assert resume(changed)["error"] == "approval_rejected"
    assert not saved
    assert resume(original)["ok"]
    assert len(saved) == 1
