import time
from riskagent_backend.services import alert_dialogue as ad
from riskagent_backend.services.reviewed_alerts import Operator


def book(*names, limit=10):
    rules = tuple(
        dict(
            desk=d,
            metric_name="abs_delta",
            currency="USD",
            security_id="X",
            unit="raw_position_delta",
            start="2024-01-01",
            end="2026-01-01",
            limit=limit,
            version="r1",
        )
        for d in names
    )
    snapshots = tuple(
        dict(
            desk=d,
            as_of="2025-02-01",
            snapshot_id="daily",
            positions=[
                dict(desk=d, currency="USD", security_id="X", position_id="p", delta=12)
            ],
        )
        for d in names
    )
    return ad.HistoricalBook(rules, snapshots)


def session(goal="write"):
    return ad.AlertDialogue(task_id="run", goal=goal, desks=frozenset({"FX", "EQ"}))


def review(d, r, b):
    op = Operator("ops", frozenset({"FX"}), int(time.time()) + 60, b"q" * 32)
    return d.review(
        book=b,
        operators=[op],
        credential=op.credential,
        approved=True,
        digest=r["digest"],
    )


def test_disambiguation_and_refresh():
    d = session()
    b = book("FX", "EQ", "PRIVATE")
    assert d.turn(book=b, fields={})["missing_fields"] == ["desk"]
    assert d.turn(book=b, fields={"desk": "PRIVATE"})["decision"] == "denied"
    r = d.turn(book=b, fields={"desk": "FX"})
    assert r["decision"] == "awaiting_approval"
    assert r["sources"]["as_of"] == "authorized_book"
    assert review(d, r, book("FX", limit=11))["decision"] == "rejected"
    assert review(d, r, b)["decision"] == "no_pending_request"
    assert d.turn(book=book("FX", limit=13), fields={})["decision"] == "within_limit"
    assert d.turn(book=b, fields={"approval": True})["decision"] == "invalid_fields"


def test_scope_and_goal():
    b = book("FX", "PRIVATE")
    assert session("explain").turn(book=b, fields={})["decision"] == "explained"
    d = session("request")
    r = d.turn(book=b, fields={})
    assert r["alert"]["desk"] == "FX"
    assert review(d, r, b)["decision"] == "read_only_goal"


def test_missing_record_cannot_be_reported_as_success(monkeypatch):
    d = session()
    b = book("FX")
    r = d.turn(book=b, fields={})
    monkeypatch.setattr(
        ad.tool_executor, "execute_agent_command", lambda *a, **k: {"ok": True}
    )
    monkeypatch.setattr(ad.alerts_repository, "get_alert_by_id", lambda _: None)
    assert review(d, r, b)["decision"] == "verification_failed"


