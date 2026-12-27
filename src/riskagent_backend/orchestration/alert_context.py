"""Resolve one authorized historical event for a server-owned alert ticket.

The adapter receives an authenticated session and an independent, issuer-scoped
event store. Both must be read from trusted services, never extracted from model
output or a request body. Revocation writers use the same dispatch guard.
"""

from dataclasses import asdict, dataclass, replace
import re
from time import time
from typing import Callable

from riskagent_backend.orchestration.alert_host import AlertHost, Session, matches_scope
from riskagent_backend.orchestration.alert_continuation import requested_goal
from riskagent_backend.services.alert_preflight import HistoricalBook, fingerprint, prepare


@dataclass(frozen=True)
class EventContext:
    issuer: str
    event_id: str
    subject: str
    owner: str
    task_id: str
    step_id: str
    issued_at: int
    expires: int
    revoked: bool
    desk: str
    metric_name: str
    as_of: str
    evidence_digest: str


def evidence_digest(book: HistoricalBook, desk: str, day: str) -> str:
    """Bind the unique effective policy and the snapshot, including the rows."""
    rows, _, rule, snapshot_id = book.lookup(desk, day)
    fields = [desk, day, snapshot_id, rows, rule]
    if "rule_ref" in rule:
        fields.append(book.snapshot(desk, day)["positions_ref"])
    return fingerprint(fields)


@dataclass(frozen=True)
class EventSessions:
    issuer: str
    authenticate: Callable[[str, str, str], Session | None]
    lookup: Callable[[str, str, str], tuple[EventContext, ...]]

    # This separate, read-only identity port cannot register a graph step.
    planning_authenticate: Callable[[str, str], Session | None] | None = None

    def planning_hint(self, task: dict) -> str | None:
        if self.planning_authenticate is None:
            return None
        owner, task_id = task.get("session_id"), task.get("task_id")
        if not all(type(x) is str and x.strip() for x in (owner, task_id)):
            return None
        key = (owner, task_id, "unbound")
        auth = self._resolve(key, self.planning_authenticate(owner, task_id))
        return self.verified_hint(task, auth)

    @staticmethod
    def verified_hint(task: dict, auth: Session | None) -> str | None:
        outcome = EventSessions.verified_operation(task, auth)
        return outcome if outcome in ("request", "write") else None

    @staticmethod
    def verified_operation(task: dict, auth: Session | None) -> str | None:
        """A legitimate non-breach is a read result, never a planner capability."""
        task_id = task.get("task_id")
        payload = task.get("payload", task)
        if not auth or not isinstance(payload, dict) or auth.parent_digests:
            return None
        if payload.get("content") != auth.instruction or task.get("content", auth.instruction) != auth.instruction:
            return None
        ctx = payload.get("context", {})
        if not isinstance(ctx, dict) or any(k in ctx and ctx[k] != v for k, v in auth.fields.items()):
            return None
        goal = requested_goal(auth.instruction)
        if goal not in ("request", "write") or auth.fields["as_of"] == "current":
            return None
        proposal = prepare(dict(task_id=task_id, context=auth.fields), history=auth.book)
        if proposal["decision"] in {"ready", "within_limit"} and matches_scope(auth, proposal):
            return goal if proposal["decision"] == "ready" else "within_limit"
        return None

    def __call__(self, owner: str, task_id: str, step_id: str) -> Session | None:
        key = (owner, task_id, step_id)
        if not all(type(x) is str and x.strip() for x in (*key, self.issuer)):
            return None
        if step_id.strip().casefold() == "unbound":
            return None
        return self._resolve(key, self.authenticate(*key))

    def _resolve(self, key, session) -> Session | None:
        if type(self.issuer) is not str or not self.issuer.strip():
            return None
        now = time()
        if (
            not session
            or type(session.expires) is not int
            or session.expires <= now
            or not session.subject.strip()
            or not session.instruction.strip()
        ):
            return None
        # A historical event cannot resolve a relative time or a different risk type.
        if re.search(
            r"当前|今天|昨日|昨天|实时|今日|最新|明天|现在|净敞口|净德尔塔|净\s*delta"
            r"|\b(?:now|today|current|latest|yesterday|vega|gamma|theta|rho|net[ _-]?delta)\b",
            session.instruction,
            re.I,
        ):
            return None
        # Neither request fields nor iteration order can choose between events.
        records = self.lookup(*key)
        if not records or len(records) != 1:
            return None
        event = records[0]
        if not isinstance(event, EventContext) or not all(
            type(x) is str and x.strip() and x == x.strip()
            for x in (event.event_id, event.desk, event.as_of)
        ):
            return None
        if (
            event.issuer != self.issuer
            or (event.owner, event.task_id, event.step_id) != key
            or event.subject != session.subject
            or event.revoked is not False
            or type(event.issued_at) is not int
            or type(event.expires) is not int
            or not 0 < event.issued_at <= now < event.expires
            or event.desk not in session.desks
            or event.metric_name != "abs_delta"
        ):
            return None
        fields = dict(desk=event.desk, as_of=event.as_of, metric_name=event.metric_name)
        if any(fields.get(k) != v for k, v in session.fields.items()):
            return None
        try:
            digest = evidence_digest(session.book, event.desk, event.as_of)
        except (
            KeyError,
            IndexError,
            AttributeError,
            ValueError,
            TypeError,
            ArithmeticError,
        ):
            return None
        if not digest or digest != event.evidence_digest:
            return None
        # The host compares this version again after approval under the lock.
        # A replacement event is not equivalent even if it names the same desk.
        return replace(
            session,
            expires=min(session.expires, event.expires),
            fields=fields,
            # Logins can change. Scope changes invalidate the prior operation.
            revision=fingerprint([session.revision, asdict(event), sorted(session.desks)]),
            field_source="event:" + self.issuer,
        )

    def host(self, path, *, review, dispatch_guard):
        """Require a host-supplied revocation fence at the integration boundary."""
        if not callable(dispatch_guard):
            raise ValueError("dispatch guard is required")
        return AlertHost(
            path, load=self, review=review, dispatch_guard=dispatch_guard,
            planning_hint=self.planning_hint,
        )
