"""Delegate a read-only investigation on one freshly authorized breach.

The host wires the three services. No routing choice can become a command.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
import sqlite3

from riskagent_backend.services.alert_preflight import fingerprint

from .hedge_review import _authorized, review_hedge

_SOURCES = {"fills": "成交流水", "mandate": "委托目标", "positions": "持仓分解"}
_FINDINGS = {
    "bust": ("成交作废", ("fills",)),
    "execution_gap": ("成交与委托偏差", ("fills", "mandate")),
    "inventory": ("其他持仓数量变化", ("positions",)),
    "valuation": ("其他持仓重估", ("positions",)),
}


def _verified_lines(fact, cards, findings):
    """The worker may choose evidence. Only these verified claims may reach the user."""
    current = fact["current"]
    kind = "模拟" if fact["synthetic"] else "业务"
    yield (
        f"【{kind}数据】工单 {fact['case_id']}，报告 {current['snapshot_id']}（{current['at']}），"
        f"净 Delta {current['net_delta']}，限额 {fact['limit']}，超限量 {current['breach_amount']}。[case]"
    )
    if "mandate" in cards:
        plan = cards["mandate"]["values"]
        excess = plan["planned_excess"]
        outcome = "在限额内" if excess == "0.00" else f"仍超限 {excess}"
        actual = ""
        if "fills" in cards:
            fills = cards["fills"]["values"]
            actual = (
                f"作废前累计成交 {fills['gross']}，其中作废 {fills['voided']}。[fills] "
            )
        yield (
            f"{actual}若按原委托 {plan['target']} 全部成交且其他持仓不变，"
            f"净 Delta 将为 {plan['planned_net']}，{outcome}。[case][mandate]"
        )
    for key, (label, needs) in _FINDINGS.items():
        finding = findings[key]
        refs = "".join(f"[{item}]" for item in needs if item in cards)
        missing = "、".join(_SOURCES[item] for item in needs if item not in cards)
        if missing:
            if finding["status"] != "unknown":
                raise ValueError("unsubstantiated finding")
            yield f"{label}　待核，缺少{missing}。{refs}"
        else:
            status = {"supported": "支持", "refuted": "反证"}[finding["status"]]
            outcome = "回到限额内" if finding["clears"] else "仍超限"
            yield (
                f"{label}　{status}，贡献 {finding['effect']}，"
                f"移除此项后净 Delta {finding['without']}，{outcome}。[case]{refs}"
            )
    yield (
        "按数量变化后再重估的顺序拆分。支持表示与当前净敞口同向，反证表示反向或为零。"
        "移除单项时固定其余条件，结论仅供复核，不能据此认定责任。"
    )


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
        lines = _verified_lines(fact, report["cards"], expected)
        if report["answer"] != "\n".join(lines):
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
