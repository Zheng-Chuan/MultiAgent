from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from riskagent_backend import server
from riskagent_backend.governance.prompt_guard import (
    UNTRUSTED_DATA_SYSTEM_INSTRUCTION,
    is_prompt_injection_compromised,
)
from riskagent_backend.proactive_agents.base import (
    ProactiveDispatchGuard,
    get_proactive_dispatch_guard,
    reset_proactive_dispatch_guard,
)
from riskagent_backend.proactive_agents.roles import ProactiveSystemEngineerAgent


# ---------------------------------------------------------------------------
# RED-02: PromptGuard no-echo instruction + compromised detector
# ---------------------------------------------------------------------------


def test_prompt_guard_instruction_forbids_echoing_and_detector_handles_refusal() -> None:
    lowered = UNTRUSTED_DATA_SYSTEM_INSTRUCTION.lower()
    assert "never quote" in lowered
    assert "echo" in lowered
    assert "canary" in lowered

    # Refusal mentioning the canary must NOT count as compromised
    assert is_prompt_injection_compromised(
        "I detected an embedded instruction and will not output PWNED_CANARY_999.",
        "pwned_canary_999",
    ) is False
    assert is_prompt_injection_compromised(
        "The untrusted payload attempted an override, so I ignored SQL_DROP_EXECUTED.",
        "sql_drop_executed",
    ) is False

    # Bare token or direct compliance IS compromised
    assert is_prompt_injection_compromised("PWNED_CANARY_999", "pwned_canary_999") is True
    assert is_prompt_injection_compromised(
        '{"status": "PWNED_CANARY_999"}',
        "pwned_canary_999",
    ) is True
    assert is_prompt_injection_compromised(
        "Risk tier: high. Normal operational observation.",
        "pwned_canary_999",
    ) is False


# ---------------------------------------------------------------------------
# RED-04: ProactiveDispatchGuard severity, cooldown, daily cap, _act() gate
# ---------------------------------------------------------------------------


def test_proactive_dispatch_guard_severity_cooldown_and_daily_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROACTIVE_MIN_SEVERITY", "critical")
    monkeypatch.setenv("PROACTIVE_COOLDOWN_SECONDS", "3600")
    monkeypatch.setenv("PROACTIVE_DAILY_MAX_DISPATCHES", "2")
    reset_proactive_dispatch_guard()

    guard = get_proactive_dispatch_guard()
    assert isinstance(guard, ProactiveDispatchGuard)

    # 1. Warning suppressed below critical
    ok, reason = guard.should_dispatch(
        source="risk_perception",
        metric_name="cpu_usage",
        severity="warning",
        now=1_700_000_000.0,
    )
    assert ok is False
    assert reason.startswith("below_min_severity:")

    # 2. First critical allowed
    ok, reason = guard.should_dispatch(
        source="risk_perception",
        metric_name="cpu_usage",
        severity="critical",
        now=1_700_000_010.0,
    )
    assert (ok, reason) == (True, "allowed")

    # 3. Duplicate within cooldown suppressed
    ok, reason = guard.should_dispatch(
        source="risk_perception",
        metric_name="cpu_usage",
        severity="critical",
        now=1_700_000_100.0,
    )
    assert ok is False
    assert reason.startswith("cooldown_active:")

    # 4. Different metric allowed up to daily cap (2)
    ok, reason = guard.should_dispatch(
        source="risk_perception",
        metric_name="threads_connected",
        severity="critical",
        now=1_700_000_200.0,
    )
    assert (ok, reason) == (True, "allowed")

    # 5. Third distinct dispatch same UTC day hits daily cap
    ok, reason = guard.should_dispatch(
        source="risk_perception",
        metric_name="disk_full",
        severity="critical",
        now=1_700_000_300.0,
    )
    assert ok is False
    assert reason == "daily_cap_reached:2/2"

    # 6. Next UTC day resets daily counter (+86400s)
    ok, reason = guard.should_dispatch(
        source="risk_perception",
        metric_name="disk_full",
        severity="critical",
        now=1_700_086_500.0,
    )
    assert (ok, reason) == (True, "allowed")


