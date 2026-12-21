"""Reduce the offered read set using the same input resolver as dispatch."""


def available_reads(names, task, skills=()):
    from .node_executors import NodeExecutor

    requirements = {
        "query_positions_by_desk": "desk",
        "monitor_desk_exposure": "desk",
        "query_positions_by_trader": "trader_id",
    }
    offered = []
    for name in names:
        if name == "skill_view" and not any(
            isinstance(item, dict) and item.get("skill_id") for item in skills
        ):
            continue
        if name in requirements:
            inputs = NodeExecutor._backfill_tool_params(
                tool_name=name, params={}, task=task, step_id=""
            )
            if not inputs.get(requirements[name]):
                continue
        offered.append(name)
    return tuple(offered)
