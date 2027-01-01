"""Check the user-visible read result through the finalizer and REST boundary."""
import pytest

from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor
from riskagent_backend.services.rest_bff_service import _public_outcome

QUERY = "query_positions_by_desk"


def result(n=9):
    rows = [dict(position_id=f"ID-{i:03}", trader_id="restricted", desk="Rates", delta=-i / 4 if i else None,
                 security_id="private", private_note="secret") for i in range(n)]
    return dict(positions=rows, desk="Rates", page=dict(offset=7, limit=10), position_count=n, total_delta=None,
                delta_scope="raw_page_sum_no_fx_conversion")


def output(data):
    executor = TaskGraphExecutor(delegate_handlers={})
    receipt = dict(command_id="x", tool_name=QUERY, status="completed", ok=True, outputs=dict(action=QUERY, result=data))
    obj = executor._build_fallback_final_output(task={}, delegate_results={}, receipts=[receipt])
    obj["business_reads"] = [dict(command_id="x", action=QUERY, result=data, trust_level="untrusted")]
    return obj


def show(obj, status="completed", state=None):
    return _public_outcome(dict(result=obj, status=status, business_state=state))


@pytest.mark.parametrize("count", [0, 1, 9, 10])
def test_user_can_read_whole_authorized_page(count):
    obj = output(result(count))
    obj["business_reads"] *= 2
    view = show(obj)
    assert len(view["position_pages"]) == len(view["artifacts"]) == 1
    page = view["position_pages"][0]
    assert page["offset"] == 7 and page["limit"] == 10
    assert page["possibly_more"] == (count == 10)
    assert len(page["positions"]) == count
    for i in range(count):
        assert f"ID-{i:03}" in view["artifacts"][0]["content"]
        assert page["positions"][i]["delta"] == (-i / 4 if i else None)
    assert not any(k in str(view) for k in ("private_note", "security_id", "restricted", "secret"))
    assert " -> {" not in view["summary"]


@pytest.mark.parametrize("change", ["revoked", "failed", "approval", "wrong_desk", "too_many", "not_done", "nested"])
def test_no_unauthorized_data_including_summary(change):
    data = result()
    obj = output(data)
    if change == "revoked":
        obj["decision"] = "revoked"
    if change == "wrong_desk":
        data["positions"][-1]["desk"] = "Equities"
    if change == "too_many":
        data["page"]["limit"] = 2
    if change == "not_done":
        obj["task_graph_completed"] = False
    if change == "nested":
        data["positions"][-1]["delta"] = {"debug": "private"}
    view = show(obj, "failed" if change == "failed" else "completed", "approval_recorded" if change == "approval" else None)
    assert "position_pages" not in view and "artifacts" not in view
    assert "ID-000" not in str(view) and "secret" not in str(view)


def test_only_matching_read_scope_can_be_projected():
    from riskagent_backend.services.position_report import in_scope
    receipt = dict(action=QUERY, side_effect=False, inputs={"desk": "Rates"})
    assert in_scope(QUERY, receipt, result())
    assert not in_scope(QUERY, dict(receipt, inputs={"desk": "Credit"}), result())
    assert not in_scope(QUERY, dict(receipt, side_effect=True), result())


@pytest.mark.parametrize("request_text,desk", [
    ("仅查Green Rates交易台", "Green Rates"),
    ("Which positions belong to the RATES desk?", "Rates"),
    ("新产品 2 交易台的明细", "新产品 2"),
    ("Risk+X交易台明细", "Risk+X"),
])
def test_narrow_unscoped_plan_using_catalogue(monkeypatch, request_text, desk):
    from riskagent_backend.orchestration import position_scope
    monkeypatch.setattr(position_scope, "fetch_position_desks", lambda: ["Rates", "Green Rates", "新产品 2", "Risk+X"])
    result = position_scope.bind_position_query(dict(content=request_text), "query_all_positions", dict(limit=3, offset=1))
    assert result == ("query_positions_by_desk", dict(desk=desk, limit=3, offset=1))


