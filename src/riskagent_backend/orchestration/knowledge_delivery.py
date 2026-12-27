"""Read a single reviewed correction. The host binds all capabilities per request."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3

from riskagent_backend.services.alert_preflight import fingerprint

from .hedge_review import HedgeAssignment, _authorized

_KINDS = ("vector", "graph", "wiki", "cache")
_ROUTES = {
    "summary": ("cache",),
    "evidence": ("vector",),
    "relationship": ("graph",),
    "explanation": ("wiki", "graph"),
    "investigation": ("vector", "graph", "wiki"),
    "audit": _KINDS,
}
_SOURCE = re.compile(r"correction-[0-9a-f]{64}\.csv")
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
        or not _SOURCE.fullmatch(doc)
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
        or view.reader != pin["reader"]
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
    return _deliver(resolve, current, readers)


@dataclass(frozen=True)
class CorrectionRequest:
    """Read-only deliverable bound to one assignment by the authenticated host."""

    document: str
    purpose: str


def deliver_assigned(
    *,
    resolve: Callable[[], HedgeAssignment | None],
    request_for: Callable[[HedgeAssignment], CorrectionRequest | None],
    ready: Callable[..., dict],
    readers: dict[str, Callable[[dict], dict]],
    pipeline: str,
    require_all: bool = False,
) -> dict:
    """Bind RiskData.ready and a trusted work order. Never expose policy to a prompt."""
    if (
        not callable(request_for)
        or type(pipeline) is not str
        or not pipeline.strip()
        or type(require_all) is not bool
    ):
        return dict(status="blocked", read_only=True)
    return _deliver(
        resolve,
        ready,
        readers,
        request_for=request_for,
        pipeline=pipeline,
        require_all=require_all,
    )


def _ordered(request_for, grant):
    order = request_for(grant)
    if (
        type(order) is not CorrectionRequest
        or type(order.document) is not str
        or not _SOURCE.fullmatch(order.document)
        or type(order.purpose) is not str
        or order.purpose not in _ROUTES
    ):
        raise PermissionError("unknown investigation request")
    return order


def _evidence(pin, kind):
    """Check each reader's actual deliverable against the same approved release."""
    doc, row = pin["source"], pin["row"]
    if kind == "wiki":
        body = json.dumps(
            row, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = hashlib.sha256(body.encode()).hexdigest()
        return dict(summary=_LABELS[row["object"]], chunk_id=f"{doc}.{digest}::chunk_0")
    chunk_id = f"{doc}::row_0"
    if kind == "graph":
        return dict(
            subject=row["subject"],
            relation=row["relation"],
            target=row["object"],
            chunk_id=chunk_id,
        )
    if kind == "vector":
        return dict(
            chunk_id=chunk_id,
            evidence_hash=row["evidence_hash"],
            driver=row["object"],
        )
    raise ValueError("unrecognized evidence kind")


def _publication(ready, grant, document, pipeline):
    basis = ("publisher", "case_id", "synthetic", "original_id", "cutoff", "order_id")
    return ready(
        document,
        grant.order.subject,
        as_of=grant.as_of,
        pipeline=pipeline,
        assignment={k: getattr(grant, k) for k in basis},
    )


def _check_pin(pin, grant, document):
    expected = _expected(pin)
    row = pin["row"]
    if (
        (document is not None and pin["source"] != document)
        or pin["reader"] != grant.order.subject
        or row["business_date"] != grant.order.business_date
        or any(row[k] != getattr(grant, k) for k in _SCOPE)
    ):
        raise PermissionError("unbound release")
    return expected


def _deliver(
    resolve,
    current,
    readers,
    *,
    request_for=None,
    pipeline=None,
    require_all=False,
):
    denied = dict(status="blocked", read_only=True)
    try:
        grant = resolve()
        routed = request_for is not None
        if not _authorized(grant) or (routed and grant.order.step_id != "investigate"):
            return denied
        if routed:
            order = _ordered(request_for, grant)

            def lookup():
                return _publication(current, grant, order.document, pipeline)

            required = _ROUTES[order.purpose]
        else:
            # Only the original four-way API accepts receipts without evidence.
            lookup = current
            required = _KINDS
        paths = _KINDS if require_all else required
        if type(readers) is not dict or not readers.keys() <= set(_KINDS):
            return denied
        bound = {kind: readers[kind] for kind in paths}
        if len({id(f) for f in bound.values() if callable(f)}) != len(paths):
            return denied

        pin = deepcopy(lookup())
        expected = _check_pin(pin, grant, order.document if routed else None)

        def still_assigned():
            active = resolve()
            return (
                _authorized(active)
                and active == grant
                and (not routed or _ordered(request_for, active) == order)
            )

        original = fingerprint(pin)
        evidence = {}
        for kind in paths:
            if not still_assigned():
                return denied
            request = deepcopy(pin)
            claim = bound[kind](request)
            receipt = dict(pin, kind=kind)
            if routed and kind != "cache":
                receipt["evidence"] = _evidence(pin, kind)
            if fingerprint(request) != original or fingerprint(claim) != fingerprint(
                receipt
            ):
                return denied
            if "evidence" in receipt:
                evidence[kind] = deepcopy(claim["evidence"])
            # Never continue an investigation after a mid-read correction.
            if (routed or kind == paths[-1]) and fingerprint(lookup()) != original:
                return denied
        if not still_assigned():
            return denied
        result = dict(
            status="delivered", pin=pin, answer=expected["answer"], read_only=True
        )
        if routed:
            # The all-read control validates extra paths without disclosing extra facts.
            result["sources"] = list(required)
            result["evidence"] = {k: evidence[k] for k in required if k != "cache"}
        return result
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
