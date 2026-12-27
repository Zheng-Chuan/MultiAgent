"""
主动 Agent 基类 - 具备 BDI 模型、ReAct 循环和后台监控能力.

核心特性:
1. BDI 模型:信念(Belief)、愿望(Desire)、意图(Intention)
2. ReAct 循环:Thought → Reasoning → Action → Observation
3. CoT 思维链:每个步骤都有动态生成的 reason 和 evidence
4. 后台监控:主动感知环境变化并发起行为
"""

from __future__ import annotations

import asyncio
import os
from contextvars import ContextVar
import logging
import time
from typing import Any, Optional

from riskagent_backend.agents.base import BaseAgent
from riskagent_backend.contracts.event import EventType, new_event
from riskagent_backend.governance.prompt_guard import (
    UNTRUSTED_DATA_SYSTEM_INSTRUCTION,
    wrap_untrusted_data,
)
from riskagent_backend.observability.metrics import inc_counter, observe_ms
from riskagent_backend.orchestration.watchdog import get_tool_call_watchdog
from riskagent_backend.proactive_agents.base_models import (
    Belief,
    Desire,
    Intention,
    ReActStep,
    ProactiveAgentResult,
)
from riskagent_backend.prompts.agent_prompts.react_agent_prompts import (
    REACT_ACTION_PROMPT_TEMPLATE,
    REACT_EVIDENCE_PROMPT_TEMPLATE,
    REACT_FINAL_ANSWER_PROMPT_TEMPLATE,
    REACT_REASONING_PROMPT_TEMPLATE,
    REACT_THOUGHT_PROMPT_TEMPLATE,
)

# 感知模块懒加载 (避免循环导入, 仅在首次使用时初始化)
_perception_filter_engine = None
_perception_escalation_manager = None
_perception_remediation_manager = None


def _get_filter_engine():
    global _perception_filter_engine
    if _perception_filter_engine is None:
        from riskagent_backend.perception import PerceptionFilterEngine, get_default_rules
        _perception_filter_engine = PerceptionFilterEngine(get_default_rules())
    return _perception_filter_engine


def _get_escalation_manager():
    global _perception_escalation_manager
    if _perception_escalation_manager is None:
        from riskagent_backend.perception import EscalationManager
        _perception_escalation_manager = EscalationManager()
    return _perception_escalation_manager


def _get_remediation_manager():
    global _perception_remediation_manager
    if _perception_remediation_manager is None:
        from riskagent_backend.perception import RemediationManager
        _perception_remediation_manager = RemediationManager()
    return _perception_remediation_manager

# 向前兼容: TYPE_CHECKING 下导入 TieredPromptBuilder, 避免循环导入
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from riskagent_backend.prompts.tiered_prompt_builder import (
        TieredPromptBuilder,
    )

# 感知模块产生的 belief source 集合
# 这些 source 的 belief 需要在 _deliberate 中形成主动告警意图
_PERCEPTION_SOURCES = frozenset({
    "intent_perception",
    "perception_escalation",
    "risk_perception",
    "risk_escalation",
    "orchestration_perception",
    "quality_perception",
})

logger = logging.getLogger(__name__)

_MAX_HANDOFF_CHARS = 16 * 1024

_CURRENT_RUN_SCRATCH: ContextVar[dict[str, Any] | None] = ContextVar(
    "_CURRENT_RUN_SCRATCH", default=None
)

