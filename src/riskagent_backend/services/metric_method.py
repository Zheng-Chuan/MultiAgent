"""Route pure aggregation questions to read-only implementation metadata."""

import re

from riskagent_backend.data_access import positions_repository as positions
from riskagent_backend.services.exposure_service import complete_sum


def method_requested(task):
    payload = task.get("payload") if isinstance(task.get("payload"), dict) else task
    text = str(payload.get("content") or "").casefold()
    if task.get("has_side_effect") or payload.get("has_side_effect"):
        return False
    if re.search(
        r"告警|预警|审批|写入|删除|更新|发送|执行|查询|列出|多少|实测|当前|今天|监控|日志|故障|延迟|系统健康|期权定价|希腊字母|导数|对冲策略|delta lake|alert|write|submit|show me|retrieve|current",
        text,
    ):
        return False
    return bool(
        re.search(r"(?<![a-z])delta(?![a-z])|德尔塔|δ", text)
        and re.search(
            r"口径|聚合|汇总|分组|计算|求和|aggregate|group|sum|calculat", text
        )
        and re.search(
            r"解释|说明|口径|逻辑|如何|方式|规则|怎么|原理|公式|how|explain", text
        )
    )


def route_method(task, plan):
    """Discard role speculation only for pure, ungated explanation plans."""
    graph = plan.get("task_graph") or plan
    nodes = graph.get("nodes") or []
    if (
        not method_requested(task)
        or not nodes
        or any(
            not isinstance(n, dict)
            or n.get("kind") not in {"delegate", "finalize", "analyze"}
            or n.get("approval")
            or n.get("condition")
            for n in nodes
        )
    ):
        return
    step = dict(
        step_id=nodes[0]["step_id"],
        kind="analyze",
        target_agent="risk_analyst",
        reason="按底层查询和表结构说明指标口径",
        status="pending",
        params={"metric_method": "delta"},
        evidence={"fields": ["positions.delta", "positions.desk"]},
    )
    graph.update(nodes=[step], edges=[])
    plan["plan_steps"] = [dict(step)]
    if graph is not plan and "nodes" in plan:
        plan.update(nodes=[step], edges=[])


def describe_delta():
    schema = positions.delta_schema()
    if not {"delta", "desk", "position_id", "security_id", "currency"} <= schema.keys():
        raise ValueError("incomplete positions schema")
    delta = schema["delta"]
    sql = " ".join(positions.DESK_DELTA_SQL.split())
    # Fail closed on query drift until the changed method is reviewed.
    if (
        not all(
            x in sql
            for x in (
                "GROUP BY desk",
                "COUNT(delta)=COUNT(*) THEN SUM(delta)",
                "FROM positions",
                "COUNT(DISTINCT security_id, currency)",
            )
        )
        or complete_sum([1.0, None]) is not None
    ):
        raise ValueError("aggregation contract changed")
    nullable = "允许空值" if delta["nullable"] else "不允许空值"
    summary = (
        f"计算使用 positions.delta（{delta['type']}，{nullable}）。"
        "全表按 desk 分组，每行的 delta 保留正负号，组内聚合为 SUM(delta)，不再乘 quantity。"
        "仅当 COUNT(delta) = COUNT(*) 时返回该组净值，否则整组结果为空。"
        "calculate_total_delta 将各组净值相加，空表或任一组缺失时总值不可用。"
        "查询还会统计各组不同的证券与币种组合，未做汇率换算，汇总结果只用于诊断，不能直接判断是否超限。"
    )
    return dict(
        summary=summary,
        sources=[
            "positions_repository.fetch_desk_delta_summary",
            "information_schema.COLUMNS",
            "tool_executor._calculate_total_delta",
            "exposure_service.complete_sum",
        ],
        method_evidence=dict(
            sql=sql, columns=schema, fields=["positions.desk", "positions.delta"]
        ),
        receipt_command_ids=[],
    )
