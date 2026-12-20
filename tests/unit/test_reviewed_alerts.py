import asyncio
import time
from dataclasses import replace
import pytest
from riskagent_backend.services.reviewed_alerts import (
    rule_book,
    approve_frozen,
    Operator,
)
from riskagent_backend.services.alert_preflight import binding, prepare
from riskagent_backend.llm.call_audit import trace_calls, capture


def test_credential_and_bound_source():
    values = dict(
        subject="FX",
        relation="sets_limit",
        object="10",
        desk="FX",
        limit="10",
        security_id="X",
        currency="USD",
        unit="raw_position_delta",
        metric_name="abs_delta",
        start="2024-01-01",
        end="2025-12-31",
    )
    record = dict(
        publisher="risk",
        document_id="rule",
        document_version=1,
        content_hash="v",
        effective_from="2024-03-01",
        blocks=[dict(table=1, row=2, header=k, text=v) for k, v in values.items()],
    )
    task = dict(context=dict(desk="FX", metric_name="abs_delta", as_of="2025-01-01"))
    snap = dict(
        desk="FX",
        as_of="2025-01-01",
        snapshot_id="close",
        positions=[
            dict(desk="FX", position_id="p", security_id="X", currency="USD", delta=12)
        ],
    )

    def book(**kw):
        return rule_book(
            dict(record, **kw), publisher="risk", source="rule", snapshots=[snap]
        )

    decision = prepare(task, history=book())
    params = dict(
        alert=decision["alert"],
        alert_evidence=decision["evidence"],
        idempotency_key="k",
        approval={"actor": "spoof"},
    )
    operator = Operator("trusted", frozenset(["FX"]), int(time.time()) + 90, b"x" * 32)
    cmd = dict(
        params=params,
        action="write_alert",
        target_agent="manager",
        command_id="cmd",
        run_id="run",
    )
    args = dict(
        operators=[operator],
        credential=operator.credential,
        task=task,
        book=book(),
        cmd=cmd,
        reviewed_digest=binding(params),
        approved=True,
    )
    actual, grant = approve_frozen(**args)
    assert actual["params"]["approval"]["actor"] == "trusted"
    assert grant.allows(actual, actual["params"], time.time())
    assert params["approval"]["actor"] == "spoof"
    for kw in [
        dict(credential=b"y" * 32),
        dict(approved=False),
        dict(book=book(document_version=2)),
        dict(operators=[replace(operator, expires=0)]),
        dict(operators=[replace(operator, desks=frozenset(["EQ"]))]),
        dict(reviewed_digest="bad"),
        dict(operators=[operator, operator]),
    ]:
        with pytest.raises(PermissionError):
            approve_frozen(**{**args, **kw})
    with pytest.raises(PermissionError):
        book(publisher="external")


def test_concurrent_traces_are_isolated_and_cache_not_billed():
    async def task(stage):
        with trace_calls() as rows:
            capture("m", "agent", stage, 10, 20, 30, 42)
            await asyncio.sleep(0)
            capture("m", "agent", stage, 10, 20, 30, 0, True)
            capture("m", "agent", stage, None, None, None, 3)
        assert [r["provider_tokens"] for r in rows] == [30, 0, None]
        assert {r["stage"] for r in rows} == {stage}

    async def main():
        await asyncio.gather(task("a"), task("b"))

    asyncio.run(main())