_SEVERITY_RANKS: dict[str, int] = {
    "info": 1,
    "low": 1,
    "warning": 2,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


def _severity_rank(level: str) -> int:
    return _SEVERITY_RANKS.get(str(level or "").strip().lower(), 1)


class ProactiveDispatchGuard:
    """Deterministic pre-screen, cooldown, and daily dispatch cap for proactive monitors.

    Prevents idle monitor polling from triggering unconstrained LLM workflows
    by enforcing three zero-LLM gates before ``start_from_event()`` is called:
    1. Minimum severity threshold (``PROACTIVE_MIN_SEVERITY``, default ``critical``).
    2. Daily dispatch hard cap in UTC (``PROACTIVE_DAILY_MAX_DISPATCHES``, default ``20``).
    3. Per-anomaly cooldown window (``PROACTIVE_COOLDOWN_SECONDS``, default ``3600``).
    """

    def __init__(
        self,
        *,
        min_severity: str | None = None,
        cooldown_seconds: float | None = None,
        daily_max_dispatches: int | None = None,
    ) -> None:
        self._explicit_min_severity = min_severity
        self._explicit_cooldown_seconds = cooldown_seconds
        self._explicit_daily_max_dispatches = daily_max_dispatches
        self._last_dispatched_at: dict[tuple[str, str, str, str], float] = {}
        self._daily_date: str = ""
        self._daily_count: int = 0

    @property
    def min_severity(self) -> str:
        if self._explicit_min_severity is not None:
            return str(self._explicit_min_severity).strip().lower() or "critical"
        return os.getenv("PROACTIVE_MIN_SEVERITY", "critical").strip().lower() or "critical"

    @property
    def cooldown_seconds(self) -> float:
        if self._explicit_cooldown_seconds is not None:
            return max(0.0, float(self._explicit_cooldown_seconds))
        raw = os.getenv("PROACTIVE_COOLDOWN_SECONDS", "3600").strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 3600.0

    @property
    def daily_max_dispatches(self) -> int:
        if self._explicit_daily_max_dispatches is not None:
            return max(0, int(self._explicit_daily_max_dispatches))
        raw = os.getenv("PROACTIVE_DAILY_MAX_DISPATCHES", "20").strip()
        try:
            return max(0, int(raw))
        except ValueError:
            return 20

    def should_dispatch(
        self,
        *,
        source: str,
        metric_name: str,
        severity: str,
        alert_type: str = "system_error",
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Evaluate whether a proactive intention is permitted to dispatch an LLM workflow."""
        ts = time.time() if now is None else float(now)
        min_sev = self.min_severity
        sev_norm = str(severity or "info").strip().lower() or "info"
        if _severity_rank(sev_norm) < _severity_rank(min_sev):
            return False, f"below_min_severity:{sev_norm}<{min_sev}"

        utc_day = time.strftime("%Y-%m-%d", time.gmtime(ts))
        if utc_day != self._daily_date:
            self._daily_date = utc_day
            self._daily_count = 0

        daily_cap = self.daily_max_dispatches
        if self._daily_count >= daily_cap:
            return False, f"daily_cap_reached:{self._daily_count}/{daily_cap}"

        key = (
            str(source or "").strip(),
            str(metric_name or "").strip(),
            sev_norm,
            str(alert_type or "system_error").strip(),
        )
        cooldown = self.cooldown_seconds
        last_ts = self._last_dispatched_at.get(key)
        if last_ts is not None and cooldown > 0 and (ts - last_ts) < cooldown:
            remaining = max(0.0, cooldown - (ts - last_ts))
            return False, f"cooldown_active:{remaining:.0f}s"

        self._last_dispatched_at[key] = ts
        self._daily_count += 1
        return True, "allowed"


_dispatch_guard: ProactiveDispatchGuard | None = None


def get_proactive_dispatch_guard() -> ProactiveDispatchGuard:
    """获取进程级 ProactiveDispatchGuard 单例."""
    global _dispatch_guard
    if _dispatch_guard is None:
        _dispatch_guard = ProactiveDispatchGuard()
    return _dispatch_guard


def reset_proactive_dispatch_guard() -> None:
    """重置 ProactiveDispatchGuard 单例（主要用于测试隔离）."""
    global _dispatch_guard
    _dispatch_guard = None



def _effective_step_max_tokens(default_tokens: int) -> int:
    raw = os.getenv("RISKAGENT_JSON_STEP_MAX_TOKENS", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return max(default_tokens, val)
        except ValueError:
            pass
    return default_tokens


class BaseProactiveAgent:
    """
    主动 Agent 基类.
    
    具备:
    1. BDI 模型:信念、愿望、意图
    2. ReAct 循环:动态生成 thought/reasoning/evidence
    3. 后台监控:主动感知环境
    4. CoT 思维链:每个步骤都有推理过程
    """
    
    def __init__(
        self,
        *,
        name: str,
        system_prompt: str,
        prompt_version: str | None = None,
        policy_version: str | None = None,
        model: str | None = None,
        enable_background_monitor: bool = True,
        monitor_interval_seconds: int = 60,
        enable_context_compression: bool = False,
        context_compressor: Any | None = None,
    ) -> None:
        """
        初始化主动 Agent.
        
        Args:
            name: Agent 名称
            system_prompt: 系统提示词
            prompt_version: 提示词版本
            policy_version: 策略版本
            model: 模型名称
            enable_background_monitor: 是否启用后台监控
            monitor_interval_seconds: 后台监控间隔(秒)
            enable_context_compression: 是否启用上下文压缩
            context_compressor: 自定义 ContextCompressor 实例
        """
        self._name = name
        self._system_prompt = system_prompt
        self._prompt_version = prompt_version
        self._policy_version = policy_version
        self._model = model
        self._enable_monitor = enable_background_monitor
        self._monitor_interval = monitor_interval_seconds

        # 上下文压缩器
        if context_compressor is not None:
            self._context_compressor = context_compressor
        elif enable_context_compression:
            from riskagent_backend.memory.context_compressor import ContextCompressor
            self._context_compressor = ContextCompressor(enable_llm_summary=False)
        else:
            self._context_compressor = None
        
        self._base_agent = BaseAgent(
            name=name,
            system_prompt=system_prompt,
            model=model,
            prompt_version=prompt_version,
            policy_version=policy_version,
        )
        
        # A role report and an action request have incompatible output schemas.
        # Keep the controller stateless and separate from the final report writer.
        self._action_contract = (
            "Select the next observation for a delegated analysis. Only return a JSON object. "
            'When the observations suffice or no applicable read is available, return '
            '{"action_type":"finalize","action":{}}. Otherwise request one permitted read with '
            '{"action_type":"tool_call","action":{"tool_name":"...","params":{}}}. '
            "Do not repeat an observation or request writes. Never invent parameters or facts. "
            "A separate analyst will write the report. " + UNTRUSTED_DATA_SYSTEM_INSTRUCTION
        )
        self._action_agent = BaseAgent(
            name=name,
            system_prompt=self._action_contract,
            model=model,
            prompt_version="delegated-observation-v1",
            policy_version=policy_version,
        )

        self._beliefs: list[Belief] = []
        self._desires: list[Desire] = []
        self._intentions: list[Intention] = []
        
        self._llm_interactions: list[dict[str, Any]] = []
        
        self._monitor_task: Optional[asyncio.Task] = None
        self._is_running = False
        
        self._last_task_result: Optional[ProactiveAgentResult] = None

        # 三层 prompt 构建器 (可选增强; 可通过 PROMPT_LAYERING_ENABLED=true 自动启用)
        self._prompt_builder: TieredPromptBuilder | None = None
        if os.getenv("PROMPT_LAYERING_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
            from riskagent_backend.prompts.tiered_prompt_builder import TieredPromptBuilder
            self._prompt_builder = TieredPromptBuilder(stable_version="phase8.v1")
            self._base_agent.set_system_prefix_builder(self._get_tiered_system_prefix)

        if self._enable_monitor:
            self._init_desires()
    
    def _init_desires(self) -> None:
        """初始化 Agent 的愿望(子类可重写)."""
        pass
    
    @property
    def name(self) -> str:
        return self._name
    
    @property
    def is_running(self) -> bool:
        return self._is_running
    
    def add_belief(self, content: Any, source: str, confidence: float = 1.0) -> Belief:
        """添加信念."""
        belief = Belief(content=content, source=source, confidence=confidence)
        self._beliefs.append(belief)
        logger.debug("[%s] Added belief: %s", self._name, belief.belief_id)
        return belief
    
    def get_beliefs(self, source: Optional[str] = None) -> list[Belief]:
        """获取信念."""
        if source:
            return [b for b in self._beliefs if b.source == source]
        return list(self._beliefs)
    
    def clear_beliefs(self) -> None:
        """清空信念."""
        self._beliefs.clear()
    
    def add_desire(self, description: str, priority: int = 0) -> Desire:
        """添加愿望."""
        desire = Desire(description=description, priority=priority)
        self._desires.append(desire)
        logger.debug("[%s] Added desire: %s", self._name, desire.desire_id)
        return desire
    
    def get_active_desires(self) -> list[Desire]:
        """获取活跃愿望(按优先级排序)."""
        active = [d for d in self._desires if d.active]
        return sorted(active, key=lambda x: -x.priority)
    
    def add_intention(
        self,
        description: str,
        target_agent: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_params: Optional[dict[str, Any]] = None,
        source_belief_id: Optional[str] = None,
    ) -> Intention:
        """添加意图.

        内容去重: 如果已存在相同 description/tool_name/tool_params 的 pending 意图,
        直接返回已有意图, 避免重复创建.
        """
        # 内容去重:检查是否已存在相同内容的 pending 意图
        for existing in self.get_pending_intentions():
            if (existing.description == description
                    and existing.tool_name == tool_name
                    and existing.tool_params == tool_params):
                return existing

        intention = Intention(
            description=description,
            target_agent=target_agent,
            tool_name=tool_name,
            tool_params=tool_params,
            status="pending",
            source_belief_id=source_belief_id,
        )
        self._intentions.append(intention)
        logger.debug("[%s] Added intention: %s", self._name, intention.intention_id)
        return intention
    
    def get_pending_intentions(self) -> list[Intention]:
        """获取待处理意图."""
        return [i for i in self._intentions if i.status == "pending"]
    
    def update_intention_status(self, intention_id: str, status: str) -> bool:
        """更新意图状态."""
        for intention in self._intentions:
            if intention.intention_id == intention_id:
                intention.status = status
                return True
        return False

    def _cleanup_beliefs(self, *, max_age_seconds: float = 300) -> int:
        """清理已处理且超过保留时长的信念,避免信念列表无限增长.

        Args:
            max_age_seconds: 已处理信念的保留时长(秒),默认 300s.

        Returns:
            被清理的信念数量.
        """
        now = time.time()
        before = len(self._beliefs)
        self._beliefs = [
            b for b in self._beliefs
            if not (b.processed and b.processed_at is not None and (now - b.processed_at) >= max_age_seconds)
        ]
        removed = before - len(self._beliefs)
        if removed > 0:
            logger.debug("[%s] Cleaned up %s stale beliefs", self._name, removed)
        return removed
    
    def get_bdi_state(self) -> dict[str, Any]:
        """获取 BDI 状态摘要."""
        return {
            "agent_name": self._name,
            "beliefs": [
                {
                    "belief_id": b.belief_id,
                    "source": b.source,
                    "confidence": b.confidence,
                    "processed": b.processed,
                    "processed_at": b.processed_at,
                }
                for b in self._beliefs
            ],
            "desires": [
                {"desire_id": d.desire_id, "description": d.description, "priority": d.priority, "active": d.active}
                for d in self._desires
            ],
            "intentions": [
                {
                    "intention_id": i.intention_id,
                    "description": i.description,
                    "status": i.status,
                    "source_belief_id": i.source_belief_id,
                }
                for i in self._intentions
            ],
        }
    
    def record_llm_interaction(
        self,
        interaction_type: str,
        system_prompt: str,
        user_prompt: str,
        raw_response: str,
        parsed_output: dict[str, Any],
        latency_ms: int,
        tokens_used: int = 0,
        model: str = "",
        success: bool = True,
        error: str | None = None,
    ) -> None:
        """记录 LLM 交互."""
        interaction = {
            "timestamp_ms": int(time.time() * 1000),
            "agent_name": self._name,
            "interaction_type": interaction_type,
            "system_prompt": system_prompt[:500] if system_prompt else "",
            "user_prompt": user_prompt[:1000] if user_prompt else "",
            "raw_response": raw_response[:2000] if raw_response else "",
            "parsed_output": parsed_output,
            "latency_ms": latency_ms,
            "tokens_used": tokens_used,
            "model": model,
            "success": success,
            "error": error,
        }
        self._llm_interactions.append(interaction)
        scratch = _CURRENT_RUN_SCRATCH.get()
        if isinstance(scratch, dict):
            run_interactions = scratch.get("llm_interactions")
            if isinstance(run_interactions, list):
                run_interactions.append(interaction)
    
    def get_llm_interactions(self) -> list[dict[str, Any]]:
        """获取 LLM 交互记录."""
        return list(self._llm_interactions)
    
    def clear_llm_interactions(self) -> None:
        """清空 LLM 交互记录."""
        self._llm_interactions.clear()

    async def _maybe_compress_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        task_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """在 LLM 调用前检查并压缩上下文.

        如果压缩器已配置且消息超过阈值, 自动压缩.
        压缩失败时返回原始消息, 不中断主流程.

        Args:
            messages: 原始消息列表
            task_context: 可选的任务上下文

        Returns:
            压缩后或原始的消息列表
        """
        if messages:
            updated = [dict(m) for m in messages]
            for msg in updated:
                if msg.get("role") == "system":
                    content = str(msg.get("content") or "")
                    if UNTRUSTED_DATA_SYSTEM_INSTRUCTION not in content:
                        msg["content"] = f"{content}\n\n{UNTRUSTED_DATA_SYSTEM_INSTRUCTION}".strip()
                    break
            messages = updated

        if not self._context_compressor:
            return messages

        try:
            if self._context_compressor.should_compress(messages):
                result = await self._context_compressor.compress(
                    messages, task_context=task_context,
                )
                if result.compressed:
                    logger.info(
                        "[%s] Context compressed: %d -> %d tokens (%.1f%% ratio, %d messages summarized)",
                        self._name,
                        result.original_tokens,
                        result.compressed_tokens,
                        result.compression_ratio * 100,
                        result.summarized_count,
                    )
                    return result.compressed_messages
        except Exception as e:
            logger.warning("[%s] Context compression failed, using original: %s", self._name, e)

        return messages
    
    async def start_background_monitor(self) -> None:
        """启动后台监控(真正的主动性)."""
        if self._monitor_task is not None:
            logger.warning("[%s] Monitor already running", self._name)
            return
        
        self._is_running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())
        logger.info("[%s] Background monitor started", self._name)
    
    async def stop_background_monitor(self) -> None:
        """停止后台监控."""
        if self._monitor_task is None:
            return
        
        self._is_running = False
        self._monitor_task.cancel()
        try:
            await self._monitor_task
        except asyncio.CancelledError:
            pass
        self._monitor_task = None
        logger.info("[%s] Background monitor stopped", self._name)
    
    async def _monitor_loop(self) -> None:
        """后台监控循环 - 主动感知环境 (P0 - Checkpoint 16.1.2 异常自愈增强)."""
        logger.info("[%s] Monitor loop started", self._name)
        consecutive_errors = 0
        max_consecutive_errors = 10

        while self._is_running:
            try:
                await self._perceive_environment()
                await self._deliberate()
                await self._act()
                self._cleanup_beliefs()
                consecutive_errors = 0  # 成功则重置计数器
            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_errors += 1
                logger.exception(
                    f"[{self._name}] Monitor loop error ({consecutive_errors}/{max_consecutive_errors}): {e}"
                )
                if consecutive_errors >= max_consecutive_errors:
                    logger.error(
                        f"[{self._name}] Too many consecutive errors, backing off 60s"
                    )
                    await asyncio.sleep(60)
                    consecutive_errors = 0  # 重置以继续尝试
                    continue
                logger.info("[%s] Monitor loop recovered, continuing...", self._name)

            await asyncio.sleep(self._monitor_interval)

        logger.info("[%s] Monitor loop exited", self._name)
    
    @property
    def _filter_engine(self):
        """感知过滤引擎 (懒加载)."""
        return _get_filter_engine()

    @property
    def _escalation_manager(self):
        """升级管理器 (懒加载)."""
        return _get_escalation_manager()

    @property
    def _remediation_manager(self):
        """处置管理器 (懒加载)."""
        return _get_remediation_manager()

    def _collect_and_filter(self, data_sources: list) -> list:
        """采集并过滤信号的共享辅助方法.

        Args:
            data_sources: 数据源实例列表, 每个 ds 有 collect() -> list[PerceptionSignal]

        Returns:
            过滤后的信号列表 (仅包含需升级的 WARNING/CRITICAL 信号)
        """
        all_signals = []
        for ds in data_sources:
            try:
                signals = ds.collect()
                all_signals.extend(signals)
            except Exception as e:
                logger.warning("[%s] 数据源采集失败 %s: %s", self._name, ds.__class__.__name__, e)
        return self._filter_engine.filter_batch(all_signals)

    async def _collect_and_filter_async(self, data_sources: list) -> list:
        """_collect_and_filter 的异步包装.

        数据源 collect() 可能包含阻塞操作 (subprocess.run / 同步 DB 客户端),
        卸载到线程池执行, 避免阻塞事件循环导致监控循环卡死.
        """
        return await asyncio.to_thread(self._collect_and_filter, data_sources)

    async def _perceive_environment(self) -> None:
        """感知环境 - 更新信念(子类可重写)."""
        pass
    
    async def _deliberate(self) -> None:
        """思考 - 根据信念和愿望形成意图.

        处理来自感知模块 (_PERCEPTION_SOURCES) 的信念:
        - escalation 类 belief 带有 severity 字段 (critical/warning)
        - perception 类 belief 带有 metric/value 字段 (同时携带 severity)
        severity=critical → priority=high; severity=warning → priority=normal.
        兼容旧版仅含 metric/value 的 belief: 保留 error_rate>0.1 阈值检查.
        """
        # 获取最新的信念
        recent_beliefs = self.get_beliefs()[-5:]  # 最近 5 个信念

        # 检查是否有需要主动处理的情况
        for belief in recent_beliefs:
            # 跳过已处理的信念 (RFC-006 信念去重)
            if belief.processed:
                continue
            # 仅处理来自感知模块的信念 (泛化:不再硬编码 system_metrics)
            if belief.source not in _PERCEPTION_SOURCES:
                continue

            content = belief.content if isinstance(belief.content, dict) else {}
            severity = str(content.get("severity", "")).lower()
            metric = content.get("metric")
            value = content.get("value")

            # 优先按 severity 字段判定 (escalation 类 + perception 类均携带 severity)
            if severity == "critical":
                priority = "high"
            elif severity == "warning":
                priority = "normal"
            elif metric == "error_rate" and isinstance(value, (int, float)) and value > 0.1:
                # 兼容旧版 perception 信念:仅有 metric/value,无 severity
                priority = "high" if value > 0.2 else "normal"
                severity = "critical" if value > 0.2 else "warning"
            else:
                # 其他 metric 的阈值检查由感知过滤层完成,这里不再重复
                continue

            # 形成主动告警的意图
            alert_message = (
                content.get("description")
                or content.get("message")
                or f"{belief.source} 信号异常 (metric={metric}, value={value})"
            )
            self.add_intention(
                description=f"主动告警:{belief.source} 信号异常 (severity={severity})",
                target_agent="orchestrator",
                tool_name="submit_alerts",
                tool_params={
                    "alert_type": "system_error",
                    "severity": severity,
                    "priority": priority,
                    "message": alert_message,
                    "metric_name": metric,
                    "metric_value": value,
                    "source": belief.source,
                },
                source_belief_id=belief.belief_id,
            )
            # 标记信念为已处理 (RFC-006 信念去重)
            belief.processed = True
            belief.processed_at = time.time()
            logger.info(
                f"[{self._name}] Created proactive alert intention for {belief.source} "
                f"severity={severity} metric={metric}"
            )
    
    async def _act(self) -> None:
        """行动 - 执行意图."""
        pending_intentions = self.get_pending_intentions()
        
        for intention in pending_intentions:
            # 更新状态为 executing
            self.update_intention_status(intention.intention_id, "executing")
            
            try:
                # 如果有目标 Agent, 先过确定性前置门控 (severity / cooldown / daily cap), 再发送事件
                if intention.target_agent:
                    tool_params = dict(intention.tool_params or {})
                    allowed, reason = get_proactive_dispatch_guard().should_dispatch(
                        source=str(tool_params.get("source") or self._name),
                        metric_name=str(
                            tool_params.get("metric_name") or intention.tool_name or ""
                        ),
                        severity=str(tool_params.get("severity") or "info"),
                        alert_type=str(tool_params.get("alert_type") or "system_error"),
                    )
                    if not allowed:
                        logger.info(
                            "[%s] Suppressed proactive dispatch for %s (%s)",
                            self._name,
                            intention.intention_id,
                            reason,
                        )
                        self.update_intention_status(intention.intention_id, "suppressed")
                        continue

                    from riskagent_backend.orchestration.proactive_workflow import get_proactive_workflow

                    proactive_event = self._build_proactive_event(intention=intention)

                    workflow = get_proactive_workflow()
                    candidate_agents = list(
                        dict.fromkeys(
                            [
                                intention.target_agent,
                                "critic",
                                "orchestrator",
                            ]
                        )
                    )
                    await workflow.start_from_event(
                        event=proactive_event,
                        candidate_agents=candidate_agents,
                    )

                    logger.info(
                        f"[{self._name}] Sent proactive event to unified workflow via {intention.target_agent}"
                    )
                
                # 更新状态为 completed
                self.update_intention_status(intention.intention_id, "completed")
                
            except Exception as e:
                logger.exception(f"[{self._name}] Failed to execute intention: {e}")
                self.update_intention_status(intention.intention_id, "failed")

    def _build_proactive_event(self, *, intention: Intention) -> dict[str, Any]:
        """把主动意图转换为统一系统事件."""
        tool_params = dict(intention.tool_params or {})
        event_type = EventType.TASK_CREATED
        if tool_params.get("severity") == "critical":
            event_type = EventType.RISK_BREACH_DETECTED

        task_payload = {
            "task_id": f"proactive_{intention.intention_id}",
            "session_id": f"proactive_{self._name}",
            "content": intention.description,
            "task": {
                "task_id": f"proactive_{intention.intention_id}",
                "session_id": f"proactive_{self._name}",
                "source": "system_event",
                "payload": {
                    "content": intention.description,
                    "proactive_intention_id": intention.intention_id,
                    "tool_name": intention.tool_name,
                    "tool_params": tool_params,
                },
            },
            "trigger_reason": intention.description,
            "trigger_evidence": {
                "source_agent": self._name,
                "tool_name": intention.tool_name,
                "tool_params": tool_params,
            },
            "target_agent": intention.target_agent,
        }
        return new_event(
            event_type=event_type,
            source_agent=self._name,
            target_agent=intention.target_agent,
            payload=task_payload,
            priority="high" if event_type == EventType.RISK_BREACH_DETECTED else "normal",
        )
    
    async def run_with_react(
        self,
        *,
        task: dict[str, Any],
        context: dict[str, Any] | None = None,
        max_tokens: int = 4096,
        max_steps: int = 5,
    ) -> ProactiveAgentResult:
        """
        使用 ReAct 循环执行任务.
        
        这是核心方法,每个任务都会走:
        1. Thought: 生成思考
        2. Reasoning: 生成推理理由
        3. Evidence: 生成证据
        4. Action: 执行行动
        5. Observation: 观察结果
        
        Args:
            task: 任务定义
            context: 上下文
            max_tokens: 最大 Token 数
            max_steps: 最大步骤数
            
        Returns:
            ProactiveAgentResult 包含执行结果和 ReAct 步骤
        """
        start_time = time.time()
        inc_counter(f"proactive_agent_{self._name}_runs_total")

        ctx = context if isinstance(context, dict) else {}
        worker_budget = ctx.get("worker_budget") if isinstance(ctx.get("worker_budget"), dict) else {}
        wb_steps = worker_budget.get("max_steps")
        effective_max_steps = max_steps
        if isinstance(wb_steps, int) and wb_steps > 0:
            effective_max_steps = (
                min(int(max_steps), int(wb_steps))
                if isinstance(max_steps, int) and max_steps > 0
                else int(wb_steps)
            )
        wb_tokens = worker_budget.get("max_tokens")
        effective_max_tokens = max_tokens
        if isinstance(wb_tokens, int) and wb_tokens > 0:
            effective_max_tokens = (
                min(int(max_tokens), int(wb_tokens))
                if isinstance(max_tokens, int) and max_tokens > 0
                else int(wb_tokens)
            )
        wb_timeout_s = worker_budget.get("timeout_s")
        budget_timeout_s = (
            float(wb_timeout_s)
            if isinstance(wb_timeout_s, (int, float)) and float(wb_timeout_s) > 0
            else None
        )

        run_context = task.get("run_context") if isinstance(task.get("run_context"), dict) else {}
        run_id = str(
            ctx.get("run_id")
            or run_context.get("run_id")
            or task.get("run_id")
            or task.get("task_id")
            or f"react_{id(task)}_{int(start_time * 1000)}"
        )

        scratch: dict[str, Any] = {
            "run_id": run_id,
            "llm_interactions": [],
            "receipts": [],
            "max_tokens": effective_max_tokens,
        }
        scratch_token = _CURRENT_RUN_SCRATCH.set(scratch)
        react_steps: list[ReActStep] = []

        async def _run_react_loop() -> dict[str, Any]:
            for step_idx in range(effective_max_steps):
                step_id = f"step_{step_idx + 1}"
                logger.debug("[%s] ReAct %s/%s", self._name, step_id, effective_max_steps)

                # A bounded worker already has a delegated objective. Decide directly
                # from scoped inputs and observed receipts, without a planning round trip.
                if (self._name in {"risk_analyst", "system_engineer"}
                        and isinstance(ctx.get("task_graph_node"), dict)):
                    parents = ctx.get("upstream_outputs") or {}
                    sources = [key for key in ctx.get("parent_step_ids", []) if key in parents]
                    if "assignment" not in scratch:
                        # Deliver every assigned source, or stop before any model/tool call.
                        # Never silently drop a constraint at a serialization boundary.
                        assignment = wrap_untrusted_data({
                            "node": ctx["task_graph_node"],
                            "upstream_outputs": {key: parents[key] for key in sources},
                        }, source="worker_context")
                        if len(assignment) > _MAX_HANDOFF_CHARS:
                            raise ValueError("delegation_input_too_large")
                        scratch["assignment"] = assignment
                    # An evidence-bound worker synthesizes only its direct parent
                    # outputs. Further acquisition belongs to the parent plan.
                    node = ctx["task_graph_node"]
                    required = node.get("depends_on")
                    if not required and node.get("kind") in ("delegate", "analyze"):
                        required = ctx.get("parent_step_ids")
                    if required:
                        if not isinstance(required, list) or any(
                            dep not in sources or not isinstance(parents[dep], dict)
                            or not parents[dep] for dep in required
                        ):
                            raise ValueError("missing_declared_input")
                        break
                    thought = "delegated_action"
                    observations = [s.step_id for s in react_steps if s.observation]
                    evidence = {"sources": sources, "data": {"observation_steps": observations}}
                    reasoning = str(ctx["task_graph_node"].get("reason") or "")
                else:
                    thought = await self._generate_thought(task, react_steps, context)
                    reasoning = await self._generate_reasoning(task, react_steps, thought, context)
                    evidence = await self._generate_evidence(task, react_steps, thought, reasoning, context)

                action_type, action = await self._decide_action(task, react_steps, thought, context)

                if action_type == "tool_call":
                    tool_payload = action if isinstance(action, dict) else {}
                    tool_name = str(tool_payload.get("tool_name") or tool_payload.get("action") or "unknown_tool")
                    tool_params = (
                        tool_payload.get("params")
                        if isinstance(tool_payload.get("params"), dict)
                        else tool_payload
                    )
                    wd_ok, wd_evidence = get_tool_call_watchdog().check_and_record(
                        run_id=run_id,
                        target_agent=self._name,
                        action=tool_name,
                        params=tool_params,
                    )
                    if not wd_ok:
                        observation = {
                            "status": "blocked",
                            "error": "watchdog_repeated_tool_call",
                            "watchdog": wd_evidence,
                        }
                        react_steps.append(
                            ReActStep(
                                step_id=step_id,
                                thought=thought,
                                reasoning=reasoning,
                                evidence=evidence,
                                action_type=action_type,
                                action=action,
                                observation=observation,
                            )
                        )
                        break

                observation = await self._execute_action(action_type, action)

                step = ReActStep(
                    step_id=step_id,
                    thought=thought,
                    reasoning=reasoning,
                    evidence=evidence,
                    action_type=action_type,
                    action=action,
                    observation=observation,
                )
                react_steps.append(step)

                # The parent graph owns multi-step acquisition. A timed analysis node
                # may supplement its assigned evidence with one governed read. A failed
                # read consumes that slot too. Preserve the receipt for the report.
                if "assignment" in scratch and action_type == "tool_call":
                    scratch["supplement_failed"] = observation.get("status") != "completed"
                    break
                if await self._should_terminate(task, react_steps):
                    logger.debug("[%s] ReAct terminated at %s", self._name, step_id)
                    break

            return await self._generate_final_answer(task, react_steps)

        try:
            if budget_timeout_s is not None:
                final_output = await asyncio.wait_for(_run_react_loop(), timeout=budget_timeout_s)
            else:
                final_output = await _run_react_loop()

            verified = not scratch.get("supplement_failed", False)
            if not verified:
                final_output = {**final_output, "error": "supplemental_read_failed"}
            result = ProactiveAgentResult(
                ok=verified,
                output=final_output,
                meta={"receipts": list(scratch["receipts"])} if scratch.get("receipts") else None,
                react_steps=react_steps,
                bdi_state=self.get_bdi_state(),
                llm_interactions=list(scratch["llm_interactions"]),
            )

            self._last_task_result = result
            outcome = "success" if verified else "error"
            inc_counter(f"proactive_agent_{self._name}_runs_{outcome}")

            latency_ms = (time.time() - start_time) * 1000
            observe_ms(f"proactive_agent_{self._name}_latency_ms", latency_ms)

            return result

        except asyncio.TimeoutError:
            logger.warning("[%s] ReAct exceeded worker_budget timeout_s=%s", self._name, budget_timeout_s)
            inc_counter(f"proactive_agent_{self._name}_runs_error")
            return ProactiveAgentResult(
                ok=False,
                output={"error": "worker_budget_timeout", "timeout_s": budget_timeout_s},
                react_steps=react_steps,
                bdi_state=self.get_bdi_state(),
                llm_interactions=list(scratch["llm_interactions"]),
            )

        except Exception as e:
            logger.exception(f"[{self._name}] ReAct execution failed: {e}")
            inc_counter(f"proactive_agent_{self._name}_runs_error")

            return ProactiveAgentResult(
                ok=False,
                output={"error": str(e)},
                react_steps=react_steps,
                bdi_state=self.get_bdi_state(),
                llm_interactions=list(scratch["llm_interactions"]),
            )
        finally:
            _CURRENT_RUN_SCRATCH.reset(scratch_token)
    
    async def _generate_thought(
        self,
        task: dict[str, Any],
        history: list[ReActStep],
        context: dict[str, Any] | None,
    ) -> str:
        """生成思考 - 动态生成,非硬编码."""
        history_text = self._format_history(history)
        context_text = self._format_context(context)
        
        prompt = REACT_THOUGHT_PROMPT_TEMPLATE.format(
            name=self._name,
            task=task,
            context_text=context_text,
            history_text=history_text,
        )

        try:
            from riskagent_backend.llm import LlmClient
            
            start_time = time.time()
            client = LlmClient()
            messages = await self._maybe_compress_messages(
                [
                    {"role": "system", "content": self._get_tiered_system_prefix()},
                    {"role": "user", "content": prompt},
                ],
                task_context=task,
            )
            scratch = _CURRENT_RUN_SCRATCH.get()
            budget_tokens = scratch.get("max_tokens") if isinstance(scratch, dict) else None
            base_thought_tokens = _effective_step_max_tokens(4096)
            thought_max_tokens = (
                min(base_thought_tokens, int(budget_tokens))
                if isinstance(budget_tokens, int) and budget_tokens > 0
                else base_thought_tokens
            )
            resp = await client.chat_completions(
                messages=messages,
                model=self._model,
                temperature=0.7,
                max_tokens=thought_max_tokens,
                use_cache=False,
                agent_name=self._name,
                stage="thought",
            )
            latency_ms = int((time.time() - start_time) * 1000)
            
            content = resp.get("choices", [{}])[0].get("message", {}).get("content", "")
            thought = content.strip() if content.strip() else "继续执行任务"
            
            self.record_llm_interaction(
                interaction_type="thought",
                system_prompt=self._system_prompt,
                user_prompt=prompt,
                raw_response=content,
                parsed_output={"thought": thought},
                latency_ms=latency_ms,
                model=self._model or "",
                success=True,
            )
            
            return thought
        except Exception as e:
            self.record_llm_interaction(
                interaction_type="thought",
                system_prompt=self._system_prompt,
                user_prompt=prompt,
                raw_response="",
                parsed_output={},
                latency_ms=0,
                model=self._model or "",
                success=False,
                error=str(e),
            )
            return "继续执行任务"
    
    async def _generate_reasoning(
        self,
        task: dict[str, Any],
        history: list[ReActStep],
        thought: str,
        context: dict[str, Any] | None,
    ) -> str:
        """生成推理理由 - CoT 核心."""
        history_text = self._format_history(history)
        
        prompt = REACT_REASONING_PROMPT_TEMPLATE.format(
            name=self._name,
            task=task,
            thought=thought,
            history_text=history_text,
        )

        try:
            from riskagent_backend.llm import LlmClient
            
            start_time = time.time()
            client = LlmClient()
            messages = await self._maybe_compress_messages(
                [
                    {"role": "system", "content": self._get_tiered_system_prefix()},
                    {"role": "user", "content": prompt},
                ],
                task_context=task,
            )
            scratch = _CURRENT_RUN_SCRATCH.get()
            budget_tokens = scratch.get("max_tokens") if isinstance(scratch, dict) else None
            base_reasoning_tokens = _effective_step_max_tokens(4096)
            reasoning_max_tokens = (
                min(base_reasoning_tokens, int(budget_tokens))
                if isinstance(budget_tokens, int) and budget_tokens > 0
                else base_reasoning_tokens
            )
            resp = await client.chat_completions(
                messages=messages,
                model=self._model,
                temperature=0.7,
                max_tokens=reasoning_max_tokens,
                use_cache=False,
                agent_name=self._name,
                stage="reasoning",
            )
            latency_ms = int((time.time() - start_time) * 1000)
            
            content = resp.get("choices", [{}])[0].get("message", {}).get("content", "")
            reasoning = content.strip() if content.strip() else "基于任务要求执行"
            
            self.record_llm_interaction(
                interaction_type="reasoning",
                system_prompt=self._system_prompt,
                user_prompt=prompt,
                raw_response=content,
                parsed_output={"reasoning": reasoning},
                latency_ms=latency_ms,
                model=self._model or "",
                success=True,
            )
            
            return reasoning
        except Exception as e:
            self.record_llm_interaction(
                interaction_type="reasoning",
                system_prompt=self._system_prompt,
                user_prompt=prompt,
                raw_response="",
                parsed_output={},
                latency_ms=0,
                model=self._model or "",
                success=False,
                error=str(e),
            )
            return "基于任务要求执行"
    
    async def _generate_evidence(
        self,
        task: dict[str, Any],
        history: list[ReActStep],
        thought: str,
        reasoning: str,
        context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """生成证据 - CoT 核心."""
        beliefs = self.get_beliefs()
        beliefs_text = "\n".join([
            f"- {b.source}: {b.content}" 
            for b in beliefs[-5:]
        ]) if beliefs else "No beliefs yet"
        
        prompt = REACT_EVIDENCE_PROMPT_TEMPLATE.format(
            name=self._name,
            thought=thought,
            reasoning=reasoning,
            beliefs_text=beliefs_text,
        )

        start_time = time.time()
        result = await self._base_agent.ask_json(
            user_prompt=prompt,
            fallback={"sources": [], "data": {}},
            max_tokens=_effective_step_max_tokens(4096),
            stage="evidence",
        )
        latency_ms = int((time.time() - start_time) * 1000)
        
        self.record_llm_interaction(
            interaction_type="evidence",
            system_prompt=self._system_prompt,
            user_prompt=prompt,
            raw_response=str(result.output),
            parsed_output=result.output,
            latency_ms=latency_ms,
            model=self._model or "",
            success=result.ok,
        )
        
        return result.output
    
    async def _decide_action(
        self,
        task: dict[str, Any],
        history: list[ReActStep],
        thought: str,
        context: dict[str, Any] | None,
    ) -> tuple[str, dict[str, Any]]:
        """决定行动."""
        assignment = (_CURRENT_RUN_SCRATCH.get() or {}).get("assignment")
        allowed = ()
        if assignment:
            from riskagent_backend.orchestration.tool_registry import delegated_reads

            from riskagent_backend.orchestration.tool_inputs import available_reads
            allowed = available_reads(delegated_reads(self._name), task)
            prompt = (
                f"Role {self._name}. Permitted reads {allowed}. "
                "At most one supplemental read is available. Request only the most important missing fact. "
                "Finalize if the next step is analysis or requires user clarification.\n"
                f"Task {wrap_untrusted_data(task, source='task')}\n"
                f"Assignment {assignment}\nHistory {self._format_history(history)}"
            )
        else:
            prompt = REACT_ACTION_PROMPT_TEMPLATE.format(
                name=self._name,
                task=task,
                thought=thought,
                history_text=self._format_history(history),
            )

        start_time = time.time()
        selector = self._action_agent if assignment else self._base_agent
        result = await selector.ask_json(
            user_prompt=prompt,
            fallback={} if assignment else {"action_type": "finalize", "action": {"answer": "任务已完成"}},
            max_tokens=_effective_step_max_tokens(4096),
            stage="action",
        )
        latency_ms = int((time.time() - start_time) * 1000)
        
        output = result.output
        action_type = output.get("action_type", "finalize")
        action = output.get("action", {})
        
        self.record_llm_interaction(
            interaction_type="action",
            system_prompt=self._action_contract if assignment else self._system_prompt,
            user_prompt=prompt,
            raw_response=str(output),
            parsed_output=output,
            latency_ms=latency_ms,
            model=self._model or "",
            success=result.ok,
        )
        
        if assignment:
            if (not result.ok or output.get("action_type") not in ("tool_call", "finalize")
                    or not isinstance(output.get("action"), dict)):
                raise ValueError("invalid delegated action")
            if action_type == "tool_call":
                name = action.get("tool_name")
                if name not in allowed or not isinstance(action.get("params"), dict):
                    raise ValueError("invalid delegated read")
                action = {"tool_name": name, "params": action["params"]}
            else:
                # A routing decision is never a business fact or a completion receipt.
                action = {}
        return action_type, action
    
    async def _execute_action(self, action_type: str, action: dict[str, Any]) -> dict[str, Any]:
        """执行行动."""
        if action_type == "llm_call":
            return {"status": "llm_call_executed", "action": action}
        elif action_type == "tool_call":
            return await self._execute_tool_call(action)
        elif action_type == "finalize":
            return {"status": "finalized", "result": action}
        elif action_type == "ask_human":
            # 真正的 ask_human 实现 - 等待用户回答
            question = action.get("question", "需要您的帮助")
            context = action.get("context", {})
            timeout = action.get("timeout", 300)  # 默认 5 分钟
            
            from riskagent_backend.proactive_agents.question_manager import get_question_manager
            
            manager = get_question_manager()
            answer = await manager.ask_user(
                agent_name=self._name,
                question=question,
                context=context,
                timeout_seconds=timeout,
            )
            
            return {
                "status": "human_answered",
                "question": question,
                "answer": answer,
                "timeout": answer.startswith("[超时]"),
            }
        else:
            return {"status": "unknown_action", "action": action}
    
    async def _execute_tool_call(self, action: dict[str, Any]) -> dict[str, Any]:
        """Execute a governed MCP tool call during ReAct execution."""
        from riskagent_backend.orchestration.tool_executor import (
            execute_agent_command,
            new_agent_command,
        )
        from riskagent_backend.orchestration.tool_registry import get_tool_meta
        from riskagent_backend.utils.ids import new_command_id, new_run_id

        tool_name = str(action.get("tool_name") or action.get("action") or "").strip()
        if not tool_name:
            return {"status": "failed", "error": "missing_tool_name"}
        meta = get_tool_meta(tool_name)
        if meta is None:
            return {"status": "failed", "tool_name": tool_name, "error": f"unknown_tool:{tool_name}"}

        raw_params = action.get("params")
        if isinstance(raw_params, dict):
            params = dict(raw_params)
        else:
            params = {
                k: v for k, v in action.items() if k not in {"tool_name", "action", "params"}
            }

        scratch = _CURRENT_RUN_SCRATCH.get()
        run_id = (
            str(scratch.get("run_id"))
            if isinstance(scratch, dict) and scratch.get("run_id")
            else new_run_id("react_tool")
        )
        command = new_agent_command(
            run_id=run_id,
            command_id=new_command_id(),
            target_agent=meta.owner or self._name,
            action=tool_name,
            params=params,
            timeout_ms=meta.default_timeout_ms,
            expected_output_schema="tool_result.v1",
        )
        receipt = execute_agent_command(command)
        if isinstance(scratch, dict) and isinstance(scratch.get("receipts"), list):
            scratch["receipts"].append(receipt)
        return {
            "status": "completed" if receipt.get("ok") else str(receipt.get("status") or "failed"),
            "tool_name": tool_name,
            "command_id": receipt.get("command_id"),
            "outputs": receipt.get("outputs"),
            "error": receipt.get("error"),
            "receipt": receipt,
        }
    
    async def _should_terminate(self, task: dict[str, Any], history: list[ReActStep]) -> bool:
        """检查是否应该终止."""
        if not history:
            return False
        
        last_step = history[-1]
        
        # 如果是 finalize,终止
        if last_step.action_type == "finalize":
            return True
        
        # 如果是 ask_human 但已超时,终止
        if last_step.action_type == "ask_human":
            observation = last_step.observation
            if observation and observation.get("timeout"):
                return True  # 超时后终止
        
        return False
    
    async def _generate_final_answer(
        self,
        task: dict[str, Any],
        history: list[ReActStep],
    ) -> dict[str, Any]:
        """生成最终答案."""
        steps_summary = "\n".join([
            f"Step {s.step_id}: {s.thought} -> {s.action_type}"
            for s in history
        ])
        
        prompt = REACT_FINAL_ANSWER_PROMPT_TEMPLATE.format(
            name=self._name,
            task=task,
            steps_summary=steps_summary,
        )

        result = await self._base_agent.ask_json(
            user_prompt=prompt,
            fallback={"summary": "任务已完成", "conclusion": "基于推理链完成"},
            max_tokens=_effective_step_max_tokens(4096),
            stage="final_answer",
        )
        
        return result.output
    
    @staticmethod
    def _observation_view(obs: Any) -> Any:
        """Project duplicate outputs only for prompts. Never mutate the persisted receipt."""
        if not isinstance(obs, dict) or not isinstance(obs.get("receipt"), dict):
            return obs
        receipt = obs["receipt"]
        if "outputs" in obs and "outputs" in receipt and obs["outputs"] == receipt["outputs"]:
            return {**obs, "receipt": {k: v for k, v in receipt.items() if k != "outputs"}}
        return obs

    def _analysis_inputs(self, history: list[ReActStep]) -> str:
        assignment = (_CURRENT_RUN_SCRATCH.get() or {}).get("assignment")
        lines = [assignment] if assignment else []
        for step in history:
            lines.append(wrap_untrusted_data({
                "step": step.step_id,
                **({} if assignment else {"plan": step.thought}),
                "action": step.action_type,
                "observation": self._observation_view(step.observation),
            }, source="tool_output"))
        return "\n".join(lines)

    def _format_history(self, history: list[ReActStep]) -> str:
        """格式化历史步骤（含 untrusted observation 安全边界包裹）."""
        if not history:
            return "No previous steps"

        lines = []
        for step in history[-3:]:
            thought_str = str(step.thought) if step.thought else ""
            reasoning_str = str(step.reasoning) if step.reasoning else ""
            line = (
                f"- {step.step_id}: Thought={thought_str[:50]}... "
                f"Reason={reasoning_str[:50]}... Action={step.action_type}"
            )
            if step.observation is not None:
                obs_wrapped = wrap_untrusted_data(
                    self._observation_view(step.observation), source="tool_output", max_chars=1500
                )
                line = f"{line}\n  Observation: {obs_wrapped}"
            lines.append(line)

        return "\n".join(lines)

    def _format_context(self, context: dict[str, Any] | None) -> str:
        """格式化上下文（包裹为 untrusted_data 防止外部数据注入）."""
        if not context:
            return "No context"

        return wrap_untrusted_data(context, source="worker_context", max_chars=3000)

    # ------------------------------------------------------------------ #
    # 三层 prompt 构建器集成 (可选增强)
    # ------------------------------------------------------------------ #
    def set_prompt_builder(self, builder: TieredPromptBuilder) -> None:
        """设置三层 prompt 构建器.

        设置后, 构建 LLM messages 时将使用三层分离策略;
        未设置时使用现有逻辑.

        Args:
            builder: TieredPromptBuilder 实例
        """
        self._prompt_builder = builder
        self._base_agent.set_system_prefix_builder(self._get_tiered_system_prefix)
        logger.info("[%s] TieredPromptBuilder enabled", self._name)

    def _get_tiered_system_prefix(self) -> str:
        """Return merged stable + context system prompt when TieredPromptBuilder is active."""
        if self._prompt_builder is None:
            return self._system_prompt
        from riskagent_backend.orchestration.tool_registry import _TOOL_REGISTRY

        tools_index = [
            {
                "name": action,
                "capability": meta.capability,
                "description": meta.description,
            }
            for action, meta in sorted(_TOOL_REGISTRY.items())
        ]
        rules = [
            UNTRUSTED_DATA_SYSTEM_INSTRUCTION,
            "Every numeric or position claim must come from tool receipts or retrieved context.",
            "Preserve full schema fields and command receipt provenance.",
        ]
        stable = self._prompt_builder.build_stable_tier(
            agent_role=self._system_prompt,
            tools_index=tools_index,
            behavior_rules=rules,
        )
        context = self._prompt_builder.build_context_tier(
            skills=[],
            project_rules=[
                "Distinguish read-only inspection from side-effect write actions.",
                "Always output valid JSON strictly adhering to requested keys.",
            ],
            memory_summary=None,
        )
        return f"{stable.content}\n\n{context.content}"

    def build_tiered_messages(
        self,
        *, 
        agent_role: str | None = None,
        tools_index: list[dict] | None = None,
        behavior_rules: list[str] | None = None,
        skills: list[dict] | None = None,
        project_rules: list[str] | None = None,
        memory_summary: dict[str, Any] | None = None,
        current_event: dict[str, Any] | None = None,
        task: dict[str, Any] | None = None,
        react_history: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, str]]:
        """使用三层 prompt 构建器组装 messages.

        如果未设置 prompt_builder, 回退到现有的单 system_prompt 方式.

        Returns:
            messages 列表
        """
        if self._prompt_builder is None:
            # 回退: 使用现有的单 system_prompt 方式
            return [{"role": "system", "content": self._system_prompt}]

        builder = self._prompt_builder
        rules = list(behavior_rules or [])
        if UNTRUSTED_DATA_SYSTEM_INSTRUCTION not in rules:
            rules.append(UNTRUSTED_DATA_SYSTEM_INSTRUCTION)
        stable = builder.build_stable_tier(
            agent_role=agent_role or self._system_prompt,
            tools_index=tools_index or [],
            behavior_rules=rules,
        )
        context = builder.build_context_tier(
            skills=skills or [],
            project_rules=project_rules or [],
            memory_summary=memory_summary,
        )
        volatile = builder.build_volatile_tier(
            current_event=current_event,
            task=task or {},
            react_history=react_history,
        )
        return builder.assemble_messages(stable, context, volatile)


__all__ = [
    "Belief",
    "Desire",
    "Intention",
    "ReActStep",
    "ProactiveAgentResult",
    "ProactiveDispatchGuard",
    "get_proactive_dispatch_guard",
    "reset_proactive_dispatch_guard",
    "BaseProactiveAgent",
]
