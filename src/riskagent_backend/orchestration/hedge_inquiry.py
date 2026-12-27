"""Delegate a read-only investigation on one freshly authorized breach.

The host wires the three services. No routing choice can become a command.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
import sqlite3

from riskagent_backend.services.alert_preflight import fingerprint

from .hedge_review import _authorized, review_hedge


def inquire_hedge(
    *,
    resolve: Callable,
    read: Callable,
    open_session: Callable,
    investigate: Callable,
    assess: Callable,
    question: str,
    budget: int = 3,
) -> dict:
    """Host-only callbacks. Recheck delegation on each evidence access and delivery."""
    stopped = dict(status="blocked", read_only=True, closed=False, receipts=[])
    if type(budget) is not int or not 1 <= budget <= 3 or type(question) is not str:
        return stopped
    try:
        grant = resolve()
        if not _authorized(grant):
            return stopped
        review = review_hedge(resolve=resolve, read=read)
        if review["status"] != "reviewed" or resolve() != grant:
            return stopped
        fact = review["fact"]
        if fact["current_status"] != "breached":
            return dict(stopped, status="not_applicable")

        def current():
            if not _authorized(grant) or resolve() != grant:
                raise PermissionError("assignment changed")
            latest = read()
            if fingerprint([review["tracking_id"], latest]) != review["version_id"]:
                raise PermissionError("observation changed")
            return latest

        session = open_session(
            fact=deepcopy(fact),
            source=current,
            question=question,
            budget=budget,
        )
        report = deepcopy(
            investigate(
                fact=deepcopy(fact),
                fetch=session,
                assess=assess,
                question=question,
                budget=budget,
            )
        )
        if (
            type(report) is not dict
            or set(report)
            != {"trace", "cards", "hypotheses", "stop", "answer", "choices"}
            or report["stop"] not in ("complete", "budget", "missing")
            or type(report["answer"]) is not str
            or not report["answer"].strip()
            or type(report["trace"]) is not list
            or len(report["trace"]) != budget
            or type(report["choices"]) is not list
            or [t for t in report["trace"][:2] if t in report["choices"]]
            != report["choices"]
        ):
            return stopped
        session.verify(report["trace"], report["cards"])
        expected = assess(deepcopy(fact), deepcopy(report["cards"]))
        if fingerprint(expected) != fingerprint(report["hypotheses"]):
            return stopped
        complete = all(item["status"] != "unknown" for item in expected.values())
        if report["stop"] != (
            "complete" if complete else "missing" if budget == 3 else "budget"
        ):
            return stopped
        if resolve() != grant or not _authorized(grant):
            return stopped
        return dict(
            stopped,
            status="investigated",
            tracking_id=review["tracking_id"],
            version_id=review["version_id"],
            case_ref=fact["ref"],
            report=report,
        )
    except (ValueError, TypeError, KeyError, AttributeError, OSError, sqlite3.Error):
        return stopped