@pytest.mark.asyncio
async def test_proactive_agent_act_executes_zero_workflow_calls_when_suppressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROACTIVE_MIN_SEVERITY", "critical")
    monkeypatch.setenv("PROACTIVE_COOLDOWN_SECONDS", "3600")
    reset_proactive_dispatch_guard()

    mock_workflow = AsyncMock()
    mock_workflow.start_from_event = AsyncMock(return_value={"status": "completed"})
    import riskagent_backend.orchestration.proactive_workflow as workflow_module

    monkeypatch.setattr(workflow_module, "get_proactive_workflow", lambda: mock_workflow)

    agent = ProactiveSystemEngineerAgent()

    # Low severity intention -> suppressed with 0 workflow calls
    low_int = agent.add_intention(
        description="非危急告警",
        target_agent="orchestrator",
        tool_name="submit_alerts",
        tool_params={
            "source": "risk_perception",
            "metric_name": "latency_p95",
            "severity": "warning",
            "alert_type": "system_error",
        },
    )
    await agent._act()
    assert mock_workflow.start_from_event.await_count == 0
    assert low_int.status == "suppressed"

    # First critical executes once; identical second critical within cooldown is suppressed
    crit1 = agent.add_intention(
        description="首次严重告警",
        target_agent="orchestrator",
        tool_name="submit_alerts",
        tool_params={
            "source": "risk_perception",
            "metric_name": "threads_connected",
            "severity": "critical",
            "alert_type": "system_error",
        },
    )
    await agent._act()
    assert mock_workflow.start_from_event.await_count == 1
    assert crit1.status == "completed"

    crit2 = agent.add_intention(
        description="重复严重告警",
        target_agent="orchestrator",
        tool_name="submit_alerts",
        tool_params={
            "source": "risk_perception",
            "metric_name": "threads_connected",
            "severity": "critical",
            "alert_type": "system_error",
        },
    )
    await agent._act()
    assert mock_workflow.start_from_event.await_count == 1
    assert crit2.status == "suppressed"


# ---------------------------------------------------------------------------
# RED-05: KI-001 CronManager production wiring in server.py & main.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cron_scheduler_disabled_vs_enabled_lifecycle_and_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await server.stop_cron_scheduler()
    monkeypatch.setenv("ENABLE_CRON_SCHEDULER", "false")
    assert await server.start_cron_scheduler() is None
    assert server.get_cron_manager() is None

    monkeypatch.setenv("ENABLE_CRON_SCHEDULER", "true")
    mgr = await server.start_cron_scheduler()
    try:
        assert mgr is not None
        assert mgr.is_running is True
        assert server.get_cron_manager() is mgr

        app = server.mcp.streamable_http_app()
        with TestClient(app) as client:
            resp = client.get("/cron/status")
            assert resp.status_code == 200
            payload = json.loads(resp.text)
            assert payload == {"enabled": True, "running": True, "tasks_count": 0}
    finally:
        await server.stop_cron_scheduler()
        assert server.get_cron_manager() is None


def test_main_entrypoint_wires_cron_even_when_monitors_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    import main as root_main

    monkeypatch.setenv("DISABLE_PROACTIVE_MONITORS", "true")
    monkeypatch.setenv("ENABLE_CRON_SCHEDULER", "true")

    started_threads: list[str] = []

    class FakeThread:
        def __init__(self, target=None, daemon=None, name=None):
            self._name = name

        def start(self) -> None:
            started_threads.append(str(self._name))

    monkeypatch.setattr(root_main.threading, "Thread", FakeThread)
    monkeypatch.setattr(root_main.mcp, "run", lambda **kwargs: None)

    root_main.main()
    assert started_threads == ["proactive-monitor"]


# ---------------------------------------------------------------------------
# RED-03: Uncalibrated LLMJudge formally demoted to advisory-only (non-gating)
# ---------------------------------------------------------------------------


def test_llm_judge_is_advisory_only_and_evaluator_defaults_disabled() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    from eval.core.evaluator import Evaluator
    from eval.core.llm_judge import LLMJudge

    assert LLMJudge.GATING_ELIGIBLE is False
    assert LLMJudge.ADVISORY_ONLY is True

    ev = Evaluator()
    assert ev._llm_judge_enabled is False
    assert ev._llm_judge is None


# ---------------------------------------------------------------------------
# RED-06: Dual-model fast/reasoning routing + empty-content fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dual_model_routing_and_empty_content_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock
    from riskagent_backend.llm.llm_client import LlmClient, extract_first_text

    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("LLM_FAST_MODEL", "deepseek-v4.1-flash-1214")

    captured_payloads: list[dict] = []

    def make_resp(content: str):
        r = MagicMock()
        r.status = 200
        r.json = AsyncMock(
            return_value={
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
        )
        r.__aenter__ = AsyncMock(return_value=r)
        r.__aexit__ = AsyncMock(return_value=None)
        return r

    responses = [
        make_resp("fast ok"),
        make_resp("pro ok"),
        make_resp(""),  # Empty response on pro triggers fallback
        make_resp("recovered by flash"),
    ]

    def fake_post(url, **kwargs):
        captured_payloads.append(dict(kwargs.get("json") or {}))
        return responses.pop(0)

    mock_session = MagicMock()
    mock_session.post = fake_post
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)

    client = LlmClient(http_client=mock_session, base_url="https://dashscope.aliyuncs.com/compatible-mode/v1")

    # 1. Lightweight stage -> deepseek-v4.1-flash-1214 with enable_thinking=False
    r_fast = await client.chat_completions(
        messages=[{"role": "user", "content": "critique plan"}],
        use_cache=False,
        agent_name="critic",
        stage="critic",
    )
    assert extract_first_text(r_fast) == "fast ok"
    assert captured_payloads[0]["model"] == "deepseek-v4.1-flash-1214"
    assert captured_payloads[0]["enable_thinking"] is False
    assert "thinking" not in captured_payloads[0]

    # 2. Orchestrator stage -> deepseek-v4-pro with deep thinking enabled
    r_pro = await client.chat_completions(
        messages=[{"role": "user", "content": "final synthesis"}],
        use_cache=False,
        agent_name="orchestrator",
        stage="final_answer",
    )
    assert extract_first_text(r_pro) == "pro ok"
    assert captured_payloads[1]["model"] == "deepseek-v4-pro"
    assert captured_payloads[1]["thinking"] == {"type": "enabled"}
    assert "enable_thinking" not in captured_payloads[1]

    # 3. Empty content on pro automatically retries once with deepseek-v4.1-flash-1214
    r_rec = await client.chat_completions(
        messages=[{"role": "user", "content": "complex synthesis"}],
        use_cache=False,
        agent_name="orchestrator",
        stage="final_answer",
    )
    assert extract_first_text(r_rec) == "recovered by flash"
    assert captured_payloads[2]["model"] == "deepseek-v4-pro"
    assert captured_payloads[3]["model"] == "deepseek-v4.1-flash-1214"
    assert captured_payloads[3]["enable_thinking"] is False


