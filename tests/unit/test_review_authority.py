"""Directory-integrated approval. Synthetic identities, no model calls."""
from contextlib import closing
from dataclasses import replace
import sqlite3
import time

import pytest

from riskagent_backend.orchestration.alert_host import Review
from riskagent_backend.services import alert_dialogue
from riskagent_backend.services.alert_goal import instruction_scope
from riskagent_backend.services.review_authority import Appointment, select_reviewer
from riskagent_backend.services.reviewed_alerts import Operator
from tests.unit.test_scoped_events import fixture

REQUEST = "请把警报送值班主管审核。获批后由你登记。"


def setup_review(tmp_path, monkeypatch, text=REQUEST):
    directory, state, task = fixture(tmp_path, text)
    auth = state["auth"]
    appt = Appointment("directory", "officer", task["task_id"], "EQ", "desk_supervisor",
                       7, int(time.time())-30, auth.expires, False)
    operator = Operator("officer", frozenset({"EQ"}), auth.expires, b"k"*32, appt)
    state["auth"] = replace(auth, review_issuer="directory", operators=(operator,))
    saved = {}
    monkeypatch.setattr(alert_dialogue.alerts_repository, "save_alert_once",
                        lambda a, **kwargs: saved.update({a["alert_id"]: a}) or False)
    monkeypatch.setattr(alert_dialogue.alerts_repository, "get_alert_by_id", saved.get)
    with instruction_scope(text, "write"):
        host = directory.bind(task)
        assert host is not None

    def run(goal="write"):
        with instruction_scope(task["payload"]["content"], goal):
            return host.execute(task, state["ticket"].step_id, {})

    return state, task, operator, host, saved, run


def vote(app, operator, approved=True):
    return Review(app["digest"], approved, operator.credential, app["assignment_id"])


@pytest.mark.parametrize("change", [
    {"issuer": "foreign"}, {"version": 0}, {"version": True}, {"subject": "another"},
    {"desk": "FX"}, {"starts": 2**40}, {"expires": 1}, {"revoked": True},
    {"revoked": 0}, {"role": "desk_reviewer"}, {"role": "unknown"}, {"task_id": "other"},
])
def test_operator_must_have_current_exact_appointment(tmp_path, monkeypatch, change):
    state, task, op, host, saved, run = setup_review(tmp_path, monkeypatch)
    task["payload"]["review_authority"] = {"role": "desk_supervisor", "approved": True}
    bad = replace(op, appointment=replace(op.appointment, **change))
    state["auth"] = replace(state["auth"], operators=(bad,))
    host.review = lambda _: pytest.fail("ineligible reviewer contacted")
    assert run()["decision"] == "rejected" and not saved


@pytest.mark.parametrize("mode", ["missing", "self", "shared", "duplicate", "unknown", "external"])
def test_no_authority_from_role_words_or_ambiguous_directory(tmp_path, monkeypatch, mode):
    text = REQUEST if mode != "external" else "请交客户主管批准后再登记警报。"
    state, _, op, host, saved, run = setup_review(tmp_path, monkeypatch, text)
    auth = state["auth"]
    if mode == "missing":
        auth = replace(auth, operators=(replace(op, appointment=None),), review_issuer=None)
    if mode == "self":
        auth = replace(auth, operators=(replace(op, subject=auth.subject,
                       appointment=replace(op.appointment, subject=auth.subject)),))
    if mode == "shared":
        auth = replace(auth, operators=(op, replace(op, subject=auth.subject, appointment=None)))
    if mode == "duplicate":
        other = replace(op, subject="second", credential=b"m"*32,
                        appointment=replace(op.appointment, subject="second"))
        auth = replace(auth, operators=(op, other))
    if mode == "unknown":
        auth = replace(auth, review_issuer=None)
    state["auth"] = auth
    host.review = lambda _: pytest.fail("ambiguous authority")
    assert run()["decision"] == "rejected" and not saved


@pytest.mark.parametrize("mode", [
    "withdraw", "rotate", "downgrade", "substitute", "version", "expiry",
    "credential", "binding", "command", "denial",
])
def test_vote_is_bound_to_actor_and_live_directory(tmp_path, monkeypatch, mode):
    state, _, op, host, saved, run = setup_review(tmp_path, monkeypatch)
    calls = []

    def review(app):
        calls.append(app["command_id"])
        current = op
        if mode == "rotate":
            current = replace(op, credential=b"n"*32)
        if mode == "substitute":
            current = replace(op, subject="replacement",
                              appointment=replace(op.appointment, subject="replacement"))
        mutations = {"withdraw": {"revoked": True}, "downgrade": {"role": "desk_reviewer"},
                     "version": {"version": 8}, "expiry": {"expires": 1}}
        if mode in mutations:
            current = replace(op, appointment=replace(op.appointment, **mutations[mode]))
        state["auth"] = replace(state["auth"], operators=(current,))
        answer = vote(app, op, mode != "denial")
        if mode == "credential":
            return replace(answer, credential=b"o"*32)
        if mode == "binding":
            return replace(answer, assignment_id="0"*64)
        if mode == "command":
            return replace(answer, digest="wrong")
        return answer

    host.review = review
    assert run()["decision"] == "rejected"
    assert run()["decision"] == "stale_or_replayed"
    assert not saved and len(calls) == 1


@pytest.mark.parametrize("role", ["desk_reviewer", "desk_supervisor"])
def test_commit_and_readback_do_not_publish_directory_secrets(tmp_path, monkeypatch, role):
    state, _, op, host, saved, run = setup_review(tmp_path, monkeypatch, "请立即写入告警。")
    op = replace(op, appointment=replace(op.appointment, role=role))
    state["auth"] = replace(state["auth"], operators=(op,))

    def review(app):
        assert "officer" not in repr(app["review_authority"])
        assert "credential" not in repr(app) and "approved" not in app["review_authority"]
        return vote(app, op)

    host.review = review
    final = run()
    assert final["decision"] == "completed" and len(saved) == 1
    assert "assignment_id" not in final and "review_authority" not in final
    with closing(sqlite3.connect(host.path)) as db:
        actor, recorded, ident = db.execute("SELECT actor,role,assignment_id FROM review_actors").fetchone()
        assert actor == op.subject and recorded == role and len(ident) == 64
        assert op.credential.decode() not in "".join(db.iterdump())


def test_resume_cannot_drop_supervisor_when_instruction_is_shortened(tmp_path, monkeypatch):
    state, _, op, _, _, _ = setup_review(tmp_path, monkeypatch)
    ordinary = replace(op, appointment=replace(op.appointment, role="desk_reviewer"))
    session = replace(state["auth"], instruction="请续办原单。", operators=(ordinary,))
    packet = dict(task_id="job", original_request=REQUEST, alert={"desk":"EQ"})
    with pytest.raises(PermissionError):
        select_reviewer(session, packet)
