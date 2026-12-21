"""Request-scoped connection from an authenticated work order to a governed action."""

import asyncio
from copy import deepcopy
from threading import Event
from time import time

from riskagent_backend.contracts.agent_messages import validate_agent_receipt


def _blocked(decision, **details):
    return dict(
        status="blocked",
        final_output=dict(decision=decision, task_graph_completed=False, **details),
        receipts=[],
    )


def _continue(task, directory, journal, token, cancelled):
    authority = directory.authority(task)
    if not authority:
        return _blocked("denied")
    order, session = authority
    scope = directory.scope(order, session)
    if token is not None:
        if not journal or not isinstance(token, str) or not token.strip():
            return _blocked("denied")
        try:
            saved = journal.inspect(token, owner=order.owner)
        except PermissionError:
            return _blocked("denied")
        if (
            saved["task_id"] != order.task_id
            or saved["step_id"] != order.step_id
            or saved["request"] != session.instruction
            or saved.get("event_scope") != scope
        ):
            return _blocked("context_conflict")
        if saved["terminal"] or saved.get("event_binding"):
            return _blocked("stale_or_replayed")
        if saved["expires"] <= time():
            return _blocked("expired")

    host = directory.bind_authenticated(task, order, session)
    if host is None:
        # No candidate, ambiguous scope, stale snapshot or a missing original hold.
        # A pause stores no authorization and cannot be completed by manual fields.
        if token is None and journal is not None and not cancelled.is_set():
            token = journal.pause(
                task=task,
                step_id=order.step_id,
                missing=["verified_event"],
                completed=[],
                receipts=[],
                event_scope=scope,
            )
        return _blocked(
            "needs_clarification",
            missing_fields=["verified_event"],
            **({"continuation_id": token} if token else {}),
        )
    if token is None:
        return host

    # Continue a journalled operation in place. Never ask a planner to recreate it.
    outcome = journal.resume_from_events(
        token,
        owner=order.owner,
        sessions=host.load,
        ledger=host.path,
        review=host.review,
        dispatch_guard=host.dispatch_guard,
        event_scope=scope,
        cancelled=cancelled,
    )
    receipt = outcome.pop("receipt", None)
    status = "blocked"
    if (
        outcome["decision"] == "approval_requested"
        and outcome.get("executable") is False
    ):
        status = "stopped"
    if (
        outcome["decision"] == "completed"
        and outcome.get("write_verified") is True
        and receipt
        and receipt.get("ok") is True
        and validate_agent_receipt(receipt)[0]
    ):
        status = "completed"
    return dict(
        status=status, final_output=outcome, receipts=[receipt] if receipt else []
    )


async def run_order(task, directory, journal, continuation_id):
    """No database transaction spans model planning or remote approval."""
    from .backend_workflow import run_user_task

    request = deepcopy(task)
    cancelled = Event()
    try:
        result = await asyncio.to_thread(
            _continue, request, directory, journal, continuation_id, cancelled
        )
    except asyncio.CancelledError:
        cancelled.set()
        raise
    if isinstance(result, dict):
        return result
    return await run_user_task(task=request, alert_host=result)
