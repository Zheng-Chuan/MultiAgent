"""Prepare single desk alerts from repository records, independently of planner prose."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, Inexact, InvalidOperation, localcontext
from typing import Any

from riskagent_backend.data_access import positions_repository
from riskagent_backend.services.alert_rules_service import evaluate_desk_delta_breach

# Current demo fallback. Never apply this limit to historical positions.
DESK_LIMIT = 1_000_000
RULE = "risk://limits/global#demo-abs-delta-v1"
REQUIRED = (
    "alert_id",
    "request_id",
    "alert_type",
    "severity",
    "desk",
    "metric_name",
    "metric_value",
    "threshold_value",
    "breach_amount",
    "message",
)


def number(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def invalid_fields(alert: object) -> list[str]:
    if not isinstance(alert, dict):
        return list(REQUIRED)
    numeric = ("metric_value", "threshold_value", "breach_amount")
    missing = [
        k
        for k in REQUIRED
        if k not in numeric
        and (not isinstance(alert.get(k), str) or not alert[k].strip())
    ]
    if str(alert.get("desk")).strip().lower() == "general":
        missing.append("desk")
    if str(alert.get("alert_id", "")).startswith("draft-"):
        missing.append("alert_id")
    for key in ("alert_id", "request_id"):
        if len(str(alert.get(key, ""))) > 36:
            missing.append(key)
    values = [number(alert.get(k)) for k in numeric]
    missing.extend(k for k, v in zip(numeric, values) if v is None)
    # alerts stores DECIMAL(20,2). Never let the database silently round
    # a quantity whose original precision was used to authorize the command.
    for key, value in zip(numeric, values):
        if value is not None and (
            value.copy_abs() >= Decimal("1e18")
            or value != value.quantize(Decimal("0.01"))
        ):
            missing.append(key)
    if not missing and alert["alert_type"] == "DESK_DELTA_BREACH":
        value, limit, excess = values
        if limit <= 0 or excess <= 0 or abs(value) - limit != excess:
            missing.append("breach_amount")
    return missing


def fingerprint(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def clarify(*fields: str) -> dict:
    return {
        "decision": "needs_clarification",
        "missing_fields": list(fields),
        "summary": "请补充或核实 " + "、".join(fields) + "。尚未提交审批或写入告警。",
    }


@dataclass(frozen=True)
class HistoricalBook:
    """Trusted repository export supplied by the host, never the planner."""

    rules: tuple[dict, ...]
    snapshots: tuple[dict, ...]

    def snapshot(self, desk: str, day: str):
        (snapshot,) = [
            s for s in self.snapshots if s["desk"] == desk and s["as_of"] == day
        ]
        return snapshot

    def lookup(self, desk: str, day: str):
        when = date.fromisoformat(day)
        if when.isoformat() != day or when > date.today():
            raise ValueError("invalid as_of")
        snapshot = self.snapshot(desk, day)
        rows = snapshot["positions"]
        if (
            not snapshot["snapshot_id"].strip()
            or not isinstance(rows, (list, tuple))
            or not rows
        ):
            raise ValueError("invalid snapshot")
        (rule,) = [
            r
            for r in self.rules
            if r["desk"] == desk
            and r["metric_name"] == "abs_delta"
            and r["unit"] == "raw_position_delta"
            and r["currency"] == rows[0]["currency"]
            and r["security_id"] == rows[0]["security_id"]
            and date.fromisoformat(r["start"]) <= when < date.fromisoformat(r["end"])
        ]
        # Older books did not carry the source references or row-level date.
        # If present, those dimensions must agree with the authorized rule.
        if any(snapshot.get(k, rule[k]) != rule[k] for k in ("security_id", "currency", "unit")) or any(
            r.get("as_of", day) != day or r.get("unit", rule["unit"]) != rule["unit"]
            for r in rows
        ):
            raise ValueError("snapshot scope mismatch")
        if "positions_ref" in snapshot or "rule_ref" in rule:
            refs = (snapshot.get("positions_ref"), rule.get("rule_ref"))
            if any(not isinstance(ref, dict) or not ref for ref in refs):
                raise ValueError("incomplete source references")
        limit = number(rule["limit"])
        if (
            not rule["version"].strip()
            or limit is None
            or not 0 < limit < Decimal("1e18")
            or limit != number(float(limit))
            or limit != limit.quantize(Decimal("0.01"))
        ):
            raise ValueError("invalid historical limit")
        return rows, float(limit), rule, snapshot["snapshot_id"]


@dataclass(frozen=True)
class VerifiedApproval:
    """Host-only grant from an authenticated approval service for one frozen command.

    Do not deserialize this from task, tool, model, or resume inputs.
    """

    actor: str
    desk: str
    run_id: str
    command_id: str
    payload_digest: str
    expires_at: int

    def allows(self, cmd, params, now):
        actor = params["approval"].get("actor")
        return (
            isinstance(self.actor, str)
            and bool(self.actor.strip())
            and actor == self.actor
            and self.desk == params["alert"]["desk"]
            and self.run_id == cmd.get("run_id")
            and bool(self.run_id)
            and self.command_id == cmd.get("command_id")
            and bool(self.command_id)
            and self.payload_digest == binding(params)
            and type(self.expires_at) is int
            and now < self.expires_at
        )


def missing_context(task: dict, *, history: HistoricalBook | None = None) -> list[str]:
    """Pure prerequisite check shared by intake and the command boundary."""
    payload = task.get("payload") if isinstance(task.get("payload"), dict) else task
    ctx = payload.get("context")
    if not isinstance(ctx, dict):
        ctx = {}
    desk = ctx.get("desk")
    missing = []
    if (
        not isinstance(desk, str)
        or not desk.strip()
        or desk.strip().casefold() == "general"
    ):
        missing.append("desk")
    if ctx.get("metric_name") != "abs_delta":
        missing.append("metric_name")
    day = ctx.get("as_of")
    if day != "current" and (not isinstance(day, str) or history is None):
        missing.append("as_of")
    return missing


def prepare(task: dict, *, history: HistoricalBook | None = None) -> dict:
    """A planner cannot assert a position, threshold, severity or authorization."""
    missing = missing_context(task, history=history)
    if missing:
        return clarify(*missing)
    payload = task.get("payload") if isinstance(task.get("payload"), dict) else task
    desk = payload["context"]["desk"].strip()
    day = payload["context"]["as_of"]
    trace = {}
    if day == "current":
        rows = positions_repository.fetch_positions_by_desk_for_monitoring(desk)
        threshold, rule = DESK_LIMIT, RULE
    else:
        try:
            rows, threshold, record, origin = history.lookup(desk, day)
            rule = record["version"]
            trace = dict(
                position_snapshot=origin,
                rule_digest=fingerprint(record),
                rule_start=record["start"],
                rule_end=record["end"],
            )
            if "rule_ref" in record:
                trace.update(
                    rule_ref=dict(record["rule_ref"]),
                    positions_ref=dict(history.snapshot(desk, day)["positions_ref"]),
                )
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            return clarify("as_of", "snapshot", "rule")
    limit = number(threshold)
    if not rows or any(
        not isinstance(row, dict)
        or row.get("desk") != desk
        or not isinstance(row.get("position_id"), (int, str))
        or not row.get("position_id")
        or isinstance(row["position_id"], bool)
        for row in rows
    ):
        return clarify("positions")
    if any(
        not isinstance(r.get(k), str) or not r[k].strip()
        for r in rows
        for k in ("security_id", "currency")
    ):
        return clarify("security_id", "currency")
    factors = {(r.get("security_id"), r.get("currency")) for r in rows}
    if len(factors) != 1:
        return clarify("security_id", "currency")
    values = [number(r.get("delta")) for r in rows]
    if any(v is None or v.copy_abs() >= Decimal("1e18") for v in values) or len(
        {str(r["position_id"]) for r in rows}
    ) != len(rows):
        return clarify("position_delta")
    # Calculate abs(net), never sum(abs). Fail closed if aggregation rounds.
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            ctx.traps[Inexact] = True
            net = sum(values)
            metric = abs(net)
    except ArithmeticError:
        return clarify("metric_precision")
    if "positions_ref" in trace:
        if any(v != v.quantize(Decimal("0.01")) for v in values):
            return clarify("metric_precision")
        trace["net_delta"] = f"{net:.2f}"
    if metric >= Decimal("1e18"):
        return clarify("metric_precision")
    if metric <= limit:
        return {
            "decision": "within_limit",
            "desk": desk,
            "summary": "未超过指定时点的绝对 Delta 限额，无需写入告警。",
            "metric_value": str(metric),
            "threshold_value": threshold,
            "rule": rule,
            "as_of": day,
            **trace,
        }
    security, currency = next(iter(factors))
    source = sorted(
        (str(r["position_id"]), str(v), str(r.get("entry_date")))
        for r, v in zip(rows, values)
    )
    evidence = {
        "desk": desk,
        "security_id": security,
        "currency": currency,
        "unit": "raw_position_delta",
        "rule": rule,
        "as_of": day,
        **trace,
        "snapshot_id": fingerprint(source),
        "limit": threshold,
    }
    event_id = "ev1-" + uuid.uuid5(uuid.NAMESPACE_URL, fingerprint(evidence)).hex
    request = str(uuid.uuid5(uuid.NAMESPACE_URL, "request:" + event_id))
    alerts = evaluate_desk_delta_breach(desk, float(metric), threshold, request)
    if not alerts:
        return clarify("metric_precision")
    alert = alerts[0]
    alert["alert_id"] = event_id
    alert.pop("created_at", None)  # generated once at persistence
    alert["breach_amount"] = float(metric - limit)
    if (
        number(alert["metric_value"]) != metric
        or number(alert["threshold_value"]) != limit
        or invalid_fields(alert)
    ):
        return clarify("metric_precision")
    return {"decision": "ready", "alert": alert, "evidence": evidence}


def binding(params: dict) -> str:
    return fingerprint(
        [
            "write_alert",
            params["alert"],
            params["alert_evidence"],
            params.get("idempotency_key"),
        ]
    )