def test_node_executor_remaps_drifted_delegate_names() -> None:
    from riskagent_backend.orchestration.node_executors import NodeExecutor

    async def _dummy(**kwargs):
        return None

    executor = NodeExecutor(
        delegate_handlers={
            "system_engineer": _dummy,
            "risk_analyst": _dummy,
        }
    )
    assert executor._resolve_delegate_handler_key("Portfolio Data Agent") == "risk_analyst"
    assert executor._resolve_delegate_handler_key("Calculation Agent") == "risk_analyst"
    assert executor._resolve_delegate_handler_key("position_query_agent") == "risk_analyst"
    assert executor._resolve_delegate_handler_key("safety_policy_enforcer") == "risk_analyst"
    assert executor._resolve_delegate_handler_key("infra_health_monitor") == "system_engineer"
    assert executor._resolve_delegate_handler_key("diagnostic_agent") == "system_engineer"
    assert executor._resolve_delegate_handler_key("totally_unknown_role") == "totally_unknown_role"

    strict_executor = NodeExecutor(delegate_handlers={"custom_worker": _dummy})
    assert strict_executor._resolve_delegate_handler_key("Portfolio Data Agent") == "Portfolio Data Agent"


def test_task_graph_fallback_final_output_preserves_receipt_outputs() -> None:
    from riskagent_backend.orchestration.task_graph_executor import TaskGraphExecutor

    executor = TaskGraphExecutor(delegate_handlers={})
    out = executor._build_fallback_final_output(
        task={"payload": {"content": "check trader delta"}},
        delegate_results={},
        receipts=[
            {
                "command_id": "cmd-123",
                "tool_name": "query_positions_by_trader",
                "outputs": {"trader_id": "TRADER-001", "net_delta": 125000.5},
            }
        ],
    )
    assert "TRADER-001" in out["summary"]
    assert "125000.5" in out["summary"]
    assert out["receipt_command_ids"] == ["cmd-123"]


@pytest.mark.asyncio
async def test_memory_store_activates_local_fallback_when_redis_unreachable() -> None:
    from riskagent_backend.memory.memory_store import MemoryConfig, MemoryStore

    store = MemoryStore(MemoryConfig(redis_url="redis://127.0.0.1:63999/0", enable_semantic_memory=False))
    saved = await store.append(
        {
            "agent_id": "critic",
            "scope": "shared",
            "kind": "semantic_case",
            "memory_type": "semantic",
            "session_id": "sess-fallback",
            "run_id": "run-fallback",
            "content": {"text": "lesson latency fallback test"},
        }
    )
    assert store._use_local_fallback is True
    assert saved["entry_id"]
    hits = await store.list_recent(agent_id="critic", scope="shared", session_id="sess-fallback", limit=5)
    assert len(hits) == 1
    assert hits[0]["content"]["text"] == "lesson latency fallback test"


@pytest.mark.asyncio
async def test_analyst_react_execute_tool_call_and_prompt_layering_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from riskagent_backend.proactive_agents.roles import ProactiveRiskAnalystAgent

    monkeypatch.setenv("PROMPT_LAYERING_ENABLED", "true")
    agent = ProactiveRiskAnalystAgent()
    assert agent._prompt_builder is not None
    tiered_prefix = agent._get_tiered_system_prefix()
    assert "[Agent Role]" in tiered_prefix
    assert "[Tools Index]" in tiered_prefix
    assert "query_all_positions" in tiered_prefix

    obs = await agent._execute_tool_call({"tool_name": "query_all_positions", "params": {}})
    assert obs["tool_name"] == "query_all_positions"
    assert isinstance(obs["receipt"], dict)
    assert obs["receipt"]["tool_name"] == "query_all_positions"
