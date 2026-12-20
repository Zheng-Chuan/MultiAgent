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

    from dataclasses import replace
    import time

    grant = pre.VerifiedApproval(
        "ops",
        "FX",
        "td-1",
        record["command_id"],
        approval["payload_digest"],
        int(time.time()) + 600,
    )

    def resume(p, authority=grant):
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
            ),
            verified_approval=authority,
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
    for invalid in [
        None,
        vars(grant),
        replace(grant, actor="foreign"),
        replace(grant, expires_at=0),
        replace(grant, run_id="other"),
        replace(grant, desk="OTHER"),
        replace(grant, payload_digest="wrong"),
        replace(grant, command_id="other"),
    ]:
        assert resume(original, invalid)["error"] == "approval_rejected"
    assert not saved
    assert resume(original)["ok"]
    assert len(saved) == 1


def test_exact_historical_snapshot_and_rule_only(monkeypatch):
    monkeypatch.setattr(
        pre.positions_repository,
        "fetch_positions_by_desk_for_monitoring",
        lambda desk: pytest.fail(),
    )
    ctx = dict(TASK["context"], as_of="2025-01-01")
    task = {"context": dict(ctx, limit=1, history="untrusted")}
    snapshot = dict(
        desk="FX", as_of=ctx["as_of"], snapshot_id="closing-1", positions=[ROW]
    )
    rule = dict(
        desk="FX",
        metric_name="abs_delta",
        unit="raw_position_delta",
        limit=1100000,
        currency="USD",
        security_id="X",
        version="rule-2",
        start="2025-01-01",
        end="2025-02-01",
    )

    def prepare(rules=(rule,), snapshots=(snapshot,)):
        return pre.prepare(task, history=pre.HistoricalBook(rules, snapshots))

    ready = prepare()
    assert ready["decision"] == "ready"
    assert ready["alert"]["breach_amount"] == 100000
    assert ready["evidence"]["position_snapshot"] == "closing-1"
    assert ready["evidence"]["rule"] == "rule-2"
    assert (
        prepare((dict(rule, version="rule-3"),))["alert"]["alert_id"]
        != ready["alert"]["alert_id"]
    )
    assert prepare((dict(rule, limit=1300000),))["decision"] == "within_limit"
    assert prepare(snapshots=())["decision"] == "needs_clarification"
    assert (
        prepare(snapshots=(dict(snapshot, as_of="2025-01-02"),))["decision"]
        == "needs_clarification"
    )
    assert prepare(snapshots=(snapshot, snapshot))["decision"] == "needs_clarification"
    for rules in [
        (),
        (rule, rule),
        (dict(rule, currency="EUR"),),
        (dict(rule, limit="NaN"),),
        (dict(rule, end=ctx["as_of"]),),
        (dict(rule, unit="usd"),),
    ]:
        assert prepare(rules)["decision"] == "needs_clarification"
    assert pre.prepare(task)["decision"] == "needs_clarification"
    executor = NodeExecutor(
        delegate_handlers={}, history=pre.HistoricalBook((rule,), (snapshot,))
    )
    res = executor._execute_tool_call_node(
        task=task,
        node=dict(tool_name="write_alert", target_agent="manager"),
        step_id="s1",
    )
    assert res["receipt"]["inputs"]["alert_evidence"] == ready["evidence"]


def test_untrusted_history_never_activates_historical_writes():
    import asyncio
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor

    graph = {
        "nodes": [
            dict(
                kind="tool_call",
                step_id="s1",
                tool_name="write_alert",
                target_agent="manager",
                params={},
            )
        ],
        "edges": [],
    }
    task = {
        "task_id": "history",
        "payload": {
            "context": dict(TASK["context"], as_of="2025-01-01", history=[ROW])
        },
    }
    book = pre.HistoricalBook(
        rules=(
            dict(
                desk="FX",
                metric_name="abs_delta",
                unit="raw_position_delta",
                limit=1000000,
                currency="USD",
                security_id="X",
                version="rule-3",
                start="2025-01-01",
                end="2025-02-01",
            ),
        ),
        snapshots=(
            dict(
                desk="FX", as_of="2025-01-01", snapshot_id="closing-1", positions=[ROW]
            ),
        ),
    )

    def run(history):
        return asyncio.run(
            TaskGraphExecutor(delegate_handlers={}, history=history).execute(
                task=deepcopy(task), task_graph=deepcopy(graph)
            )
        )

    assert not run(None)["approval_records"]
    assert len(run(book)["approval_records"]) == 1
