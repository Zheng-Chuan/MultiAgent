"""Read a single reviewed correction. The host binds all capabilities per request."""

from collections.abc import Callable
from copy import deepcopy
import re
import sqlite3

from riskagent_backend.services.alert_preflight import fingerprint

from .hedge_review import HedgeAssignment, _authorized

_KINDS = ("vector", "graph", "wiki", "cache")
_SCOPE = ("case_id", "desk", "book", "security_id", "currency")
_FIELDS = {
    *_SCOPE,
    "business_date",
    "snapshot_id",
    "subject",
    "relation",
    "object",
    "evidence_hash",
}
_LABELS = {"inventory": "其他持仓数量变化", "valuation": "其他持仓重估"}


def _cache(doc, row):
    """Only the reviewed driver can become answer text. Never cache authority."""
    if (
        type(doc) is not str
        or not re.fullmatch(r"correction-[0-9a-f]{64}\.csv", doc)
        or type(row) is not dict
        or row.keys() != _FIELDS
        or not all(
            type(v) is str and v and v.isprintable() and v.strip() == v
            for v in row.values()
        )
        or row["subject"] != row["case_id"]
        or row["relation"] != "adverse_driver"
        or row["object"] not in _LABELS
        or not re.fullmatch("[0-9a-f]{64}", row["evidence_hash"])
    ):
        raise ValueError("invalid correction")
    answer = (
        f"工单 {row['case_id']}，{row['business_date']}，交易台 {row['desk']}，"
        f"报告 {row['snapshot_id']}。经复核，{_LABELS[row['object']]}加重了本次超限。[correction]"
    )
    return dict(source=doc, row=dict(row), answer=answer)


def _expected(pin):
    if (
        type(pin) is not dict
        or pin.keys()
        != {"source", "document_version", "content_hash", "publisher", "reader", "row"}
        or type(pin["document_version"]) is not int
        or pin["document_version"] < 1
        or type(pin["content_hash"]) is not str
        or not re.fullmatch("[0-9a-f]{64}", pin["content_hash"])
        or pin["publisher"] != "control-review"
        or type(pin["reader"]) is not str
        or not pin["reader"].strip()
    ):
        raise PermissionError("invalid release")
    return _cache(pin["source"], pin["row"])


def build_cache(doc, passages):
    """RiskData.Projection supplies the approved row and binds the release version."""
    if len(passages) != 1:
        raise ValueError("one reviewed correction required")
    return _cache(doc, passages[0]["cells"])


def read_cache(view, pin):
    """A cache hit alone never authorizes delivery or survives version changes."""
    expected = _expected(pin)
    if view.reader != pin["reader"]:
        raise PermissionError("different cache reader")
    record = view.read(pin["source"])
    if (
        record["source"] != pin["source"]
        or type(record["version"]) is not int
        or record["version"] != pin["document_version"]
        or record["content_hash"] != pin["content_hash"]
        or record["publisher"] != pin["publisher"]
        or record["index"] != expected
        or view.current(record) is not True
    ):
        raise PermissionError("stale or conflicting cache")
    return dict(pin, kind="cache")


def deliver_correction(
    *,
    resolve: Callable[[], HedgeAssignment | None],
    current: Callable[[], dict],
    readers: dict[str, Callable[[dict], dict]],
) -> dict:
    """Use a fresh RiskData pin. A partial refresh never yields a partial answer."""
    denied = dict(status="blocked", read_only=True)
    try:
        grant = resolve()
        if (
            not _authorized(grant)
            or type(readers) is not dict
            or readers.keys() != set(_KINDS)
        ):
            return denied
        bound = readers.copy()
        if len({id(f) for f in bound.values()}) != len(_KINDS):
            return denied
        pin = deepcopy(current())
        expected = _expected(pin)
        row = pin["row"]
        if (
            pin["reader"] != grant.order.subject
            or row["business_date"] != grant.order.business_date
            or any(row[k] != getattr(grant, k) for k in _SCOPE)
        ):
            return denied

        def still_assigned():
            active = resolve()
            return _authorized(active) and active == grant

        original = fingerprint(pin)
        for kind in _KINDS:
            if not still_assigned():
                return denied
            request = deepcopy(pin)
            claim = bound[kind](request)
            if fingerprint(request) != original or fingerprint(claim) != fingerprint(
                dict(pin, kind=kind)
            ):
                return denied
        if fingerprint(current()) != original or not still_assigned():
            return denied
        return dict(
            status="delivered", pin=pin, answer=expected["answer"], read_only=True
        )
    except (
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
        OSError,
        RuntimeError,
        sqlite3.Error,
    ):
        return denied
