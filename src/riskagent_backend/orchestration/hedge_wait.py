"""Resume an assigned hedge review. The only effect is a local work inbox entry.

The host binds a fresh session, live assignment resolver and short-lived fences.
No prompt, browser state, model result or notification can authorize a dispatch.
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import ContextManager, Protocol

from riskagent_backend.services.alert_preflight import fingerprint

from .hedge_review import (
    HedgeAssignment,
    _authorized,
    _instant,
    _tracking_id,
    review_hedge,
)


class Feed(Protocol):
    def version(self) -> int: ...
    def read(
        self, as_of: str, previous_ref: dict | None, previous_as_of: str | None
    ) -> dict: ...
    def fence(self) -> ContextManager: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS hedge_waits(
    tracking_id TEXT PRIMARY KEY, scope_hash TEXT NOT NULL, version_id TEXT NOT NULL,
    as_of TEXT NOT NULL, ref_json TEXT NOT NULL, follow_up TEXT NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('waiting','settling','delivered')),
    action TEXT NOT NULL, deadline INTEGER NOT NULL,
    command_id TEXT UNIQUE, receipt_id TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS hedge_deliveries(
    command_id TEXT PRIMARY KEY, tracking_id TEXT UNIQUE NOT NULL,
    version_id TEXT NOT NULL, action TEXT NOT NULL, receipt_id TEXT UNIQUE NOT NULL
);
"""
_DENIED = (ValueError, TypeError, KeyError, OSError, sqlite3.Error)


def _scope(grant, tracking):
    return fingerprint(
        [
            tracking,
            grant.order.subject,
            grant.revision,
            grant.desk,
            grant.book,
            grant.security_id,
            grant.currency,
            grant.cutoff,
            grant.original_id,
            grant.publisher,
            grant.synthetic,
        ]
    )


def _result(row):
    return {
        k: row[k]
        for k in (
            "tracking_id",
            "version_id",
            "phase",
            "action",
            "follow_up",
            "receipt_id",
            "deadline",
        )
    }


def _confirm(db, row):
    """Read the actual inbox. Never re-dispatch an unacknowledged command."""
    key = row["tracking_id"]
    command = fingerprint([key, row["version_id"], row["action"]])
    receipt = fingerprint(["hedge-inbox", command])
    item = db.execute(
        "SELECT command_id,version_id,action,receipt_id FROM hedge_deliveries WHERE tracking_id=?",
        (key,),
    ).fetchone()
    if row["command_id"] != command or row["receipt_id"] != (
        receipt if row["phase"] == "delivered" else None
    ):
        raise ValueError("inconsistent checkpoint")
    if item is None and row["phase"] == "settling":
        return _result(row)
    if not item or tuple(item) != (command, row["version_id"], row["action"], receipt):
        raise ValueError("inconsistent work receipt")
    if row["phase"] == "settling":
        db.execute(
            "UPDATE hedge_waits SET phase='delivered',receipt_id=? WHERE tracking_id=?",
            (receipt, key),
        )
    return dict(_result(row), phase="delivered", receipt_id=receipt)


