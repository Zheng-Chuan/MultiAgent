# MultiAgent 持续集成与发布

[文档索引](README.md) · [工作流原件](../.github/workflows/ci.yml)

| 事件 | 单元测试 | 构建与推送镜像 |
|---|---|---|
| 向 `main` 提交拉取请求，或推送 `feat/risk-platform-*` 分支 | 运行 | 跳过 |
| 推送 `main` 且提交信息含 `[no release]` | 运行 | 跳过 |
| 推送 `main` 且提交信息非空、无跳过标记 | 运行 | 通过后发布提交标签和 `latest` |
| 推送工作流匹配的版本标签 | 运行 | 通过后发布提交标签与版本标签，并校验摘要 |

单测使用 Python 3.13 和 Redis 7。推理与嵌入端点指向本地不可用地址，避免把测试数据发送给外部模型。跨仓联调和开发集评测单独记录。

镜像仓库为 `ghcr.io/zheng-chuan/riskagent-backend`，提交标签为 `sha-` 加前 12 位提交号。只有主分支的构建作业且 `DEPLOY_TARGET=kind` 时才会执行临时集群检查。运行单测无需 ECS。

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
