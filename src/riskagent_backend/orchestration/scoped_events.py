"""Pre-plan discovery of historical alert evidence from an independent directory.

The service authenticates the caller before constructing this request-scoped
adapter. The business clock and ticket are assigned upstream. Planner data
cannot select or create an event, alter the approved action or bypass review.
"""

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from time import time
from typing import Callable

from .alert_context import EventContext, EventSessions
from .alert_continuation import requested_goal
from .alert_host import AlertHost, Session, Review


@dataclass(frozen=True)
class WorkOrder:
    owner: str
    subject: str
    task_id: str
    step_id: str
    business_date: str


@dataclass(frozen=True)
class ScopedEventDirectory:
    issuer: str
    order: Callable[[str, str], WorkOrder | None]
    authenticate: Callable[[str, str, str], Session | None]
    events: Callable[[str, str, str], tuple[EventContext, ...]]
    ledger: Path
    review: Callable[[dict], Review | None]
    dispatch_guard: Callable

    def _one(self, ticket):
        candidates = self.events(ticket.subject, ticket.owner, ticket.business_date)
        if not candidates or len(candidates) != 1:
            return None
        event = candidates[0]
        if not isinstance(event, EventContext) or event.as_of != ticket.business_date:
            return None
        if (event.subject, event.owner, event.task_id, event.step_id) != (
            ticket.subject,
            ticket.owner,
            ticket.task_id,
            ticket.step_id,
        ):
            return None
        return event

    def bind(self, task: dict) -> AlertHost | None:
        owner, job = task.get("session_id"), task.get("task_id")
        payload = task.get("payload", task)
        if not isinstance(payload, dict) or not callable(self.dispatch_guard):
            return None
        instruction = payload.get("content")
        if not all(type(v) is str and v.strip() for v in (owner, job, instruction)):
            return None
        if task.get("content", instruction) != instruction:
            return None
        ticket = self.order(owner, job)
        if not isinstance(ticket, WorkOrder) or (ticket.owner, ticket.task_id) != (
            owner,
            job,
        ):
            return None
        if not all(
            type(v) is str and v.strip() == v and v
            for v in (ticket.subject, ticket.step_id, ticket.business_date)
        ):
            return None
        try:
            if (
                date.fromisoformat(ticket.business_date).isoformat()
                != ticket.business_date
            ):
                return None
        except ValueError:
            return None

        key = (owner, job, ticket.step_id)
        initial = self.authenticate(*key)
        if not initial or (initial.subject, initial.instruction) != (
            ticket.subject,
            instruction,
        ):
            return None
        if type(initial.expires) is not int or initial.expires <= time():
            return None
        event = self._one(ticket)
        if event is None:
            return None

        def reload_session(*requested):
            if requested != key or self.order(owner, job) != ticket:
                return None
            active = self.authenticate(*key)
            if (
                not active
                or active.instruction != instruction
                or active.subject != ticket.subject
            ):
                return None
            return active

        def reload_event(*requested):
            if requested == key and self._one(ticket) == event:
                return (event,)
            return ()

        sessions = EventSessions(self.issuer, reload_session, reload_event)
        # Bind the actual step. No translation of an unbound preview into authority.
        frozen = sessions(*key)
        if not frozen or frozen.parent_digests:
            return None
        revision = frozen.revision

        def load(*requested):
            if requested != key:
                return None
            fresh = sessions(*requested)
            if not fresh or fresh.revision != revision or fresh.parent_digests:
                return None
            return fresh

        def hint(request):
            if (request.get("session_id"), request.get("task_id")) != key[:2]:
                return None
            return sessions.verified_hint(request, load(*key))

        goal = requested_goal(instruction)
        if goal not in ("request", "write", "resume"):
            return None
        if goal != "resume" and hint(task) != goal:
            return None
        host = AlertHost(
            self.ledger,
            load=load,
            review=self.review,
            dispatch_guard=self.dispatch_guard,
            planning_hint=hint,
            planned_step=lambda request: ticket.step_id if hint(request) else None,
        )
        if goal == "resume" and host.pending_step(task) != ticket.step_id:
            return None
        return host
