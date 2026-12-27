"""Read-only triage of a reported Delta breach. No trading or alert capabilities.

The host authenticates the assignment and binds RiskData's validated source.
Never adapt the request body, a model's interpretation or chat history as either.
"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime
import re
import sqlite3
from time import time

from riskagent_backend.services.alert_preflight import fingerprint

from .scoped_events import WorkOrder


@dataclass(frozen=True)
class HedgeAssignment:
    """A live service grant. The case and original close survive a restatement."""

    order: WorkOrder
    case_id: str
    desk: str
    book: str
    security_id: str
    currency: str
    cutoff: str
    as_of: str
    publisher: str
    original_id: str
    revision: str
    expires: int
    synthetic: bool = True
    order_id: str | None = None  # Only an upstream assignment can select a split order.


def _identifier(value):
    return type(value) is str and re.fullmatch(r"[\w.-]{1,80}", value) is not None


def _amount_text(value):
    return (
        type(value) is str
        and re.fullmatch(r"-?[0-9]{1,18}\.[0-9]{2}", value) is not None
    )


def _instant(value):
    if not isinstance(value, str):
        raise ValueError("timestamp required")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("offset required")
    return instant


def _authorized(grant):
    if type(grant) is not HedgeAssignment or type(grant.order) is not WorkOrder:
        return False
    fields = asdict(grant)
    fields.update(fields.pop("order"))
    expires, synthetic = fields.pop("expires"), fields.pop("synthetic")
    order_id = fields.pop("order_id")
    return (
        type(expires) is int
        and expires > time()
        and type(synthetic) is bool
        and (order_id is None or _identifier(order_id))
        and all(type(s) is str and s and s.strip() == s for s in fields.values())
        and grant.order.step_id.casefold() != "unbound"
        and grant.order.business_date == _instant(grant.cutoff).date().isoformat()
        and _instant(grant.cutoff) <= _instant(grant.as_of)
    )


# These are investigation steps. A corrected close does not settle current risk.
_FOLLOW_UP = {
    "unverified": "request_confirmation",
    "missing_booking": "request_booking",
    "late_booking": "review_booking_delay",
    "late_arrival": "review_arrival_delay",
    "snapshot_omission": "reconcile_snapshot",
    "post_cutoff": "check_remediation",
    "already_included": "check_residual",
}
_SPLIT_FOLLOW_UP = {
    "no_events": "request_events",
    "missing_fill": "request_events",
    "sequence_gap": "request_events",
    "report_ahead": "request_events",
    "stale_report": "request_snapshot",
    "no_report": "request_snapshot",
    "mismatch": "reconcile_snapshot",
    "matched": "check_residual",
}
_CLOSE = {
    "original": "retain",
    "restated": "record_correction",
    "pending": "investigate",
}
_CURRENT = {
    "unknown": "request_snapshot",
    "breached": "escalate",
    "within_limit": "record_within_limit",
}


def _fields(row, names):
    # A downstream worker receives facts only. Reject side channels (e.g. an
    # attached instruction, a suggested correction, or purported approval).
    if type(row) is not dict or set(row) != set(names.split()):
        raise ValueError("unexpected evidence fields")


def _check_scope(grant, fact):
    # Arithmetic and raw event ordering belong to RiskData. Check the binding
    # and reject ambiguous handoffs rather than constructing a new snapshot here.
    split = grant.order_id is not None
    _fields(
        fact,
        "schema case_id desk book security_id currency unit synthetic cutoff "
        "as_of limit rule_id close_status current_status original close current ref "
        + ("split" if split else "trade cause bridge"),
    )
    ref, original = fact["ref"], fact["original"]
    _fields(ref, "source publisher document_version content_hash")
    cutoff, as_of = _instant(grant.cutoff), _instant(grant.as_of)
    if (
        fact["schema"] != ("risk.hedge.v2" if split else "risk.hedge.v1")
        or fact["unit"] != "raw_position_delta"
        or fact["synthetic"] is not grant.synthetic
        or any(
            fact[k] != getattr(grant, k)
            for k in ("case_id", "desk", "book", "security_id", "currency")
        )
        or _instant(fact["as_of"]) != as_of
        or _instant(fact["cutoff"]) != cutoff
        or original["snapshot_id"] != grant.original_id
        or original["breached"] is not True
        or ref["source"] != f"hedge-{grant.case_id}.txt"
        or ref["publisher"] != grant.publisher
        or type(ref["document_version"]) is not int
        or ref["document_version"] < 1
        or not re.fullmatch("[0-9a-f]{64}", ref["content_hash"])
    ):
        raise PermissionError("report outside the assignment")


def _single_follow_up(grant, fact):
    as_of = _instant(grant.as_of)
    trade = fact["trade"]
    if trade is not None:
        _fields(
            trade,
            "trade_id executed_at confirmed_at booked_at recorded_at position_id",
        )
        if (trade["booked_at"] is None) != (trade["recorded_at"] is None):
            raise ValueError("incomplete booking evidence")
        if (
            not _instant(trade["executed_at"])
            <= _instant(trade["confirmed_at"])
            <= as_of
        ):
            raise ValueError("unavailable trade")
        if trade["recorded_at"] is not None and not (
            _instant(trade["booked_at"]) <= _instant(trade["recorded_at"]) <= as_of
        ):
            raise ValueError("unavailable booking")
    comparable = (
        trade is not None
        and trade["recorded_at"] is not None
        and fact["current"] is not None
    )
    if comparable != (fact["bridge"] is not None):
        raise ValueError("missing or unwarranted attribution")
    if fact["bridge"] is not None:
        _fields(fact["bridge"], "included hedge_change other_change net_change")
        if type(fact["bridge"]["included"]) is not bool:
            raise ValueError("unverified fill inclusion")
    cause, close = fact["cause"], fact["close"]
    status = fact["close_status"]
    if (
        (trade is None) != (cause == "unverified")
        or (status == "original") != (cause in {"post_cutoff", "already_included"})
        or (
            status == "restated"
            and cause not in {"late_booking", "late_arrival", "snapshot_omission"}
        )
        or (status == "restated" and close["snapshot_id"] == grant.original_id)
        or (status != "restated" and close != fact["original"])
    ):
        raise ValueError("conflicting close evidence")
    return _FOLLOW_UP[cause]


def _split_follow_up(grant, fact):
    # Validate only the handoff, never fold events or recompute balances.
    # A projected Delta cannot stand in for a risk report.
    split, current = fact["split"], fact["current"]
    _fields(
        split,
        "order_id through_seq duplicates active busted pending expected_net report_id state",
    )
    if (
        split["order_id"] != grant.order_id
        or not _identifier(fact["rule_id"])
        or not _amount_text(fact["limit"])
        or fact["close_status"] != "original"
        or fact["close"] != fact["original"]
    ):
        raise PermissionError("different order or original close")
    for key in ("duplicates", "through_seq"):
        if type(split[key]) is not int or split[key] < 0:
            raise ValueError("invalid event counter")
    seen = set()
    for key in ("active", "busted", "pending"):
        ids = split[key]
        if (
            type(ids) is not list
            or not all(_identifier(i) for i in ids)
            or ids != sorted(set(ids))
            or seen.intersection(ids)
        ):
            raise ValueError("ambiguous fill identities")
        seen.update(ids)
    state, expected, report = split["state"], split["expected_net"], split["report_id"]
    incomplete = state in {"no_events", "missing_fill", "sequence_gap"}
    has_lots = bool(split["active"] or split["busted"])
    if (
        (state == "no_events") != (split["through_seq"] == 0)
        or (state == "no_events" and split["duplicates"])
        or (state == "missing_fill") != bool(split["pending"])
        or incomplete != (expected is None)
        or (not incomplete) != has_lots
        or (expected is not None and not _amount_text(expected))
    ):
        raise ValueError("inconsistent reconciliation evidence")
    if (
        (
            report is not None
            and (not _identifier(report) or report == grant.original_id)
        )
        or (not incomplete and (state == "no_report") != (report is None))
        or (state == "matched") != (current is not None)
        or (
            current is not None
            and (report != current["snapshot_id"] or expected != current["net_delta"])
        )
    ):
        raise ValueError("missing or inconsistent independent report")
    return _SPLIT_FOLLOW_UP[state]


def _check_reports(grant, fact):
    cutoff, as_of = _instant(grant.cutoff), _instant(grant.as_of)
    for key in ("original", "close", "current"):
        row = fact[key]
        if key == "current" and row is None:
            continue
        _fields(
            row, "snapshot_id at published_at net_delta exposure breach_amount breached"
        )
        at = _instant(row["at"])
        if (
            type(row["breached"]) is not bool
            or (
                grant.order_id is not None
                and not all(
                    _amount_text(row[k])
                    for k in ("net_delta", "exposure", "breach_amount")
                )
            )
            or not at <= _instant(row["published_at"]) <= as_of
            or (at <= cutoff if key == "current" else at != cutoff)
        ):
            raise ValueError("unavailable snapshot")
    current = fact["current"]
    state = fact["current_status"]
    if current is None:
        if state != "unknown":
            raise ValueError("no current snapshot")
    elif (
        state == "unknown"
        or current["breached"] is not (state == "breached")
        or current["snapshot_id"] in {grant.original_id, fact["close"]["snapshot_id"]}
    ):
        raise ValueError("conflicting current evidence")


def _tracking_id(grant):
    order = grant.order
    split = grant.order_id is not None
    identity = [
        "risk.hedge.v2" if split else "risk.hedge.v1",
        order.owner,
        order.task_id,
        order.step_id,
        grant.case_id,
    ]
    if split:
        identity.append(grant.order_id)
    return fingerprint(identity)


def _triage(grant, fact):
    _check_scope(grant, fact)
    _check_reports(grant, fact)
    current_action = _CURRENT[fact["current_status"]]
    if grant.order_id is None:
        follow_up = _single_follow_up(grant, fact)
    else:
        follow_up = _split_follow_up(grant, fact)
        # For an unmatched order only follow_up identifies the missing evidence.
        # A report may already be available, ahead of our execution receipts.
        if fact["current_status"] == "unknown":
            current_action = "await_reconciliation"
    tracking_id = _tracking_id(grant)
    return dict(
        status="reviewed",
        fact=fact,
        closed=False,
        receipts=[],
        tracking_id=tracking_id,
        version_id=fingerprint([tracking_id, fact]),
        close_action=_CLOSE[fact["close_status"]],
        current_action=current_action,
        follow_up=follow_up,
    )


def review_hedge(
    *,
    resolve: Callable[[], HedgeAssignment | None],
    read: Callable[[], dict],
) -> dict:
    """Reauthenticate and re-read on every handoff. No persisted mutation."""

    try:
        grant = resolve()
        if _authorized(grant):
            # Never compare two aliases to the same mutable provider response.
            review = _triage(grant, deepcopy(read()))
            latest = fingerprint([review["tracking_id"], read()])
            active = resolve()
            if (
                latest == review["version_id"]
                and _authorized(active)
                and grant == active
            ):
                return review
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        pass
    return dict(status="blocked", closed=False, receipts=[])
