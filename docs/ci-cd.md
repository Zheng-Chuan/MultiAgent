# CI/CD Pipeline

[当前版本的架构变更、验证步骤与限制](releases/v0.17.0.md)

把申请审批、批准后执行和恢复原单拆开。可信事件试验 12/12，原始任务仍为 33/45。

本项目使用单文件 GitHub Actions workflow（[.github/workflows/ci.yml](../.github/workflows/ci.yml)），由两个串联 Job 组成：

```text
test (Unit Tests) ──> build-and-push (Build & Push Image to ghcr.io [+ 可选 kind 部署])
```

## 触发条件

| 事件 | 执行 Job | 说明 |
|---|---|---|
| Pull Request → `main` | `test` | 运行全量单元测试套件（附带 `redis:7-alpine` service） |
| Push → `main` | `test` → `build-and-push` | 单元测试全部通过后构建并推送 `linux/amd64` 镜像至 `ghcr.io` |

---

## Job 明细

### 1. `test` — 单元测试

- **运行环境**：`ubuntu-latest` + Python 3.13
- **依赖服务**：`redis:7-alpine`（`6379:6379`，配置 `redis-cli ping` 健康检查）
- **环境变量**：
  - `REDIS_URL=redis://localhost:6379/0`
  - `LLM_API_KEY=ci-dummy-key`
  - `LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1`
  - `MYSQL_PASSWORD=""`
- **执行命令**：`PYTHONPATH=src python -m pytest tests/unit/ -v --tb=short`（失败直接阻断下游镜像构建）

### 2. `build-and-push` — 镜像构建与推送（`ghcr.io`）

- **触发条件**：`needs: test`，且仅在 `push` 到 `refs/heads/main` 时执行
- **镜像 Tag**：`ghcr.io/zheng-chuan/riskagent-backend:sha-<12位 SHA>` 与 `:latest`（`platforms: linux/amd64`，启用 `type=gha` 构建缓存）
- **可选 `kind` 冒烟部署**：仅当 Repository Variable `DEPLOY_TARGET == 'kind'` 时执行：
  1. 创建临时 `kind` 集群（`helm/kind-action@v1`）
  2. 本地构建镜像并 `kind load docker-image`
  3. 使用 `deploy/k8s/values-ci.yaml` 部署（`image.pullPolicy=Never`）并检查 `mcp-server` Pod 状态

---

## `volc-ecs` 生产 k3s 交付说明

- 带 `[no release]` 的合并只运行测试。正式版本标签推送指定版本及提交标签。其余普通 `main` 推送会更新 `ghcr.io/zheng-chuan/riskagent-backend:latest`。
- 因 `volc-ecs` 节点直接拉取 `ghcr.io` 限速（实测约 17.9 KB/s），线上环境通常在 ECS 本机构建同款 `linux/amd64` 镜像导入 `k3s containerd`（配合 `deploy/k8s/values-k3s.yaml` 的 `IfNotPresent`）。

---

## 本地复现与常用检查

```bash
# 全量单元测试
PYTHONPATH=src .venv/bin/python -m pytest tests/unit/ -q

# 代码检查（pylint + 环境变量规范 + 定向 mypy）
make lint

# 构建 Docker 镜像
make docker-build IMAGE_TAG=sha-xxxxxx
```

`deploy/k8s/values-ci.yaml` 为 CI 缩减资源版配置（关闭 Prometheus/Grafana，限制 `mcp`/`mysql`/`redis`/`chroma` 内存上限以适配 7GB RAM runner）。
