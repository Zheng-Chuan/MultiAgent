"""LLM Token 用量追踪与告警模块.

职责:
- 记录每次 LLM 调用的真实 token 消耗到 Prometheus 指标
- 输出结构化日志
- 维护滑动窗口内的累计用量
- 超过阈值时触发告警（仅告警不阻断）
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from riskagent_backend.config import safe_env_float, safe_env_int
from riskagent_backend.observability.metrics import (
    inc_counter,
    observe_ms,
    set_gauge,
)

from riskagent_backend.llm.cost_model import get_pricing

logger = logging.getLogger(__name__)


def _safe_int(value: Any, default: int = 0) -> int:
    """防御性转换为 int，处理 None / 非数字类型."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    """防御性转换为 float."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class TokenUsageRecord:
    """单次 LLM 调用的 token 用量记录."""

    timestamp: float
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: float = 0.0
    cached: bool = False
    prefix_cache_savings: int = 0
    tier_breakdown: dict[str, int] = field(default_factory=dict)
    agent_name: str = ""        # 调用方 Agent 名称
    stage: str = ""             # 调用阶段 (thought/reasoning/evidence/action/final_answer 等)


@dataclass
class TokenUsageMetrics:
    """三层 prompt 分离 + token 优化的扩展指标.

    在原有 TokenUsageRecord 基础上, 增加了:
    - cache_hit_rate: 缓存命中率
    - prefix_cache_savings: 前缀缓存节省的 token 数
    - tier_breakdown: 各层级的 token 消耗明细
    - cost_estimate: 估算成本
    """

    total_tokens: int
    prompt_tokens: int
    completion_tokens: int
    cache_hit_rate: float
    prefix_cache_savings: int
    tier_breakdown: dict[str, int]  # {"stable": N, "context": N, "volatile": N}
    cost_estimate: float


