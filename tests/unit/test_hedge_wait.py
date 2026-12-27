"""No broker or model. Exercise real SQLite transitions against a controlled feed."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from copy import deepcopy
from dataclasses import replace
from threading import Barrier

import pytest

from riskagent_backend.orchestration.hedge_wait import HedgeDesk
from . import test_hedge_review as fixtures
from .test_hedge_review import stamp

grant, fact, assigned_split = fixtures.grant, fixtures.fact, fixtures.assigned_split
BLOCKED = {"phase": "blocked"}


class Feed:
    fence = staticmethod(nullcontext)
    now = 100

    def __init__(self, binding, observation):
        self.binding = binding
        self.observation = deepcopy(observation)
        self.observation["split"]["state"] = "stale_report"
        self.observation.update(current=None, current_status="unknown")
        self.complete = deepcopy(observation)
        self.complete["ref"].update(document_version=3, content_hash="e" * 64)
        self.reads = []

    def read(self, as_of, previous_ref, previous_as_of):
        assert as_of == self.binding.as_of
        self.reads.append((previous_ref, previous_as_of))
        return deepcopy(self.observation)

    def version(self):
        return self.observation["ref"]["document_version"]

    def publish(self):
        self.binding = replace(self.binding, as_of=stamp("15:35"))
        self.observation = self.complete
        self.observation["as_of"] = self.binding.as_of


@pytest.fixture
def desk(tmp_path, assigned_split):
    feed = Feed(*assigned_split)
    return HedgeDesk(
        tmp_path / "work.db",
        "browser-A",
        lambda: feed.binding,
        nullcontext,
        feed,
        clock=lambda: feed.now,
    )


def counts(desk):
    with closing(sqlite3.connect(desk.db)) as db:
        return db.execute(
            "SELECT (SELECT count(*) FROM hedge_waits), (SELECT count(*) FROM hedge_deliveries)"
        ).fetchone()


def test_new_authenticated_session_resumes_same_scope_and_evidence(desk):
    first = desk.start(deadline=200)
    key = first["tracking_id"]
    assert first["phase"] == "waiting" and first["action"] == "await_reconciliation"
    assert not first["receipt_id"] and counts(desk) == (1, 0)
    old = desk.reader_grant(key)
    other = replace(desk, session_id="browser-B")
    assert other.reader_grant(key) == dict(old, session_id=other.session_id)
    desk.feed.publish()
    assert other.reader_grant(key) is None
    result = other.wake(key)
    assert result["phase"] == "delivered" and result["action"] == "record_within_limit"
    assert result["tracking_id"] == key and first["version_id"] != result["version_id"]
    assert desk.feed.reads[-2] == (old["ref"], old["as_of"])
    assert other.reader_grant(key)["ref"]["document_version"] == 3
    assert counts(desk) == (1, 1)
    for session in (desk.session_id, other.session_id):
        assert session.encode() not in desk.db.read_bytes()


def test_unenrolled_and_wrong_tracking_cannot_create_or_read(desk):
    with pytest.raises(ValueError):
        replace(desk, session_id="   ")
    assert desk.wake("not-assigned") == BLOCKED
    assert counts(desk) == (0, 0)
    key = desk.start(deadline=200)["tracking_id"]
    for bad in (None, "", key + "x", {"tracking_id": key}):
        assert desk.reader_grant(bad) is None
        assert desk.wake(bad) == BLOCKED
    assert counts(desk) == (1, 0)


def test_recovery_uses_only_the_new_assignment_and_cannot_enroll(desk):
    assert desk.recover() == BLOCKED and counts(desk) == (0, 0)
    initial = desk.start(deadline=200)
    other = replace(desk, session_id="browser-after-restart")
    assert other.recover() == initial
    assignment = desk.feed.binding
    desk.feed.binding = replace(assignment, order_id="other-order")
    assert other.recover() == BLOCKED
    desk.feed.binding = replace(assignment, revision="rereleased")
    assert other.recover() == BLOCKED
    assert counts(desk) == (1, 0)


def test_duplicate_wakes_race_to_one_receipt(desk):
    key = desk.start(deadline=200)["tracking_id"]
    desk.feed.publish()
    barrier = Barrier(6, timeout=10)

    def resume(_):
        barrier.wait()
        return desk.wake(key)

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(resume, range(6)))
    assert results[0]["phase"] == "delivered" and results[0]["receipt_id"]
    assert all(r == results[0] for r in results)
    assert desk.start(deadline=900) == results[0]
    assert counts(desk) == (1, 1)


def test_denied_reassigned_or_regressed_resume_never_uses_old_access(desk):
    key = desk.start(deadline=200)["tracking_id"]
    original = desk.feed.binding
    for bad in (
        None,
        replace(original, expires=1),
        replace(original, order_id="another"),
        replace(original, revision="regranted"),
        replace(original, as_of=stamp("15:29")),
        replace(original, book="different"),
        replace(original, order=replace(original.order, subject="another")),
    ):
        session = replace(desk, session_id="other", resolve=lambda: bad)
        assert session.wake(key) == BLOCKED
        assert session.reader_grant(key) is None
    assert counts(desk) == (1, 0)


def test_revocation_before_commit_rolls_back_inbox_and_checkpoint(desk, monkeypatch):
    first = desk.start(deadline=200)
    desk.feed.publish()
    connect = sqlite3.connect

    def revoke(sql):
        if "INSERT INTO hedge_deliveries" in sql:
            desk.feed.binding = None

    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(revoke)
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)
    assert desk.wake(first["tracking_id"]) == BLOCKED
    assert desk.feed.binding is None and counts(desk) == (1, 0)
    with closing(connect(desk.db)) as db:
        assert db.execute("SELECT phase,version_id FROM hedge_waits").fetchone() == (
            "waiting",
            first["version_id"],
        )


def test_fixed_deadline_uses_scheduler_time_and_does_not_reset_on_reconnect(desk):
    initial = desk.start(deadline=200)
    key = initial["tracking_id"]
    reads = list(desk.feed.reads)
    desk.feed.now = 199
    assert desk.start(deadline=999) == desk.wake(key) == initial
    assert desk.feed.reads == reads
    desk.feed.now = 200
    result = desk.wake(key)
    assert result["action"] == "manual_review" and result["deadline"] == 200
    assert result["phase"] == "delivered" and result["receipt_id"]
    desk.feed.publish()
    assert desk.wake(key) == result
    assert desk.reader_grant(key) is None
    assert counts(desk) == (1, 1)


@pytest.mark.parametrize("invalid", [False, 0, -1, 1.5, 2**63])
def test_invalid_deadline_cannot_enroll(desk, invalid):
    assert desk.start(deadline=invalid) == BLOCKED
    assert counts(desk) == (0, 0)


def _lost_ack(desk):
    key = desk.start(deadline=200)["tracking_id"]
    desk.feed.publish()
    pending = desk._advance(key, None)  # stop between the two transactions
    assert pending["phase"] == "settling" and pending["receipt_id"] is None
    assert desk.reader_grant(key) is None
    return pending


def test_missing_ack_only_reconciles_an_actual_matching_item(desk):
    pending = _lost_ack(desk)
    key = pending["tracking_id"]
    with closing(sqlite3.connect(desk.db)) as db:
        item = db.execute("SELECT * FROM hedge_deliveries").fetchone()
        with db:
            db.execute("DELETE FROM hedge_deliveries")
        assert desk.wake(key) == pending
        assert counts(desk) == (1, 0)
        with db:
            db.execute("INSERT INTO hedge_deliveries VALUES(?,?,?,?,?)", item)
        result = desk.wake(key)
        assert result == dict(pending, phase="delivered", receipt_id=item[-1])
        with db:
            db.execute("UPDATE hedge_deliveries SET receipt_id='different'")
        assert desk.wake(key) == BLOCKED
        assert counts(desk) == (1, 1)


@pytest.mark.parametrize("column", ["command_id", "receipt_id"])
def test_missing_item_does_not_mask_inconsistent_checkpoint(desk, column):
    key = _lost_ack(desk)["tracking_id"]
    with closing(sqlite3.connect(desk.db)) as db, db:
        db.execute("DELETE FROM hedge_deliveries")
        db.execute(f"UPDATE hedge_waits SET {column}='forged'")
    assert desk.wake(key) == BLOCKED
    assert counts(desk) == (1, 0)


@pytest.mark.parametrize("notify", [True, False])
def test_wait_handles_event_or_lost_hint_without_holding_sqlite(desk, notify):
    key = desk.start(deadline=200)["tracking_id"]

    async def run():
        parked = asyncio.Event()

        class Signal(asyncio.Event):
            async def wait(self):
                parked.set()
                return await super().wait()

        signal = Signal()
        task = asyncio.create_task(
            desk.wait(key, changed=signal, poll_seconds=30 if notify else 0.05)
        )
        await asyncio.wait_for(parked.wait(), timeout=5)
        with closing(sqlite3.connect(desk.db, timeout=0.2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            desk.feed.publish()
        if notify:
            signal.set()
        return await asyncio.wait_for(task, timeout=5)

    assert asyncio.run(run())["phase"] == "delivered"
    assert counts(desk) == (1, 1)
