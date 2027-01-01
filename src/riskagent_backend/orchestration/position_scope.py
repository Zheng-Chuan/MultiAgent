"""A planner may narrow a position read, never silently expand its requested scope."""
from __future__ import annotations

import re

from riskagent_backend.data_access.positions_repository import fetch_position_desks

_TRADER = re.compile(r"(?<![a-z0-9_-])TRADER-\d+(?![a-z0-9_-])", re.I)
_DESK = re.compile(r"交易台|交易桌|(?<![a-z])desks?(?![a-z])", re.I)
# A projected column in a list is not another row filter.
_DESK_COLUMN = re.compile(
    r"(?:所属|所在|归属|对应)(?:交易台|交易桌)|"
    r"(?:[,，、]|列出|显示|展示|include\b|show\b)\s*(?:交易台|交易桌|desk)(?=\s*(?:[,，、。.]|和|与|and\b|$))", re.I
)
# A generic reference may use the bound context. Anything that could be
# a desk name (including non-Latin names) still has to match the catalogue.
_CONTEXT_DESK = re.compile(
    r"(?:请|帮我|只读|检查|查看|查询|核对|列出|显示|当前|本|该|这个|绑定的|check|show|list|the|current|this|\s)*"
    r"(?:交易台|交易桌|desk)(?:的|头寸|风险|持仓|明细|敞口|positions?|exposures?|risk|[\s.。?？])*", re.I
)
_BOOK = re.compile(r"全行|全公司|全机构|所有交易台|全部交易台|\b(?:all desks|bank.wide|firm.wide|entire book)\b", re.I)


def trader_ids(text: str) -> set[str]:
    return {value.upper() for value in _TRADER.findall(text)}


def bind_position_query(task: dict, action: str, params: dict) -> tuple[str, dict] | None:
    """Resolve a single scope before dispatch. Conflicts require clarification."""
    payload = task.get("payload") or {}
    if not isinstance(payload, dict):
        return None
    context = payload.get("context") or task.get("context") or {}
    text = str(payload.get("content") or task.get("content") or "").strip()
    traders = trader_ids(text)
    if len(traders) > 1:
        return None
    desks = set()
    for fields in (context, params):
        if not isinstance(fields, dict):
            return None
        if fields.get("trader_id"):
            traders.add(str(fields["trader_id"]).strip().upper())
        if fields.get("desk"):
            desks.add(str(fields["desk"]).strip().casefold())
    # Match desk labels from the governed catalogue, longest first. Chinese
    # prose often has no whitespace between its label and the following noun.
    desk_filter = _DESK.search(_DESK_COLUMN.sub("", text) if traders else text)
    # A bound desk is already a single filter. For a generic request, let the
    # scoped SQL query handle an empty desk without enumerating all desks.
    bound = context.get("desk")
    if (action == "query_positions_by_desk" and not traders and len(desks) == 1
            and isinstance(bound, str) and bound.strip() and not _BOOK.search(text)
            and (not text or _CONTEXT_DESK.fullmatch(text))):
        return action, dict(params, desk=bound.strip())
    if not traders or _DESK.search(text) or desks:
        names = {d.casefold(): d for d in fetch_position_desks()}
        mentioned = set()
        if names:
            pattern = "|".join(re.escape(d) for d in sorted(names, key=len, reverse=True))
            mentioned.update(re.findall(rf"(?<![a-z0-9_])(?:{pattern})(?![a-z0-9_])", text.casefold()))
        if desk_filter and not mentioned and not _BOOK.search(text):
            return None
        desks.update(mentioned)
        if desks - names.keys():
            return None
    if len(desks) + len(traders) > 1:
        return None
    if desks:
        return "query_positions_by_desk", dict(params, desk=names[desks.pop()])
    if traders:
        return "query_positions_by_trader", dict(params, trader_id=traders.pop())
    if action == "query_all_positions" and (_BOOK.search(text) or re.fullmatch(
        r"(?:请|只读|查询|展示|列出|查看|获取|所有|全部|当前|的|\s)*持仓(?:明细)?[。？?]?|"
        r"(?:show |list |query )?all positions[.?!]?", text, re.I
    )):
        return action, params
    return None
