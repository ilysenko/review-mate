.PHONY: help sync-auth auth-doctor security-doctor build up down logs run-once watch test lint

WATCH_INTERVAL ?= 3600

REVIEWER_UID ?= $(shell id -u)
REVIEWER_GID ?= $(shell id -g)

help:
	@echo "Common targets:"
	@echo "  make sync-auth    Copy host Claude/Codex Pro OAuth into ./data/bot-home"
	@echo "  make auth-doctor  Verify Docker CLI auth and read-only GitHub access"
	@echo "  make security-doctor Verify analyzer hardening and bot-home isolation"
	@echo "  make build        docker compose build"
	@echo "  make up           build + docker compose up -d (supercronic schedules ticks)"
	@echo "  make down         docker compose down"
	@echo "  make logs         tail container logs"
	@echo "  make run-once     interactive single-tick run with the live Rich UI"
	@echo "  make watch        foreground forever-loop with the live Rich UI (Ctrl+C to stop)"
	@echo "  make test         uv run pytest tests/unit -q"
	@echo "  make lint         uv run ruff check src tests"

sync-auth:
	REVIEWER_UID=$(REVIEWER_UID) REVIEWER_GID=$(REVIEWER_GID) bin/sync-auth.sh

auth-doctor:
	docker compose run --rm --build reviewer github-reviewer auth-doctor

security-doctor:
	docker compose run --rm --build reviewer github-reviewer security-doctor

build:
	docker compose build

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f reviewer

run-once:
	docker compose run --rm -it --build reviewer github-reviewer run --mode=once

watch:
	docker compose run --rm -it --build reviewer github-reviewer run --mode=watch --watch-interval=$(WATCH_INTERVAL)

test:
	uv run pytest tests/unit -q

lint:
	uv run ruff check src tests