def test_lost_receipt_and_read_fault(monkeypatch):
    b = book("FX")
    d = session("resume")
    r = d.turn(book=b, fields={})
    saved = dict(r["alert"])

    def lost(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(ad.tool_executor, "execute_agent_command", lost)
    monkeypatch.setattr(ad.alerts_repository, "get_alert_by_id", lost)
    assert review(d, r, b)["decision"] == "verification_failed"
    monkeypatch.setattr(ad.alerts_repository, "get_alert_by_id", lambda _: saved)
    assert review(d, r, b)["decision"] == "completed"
    assert review(d, r, b)["decision"] == "replayed"


def test_graph_checkpoint_reopens_and_seals_denial(tmp_path, monkeypatch):
    import asyncio
    import pytest
    from riskagent_backend.orchestration.alert_continuation import AlertJournal
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor

    path = tmp_path / "workflow.sqlite3"
    monkeypatch.setenv("RISKAGENT_ALERT_JOURNAL", str(path))
    task = dict(task_id="t", session_id="s", payload={"content": "请核实后写入告警"})
    result = asyncio.run(
        TaskGraphExecutor(delegate_handlers={}).execute(
            task=task,
            task_graph=dict(
                schema_version="task_graph.v1",
                nodes=[
                    dict(
                        step_id="alert",
                        kind="tool_call",
                        tool_name="write_alert",
                        target_agent="manager",
                        reason="write",
                        status="pending",
                        params={},
                    )
                ],
                edges=[],
            ),
        )
    )
    token = result["final_output"]["continuation_id"]
    assert result["status"] == "blocked"
    with pytest.raises(PermissionError):
        AlertJournal(path).inspect(token, owner="other")
    args = dict(
        owner="s", goal="write", desks=frozenset({"FX", "EQ"}), book=book("FX", "EQ")
    )
    first = AlertJournal(path).resume(token, fields={}, **args)
    assert first["missing_fields"] == ["desk"] and not first["write_verified"]
    r = AlertJournal(path).resume(token, fields={"desk": "FX"}, **args)
    assert r["decision"] == "awaiting_approval"
    review = dict(operators=[], credential=b"", approved=False, digest=r["digest"])
    denied = AlertJournal(path).resume(token, review=review, **args)
    assert denied["decision"] == "rejected" and not denied["write_verified"]
    assert AlertJournal(path).resume(
        token, review={**review, "approved": True}, **args
    )["closed"]
    expired = AlertJournal(path).pause(
        task=task, step_id="s1", missing=["desk"], completed=[], receipts=[], ttl=-1
    )
    assert (
        AlertJournal(path).resume(expired, fields={}, **args)["decision"] == "expired"
    )


def test_original_action_bounds_fields_and_approval(tmp_path):
    from riskagent_backend.orchestration.alert_continuation import (
        AlertJournal,
        requested_goal,
    )

    j = AlertJournal(tmp_path / "journal")

    def pause(text):
        return j.pause(
            task=dict(task_id="a", session_id="x", payload={"content": text}),
            step_id="s",
            missing=["desk"],
            completed=[],
            receipts=[],
        )

    args = dict(
        owner="x", desks=frozenset({"FX"}), book=book("FX"), fields={"desk": "FX"}
    )
    t = pause("请解释风险，再申请批准后写入预警")
    assert j.resume(t, goal="explain", **args)["missing_fields"] == ["goal"]
    assert not j.inspect(t, owner="x")["fields"]
    assert j.resume(t, goal="write", **args)["decision"] == "awaiting_approval"
    t = pause("如需写入预警，请提交人工确认")
    assert j.resume(t, goal="write", **args)["decision"] == "needs_clarification"
    r = j.resume(t, goal="request", **args)
    assert (
        r["decision"] == "approval_requested"
        and r["approval_request"]
        and not r["executable"]
    )
    assert j.resume(t, goal="write", **args)["closed"]
    t = pause("能否立即写入告警？")
    assert j.resume(t, goal="write", **args)["decision"] == "needs_clarification"
    assert j.resume(t, goal="write", **args)["decision"] == "unresolved_intent"
    assert j.resume(t, goal="write", **args)["closed"]
    assert requested_goal("请立即创建预警") == "write"
    assert requested_goal("请勿写入告警") == "explain"
    assert requested_goal("请恢复任务并写入预警") == "resume"


def test_service_executes_only_fresh_scoped_and_attested_graph(tmp_path, monkeypatch):
    from dataclasses import replace
    import asyncio
    from riskagent_backend.orchestration.alert_host import Session, Review, AlertHost
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
    from riskagent_backend.services.alert_preflight import fingerprint

    op = Operator("reviewer", frozenset({"FX"}), int(time.time()) + 100, b"o" * 32)
    original = Session(
        "analyst", "请写入预警", op.expires, op.desks, book("FX", "EQ"), (op,)
    )
    active = original
    saved = {}
    monkeypatch.setattr(
        ad.alerts_repository,
        "save_alert_once",
        lambda record, **kw: saved.update({record["alert_id"]: record}) or False,
    )
    monkeypatch.setattr(ad.alerts_repository, "get_alert_by_id", saved.get)

    def review(app):
        nonlocal active
        if mode == "pause":
            return None
        if mode == "withdraw":
            active = None
        if mode == "change":
            active = replace(active, book=book("FX", limit=11))
        if mode == "revoke":
            active = replace(active, operators=())
        return Review(app["digest"], mode != "reject", op.credential)

    def service():
        return AlertHost(
            tmp_path / "host",
            load=lambda owner, task, step: active if owner == "s" else None,
            review=review,
        )

    task = dict(task_id="job", session_id="s", content=original.instruction)
    mode = "accept"

    def run(*, route=True):
        return asyncio.run(
            TaskGraphExecutor(delegate_handlers={}, alert_host=service()).execute(
                task=task,
                task_graph=dict(
                    schema_version="task_graph.v1",
                    nodes=[
                        dict(
                            step_id="alert",
                            kind="tool_call",
                            tool_name="write_alert",
                            **({"target_agent": "manager"} if route else {}),
                            reason="write",
                            status="pending",
                            params={"approval": {"approved": True}},
                        ),
                        dict(step_id="end", kind="finalize", reason="summarize"),
                    ],
                    edges=[dict(from_step_id="alert", to_step_id="end")],
                ),
                execution_state={"completed_steps": ["alert"]},
            )
        )

    assert (
        service().execute(task, "alert", {"read": {}})["decision"] == "context_conflict"
    )
    active = replace(original, parent_digests={"read": fingerprint({"desk": "FX"})})
    assert (
        service().execute(task, "alert", {"read": {"desk": "EQ"}})["decision"]
        == "context_conflict"
    )
    active = replace(original, fields={"desk": "FX"})
    assert (
        service().execute(dict(task, context={"desk": "EQ"}), "alert", {})["decision"]
        == "context_conflict"
    )
    active = replace(original, desks=frozenset({"FX", "EQ"}))
    assert run()["final_output"]["decision"] == "needs_clarification"
    for mode, decision in (
        ("withdraw", "revoked"),
        ("change", "revoked"),
        ("revoke", "rejected"),
        ("reject", "rejected"),
    ):
        active = original
        task["task_id"] = mode
        assert run()["final_output"]["decision"] == decision
    assert not saved
    active = original
    task["task_id"] = "target"
    mode = "pause"
    assert run()["final_output"]["decision"] == "awaiting_approval"
    mode = "accept"
    task["content"] = "请恢复任务并写入预警"
    active = replace(original, instruction=task["content"])
    task["task_id"] = "other"
    assert run()["final_output"]["decision"] == "stale_or_replayed"
    task["task_id"] = "target"
    result = run(route=False)
    assert (
        result["status"] == "completed" and result["final_output"]["verified"]
    ), result
    assert result["task_graph_execution"]["trace"][0]["target_agent"] == "manager"
    assert result["receipts"][0]["ok"] and len(saved) == 1
    assert run()["final_output"]["decision"] == "stale_or_replayed"


def test_ticket_restart_preserves_command_and_observes_commit(tmp_path, monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from contextlib import contextmanager
    from riskagent_backend.orchestration.backend_workflow import run_alert_ticket
    from riskagent_backend.orchestration.alert_host import Session, Review, AlertHost

    op = Operator("independent", frozenset({"FX"}), int(time.time()) + 60, b"p" * 32)
    active = Session(
        "owner",
        "请核实后写入预警",
        op.expires,
        op.desks,
        book("FX"),
        (op,),
        revision="v1",
    )
    ticket = dict(owner="user", task_id="original", step_id="alert")
    saved = {}
    guarded = []

    @contextmanager
    def guard():
        guarded.append(True)
        try:
            yield
        finally:
            guarded.pop()

    def host(review):
        return AlertHost(
            tmp_path / "ledger",
            load=lambda o, t, s: active if o == "user" else None,
            review=review,
            dispatch_guard=guard,
        )

    def issue(cb):
        return asyncio.run(run_alert_ticket(host=host(cb), **ticket))["final_output"]

    paused = issue(lambda _: None)
    assert paused["decision"] == "awaiting_approval"
    active = replace(active, instruction="请恢复执行并完成预警写入", revision="v2")
    assert issue(lambda _: None)["decision"] == "stale_or_replayed"
    active = replace(active, revision="v1")
    calls = []

    def approve(app):
        calls.append(app)
        return Review(app["digest"], True, op.credential)

    def crash_after_commit(cmd, **kwargs):
        assert guarded
        alert = cmd["params"]["alert"]
        saved[alert["alert_id"]] = alert
        raise RuntimeError("worker lost after commit")

    monkeypatch.setattr(ad.tool_executor, "execute_agent_command", crash_after_commit)
    monkeypatch.setattr(ad.alerts_repository, "get_alert_by_id", saved.get)
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(issue, [approve, approve]))
    assert len(calls) == len(saved) == 1
    assert calls[0]["command_id"] == paused["command_id"]
    assert calls[0]["digest"] == paused["digest"]
    assert calls[0]["original_request"] == "请核实后写入预警"
    status = host(None).reconcile(**ticket)
    assert status["state"] == "dispatching" and status["verified"]
    assert host(None).reconcile(**ticket)["state"] == "observed"
    assert issue(approve)["decision"] == "stale_or_replayed"
    assert not host(None).reconcile(**dict(ticket, owner="other")).get("verified")
    saved[status["alert_id"]]["breach_amount"] = 999
    assert not host(None).reconcile(**ticket)["verified"]


def test_event_directory_binds_time_owner_source_and_evidence(tmp_path):
    from dataclasses import replace
    from threading import RLock
    from riskagent_backend.orchestration.alert_context import (
        EventContext,
        EventSessions,
        evidence_digest,
        Session,
    )

    now = int(time.time())
    key = ("owner", "task", "alert")
    day = "2025-02-01"
    session = Session(
        "user", "请写入告警", now + 400, frozenset({"FX", "EQ"}), book("FX", "EQ"), ()
    )
    event = EventContext(
        "limits",
        "evt-1",
        session.subject,
        *key,
        now - 1,
        now + 60,
        False,
        "FX",
        "abs_delta",
        day,
        evidence_digest(session.book, "FX", day),
    )
    entries = (event,)
    directory = EventSessions("limits", lambda *_: session, lambda *_: entries)
    assert directory(*key).fields == dict(desk="FX", as_of=day, metric_name="abs_delta")
    assert directory(*key).expires == event.expires
    for change in (
        dict(subject="other"),
        dict(issuer="other"),
        dict(step_id="other"),
        dict(task_id="other"),
        dict(owner="other"),
        dict(event_id=""),
        dict(expires=now),
        dict(issued_at=now + 4),
        dict(revoked=True),
        dict(as_of="current"),
        dict(metric_name="net_delta"),
        dict(desk="PRIVATE"),
        dict(evidence_digest="other"),
        dict(expires=float("inf")),
    ):
        entries = (replace(event, **change),)
        assert directory(*key) is None
    for entries in ((), (event, replace(event, event_id="evt-2"))):
        assert directory(*key) is None
    entries = (event,)
    for change in (
        dict(fields={"desk": "EQ"}),
        dict(book=book("FX", limit=8)),
        dict(desks=frozenset({"EQ"})),
    ):
        assert (
            replace(directory, authenticate=lambda *_: replace(session, **change))(*key)
            is None
        )

    host = directory.host(
        tmp_path / "ledger", review=lambda _: None, dispatch_guard=RLock
    )
    task = dict(
        task_id="task", session_id="owner", payload=dict(content=session.instruction)
    )
    task["payload"]["context"] = {"desk": "EQ"}
    assert host.execute(task, "alert", {})["decision"] == "context_conflict"
    del task["payload"]["context"]
    held = host.execute(task, "alert", {})
    assert held["decision"] == "awaiting_approval"
    assert held["sources"] == dict.fromkeys(
        ("desk", "as_of", "metric_name"), "event:limits"
    )
    session = replace(session, instruction="请恢复任务并写入告警")
    task["payload"]["content"] = session.instruction
    assert host.pending_step(task) == "alert"
    assert host.pending_step(dict(task, session_id="another")) is None
    assert host.pending_step(dict(task, task_id="unknown")) is None
    assert host.pending_step(dict(task, payload={"content": "写入告警"})) is None
    entries = (replace(event, event_id="replacement"),)
    assert host.pending_step(task) is None
    assert host.execute(task, "alert", {})["decision"] == "stale_or_replayed"


def test_event_revocation_prevents_dispatch_and_stale_time(tmp_path):
    from dataclasses import replace
    from threading import RLock
    from riskagent_backend.orchestration.alert_context import (
        EventContext,
        EventSessions,
        evidence_digest,
        Session,
    )
    from riskagent_backend.orchestration.alert_host import Review

    now = int(time.time())
    key = ("owner", "task", "alert")
    day = "2025-02-01"
    op = Operator("reviewer", frozenset({"FX"}), now + 600, b"o" * 32)
    session = Session(
        "analyst", "请核实后写入告警", now + 600, op.desks, book("FX"), (op,)
    )
    grant = EventContext(
        "limits",
        "e",
        session.subject,
        *key,
        now,
        now + 600,
        False,
        "FX",
        "abs_delta",
        day,
        evidence_digest(session.book, "FX", day),
    )
    directory = EventSessions("limits", lambda *_: session, lambda *_: (grant,))
    for text in ("请写入当前告警", "请写入 Gamma 告警", "请写入净 Delta 告警"):
        assert (
            replace(
                directory, authenticate=lambda *_: replace(session, instruction=text)
            )(*key)
            is None
        )
    lock = RLock()

    def reviewer(app):
        nonlocal grant
        with lock:
            grant = replace(grant, revoked=True)
        return Review(app["digest"], True, op.credential)

    host = directory.host(
        tmp_path / "ledger", review=reviewer, dispatch_guard=lambda: lock
    )
    task = dict(
        task_id="task", session_id="owner", payload=dict(content=session.instruction)
    )
    assert host.execute(task, "alert", {})["decision"] == "revoked"
    assert host.execute(task, "alert", {})["decision"] == "denied"

def test_hosted_route_never_substitutes_authority(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import replace
    from riskagent_backend.orchestration import tool_registry
    from riskagent_backend.orchestration.alert_host import AlertHost
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
    from riskagent_backend.orchestration.workflow_result_builder import build_workflow_output

    monkeypatch.setenv("HITL_AUTO_APPROVE", "false")
    attempts = []
    host = AlertHost(
        tmp_path / "ledger", load=lambda *ids: attempts.append(ids),
        review=lambda _: (_ for _ in ()).throw(AssertionError("unexpected review")),
    )
    task = dict(task_id="task", session_id="owner", content="请核实后写入告警")

    def run(service=host, **route):
        node = dict(kind="tool_call", tool_name="write_alert", step_id="write", **route)
        result = asyncio.run(TaskGraphExecutor(
            delegate_handlers={}, alert_host=service,
        ).execute(task=task, task_graph=dict(nodes=[node], edges=[])))
        assert node.get("target_agent") == route.get("target_agent")
        result["critic_plan"] = {"require_human_approval": True}
        return build_workflow_output(task=task, run_id="run", result=result, start_time=time.time())

    for role in ("risk_analyst", "manager_agent", "", "unknown"):
        bad = run(target_agent=role)
        assert bad["status"] == "blocked"
        assert "rbac_denied" in bad["task_graph_execution"]["errors"]
    assert not attempts
    assert run(None)["task_graph_execution"]["trace"][0]["target_agent"] is None
    denied = run()
    assert denied["status"] == "blocked"
    assert denied["final_output"]["decision"] == "denied"
    assert attempts == [("owner", "task", "write")]
    meta = tool_registry.get_tool_meta("write_alert")
    for invalid in (None, replace(meta, allowed_targets=None), replace(meta, owner="worker"),
                    replace(meta, side_effect_policy=None)):
        monkeypatch.setitem(tool_registry._TOOL_REGISTRY, "write_alert", invalid)
        assert "rbac_denied" in run()["task_graph_execution"]["errors"]
    assert len(attempts) == 1


def test_read_only_event_preview_cannot_bind_or_approve(tmp_path):
    from dataclasses import replace
    from threading import RLock
    from riskagent_backend.orchestration.alert_context import (
        EventContext, EventSessions, Session, evidence_digest,
    )
    from riskagent_backend.orchestration.workflow_planning import (
        _check_alert_plan, _include_alert_hint,
    )

    now = int(time.time())
    instruction = "在需要写告警时先解释原因，再请求人工批准后执行"
    auth = Session("user", instruction, now + 300, frozenset({"FX", "EQ"}), book("FX", "EQ"), ())
    event = EventContext(
        "issuer", "evt", auth.subject, "owner", "job", "unbound", now - 1,
        now + 100, False, "FX", "abs_delta", "2025-02-01",
        evidence_digest(auth.book, "FX", "2025-02-01"),
    )
    entries = (event,)
    directory = EventSessions(
        "issuer", lambda *_: auth, lambda *_: entries,
        planning_authenticate=lambda owner, task: auth,
    )
    host = directory.host(tmp_path / "ledger", review=lambda _: 1/0, dispatch_guard=RLock)
    task = dict(session_id="owner", task_id="job", payload=dict(content=instruction))
    assert host.planning_hint(task) == "write"
    assert directory("owner", "job", "unbound") is None
    for step in ("unbound", "step_1"):
        assert host.execute(task, step, {})["decision"] == "denied"
    ctx = {}
    _include_alert_hint(ctx, task, host)
    assert ctx == {"host_alert": "write"}
    review = {"ok": True}
    _check_alert_plan(ctx, {"task_graph": {"nodes": [dict(kind="finalize")]}}, review)
    assert not review["ok"]
    review = {"ok": True}
    node = dict(kind="tool_call", tool_name="write_alert")
    _check_alert_plan(ctx, {"task_graph": {"nodes": [node]}}, review)
    assert review["ok"]
    for nodes in ([node, node], [dict(node, target_agent="risk_analyst")], [dict(node, kind="finalize")]):
        review = {"ok": True}
        _check_alert_plan(ctx, {"nodes": nodes}, review)
        assert not review["ok"]
    for entries in (
        (), (event, event), (replace(event, revoked=True),), (replace(event, expires=now),),
        (replace(event, subject="other"),), (replace(event, evidence_digest="wrong"),),
        (replace(event, task_id="other"),), (replace(event, owner="other"),),
        (replace(event, step_id="step_1"),),
    ):
        _include_alert_hint(ctx, {**task, "host_alert": "write"}, host)
        assert "host_alert" not in ctx
    entries = (event,)
    assert replace(directory, planning_authenticate=None).planning_hint(task) is None
    assert host.planning_hint(dict(task, payload=dict(content=instruction, context={"desk": "EQ"}))) is None
    assert host.planning_hint(dict(task, content="other")) is None
    for request, hint in (
        ("请发起告警审批申请", "request"), ("如何写告警？", None),
        ("请写入 EQ 告警", None), ("请写入 2025-01-01 告警", None),
        ("请写入今天的告警", None), ("恢复执行告警写入", None),
    ):
        auth = replace(auth, instruction=request)
        assert host.planning_hint(dict(task, payload={"content": request})) == hint
    auth = replace(auth, instruction=instruction, book=book("FX", limit=20))
    entries = (replace(event, evidence_digest=evidence_digest(auth.book, "FX", event.as_of)),)
    assert host.planning_hint(task) is None


def test_pending_identity_only_renames_an_unambiguous_root_write():
    from copy import deepcopy
    from riskagent_backend.orchestration.workflow_planning import bind_pending_step

    write = dict(step_id="new", kind="tool_call", tool_name="write_alert", target_agent="manager")
    end = dict(step_id="end", kind="finalize", parent_id="new")
    plan = dict(task_graph=dict(nodes=[write, end], edges=[dict(from_step_id="new", to_step_id="end")]),
                plan_steps=[write.copy(), end.copy()])
    for delta in (dict(parent_id="read"), dict(tool_name="submit_alerts"),
                  dict(target_agent="other"), dict(depends_on=["read"])):
        invalid = deepcopy(plan)
        invalid["task_graph"]["nodes"][0].update(delta)
        assert not bind_pending_step(invalid, "frozen")
    assert not bind_pending_step(plan, "end")
    assert not bind_pending_step(plan, None)
    blocked = deepcopy(plan)
    blocked["task_graph"]["edges"].append(dict(from_step_id="read", to_step_id="new"))
    assert not bind_pending_step(blocked, "frozen")
    assert bind_pending_step(plan, "frozen")
    assert plan["task_graph"]["edges"] == [dict(from_step_id="frozen", to_step_id="end")]
    for nodes in (plan["plan_steps"], plan["task_graph"]["nodes"]):
        assert nodes[0] == dict(write, step_id="frozen")
        assert nodes[1]["parent_id"] == "frozen"
    assert write["step_id"] == "new"


def test_authenticated_continuation_fails_closed_and_rechecks(tmp_path):
    from dataclasses import replace
    from threading import RLock
    import pytest
    from riskagent_backend.orchestration.alert_context import (
        EventContext, EventSessions, Session, evidence_digest,
    )
    from riskagent_backend.orchestration.alert_host import Review
    from riskagent_backend.orchestration.alert_continuation import AlertJournal
    from riskagent_backend.services.alert_preflight import fingerprint

    now = int(time.time())
    op = Operator("reviewer", frozenset({"FX"}), now + 600, b"o" * 32)
    session = Session("analyst", "请核实后写入告警", now + 600, op.desks, book("FX"), (op,))
    event = EventContext(
        "limits", "e", session.subject, "owner", "task", "step", now, now + 600,
        False, "FX", "abs_delta", "2025-02-01",
        evidence_digest(session.book, "FX", "2025-02-01"),
    )
    events = ()
    journal = AlertJournal(tmp_path / "journal")
    parents = {"prior": {"source": "signed"}}

    def start(ttl=600, **fields):
        return journal.pause(task=dict(task_id="task", session_id="owner",
                                       content=session.instruction, context=fields),
                             step_id="step", missing=["desk"], completed=["prior"],
                             receipts=[], parents=parents, ttl=ttl)

    approvals = []
    def revoke(app):
        nonlocal events
        approvals.append(app)
        events = (replace(event, revoked=True),)
        return Review(app["digest"], True, op.credential)

    def resume(token, owner="owner"):
        return journal.resume_from_events(
            token, owner=owner, ledger=tmp_path / "ledger", review=revoke,
            sessions=EventSessions("limits", lambda *_: session, lambda *_: events),
            dispatch_guard=RLock,
        )["decision"]

    token = start()
    with pytest.raises(PermissionError):
        resume(token, "other")
    assert resume(start(-1)) == "expired"
    assert resume(token) == "needs_clarification"
    events = (event, event)
    assert resume(token) == "needs_clarification"
    events = (event,)
    assert resume(token) == "context_conflict"
    session = replace(session, parent_digests={"prior": fingerprint(parents["prior"])})
    assert resume(start(desk="EQ")) == "context_conflict"
    assert not approvals
    assert resume(token) == "revoked"
    assert resume(token) == "stale_or_replayed"
    assert len(approvals) == 1
    assert "parents" not in journal.inspect(token, owner="owner")
    events = (event,)
    session = replace(session, instruction="只提交审批申请")
    assert resume(start()) == "approval_requested"
    assert len(approvals) == 1
