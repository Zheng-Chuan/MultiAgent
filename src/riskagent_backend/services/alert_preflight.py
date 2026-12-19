"""Prepare single desk alerts from repository records, independently of planner prose."""

from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from riskagent_backend.data_access import positions_repository
from riskagent_backend.services.alert_rules_service import evaluate_desk_delta_breach

# Mirrors the existing demo resource. There is no historical limit service yet.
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


def prepare(task: dict) -> dict:
    """A planner cannot assert a position, threshold, severity or authorization."""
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
    if ctx.get("as_of") != "current":
        missing.append("as_of")
    if missing:
        return clarify(*missing)
    desk = desk.strip()
    rows = positions_repository.fetch_positions_by_desk_for_monitoring(desk)
    if not rows or any(
        row.get("desk") != desk or not row.get("position_id") for row in rows
    ):
        return clarify("positions")
    factors = {(r.get("security_id"), r.get("currency")) for r in rows}
    if len(factors) != 1 or not all(next(iter(factors))):
        return clarify("security_id", "currency")
    values = [number(r.get("delta")) for r in rows]
    if None in values or len({r["position_id"] for r in rows}) != len(rows):
        return clarify("position_delta")
    metric = abs(sum(values))
    if metric >= Decimal("1e18"):
        return clarify("metric_precision")
    if metric <= DESK_LIMIT:
        return {
            "decision": "within_limit",
            "summary": "未超过当前绝对 Delta 限额，无需写入告警。",
            "metric_value": str(metric),
            "threshold_value": DESK_LIMIT,
            "rule": RULE,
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
        "rule": RULE,
        "as_of": "current",
        "snapshot_id": fingerprint(source),
        "limit": DESK_LIMIT,
    }
    event_id = "ev1-" + uuid.uuid5(uuid.NAMESPACE_URL, fingerprint(evidence)).hex
    request = str(uuid.uuid5(uuid.NAMESPACE_URL, "request:" + event_id))
    alerts = evaluate_desk_delta_breach(desk, float(metric), DESK_LIMIT, request)
    if not alerts:
        return clarify("metric_precision")
    alert = alerts[0]
    alert["alert_id"] = event_id
    alert.pop("created_at", None)  # generated once at persistence
    alert["breach_amount"] = float(metric - DESK_LIMIT)
    if number(alert["metric_value"]) != metric or invalid_fields(alert):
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
