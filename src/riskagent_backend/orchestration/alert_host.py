"""Authenticated service port for the graph's write_alert node.

Construct per trusted service, never from a planner or task payload. 'load'
must verify the authenticated session, original instruction and active entitlements
against the service directory, and return a fresh request-scoped book. 'review'
is the human approval endpoint, independent from requester authentication.
All workers for a deployment must share the same private local ledger.
"""

from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable

from riskagent_backend.orchestration.alert_continuation import requested_goal
from riskagent_backend.services.alert_dialogue import AlertDialogue, FIELDS
from riskagent_backend.services.alert_preflight import HistoricalBook, fingerprint
from riskagent_backend.services.reviewed_alerts import Operator


@dataclass(frozen=True)
class Session:
    subject: str
    instruction: str
    expires: int
    desks: frozenset[str]
    book: HistoricalBook
    operators: tuple[Operator, ...]
    parent_digests: dict[str, str] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Review:
    digest: str
    approved: bool
    credential: bytes = field(repr=False)


def blocked(reason, **details):
    return dict(decision=reason, **details)


class AlertHost:
    def __init__(
        self,
        path: Path,
        *,
        load: Callable[[str, str, str], Session | None],
        review: Callable[[dict], Review | None],
    ):
        if not path.is_absolute() or path.is_symlink():
            raise ValueError("expected a private absolute path")
        path.touch(mode=0o600, exist_ok=True)
        self.path, self.load, self.review = path, load, review
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS requests (task TEXT PRIMARY KEY, binding TEXT NOT NULL, state TEXT NOT NULL, expires INTEGER NOT NULL)"
            )

    def _claim(self, task_id, binding, resume, expires):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if resume:
                return (
                    db.execute(
                        "UPDATE requests SET state='claimed' WHERE task=? AND binding=? AND state='waiting' AND expires>?",
                        (task_id, binding, time.time()),
                    ).rowcount
                    == 1
                )
            return (
                db.execute(
                    "INSERT OR IGNORE INTO requests VALUES (?,?,'claimed',?)",
                    (task_id, binding, expires),
                ).rowcount
                == 1
            )

    def _seal(self, task_id, state):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE requests SET state=? WHERE task=? AND state='claimed'",
                (state, task_id),
            )

    def execute(self, task, step_id, parents, cancelled=None):
        task_id, owner = task.get("task_id"), task.get("session_id")
        if not all(isinstance(x, str) and x.strip() for x in (task_id, owner, step_id)):
            return blocked("denied")
        payload = task.get("payload") or task
        instruction = payload.get("content")
        auth = deepcopy(self.load(owner, task_id, step_id))
        if (
            not auth
            or not auth.subject.strip()
            or auth.expires <= time.time()
            or auth.instruction != instruction
        ):
            return blocked("denied")
        if any(v is None for v in parents.values()) or auth.parent_digests != {
            k: fingerprint(v) for k, v in parents.items()
        }:
            return blocked("context_conflict")
        ctx = payload.get("context", {})
        if not isinstance(ctx, dict) or any(
            k in ctx and ctx[k] != v for k, v in auth.fields.items()
        ):
            return blocked("context_conflict")
        goal = requested_goal(instruction)
        if goal == "uncertain":
            return blocked("needs_clarification", missing_fields=["goal"])
        fields = {**auth.fields, **{k: ctx[k] for k in FIELDS if k in ctx}}
        dialogue = AlertDialogue(task_id=task_id, goal=goal, desks=auth.desks)
        proposal = dialogue.turn(book=auth.book, fields=fields)
        if proposal["decision"] != "awaiting_approval":
            return proposal
        # An explicit desk/date in prose must never silently drift to a
        # different single candidate. Relative dates require host resolution.
        desk = proposal["alert"]["desk"]
        day = proposal["evidence"]["as_of"]
        named = {
            s["desk"]
            for s in auth.book.snapshots
            if re.search(
                rf"(?<![A-Za-z0-9]){re.escape(s['desk'])}(?![A-Za-z0-9])",
                instruction,
                re.I,
            )
        }
        dates = set(re.findall(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", instruction))
        if named - {desk} or dates - {day}:
            return blocked("context_conflict")
        if (
            re.search(r"当前|今天|昨日|昨天|实时|今日|最新", instruction)
            and "as_of" not in auth.fields
        ):
            return blocked("needs_clarification", missing_fields=["as_of"])
        if goal == "request":
            proposal.pop("digest")
            proposal["decision"] = "approval_requested"
            return dict(
                proposal,
                executable=False,
                approval_request=proposal["summary"]
                + "。请人工确认是否允许写入此告警。",
            )
        key = fingerprint(
            [
                owner,
                auth.subject,
                step_id,
                auth.parent_digests,
                proposal["alert"],
                proposal["evidence"],
            ]
        )
        expiry = min(auth.expires, int(time.time()) + 900)
        if not self._claim(task_id, key, goal == "resume", expiry):
            return blocked("stale_or_replayed")
        answer = self.review(
            deepcopy(
                dict(
                    proposal,
                    request=instruction,
                    step_id=step_id,
                    applicant=auth.subject,
                )
            )
        )
        if answer is None:
            self._seal(task_id, "waiting")
            return proposal
        current = self.load(owner, task_id, step_id)
        if (
            (cancelled is not None and cancelled.is_set())
            or time.time() >= expiry
            or not current
            or current.expires <= time.time()
            or current.subject != auth.subject
            or current.instruction != instruction
            or current.parent_digests != auth.parent_digests
            or current.fields != auth.fields
            or current.desks != auth.desks
            or current.book != auth.book
        ):
            self._seal(task_id, "revoked")
            return blocked("revoked")
        operators = tuple(
            op for op in current.operators if op.subject != current.subject
        )
        result = dialogue.review(
            book=current.book,
            operators=operators,
            credential=answer.credential,
            approved=answer.approved,
            digest=answer.digest,
        )
        self._seal(task_id, result["decision"])
        return dict(
            result,
            evidence=proposal["evidence"],
            summary=proposal["summary"],
            sources=proposal["sources"],
            receipt=dialogue.receipt,
        )
