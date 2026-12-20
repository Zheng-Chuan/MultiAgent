from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Any, Callable, Optional

from riskagent_backend.contracts.agent_messages import (
    AGENT_COMMAND_SCHEMA_VERSION,
    AGENT_RECEIPT_SCHEMA_VERSION,
    validate_agent_command,
)
from riskagent_backend.contracts.approval import (
    ensure_approval_transition,
    normalize_approval_request,
)
from riskagent_backend.data_access import alerts_repository
from riskagent_backend.data_access import positions_repository
from riskagent_backend.governance.prompt_guard import tag_untrusted_payload
from riskagent_backend.observability.metrics import inc_counter, observe_ms, set_gauge
from riskagent_backend.observability.otel_genai import record_tool_span
from riskagent_backend.orchestration.observation_tools import (
    observe_chroma_health,
    observe_kafka_lag_estimate,
    observe_mysql_health,
    observe_service_metrics,
)
from riskagent_backend.orchestration.tool_registry import SideEffectPolicy, ToolMeta, get_tool_meta
from riskagent_backend.orchestration.watchdog import get_tool_call_watchdog
from riskagent_backend.services import alert_rules_service
from riskagent_backend.services import alert_preflight
from riskagent_backend.services.breach_service import build_abs_delta_breaches
from riskagent_backend.services.exposure_compute import to_float
from riskagent_backend.services.exposure_service import complete_sum, exposure_report
from riskagent_backend.tools.skill_view_tool import skill_view_handler
from riskagent_backend.tools.tool_helpers import (
    normalize_as_of,
    normalize_limit_offset,
    normalize_positions,
    normalize_str,
    validate_optional_yyyy_mm_dd,
)


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    output: dict[str, Any]
    evidence: dict[str, Any]
    artifacts: list[dict[str, Any]]
    error: Optional[str]
    latency_ms: float


_ENGINEER_ALLOWLIST: dict[str, Callable[[dict[str, Any]], ToolResult]] = {}
_ANALYST_ALLOWLIST: dict[str, Callable[[dict[str, Any]], ToolResult]] = {}
_MANAGER_ALLOWLIST: dict[str, Callable[[dict[str, Any]], ToolResult]] = {}
_ORCHESTRATOR_ALLOWLIST: dict[str, Callable[[dict[str, Any]], ToolResult]] = {}

RBAC_POLICY_VERSION = "rbac_policy.v1"
_RUN_BUDGET_STATE: dict[str, dict[str, int]] = {}


class _IdempotencyCache:
    """Thread-safe bounded TTL cache for side-effect tool idempotency replays."""

    def __init__(self, *, maxsize: int = 1024, ttl_s: float = 3600.0) -> None:
        self._maxsize = max(16, int(maxsize))
        self._ttl_s = max(1.0, float(ttl_s))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()

    def get(self, key: tuple[str, str]) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            expires_at, receipt = item
            if now >= expires_at:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return copy.deepcopy(receipt)

    def set(self, key: tuple[str, str], receipt: dict[str, Any]) -> None:
        expires_at = time.monotonic() + self._ttl_s
        snapshot = copy.deepcopy(receipt)
        with self._lock:
            self._entries[key] = (expires_at, snapshot)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_IDEMPOTENCY_CACHE = _IdempotencyCache()


def reset_idempotency_cache() -> None:
    """Clear side-effect idempotency cache (intended for tests)."""
    _IDEMPOTENCY_CACHE.clear()

_SEVERITY_RANK = {"INFO": 1, "WARNING": 2, "CRITICAL": 3}


def _severity_at_least(actual: Any, minimum: Any) -> bool:
    if not isinstance(actual, str) or not isinstance(minimum, str):
        return False
    a = _SEVERITY_RANK.get(actual.strip().upper())
    m = _SEVERITY_RANK.get(minimum.strip().upper())
    if a is None or m is None:
        return False
    return int(a) >= int(m)


def _get_side_effect_policy(meta: ToolMeta) -> SideEffectPolicy:
    pol = meta.side_effect_policy
    return pol if isinstance(pol, SideEffectPolicy) else SideEffectPolicy()


