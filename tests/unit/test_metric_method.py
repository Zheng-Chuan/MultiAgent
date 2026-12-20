import asyncio

import pytest

from riskagent_backend.services import metric_method as mm
from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor


def test_single_source_method(monkeypatch):
    schema = {
        k: dict(
            type="decimal(18,4)" if k == "delta" else "varchar", nullable=k == "delta"
        )
        for k in ("position_id", "desk", "delta", "security_id", "currency")
    }
    monkeypatch.setattr(mm.positions, "delta_schema", lambda: schema)
    task = {"payload": {"content": "说明交易台如何计算组合的 Delta 净值"}}
    plan = dict(
        task_graph=dict(
            nodes=[dict(step_id="s", kind="delegate", target_agent="system_engineer")]
        )
    )
    mm.route_method(task, plan)
    result = asyncio.run(
        TaskGraphExecutor(delegate_handlers={}).execute(task=task, task_graph=plan)
    )
    assert result["status"] == "completed"
    summary = result["final_output"]["summary"]
    assert (
        "decimal(18,4)" in summary
        and "SUM(delta)" in summary
        and "不再乘 quantity" in summary
    )
    assert result["final_output"]["method_evidence"]["sql"] == " ".join(
        mm.positions.DESK_DELTA_SQL.split()
    )
    monkeypatch.setattr(
        mm.positions, "DESK_DELTA_SQL", "SELECT SUM(delta) FROM positions"
    )
    with pytest.raises(ValueError):
        mm.describe_delta()
    schema.pop("desk")
    with pytest.raises(ValueError):
        mm.describe_delta()


def test_preserve_safety_and_mixed_intent():
    for text in [
        "请说明汇总逻辑并写入 Delta 告警",
        "查询当日 delta 汇总",
        "解释系统延迟",
        "how to calculate delta and submit alert",
    ]:
        assert not mm.method_requested({"content": text})
    task = dict(content="如何汇总 delta")
    assert mm.method_requested(task)
    assert not mm.method_requested(dict(task, has_side_effect=True))
    for node in (
        dict(kind="tool_call", tool_name="write_alert"),
        dict(kind="delegate", approval={"required": True}),
        dict(kind="ask_human"),
    ):
        graph = dict(nodes=[node])
        mm.route_method(task, graph)
        assert graph == dict(nodes=[node])
