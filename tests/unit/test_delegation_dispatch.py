"""Invariant checks at the interpretation, replay and reservation boundaries."""
from unittest.mock import Mock

import pytest

from riskagent_backend.orchestration import tool_executor as tools
from riskagent_backend.services import alert_goal


def test_one_literal_parse_per_workflow_and_no_persistent_instruction(monkeypatch):
    text = "请先申请告警授权，审批通过后写入。"
    parse = Mock(wraps=alert_goal._parse_literal)
    monkeypatch.setattr(alert_goal, "_parse_literal", parse)
    with alert_goal.workflow_instruction({"payload": {"content": text}}):
        current = alert_goal.instruction_for(text)
        assert text not in repr(current)
        assert current.goal == "write" and not current.resumes_pending
        assert alert_goal.requested_goal(text) == "write"
        assert alert_goal.approval_handoff(text)
        assert current is alert_goal.instruction_for(text)
        parse.assert_called_once()
    assert current is not alert_goal.instruction_for(text)


def test_host_decision_wins_only_for_same_content_and_resets_after_exception():
    text = "请恢复挂起的警报写入。"
    with alert_goal.instruction_scope(text, "uncertain"):
        with alert_goal.workflow_instruction({"content": text}):
            assert not alert_goal.resumes_pending_alert(text)
            assert alert_goal.requested_goal(text + " ") == "resume"
            with pytest.raises(LookupError):
                with alert_goal.instruction_scope(text, "resume"):
                    assert alert_goal.resumes_pending_alert(text)
                    raise LookupError()
            assert alert_goal.requested_goal(text) == "uncertain"
    assert alert_goal.requested_goal(text) == "resume"


def command(**params):
    return tools.new_agent_command(
        run_id="dispatch-order", command_id="transfer", target_agent="manager",
        action="submit_alerts", timeout_ms=1500, expected_output_schema="object",
        params=params, idempotency_key="same", retry_budget=3,
    )


def test_cached_command_requires_fresh_permission_before_watchdog_and_budget(monkeypatch):
    monkeypatch.setattr(tools, "_IDEMPOTENCY_CACHE", tools._IdempotencyCache())
    reserve = Mock(return_value=(True, None))
    monkeypatch.setattr(tools, "_reserve_budget", reserve)
    watch = Mock()
    watch.check_and_record.return_value = (True, {})
    monkeypatch.setattr(tools, "get_tool_call_watchdog", lambda: watch)
    handler = Mock(return_value=tools.ToolResult(True, {"done": True}, {}, [], None, 1.0))
    monkeypatch.setitem(tools._MANAGER_ALLOWLIST, "submit_alerts", handler)
    approved = {"approved": True}
    original = command(alerts=[{"desk": "A"}], approval=approved)
    done = tools.execute_agent_command(original)
    assert done["ok"] and done["retry_budget"] == 0
    for denied, error in (
        (command(alerts=[{"desk": "A"}]), "approval_required"),
        (command(alerts=[{"desk": "A"}], approval={"state": "expired"}), "approval_expired"),
        (dict(original, target_agent="system_engineer"), "rbac_denied"),
        (command(alerts=[{"desk": "B"}], approval=approved), "idempotency_payload_conflict"),
    ):
        refusal = tools.execute_agent_command(denied)
        assert refusal["error"] == error and refusal["retry_budget"] == 3
        assert refusal["latency_ms"] == 0.0 and refusal["artifacts"] == []
    replay = tools.execute_agent_command(dict(original, command_id="other"))
    assert replay["evidence"]["idempotent_replay"] and replay["command_id"] == "other"
    assert done["command_id"] == "transfer"
    handler.assert_called_once()
    reserve.assert_called_once()
    watch.check_and_record.assert_called_once()


def test_rejection_precedes_validation_but_missing_data_precedes_review():
    draft = dict(command(), action="write_alert", params={"approval": {"state": "rejected"}})
    assert tools.execute_agent_command(draft)["error"] == "approval_rejected"
    missing = tools.execute_agent_command(dict(draft, params={}))
    assert missing["error"] == "needs_clarification" and not missing["approval_request"]
    assert missing["failure_classification"] == "validation"
