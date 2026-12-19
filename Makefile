SHELL := /bin/sh
PYTHON ?= python3.12
VENV := .venv
BIN := $(VENV)/bin
CLAWBACK := $(BIN)/python -m clawback.cli
COMPOSE := docker compose -f compose.yaml

.PHONY: help setup setup-server control-db-up control-db-down migrate token app-image build-web build seed serve lint typecheck web-typecheck reconcile clean-artifacts clean-web

help:
	@echo "ClawBack explicit local targets:"
	@echo "  make setup          Create .venv, install locked Python deps, install web deps"
	@echo "  make setup-server   Create .venv and install locked Python deps only (no npm)"
	@echo "  make control-db-up  Start the loopback-only local control database"
	@echo "  make migrate        Apply sql/control.sql to the control database"
	@echo "  make token          Create/read the owner-only local agent token file (prints path only)"
	@echo "  make app-image      Build the disposable invoice API image"
	@echo "  make build-web      Typecheck and build the static dashboard into web/dist"
	@echo "  make build          Build web assets and disposable app image"
	@echo "  make seed           Generate deterministic fixture snapshots (requires Docker)"
	@echo "  make serve          Run the loopback controller on 127.0.0.1:8765"
	@echo "  make lint typecheck Static checks (no test runner)"
	@echo "  make reconcile      Reconcile interrupted runs and scoped stale resources"
	@echo "  make clean-artifacts Delete expired project-owned run artifacts (>7 days), keep summaries"

setup:
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install --upgrade pip
	$(BIN)/pip install -r requirements.lock
	$(BIN)/pip install --no-deps -e .
	npm --prefix web ci

setup-server:
	$(PYTHON) -m venv --copies $(VENV)
	$(BIN)/pip install --upgrade pip
	$(BIN)/pip install -r requirements.lock
	$(BIN)/pip install --no-deps -e .

control-db-up:
	$(COMPOSE) up -d --wait control-db

control-db-down:
	$(COMPOSE) down

migrate:
	$(CLAWBACK) migrate

token:
	$(CLAWBACK) token

app-image:
	docker build -t clawback-invoice-app:local -f Dockerfile .

build-web:
	npm --prefix web run typecheck
	npm --prefix web run build

build: build-web app-image

seed:
	$(CLAWBACK) seed --scenario all

serve:
	$(CLAWBACK) serve

lint:
	$(BIN)/ruff check clawback tests

typecheck:
	$(BIN)/mypy clawback

web-typecheck:
	npm --prefix web run typecheck

reconcile:
	$(CLAWBACK) reconcile

clean-artifacts:
	$(CLAWBACK) clean-artifacts

clean-web:
	rm -rf web/dist
