.PHONY: dev dev-logs observability prod prod-tls down logs test test-backend test-frontend security db-shell help

help:
	@echo "Usage: make <target>"
	@echo ""
	@echo "  dev            Start dev container on :8000 (hot-reload, background)"
	@echo "  dev-logs       Follow dev container logs (Ctrl-C stops following, not the server)"
	@echo "  observability  Start Jaeger/Prometheus/Grafana locally (never on the Droplet)"
	@echo "  prod           Build and start prod stack in background (db + app + nginx)"
	@echo "  prod-tls       Build and start prod stack with Caddy TLS (requires DOMAIN env var)"
	@echo "  down           Stop and remove all containers (all profiles)"
	@echo "  logs           Tail prod and nginx logs"
	@echo "  test           Run backend and frontend tests"
	@echo "  test-backend   Run pytest (Python)"
	@echo "  test-frontend  Run Vitest (JS)"
	@echo "  security       Python SAST (bandit) and JS dependency audit (npm audit)"
	@echo "  db-shell       Open psql in the running prod database"

# Naming the service auto-activates its profile; do not change to a bare "up"
# -d detaches: attached, closing the terminal or Ctrl-C stopped the container and took :8000 down
dev:
	docker compose up -d dev

# Logs live here now that dev runs in the background; Ctrl-C ends the follow, the server keeps running
dev-logs:
	docker compose logs -f dev

observability:
	docker compose --profile observability up -d jaeger prometheus grafana

prod:
	docker compose up db prod nginx --build -d

prod-tls:
	docker compose -f docker-compose.yml -f docker-compose.caddy.yml up db prod nginx caddy --build -d

# '*' activates every profile so down also removes dev/observability containers; plain down skips inactive-profile services
down:
	docker compose --profile '*' down

logs:
	docker compose logs -f prod nginx

test: test-backend test-frontend

test-backend:
	./venv/bin/pytest

test-frontend:
	npm test

# Same bandit flags as CI's security-python job, so a finding fails here before a push.
# ./worktrees is local-only (Archon's checkouts): scanning it would report every finding twice.
security:
	./venv/bin/bandit -q -r . -x ./tests,./venv,./node_modules,./.cache,./worktrees -ll
	npm audit

db-shell:
	docker compose exec db psql -U afterhours_fm -d afterhours_fm
