"""Closed-loop checks for the local actor binding. No provider or evaluation data."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import sqlite3

import pytest

from riskagent_backend.orchestration.alert_host import Review
from riskagent_backend.services import alert_dialogue
from riskagent_backend.services.alert_outcome import matches_order
from riskagent_backend.services.reviewed_alerts import Operator
from tests.unit.test_scoped_events import fixture


@pytest.fixture
def committed(tmp_path, monkeypatch):
    directory, source, task = fixture(tmp_path)
    session, ticket = source["auth"], source["ticket"]
    operator = Operator("risk-controller", session.desks, session.expires, b"r" * 32)
    source["auth"] = replace(session, operators=(operator,))
    host = directory.bind(task)
    host.review = lambda app: Review(app["digest"], True, operator.credential)
    saved = {}

    def save(alert, **kwargs):
        saved[alert["alert_id"]] = alert
        return False

    monkeypatch.setattr(alert_dialogue.alerts_repository, "save_alert_once", save)
    monkeypatch.setattr(alert_dialogue.alerts_repository, "get_alert_by_id", saved.get)
    final = host.execute(task, ticket.step_id, {})
    result = dict(final_output=final, receipts=[final.pop("receipt")], status="completed")
    args = host.path, ticket, session.instruction
    assert matches_order(*args, result, "executed")
    return args, result


def test_approval_without_receipt_needs_actor(committed):
    args, result = committed
    missing = dict(result, receipts=[])
    assert matches_order(*args, missing, "approval_recorded")
    assert not matches_order(*args, missing, "executed")
    with closing(sqlite3.connect(args[0])) as db, db:
        db.execute("DELETE FROM review_actors")
    assert not matches_order(*args, missing, "approval_recorded")
    assert not matches_order(*args, result, "executed")


@pytest.mark.parametrize("field,value", [
    ("actor", "analyst"), ("actor", " "), ("actor", " actor"),
    ("role", "owner"), ("assignment_id", "A" * 64), ("assignment_id", "a" * 63),
    ("command_id", "other"), ("digest", "b" * 64),
])
def test_actor_record_is_bound_to_original_vote(committed, field, value):
    args, result = committed
    with closing(sqlite3.connect(args[0])) as db, db:
        db.execute(f"UPDATE review_actors SET {field}=?", (value,))
    assert not matches_order(*args, result, "executed")
    assert not matches_order(*args, dict(result, receipts=[]), "approval_recorded")


def test_displayed_actor_and_history_cannot_replace_ledger_identity(committed):
    args, result = committed
    for locations in (("input",), (1,), (2,), ("input", 1, 2)):
        altered = deepcopy(result)
        wire = altered["receipts"][0]
        for location in locations:
            if location == "input":
                wire["inputs"]["approval"]["actor"] = "different-reviewer"
            else:
                wire["approval_trace"]["history"][location]["actor"] = "different-reviewer"
        assert not matches_order(*args, altered, "executed")
        assert not matches_order(*args, altered, "approval_recorded")
