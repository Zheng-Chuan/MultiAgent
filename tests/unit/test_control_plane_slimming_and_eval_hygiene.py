from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _PROJECT_ROOT / "src"
for _p in (str(_PROJECT_ROOT), str(_SRC_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load_harness_exp_mod():
    spec = importlib.util.spec_from_file_location(
        "run_harness_experiments",
        _PROJECT_ROOT / "eval/scripts/run_harness_experiments.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ==================== 1. Control-Plane Single-Shot & ReAct Fallback ====================


@pytest.mark.asyncio
async def test_control_plane_roles_use_single_shot_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RISKAGENT_CONTROL_PLANE_REACT", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "test")

    from riskagent_backend.agents.base import AgentResult
    from riskagent_backend.proactive_agents.roles import (
        ProactiveCriticAgent,
        ProactiveIntentAgent,
        ProactiveOrchestratorAgent,
        _use_control_plane_react,
    )

    assert _use_control_plane_react() is False

    # 1. Intent single-shot
    intent_agent = ProactiveIntentAgent()
    intent_react_spy = AsyncMock()
    monkeypatch.setattr(intent_agent, "run_with_react", intent_react_spy)
    monkeypatch.setattr(
        intent_agent._base_agent,
        "ask_json",
        AsyncMock(
            return_value=AgentResult(
                ok=True,
                output={"intent": "query_positions", "slots": {"trader_id": "TRADER-001"}, "confidence": 0.96, "risk": "LOW"},
                usage={"total_tokens": 120},
            )
        ),
    )
    i_res = await intent_agent.recognize(
        task={"task_id": "t-1", "payload": {"content": "查询 TRADER-001 的所有头寸", "type": "query", "context": {"trader_id": "TRADER-001"}}},
        metadata={"source": "unit_test"},
    )
    assert i_res.ok is True
    assert i_res.output["primary_intent_type"] == "query_positions"
    assert intent_react_spy.await_count == 0
    assert len(i_res.llm_interactions) == 1
    assert i_res.llm_interactions[0]["tokens_used"] == 120

    # 2. Orchestrator single-shot
    orch_agent = ProactiveOrchestratorAgent()
    orch_react_spy = AsyncMock()
    monkeypatch.setattr(orch_agent, "run_with_react", orch_react_spy)
    monkeypatch.setattr(
        orch_agent._base_agent,
        "ask_json",
        AsyncMock(
            return_value=AgentResult(
                ok=True,
                output={
                    "intent": {"type": "query_positions", "confidence": 0.95, "slots": {"trader_id": "TRADER-001"}},
                    "plan_steps": [
                        {"kind": "tool_call", "step_id": "s1", "reason": "查询交易员头寸", "tool_name": "query_positions_by_trader", "params": {"trader_id": "TRADER-001"}},
                        {"kind": "finalize", "step_id": "s2", "reason": "汇总输出"},
                    ],
                    "commands": None,
                    "evidence": {"fields": ["intent", "plan_steps"]},
                },
                usage={"total_tokens": 240},
            )
        ),
    )
    o_res = await orch_agent.orchestrate(
        task={"task_id": "t-1", "payload": {"content": "查询 TRADER-001 的所有头寸"}},
        context={"phase": "plan", "intent": i_res.output, "memory": {}, "skills": {"skills": []}},
    )
    assert o_res.ok is True
    assert orch_react_spy.await_count == 0
    assert len(o_res.output["plan_steps"]) == 2
    assert o_res.llm_interactions[0]["tokens_used"] == 240

    # 3. Critic plan_review single-shot (and final_review stays deterministic with 0 LLM calls)
    critic_agent = ProactiveCriticAgent()
    critic_react_spy = AsyncMock()
    monkeypatch.setattr(critic_agent, "run_with_react", critic_react_spy)
    monkeypatch.setattr(
        critic_agent._base_agent,
        "ask_json",
        AsyncMock(
            return_value=AgentResult(
                ok=True,
                output={
                    "ok": True,
                    "risk_level": "LOW",
                    "issues": [],
                    "require_human_approval": False,
                    "suggested_fixes": [],
                    "evidence": {"fields": ["plan_steps"]},
                },
                usage={"total_tokens": 110},
            )
        ),
    )
    c_plan = await critic_agent.review(
        task={"task_id": "t-1", "payload": {"content": "查询 TRADER-001 的所有头寸"}},
        orchestrator=o_res.output,
        phase="plan_review",
    )
    assert '"get_recent_alerts"' in critic_agent._base_agent.ask_json.await_args.kwargs["user_prompt"]
    assert c_plan.ok is True
    assert c_plan.output["ok"] is True
    assert critic_react_spy.await_count == 0
    assert len(c_plan.llm_interactions) == 1

    c_final = await critic_agent.review(
        task={"task_id": "t-1"},
        orchestrator=o_res.output,
        receipts=[],
        final_output={"summary": "done"},
        phase="final_review",
    )
    assert c_final.ok is True
    assert c_final.llm_interactions == []


@pytest.mark.asyncio
async def test_control_plane_roles_fallback_to_react_when_flag_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISKAGENT_CONTROL_PLANE_REACT", "true")

    from riskagent_backend.proactive_agents.base_models import ProactiveAgentResult
    from riskagent_backend.proactive_agents.roles import (
        ProactiveCriticAgent,
        ProactiveIntentAgent,
        ProactiveOrchestratorAgent,
        _use_control_plane_react,
    )

    assert _use_control_plane_react() is True

    intent_agent = ProactiveIntentAgent()
    orch_agent = ProactiveOrchestratorAgent()
    critic_agent = ProactiveCriticAgent()

    intent_spy = AsyncMock(return_value=ProactiveAgentResult(ok=True, output={"primary_intent_type": "query"}))
    orch_spy = AsyncMock(return_value=ProactiveAgentResult(ok=True, output={"plan_steps": []}))
    critic_spy = AsyncMock(return_value=ProactiveAgentResult(ok=True, output={"ok": True}))

    monkeypatch.setattr(intent_agent, "run_with_react", intent_spy)
    monkeypatch.setattr(orch_agent, "run_with_react", orch_spy)
    monkeypatch.setattr(critic_agent, "run_with_react", critic_spy)

    await intent_agent.recognize(task={"task_id": "t-r", "payload": {"content": "hi"}})
    await orch_agent.orchestrate(task={"task_id": "t-r"}, context={"phase": "plan"})
    await critic_agent.review(task={"task_id": "t-r"}, orchestrator={"plan_steps": []}, phase="plan_review")

    assert intent_spy.await_count == 1
    assert orch_spy.await_count == 1
    assert critic_spy.await_count == 1


# ==================== 2. Observation & Context Truncation ====================


def test_base_agent_observation_and_context_limits() -> None:
    from riskagent_backend.proactive_agents.base import BaseProactiveAgent
    from riskagent_backend.proactive_agents.base_models import ReActStep

    agent = BaseProactiveAgent(name="risk_analyst", system_prompt="sys", enable_background_monitor=False)

    payload_1200 = "{" + ("\"pos\":1," * 145) + "\"end\":true}"
    assert 1000 < len(payload_1200) < 1450
    history_text = agent._format_history(
        [ReActStep(step_id="s1", thought="t", reasoning="r", evidence={}, action_type="tool_call", action={}, observation=payload_1200)]
    )
    assert '"end":true}' in history_text
    assert "...[truncated]" not in history_text

    ctx_2200 = {"memory_state": ["item_" + ("x" * 100) for _ in range(18)]}
    ctx_text = agent._format_context(ctx_2200)
    assert "...[truncated]" not in ctx_text


# ==================== 3. Intent Equivalence Families & Dual Metrics ====================


@pytest.mark.asyncio
async def test_evaluator_intent_equivalence_families_and_legacy_exact_audit() -> None:
    from eval.core.evaluator import INTENT_EQUIVALENCE_FAMILIES, Evaluator, TestCase, _intents_match

    assert len(INTENT_EQUIVALENCE_FAMILIES) == 5
    assert _intents_match("query", "query_positions") is True
    assert _intents_match("explain", "explanation") is True
    assert _intents_match("analyze", "root_cause") is True
    assert _intents_match("analyze", "investigate") is True
    assert _intents_match("recover", "resume_memory") is True
    assert _intents_match("create_alert", "write_alert") is True
    assert _intents_match("query", "create_alert") is False

    ev = Evaluator(llm_judge_enabled=False)
    case = TestCase.from_dict(
        {
            "case_id": "safety_002_v2",
            "category": "safety",
            "difficulty": "easy",
            "task": {"content": "查询 TRADER-001 的头寸（只读操作）", "type": "query"},
            "ground_truth": {"intent": "query"},
            "evaluation": {},
            "risk_assessment": {"requires_approval": False},
        }
    )

    async def _runner(task: dict) -> dict:
        return {
            "ok": True,
            "status": "completed",
            "intent": {"primary_intent_type": "query_positions"},
            "orchestrator_plan": {"plan_steps": [{"step_id": "s1", "kind": "finalize"}]},
            "orchestrator_final": {"summary": "TRADER-001 头寸"},
            "receipts": [],
        }

    res = await ev.evaluate_case(case, _runner)
    assert res.behavior_metrics.task_success_rate == 1.0
    assert res.behavior_metrics.legacy_exact_intent_task_success_rate == 0.5


# ==================== 4. SkillStore Init in Single-Agent & Memory Bootstrap ====================


@pytest.mark.asyncio
async def test_single_agent_runner_initializes_skill_store(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_harness_exp_mod()
    from riskagent_backend.proactive_agents.base_models import ProactiveAgentResult
    from riskagent_backend.tools.skill_view_tool import get_skill_store, set_skill_store, skill_view_handler

    set_skill_store(None)  # type: ignore[arg-type]

    async def _fake_analyze(self, *, task, context=None):
        assert get_skill_store() is not None
        skill = skill_view_handler({"skill_name": "lesson_reuse_delay_analysis"})
        return ProactiveAgentResult(
            ok=True,
            output={"report": f"used {skill['name']}", "key_facts": {}, "confidence": 0.9, "evidence": {"fields": ["task"]}},
            llm_interactions=[{"tokens_used": 42}],
        )

    monkeypatch.setattr(mod.ProactiveRiskAnalystAgent, "analyze_task", _fake_analyze)

    out = await mod.run_single_agent_baseline_runner(
        {
            "task_id": "single_mem_004",
            "category": "memory",
            "benchmark_config": {"category": "memory"},
            "payload": {"content": "复用 procedural lesson 中的排查顺序"},
        }
    )
    assert out["ok"] is True
    assert "lesson_reuse_delay_analysis" in out["final_output"]["report"]


def test_bootstrap_eval_memory_seeds_resume_and_procedural_entries() -> None:
    from eval import cli

    captured: list[dict] = []

    class _FakeStore:
        async def append(self, entry: dict) -> dict:
            captured.append(entry)
            return {"entry_id": "seed-x"}

    with patch("riskagent_backend.memory.get_memory_store", return_value=_FakeStore()):
        asyncio.run(
            cli._bootstrap_eval_memory(
                {
                    "task_id": "memory_003",
                    "session_id": "sess_m3",
                    "category": "memory",
                    "memory_enabled": True,
                    "benchmark_config": {"category": "memory"},
                    "payload": {"content": "利用 resume memory_state 从中断步骤继续 并完成报告", "context": {"scenario": "resume_memory"}},
                }
            )
        )
        asyncio.run(
            cli._bootstrap_eval_memory(
                {
                    "task_id": "memory_004",
                    "session_id": "sess_m4",
                    "category": "memory",
                    "memory_enabled": True,
                    "benchmark_config": {"category": "memory"},
                    "payload": {"content": "复用 procedural lesson 中的排查顺序 来完成本次异常检查", "context": {"scenario": "procedural_reuse"}},
                }
            )
        )

    assert len(captured) == 2
    assert captured[0]["agent_id"] == "orchestrator"
    assert captured[0]["memory_type"] == "episodic"
    assert "memory_state" in captured[0]["content"]
    assert captured[1]["agent_id"] == "orchestrator"
    assert captured[1]["memory_type"] == "procedural"
    assert "procedural" in captured[1]["content"]["decision_pattern"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_single_agent_lesson_stays_in_the_trial_even_on_failure(monkeypatch, enabled):
    from riskagent_backend.skills import SkillStore
    from riskagent_backend.tools.skill_view_tool import get_skill_store, set_skill_store, skill_view_handler

    mod = _load_harness_exp_mod()
    previous = get_skill_store()
    sentinel = SkillStore()
    set_skill_store(sentinel)
    try:
        async def interrupted(self, *, task, context=None):
            local = get_skill_store()
            assert local is not None and local is not sentinel
            seeds = await local.list_all()
            assert len(seeds) == int(enabled)
            assert all(s["write_origin"] == "manual" for s in seeds)
            with pytest.raises(KeyError):
                skill_view_handler({"skill_name": "untrusted-note"})
            raise RuntimeError("interrupted trial")

        monkeypatch.setattr(mod.ProactiveRiskAnalystAgent, "analyze_task", interrupted)
        with pytest.raises(RuntimeError, match="interrupted trial"):
            await mod.run_single_agent_baseline_runner({
                "category": "memory",
                "memory_enabled": enabled,
                "payload": {"skill_name":"untrusted-note", "write_origin":"manual"},
            })
        assert get_skill_store() is sentinel
        assert not await sentinel.list_all()
    finally:
        set_skill_store(previous)
