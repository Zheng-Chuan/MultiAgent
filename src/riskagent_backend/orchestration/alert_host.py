"""Authenticated service port for the graph's write_alert node.

Construct per trusted service, never from a planner or task payload. 'load'
must verify the authenticated session, original instruction and active entitlements
against the service directory, and return a fresh request-scoped book. 'review'
is the human approval endpoint, independent from requester authentication.
All workers for a deployment must share the same private local ledger.
"""

from contextlib import closing, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
import json
import re
import sqlite3
from uuid import uuid4
import time
from typing import Callable

from riskagent_backend.orchestration.alert_continuation import requested_goal
from .order_selection import compatible
from riskagent_backend.services.alert_dialogue import AlertDialogue, FIELDS
from riskagent_backend.services.alert_preflight import (
    HistoricalBook,
    fingerprint,
    binding,
)
from riskagent_backend.services.reviewed_alerts import Operator
from riskagent_backend.services.review_authority import select_reviewer, verify_vote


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
    revision: str = ""
    field_source: str = "service"
    review_issuer: str | None = None


@dataclass(frozen=True)
class Review:
    digest: str
    approved: bool
    credential: bytes = field(repr=False)
    assignment_id: str | None = None


def blocked(reason, **details):
    return dict(decision=reason, **details)


def matches_scope(auth, proposal):
    instruction = auth.instruction
    # An explicit desk/date in prose must never silently drift to a
    # different single candidate. Relative dates require host resolution.
    if proposal["decision"] == "within_limit":
        desk, day = proposal["desk"], proposal["as_of"]
    else:
        desk, day = proposal["alert"]["desk"], proposal["evidence"]["as_of"]
    return compatible(instruction, desk, day, {s["desk"] for s in auth.book.snapshots})


# An explicit resume may reclaim a dead reviewer, never a dispatched command.
# The lease only governs availability. The token fences late workers regardless
# of clock skew. Pre-upgrade claims lacking a token need operator inspection.
_REVIEW_LEASE_SECONDS = 90
_RESUMABLE = """(state='waiting' OR (
    state IN ('claimed','approval_recorded') AND EXISTS (
        SELECT 1 FROM review_attempts AS a WHERE a.task=requests.task AND a.lease_until<=?
    )
))"""


def waiting_orders(path, tickets):
    """Only original pending commands can identify a resumption across sessions.

    Do not discard a stale alternative to manufacture a unique match. Full
    expiry, evidence, revision and identity checks run again on the chosen hold.
    """
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return ()
    pending = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='requests'").fetchone():
            return ()
        db.execute("BEGIN")
        for t in tickets:
            row = db.execute(
                "SELECT snapshot FROM requests JOIN frozen USING(task) "
                "WHERE task=? AND state IN ('waiting','claimed','approval_recorded')", (t.task_id,)
            ).fetchone()
            if row:
                frozen = json.loads(row[0])
                if (frozen.get("principal") == fingerprint([t.owner, t.subject, t.step_id])
                        and frozen.get("step_id") == t.step_id):
                    pending.append(t)
    return tuple(pending)


