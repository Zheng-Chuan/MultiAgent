.PHONY: help install up down restart logs test test-db test-unit test-integration test-all clean clean-cache shell-db phpmyadmin build mcp-logs mcp-shell setup-mcp test-cov up-kb ingest-knowledge kb-query eval-run eval-compare eval-gate eval-prompt-benchmark check-llm pylint lint-env typecheck lint k8s-deploy k8s-deploy-dev k8s-uninstall k8s-status docker-build

IMAGE_TAG ?= latest
K8S_NAMESPACE ?= riskagent

help:
	@echo "MultiAgent Development Commands"
	@echo "====================================="
	@echo "make install          - Install Python dependencies"
	@echo "make build            - Build Docker images"
	@echo "make up               - Start all Docker containers"
	@echo "make down             - Stop all Docker containers"
	@echo "make restart          - Restart all Docker containers"
	@echo "make logs             - Show all container logs"
	@echo ""
	@echo "MCP Server Commands:"
	@echo "make setup-mcp        - Setup MCP server with Docker"
	@echo "make mcp-logs         - Show MCP server logs"
	@echo "make mcp-shell        - Open shell in MCP container"
	@echo ""
	@echo "Testing Commands:"
	@echo "make test-db          - Test database connection"
	@echo "make test-unit        - Run unit tests"
	@echo "make test-integration - Run integration tests"
	@echo "make test-all         - Run all tests"
	@echo "make test             - Alias for test-all"
	@echo ""
	@echo "Code Quality Commands:"
	@echo "make test-cov         - Run tests with coverage report"
	@echo "make pylint           - Run pylint on src/tests/main.py"
	@echo "make lint-env         - Check env-var usage (scripts/lint_env_usage.py)"
	@echo "make typecheck        - Run targeted mypy gate on orchestration contracts"
	@echo "make lint             - Run all linters (pylint + lint-env + typecheck)"
	@echo ""
	@echo "K8s Deployment Commands:"
	@echo "make docker-build     - Build Docker image for K8s, usage: make docker-build IMAGE_TAG=v1"
	@echo "make k8s-deploy       - Deploy to Kubernetes via Helm (prod values)"
	@echo "make k8s-deploy-dev   - Deploy to Kubernetes via Helm (dev values)"
	@echo "make k8s-uninstall    - Uninstall the Helm release"
	@echo "make k8s-status       - Show Helm release status and K8s pods/services"
	@echo ""
	@echo "Other Commands:"
	@echo "make clean            - Clean up containers and volumes"
	@echo "make clean-cache      - Clean Python cache files"
	@echo "make shell-db         - Open MySQL shell"
	@echo "make phpmyadmin       - Start with phpMyAdmin (optional tool)"
	@echo ""
	@echo "Week8 Knowledge Base Commands:"
	@echo "make up-kb            - Start vector database (Chroma)"
	@echo "make ingest-knowledge - Ingest recent alerts into vector database"
	@echo "make kb-query         - Query vector database, usage: make kb-query QUERY='...' TOP_K=5"
	@echo ""
	@echo "Evaluation Commands:"
	@echo "make eval-run         - Run benchmark, usage: make eval-run RUN_TAG=run1"
	@echo "make eval-compare     - Compare two runs, usage: make eval-compare BASE=run1 CAND=run2"
	@echo "make eval-gate        - Apply quality gate, usage: make eval-gate RUN_TAG=run1"
	@echo "make eval-prompt-benchmark - Run Phase 8 one-shot prompt layering benchmark"
	@echo "make check-llm        - Verify LLM connection (DeepSeek 官方 API, .env: LLM_API_KEY)"

install:
	pip install -r requirements.txt

pylint:
	python -m pylint src tests main.py

lint-env:
	python scripts/lint_env_usage.py

typecheck:
	@# 定向 mypy 门禁: 仅检查编排层契约与新标注的纯函数边界
	@# (--follow-imports=silent 避免扩散到未标注的历史模块)
	python -m mypy --follow-imports=silent \
		src/riskagent_backend/contracts/workflow_types.py \
		src/riskagent_backend/orchestration/workflow_events.py \
		src/riskagent_backend/orchestration/workflow_result_builder.py

