"""Pre-plan discovery of historical alert evidence from an independent directory.

The service authenticates the caller before constructing this request-scoped
adapter. The business clock and ticket are assigned upstream. Planner data
cannot select or create an event, alter the approved action or bypass review.
"""

from dataclasses import dataclass, asdict
from datetime import date
from pathlib import Path
from time import time
from typing import Callable

from riskagent_backend.services.alert_preflight import fingerprint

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
        if not candidates or any(not isinstance(e, EventContext) for e in candidates):
            return None
        # A subject can have several tickets on the same business date. Never
        # select by desk, risk value, row order, or validity of a competing row.
        matches = [
            e
            for e in candidates
            if (e.task_id, e.step_id) == (ticket.task_id, ticket.step_id)
        ]
        if len(matches) != 1:
            return None
        event = matches[0]
        if (event.subject, event.owner, event.as_of) != (
            ticket.subject,
            ticket.owner,
            ticket.business_date,
        ):
            return None
        return event

    def authority(self, task: dict) -> tuple[WorkOrder, Session] | None:
        """Authenticate before looking up history or creating a continuation."""
        owner, job = task.get("session_id"), task.get("task_id")
        payload = task.get("payload", task)
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("context", {}), dict)
            or not isinstance(self.issuer, str)
            or not self.issuer.strip()
            or not callable(self.dispatch_guard)
            or not callable(self.review)
            or task.get("resume") is not None
        ):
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
        if not isinstance(initial, Session) or (
            initial.subject,
            initial.instruction,
        ) != (
            ticket.subject,
            instruction,
        ):
            return None
        if type(initial.expires) is not int or initial.expires <= time():
            return None
        if ticket.step_id.casefold() == "unbound" or requested_goal(
            instruction
        ) not in {"request", "write", "resume"}:
            return None
        return ticket, initial

    def scope(self, ticket, initial):
        """Tie a pause to the upstream identity and grant version, before events exist."""
        return fingerprint(
            [self.issuer, asdict(ticket), initial.revision, sorted(initial.desks), initial.instruction]
        )

    def bind(self, task: dict) -> AlertHost | None:
        auth = self.authority(task)
        if auth is None:
            return None
        return self.bind_authenticated(task, *auth)

    def bind_authenticated(self, task, ticket, initial, *, include_within_limit=False):
        owner, job, instruction = ticket.owner, ticket.task_id, initial.instruction
        key = (owner, job, ticket.step_id)
        event = self._one(ticket)
        if event is None:
            return None

        def reload_session(*requested):
            if requested != key or self.order(owner, job) != ticket:
                return None
            active = self.authenticate(*key)
            if (
                not isinstance(active, Session)
                or active.instruction != instruction
                or active.subject != ticket.subject
                or active.revision != initial.revision
                or active.desks != initial.desks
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
        ctx = task.get("payload", task).get("context", {})
        if (
            not frozen
            or frozen.parent_digests
            or any(k in ctx and ctx[k] != v for k, v in frozen.fields.items())
        ):
            return None
        revision = frozen.revision

        def load(*requested):
            if requested != key:
                return None
            fresh = sessions(*requested)
            if not fresh or fresh.revision != revision or fresh.parent_digests:
                return None
            return fresh

        goal = requested_goal(instruction)
        if goal not in ("request", "write", "resume"):
            return None
        read_only = False
        if goal != "resume":
            outcome = sessions.verified_operation(task, load(*key))
            read_only = include_within_limit and outcome == "within_limit"
            if outcome != goal and not read_only:
                return None

        def hint(request):
            if read_only or (request.get("session_id"), request.get("task_id")) != key[:2]:
                return None
            return sessions.verified_hint(request, load(*key))

        host = AlertHost(
            self.ledger,
            load=load,
            review=self.review,
            dispatch_guard=self.dispatch_guard,
            read_only=read_only,
            planning_hint=hint,
            planned_step=lambda request: ticket.step_id if hint(request) else None,
        )
        if goal == "resume" and host.pending_step(task) != ticket.step_id:
            return None
        return host