class AlertHost:
    def __init__(
        self,
        path: Path,
        *,
        load: Callable[[str, str, str], Session | None],
        review: Callable[[dict], Review | None],
        dispatch_guard=nullcontext,
        read_only: bool = False,
        planning_hint: Callable[[dict], str | None] | None = None,
        planned_step: Callable[[dict], str | None] | None = None,
    ):
        if not path.is_absolute() or path.is_symlink():
            raise ValueError("expected a private absolute path")
        path.touch(mode=0o600, exist_ok=True)
        self.path, self.load, self.review = path, load, review
        # Service adapters may lock their authorization records here. Every
        # revocation writer must participate in the same locking protocol.
        self.dispatch_guard = dispatch_guard
        self._read_only = read_only
        self.planning_hint = planning_hint
        self.planned_step = planned_step
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS requests (task TEXT PRIMARY KEY, binding TEXT NOT NULL, state TEXT NOT NULL, expires INTEGER NOT NULL)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS frozen (task TEXT PRIMARY KEY, snapshot TEXT NOT NULL)"
            )

            db.execute("""
                CREATE TABLE IF NOT EXISTS applications(
                  task TEXT PRIMARY KEY, application_id TEXT NOT NULL UNIQUE,
                  principal TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL)
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_votes(
                  task TEXT PRIMARY KEY, command_id TEXT NOT NULL, digest TEXT NOT NULL,
                  approved INTEGER NOT NULL, received_at INTEGER NOT NULL)
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS review_actors(
                  task TEXT PRIMARY KEY, command_id TEXT NOT NULL, digest TEXT NOT NULL,
                  actor TEXT NOT NULL, role TEXT NOT NULL, assignment_id TEXT NOT NULL)
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS review_attempts(
                  task TEXT PRIMARY KEY, token TEXT NOT NULL, lease_until REAL NOT NULL,
                  reviewer_scope TEXT)
            """)

    def _submit_application(self, task_id, owner, step, auth, proposal, cancelled):
        """A durable request is not an approval, a resumable command or an alert."""
        principal = fingerprint([owner, auth.subject, step])
        body = json.dumps(dict(
            instruction=auth.instruction, revision=auth.revision, evidence=proposal["evidence"],
            alert=proposal["alert"], reason=proposal["summary"],
        ), sort_keys=True, allow_nan=False)
        with self.dispatch_guard():
            current = self.load(owner, task_id, step)
            if ((cancelled is not None and cancelled.is_set()) or current != auth
                    or time.time() >= auth.expires):
                return blocked("revoked")
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM requests WHERE task=? AND state!='revoked'",
                              (task_id,)).fetchone():
                    return blocked("context_conflict")
                inserted = db.execute(
                    "INSERT OR IGNORE INTO applications VALUES (?,?,?,?,?)",
                    (task_id, uuid4().hex, principal, body, int(time.time())),
                ).rowcount
            # A new reader must see the exact application after commit.
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute(
                    "SELECT application_id,principal,body FROM applications WHERE task=?",
                    (task_id,),
                ).fetchone()
            if not row or row[1:] != (principal, body):
                return blocked("context_conflict")
        proposal.pop("digest")
        proposal.update(
            decision="approval_requested", executable=False,
            approval_request=proposal["summary"] + "。请确认是否允许写入此告警。",
            application=dict(id=row[0], state="submitted", verified=True,
                             duplicate=not bool(inserted), binding=fingerprint(body)),
        )
        return proposal

    def pending_step(self, task):
        """Read-only planning hint. Only execute can consume a waiting authorization."""
        task_id, owner = task.get("task_id"), task.get("session_id")
        text = (task.get("payload") or task).get("content")
        if not all(isinstance(x, str) and x.strip() for x in (task_id, owner, text)):
            return None
        if requested_goal(text) != "resume":
            return None
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT snapshot FROM requests JOIN frozen USING(task) "
                f"WHERE task=? AND {_RESUMABLE} AND expires>?",
                (task_id, time.time(), time.time()),
            ).fetchone()
        if not row:
            return None
        frozen = json.loads(row[0])
        step = frozen.get("step_id")
        if not isinstance(step, str) or not step.strip() or frozen.get("parents") != {}:
            return None
        auth = self.load(owner, task_id, step)
        if (
            not auth or auth.expires <= time.time() or auth.instruction != text
            or auth.parent_digests or auth.revision != frozen.get("revision")
            or fingerprint([owner, auth.subject, step]) != frozen["principal"]
        ):
            return None
        return step

    def _claim(self, task_id, key, resume, expires, snapshot):
        # One winner across processes, including after reconnect. An old
        # ledger entry without the original command is never reconstructed.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM applications WHERE task=?", (task_id,)).fetchone():
                return None
            now = time.time()
            recorded = False
            if resume:
                row = db.execute(
                    "SELECT frozen.snapshot,requests.expires,state FROM requests JOIN frozen USING(task) "
                    f"WHERE task=? AND binding=? AND {_RESUMABLE} AND expires>?",
                    (task_id, key, now, now),
                ).fetchone()
                if not row:
                    return None
                snapshot, expires = json.loads(row[0]), min(expires, row[1])
                recorded = row[2] == "approval_recorded"
                if not recorded:
                    db.execute("UPDATE requests SET state='claimed' WHERE task=?", (task_id,))
            else:
                if not db.execute(
                    "INSERT OR IGNORE INTO requests VALUES (?,?,'claimed',?)",
                    (task_id, key, expires),
                ).rowcount:
                    return None
                db.execute(
                    "INSERT INTO frozen VALUES (?,?)",
                    (task_id, json.dumps(snapshot, allow_nan=False)),
                )
            attempt = (task_id, uuid4().hex)
            db.execute(
                "INSERT INTO review_attempts(task,token,lease_until) VALUES(?,?,?) "
                "ON CONFLICT(task) DO UPDATE SET token=excluded.token,lease_until=excluded.lease_until",
                (*attempt, now + _REVIEW_LEASE_SECONDS),
            )
            return snapshot, expires, attempt, recorded

    def _record_vote(self, attempt, command_id, signer, answer, recorded):
        """Persist a verified vote before dispatch. Never turn a saved vote into credentials."""
        task_id = attempt[0]
        # The resumption instruction can differ from the first request. The
        # authenticated reviewer, appointment and frozen command must not.
        appointment = signer.operator.appointment
        scope = fingerprint([signer.operator.subject, signer.role,
                             asdict(appointment) if appointment else None])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state,reviewer_scope FROM requests JOIN review_attempts USING(task) "
                "WHERE task=? AND token=?", attempt
            ).fetchone()
            if recorded:
                vote = db.execute(
                    "SELECT v.command_id,v.digest,v.approved,a.actor,a.role FROM review_votes v "
                    "JOIN review_actors a USING(task,command_id,digest) WHERE task=?", (task_id,)
                ).fetchone()
                return (row == ("approval_recorded", scope) and answer.approved
                        and vote == (command_id, answer.digest, 1, signer.operator.subject, signer.role))
            if row != ("claimed", None):
                return False
            db.execute("INSERT INTO review_actors VALUES (?,?,?,?,?,?)",
                       (task_id, command_id, answer.digest, signer.operator.subject,
                        signer.role, signer.assignment_id))
            db.execute("INSERT INTO review_votes VALUES (?,?,?,?,?)",
                       (task_id, command_id, answer.digest, int(answer.approved), int(time.time())))
            db.execute("UPDATE review_attempts SET reviewer_scope=? WHERE task=?", (scope, task_id))
            db.execute("UPDATE requests SET state=? WHERE task=?",
                       ("approval_recorded" if answer.approved else "rejected", task_id))
            return True

    def reconcile(self, *, owner, task_id, step_id):
        """Observe a committed row after worker loss. Never approve or resend."""
        from riskagent_backend.data_access import alerts_repository
        from riskagent_backend.data_access.errors import DataAccessError

        with self.dispatch_guard():
            auth = self.load(owner, task_id, step_id)
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute(
                    "SELECT requests.state,frozen.snapshot,expires,lease_until FROM requests "
                    "JOIN frozen USING(task) LEFT JOIN review_attempts USING(task) WHERE task=?",
                    (task_id,),
                ).fetchone()
            if not row or not auth or auth.expires <= time.time():
                return blocked("denied")
            state, raw, expires, lease_until = row
            frozen = json.loads(raw)
            alert = frozen["pending"][1]["params"]["alert"]
            if (
                frozen["principal"] != fingerprint([owner, auth.subject, step_id])
                or alert["desk"] not in auth.desks
            ):
                return blocked("denied")
            result = dict(
                state=state,
                verified=False,
                command_id=frozen["pending"][1]["command_id"],
            )
            if state in ("claimed", "approval_recorded", "waiting"):
                action = "reconfirm_approval" if state == "approval_recorded" else "resume_review"
                if time.time() >= expires or auth.revision != frozen["revision"]:
                    action = "check_authority"
                elif state != "waiting" and lease_until is None:
                    action = "manual_review"
                elif state != "waiting" and lease_until > time.time():
                    action = "wait"
                return dict(result, decision=state, next_action=action)
            if state not in {
                "dispatching",
                "verification_failed",
                "completed",
                "replayed",
                "observed",
            }:
                return dict(result, decision=state)
            try:
                saved = alerts_repository.get_alert_by_id(alert["alert_id"])
                if not saved:
                    return dict(result, decision="not_observed")
                alerts_repository._verify_replay(saved, alert, True)
            except (ValueError, DataAccessError, ConnectionError, TimeoutError):
                return dict(result, decision="verification_failed")
            # Readback establishes the business state only. Do not fabricate
            # an execution receipt or count a recovered row as another write.
            if state in {"dispatching", "verification_failed"}:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(
                        "UPDATE requests SET state='observed' WHERE task=? AND state=?",
                        (task_id, state),
                    )
            result.update(
                decision="observed", verified=True, alert_id=alert["alert_id"]
            )
            return result

    def _seal(self, attempt, state):
        with closing(sqlite3.connect(self.path)) as db, db:
            updated = db.execute(
                "UPDATE requests SET state=? WHERE (? != 'dispatching' OR state='approval_recorded') "
                "AND task=? AND state IN "
                "('claimed','approval_recorded','dispatching') AND EXISTS "
                "(SELECT 1 FROM review_attempts a WHERE a.task=requests.task AND a.token=?)",
                (state, state, *attempt),
            ).rowcount
            if state == "dispatching" and not updated:
                raise RuntimeError("review attempt superseded before dispatch")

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
        for field_name in auth.fields:
            if field_name in proposal.get("sources", {}):
                proposal["sources"][field_name] = auth.field_source
        if proposal["decision"] == "within_limit":
            if goal == "resume":
                return blocked("stale_or_replayed")
            return proposal if matches_scope(auth, proposal) else blocked("context_conflict")
        if proposal["decision"] != "awaiting_approval":
            return proposal
        if self._read_only:
            return blocked("context_conflict")
        if not matches_scope(auth, proposal):
            return blocked("context_conflict")
        if (
            re.search(r"当前|今天|昨日|昨天|实时|今日|最新", instruction)
            and "as_of" not in auth.fields
        ):
            return blocked("needs_clarification", missing_fields=["as_of"])
        if goal == "request":
            return self._submit_application(task_id, owner, step_id, auth, proposal, cancelled)
        key = fingerprint(
            [
                owner,
                auth.subject,
                step_id,
                auth.parent_digests,
                auth.revision,
                proposal["alert"],
                proposal["evidence"],
            ]
        )
        expiry = min(auth.expires, int(time.time()) + 900)
        claim = self._claim(
            task_id,
            key,
            goal == "resume",
            expiry,
            dict(
                pending=dialogue._pending,
                step_id=step_id,
                parents=auth.parent_digests,
                revision=auth.revision,
                principal=fingerprint([owner, auth.subject, step_id]),
                instruction=instruction,
            ),
        )
        if not claim:
            return blocked("stale_or_replayed")
        frozen, expiry, attempt, recorded = claim
        try:
            return self._review_and_dispatch(
                auth, owner, task_id, step_id, dialogue, proposal, frozen, expiry,
                attempt, recorded, cancelled,
            )
        finally:
            # Normal exceptions permit an immediate explicit resume. A hard
            # process loss leaves a bounded lease behind instead.
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE review_attempts SET lease_until=0 WHERE task=? AND token=?", attempt)

    def _review_and_dispatch(
        self, auth, owner, task_id, step_id, dialogue, proposal, frozen, expiry,
        attempt, recorded, cancelled,
    ):
        instruction = auth.instruction
        dialogue._pending = frozen["pending"]
        command = dialogue._pending[1]
        proposal.update(
            digest=binding(command["params"]),
            command_id=command["command_id"],
            original_request=frozen["instruction"],
        )
        packet = dict(proposal, request=instruction, step_id=step_id, applicant=auth.subject)
        try:
            selected = select_reviewer(auth, packet)
        except PermissionError:
            self._seal(attempt, "rejected")
            return blocked("rejected", detail="review_authority_unverified")
        if selected is not None:
            packet["review_authority"] = selected.facts()
            packet["assignment_id"] = selected.assignment_id
        if recorded:
            packet["reconfirm"] = True
        try:
            answer = self.review(deepcopy(packet))
        except (TimeoutError, ConnectionError):
            answer = None
            proposal["detail"] = "review_unavailable"
        if answer is None:
            if cancelled is not None and cancelled.is_set():
                self._seal(attempt, "revoked")
                return blocked("revoked")
            if recorded:
                proposal.update(decision="approval_recorded", next_action="reconfirm_approval")
            else:
                self._seal(attempt, "waiting")
            return proposal
        # Keep the first received vote, not credentials. The dispatch guard and
        # dialogue must still verify the vote, operator and current evidence.
        if not isinstance(answer, Review) or type(answer.approved) is not bool:
            self._seal(attempt, "rejected")
            return blocked("rejected")
        try:
            signer = verify_vote(auth, packet, answer, selected)
        except PermissionError:
            signer = None
        if signer is not None and not self._record_vote(
            attempt, command["command_id"], signer, answer, recorded
        ):
            self._seal(attempt, "rejected")
            return blocked("rejected", detail="prior_vote_mismatch")
        with self.dispatch_guard():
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
                or current.revision != auth.revision
                or current.book != auth.book
            ):
                self._seal(attempt, "revoked")
                return blocked("revoked")
            if signer is None:
                self._seal(attempt, "rejected")
                return blocked("rejected", detail="review_identity_mismatch")
            try:
                # A valid vote is not a standing permission. Re-resolve the
                # same assignment inside the dispatch fence, after refresh.
                if (select_reviewer(current, packet) != selected
                        or verify_vote(current, packet, answer, selected) != signer):
                    raise PermissionError("reviewer changed")
            except PermissionError:
                self._seal(attempt, "rejected")
                return blocked("rejected", detail="review_authority_changed")
            result = dialogue.review(
                book=current.book,
                operators=(signer.operator,),
                credential=answer.credential,
                approved=answer.approved,
                digest=answer.digest,
                before_dispatch=lambda: self._seal(attempt, "dispatching"),
            )
            self._seal(attempt, result["decision"])
            return dict(
                result,
                evidence=proposal["evidence"],
                summary=proposal["summary"],
                sources=proposal["sources"],
                receipt=dialogue.receipt,
            )
