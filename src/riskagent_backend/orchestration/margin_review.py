"""Host-only application for human review. No client arguments or payment capability."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from os import fspath

from riskagent_backend.services.alert_preflight import fingerprint

from .market_inquiry import _TOPICS, _collect, _current, _recheck

_SCHEMA = """
CREATE TABLE IF NOT EXISTS margin_applications (
    application_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK(status='pending'),
    owner TEXT NOT NULL, task_id TEXT NOT NULL, subject TEXT NOT NULL,
    scope_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
    amount TEXT NOT NULL, currency TEXT NOT NULL CHECK(currency='USD'),
    investigate_revision TEXT NOT NULL, submit_revision TEXT NOT NULL,
    UNIQUE(owner, task_id)
)
"""


def _application(grant, submit, citations, finding):
    refs = citations.values()
    if (
        citations.keys() != _TOPICS["margin"] | {"report"}
        or len({ref["publisher"] for ref in refs}) != len(citations)
        or finding["status"] != "matched"
        or finding["reason"] != "request_review"
    ):
        raise PermissionError("not eligible for a review application")
    for ref in refs:
        if (
            not all(
                type(ref[k]) is str and ref[k].strip() for k in ("source", "publisher")
            )
            or type(ref["document_version"]) is not int
            or ref["document_version"] < 1
            or not re.fullmatch("[a-f0-9]{64}", ref["content_hash"])
        ):
            raise ValueError("invalid publication reference")

    # RiskData owns the calculation. Check its decision and money fields at the write boundary.
    amounts = finding["amounts"]
    claim = amounts["claimed"]
    if (
        Decimal(claim) <= 0
        or not 0 <= Decimal(amounts["mta"]) <= Decimal(claim)
        or any(
            amounts[k] != claim for k in ("reported_internal", "internal", "external")
        )
        or amounts["difference"] != "0.00"
        or amounts["settled"] != amounts["booked"]
        or amounts["pending"] != "0.00"
    ):
        raise PermissionError("unmatched call")
    order = grant.order
    return dict(
        application_id=fingerprint(["margin-review", order.owner, order.task_id]),
        status="pending",
        owner=order.owner,
        task_id=order.task_id,
        subject=order.subject,
        scope_json=json.dumps(grant.scope, sort_keys=True),
        evidence_json=json.dumps(
            dict(citations=citations, finding=finding), sort_keys=True
        ),
        amount=claim,
        currency=grant.scope["currency"],
        investigate_revision=grant.revision,
        submit_revision=submit.revision,
    )


def _lookup(conn, record):
    row = conn.execute(
        "SELECT * FROM margin_applications WHERE owner=:owner AND task_id=:task_id",
        record,
    ).fetchone()
    return dict(row) if row else None


def request_margin_review(
    *, db, resolve, resolve_submit, open_session, assess, fence
) -> dict:
    """Verify both grants and the current packet under one host-supplied update lock."""
    failure = dict(status="blocked", closed=False)
    try:
        grant = _current(resolve)
        submit = _current(resolve_submit, step_id="request_review")
        if (
            grant.scope["kind"] != "margin"
            or submit.scope != grant.scope
            or submit.order != replace(grant.order, step_id="request_review")
            or not fspath(db)
            or fspath(db).startswith((":memory:", "file:"))
        ):
            return failure

        def authorized():
            _current(resolve_submit, submit, step_id="request_review")
            return _current(resolve, grant)

        with fence():
            authorized()
            session = open_session(scope=grant.scope.copy())
            _, citations, finding = _collect(
                grant,
                session,
                resolve=authorized,
                assess=assess,
                select=lambda choices: choices[0],
                budget=5,
            )
            record = _application(grant, submit, citations, finding)
            with closing(sqlite3.connect(db)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(_SCHEMA)
                previous = _lookup(conn, record)
                if previous is not None and previous != record:
                    return failure
                _recheck(grant, session, authorized)
                if previous is None:
                    conn.execute(
                        """INSERT INTO margin_applications VALUES (
                            :application_id, :status, :owner, :task_id, :subject,
                            :scope_json, :evidence_json, :amount, :currency,
                            :investigate_revision, :submit_revision
                        )""",
                        record,
                    )
                authorized()
                failure = dict(status="unconfirmed", closed=False)
                conn.commit()
                actual = _lookup(conn, record)
                if actual != record:
                    return failure
                authorized()
                return dict(
                    status=actual["status"],
                    application_id=actual["application_id"],
                    amount=actual["amount"],
                    currency=actual["currency"],
                    closed=False,
                )
    except Exception:
        # A failed acknowledgement does not prove that no prior application exists.
        return failure
