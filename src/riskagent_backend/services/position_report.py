"""Public position pages derived from completed tool reads, never from generated prose."""
from __future__ import annotations

import math
import re
from typing import Any

SCOPES = {"query_positions_by_trader": "trader_id", "query_positions_by_desk": "desk", "query_all_positions": None}
POSITION_QUERIES = frozenset(SCOPES)


def _label(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and len(value) <= 128


def _amount(value: Any) -> bool:
    return value is None or (type(value) in (int, float) and math.isfinite(value))


def legacy_delta_summary(receipt: dict) -> str | None:
    """Preserve only the two historical scalar fields, never rows or a success state."""
    if receipt.get("tool_name") != "query_positions_by_trader" or any(
        k in receipt for k in ("ok", "status", "error", "approval_state", "side_effect")
    ):
        return None
    data = receipt.get("outputs")
    if not isinstance(data, dict) or set(data) != {"trader_id", "net_delta"}:
        return None
    trader, delta = data["trader_id"], data["net_delta"]
    if (not _label(trader) or not re.fullmatch(r"[A-Za-z0-9_.-]+", trader)
            or trader.lower().startswith("sk-") or delta is None or not _amount(delta)):
        return None
    return f"历史汇总（未核验） {trader} · 净 Delta {delta}"


def in_scope(action: str, receipt: dict, data: dict) -> bool:
    """A successful read must agree with the scope of the dispatched command."""
    if receipt.get("side_effect") is not False or receipt.get("action") != action:
        return False
    scope = SCOPES[action]
    params = receipt.get("inputs")
    return not scope or (isinstance(params, dict) and _label(params.get(scope))
                         and params[scope].strip() == data.get(scope))


def position_page(action: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Keep the authorized page boundary. Never fetch missing rows or expand its scope."""
    rows = data.get("positions")
    if not isinstance(rows, list) or type(data.get("position_count")) is not int or data["position_count"] != len(rows):
        return None
    page = data.get("page", {})
    if not isinstance(page, dict):
        return None
    offset = page.get("offset", 0)
    limit = page.get("limit", 1000)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        return None
    scope = SCOPES[action]
    if scope and (not _label(data.get(scope)) or len(rows) > limit or not {"limit", "offset"} <= page.keys()):
        return None
    items = []
    for row in rows[:limit]:
        if not isinstance(row, dict) or (scope and row.get(scope) != data[scope]):
            return None
        if not _label(row.get("position_id")) or not _label(row.get("desk")) or not _amount(row.get("delta")):
            return None
        items.append({k: row.get(k) for k in ("position_id", "desk", "delta")})
    result = dict(action=action, offset=offset, limit=limit, position_count=len(items), positions=items,
                  possibly_more=len(items) == limit if scope else len(rows) > limit)
    if scope:
        result[scope] = data[scope]
        if "total_delta" in data and _amount(data["total_delta"]) and data.get("delta_scope") == "raw_page_sum_no_fx_conversion":
            result.update(total_delta=data["total_delta"], delta_scope=data["delta_scope"])
    return result


def add_position_reports(payload: dict, output: dict) -> None:
    reads = output.get("business_reads")
    if not isinstance(reads, list) or output.get("decision") or output.get("task_graph_completed") is not True:
        return
    seen = set()
    for read in reads:
        if not isinstance(read, dict) or read.get("trust_level") != "untrusted":
            continue
        key, action, data = read.get("command_id"), read.get("action"), read.get("result")
        if not _label(key) or key in seen or not isinstance(action, str) or action not in POSITION_QUERIES or not isinstance(data, dict):
            continue
        page = position_page(action, data)
        if page is None:
            continue
        seen.add(key)
        pages = payload.setdefault("position_pages", [])
        pages.append(page)
        title = page.get("trader_id") or page.get("desk") or "持仓查询"
        lines = [f'本页 {page["position_count"]} 笔，起始偏移 {page["offset"]}。']
        if "total_delta" in page:
            total = page["total_delta"]
            lines.append(f'本页原始 Delta 合计（未折汇） {total if total is not None else "缺失"}。')
        for item in page["positions"]:
            delta = item["delta"]
            lines.append(f'{item["position_id"]} · {item["desk"]} · Delta {delta if delta is not None else "缺失"}')
        if page["possibly_more"]:
            lines.append("仅展示本页，可能还有后续持仓。")
        payload.setdefault("artifacts", []).append(dict(
            id=f"positions-{len(pages)}", type="document", title=f"{title} 持仓明细", content="\n".join(lines)
        ))
