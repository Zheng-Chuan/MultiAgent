# RiskAgent-BackEnd 监控与可观测性

本项目可观测性由三部分组成：**Prometheus + Grafana 指标栈**、**OpenTelemetry GenAI Span 导出（`otel_genai.py`）** 与 **离线运行轨迹（`run_trace.v2`）**。

---

## 1. 启动 Prometheus 与 Grafana

```bash
# 仅启动 Prometheus 和 Grafana
GF_SECURITY_ADMIN_PASSWORD=<your_password> docker compose --profile monitoring up -d prometheus grafana

# 停止监控栈
docker compose --profile monitoring stop prometheus grafana
```

- **Prometheus**：`http://localhost:9090`（配置位于 [monitoring/prometheus.yml](./prometheus.yml)，默认 15s 抓取间隔，保留 7 天 / 2GB）
- **Grafana**：`http://localhost:3000`（用户名 `admin`，已移除历史默认弱口令，启动前必须通过 `GF_SECURITY_ADMIN_PASSWORD` 注入密码；数据源自动加载 [prometheus.yml](./grafana/provisioning/datasources/prometheus.yml)）

> **鉴权提示**：应用的 `/metrics` 端点默认受 `RISKAGENT_API_TOKEN` Bearer 鉴权保护（`fail-closed`）。本地联调若未配 Token，可在 `.env` 设置 `RISKAGENT_ALLOW_UNAUTHENTICATED=1`；生产环境需在抓取配置中携带 Bearer Token。

---

## 2. 应用指标（Prometheus `/metrics`）

指标采集定义在 [metrics.py](../src/riskagent_backend/observability/metrics.py) 与 [prometheus_metrics_service.py](../src/riskagent_backend/services/prometheus_metrics_service.py)：

- **Agent 运行**：`proactive_agent_runs_total`、`proactive_agent_latency_ms`、`react_steps_count`
- **BDI 状态**：`agent_beliefs_count`、`agent_desires_count`、`agent_intentions_count`
- **LLM 成本**：`llm_tokens_total`、`llm_cost_total`、`llm_cache_hit_rate`

常用 PromQL 示例：

```promql
# Agent 运行成功率
rate(proactive_agent_runs_success_total[5m]) / rate(proactive_agent_runs_total[5m])

# P95 延迟
histogram_quantile(0.95, rate(proactive_agent_latency_ms_bucket[5m]))

# Token 消耗速率
rate(llm_tokens_total[5m])
```

---

## 3. OpenTelemetry GenAI Spans（`/api/otel/spans`）

[otel_genai.py](../src/riskagent_backend/observability/otel_genai.py) 是零外部依赖实现的 OTel GenAI 语义规范导出器，已在 `llm_client.py` 与 `tool_executor.py` 全链路埋点：

- **Span 类型**：`chat <model>` 与 `execute_tool <tool_name>`（W3C 32/16-hex Trace/Span ID）
- **开启方式**：设置 `OTEL_GENAI_ENABLED=true`，或配置 `OTEL_GENAI_EXPORT_PATH`（本地 JSONL） / `OTEL_EXPORTER_OTLP_ENDPOINT`（OTLP/HTTP JSON 推送）
- **只读查询端点**：`GET /api/otel/spans?limit=50`（需 Bearer 鉴权，返回近期 Span 的 OTLP/HTTP JSON 结构）

---

## 4. 排查常见命令

```bash
# 检查健康与指标端点
curl -sf http://localhost:8000/health
curl -H "Authorization: Bearer $RISKAGENT_API_TOKEN" http://localhost:8000/metrics
curl -H "Authorization: Bearer $RISKAGENT_API_TOKEN" http://localhost:8000/api/otel/spans?limit=20

# 检查 Prometheus 配置重载
curl -X POST http://localhost:9090/-/reload
```
