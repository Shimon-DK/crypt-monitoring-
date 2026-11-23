COMPOSE = docker compose --env-file .env.docker
ifeq ($(OS),Windows_NT)
PYTHON = .venv/Scripts/python.exe
else
PYTHON = .venv/bin/python
endif

.PHONY: build up down ps logs migrate test lint format quality

build:
	$(COMPOSE) build

# При каждом запуске явно повторяем миграции и останавливаем их потребителей.
up: migrate
	$(COMPOSE) up -d --wait --no-deps web worker
	$(COMPOSE) up -d --wait --no-deps beat nginx

down:
	$(COMPOSE) down

ps:
	$(COMPOSE) ps -a

logs:
	$(COMPOSE) logs --follow --tail=100

migrate:
	$(COMPOSE) stop nginx beat worker web
	$(COMPOSE) up -d --wait db redis
	$(COMPOSE) up --no-deps --force-recreate --exit-code-from migrate migrate

test:
	$(PYTHON) -B tools/run_isolated_tests.py tests -q --tb=short

lint:
	$(PYTHON) -B tools/run_quality.py ruff check .

format:
	$(PYTHON) -B tools/run_quality.py ruff format --check .

quality: lint format
	$(PYTHON) -B tools/run_quality.py mypy .
