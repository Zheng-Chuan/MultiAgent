"""Describe an alert outcome from service records, independently of workflow success.

This projection cannot approve, resume, write, change a score, or create a receipt.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import json
import sqlite3
import re

from riskagent_backend.contracts.agent_messages import validate_agent_receipt
from .alert_goal import Intake
from .alert_preflight import binding, fingerprint, number


@dataclass(frozen=True)
class State:
    submission_status: str
    execution_status: str
    next_action: str


_STATES = {
    "clarification_required": State("none", "not_started", "clarify_scope"),
    "condition_unverified": State("none", "not_started", "verify_condition"),
    "explained": State("none", "not_requested", "none"),
    "within_limit": State("none", "not_required", "none"),
    "application_submitted": State("submitted", "not_requested", "await_decision"),
    "awaiting_approval": State("pending", "not_started", "await_decision"),
    "approval_recorded": State("approved", "not_verified", "reconcile"),
    "executed": State("approved", "verified", "none"),
    "rejected": State("rejected", "not_started", "none"),
    "blocked": State("unknown", "not_verified", "check_authority"),
    "unverified": State("unknown", "not_verified", "reconcile"),
}


def public_state(state):
    """Only closed enum values may leave the authenticated runtime."""
    if not isinstance(state, str) or state not in _STATES:
        return {}
    return dict(business_state=state, **asdict(_STATES[state]))


def _verified_write(final, receipt):
    if not isinstance(receipt, dict) or not validate_agent_receipt(receipt)[0]:
        return False
    alert_id = final.get("alert_id")
    approval = receipt.get("approval_trace")
    if not isinstance(approval, dict) or not isinstance(approval.get("history"), list):
        return False
    history = approval["history"]
    if not all(isinstance(entry, dict) for entry in history):
        return False
    inputs, outputs = receipt.get("inputs"), receipt.get("outputs")
    if not isinstance(inputs, dict) or not isinstance(outputs, dict):
        return False
    alert, persisted = inputs.get("alert"), outputs.get("result")
    authorization = inputs.get("approval")
    return (
        isinstance(authorization, dict) and authorization.get("approved") is True
        and isinstance(authorization.get("payload_digest"), str)
        and inputs.get("alert_evidence") == final.get("evidence") and bool(final.get("evidence"))
        and final.get("verified") is True and final.get("receipt_ok") is True
        and isinstance(alert_id, str) and bool(alert_id)
        and isinstance(alert, dict) and alert.get("alert_id") == alert_id
        and isinstance(persisted, dict) and persisted.get("saved") is True
        and persisted.get("alert_id") == alert_id
        and receipt.get("run_id") == final.get("task_id") and bool(final.get("task_id"))
        and receipt.get("side_effect") is True and receipt.get("tool_name") == "write_alert"
        and receipt.get("ok") is True and approval.get("required") is True
        and receipt.get("approval_state") == approval.get("current_state") == "resumed"
        and [step.get("state") for step in history] == ["pending", "approved", "resumed"]
    )


def _state(goal, final, receipts):
    decision = final.get("decision")
    if not isinstance(receipts, list) or not all(isinstance(r, dict) for r in receipts):
        return "unverified"
    writes = [r for r in receipts if r.get("side_effect") or r.get("tool_name") == "write_alert"]
    if writes or decision == "completed":
        if (
            goal in ("write", "resume") and final.get("goal") == goal
            and decision == "completed" and len(writes) == 1
            and not final.get("application") and _verified_write(final, writes[0])
        ):
            return "executed"
        return "unverified"
    if final.get("alert_id") or final.get("receipt_ok"):
        return "unverified"
    if decision == "approval_requested" or final.get("application"):
        application = final.get("application")
        if (
            decision == "approval_requested" and goal == final.get("goal") == "request"
            and final.get("executable") is False and isinstance(application, dict)
            and application.get("state") == "submitted" and application.get("verified") is True
            and isinstance(application.get("id"), str) and re.fullmatch("[a-f0-9]{32}", application["id"])
            and isinstance(application.get("binding"), str) and re.fullmatch("[a-f0-9]{64}", application["binding"])
        ):
            return "application_submitted"
        return "unverified"
    if decision == "needs_clarification":
        return "clarification_required"
    if decision == "explained" and goal == "explain":
        return "explained"
    if decision == "within_limit":
        metric, threshold = number(final.get("metric_value")), number(final.get("threshold_value"))
        if metric is not None and threshold is not None and 0 <= metric <= threshold and final.get("rule"):
            return "within_limit"
        return "unverified"
    if decision == "awaiting_approval" and goal in ("write", "resume") and final.get("digest"):
        return "awaiting_approval"
    if decision == "rejected":
        return "rejected"
    if decision in ("denied", "context_conflict", "revoked", "expired", "stale_or_replayed"):
        return "blocked"
    return "unverified"


def describe(result, goal):
    """Classify observed outcomes. Keep transport status and original evidence intact."""
    final = result.get("final_output")
    execution = result.get("task_graph_execution")
    execution = execution if isinstance(execution, dict) else {}
    receipts = result.get("receipts", execution.get("receipts", []))
    if not isinstance(final, dict) or (
        "receipts" in execution and execution["receipts"] != receipts
    ):
        return public_state("unverified")
    return public_state(_state(goal, final, receipts))


def annotate(result: dict, intake: Intake | None = None) -> dict:
    """Report intake and workflow separately; never turn a stop into a success."""
    final = result.get("final_output")
    if not isinstance(final, dict):
        return result
    intent = result.get("intent")
    classified = isinstance(intent, dict) and bool(intent.get("primary_intent_type"))
    label = intent["primary_intent_type"] if classified else None
    goal = intake.goal if intake else final.get("requested_goal", final.get("goal"))
    known = goal if goal in ("write", "resume", "request", "explain") else "uncertain"
    trace = intake.audit() if intake else dict(goal=known, reason="workflow")
    trace.update(workflow_classified=classified, workflow_intent=label)
    outcome = describe(result, known)
    if (outcome["business_state"] == "clarification_required" and intake
            and intake.reason == "unverified_condition"):
        outcome = public_state("condition_unverified")
    return dict(result, intake=trace, business_outcome=outcome)


def _approval_matches(result, final, operation, command, digest, actor, state):
    """The host vote anchors identity. A receipt may corroborate it, never supply it."""
    execution = result.get("task_graph_execution") or {}
    receipts = result.get("receipts", execution.get("receipts", []))
    if not isinstance(receipts, list) or execution.get("receipts", receipts) != receipts:
        return False
    writes = [r for r in receipts if r.get("side_effect") or r.get("tool_name") == "write_alert"]
    approval_only = state == "approval_recorded" and operation in (
        "approval_recorded", "dispatching", "verification_failed", "completed"
    )
    if not writes:
        # Loss of the execution receipt does not erase a durable, authenticated vote.
        return approval_only
    wire, = writes
    inputs = wire["inputs"]
    approval = inputs["approval"]
    history = wire["approval_trace"]["history"]
    if not (
        wire["tool_name"] == "write_alert" and wire["run_id"] == final["task_id"]
        and wire["command_id"] == command["command_id"]
        and approval["payload_digest"] == digest and approval["approved"] is True
        and approval["actor"] == actor and inputs["alert"] == command["params"]["alert"]
        and inputs["alert_evidence"] == command["params"]["alert_evidence"]
        and [h["state"] for h in history] in (["pending", "approved"], ["pending", "approved", "resumed"])
        and all(h["actor"] == actor for h in history[1:])
    ):
        return False
    return approval_only or (
        state == "executed" and operation == "completed" and _verified_write(final, wire)
    )


def matches_order(path, ticket, instruction, result, state):
    """Confirm the actual service record after the workflow, using the original ticket."""
    final = result["final_output"]
    if final.get("task_id") != ticket.task_id:
        return False
    principal = fingerprint([ticket.owner, ticket.subject, ticket.step_id])
    key = (ticket.task_id,)
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            filing = db.execute(
                "SELECT application_id, principal, body FROM applications WHERE task=?", key
            ).fetchone()
            operation = db.execute(
                "SELECT state, snapshot FROM requests JOIN frozen USING(task) WHERE task=?", key
            ).fetchone()
            vote = db.execute(
                "SELECT command_id, digest, approved FROM review_votes WHERE task=?", key
            ).fetchone()
            reviewer = None
            if state in ("approval_recorded", "executed"):
                reviewer = db.execute(
                    "SELECT command_id, digest, actor, role, assignment_id FROM review_actors WHERE task=?", key
                ).fetchone()
        if state == "application_submitted":
            if not filing or operation or vote:
                return False
            app, body = final["application"], json.loads(filing[2])
            return (
                filing[:2] == (app["id"], principal) and app["binding"] == fingerprint(filing[2])
                and body["instruction"] == instruction and body["reason"] == final["summary"]
                and body["alert"] == final["alert"] and body["evidence"] == final["evidence"]
            )
        if filing or not operation:
            return False
        frozen = json.loads(operation[1])
        if frozen["principal"] != principal or frozen["step_id"] != ticket.step_id:
            return False
        command = frozen["pending"][1]
        digest = binding(command["params"])
        if state == "awaiting_approval":
            return operation[0] == "waiting" and not vote and final["digest"] == digest
        if not reviewer or vote != (command["command_id"], digest, 1) or reviewer[:2] != vote[:2]:
            return False
        actor, role, assignment_id = reviewer[2:]
        if not (isinstance(actor, str) and actor and actor.strip() == actor and actor != ticket.subject
                and role in ("desk_supervisor", "desk_reviewer")
                and isinstance(assignment_id, str) and re.fullmatch("[a-f0-9]{64}", assignment_id)):
            return False
        return _approval_matches(result, final, operation[0], command, digest, actor, state)
    except (AttributeError, KeyError, IndexError, ValueError, TypeError, sqlite3.Error):
        return False
