# RiskAgent K8s 部署指南

## 前置条件

- 已安装 `kubectl` 与 Helm 3.x
- 已准备好可用镜像（`make docker-build` 或从 `ghcr.io/zheng-chuan/riskagent-backend` 拉取）
- 如启用 Grafana（`grafana.enabled=true`），必须提供非空且非弱口令的 `grafana.adminPassword`
- 默认模型网关配置为阿里云百炼 DashScope（`https://dashscope.aliyuncs.com/compatible-mode/v1`，默认模型与快模型均为 `deepseek-v4.1-flash-1214`，Embedding `text-embedding-v4`），部署前需通过 Secret 注入真实 `LLM_API_KEY` 与 `MYSQL_PASSWORD`

---

## 快速部署

### 1. 创建 Secret（首次部署）

```bash
kubectl create secret generic riskagent-secrets \
  --from-literal=MYSQL_ROOT_PASSWORD=<root-pass> \
  --from-literal=MYSQL_PASSWORD=<mysql-pass> \
  --from-literal=MYSQL_USER=admin \
  --from-literal=LLM_API_KEY=<bailian-dashscope-key> \
  --from-literal=LLM_EMBEDDING_API_KEY=<bailian-dashscope-key> \
  -n riskagent
```

### 2. 部署 Helm Chart

```bash
# 生产基线（values-prod.yaml，支持 IMAGE_TAG / K8S_NAMESPACE）
make k8s-deploy IMAGE_TAG=latest K8S_NAMESPACE=riskagent

# 开发环境（values-dev.yaml，固定 namespace: riskagent）
make k8s-deploy-dev

# k3s 单节点轻量生产环境（values-k3s.yaml）
helm upgrade --install riskagent deploy/k8s/ \
  -f deploy/k8s/values-k3s.yaml \
  -n risk-agent --create-namespace
```

> **命令作用域提示**：仅 `make k8s-deploy` 支持 `K8S_NAMESPACE` 变量；`k8s-deploy-dev`、`k8s-status`、`k8s-uninstall` 默认作用于 `-n riskagent`，使用其他 namespace 时请直接调用 `helm status` / `helm uninstall`。

### 3. 验证与端口转发

```bash
kubectl get pods,svc -n riskagent
kubectl port-forward svc/mcp-server 8000:8000 -n riskagent

# 存活与就绪探针（mcp-server 监听 8000 端口）
curl -sf http://localhost:8000/health
```

> **探针说明**：`templates/mcp-server-deployment.yaml` 使用无鉴权的 `/health` 作为 `startupProbe` / `livenessProbe` / `readinessProbe`；`/ready` 会校验优雅停机状态与 MySQL 连接，`/api/*` 与 `/metrics` 默认要求 Bearer Token（`RISKAGENT_API_TOKEN`）。

---

## Values 文件说明

`deploy/k8s/values.yaml` 为默认基线（已包含 `LLM_MODEL`、`LLM_FAST_MODEL`、`LLM_COST_*`、Skill 检索参数与 `sql/05_add_skill_summary_column.sql`），其余文件为覆盖层：

| 文件 | 适用场景 | 关键差异 |
|---|---|---|
| `values-prod.yaml` | 标准生产 | `pullPolicy: Always`，较大持久化卷 |
| `values-dev.yaml` | 本地/开发集群 | 降配资源，镜像 tag `dev` |
| `values-k3s.yaml` | `volc-ecs` 单节点 k3s | `replicas: 1`、`imagePullPolicy: IfNotPresent`；关闭独立 Chroma StatefulSet（`chroma.enabled: false`），改用 `mcp-server` 本地 2Gi PVC（`/app/data/chroma`）；关闭 Prometheus/Grafana |
| `values-ci.yaml` | GitHub Actions `kind` 集群 | `pullPolicy: Never`（`kind load`），缩减资源并关闭监控栈，仅供 `.github/workflows/ci.yml` 使用 |
| `values-local-e2e.yaml` | 本地无人值守 E2E 演示 | 显式开启 `security.allowUnauthenticated=true` 与 `hitl.autoApprove=true`；**生产环境严禁使用** |

### `volc-ecs` k3s 镜像交付说明

`ghcr.io` 在 ECS 节点直接拉取较慢（实测约 17.9 KB/s），实际更新通常在 ECS 本机构建 `linux/amd64` 镜像后导入 `k3s containerd`（配合 `values-k3s.yaml` 的 `IfNotPresent`），对外流量经 Traefik Ingress（限流 + BasicAuth）与前端 `RiskAgent-FrontEnd` Nginx Bearer 代理转发至 `mcp-server:8000`。

### k3s 公网存活检查

当前端入口使用 Traefik BasicAuth 时，公网 GET /health 可能收到 401。先在集群内检查 mcp-server:8000/health。确认 Traefik 已启用 Kubernetes CRD、web 入口和 traefik.io/v1alpha1，并检查现有入口优先级。独立安装以下 Chart，仅为指定主机的 HTTP GET /health 增加限流路由。该探针只表示进程存活。

```bash
# 从仓库根目录执行，PUBLIC_HOST 为公网域名或 IPv4，不含协议和端口
: "${PUBLIC_HOST:?set PUBLIC_HOST}"
kubectl -n risk-agent get svc mcp-server
kubectl -n risk-agent get ingress,ingressroute
helm upgrade --install risk-health deploy/health -n risk-agent \
  --set-string host="$PUBLIC_HOST" --atomic --wait
curl -i "http://$PUBLIC_HOST/health"
```

期望 HTTP 200 且响应为 `{"status":"ok"}`。核对原有前端认证仍然生效。此 Chart 不修改前端、业务鉴权、后端镜像或 PVC。首次安装后如需撤回，执行 `helm uninstall risk-health -n risk-agent`。
