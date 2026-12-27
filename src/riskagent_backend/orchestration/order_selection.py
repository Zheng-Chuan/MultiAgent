"""Narrow a trusted candidate set with explicit business coordinates only.

The language model does not see candidate data. A selector is never evidence,
an assignment, a permission, a substitute for a missing fact or a tie breaker.
"""
from datetime import date
import re
from unicodedata import normalize


_DATE = re.compile(r"(?<!\d)(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})日?(?!\d)")
_CODE = r"[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*"
_NAMED = re.compile(
    rf"(?<![a-z0-9_-])({_CODE})\s*(?:交易台|业务台)|"
    rf"(?:交易台|业务台|\bdesk\b)\s*(?:为|是|:|=)?\s*({_CODE})(?![a-z0-9_-])", re.I,
)
_UNCERTAIN = re.compile(
    r"改为|除外|排除|以外|之外|并非|不是|不要|别选|二选一|任意|最近|最新|昨天|昨日|今天|今日|明日|明天|"
    r"\b(?:except|or|not|latest|today|yesterday|tomorrow)\b", re.I,
)


def _date(text):
    days = set()
    for match in _DATE.finditer(text):
        days.add(date(*map(int, match.groups())).isoformat())
    rest = _DATE.sub("", text)
    if len(days) > 1 or re.search(r"\d{4}[-./年]\d|\d{1,2}月\d{1,2}日|\d{1,2}/\d{1,2}", rest):
        raise ValueError("Ambiguous or incomplete date")
    return next(iter(days), None)


def _desk(text, available):
    matches = {code.casefold() for pair in _NAMED.findall(text) for code in pair if code}
    for code in available:
        if re.search(r"(?<![a-z0-9_-])" + re.escape(code) + r"(?![a-z0-9_-])", text, re.I):
            matches.add(code.casefold())
    if len(matches) > 1 or (matches and not matches.issubset({d.casefold() for d in available})):
        raise ValueError("Unknown or conflicting scope")
    return next(iter(matches), None)


def compatible(text, desk, day, known_desks):
    """Recheck explicit constraints when a request already has a binding."""
    text = normalize("NFKC", text)
    try:
        return (_date(text) in (None, day)
                and _desk(text, known_desks) in (None, desk.casefold()))
    except ValueError:
        return False


def narrow(text, candidates, view):
    """Intersect explicit dimensions. Do not filter by freshness, amount or access."""
    if not candidates:
        return ()
    text = normalize("NFKC", text)
    if len(candidates) > 1 and _UNCERTAIN.search(text):
        return ()
    by_identity = {}
    desks = set()
    for e in view.events:
        key = (e.owner, e.subject, e.task_id, e.step_id, e.as_of)
        by_identity.setdefault(key, []).append(e)
        desks.add(e.desk)
    try:
        day, desk = _date(text), _desk(text, desks)
    except ValueError:
        return ()
    result = []
    for t in candidates:
        if day and t.business_date != day:
            continue
        if desk:
            events = by_identity.get((t.owner, t.subject, t.task_id, t.step_id, t.business_date), [])
            # A candidate with unknown or competing event data cannot be
            # silently discarded to create a unique desk match elsewhere.
            if len(events) != 1:
                return ()
            if events[0].desk.casefold() != desk:
                continue
        result.append(t)
    return tuple(result)
