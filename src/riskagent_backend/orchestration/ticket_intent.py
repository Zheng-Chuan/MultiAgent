"""Use one checked delegation throughout an authenticated alert workflow.

The next handoff and the requested terminal state are different facts. Neither
is a grant. The host still checks the owner, live evidence and approval at use.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from riskagent_backend.contracts.intent_output import INTENT_OUTPUT_SCHEMA_VERSION
from riskagent_backend.proactive_agents import ProactiveAgentResult
from riskagent_backend.services.alert_goal import instruction_for

logger = logging.getLogger(__name__)


def current_operation(host, task: dict) -> str | None:
    """Read only the server capability. Never use client hints or model slots."""
    pending = getattr(host, "pending_step", None)
    if callable(pending) and pending(task):
        return "resume"
    preview = getattr(host, "planning_hint", None)
    if callable(preview):
        try:
            goal = preview(task)
        except Exception:
            logger.warning("Historical event preview unavailable")
            return None
        if type(goal) is str and goal in ("request", "write"):
            return goal
    return None


@dataclass(frozen=True)
class AlertMandate:
    operation: str
    next_action: str
    deliverable: str

    def as_intent(self) -> ProactiveAgentResult:
        # A filing does not authorize dispatch. Do not copy prediction scores,
        # inferred recipients, commands, approval flags or private evidence.
        return ProactiveAgentResult(
            ok=True,
            meta={"agent_name": "intent", "source": "verified_intake"},
            output={
                "schema_version": INTENT_OUTPUT_SCHEMA_VERSION,
                "primary_intent_type": self.next_action,
                "intents": [{
                    "intent_type": self.next_action,
                    # Intent v2 requires a scalar. Use the existing neutral
                    # default, explicitly marked as uncalibrated, never a grant.
                    "confidence": 0.5,
                    "slots": {"deliverable": self.deliverable},
                }],
                "risk_level": "HIGH",
                "permission_requirements": {
                    "side_effects": True,
                    "requires_human_approval": True,
                    "allowed_tools": None,
                },
                "evidence": {
                    "fields": ["task.payload.content"],
                    "source": "verified_intake",
                    "confidence_source": "schema_default",
                    "operation": self.operation,
                    "object": "alert",
                },
            },
        )


async def ticket_mandate(task: dict, host) -> AlertMandate | None:
    """Only reuse the exact text accepted in this request and bound to a ticket."""
    if host is None:
        return None
    payload = task.get("payload", task)
    text = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        return None
    instruction = instruction_for(text)
    operation = instruction.bound_goal
    if operation is None:
        return None
    if operation != await asyncio.to_thread(current_operation, host, task):
        raise RuntimeError("GOVERNED_ALERT_CONTEXT_CHANGED")
    if operation == "resume":
        return AlertMandate(operation, "recover", "resumed_transaction")
    if operation == "request":
        return AlertMandate(operation, "request_approval", "submitted_application")
    if operation == "write":
        # A user-requested handoff is the next step. Direct creation remains
        # subject to the very same mandatory approval and dispatch guards.
        action = "request_approval" if instruction.handoff else "create_alert"
        return AlertMandate(operation, action, "verified_execution")
    raise RuntimeError("GOVERNED_ALERT_SCOPE_INCOMPLETE")
