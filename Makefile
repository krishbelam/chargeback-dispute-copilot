.PHONY: setup up down test lint eval eval-judged lock smoke

setup:  ## Create a virtual environment with the development tools
	python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

.env:
	cp .env.example .env

up: .env  ## Start everything and wait until it is ready
	docker compose up --build --detach --wait api

down:  ## Stop the containers and keep the data
	docker compose --profile observability down

test:  ## Needs PostgreSQL and Redis on localhost (see README)
	.venv/bin/pytest --cov=copilot

lint:
	.venv/bin/ruff format --check . && .venv/bin/ruff check . && .venv/bin/mypy

eval:  ## Needs a local MCP server, PostgreSQL and Redis (see README)
	PYTHONPATH=src .venv/bin/python -m evals.run

eval-judged:  ## Held-out cases plus Ragas. Makes paid API calls
	PYTHONPATH=src .venv/bin/python -m evals.run --split test --ragas

smoke:
	./scripts/smoke.sh

lock:  ## Refresh requirements.lock after editing requirements.txt (needs uv)
	uv pip compile requirements.txt --generate-hashes --python-version 3.12 --python-platform linux -o requirements.lock
