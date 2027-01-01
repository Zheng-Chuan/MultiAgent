# 启动、配置与服务接口

[MultiAgent 首页](../README.md) · [文档索引](README.md)

命令从仓库根目录执行。涉及模型调用或重建索引的命令单独按需执行。

## 快速开始

### 1. 本地环境与配置

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# 在 .env 中填入百炼 LLM_API_KEY（默认模型 deepseek-v4.1-flash-1214）
```

关键环境变量说明（完整列表见 [.env.example](../.env.example)）：

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 百炼 DashScope OpenAI 兼容网关 |
| `LLM_MODEL` / `LLM_FAST_MODEL` | `deepseek-v4.1-flash-1214` | 主模型与轻量阶段快模型 |
| `LLM_EMBEDDING_MODEL` | `text-embedding-v4` | Skill 向量化模型（1024 维） |
| `RISKAGENT_CONTROL_PLANE_REACT` | `false` | 控制面默认单轮 `ask_json`，设为 `true` 可切回 ReAct |
| `PROMPT_LAYERING_ENABLED` | `false` | 负向实验证实增加成本并降质，默认关闭 |
| `HITL_AUTO_APPROVE` | `false` | 副作用动作人工审批开关，生产必须为 `false` |
| `DISABLE_PROACTIVE_MONITORS` | `false` | 关闭后台主动巡检守护线程 |
| `ENABLE_CRON_SCHEDULER` | `false` | 是否随服务启动 `CronManager` 调度器 |
| `OTEL_GENAI_ENABLED` | `false` | 是否开启 OTel GenAI Span 导出 |
| `RISKAGENT_API_TOKEN` | `""` | `/api/*` 与 `/metrics` 的 Bearer Token（`fail-closed`） |

> 说明：如使用 `docker compose` 启动，请先在 `.env` 中显式设置 `LLM_BASE_URL` 与 `LLM_MODEL` 覆盖 `docker-compose.yml` 里的历史回退默认值。

### 2. 运行测试与启动服务

```bash
# 运行全部单元测试（CI 同款命令）
PYTHONPATH=src .venv/bin/python -m pytest tests/unit/ -q

# 启动本地 Docker 依赖与后端
make up

# 回放本地已有轨迹，先设置 RUN_ID
PYTHONPATH=src .venv/bin/python -m riskagent_backend.cli.replay "$RUN_ID"
```

### 3. 测试与 HTTP 接口概览

- **测试目录分层**：`tests/unit/`（纯逻辑与契约，CI 必跑）、`tests/integration/`（真实 DB/Redis 接线）、`tests/workflows/`（监控 / 统一记忆 / 审批恢复三条主链回归）、`tests/acceptance/`（发布前验收）、`tests/scenarios/`（端到端场景）。
- **核心 HTTP 端点（端口 `8000`）**：
  - 探针与调度：`GET /health`、`GET /ready`、`GET /cron/status`
  - 业务 BFF：`POST /api/tasks`、`GET /api/tasks/{task_id}`、`GET /api/tasks/{task_id}/graph`、`GET /api/tasks/{task_id}/memory`、`GET /api/agents`、`GET /api/memory`、`GET /api/stream`（SSE）
  - 指标与成本：`GET /metrics`、`GET /api/llm/usage`、`GET /api/llm/cost-model`、`GET /api/otel/spans`

<a id="maintenance-20270101"></a>

## 持仓查询如何限定范围、交付完整明细

### 一笔查询经过哪三次检查

1. [范围解析](../src/riskagent_backend/orchestration/position_scope.py)在派发前读取交易台名称，按完整名称匹配。请求只查某交易台时，即使计划选了全行工具，也要收窄到该台。指定交易员并要求列出“所属交易台”时，交易台是展示列。多重范围或参数冲突会阻断派发。名称识别本身不授予权限。
2. [执行器](../src/riskagent_backend/orchestration/task_graph_executor.py)只采纳本次成功的只读持仓回执，核对实际动作、输入和结果，剔除模型生成的同名读取数据。失败、撤权或等待确认时不交付持仓页。
3. [接口投影](../src/riskagent_backend/services/position_report.py)复用已查询的页，逐行校验范围，只交付编号、交易台和 Delta。不会为了凑齐列表扩大查询或另查一次持仓。

### 客户端读取约定

创建任务后轮询 `GET /api/tasks/{task_id}`。先看任务状态和业务决定，成功后再读 `result`。下列字段只在满足交付条件时出现。

| 字段 | 阅读方式 |
| --- | --- |
| `summary` | 说明本次动作。不要从自然语言摘要反解析行数据 |
| `position_pages[]` | 每个有效命令一页，含 `action`、范围、`limit`、`offset`、`position_count`、`possibly_more` 和 `positions` |
| `positions[]` | `position_id`、`desk`、`delta`。缺失值保留为空，不能当零 |
| `total_delta` 和 `delta_scope` | 可选。`raw_page_sum_no_fx_conversion` 表示当前页原始数值之和，未折汇，不能当作全行统一币种的净敞口 |
| `artifacts[]` | 展示用标题和正文，与结构化页同源，兼容现有工作台 |

有页但零行表示本页为空。没有页时先检查任务状态、权限和返回结构。`possibly_more` 为真时不要宣称已拿到全量。

在合成库中，首轮按交易台查持仓时，两版都误选全行工具，读到 24 笔。增加派发前校验后，两个交易台分别只读 4 笔和 2 笔。两个交易员分别交付 5 笔和 2 笔。终版还用过宽的固定计划回放了四个输入，结果与 MySQL 逐行一致。[范围、分页和反例测试](../tests/unit/test_position_report.py)

维护时，分页 SQL 和连接回收集中在 [positions_repository.py](../src/riskagent_backend/data_access/positions_repository.py)。记忆写入、模型错误处理和监控信号也分别复用原有模块，避免在展示层重复计算。

### 兼容旧任务时的边界

候选工具发现只检查能否取得必要参数，不在这个阶段查询数据库。派发时仍需独立核对请求和上下文。只有明确引用当前交易台的泛指查询才能直接沿用绑定的交易台。若用户点名另一交易台，则不能静默沿用当前绑定。

历史回执如果仅有交易员标识和净 Delta，界面将它标为未核验的历史汇总。它不能生成持仓明细或证明当前执行成功。带有失败、拒绝或额外私有字段的载荷不进入该兼容路径。
