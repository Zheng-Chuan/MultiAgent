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
