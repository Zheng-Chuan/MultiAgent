"""Host integration for a reviewed, source-bound historical desk alert.

The credential directory is provisioned outside the task graph. Only the operator
endpoint may submit a credential. Do not expose this function as an LLM tool.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from datetime import date

from .review_authority import Appointment
from riskagent_backend.services.alert_preflight import (
    HistoricalBook,
    VerifiedApproval,
    binding,
    prepare,
)


@dataclass(frozen=True)
class Operator:
    subject: str
    desks: frozenset[str]
    expires: int
    credential: bytes = field(repr=False)
    appointment: Appointment | None = None


def rule_book(record, *, publisher, source, snapshots):
    """Turn approved tabular source rows into the only permitted rule inventory."""
    if record["publisher"] != publisher or record["document_id"] != source:
        raise PermissionError("untrusted rule origin")
    rows = {}
    for block in record["blocks"]:
        if "header" not in block:
            raise ValueError("expected a structured policy table")
        cells = rows.setdefault((block["table"], block["row"]), {})
        if block["header"] in cells:
            raise ValueError("ambiguous column")
        cells[block["header"]] = block["text"]
    rules = []
    for (table, row), r in rows.items():
        if r.get("relation") != "sets_limit":
            continue
        if r["subject"] != r["desk"] or r["object"] != r["limit"]:
            raise ValueError("rule conflicts with graph projection")
        start = max(
            date.fromisoformat(r["start"]), date.fromisoformat(record["effective_from"])
        )
        rules.append(
            {
                **r,
                "start": start.isoformat(),
                "version": f"{source}@{record['document_version']}:T{table}:R{row}",
                "content_hash": record["content_hash"],
                "publisher": publisher,
            }
        )
    if not rules:
        raise ValueError("no limit rules")
    return HistoricalBook(tuple(rules), tuple(snapshots))


def approve_frozen(
    *, operators, credential, task, book, cmd, reviewed_digest, approved
):
    """Recheck the policy and snapshot against the original command at dispatch."""
    now = time.time()
    if (
        approved is not True
        or not isinstance(credential, bytes)
        or len(credential) < 32
    ):
        raise PermissionError("operator approval required")
    matches = [
        op for op in operators if secrets.compare_digest(op.credential, credential)
    ]
    if len(matches) != 1 or not matches[0].subject.strip() or matches[0].expires <= now:
        raise PermissionError("operator unavailable")
    actor = matches[0]
    params = cmd["params"]
    decision = prepare(task, history=book)
    if (
        cmd.get("action") != "write_alert"
        or cmd.get("target_agent") != "manager"
        or decision.get("decision") != "ready"
        or decision["evidence"]["as_of"] == "current"
        or decision["alert"]["desk"] not in actor.desks
        or decision["alert"] != params.get("alert")
        or decision["evidence"] != params.get("alert_evidence")
        or not params.get("idempotency_key")
        or reviewed_digest != binding(params)
    ):
        raise PermissionError("stale or out-of-scope approval")
    desk = decision["alert"]["desk"]
    grant = VerifiedApproval(
        actor.subject,
        desk,
        cmd["run_id"],
        cmd["command_id"],
        reviewed_digest,
        min(actor.expires, int(now) + 30),
    )
    approval = dict(
        state="approved",
        approved=True,
        actor=actor.subject,
        impact_scope=["desk:" + desk],
        note="Authenticated desk review",
        payload_digest=reviewed_digest,
    )
    return {**cmd, "params": {**params, "approval": approval}}, grant