@pytest.mark.parametrize("text,params", [
    ("Northern desk only", dict(desk="Rates")), ("别的交易台持仓", {}), ("TRADER-900 的仓位", dict(trader_id="TRADER-901")),
    ("Credit trading and rates desks", {}), ("Credit Trading交易台", dict(desk="Rates")),
    ("TRADER-900 和 TRADER-901", {}), ("TRADER-900 和 Credit交易台", {}),
])
def test_conflicts_block_before_dispatch(monkeypatch, text, params):
    from riskagent_backend.orchestration import position_scope, node_executors
    monkeypatch.setattr(position_scope, "fetch_position_desks", lambda: ["Credit", "Credit Trading", "Rates"])
    monkeypatch.setattr(node_executors, "execute_agent_command", lambda _: pytest.fail("dispatched"))
    obj = node_executors.NodeExecutor(delegate_handlers={})._execute_tool_call_node(
        task=dict(content=text), node=dict(tool_name="query_all_positions", params=params), step_id="read")
    assert obj["status"] == "blocked"


def test_all_book_and_specific_trader_are_distinct(monkeypatch):
    from riskagent_backend.orchestration import position_scope
    monkeypatch.setattr(position_scope, "fetch_position_desks", lambda: ["Synthetic options"])
    bind = position_scope.bind_position_query
    assert bind(dict(content="请列出全行持仓"), "query_all_positions", {}) == ("query_all_positions", {})
    assert bind(dict(content="请列出交易员TRADER-762的全部持仓"), "query_all_positions", {}) == (
        "query_positions_by_trader", dict(trader_id="TRADER-762"))


@pytest.mark.parametrize("text", [
    "TRADER-812 持仓及所在交易桌", "展示TRADER-812仓位、交易台、币种", "For TRADER-812 show ID, desk and size",
])
def test_desk_column_is_not_a_filter(monkeypatch, text):
    from riskagent_backend.orchestration import position_scope
    monkeypatch.setattr(position_scope, "fetch_position_desks", lambda: ["Rates", "Options"])
    assert position_scope.bind_position_query(dict(content=text), "query_all_positions", {}) == (
        "query_positions_by_trader", {"trader_id": "TRADER-812"})
    assert position_scope.bind_position_query(dict(content="TRADER-812 in the Unknown desk"), "query_all_positions", {}) is None


def test_named_desk_never_falls_back_to_bound_context(monkeypatch):
    from riskagent_backend.orchestration import position_scope
    monkeypatch.setattr(position_scope, "fetch_position_desks", lambda: ["东区", "西区", "Rates"])
    context = {"desk": "东区"}
    for text in ("西区交易台持仓", "未知交易台敞口", "Rates desk", "Unknown desk"):
        assert position_scope.bind_position_query(dict(content=text, context=context), QUERY, {}) is None
    for text in ("检查该交易台敞口", "Show current desk positions"):
        assert position_scope.bind_position_query(dict(content=text, context=context), QUERY, {}) == (QUERY, context)
    assert position_scope.bind_position_query(dict(context=context), QUERY, {"desk": "Rates"}) is None


def test_discovery_keeps_only_unambiguous_trader_inputs():
    from riskagent_backend.orchestration.tool_inputs import available_reads
    name = ("query_positions_by_trader",)
    assert available_reads(name, {"content": "查TRADER-821的交易"}) == name
    assert available_reads(name, {"content": "TRADER-821 和 TRADER-413"}) == ()
    assert available_reads(name, {"content": "TRADER-821", "context": {"trader_id": "TRADER-413"}}) == ()


def test_historical_scalar_summary_is_not_a_live_position_receipt():
    executor = TaskGraphExecutor(delegate_handlers={})
    data = {"trader_id": "TRADER-872", "net_delta": 7.5}
    item = dict(tool_name="query_positions_by_trader", command_id="old", outputs=data)
    def summarize(receipt):
        return executor._build_fallback_final_output(task={}, delegate_results={}, receipts=[receipt])
    old = summarize(item)
    assert "未核验" in old["summary"] and not old["task_graph_completed"]
    assert "position_pages" not in show(old)
    for extra in ({"status": "blocked"}, {"ok": False}, {"outputs": dict(data, private_note="hidden")}):
        summary = summarize(dict(item, **extra))["summary"]
        assert "TRADER-872" not in summary and "hidden" not in summary
