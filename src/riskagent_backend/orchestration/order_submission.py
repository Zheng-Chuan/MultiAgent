"""Bridge an authenticated intake request to the signed-in user's assigned work.

Only an upstream identity service may construct OrderSubmission. Neither public
JSON, an API bearer shared between callers, nor a model can select an order.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .alert_context import EventContext
from .alert_host import Review, Session
from .backend_workflow import run_user_task
from .scoped_events import ScopedEventDirectory, WorkOrder


class OrderSource(Protocol):
    issuer: str

    def resolve(self, subject: str, request_id: str): ...
    def order(self, owner: str, job: str): ...
    def events(self, subject: str, owner: str, day: str): ...
    def fence(self): ...


@dataclass(frozen=True, repr=False)
class OrderSubmission:
    """One request, one authenticated subject, independently issued assignment."""

    source: OrderSource
    subject: str
    request_id: str
    ledger: Path
    authenticate: Callable[[str, str, str], Session | None]
    review: Callable[[dict], Review | None]
    # Serialize final dispatch with entitlement/position changes, then withdrawals.
    business_guard: Callable
    journal: object | None = field(default=None)

    def _resolve(self):
        if not all(type(x) is str and x and x.strip() == x
                   for x in (self.subject, self.request_id, self.source.issuer)):
            return None
        ticket = self.source.resolve(self.subject, self.request_id)
        if ticket is None or ticket.subject != self.subject:
            return None
        return WorkOrder(**asdict(ticket))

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
            with self.business_guard(), self.source.fence():
                yield

        return ScopedEventDirectory(
            self.source.issuer, order, self.authenticate, events,
            self.ledger, self.review, guard,
        )

    async def __call__(self, task: dict):
        """Gateway executor. Transport IDs and metadata confer no authority."""
        payload = task.get("payload")
        if not isinstance(payload, dict) or payload.get("context", {}) != {}:
            raise PermissionError("Untrusted scope")
        return await self.run(payload.get("content"))

    async def run(self, instruction: str, *, continuation_id: str | None = None):
        ticket = await asyncio.to_thread(self._resolve)
        if ticket is None or type(instruction) is not str or not instruction.strip():
            return {"status": "blocked", "final_output": {"decision": "denied"},
                    "receipts": []}
        # Keep client metadata, the external request ID and service objects out of
        # prompts and memory. The directory revalidates the exact instruction.
        task = dict(task_id=ticket.task_id, session_id=ticket.owner,
                    source="user", payload={"content": instruction})
        return await run_user_task(task=task, event_directory=self._directory(ticket),
                                   journal=self.journal, continuation_id=continuation_id)
