"""
统一内存存储系统.

融合短期工作记忆(Redis)、长期运行上下文(Redis Hash)和长期语义经验(内置索引).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from riskagent_backend.config import (
    get_memory_max_len,
    get_memory_ttl_s,
    get_redis_url,
    get_settings,
    is_semantic_memory_enabled,
)
from riskagent_backend.contracts.memory_entry import normalize_memory_entry
from riskagent_backend.memory.memory_helpers import (
    _DEFAULT_PRIVATE_AGENT_IDS,
    annotate_memory_hits_for_planning,
    build_planning_query,
    canonical_agent_id,
    dedupe_memory_hits,
    estimate_memory_cross_talk,
    estimate_role_drift,
    extract_few_shot_examples,
    summarize_hits,
    summarize_private_memory,
    summarize_shared_board,
    to_shared_board_row,
)
from riskagent_backend.memory.memory_operations import MemoryWriteOperationsMixin
from riskagent_backend.memory.persistence_backend import PersistenceBackend
from riskagent_backend.memory.redis_backend import RedisBackend
from riskagent_backend.memory.semantic_indexer import SemanticIndexer
from riskagent_backend.utils.background_tasks import spawn_background_task
from riskagent_backend.memory.ttl_policy import TTLTier, TTLPolicyEngine


@dataclass
class MemoryConfig:
    """内存存储配置."""
    redis_url: str
    default_ttl: int = 86400  # 24小时
    max_list_len: int = 2000
    enable_semantic_memory: bool = True


class MemoryStore(MemoryWriteOperationsMixin):
    """统一内存存储.

    提供分层记忆管理:
    1. 短期记忆: Agent 独立 + 共享,支持 TTL
    2. 长期上下文: 完整运行状态,持久化
    3. 长期语义: 内置语义检索
    4. MySQL 持久化: 关键数据落盘,支持恢复
    """

    def __init__(self, config: MemoryConfig | None = None) -> None:
        """初始化内存存储."""
        if config is None:
            config = self._default_config()

        self._config = config
        self._backend = RedisBackend(config.redis_url)
        self._semantic = SemanticIndexer()
        self._persistence: PersistenceBackend | None = None
        self._ttl_engine = TTLPolicyEngine()

        # 向后兼容: 暴露内部 Redis 连接和语义索引
        self._redis = None
        self._semantic_index = self._semantic.index
        self._initialized = False
        self._use_local_fallback = False
        self._fallback_lists: dict[str, list[str]] = {}
        self._fallback_contexts: dict[str, dict[str, Any]] = {}
        self._fallback_event_index: dict[str, list[str]] = {}
        self._fallback_summaries: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _is_redis_conn_error(exc: Exception) -> bool:
        try:
            import redis.exceptions as redis_exc
            if isinstance(exc, redis_exc.RedisError):
                return True
        except Exception:
            pass
        return isinstance(exc, (OSError, ConnectionError, TimeoutError))

    def _activate_local_fallback(self, reason: Exception | str) -> None:
        if not self._use_local_fallback:
            logging.getLogger(__name__).warning(
                "[MemoryStore] Redis unavailable (%s); activating process-local in-memory fallback",
                reason,
            )
            self._use_local_fallback = True

    @property
    def persistence(self) -> PersistenceBackend:
        """获取持久化后端实例 (惰性初始化)."""
        if self._persistence is None:
            self._persistence = PersistenceBackend()
        return self._persistence

    def _set_persistence(self, backend: PersistenceBackend | None) -> None:
        """注入持久化后端 (测试用)."""
        self._persistence = backend

    def _default_config(self) -> MemoryConfig:
        """从统一配置加载默认配置."""
        return MemoryConfig(
            redis_url=get_redis_url(),
            default_ttl=get_memory_ttl_s(),
            max_list_len=get_memory_max_len(),
            enable_semantic_memory=is_semantic_memory_enabled(),
        )

    async def _ensure_connected(self):
        """确保 Redis 连接(向后兼容). 若 Redis 不可用则返回 None 并启用进程内内存降级."""
        if self._use_local_fallback and self._redis is None:
            return None
        # 支持测试直接设置 store._redis = mock_redis
        if self._redis is not None and self._backend._redis is None:
            self._backend._redis = self._redis
            return self._redis
        try:
            r = await self._backend.ensure_connected()
            self._redis = r
            return r
        except Exception as exc:
            if self._is_redis_conn_error(exc):
                self._activate_local_fallback(exc)
                return None
            raise

    # ==================== 短期工作记忆 ====================

    async def append(
        self,
        entry: dict[str, Any],
        *,
        agent_id: str | None = None,
        scope: str = "shared",
        ttl: int | None = None,
    ) -> dict[str, Any]:
        """
        添加记忆条目.

        Args:
            entry: 记忆内容
            agent_id: Agent 标识(scope=private 时必填)
            scope: "private" 或 "shared"
            ttl: 过期时间(秒),默认使用配置值

        Returns:
            归一化后的条目
        """
        await self._ensure_connected()

        # 归一化条目
        nd = normalize_memory_entry(entry)
        nd["scope"] = scope
        if agent_id:
            nd["agent_id"] = agent_id

        # 确定存储 key
        if scope == "private":
            if not agent_id:
                raise ValueError("private scope requires agent_id")
            key = f"agent:{agent_id}:memory"
        else:
            key = "shared:memory"

        # 使用 TTL 策略引擎分级设置 TTL
        ttl_tier = self._ttl_engine.classify(nd)
        nd["ttl_tier"] = ttl_tier.value
        ttl_seconds = self._ttl_engine.get_ttl_seconds(nd)
        effective_ttl = ttl if ttl is not None else (ttl_seconds if ttl_seconds is not None else self._config.default_ttl)

        # 存储到 Redis List (或本地内存降级)
        entry_json = json.dumps(nd, ensure_ascii=False)
        conn = await self._ensure_connected()
        if conn is None or self._use_local_fallback:
            arr = self._fallback_lists.setdefault(key, [])
            arr.insert(0, entry_json)
            if len(arr) > self._config.max_list_len:
                del arr[self._config.max_list_len :]
        else:
            try:
                await self._backend.append_to_list(
                    key, entry_json, max_len=self._config.max_list_len, ttl=effective_ttl,
                )
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
                arr = self._fallback_lists.setdefault(key, [])
                arr.insert(0, entry_json)
                if len(arr) > self._config.max_list_len:
                    del arr[self._config.max_list_len :]

        # 异步索引到长期语义记忆
        if scope == "shared":
            await self._semantic.index_entry(nd)

        # 异步落盘到 MySQL (fire-and-forget, 不阻塞主流程)
        # 只有 long_term 和 permanent 级别的记忆需要落盘
        # 通过 spawn_background_task 保持强引用, 防止 Task 被 GC 导致落盘静默丢失
        if self._ttl_engine.should_persist(nd) and not self._use_local_fallback:
            spawn_background_task(
                self.persistence.persist_memory_entry(nd),
                name=f"persist_memory:{nd.get('memory_id') or 'unknown'}",
            )

        return nd

    async def list_recent(
        self,
        *,
        agent_id: str,
        scope: str,
        session_id: str | None = None,
        run_id: str | None = None,
        kinds: list[str] | None = None,
        memory_types: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        查询近期记忆.

        Args:
            agent_id: Agent 标识
            scope: "private" 或 "shared"
            session_id: 可选的会话过滤
            run_id: 可选的运行过滤
            kinds: 可选的类型过滤
            limit: 返回条数上限

        Returns:
            记忆条目列表(按时间倒序)
        """
        conn = await self._ensure_connected()

        # 确定查询 key
        if scope == "private":
            key = f"agent:{agent_id}:memory"
        else:
            key = "shared:memory"

        # 获取列表
        if conn is None or self._use_local_fallback:
            entries_json = list(self._fallback_lists.get(key, []))[: limit * 2]
        else:
            try:
                entries_json = await self._backend.list_from_key(key, limit=limit * 2)
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
                entries_json = list(self._fallback_lists.get(key, []))[: limit * 2]

        # 解析并过滤
        results: list[dict[str, Any]] = []
        for entry_json in entries_json:
            try:
                parsed = json.loads(entry_json)
            except json.JSONDecodeError:
                continue

            if scope == "private" and parsed.get("agent_id") != agent_id:
                continue
            if session_id is not None and parsed.get("session_id") != session_id:
                continue
            if run_id is not None and parsed.get("run_id") != run_id:
                continue
            if kinds is not None and parsed.get("kind") not in kinds:
                continue
            if memory_types is not None and parsed.get("memory_type") not in memory_types:
                continue

            results.append(parsed)
            if len(results) >= limit:
                break

        return results

    async def retrieve_for_planning(
        self,
        *,
        task: dict[str, Any],
        intent: dict[str, Any] | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        """在规划前统一检索近期记忆和语义记忆."""
        payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
        content = payload.get("content") if isinstance(payload.get("content"), str) else ""
        if not content and isinstance(task.get("content"), str):
            content = task.get("content") or ""
        session_id = task.get("session_id") if isinstance(task.get("session_id"), str) else None
        run_id = task.get("run_id") if isinstance(task.get("run_id"), str) else None
        private_memory_enabled = task.get("private_memory_enabled", True) is not False
        intent_type = None
        if isinstance(intent, dict):
            intent_type = intent.get("primary_intent_type")

        shared_board = await self.get_shared_memory_board(
            session_id=session_id, run_id=run_id, limit=max(limit * 2, 6),
        )
        private_memory_state: dict[str, list[dict[str, Any]]] = {}
        if private_memory_enabled:
            private_memory_state = await self.get_private_memory_state(
                session_id=session_id, run_id=run_id,
                agent_ids=_DEFAULT_PRIVATE_AGENT_IDS, limit=3,
            )

        semantic_reserve = 1 if limit <= 2 else 2
        recent_limit = max(1, limit - semantic_reserve)
        recent_hits = await self.list_recent(
            agent_id="orchestrator", scope="shared", session_id=session_id,
            kinds=["plan", "final", "analysis", "intent_disambiguation", "approval"],
            memory_types=["episodic", "procedural"], limit=recent_limit,
        )
        semantic_hits = await self.search_semantic(
            build_planning_query(content=content, intent_type=intent_type),
            agent_id="orchestrator",
            limit=max(1, limit - min(len(recent_hits), recent_limit)),
        )
        candidate_hits = dedupe_memory_hits(
            recent_hits + semantic_hits,
            limit=max(limit * 2, 6),
        )
        annotated_hits = annotate_memory_hits_for_planning(
            hits=candidate_hits,
            content=content,
            intent_type=intent_type,
            session_id=session_id,
        )
        hits = [hit for hit in annotated_hits if hit.get("used_for_planning")][:limit]
        # 移除 best_effort_fallback：relevance gate 是硬门禁，不通过则不注入

        summary = summarize_hits(hits)
        summary["candidate_hit_count"] = len(candidate_hits)
        summary["used_hit_count"] = len(hits)
        summary["gated_out_hit_count"] = max(0, len(candidate_hits) - len(hits))
        summary["relevance_gate"] = {
            "enabled": True,
            "candidate_hit_count": len(candidate_hits),
            "used_hit_count": len(hits),
            "gated_out_hit_count": max(0, len(candidate_hits) - len(hits)),
            "top_candidates": [
                {
                    "entry_id": hit.get("entry_id"),
                    "kind": hit.get("kind"),
                    "relevance_score": hit.get("relevance_score"),
                    "relevance_bucket": hit.get("relevance_bucket"),
                    "used_for_planning": hit.get("used_for_planning"),
                }
                for hit in annotated_hits[:5]
            ],
        }
        summary["shared_board"] = summarize_shared_board(shared_board)
        summary["private_memory"] = summarize_private_memory(private_memory_state)
        summary["few_shot_examples"] = extract_few_shot_examples(hits)
        summary["few_shot_example_count"] = len(summary["few_shot_examples"])
        summary["role_drift_rate"] = estimate_role_drift(
            shared_board=shared_board, private_memory_state=private_memory_state,
        )
        summary["memory_cross_talk_rate"] = estimate_memory_cross_talk(
            private_memory_state=private_memory_state,
        )
        return {
            "hits": hits,
            "candidate_hits": annotated_hits,
            "summary": summary,
            "shared_board": shared_board,
            "private_memory_state": private_memory_state,
        }

    async def build_resume_payload(
        self,
        *,
        run_id: str,
        resume_from_step_id: str | None = None,
    ) -> dict[str, Any] | None:
        """根据 run_id 构造 resume payload."""
        context = await self.get_run_context(run_id)
        if not isinstance(context, dict):
            return None
        data = context.get("data") if isinstance(context.get("data"), dict) else {}
        task_graph = data.get("task_graph")
        execution_state = data.get("task_graph_execution")
        if not isinstance(task_graph, dict) or not isinstance(execution_state, dict):
            return None
        memory_state = await self.list_recent(
            agent_id="orchestrator", scope="shared", run_id=run_id, limit=50,
        )
        shared_memory_board = await self.get_shared_memory_board(run_id=run_id, limit=30)
        private_memory_state = await self.get_private_memory_state(
            run_id=run_id, agent_ids=_DEFAULT_PRIVATE_AGENT_IDS, limit=10,
        )
        return {
            "run_id": run_id,
            "task_graph": task_graph,
            "execution_state": execution_state,
            "resume_from_step_id": (
                resume_from_step_id
                or execution_state.get("blocked_step_id")
                or execution_state.get("failed_step_id")
            ),
            "memory_state": memory_state,
            "shared_memory_board": shared_memory_board,
            "private_memory_state": private_memory_state,
            "run_summary": await self.get_run_summary(run_id),
            "approval_decision": {},
        }

    # ==================== 长期运行上下文 ====================

    async def save_run_context(self, run_id: str, event_id: str, data: dict[str, Any]) -> None:
        """保存运行上下文(原 ContextStore 功能)."""
        conn = await self._ensure_connected()
        if conn is not None and not self._use_local_fallback:
            try:
                await self._backend.save_run_context(run_id, event_id, data)
                return
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
        self._fallback_contexts[run_id] = {
            "run_id": run_id,
            "event_id": event_id,
            "created_at_ms": int(time.time() * 1000),
            "data": dict(data),
        }
        ids = self._fallback_event_index.setdefault(event_id, [])
        if run_id not in ids:
            ids.append(run_id)

    async def get_run_context(self, run_id: str) -> dict[str, Any] | None:
        """获取运行上下文."""
        conn = await self._ensure_connected()
        if conn is not None and not self._use_local_fallback:
            try:
                return await self._backend.get_run_context(run_id)
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
        ctx = self._fallback_contexts.get(run_id)
        return dict(ctx) if isinstance(ctx, dict) else None

    async def get_context_by_event(self, event_id: str, latest: bool = True) -> dict[str, Any] | None:
        """通过事件 ID 查找运行上下文."""
        conn = await self._ensure_connected()
        if conn is not None and not self._use_local_fallback:
            try:
                return await self._backend.get_context_by_event(event_id, latest)
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
        run_ids = sorted(self._fallback_event_index.get(event_id, []), reverse=latest)
        for rid in run_ids:
            ctx = self._fallback_contexts.get(rid)
            if isinstance(ctx, dict):
                return dict(ctx)
        return None

    async def update_run_context(self, run_id: str, patch: dict[str, Any]) -> None:
        """增量更新运行上下文."""
        conn = await self._ensure_connected()
        if conn is not None and not self._use_local_fallback:
            try:
                await self._backend.update_run_context(run_id, patch)
                return
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
        existing = self._fallback_contexts.get(run_id)
        if not existing:
            raise ValueError(f"Run context not found: {run_id}")
        existing_data = dict(existing.get("data") or {})
        existing_data.update(patch)
        existing["data"] = existing_data

    # ==================== 运行总结 ====================

    async def upsert_run_summary(self, *, run_id: str, summary: dict[str, Any]) -> None:
        """保存运行总结."""
        conn = await self._ensure_connected()
        if conn is not None and not self._use_local_fallback:
            try:
                await self._backend.upsert_run_summary(run_id=run_id, summary=summary)
                return
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
        self._fallback_summaries[run_id] = dict(summary)

    async def get_run_summary(self, run_id: str) -> dict[str, Any] | None:
        """获取运行总结."""
        conn = await self._ensure_connected()
        if conn is not None and not self._use_local_fallback:
            try:
                return await self._backend.get_run_summary(run_id)
            except Exception as exc:
                if not self._is_redis_conn_error(exc):
                    raise
                self._activate_local_fallback(exc)
        summary = self._fallback_summaries.get(run_id)
        return dict(summary) if isinstance(summary, dict) else None

    # ==================== 长期语义经验 ====================

    async def search_semantic(
        self,
        query: str,
        *,
        agent_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """语义搜索长期记忆."""
        return await self._semantic.search(
            query, enabled=self._config.enable_semantic_memory, agent_id=agent_id, limit=limit,
        )

    async def get_private_memory_state(
        self,
        *,
        agent_ids: tuple[str, ...] | list[str] = _DEFAULT_PRIVATE_AGENT_IDS,
        session_id: str | None = None,
        run_id: str | None = None,
        limit: int = 5,
    ) -> dict[str, list[dict[str, Any]]]:
        """获取各角色的私有任务记忆快照."""
        snapshots: dict[str, list[dict[str, Any]]] = {}
        for aid in agent_ids:
            cid = canonical_agent_id(aid)
            if not cid:
                continue
            snapshots[cid] = await self.list_recent(
                agent_id=cid, scope="private", session_id=session_id, run_id=run_id, limit=limit,
            )
        return snapshots

    async def get_shared_memory_board(
        self,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """获取显式 shared memory board 视图."""
        entries = await self.list_recent(
            agent_id="orchestrator", scope="shared",
            session_id=session_id, run_id=run_id, limit=max(limit * 2, 20),
        )
        board: list[dict[str, Any]] = []
        for entry in entries:
            row = to_shared_board_row(entry)
            if row is None:
                continue
            board.append(row)
            if len(board) >= limit:
                break
        return board

    # ==================== 持久化 ====================

    async def flush_to_persistence(self) -> int:
        """批量落盘当前 Redis 中的关键数据到 MySQL.

        遍历 shared:memory 和各 agent 私有记忆,
        将需要持久化的条目落盘（由 TTL 策略引擎决定）.

        Returns:
            成功落盘的条目数
        """
        await self._ensure_connected()

        entries_to_persist: list[dict[str, Any]] = []

        # 加载 shared memory
        shared_entries = await self.list_recent(
            agent_id="orchestrator", scope="shared", limit=self._config.max_list_len,
        )
        for entry in shared_entries:
            if self._ttl_engine.should_persist(entry):
                entries_to_persist.append(entry)

        # 加载各 agent 的私有记忆
        for aid in _DEFAULT_PRIVATE_AGENT_IDS:
            cid = canonical_agent_id(aid)
            if not cid:
                continue
            private_entries = await self.list_recent(
                agent_id=cid, scope="private", limit=self._config.max_list_len,
            )
            for entry in private_entries:
                if self._ttl_engine.should_persist(entry):
                    entries_to_persist.append(entry)

        if not entries_to_persist:
            return 0

        return await self.persistence.batch_persist_memory(entries_to_persist)

    async def cleanup_expired(self, *, now_ms: int | None = None) -> int:
        """清理已过期的记忆条目.

        扫描 Redis 中的记忆条目, 删除已过期但仍在 Redis 中的条目.
        永久级别 (long_term, permanent) 不会被清理.
        过期清理不影响运行中任务: 只删除已过期条目.

        Args:
            now_ms: 当前时间戳（毫秒）, 默认使用 time.time()

        Returns:
            清理的条目数量
        """
        await self._ensure_connected()
        r = await self._backend.ensure_connected()
        current_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        cleaned = 0

        # 收集所有需要扫描的 Redis List keys
        scan_keys: list[str] = ["shared:memory"]
        for aid in _DEFAULT_PRIVATE_AGENT_IDS:
            cid = canonical_agent_id(aid)
            if cid:
                scan_keys.append(f"agent:{cid}:memory")

        for key in scan_keys:
            entries_json = await self._backend.list_from_key(key, limit=self._config.max_list_len)
            expired_jsons: list[str] = []
            for entry_json in entries_json:
                try:
                    parsed = json.loads(entry_json)
                except json.JSONDecodeError:
                    continue
                if self._ttl_engine.is_expired(parsed, now_ms=current_ms):
                    expired_jsons.append(entry_json)

            # 从 Redis list 中删除过期条目
            for entry_json in expired_jsons:
                await r.lrem(key, 1, entry_json)
                cleaned += 1

        return cleaned

    async def restore_from_persistence(self, *, run_id: str) -> int:
        """从 MySQL 恢复数据到 Redis.

        模拟 Redis 重启后的恢复操作.

        Args:
            run_id: 要恢复的运行 ID

        Returns:
            恢复的条目数
        """
        await self._ensure_connected()

        entries = await self.persistence.load_memory_entries(run_id=run_id, limit=500)
        if not entries:
            return 0

        for entry in entries:
            entry_json = json.dumps(entry, ensure_ascii=False)
            agent_id = str(entry.get("agent_id") or "shared")
            scope = str(entry.get("scope") or "shared")
            if scope == "private":
                key = f"agent:{agent_id}:memory"
            else:
                key = "shared:memory"
            await self._backend.append_to_list(
                key, entry_json, max_len=self._config.max_list_len, ttl=self._config.default_ttl,
            )
            # 重建语义索引
            if scope == "shared":
                await self._semantic.index_entry(entry)

        return len(entries)

    # ==================== 生命周期 ====================

    async def close(self) -> None:
        """关闭连接."""
        await self._backend.close()
        if self._persistence is not None:
            await self._persistence.close()
        self._redis = None

    async def health_check(self) -> bool:
        """健康检查."""
        redis_ok = await self._backend.health_check()
        if self._persistence is not None:
            mysql_ok = await self._persistence.health_check()
            return redis_ok and mysql_ok
        return redis_ok


# ==================== 全局实例管理 ====================

_MEMORY_STORE: MemoryStore | None = None
_MEMORY_CONFIG_SIG: tuple = ()


def get_memory_store() -> MemoryStore:
    """
    获取全局 MemoryStore 实例.

    根据环境变量变化自动重建.
    """
    global _MEMORY_STORE, _MEMORY_CONFIG_SIG

    try:
        loop_sig = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_sig = 0

    sig_settings = get_settings()
    sig = (
        sig_settings.redis_url_override,
        sig_settings.memory_ttl_s,
        sig_settings.semantic_memory_enabled or "",
        sig_settings.page_index_enabled or "",
        loop_sig,
    )

    if _MEMORY_STORE is None or _MEMORY_CONFIG_SIG != sig:
        _MEMORY_STORE = MemoryStore()
        _MEMORY_CONFIG_SIG = sig

    return _MEMORY_STORE


def new_run_id(*, event_id: str) -> str:
    """生成新的运行 ID."""
    now_ms = int(time.time() * 1000)
    safe_event_id = event_id.replace("/", "_").replace(":", "_")
    uid = uuid.uuid4().hex[:8]
    return f"run_{safe_event_id}_{now_ms}_{uid}"
