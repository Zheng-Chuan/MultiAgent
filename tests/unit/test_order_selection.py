"""Independent lifecycle contracts. Invented labels and dates only."""

from dataclasses import replace
from itertools import permutations
from types import SimpleNamespace

import pytest

from riskagent_backend.orchestration.order_selection import narrow, compatible
from riskagent_backend.orchestration.alert_host import Review
from tests.unit.test_authenticated_inbox import inbox
from tests.unit.test_scoped_events import fixture


def alternate(t, event, code, day="2024-02-29"):
    return (replace(t, task_id="other", business_date=day),
            replace(event, desk=code, task_id="other", as_of=day, event_id="other"))


@pytest.mark.parametrize("instruction", [
    "2024年2月29日的业务请核对", "desk: east", "EAST交易台", "2024/02/29 EAST", "交易台是ＥＡＳＴ",
])
def test_unique_intersection_independent_of_order(tmp_path, instruction):
    _, state, _ = fixture(tmp_path)
    a, first = state["ticket"], state["events"][0]
    b, second = alternate(a, first, "EAST")
    for orders in permutations([a,b]):
        for events in permutations([first, second]):
            assert narrow(instruction, orders, SimpleNamespace(events=events)) == (b,)


@pytest.mark.parametrize("text", [
    "2023-02-29", "2024-03-02", "2024-02-29 EQ", "2025-02-01 或 2024-02-29",
    "WEST交易台", "最近的 EAST", "desk = EAST-2", "EAST / EQ", "EAST 和 EQ交易台",
    "2024/2/29 至 2025-02-01", "2024年2月", "EAST 03/11",
])
def test_ambiguous_or_wrong_scope_never_selects_one(tmp_path, text):
    _, state, _ = fixture(tmp_path)
    a, first = state["ticket"], state["events"][0]
    b, second = alternate(a, first, "EAST")
    assert not narrow(text, (a,b), SimpleNamespace(events=(first, second)))


def test_ambiguity_cannot_vanish_by_filtering_out_invalid_data(tmp_path):
    _, state, _ = fixture(tmp_path)
    a, first = state["ticket"], state["events"][0]
    b, second = alternate(a, first, "EQ", a.business_date)
    view = SimpleNamespace(events=(first, replace(second, revoked=True)))
    assert len(narrow("EQ", (a,b), view)) == 2
    assert not narrow("EQ", (a,b), SimpleNamespace(events=(first,)))
    assert not narrow("EQ", (a,b), SimpleNamespace(events=(first,second,second)))
    assert not compatible("WEST交易台", "EQ", a.business_date, {"EQ"})
    assert not compatible("2024年2月29日", "EQ", a.business_date, {"EQ"})


def test_discovery_checks_entire_observation(tmp_path):
    adapter, state, candidates, _ = inbox(tmp_path)
    text = "请登记警报，交易台为 EAST"
    a, first = candidates[0], state["events"][0]
    b, second = alternate(a, first, "EAST")
    candidates.append(b)
    adapter.source.observe_inbox = lambda *_: SimpleNamespace(tickets=tuple(candidates),
                                                              events=(first,second))
    adapter = replace(adapter, authenticate=lambda *_: replace(state["auth"], instruction=text))
    assignments = {}
    def claim(subject, owner, request, *, selected, observed):
        assert len(observed.events) == 2
        assignments[request] = selected
        return selected
    adapter.source.bind_inbox = claim
    adapter.source.resolve = lambda subject, req: assignments.get(req)
    assert adapter._discover(text) == b


def test_pending_scope_is_stable_under_login_but_not_entitlement_change(tmp_path):
    directory, state, task = fixture(tmp_path)
    directory = replace(directory, review=lambda _: None)
    step = state["ticket"].step_id
    original = directory.bind(task).execute(task, step, {})
    assert original["decision"] == "awaiting_approval"
    text = "请恢复这笔待审预警并写入"
    state["auth"] = replace(state["auth"], instruction=text, expires=state["auth"].expires+1800)
    task["payload"]["content"] = text
    assert directory.bind(task).pending_step(task) == step
    state["auth"] = replace(state["auth"], desks=frozenset({"EQ"}))
    assert directory.bind(task) is None


def test_revoke_and_regrant_during_review_invalidates_original_command(tmp_path):
    adapter, state, _, _ = inbox(tmp_path)
    text = "请立即创建警报"
    state["auth"] = replace(state["auth"], instruction=text)
    version = [11]
    adapter.source.access = lambda *_: (version[0], False)
    def vote(app):
        version[0] += 2
        return Review(app["digest"], True, b"credential-not-dispatched")
    adapter = replace(adapter, review=vote)
    t = adapter._discover(text)
    task=dict(task_id=t.task_id, session_id=t.owner, payload=dict(content=text))
    host = adapter._directory(t).bind(task)
    assert host.execute(task, t.step_id,{})["decision"] == "revoked"
    assert host.execute(task, t.step_id,{})["decision"] == "denied"