def _wrap(action: str, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> Callable[[dict[str, Any]], ToolResult]:
    def _inner(params: dict[str, Any]) -> ToolResult:
        start = time.monotonic()
        try:
            out = fn(params)
            latency_ms = (time.monotonic() - start) * 1000.0
            return ToolResult(
                ok=True,
                output={"action": action, "result": out},
                evidence={"action": action},
                artifacts=[{"kind": "tool_result", "action": action}],
                error=None,
                latency_ms=float(latency_ms),
            )
        except Exception as e:  # pylint: disable=broad-except
            latency_ms = (time.monotonic() - start) * 1000.0
            return ToolResult(
                ok=False,
                output={"action": action, "result": None},
                evidence={"action": action},
                artifacts=[{"kind": "tool_error", "action": action}],
                error=str(e),
                latency_ms=float(latency_ms),
            )

    return _inner


def _collect_metrics(_: dict[str, Any]) -> dict[str, Any]:
    return observe_service_metrics()


def _get_service_metrics(_: dict[str, Any]) -> dict[str, Any]:
    return observe_service_metrics()


def _mysql_health(_: dict[str, Any]) -> dict[str, Any]:
    return observe_mysql_health()


def _chroma_health(_: dict[str, Any]) -> dict[str, Any]:
    return observe_chroma_health()


def _kafka_lag(params: dict[str, Any]) -> dict[str, Any]:
    ts = params.get("message_ts_ms")
    out = observe_kafka_lag_estimate(message_ts_ms=int(ts) if isinstance(ts, (int, str)) and str(ts).isdigit() else None)
    lag_ms = out.get("lag_ms")
    if isinstance(lag_ms, int):
        set_gauge("rm_kafka_message_lag_ms", float(lag_ms))
    return out


def _query_positions_by_desk(params: dict[str, Any]) -> dict[str, Any]:
    desk = params.get("desk")
    if not isinstance(desk, str) or not desk.strip():
        raise ValueError("desk required")
    limit, offset = normalize_limit_offset(params.get("limit"), params.get("offset"), default_limit=50)
    start_date = params.get("start_date")
    end_date = params.get("end_date")
    positions = positions_repository.fetch_positions_by_desk(
        desk_name=desk,
        start_date=start_date if isinstance(start_date, str) else None,
        end_date=end_date if isinstance(end_date, str) else None,
        limit=int(limit),
        offset=int(offset),
    )
    normalized_positions = normalize_positions(positions)
    total_delta = complete_sum([pos["delta"] for pos in normalized_positions])
    return {
        "desk": desk,
        "position_count": len(normalized_positions),
        "total_delta": total_delta,
        "delta_scope": "raw_page_sum_no_fx_conversion",
        "page": {"limit": limit, "offset": offset, "start_date": start_date, "end_date": end_date},
        "positions": normalized_positions,
    }


def _query_all_positions(_: dict[str, Any]) -> dict[str, Any]:
    positions = positions_repository.fetch_all_positions()
    normalized_positions = normalize_positions(positions)
    return {
        "position_count": len(normalized_positions),
        "positions": normalized_positions,
    }


def _query_positions_by_trader(params: dict[str, Any]) -> dict[str, Any]:
    trader_id = params.get("trader_id")
    if not isinstance(trader_id, str) or not trader_id.strip():
        raise ValueError("trader_id required")
    start_date = params.get("start_date")
    end_date = params.get("end_date")
    validate_optional_yyyy_mm_dd(start_date if isinstance(start_date, str) else None, "start_date")
    validate_optional_yyyy_mm_dd(end_date if isinstance(end_date, str) else None, "end_date")
    limit, offset = normalize_limit_offset(params.get("limit"), params.get("offset"))
    positions = positions_repository.fetch_positions_by_trader(
        trader_id=trader_id.strip(),
        start_date=start_date if isinstance(start_date, str) else None,
        end_date=end_date if isinstance(end_date, str) else None,
        limit=limit,
        offset=offset,
    )
    normalized_positions = normalize_positions(positions)
    total_delta = complete_sum([pos["delta"] for pos in normalized_positions])
    return {
        "trader_id": trader_id.strip(),
        "position_count": len(normalized_positions),
        "total_delta": total_delta,
        "delta_scope": "raw_page_sum_no_fx_conversion",
        "page": {"limit": limit, "offset": offset, "start_date": start_date, "end_date": end_date},
        "positions": normalized_positions,
        "message": f"未找到交易员 {trader_id.strip()} 的头寸记录." if not normalized_positions else None,
    }


def _calculate_total_delta(_: dict[str, Any]) -> dict[str, Any]:
    rows = positions_repository.fetch_desk_delta_summary()
    desks = [{
        "desk": r["desk"], "position_count": int(r["position_count"]),
        "delta_count": int(r["delta_count"]),
        "desk_delta": float(r["desk_delta"]) if r["desk_delta"] is not None else None,
        "factor_count": int(r["factor_count"]),
        "factor": [r["security_id"], r["currency"]] if r["factor_count"] == 1 else None,
    } for r in rows]
    total = complete_sum([d["desk_delta"] for d in desks]) if desks else None
    return {
        "total_delta": total, "by_desk": desks,
        "observed_at_utc": str(rows[0]["observed_at"]) if rows else None,
        "unit": "raw_position_delta_no_fx_conversion",
        "status": "diagnostic_only" if total is not None else "unavailable",
        "limit_eligible": False,
    }


def _monitor_desk_exposure(params: dict[str, Any]) -> dict[str, Any]:
    desk = normalize_str(params.get("desk") if isinstance(params.get("desk"), str) else None, "")
    if not desk:
        raise ValueError("desk required")

    as_of = normalize_as_of(params.get("as_of") if isinstance(params.get("as_of"), str) else None)
    market_snapshot_url = normalize_str(params.get("market_snapshot_url") if isinstance(params.get("market_snapshot_url"), str) else None, "embedded")
    snapshot = (
        params.get("market_snapshot")
        if isinstance(params.get("market_snapshot"), dict)
        else {}
    )
    abs_delta_limit = to_float(params.get("abs_delta_limit", alert_preflight.DESK_LIMIT))
    if abs_delta_limit is None or abs_delta_limit < 0:
        raise ValueError("abs_delta_limit must be finite and nonnegative")
    positions = positions_repository.fetch_positions_by_desk_for_monitoring(desk)
    report = exposure_report(positions, snapshot, as_of=as_of)
    total_delta = report["total_delta"]
    factors = {(p.get("security_id"), p.get("currency")) for p in positions}
    eligible = bool(positions) and len(factors) == 1 and total_delta is not None and report["pv_usd"] is not None
    breaches, alerts = None, []
    if eligible:
        breaches = build_abs_delta_breaches(total_delta=total_delta, abs_delta_limit=abs_delta_limit)
        alerts = alert_rules_service.evaluate_desk_delta_breach(
            desk=desk, abs_delta=abs(total_delta), threshold=abs_delta_limit,
            request_id=params.get("request_id") or "",
        )
    return {
        "as_of": as_of, "desk": desk, "exposure": report,
        "limits": {"abs_delta_limit": abs_delta_limit,
                   "status": "evaluated" if eligible else "indeterminate",
                   "factor_count": len(factors)},
        "breaches": breaches,
        "alerts": alert_rules_service.format_alerts_for_response(alerts),
        "market_snapshot": {"source_url": market_snapshot_url, "as_of": snapshot.get("as_of"),
                            "snapshot_id": snapshot.get("snapshot_id")},
    }


def _get_recent_alerts(params: dict[str, Any]) -> dict[str, Any]:
    limit = params.get("limit", 10)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    rows = alerts_repository.get_recent_alerts(limit=limit)
    fields = ("alert_id", "alert_type", "severity", "desk", "acknowledged")
    alerts = [
        {**{key: row.get(key) for key in fields}, "created_at": str(row["created_at"])}
        for row in rows
    ]
    return {"alerts": alerts, "count": len(alerts), "limit": limit}


def _search_similar_alerts(params: dict[str, Any]) -> dict[str, Any]:
    from riskagent_backend.knowledge.chroma_store import ChromaVectorStore

    query = params.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query required")
    top_k = params.get("top_k", 5)
    store = ChromaVectorStore()
    results = store.query_alerts(query_text=query, top_k=int(top_k))
    return {
        "query": query,
        "top_k": int(top_k),
        "results": [
            {"alert_id": r.metadata.get("alert_id") or r.doc_id, "similarity": r.similarity, "metadata": r.metadata}
            for r in results
        ],
    }


def _normalize_alert_record(alert: dict[str, Any]) -> dict[str, Any]:
    """Ensure minimal draft alerts carry all columns required by MySQL `alerts`."""
    from datetime import datetime, timezone

    record = dict(alert)
    raw_id = str(record.get("alert_id") or "").strip()
    if len(raw_id) > 36:
        raw_id = raw_id[:36]
    record["alert_id"] = raw_id
    req_id = str(record.get("request_id") or f"req-{raw_id}"[:36]).strip()[:36]
    record.setdefault("request_id", req_id or "req-default")
    record.setdefault("alert_type", "DESK_DELTA_BREACH")
    record.setdefault("severity", "HIGH")
    record.setdefault("desk", "general")
    record.setdefault("trader_id", None)
    record.setdefault("metric_name", "delta")
    record.setdefault("metric_value", 0.0)
    record.setdefault("threshold_value", 0.0)
    record.setdefault("breach_amount", 0.0)
    record.setdefault("message", "risk alert")
    record.setdefault("created_at", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    record.setdefault("acknowledged", False)
    record.setdefault("acknowledged_at", None)
    record.setdefault("acknowledged_by", None)
    return record


def _write_alert(params: dict[str, Any]) -> dict[str, Any]:
    alert = params.get("alert")
    if not isinstance(alert, dict):
        raise ValueError("alert required")
    alert_id = alert.get("alert_id")
    if not isinstance(alert_id, str) or not alert_id.strip():
        raise ValueError("alert_id required")
    normalized = _normalize_alert_record(alert)
    if len(alert_id.strip()) > 36:
        raise ValueError("alert_id exceeds storage limit")
    replay = alerts_repository.save_alert_once(normalized, generated_time="created_at" not in alert)
    return {"saved": True, "alert_id": normalized["alert_id"], "idempotent_replay": replay}


def _submit_alerts(params: dict[str, Any]) -> dict[str, Any]:
    alerts = params.get("alerts")
    if not isinstance(alerts, list):
        raise ValueError("alerts required")
    if not alerts:
        return {"saved": 0}
    records = []
    seen: set[str] = set()
    generated_ids: set[str] = set()
    for alert in alerts:
        raw_id = alert.get("alert_id") if isinstance(alert, dict) else None
        if not isinstance(raw_id, str) or not 1 <= len(raw_id.strip()) <= 36:
            raise ValueError("invalid batch alert_id")
        alert_id = raw_id.strip()
        if alert_id.casefold() in seen:
            raise ValueError("duplicate batch alert_id")
        seen.add(alert_id.casefold())
        if "created_at" not in alert:
            generated_ids.add(alert_id)
        records.append(_normalize_alert_record(alert))
    replay = alerts_repository.save_batch_once(records, generated_ids)
    return {"saved": len(records), "inserted": 0 if replay else len(records), "idempotent_replay": replay}


_ENGINEER_ALLOWLIST.update(
    {
        "collect_metrics": _wrap("collect_metrics", _collect_metrics),
        "get_service_metrics": _wrap("get_service_metrics", _get_service_metrics),
        "mysql_health": _wrap("mysql_health", _mysql_health),
        "chroma_health": _wrap("chroma_health", _chroma_health),
        "kafka_lag": _wrap("kafka_lag", _kafka_lag),
    }
)

_ANALYST_ALLOWLIST.update(
    {
        "query_all_positions": _wrap("query_all_positions", _query_all_positions),
        "query_positions_by_trader": _wrap("query_positions_by_trader", _query_positions_by_trader),
        "calculate_total_delta": _wrap("calculate_total_delta", _calculate_total_delta),
        "monitor_desk_exposure": _wrap("monitor_desk_exposure", _monitor_desk_exposure),
        "get_recent_alerts": _wrap("get_recent_alerts", _get_recent_alerts),
        "search_similar_alerts": _wrap("search_similar_alerts", _search_similar_alerts),
        "query_positions_by_desk": _wrap("query_positions_by_desk", _query_positions_by_desk),
    }
)

_MANAGER_ALLOWLIST.update(
    {
        "write_alert": _wrap("write_alert", _write_alert),
        "submit_alerts": _wrap("submit_alerts", _submit_alerts),
    }
)

_ORCHESTRATOR_ALLOWLIST.update(
    {
        "skill_view": _wrap("skill_view", skill_view_handler),
    }
)


def _is_approved(params: dict[str, Any]) -> bool:
    approval = params.get("approval")
    if not isinstance(approval, dict):
        return False
    return approval.get("approved") is True


def _approval_state_from_params(params: dict[str, Any]) -> str | None:
    approval = params.get("approval")
    if not isinstance(approval, dict):
        return None
    state = approval.get("state")
    return str(state).strip().lower() if isinstance(state, str) and state.strip() else None


def _derive_command_impact_scope(params: dict[str, Any]) -> list[str]:
    impact_scope: list[str] = []
    approval = params.get("approval") if isinstance(params.get("approval"), dict) else {}
    raw_scope = approval.get("impact_scope")
    if isinstance(raw_scope, list):
        impact_scope.extend(str(item).strip() for item in raw_scope if isinstance(item, str) and item.strip())
    elif isinstance(raw_scope, str) and raw_scope.strip():
        impact_scope.append(raw_scope.strip())

    alert = params.get("alert") if isinstance(params.get("alert"), dict) else {}
    if isinstance(alert.get("desk"), str) and alert.get("desk"):
        impact_scope.append(f"desk:{alert['desk']}")
    if isinstance(params.get("desk"), str) and params.get("desk"):
        impact_scope.append(f"desk:{params['desk']}")
    if isinstance(params.get("trader_id"), str) and params.get("trader_id"):
        impact_scope.append(f"trader:{params['trader_id']}")
    if not impact_scope:
        impact_scope.append("system")
    return list(dict.fromkeys(impact_scope))


def _build_command_approval_request(*, cmd: dict[str, Any], meta: ToolMeta | None) -> dict[str, Any] | None:
    if meta is None or meta.capability != "side_effect":
        return None
    policy = _get_side_effect_policy(meta)
    if not policy.require_approval:
        return None

    params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
    approval = params.get("approval") if isinstance(params.get("approval"), dict) else {}
    event = params.get("_event") if isinstance(params.get("_event"), dict) else {}
    risk_level = approval.get("risk_level") or event.get("severity") or "HIGH"
    recommended_action = approval.get("recommended_action") or f"approve command {cmd.get('action')}"
    reason = approval.get("reason") or f"command {cmd.get('action')} requires approval"
    return normalize_approval_request(
        {
            "level": "command",
            "approval_id": f"command:{cmd.get('command_id')}",
            "command_id": cmd.get("command_id"),
            "tool_name": cmd.get("action"),
            "reason": reason,
            "risk_level": risk_level,
            "impact_scope": _derive_command_impact_scope(params),
            "recommended_action": recommended_action,
        }
    )


def _is_allowed_by_role(*, meta: ToolMeta, target_agent: str) -> bool:
    if target_agent in ("system_engineer", "risk_analyst", "orchestrator"):
        return meta.capability == "read_only"
    if target_agent == "manager":
        return meta.capability in ("read_only", "side_effect")
    return False


def _is_allowed_by_meta(*, meta: ToolMeta, target_agent: str) -> bool:
    if isinstance(meta.allowed_targets, tuple) and len(meta.allowed_targets) > 0:
        return target_agent in set(meta.allowed_targets)
    if meta.owner in {"system_engineer", "risk_analyst", "manager", "orchestrator"}:
        return target_agent == meta.owner
    return True


def _classify_failure(*, error: str | None, status: str) -> str | None:
    if status == "completed":
        return None
    if error in {
        "approval_required",
        "approval_reason_required",
        "approval_rejected",
        "approval_expired",
        "rbac_denied",
        "policy_denied",
        "watchdog_repeated_tool_call",
    }:
        return "permission"
    if error in {"invalid_command", "alert required", "alert_id required", "alerts required", "desk required", "trader_id required", "query required"}:
        return "validation"
    if error in {"unknown_action", "handler_missing"}:
        return "dependency"
    if error == "tool_timeout":
        return "timeout"
    return "runtime"


def _resolve_retry_budget(cmd: dict[str, Any], params: dict[str, Any]) -> int:
    retry_budget = cmd.get("retry_budget", params.get("retry_budget", 0))
    return int(retry_budget) if isinstance(retry_budget, int) and retry_budget >= 0 else 0


def _build_approval_trace(*, meta: ToolMeta | None, params: dict[str, Any], ok: bool, error: str | None) -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    if meta is None or meta.capability != "side_effect":
        return {
            "required": False,
            "current_state": "not_required",
            "history": [{"state": "not_required", "ts_ms": now_ms, "reason": "read_only_tool"}],
        }

    policy = _get_side_effect_policy(meta)
    if not policy.require_approval:
        return {
            "required": False,
            "current_state": "not_required",
            "history": [{"state": "not_required", "ts_ms": now_ms, "reason": "policy_does_not_require_approval"}],
        }

    history: list[dict[str, Any]] = [
        {"state": "pending", "ts_ms": now_ms, "reason": "side_effect_requires_approval"}
    ]
    approval = params.get("approval") if isinstance(params.get("approval"), dict) else {}
    actor = approval.get("actor") if isinstance(approval.get("actor"), str) else approval.get("approved_by")

    explicit_state = _approval_state_from_params(params)
    if explicit_state == "rejected" or error == "approval_rejected":
        ensure_approval_transition("pending", "rejected")
        history.append({"state": "rejected", "ts_ms": now_ms, "reason": "approval_rejected", "actor": actor})
        current_state = "rejected"
    elif explicit_state == "expired" or error == "approval_expired":
        ensure_approval_transition("pending", "expired")
        history.append({"state": "expired", "ts_ms": now_ms, "reason": "approval_expired", "actor": actor})
        current_state = "expired"
    elif _is_approved(params):
        ensure_approval_transition("pending", "approved")
        history.append({"state": "approved", "ts_ms": now_ms, "reason": "approval_granted", "actor": actor})
        if ok:
            ensure_approval_transition("approved", "resumed")
            history.append({"state": "resumed", "ts_ms": now_ms, "reason": "command_executed_after_approval", "actor": actor})
            current_state = "resumed"
        else:
            current_state = "approved"
    else:
        current_state = "pending"

    return {
        "required": True,
        "current_state": current_state,
        "history": history,
    }


def _resolve_budget_limits(cmd: dict[str, Any], params: dict[str, Any]) -> dict[str, int]:
    raw = params.get("_budget")
    if not isinstance(raw, dict):
        return {}
    limits: dict[str, int] = {}
    tool_call_limit = raw.get("tool_call_limit")
    side_effect_limit = raw.get("side_effect_limit")
    if isinstance(tool_call_limit, int) and tool_call_limit >= 0:
        limits["tool_call_limit"] = tool_call_limit
    if isinstance(side_effect_limit, int) and side_effect_limit >= 0:
        limits["side_effect_limit"] = side_effect_limit
    return limits


def _reserve_budget(*, cmd: dict[str, Any], meta: ToolMeta) -> tuple[bool, dict[str, Any] | None]:
    run_id = cmd.get("run_id")
    params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
    if not isinstance(run_id, str) or not run_id.strip():
        return True, None

    limits = _resolve_budget_limits(cmd, params)
    if not limits:
        return True, None

    state = _RUN_BUDGET_STATE.setdefault(run_id, {"tool_calls": 0, "side_effect_calls": 0})
    next_tool_calls = int(state.get("tool_calls", 0)) + 1
    next_side_effect_calls = int(state.get("side_effect_calls", 0)) + (1 if meta.capability == "side_effect" else 0)

    tool_call_limit = limits.get("tool_call_limit")
    if tool_call_limit is not None and next_tool_calls > tool_call_limit:
        return False, {
            "reason": "tool_budget_exceeded",
            "budget": {
                "tool_call_limit": tool_call_limit,
                "tool_calls": state.get("tool_calls", 0),
                "next_tool_calls": next_tool_calls,
            },
        }

    side_effect_limit = limits.get("side_effect_limit")
    if side_effect_limit is not None and next_side_effect_calls > side_effect_limit:
        return False, {
            "reason": "side_effect_budget_exceeded",
            "budget": {
                "side_effect_limit": side_effect_limit,
                "side_effect_calls": state.get("side_effect_calls", 0),
                "next_side_effect_calls": next_side_effect_calls,
            },
        }

    state["tool_calls"] = next_tool_calls
    state["side_effect_calls"] = next_side_effect_calls
    return True, {
        "budget": {
            "tool_call_limit": tool_call_limit,
            "side_effect_limit": side_effect_limit,
            "tool_calls": state["tool_calls"],
            "side_effect_calls": state["side_effect_calls"],
        }
    }


def _resolve_approval_state(*, meta: ToolMeta, params: dict[str, Any], ok: bool, error: str | None) -> str:
    if meta.capability != "side_effect":
        return "not_required"
    if not _get_side_effect_policy(meta).require_approval:
        return "not_required"
    explicit_state = _approval_state_from_params(params)
    if explicit_state == "rejected" or error == "approval_rejected":
        return "rejected"
    if explicit_state == "expired" or error == "approval_expired":
        return "expired"
    if _is_approved(params):
        return "resumed" if ok else "approved_but_failed"
    if error == "approval_required":
        return "pending"
    return "pending"


def _build_receipt(
    *,
    cmd: dict[str, Any],
    meta: ToolMeta | None,
    ok: bool,
    latency_ms: float,
    evidence: dict[str, Any],
    artifacts: list[dict[str, Any]],
    error: str | None,
    outputs: dict[str, Any] | None,
    status: str,
    retry_count: int = 0,
    retry_budget: int = 0,
    failure_classification: str | None = None,
) -> dict[str, Any]:
    tool_name = str(cmd.get("action") or "")
    params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
    target_agent = cmd.get("target_agent")
    side_effect = bool(meta is not None and meta.capability == "side_effect")
    approval_state = _resolve_approval_state(meta=meta, params=params, ok=ok, error=error) if meta is not None else "unknown"
    approval_trace = _build_approval_trace(meta=meta, params=params, ok=ok, error=error)
    approval_request = _build_command_approval_request(cmd=cmd, meta=meta)
    if error == "needs_clarification":
        approval_state, approval_request = "not_required", None
        approval_trace = {"required": False, "current_state": "not_required", "history": []}
    if (approval_request and tool_name == "write_alert" and error == "approval_required"
            and isinstance(params.get("alert_evidence"), dict) and params.get("alert")):
        approval_request["payload_digest"] = alert_preflight.binding(params)
        approval_request["evidence"] = dict(params["alert_evidence"])
    normalized_outputs = (
        tag_untrusted_payload(outputs, source_type="tool_output")
        if isinstance(outputs, dict)
        else None
    )
    tagged_evidence = tag_untrusted_payload(dict(evidence), source_type="tool_output")
    receipt = {
        "schema_version": AGENT_RECEIPT_SCHEMA_VERSION,
        "run_id": cmd.get("run_id"),
        "command_id": cmd.get("command_id"),
        "target_agent": target_agent,
        "action": tool_name,
        "tool_name": tool_name,
        "inputs": dict(params),
        "outputs": normalized_outputs,
        "status": status,
        "ok": bool(ok),
        "latency_ms": float(latency_ms),
        "evidence": tagged_evidence,
        "artifacts": list(artifacts),
        "error": error,
        "output": normalized_outputs,
        "trust_level": "untrusted",
        "source_type": "tool_output",
        "side_effect": side_effect,
        "approval_state": approval_state,
        "approval_trace": approval_trace,
        "approval_request": approval_request,
        "failure_classification": failure_classification or _classify_failure(error=error, status=status),
        "retry_count": int(retry_count),
        "retry_budget": int(retry_budget),
        "timeout_ms": int(cmd.get("timeout_ms") or 0),
    }
    try:
        record_tool_span(
            tool_name=tool_name,
            command_id=str(cmd.get("command_id") or ""),
            run_id=str(cmd.get("run_id") or ""),
            target_agent=str(target_agent or ""),
            capability=meta.capability if meta is not None else "unknown",
            side_effect=side_effect,
            approval_state=approval_state,
            status=status,
            ok=bool(ok),
            error=error,
            idempotent_replay=bool(evidence.get("idempotent_replay")),
            latency_ms=float(latency_ms),
        )
    except Exception:
        pass
    return receipt


def _execute_handler_with_timeout(
    *,
    handler: Callable[[dict[str, Any]], ToolResult],
    params: dict[str, Any],
    timeout_ms: int,
) -> ToolResult:
    timeout_seconds = float(timeout_ms) / 1000.0 if timeout_ms > 0 else None
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(handler, params)
    try:
        if timeout_seconds is None:
            return future.result()
        return future.result(timeout=timeout_seconds)
    except FutureTimeoutError:
        future.cancel()
        return ToolResult(
            ok=False,
            output={"action": params.get("_action"), "result": None},
            evidence={"reason": "tool_timeout"},
            artifacts=[{"kind": "tool_timeout"}],
            error="tool_timeout",
            latency_ms=float(timeout_ms),
        )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _should_retry(
    *,
    failure_classification: str | None,
    attempt_index: int,
    retry_budget: int,
    side_effect: bool = False,
) -> bool:
    if side_effect:
        return False
    if attempt_index >= retry_budget:
        return False
    return failure_classification in {"runtime", "timeout", "dependency"}


def execute_agent_command(
    cmd: dict[str, Any], *, verified_approval: alert_preflight.VerifiedApproval | None = None
) -> dict[str, Any]:
    started = time.monotonic()
    ok_cmd, errors = validate_agent_command(cmd)
    params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
    retry_budget = _resolve_retry_budget(cmd, params)
    if not ok_cmd:
        inc_counter("rm_agent_command_invalid_total")
        return _build_receipt(
            cmd=cmd,
            meta=None,
            ok=False,
            latency_ms=0.0,
            evidence={"command_errors": errors},
            artifacts=[],
            error="invalid_command",
            outputs=None,
            status="failed",
            retry_budget=retry_budget,
        )

    action = cmd.get("action")
    target = cmd.get("target_agent")
    timeout_ms = int(cmd.get("timeout_ms") or 0)

    meta = get_tool_meta(str(action))
    if meta is None:
        inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
        return _build_receipt(
            cmd=cmd,
            meta=None,
            ok=False,
            latency_ms=0.0,
            evidence={"action": action, "timeout_ms": timeout_ms, "reason": "unknown_action", "policy_version": RBAC_POLICY_VERSION},
            artifacts=[],
            error="unknown_action",
            outputs=None,
            status="failed",
            retry_budget=retry_budget,
        )

    if not _is_allowed_by_role(meta=meta, target_agent=str(target)):
        inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
        inc_counter("rm_rbac_denied_total", labels={"target_agent": str(target), "action": str(action), "capability": meta.capability})
        return _build_receipt(
            cmd=cmd,
            meta=meta,
            ok=False,
            latency_ms=0.0,
            evidence={
                "action": action,
                "timeout_ms": timeout_ms,
                "reason": "rbac_denied",
                "capability": meta.capability,
                "policy_version": RBAC_POLICY_VERSION,
            },
            artifacts=[],
            error="rbac_denied",
            outputs=None,
            status="failed",
            retry_budget=retry_budget,
        )

    if not _is_allowed_by_meta(meta=meta, target_agent=str(target)):
        inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
        inc_counter("rm_rbac_denied_total", labels={"target_agent": str(target), "action": str(action), "capability": meta.capability})
        return _build_receipt(
            cmd=cmd,
            meta=meta,
            ok=False,
            latency_ms=0.0,
            evidence={
                "action": action,
                "timeout_ms": timeout_ms,
                "reason": "role_not_allowed",
                "capability": meta.capability,
                "owner": meta.owner,
                "allowed_targets": list(meta.allowed_targets) if isinstance(meta.allowed_targets, tuple) else None,
                "policy_version": RBAC_POLICY_VERSION,
            },
            artifacts=[],
            error="rbac_denied",
            outputs=None,
            status="failed",
            retry_budget=retry_budget,
        )

    if meta.capability == "side_effect":
        pol = _get_side_effect_policy(meta)
        ev = params.get("_event") if isinstance(params.get("_event"), dict) else {}
        severity = ev.get("severity") if isinstance(ev, dict) else None
        if pol.min_severity is not None and isinstance(severity, str) and not _severity_at_least(severity, pol.min_severity):
            inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
            return _build_receipt(
                cmd=cmd,
                meta=meta,
                ok=False,
                latency_ms=0.0,
                evidence={
                    "action": action,
                    "timeout_ms": timeout_ms,
                    "reason": "min_severity_not_met",
                    "capability": meta.capability,
                    "min_severity": pol.min_severity,
                    "severity": severity,
                    "policy_version": RBAC_POLICY_VERSION,
                },
                artifacts=[],
                error="policy_denied",
                outputs=None,
                status="failed",
                retry_budget=retry_budget,
            )
        if pol.require_reason and _is_approved(params):
            approval = params.get("approval") if isinstance(params.get("approval"), dict) else {}
            note = approval.get("note") if isinstance(approval, dict) else None
            if not isinstance(note, str) or not note.strip():
                inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
                inc_counter("rm_approval_required_total", labels={"target_agent": str(target), "action": str(action)})
                return _build_receipt(
                    cmd=cmd,
                    meta=meta,
                    ok=False,
                    latency_ms=0.0,
                    evidence={
                        "action": action,
                        "timeout_ms": timeout_ms,
                        "reason": "approval_reason_required",
                        "capability": meta.capability,
                        "policy_version": RBAC_POLICY_VERSION,
                    },
                    artifacts=[],
                    error="approval_reason_required",
                    outputs=None,
                    status="failed",
                    retry_budget=retry_budget,
                )

        explicit_approval_state = _approval_state_from_params(params)
        if explicit_approval_state == "rejected":
            inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
            return _build_receipt(
                cmd=cmd,
                meta=meta,
                ok=False,
                latency_ms=0.0,
                evidence={
                    "action": action,
                    "timeout_ms": timeout_ms,
                    "reason": "approval_rejected",
                    "capability": meta.capability,
                    "policy_version": RBAC_POLICY_VERSION,
                },
                artifacts=[],
                error="approval_rejected",
                outputs=None,
                status="blocked",
                retry_budget=retry_budget,
            )
        if explicit_approval_state == "expired":
            inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
            return _build_receipt(
                cmd=cmd,
                meta=meta,
                ok=False,
                latency_ms=0.0,
                evidence={
                    "action": action,
                    "timeout_ms": timeout_ms,
                    "reason": "approval_expired",
                    "capability": meta.capability,
                    "policy_version": RBAC_POLICY_VERSION,
                },
                artifacts=[],
                error="approval_expired",
                outputs=None,
                status="blocked",
                retry_budget=retry_budget,
            )

    if action == "write_alert":
        missing = alert_preflight.invalid_fields(params.get("alert"))
        if missing:
            return _build_receipt(
                cmd=cmd, meta=meta, ok=False, latency_ms=0.0, evidence={"missing_fields": missing},
                artifacts=[], error="needs_clarification", outputs=alert_preflight.clarify(*missing),
                status="blocked", failure_classification="validation", retry_budget=retry_budget,
            )
        if (params["alert"]["alert_id"].startswith("ev1-") or "alert_evidence" in params
                or params["alert"]["metric_name"] == "abs_delta"):
            if (not isinstance(params.get("alert_evidence"), dict) or not params["alert_evidence"]
                    or not params.get("idempotency_key") or cmd.get("idempotency_key") != params["idempotency_key"]):
                return _build_receipt(
                    cmd=cmd, meta=meta, ok=False, latency_ms=0.0, evidence={"reason": "missing_binding"},
                    artifacts=[], error="approval_rejected", outputs=None, status="blocked", retry_budget=retry_budget,
                )
        if "alert_evidence" in params and _is_approved(params):
            approval = params.get("approval") or {}
            if (approval.get("payload_digest") != alert_preflight.binding(params)
                    or approval.get("impact_scope") != ["desk:" + params["alert"]["desk"]]
                    or not isinstance(verified_approval, alert_preflight.VerifiedApproval)
                    or not verified_approval.allows(cmd, params, time.time())):
                return _build_receipt(
                    cmd=cmd, meta=meta, ok=False, latency_ms=0.0, evidence={"reason": "scope_or_payload_changed"},
                    artifacts=[], error="approval_rejected", outputs=None, status="blocked", retry_budget=retry_budget,
                )

    if meta.capability == "side_effect" and _get_side_effect_policy(meta).require_approval and not _is_approved(params):
        inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
        inc_counter("rm_approval_required_total", labels={"target_agent": str(target), "action": str(action)})
        return _build_receipt(
            cmd=cmd,
            meta=meta,
            ok=False,
            latency_ms=0.0,
            evidence={
                "action": action,
                "timeout_ms": timeout_ms,
                "reason": "approval_required",
                "capability": meta.capability,
                "policy_version": RBAC_POLICY_VERSION,
            },
            artifacts=[],
            error="approval_required",
            outputs=None,
            status="blocked",
            retry_budget=retry_budget,
        )

    allowlist = (
        _ENGINEER_ALLOWLIST
        if target == "system_engineer"
        else _ANALYST_ALLOWLIST
        if target == "risk_analyst"
        else _MANAGER_ALLOWLIST
        if target == "manager"
        else _ORCHESTRATOR_ALLOWLIST
        if target == "orchestrator"
        else {}
    )
    handler = allowlist.get(action)
    if handler is None:
        inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
        return _build_receipt(
            cmd=cmd,
            meta=meta,
            ok=False,
            latency_ms=0.0,
            evidence={
                "action": action,
                "timeout_ms": timeout_ms,
                "reason": "handler_missing",
                "capability": meta.capability,
                "policy_version": RBAC_POLICY_VERSION,
            },
            artifacts=[],
            error="handler_missing",
            outputs=None,
            status="failed",
            retry_budget=retry_budget,
        )

    raw_idem_key = cmd.get("idempotency_key") or params.get("idempotency_key")
    idempotency_key = raw_idem_key.strip() if isinstance(raw_idem_key, str) and raw_idem_key.strip() else None
    idem_cache_key: tuple[str, str] | None = None
    if meta.capability == "side_effect" and idempotency_key is not None:
        idem_cache_key = (str(action), idempotency_key)
        cached_receipt = _IDEMPOTENCY_CACHE.get(idem_cache_key)
        if cached_receipt is not None:
            if cached_receipt.pop("_alert_payload", None) != params.get("alert" if action == "write_alert" else "alerts"):
                return _build_receipt(
                    cmd=cmd, meta=meta, ok=False, latency_ms=0.0,
                    evidence={"action": action, "reason": "idempotency_payload_conflict"},
                    artifacts=[], error="idempotency_payload_conflict", outputs=None,
                    status="blocked", retry_budget=retry_budget,
                )
            replay_evidence = tag_untrusted_payload(
                dict(cached_receipt.get("evidence") or {}),
                source_type="tool_output",
            )
            replay_evidence["idempotent_replay"] = True
            replay_evidence["idempotency_key"] = idempotency_key
            cached_receipt["run_id"] = cmd.get("run_id")
            cached_receipt["command_id"] = cmd.get("command_id")
            cached_receipt["latency_ms"] = 0.0
            cached_receipt["evidence"] = replay_evidence
            inc_counter(
                "rm_agent_command_idempotent_replay_total",
                labels={"target_agent": str(target), "action": str(action)},
            )
            try:
                record_tool_span(
                    tool_name=str(action),
                    command_id=str(cmd.get("command_id") or ""),
                    run_id=str(cmd.get("run_id") or ""),
                    target_agent=str(target),
                    capability=meta.capability,
                    side_effect=True,
                    approval_state=str(cached_receipt.get("approval_state") or "resumed"),
                    status=str(cached_receipt.get("status") or "completed"),
                    ok=bool(cached_receipt.get("ok", True)),
                    error=cached_receipt.get("error"),
                    idempotent_replay=True,
                    latency_ms=0.0,
                )
            except Exception:
                pass
            return cached_receipt

    watchdog_ok, watchdog_evidence = get_tool_call_watchdog().check_and_record(
        run_id=str(cmd.get("run_id") or ""),
        target_agent=str(target),
        action=str(action),
        params=params,
    )
    if not watchdog_ok:
        inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
        return _build_receipt(
            cmd=cmd,
            meta=meta,
            ok=False,
            latency_ms=0.0,
            evidence={
                "action": action,
                "timeout_ms": timeout_ms,
                "capability": meta.capability,
                "policy_version": RBAC_POLICY_VERSION,
                **watchdog_evidence,
            },
            artifacts=[],
            error="watchdog_repeated_tool_call",
            outputs=None,
            status="blocked",
            retry_budget=retry_budget,
            failure_classification="permission",
        )

    allowed_budget, budget_evidence = _reserve_budget(cmd=cmd, meta=meta)
    if not allowed_budget:
        inc_counter("rm_agent_command_denied_total", labels={"target_agent": str(target), "action": str(action)})
        budget_reason = budget_evidence.get("reason") if isinstance(budget_evidence, dict) else "tool_budget_exceeded"
        evidence = {
            "action": action,
            "timeout_ms": timeout_ms,
            "reason": budget_reason,
            "capability": meta.capability,
            "policy_version": RBAC_POLICY_VERSION,
        }
        if isinstance(budget_evidence, dict):
            evidence.update(budget_evidence)
        return _build_receipt(
            cmd=cmd,
            meta=meta,
            ok=False,
            latency_ms=0.0,
            evidence=evidence,
            artifacts=[],
            error=str(budget_reason),
            outputs=None,
            status="failed",
            retry_budget=retry_budget,
        )

    is_side_effect = meta.capability == "side_effect"
    effective_retry_budget = 0 if is_side_effect else retry_budget
    attempts = 0
    retry_records: list[dict[str, Any]] = []
    result: ToolResult | None = None
    working_params = dict(params)
    working_params["_action"] = str(action)
    while attempts <= effective_retry_budget:
        attempts += 1
        result = _execute_handler_with_timeout(
            handler=handler,
            params=working_params,
            timeout_ms=timeout_ms,
        )
        failure_classification = _classify_failure(
            error=result.error,
            status="completed" if result.ok else "failed",
        )
        retry_records.append(
            {
                "attempt": attempts,
                "ok": bool(result.ok),
                "error": result.error,
                "failure_classification": failure_classification,
            }
        )
        if result.ok or not _should_retry(
            failure_classification=failure_classification,
            attempt_index=attempts - 1,
            retry_budget=effective_retry_budget,
            side_effect=is_side_effect,
        ):
            break

    assert result is not None
    evidence = dict(result.evidence)
    if action == "write_alert" and result.ok and isinstance(result.output, dict):
        if (result.output.get("result") or {}).get("idempotent_replay"):
            evidence["idempotent_replay"] = True
            evidence["replay_source"] = "persisted_alert"
    if isinstance(budget_evidence, dict):
        evidence.update(budget_evidence)
    if idempotency_key is not None:
        evidence["idempotency_key"] = idempotency_key
    evidence["retry_records"] = retry_records
    if is_side_effect:
        inc_counter(
            "rm_side_effect_executed_total",
            labels={"target_agent": str(target), "action": str(action), "ok": str(bool(result.ok)).lower()},
        )
    observe_ms("rm_agent_command", (time.monotonic() - started) * 1000.0, labels={"target_agent": str(target), "action": str(action)})
    inc_counter("rm_agent_command_total", labels={"target_agent": str(target), "action": str(action), "ok": str(bool(result.ok)).lower()})
    receipt = _build_receipt(
        cmd=cmd,
        meta=meta,
        ok=bool(result.ok),
        latency_ms=float(result.latency_ms),
        evidence=evidence,
        artifacts=list(result.artifacts),
        error=result.error,
        outputs=dict(result.output) if isinstance(result.output, dict) else None,
        status="completed" if result.ok else "failed",
        retry_count=max(0, attempts - 1),
        retry_budget=effective_retry_budget,
        failure_classification=_classify_failure(
            error=result.error,
            status="completed" if result.ok else "failed",
        ),
    )
    if is_side_effect and result.ok and idem_cache_key is not None:
        payload = params.get("alert" if action == "write_alert" else "alerts")
        _IDEMPOTENCY_CACHE.set(idem_cache_key, {**receipt, "_alert_payload": payload})
    return receipt


def new_agent_command(
    *,
    run_id: str,
    command_id: str,
    target_agent: str,
    action: str,
    params: dict[str, Any],
    timeout_ms: int,
    expected_output_schema: str,
    retry_budget: int = 0,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    cmd: dict[str, Any] = {
        "schema_version": AGENT_COMMAND_SCHEMA_VERSION,
        "run_id": run_id,
        "command_id": command_id,
        "target_agent": target_agent,
        "action": action,
        "params": params,
        "timeout_ms": int(timeout_ms),
        "expected_output_schema": expected_output_schema,
        "retry_budget": int(retry_budget),
    }
    if isinstance(idempotency_key, str) and idempotency_key.strip():
        cmd["idempotency_key"] = idempotency_key.strip()
    return cmd
