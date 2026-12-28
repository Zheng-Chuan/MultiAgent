"""Read-only service boundary for preassigned market, valuation or margin reviews."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from time import time

from .hedge_review import _amount_text, _fields, _identifier, _instant
from .scoped_events import WorkOrder

_TOPICS = {
    "market": {"positions", "quote", "peer", "fx"},
    "valuation": {"front", "risk", "terms"},
    "margin": {"agreement", "portfolio", "collateral", "ledger"},
}
_STATES = {"need_evidence", "data_issue", "review", "explained", "matched"}


@dataclass(frozen=True)
class MarketAssignment:
    order: WorkOrder
    scope: dict
    expires: int
    revision: str


def _current(resolve, original=None, *, step_id="investigate"):
    # The scope is a mutable mapping even when its containing dataclass is frozen.
    grant = deepcopy(resolve())
    if type(grant) is not MarketAssignment or type(grant.order) is not WorkOrder:
        raise PermissionError("unassigned")
    order, scope = grant.order, grant.scope
    _fields(scope, "case_id desk trade_id as_of currency kind synthetic")
    labels = (order.owner, order.subject, order.task_id, grant.revision, scope["desk"])
    if (
        not all(type(s) is str and s and s == s.strip() for s in labels)
        or order.step_id != step_id
        or order.business_date != _instant(scope["as_of"]).date().isoformat()
        or not _identifier(scope["case_id"])
        or not _identifier(scope["trade_id"])
        or scope["currency"] != "USD"
        or scope["kind"] not in _TOPICS
        or type(scope["synthetic"]) is not bool
        or (scope["kind"] == "margin" and not scope["synthetic"])
        or type(grant.expires) is not int
        or grant.expires <= time()
        or (original is not None and original != grant)
    ):
        raise PermissionError("invalid or changed investigation assignment")
    return grant


def _options(finding, allowed, cards):
    _fields(finding, "status reason remaining amounts effects")
    choices, status = finding["remaining"], finding["status"]
    if (
        status not in _STATES
        or type(finding["reason"]) is not str
        or type(choices) is not list
        or not all(type(topic) is str for topic in choices)
        or len(choices) != len(set(choices))
        or not set(choices) <= allowed - cards.keys()
        or (choices and status != "need_evidence")
        or (None in cards.values() and (status != "need_evidence" or choices))
    ):
        raise ValueError("unexpected next read")
    for key in ("amounts", "effects"):
        values = finding[key]
        if (
            type(values) is not dict
            or (values and status in {"need_evidence", "data_issue"})
            or not all(type(k) is str and _amount_text(v) for k, v in values.items())
        ):
            raise ValueError("unexpected result")
    return choices


def _collect(grant, session, *, resolve, assess, select, budget):
    """Use the same bounded reads and validated choices for both host operations."""
    scope = grant.scope
    kind = scope["kind"]
    cards, citations = {}, {}
    topic = "report"
    while True:
        _current(resolve, grant)
        card = deepcopy(session.fetch(topic))
        _current(resolve, grant)
        if card is not None:
            _fields(card, "scope topic ref values")
            if (
                card["scope"] != scope
                or card["scope"]["synthetic"] is not scope["synthetic"]
                or card["topic"] != topic
            ):
                raise ValueError("unexpected evidence")
            _fields(card["ref"], "source publisher content_hash document_version")
            citations[topic] = card["ref"]
        cards[topic] = card
        finding = deepcopy(assess(scope.copy(), deepcopy(cards)))
        choices = _options(finding, _TOPICS[kind], cards)
        if not choices or len(cards) >= budget:
            break
        if len(choices) == 1:
            topic = choices[0]
        else:
            _current(resolve, grant)
            topic = select(choices.copy())
            if type(topic) is not str or topic not in choices:
                raise ValueError("unexpected choice")

    return list(cards), citations, finding


def _recheck(grant, session, resolve):
    _current(resolve, grant)
    if session.recheck() is not None:
        raise PermissionError("evidence changed")
    _current(resolve, grant)


def inquire_market(
    *,
    resolve: Callable[[], MarketAssignment | None],
    open_session: Callable,
    assess: Callable,
    choose: Callable,
    describe: Callable,
    question: str,
    budget: int = 5,
) -> dict:
    """Only choose() receives user text. Grant, facts and calculation stay on the host."""
    blocked = dict(status="blocked", read_only=True, closed=False)
    if (
        type(budget) is not int
        or not 1 <= budget <= 5
        or type(question) is not str
        or not question.strip()
        or len(question) > 2048
    ):
        return blocked
    try:
        grant = _current(resolve)
        scope = grant.scope
        session = open_session(scope=scope.copy())
        trace, citations, finding = _collect(
            grant,
            session,
            resolve=resolve,
            assess=assess,
            select=lambda choices: choose(
                question=question, kind=scope["kind"], choices=choices
            ),
            budget=budget,
        )
        answer = describe(scope.copy(), deepcopy(finding))
        if type(answer) is not str or not answer.strip():
            return blocked
        _recheck(grant, session, resolve)
        return dict(
            status="investigated",
            read_only=True,
            closed=False,
            trace=trace,
            finding=finding,
            citations=citations,
            answer=answer + "".join(f"[{name}]" for name in citations),
        )
    except Exception:
        # Untrusted adapter diagnostics can contain private evidence. Do not fall
        # through to the general planner, retry an external call or expose a draft.
        return blocked
