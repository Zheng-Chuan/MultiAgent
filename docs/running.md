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

# 统一评测与回放 CLI
PYTHONPATH=src .venv/bin/python -m eval.cli run --category all --output results/run.json
PYTHONPATH=src .venv/bin/python -m riskagent_backend.cli.replay <run_id>
```

### 3. 测试与 HTTP 接口概览

- **测试目录分层**：`tests/unit/`（纯逻辑与契约，CI 必跑）、`tests/integration/`（真实 DB/Redis 接线）、`tests/workflows/`（监控 / 统一记忆 / 审批恢复三条主链回归）、`tests/acceptance/`（发布前验收）、`tests/scenarios/`（端到端场景）。
- **核心 HTTP 端点（端口 `8000`）**：
  - 探针与调度：`GET /health`、`GET /ready`、`GET /cron/status`
  - 业务 BFF：`POST /api/tasks`、`GET /api/tasks/{task_id}`、`GET /api/tasks/{task_id}/graph`、`GET /api/tasks/{task_id}/memory`、`GET /api/agents`、`GET /api/memory`、`GET /api/stream`（SSE）
  - 指标与成本：`GET /metrics`、`GET /api/llm/usage`、`GET /api/llm/cost-model`、`GET /api/otel/spans`