lint: pylint lint-env typecheck
	@echo "Lint passed!"

test-cov:
	pytest --cov=src --cov-report=html --cov-report=term --cov-report=xml tests/

build:
	docker compose build

up:
	docker compose up -d
	@echo "Waiting for database to be ready..."
	@sleep 5
	@echo "Containers are running!"
	@docker compose ps

ingest-knowledge:
	python ./scripts/knowledge/kb.py ingest-alerts

up-kb:
	docker compose --profile kb up -d chroma

kb-query:
	python ./scripts/knowledge/kb.py query --query "$(QUERY)" --top-k "$(if $(TOP_K),$(TOP_K),5)"

eval-run:
	PYTHONPATH=src python -m eval.cli run --category "$(if $(CATEGORY),$(CATEGORY),all)" --output "$(if $(OUTPUT),$(OUTPUT),results/run_$(if $(RUN_TAG),$(RUN_TAG),baseline).json)" $(if $(MODEL),--model $(MODEL))

eval-compare:
	PYTHONPATH=src python -m eval.cli compare --current "$(BASE)" $(if $(CAND),--history "$(CAND)")

eval-gate:
	PYTHONPATH=src python -m eval.cli gate --run-id "$(if $(RUN_TAG),$(RUN_TAG),baseline)" --gate-config "$(if $(GATE),$(GATE),eval/gates/default.json)"

eval-prompt-benchmark:
	python eval/scripts/run_prompt_layering_benchmark.py $(ARGS)

check-llm:
	python scripts/check_llm_connection.py

setup-mcp:
	@echo "=================================="
	@echo "MultiAgent Setup"
	@echo "=================================="
	@echo "Building Docker images..."
	docker compose build
	@echo "Starting services..."
	docker compose up -d
	@echo "Waiting for MySQL to be ready..."
	@sleep 10
	@echo "Containers are running!"
	@docker compose ps

mcp-logs:
	docker logs -f riskagent-backend

mcp-shell:
	docker exec -it riskagent-backend /bin/bash

down:
	docker compose down

restart:
	docker compose restart

logs:
	docker compose logs -f

test-db:
	@echo "Testing database connection..."
	python tests/diagnostics/db_connection_check.py

test-unit:
	@echo "Running unit tests..."
	pytest tests/unit/ -v --tb=short

test-integration:
	@echo "Running integration tests..."
	@echo "Ensuring containers are running..."
	@docker compose ps mysql | grep -q "Up" || docker compose up -d mysql
	@sleep 5
	pytest tests/integration/ -v --tb=short

test-all: test-db test-unit test-integration
	@echo ""
	@echo "✓ All tests completed!"

test: test-all

clean:
	docker compose down -v
	@echo "All containers and volumes removed"

clean-cache:
	@echo "Cleaning Python cache files..."
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete
	find . -type f -name "*.pyo" -delete
	find . -type f -name ".DS_Store" -delete
	@echo "Cache files cleaned"

shell-db:
	docker compose exec mysql sh -lc 'mysql -u "$${MYSQL_USER}" -p"$${MYSQL_PASSWORD}" "$${MYSQL_DATABASE}"'

phpmyadmin:
	docker compose --profile tools up -d
	@echo "phpMyAdmin available at http://localhost:8081"
	@echo "Server: mysql"
	@echo "Username: admin"

## K8s 部署

docker-build: ## Build Docker image for K8s deployment
	docker build -t riskagent/backend:$(IMAGE_TAG) -f Dockerfile .

k8s-deploy: ## Deploy to Kubernetes via Helm (prod)
	helm upgrade --install riskagent deploy/k8s/ -f deploy/k8s/values-prod.yaml --set image.tag=$(IMAGE_TAG) --create-namespace -n $(K8S_NAMESPACE)

k8s-deploy-dev: ## Deploy to Kubernetes via Helm (dev)
	helm upgrade --install riskagent deploy/k8s/ -f deploy/k8s/values-dev.yaml --create-namespace -n riskagent

k8s-uninstall: ## Uninstall Helm release
	helm uninstall riskagent -n riskagent

k8s-status: ## Show K8s deployment status
	helm status riskagent -n riskagent
	kubectl get pods,svc -n riskagent