class TokenTracker:
    """LLM Token 用量追踪器.

    - 线程安全
    - 滑动窗口（小时 + 日）累计统计
    - 超过阈值时仅告警（日志 + counter），不抛异常
    """

    def __init__(self, window_s: int = 3600, daily_window_s: int = 86400) -> None:
        self._window_s = int(window_s) if window_s and window_s > 0 else 3600
        self._daily_window_s = (
            int(daily_window_s) if daily_window_s and daily_window_s > 0 else 86400
        )

        self._hourly_threshold = safe_env_int("LLM_TOKEN_ALERT_HOURLY", 100_000)
        self._daily_threshold = safe_env_int("LLM_TOKEN_ALERT_DAILY", 2_000_000)

        self._lock: threading.Lock = threading.Lock()
        self._records: deque[TokenUsageRecord] = deque()
        self._daily_records: deque[TokenUsageRecord] = deque()

        self._hourly_alert_triggered: bool = False
        self._daily_alert_triggered: bool = False

    # ------------------------------------------------------------------ #
    # 公共 API
    # ------------------------------------------------------------------ #
    def record(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        latency_ms: float = 0.0,
        cached: bool = False,
        prefix_cache_savings: int = 0,
        tier_breakdown: dict[str, int] | None = None,
        agent_name: str = "",
        stage: str = "",
        timestamp: float | None = None,
    ) -> None:
        """记录一次 LLM 调用的 token 用量.

        Args:
            agent_name: 调用方 Agent 名称（可选，用于维度聚合）
            stage: 调用阶段标签（可选，如 thought/reasoning/evidence/action/final_answer）
        """
        try:
            model_str = str(model) if model is not None else "unknown"
            p_tokens = _safe_int(prompt_tokens)
            c_tokens = _safe_int(completion_tokens)
            t_tokens = _safe_int(total_tokens)
            if t_tokens <= 0 and (p_tokens > 0 or c_tokens > 0):
                t_tokens = p_tokens + c_tokens
            latency = _safe_float(latency_ms)
            cached_bool = bool(cached)
            cache_savings = _safe_int(prefix_cache_savings, default=p_tokens if cached_bool else 0)
            normalized_tiers = self._normalize_tier_breakdown(tier_breakdown)

            # 1) Prometheus counters
            label_model = {"model": model_str}
            try:
                if p_tokens > 0:
                    inc_counter(
                        "rm_llm_prompt_tokens_total", labels=label_model, value=p_tokens
                    )
                if c_tokens > 0:
                    inc_counter(
                        "rm_llm_completion_tokens_total",
                        labels=label_model,
                        value=c_tokens,
                    )
                if t_tokens > 0:
                    inc_counter(
                        "rm_llm_tokens_total", labels=label_model, value=t_tokens
                    )
                inc_counter(
                    "rm_llm_calls_total",
                    labels={"model": model_str, "cached": "true" if cached_bool else "false"},
                    value=1,
                )
            except Exception:  # pragma: no cover - 指标失败不阻断
                logger.debug("inc_counter failed in token_tracker", exc_info=True)

            # 2) latency 观测
            if latency > 0:
                try:
                    observe_ms("rm_llm_latency", latency, labels=label_model)
                except Exception:  # pragma: no cover
                    logger.debug("observe_ms failed in token_tracker", exc_info=True)

            # 3) 结构化日志
            logger.info(
                "llm_token_usage model=%s prompt=%d completion=%d total=%d "
                "latency_ms=%.2f cached=%s",
                model_str,
                p_tokens,
                c_tokens,
                t_tokens,
                latency,
                cached_bool,
            )

            # 4) 滑动窗口
            now = time.time()
            record_ts = float(timestamp) if timestamp is not None else now
            record = TokenUsageRecord(
                timestamp=record_ts,
                model=model_str,
                prompt_tokens=p_tokens,
                completion_tokens=c_tokens,
                total_tokens=t_tokens,
                latency_ms=latency,
                cached=cached_bool,
                prefix_cache_savings=cache_savings,
                tier_breakdown=normalized_tiers,
                agent_name=str(agent_name) if agent_name else "",
                stage=str(stage) if stage else "",
            )

            with self._lock:
                self._records.append(record)
                self._daily_records.append(record)
                self._cleanup_locked(now)

                # 5) gauge
                hourly_total = sum(r.total_tokens for r in self._records)
                try:
                    set_gauge("rm_llm_tokens_used_last_hour", float(hourly_total))
                except Exception:  # pragma: no cover
                    logger.debug("set_gauge failed in token_tracker", exc_info=True)

                # 6) 检查告警
                self._check_alerts_locked()
        except Exception:  # pragma: no cover - 永不阻断调用方
            logger.warning("TokenTracker.record failed", exc_info=True)

    def total_in_window(self) -> int:
        """当前小时窗口（默认 3600s）的总 token 数."""
        with self._lock:
            self._cleanup_locked(time.time())
            return int(sum(r.total_tokens for r in self._records))

    def total_in_daily_window(self) -> int:
        """当前日窗口（默认 86400s）的总 token 数."""
        with self._lock:
            self._cleanup_locked(time.time())
            return int(sum(r.total_tokens for r in self._daily_records))

    def window_summary(self, window_s: int) -> dict[str, Any]:
        """返回指定滑动窗口（秒）内的用量与估算成本摘要."""
        w_s = max(1, int(window_s))
        now = time.time()
        with self._lock:
            self._cleanup_locked(now)
            seen_ids = {id(r) for r in self._daily_records}
            all_records = list(self._daily_records) + [
                r for r in self._records if id(r) not in seen_ids
            ]
        cutoff = now - w_s
        win_records = [r for r in all_records if r.timestamp >= cutoff]
        prompt_tokens = sum(r.prompt_tokens for r in win_records)
        completion_tokens = sum(r.completion_tokens for r in win_records)
        total_tokens = sum(r.total_tokens for r in win_records)
        cost_estimate = self._estimate_cost(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        return {
            "window_s": w_s,
            "calls": len(win_records),
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_estimate": cost_estimate,
        }

    def summary(self) -> dict[str, Any]:
        """返回完整的统计摘要."""
        now = time.time()
        with self._lock:
            self._cleanup_locked(now)
            records = list(self._records)
            daily_records = list(self._daily_records)
            hourly_alert = self._hourly_alert_triggered
            daily_alert = self._daily_alert_triggered

        seen_ids = {id(r) for r in daily_records}
        all_records = list(daily_records) + [r for r in records if id(r) not in seen_ids]
        windows: dict[str, dict[str, Any]] = {}
        for label, w_s in (("5min", 300), ("1h", 3600), ("24h", 86400)):
            cutoff = now - w_s
            win_recs = [r for r in all_records if r.timestamp >= cutoff]
            win_prompt = sum(r.prompt_tokens for r in win_recs)
            win_completion = sum(r.completion_tokens for r in win_recs)
            win_total = sum(r.total_tokens for r in win_recs)
            windows[label] = {
                "window_s": w_s,
                "calls": len(win_recs),
                "total_tokens": win_total,
                "prompt_tokens": win_prompt,
                "completion_tokens": win_completion,
                "cost_estimate": self._estimate_cost(
                    prompt_tokens=win_prompt,
                    completion_tokens=win_completion,
                ),
            }

        total_tokens = sum(r.total_tokens for r in records)
        prompt_tokens = sum(r.prompt_tokens for r in records)
        completion_tokens = sum(r.completion_tokens for r in records)
        calls = len(records)
        cached_calls = sum(1 for r in records if r.cached)
        cache_hit_rate = (cached_calls / calls) if calls else 0.0
        prefix_cache_savings = sum(r.prefix_cache_savings for r in records)
        tier_breakdown = self._aggregate_tier_breakdown(records)
        cost_estimate = self._estimate_cost(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

        by_model: dict[str, dict[str, int]] = {}
        for r in records:
            entry = by_model.setdefault(
                r.model,
                {
                    "total_tokens": 0,
                    "calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_calls": 0,
                    "prefix_cache_savings": 0,
                },
            )
            entry["total_tokens"] += r.total_tokens
            entry["calls"] += 1
            entry["prompt_tokens"] += r.prompt_tokens
            entry["completion_tokens"] += r.completion_tokens
            entry["cached_calls"] += 1 if r.cached else 0
            entry["prefix_cache_savings"] += r.prefix_cache_savings

        daily_total = sum(r.total_tokens for r in daily_records)
        for model, entry in by_model.items():
            model_calls = int(entry["calls"])
            model_prompt = int(entry["prompt_tokens"])
            model_completion = int(entry["completion_tokens"])
            entry["cache_hit_rate"] = (
                float(entry["cached_calls"]) / model_calls if model_calls else 0.0
            )
            entry["cost_estimate"] = self._estimate_cost(
                prompt_tokens=model_prompt,
                completion_tokens=model_completion,
                model=model,
            )
            by_model[model] = entry

        # by_agent_stage 维度聚合（Checkpoint 20.1.1）
        by_agent_stage: dict[str, dict[str, int]] = {}
        for r in records:
            key = f"{r.agent_name}:{r.stage}" if r.agent_name or r.stage else "unknown:unknown"
            if key not in by_agent_stage:
                by_agent_stage[key] = {
                    "total_tokens": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "calls": 0,
                }
            by_agent_stage[key]["total_tokens"] += r.total_tokens
            by_agent_stage[key]["prompt_tokens"] += r.prompt_tokens
            by_agent_stage[key]["completion_tokens"] += r.completion_tokens
            by_agent_stage[key]["calls"] += 1

        return {
            "window_hours": max(1, self._window_s // 3600),
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "calls": calls,
            "cached_calls": cached_calls,
            "cache_hit_rate": cache_hit_rate,
            "prefix_cache_savings": prefix_cache_savings,
            "tier_breakdown": tier_breakdown,
            "cost_estimate": cost_estimate,
            "by_model": by_model,
            "by_agent_stage": by_agent_stage,
            "alert_threshold_hourly": self._hourly_threshold,
            "alert_threshold_daily": self._daily_threshold,
            "hourly_alert_triggered": bool(hourly_alert),
            "daily_alert_triggered": bool(daily_alert),
            "daily_total_tokens": daily_total,
            "windows": windows,
        }

    def reset(self) -> None:
        """重置所有内部状态（仅供测试用）."""
        with self._lock:
            self._records.clear()
            self._daily_records.clear()
            self._hourly_alert_triggered = False
            self._daily_alert_triggered = False
        try:
            set_gauge("rm_llm_tokens_used_last_hour", 0.0)
            set_gauge("rm_llm_hourly_alert_triggered", 0.0)
        except Exception:  # pragma: no cover
            pass

    # ------------------------------------------------------------------ #
    # 内部辅助
    # ------------------------------------------------------------------ #
    def _cleanup_locked(self, now: float) -> None:
        """在持有锁的情况下清理过期记录."""
        hourly_cutoff = now - self._window_s
        while self._records and self._records[0].timestamp < hourly_cutoff:
            self._records.popleft()

        daily_cutoff = now - self._daily_window_s
        while self._daily_records and self._daily_records[0].timestamp < daily_cutoff:
            self._daily_records.popleft()

    def _cleanup(self) -> None:
        """清理过期记录（公共入口，自带锁）."""
        with self._lock:
            self._cleanup_locked(time.time())

    def _check_alerts_locked(self) -> None:
        """在持有锁的情况下检查阈值并触发告警."""
        hourly_total = sum(r.total_tokens for r in self._records)
        daily_total = sum(r.total_tokens for r in self._daily_records)

        # 小时阈值
        if self._hourly_threshold > 0 and hourly_total > self._hourly_threshold:
            if not self._hourly_alert_triggered:
                logger.warning(
                    "llm_token_alert window=hourly total=%d threshold=%d",
                    hourly_total,
                    self._hourly_threshold,
                )
            self._hourly_alert_triggered = True
            try:
                inc_counter(
                    "rm_llm_token_alert_fired_total",
                    labels={"window": "hourly"},
                    value=1,
                )
            except Exception:  # pragma: no cover
                logger.debug("inc_counter alert failed", exc_info=True)
        else:
            self._hourly_alert_triggered = False

        # 日阈值
        if self._daily_threshold > 0 and daily_total > self._daily_threshold:
            if not self._daily_alert_triggered:
                logger.warning(
                    "llm_token_alert window=daily total=%d threshold=%d",
                    daily_total,
                    self._daily_threshold,
                )
            self._daily_alert_triggered = True
            try:
                inc_counter(
                    "rm_llm_token_alert_fired_total",
                    labels={"window": "daily"},
                    value=1,
                )
            except Exception:  # pragma: no cover
                logger.debug("inc_counter alert failed", exc_info=True)
        else:
            self._daily_alert_triggered = False

        # gauge
        try:
            set_gauge(
                "rm_llm_hourly_alert_triggered",
                1.0 if self._hourly_alert_triggered else 0.0,
            )
        except Exception:  # pragma: no cover
            logger.debug("set_gauge alert failed", exc_info=True)

    @staticmethod
    def _normalize_tier_breakdown(tier_breakdown: dict[str, int] | None) -> dict[str, int]:
        """统一 tier 字段, 未提供时保留为空字典."""
        if not isinstance(tier_breakdown, dict):
            return {}
        normalized: dict[str, int] = {}
        for tier_name, value in tier_breakdown.items():
            normalized[str(tier_name)] = _safe_int(value)
        return normalized

    @staticmethod
    def _aggregate_tier_breakdown(records: list[TokenUsageRecord]) -> dict[str, int]:
        """聚合 tier token 明细, 未标注部分单独归类."""
        breakdown = {
            "stable": 0,
            "context": 0,
            "volatile": 0,
            "unattributed_prompt_tokens": 0,
        }
        for record in records:
            if record.tier_breakdown:
                for tier_name, value in record.tier_breakdown.items():
                    breakdown[tier_name] = breakdown.get(tier_name, 0) + _safe_int(value)
                continue
            breakdown["unattributed_prompt_tokens"] += max(record.prompt_tokens, 0)
        return breakdown

    @staticmethod
    def _estimate_cost(*, prompt_tokens: int, completion_tokens: int, model: str = "default") -> float:
        """根据内置定价表 + 环境变量覆盖估算成本.

        优先使用环境变量覆盖（LLM_COST_PROMPT_PER_1K / LLM_COST_COMPLETION_PER_1K），
        未配置环境变量时使用 cost_model 内置定价表。
        """
        pricing = get_pricing(model)
        prompt_price_per_1k = safe_env_float("LLM_COST_PROMPT_PER_1K", pricing["prompt"])
        completion_price_per_1k = safe_env_float("LLM_COST_COMPLETION_PER_1K", pricing["completion"])
        prompt_cost = (_safe_int(prompt_tokens) / 1000.0) * prompt_price_per_1k
        completion_cost = (_safe_int(completion_tokens) / 1000.0) * completion_price_per_1k
        return round(prompt_cost + completion_cost, 6)


# ---------------------------------------------------------------------- #
# 全局单例 + 便捷函数
# ---------------------------------------------------------------------- #
_TRACKER: Optional[TokenTracker] = None
_TRACKER_LOCK = threading.Lock()


def get_token_tracker() -> TokenTracker:
    """获取全局 TokenTracker 单例."""
    global _TRACKER
    if _TRACKER is None:
        with _TRACKER_LOCK:
            if _TRACKER is None:
                _TRACKER = TokenTracker()
    return _TRACKER


def reset_token_tracker() -> None:
    """重置全局单例（测试用）."""
    global _TRACKER
    with _TRACKER_LOCK:
        _TRACKER = None


def record_token_usage(
    *,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    latency_ms: float = 0.0,
    cached: bool = False,
    prefix_cache_savings: int = 0,
    tier_breakdown: dict[str, int] | None = None,
    agent_name: str = "",
    stage: str = "",
) -> None:
    """便捷函数 - 记录一次 LLM token 用量."""
    from riskagent_backend.llm.call_audit import capture
    capture(model,agent_name,stage,prompt_tokens,completion_tokens,total_tokens,latency_ms,cached)
    get_token_tracker().record(
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        cached=cached,
        prefix_cache_savings=prefix_cache_savings,
        tier_breakdown=tier_breakdown,
        agent_name=agent_name,
        stage=stage,
    )


__all__ = [
    "TokenUsageRecord",
    "TokenUsageMetrics",
    "TokenTracker",
    "get_token_tracker",
    "reset_token_tracker",
    "record_token_usage",
]
