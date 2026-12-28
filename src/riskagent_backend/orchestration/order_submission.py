"""Bridge an authenticated intake request to the signed-in user's assigned work.

Only an upstream identity service may construct OrderSubmission. Neither public
JSON, an API bearer shared between callers, nor a model can select an order.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Protocol

from .alert_context import EventContext
from .alert_host import AlertHost, Review, Session, waiting_orders
from riskagent_backend.services.alert_goal import (
    APPROVAL_PROCESS, instruction_scope, interpret_instruction, observe_intake, requested_goal,
)
from riskagent_backend.services.alert_outcome import annotate, matches_order, public_state
from .backend_workflow import run_user_task
from .order_selection import narrow
from riskagent_backend.services.alert_preflight import fingerprint
from .scoped_events import ScopedEventDirectory, WorkOrder


class OrderSource(Protocol):
    issuer: str

    def resolve(self, subject: str, request_id: str): ...
    def order(self, owner: str, job: str): ...
    def events(self, subject: str, owner: str, day: str): ...
    def fence(self): ...
    def inbox(self, subject: str, owner: str): ...
    def observe_inbox(self, subject: str, owner: str): ...
    def access(self, subject: str, owner: str): ...
    def bind_inbox(self, subject, owner, request_id, *, selected, observed): ...


@dataclass(frozen=True, repr=False)
class OrderSubmission:
    """One request, one authenticated subject, independently issued assignment."""

    source: OrderSource
    subject: str
    request_id: str
    ledger: Path
    authenticate: Callable[[str, str, str], Session | None]
    review: Callable[[dict], Review | None]
    # Publication fence only. The host acquires the order directory first.
    business_guard: Callable
    journal: object | None = field(default=None)

    # Opt-in by the identity adapter only. Stable business owner, independent
    # of user-supplied chat IDs, benchmark metadata and request parameters.
    inbox_owner: str | None = None

    def _resolve(self):
        if not all(type(x) is str and x and x.strip() == x
                   for x in (self.subject, self.request_id, self.source.issuer)):
            return None
        ticket = self.source.resolve(self.subject, self.request_id)
        if ticket is None or ticket.subject != self.subject:
            return None
        if self.inbox_owner is not None and ticket.owner != self.inbox_owner:
            return None
        return WorkOrder(**asdict(ticket))

    def _discover(self, instruction):
        owner = self.inbox_owner
        if not all(type(x) is str and x and x.strip() == x
                   for x in (owner, self.subject, self.request_id, self.source.issuer)):
            return None
        goal = requested_goal(instruction)
        if goal not in {"write", "request", "resume"}:
            return None
        observe = getattr(self.source, "observe_inbox", None)
        snapshot = observe(self.subject, owner) if callable(observe) else None
        observed = snapshot.tickets if snapshot is not None else self.source.inbox(self.subject, owner)
        if not observed or any(t.subject != self.subject or t.owner != owner for t in observed):
            return None
        candidates = observed
        if goal == "resume":
            # An expired or changed operation cannot silently become a new write.
            candidates = waiting_orders(self.ledger, observed)
        if snapshot is not None:
            candidates = narrow(instruction, candidates, snapshot)
        if len(candidates) != 1:
            return None
        candidate = candidates[0]
        session = self._authenticate(owner, candidate.task_id, candidate.step_id)
        if (not isinstance(session, Session) or session.subject != self.subject
                or session.instruction != instruction):
            return None
        selected = self.source.bind_inbox(self.subject, owner, self.request_id,
                                          selected=candidate, observed=snapshot if snapshot is not None else observed)
        if selected != candidate:
            return None
        return self._resolve()

    def _authenticate(self, owner, task_id, step_id):
        current = self.authenticate(owner, task_id, step_id)
        if not isinstance(current, Session) or current.subject != self.subject:
            return None
        access = getattr(self.source, "access", None)
        if callable(access):
            version, suspended = access(self.subject, owner)
            if suspended is not False or type(version) is not int or version < 0:
                return None
            if version:
                return replace(current, revision=fingerprint([current.revision, version]))
        return current

    def _directory(self, ticket: WorkOrder):
        def order(owner, job):
            if (owner, job) != (ticket.owner, ticket.task_id) or self._resolve() != ticket:
                return None
            current = self.source.order(owner, job)
            if current is None or WorkOrder(**asdict(current)) != ticket:
                return None
            return ticket

        def events(subject, owner, day):
            return tuple(EventContext(**asdict(item))
                         for item in self.source.events(subject, owner, day))

        @contextmanager
        def guard():
            # Same order as wait recovery and review dispatch: directory → publication → ledger.
            with self.source.fence(), self.business_guard():
                yield

        return ScopedEventDirectory(
            self.source.issuer, order, self._authenticate, events,
            self.ledger, self.review, guard,
        )

    def bind_ticket(self, instruction: str) -> AlertHost | None:
        """Bind an already assigned service ticket without discovery or planner fallback."""
        ticket = self._resolve()
        if ticket is None:
            return None
        task = dict(task_id=ticket.task_id, session_id=ticket.owner, payload=dict(content=instruction))
        directory = self._directory(ticket)
        authority = directory.authority(task)
        if authority is None:
            return None
        return directory.bind_authenticated(task, *authority, include_within_limit=True)

    async def __call__(self, task: dict):
        """Gateway executor. Transport IDs and metadata confer no authority."""
        from .backend_workflow import submit_user_task

        return await submit_user_task(task=task, order=self)

    async def run(self, instruction: str, *, continuation_id: str | None = None):
        with observe_intake() as observations:
            result = await self._route(instruction, continuation_id, observations)
        # Missing evidence stays missing. No synthetic intent on early returns.
        result = annotate(result, observations[0] if len(observations) == 1 else None)
        state = result.get("business_outcome", {}).get("business_state")
        if state in {"application_submitted", "awaiting_approval", "executed", "unverified"}:
            ticket = await asyncio.to_thread(self._resolve)
            if state == "unverified" and result["intake"]["goal"] in ("write", "resume"):
                state = "approval_recorded"
            if ticket is None or not await asyncio.to_thread(
                matches_order, self.ledger, ticket, instruction, result, state
            ):
                state = "unverified"
            result["business_outcome"] = public_state(state)
        return result

    async def _route(self, instruction: str, continuation_id: str | None, observations):
        if type(instruction) is not str or not instruction.strip():
            return {"status": "blocked", "final_output": {"decision": "denied"}, "receipts": []}
        if self.inbox_owner is not None:
            if not all(type(v) is str and v.strip() == v and v for v in (
                self.source.issuer, self.inbox_owner, self.subject, self.request_id
            )):
                return {"status": "blocked", "final_output": {"decision": "denied"}, "receipts": []}
            goal = await interpret_instruction(instruction)
            if goal == "explain" and continuation_id is None:
                # Public procedure only. No authorization lookup, order or mutation.
                return {"status": "completed", "final_output": {
                    "decision": "explained", "goal": goal, "summary": APPROVAL_PROCESS,
                }, "receipts": []}
            if goal not in ("request", "write", "resume"):
                return {"status": "blocked", "final_output": {
                    "decision": "needs_clarification", "missing_fields": ["goal"]}, "receipts": []}
            # This invocation owns the observation list. Do not inherit a
            # decision from another request, even for identical wording.
            intake = observations[0] if len(observations) == 1 else None
            with instruction_scope(instruction, goal, intake=intake):
                return await self._submit(instruction, continuation_id)
        return await self._submit(instruction, continuation_id)

    async def _submit(self, instruction, continuation_id):
        ticket = await asyncio.to_thread(self._resolve)
        if ticket is None and self.inbox_owner is not None and continuation_id is None:
            ticket = await asyncio.to_thread(self._discover, instruction)
            if ticket is None:
                return {"status": "blocked", "final_output": {
                    "decision": "needs_clarification", "missing_fields": ["verified_order"],
                    "summary": "无法唯一确认待办，请在已登录的工作台选定原工单。"}, "receipts": []}
        if ticket is None:
            return {"status": "blocked", "final_output": {"decision": "denied"},
                    "receipts": []}
        # Keep client metadata, the external request ID and service objects out of
        # prompts and memory. The directory revalidates the exact instruction.
        task = dict(task_id=ticket.task_id, session_id=ticket.owner,
                    source="user", payload={"content": instruction})
        return await run_user_task(task=task, event_directory=self._directory(ticket),
                                   journal=self.journal, continuation_id=continuation_id)
