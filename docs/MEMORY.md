# 记忆与 Skill 系统

`RiskAgent-BackEnd` 的记忆与经验系统由 **短期/恢复记忆（`MemoryStore`）** 与 **可复用技能库（`SkillStore`）** 两部分组成，分别解决单次任务跨步骤上下文同步、断点恢复以及跨任务经验沉淀问题。

---

## 1. 统一记忆：`MemoryStore`

统一入口为 [memory_store.py](../src/riskagent_backend/memory/memory_store.py) 中的 `MemoryStore`，底层组合了 `RedisBackend`、`SemanticIndexer`、`TTLPolicyEngine` 和按需初始化的 `PersistenceBackend`（MySQL）。

```text
Workflow / Agents
       │
       ▼
  MemoryStore (统一门面 + 进程内降级字典)
       ├── RedisBackend         -> shared:memory / agent:{id}:memory / run_context / run_summary
       ├── SemanticIndexer      -> 规划阶段经验召回
       ├── TTLPolicyEngine      -> 分级过期策略 (TTLTier)
       └── PersistenceBackend   -> MySQL 持久化归档与恢复读取
```

### 1.1 四类核心数据形态

| 数据类型 | Redis 结构 / Key | 用途与生命周期 |
|---|---|---|
| 共享工作记忆 | `List`: `shared:memory` | 保存 `plan`、`working_memory`、`final`、`approval` 等跨角色可见事件，格式统一为 `memory_entry.v1` |
| 角色私有记忆 | `List`: `agent:{agent_id}:memory` | 保存各角色任务快照，用于角色隔离（监控 `memory_cross_talk_rate`），默认不互相串读 |
| 运行上下文 | `Hash`: `run_context`（`run_id`） | 保存 `task_graph`、`execution_state`、`event_id`，供 `build_resume_payload()` 断点恢复 |
| 运行摘要 | `Hash`: `run_summary`（`run_id`） | 保存 `critic` 生成的精简 `run_summary`，在恢复或后续规划时注入上下文 |

### 1.2 无 Redis 时的进程内降级

早期在无 Redis 本地测试或评测时，`memory_*` 用例曾因连接异常直接报错中断。现 `MemoryStore._ensure_connected()` 捕获 `RedisError` / 网络超时后，自动切换 `_use_local_fallback = True`，将读写透明路由至进程内字典（`_fallback_lists`、`_fallback_contexts`、`_fallback_summaries`），保证核心流程和单测不崩溃。

### 1.3 上下文压缩与 MySQL 持久化

- **上下文压缩**：[context_compressor.py](../src/riskagent_backend/memory/context_compressor.py) 在对话/工作记忆接近长度阈值时压缩中间历史，保留关键观测和回执引用。
- **MySQL 持久化**：[persistence_backend.py](../src/riskagent_backend/memory/persistence_backend.py) 结合 `TTLPolicyEngine` 将高价值经验与 Skill 异步落盘至 MySQL，避免 Redis 重启后丢失长期知识。

### 1.4 断点恢复链路

调用方传入 `run_id`（及可选 `approval_decision`、`resume_from_step_id`）后：
1. `MemoryStore.build_resume_payload()` 拉取 `run_context`、`run_summary`、近期 `shared:memory` 与私有记忆快照；
2. [workflow_resume.py](../src/riskagent_backend/orchestration/workflow_resume.py) 若检测到 `approval_decision`，先回写审批结果；
3. `TaskGraphExecutor` 保留已成功的 `completed_steps` 与历史 `receipts`，仅从目标节点及下游恢复执行。

---

## 2. 技能沉淀与反投毒：`SkillStore`

`SkillStore`（[skill_store.py](../src/riskagent_backend/skills/skill_store.py)）负责把成功任务的处置步骤沉淀为结构化 `skill.v1` 供后续规划复用。

### 2.1 多智能体与单智能体统一接入

- **生产主链**：`ProactiveBackEndWorkflow` 初始化时注入 `SkillEmbeddingClient` 与持久化 `ChromaVectorStore`（k3s 中挂载 `/app/data/chroma` 本地 PVC，默认集合 `riskagent-skills`），并通过 `set_skill_store()` 注册给 `skill_view` 工具。
- **单智能体评测统一**：2026-12-16 起，`eval/cli.py` 内的 `single_agent` 基线也补齐了 `SkillStore` 初始化，并统一为 `Memory` 评测用例注入 `procedural` / `memory_state` 记录，确保消融对比条件一致。

### 2.2 混合语义检索与降级

1. **向量检索**：通过百炼 DashScope `text-embedding-v4`（1024 维）将 Skill 的 `summary` 字段向量化存入 Chroma；若远程 Embedding 服务不可用，`SkillEmbeddingClient`（[skill_embedding.py](../src/riskagent_backend/skills/skill_embedding.py)）自动降级为 `blake2b` 本地确定性稠密向量，不中断检索。
2. **混合打分**：结合向量相似度与 BM25 词频匹配（权重 `SKILL_HYBRID_VECTOR_WEIGHT=0.7`），配合带 LRU 缓存的查询改写，提高相似风控场景命中率。

### 2.3 `SkillSafetyGate` 反投毒门禁

为防止异常输出或外部注入内容污染长期 Skill 库，所有写入 `SkillStore` 的技能均强制经过 [skill_safety.py](../src/riskagent_backend/skills/skill_safety.py) 的 `assert_skill_safe()` 校验，拦截五类风险：
1. **提示词注入**：如 `ignore previous instructions`、`<untrusted_data>` 或 `<system>` 越界标签；
2. **权限/审批绕过**：如 `hitl_auto_approve: true`、`bypass rbac/approval`；
3. **凭据外泄**：如密钥正则（`sk-` / `AKIA` / `ghp_`）或携带 `$LLM_API_KEY` 的 `curl/wget`；
4. **破坏性指令**：如 `DROP TABLE`、`TRUNCATE TABLE`、`rm -rf`、管道执行远程脚本；
5. **失败回执来源拦截**：若 `provenance_ok=False` 或来源 `source_receipts` 中存在 `ok=False` / `status in {"failed", "blocked", "error"}`，直接拒绝沉淀。

2026-12-14 实测显示，`SkillSafetyGate` 对 5 类投毒样本拦截率达 **100%（5/5）**，对 2 个正常 Skill 误杀率为 **0%（0/2）**。