@dataclass(frozen=True)
class HedgeDesk:
    """One trusted host binding per worker/session. Session IDs never enter SQLite."""

    db: Path
    session_id: str
    resolve: Callable[[], HedgeAssignment | None]
    authority_fence: Callable[[], ContextManager]
    feed: Feed
    clock: Callable[[], float] = time

    def __post_init__(self):
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError("authenticated session or worker required")
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript(_SCHEMA)

    def _grant(self, tracking):
        grant = self.resolve()
        if (
            not _authorized(grant)
            or grant.order_id is None
            or (tracking is not None and _tracking_id(grant) != tracking)
        ):
            raise PermissionError("missing or reassigned case")
        return grant

    @contextmanager
    def _locked(self, tracking):
        # Always acquire directory, publication and work locks in this order.
        # All three use distinct files. Never hold a lock while waiting or calling a model.
        before = self._grant(tracking)
        with self.authority_fence(), self.feed.fence(), closing(
            sqlite3.connect(self.db)
        ) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            grant = self._grant(tracking)
            key = _tracking_id(grant)
            if grant != before:
                raise PermissionError("authority changed before the fence")
            row = db.execute(
                "SELECT * FROM hedge_waits WHERE tracking_id=?", (key,)
            ).fetchone()
            if row and (
                row["scope_hash"] != _scope(grant, key)
                or _instant(grant.as_of) < _instant(row["as_of"])
            ):
                raise PermissionError("scope or clock changed")
            yield db, grant, row
            if self._grant(key) != grant:
                raise PermissionError("authority changed before commit")

    def _advance(self, tracking, deadline):
        with self._locked(tracking) as (db, grant, row):
            if row is None and deadline is None:
                raise PermissionError("no enrolled work")
            if row:
                deadline = row["deadline"]
            ref = json.loads(row["ref_json"]) if row else None
            prior = row["as_of"] if row else None
            if row and row["phase"] != "waiting":
                # A historical receipt is never used as the current risk report.
                self.feed.read(grant.as_of, ref, prior)
                return _confirm(db, row)
            now = self.clock()
            if (
                row
                and now < deadline
                and self.feed.version() == ref["document_version"]
                and prior == grant.as_of
            ):
                return _result(row)

            review = review_hedge(
                resolve=lambda: grant if self.resolve() == grant else None,
                read=lambda: self.feed.read(grant.as_of, ref, prior),
            )
            if review["status"] != "reviewed" or review["tracking_id"] != _tracking_id(
                grant
            ):
                raise PermissionError("unverified assignment")
            key, version = review["tracking_id"], review["version_id"]
            action = review["current_action"]
            if action == "await_reconciliation" and now >= deadline:
                action = "manual_review"
            waiting = action == "await_reconciliation"
            command = None if waiting else fingerprint([key, version, action])
            record = dict(
                tracking_id=key,
                scope_hash=_scope(grant, key),
                version_id=version,
                as_of=grant.as_of,
                ref_json=json.dumps(review["fact"]["ref"], sort_keys=True),
                follow_up=review["follow_up"],
                phase="waiting" if waiting else "settling",
                action=action,
                deadline=deadline,
                command_id=command,
                receipt_id=None,
            )
            db.execute(
                """
                INSERT INTO hedge_waits VALUES (
                    :tracking_id,:scope_hash,:version_id,:as_of,:ref_json,:follow_up,
                    :phase,:action,:deadline,:command_id,:receipt_id)
                ON CONFLICT(tracking_id) DO UPDATE SET
                    version_id=excluded.version_id,as_of=excluded.as_of,ref_json=excluded.ref_json,
                    follow_up=excluded.follow_up,phase=excluded.phase,action=excluded.action,
                    command_id=excluded.command_id
                """,
                record,
            )
            if not waiting:
                # One atomic local commit. The separate receipt read may be interrupted.
                db.execute(
                    "INSERT INTO hedge_deliveries VALUES (?,?,?,?,?)",
                    (
                        command,
                        key,
                        version,
                        action,
                        fingerprint(["hedge-inbox", command]),
                    ),
                )
            return _result(record)

    def _run(self, tracking, deadline=None):
        try:
            result = self._advance(tracking, deadline)
            if result["phase"] == "settling":
                return self._advance(result["tracking_id"], None)
            return result
        except _DENIED:
            # Never turn a failed operation or response into an assertion of non-delivery.
            return {"phase": "blocked"}

    def start(self, *, deadline: int) -> dict:
        """An immutable, host-issued UTC epoch deadline for this investigation."""
        if type(deadline) is not int or not 0 < deadline < 2**63:
            return {"phase": "blocked"}
        return self._run(None, deadline)

    def wake(self, tracking_id: str) -> dict:
        """Notification contents cannot select a source, a command or a receipt."""
        if type(tracking_id) is not str or not tracking_id:
            return {"phase": "blocked"}
        return self._run(tracking_id)

    def recover(self) -> dict:
        """Look up existing work from a new authenticated assignment alone.

        Unlike start(), this never enrolls a ticket or supplies a new deadline.
        """
        return self._run(None)

    async def wait(
        self,
        tracking_id: str,
        *,
        changed: asyncio.Event | None = None,
        poll_seconds: float = 30.0,
    ) -> dict:
        """Catch up on restart, then await a hint, a missed notification or a timeout."""
        if not math.isfinite(poll_seconds) or poll_seconds <= 0:
            raise ValueError("positive finite poll interval required")
        while True:
            if changed is not None:
                changed.clear()
            result = await asyncio.to_thread(self.wake, tracking_id)
            if result["phase"] != "waiting":
                return result
            delay = min(poll_seconds, max(0, result["deadline"] - self.clock()))
            if changed is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(changed.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

    def reader_grant(self, tracking_id: str) -> dict | None:
        """Rebind one live session to the last reviewed publication, never old chat."""
        if type(tracking_id) is not str or not tracking_id:
            return None
        try:
            with self._locked(tracking_id) as (_, grant, row):
                if not row or row["phase"] == "settling":
                    return None
                ref = json.loads(row["ref_json"])
                if self.feed.version() != ref["document_version"]:
                    return None
                return dict(
                    subject=grant.order.subject,
                    session_id=self.session_id,
                    tracking_id=tracking_id,
                    case_id=grant.case_id,
                    order_id=grant.order_id,
                    as_of=row["as_of"],
                    ref=ref,
                    revision=grant.revision,
                    expires=grant.expires,
                    synthetic=grant.synthetic,
                )
        except _DENIED:
            return None
