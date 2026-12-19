# ClawBack project instructions

Local, single-tenant synthetic invoice disaster recovery drill. Read `IMPLEMENTATION.md` for the durable plan and trust boundaries. Global invariants still apply: no CI/workflows, no branch switches, test runners only after explicit approval, no secrets in source/output, no commit/deploy without permission.

**Browser Support:** Baseline 2024 (from parent workspace). No project override.

## Commands

- Setup: `make setup` (creates `.venv`, installs `requirements.lock`, installs `clawback` editable, runs `npm --prefix web ci`)
- Control DB: `make control-db-up` / `make control-db-down` (loopback only, port 55432)
- Migrate: `make migrate` (applies `sql/control.sql`)
- Token: `make token` (creates/reads owner-only `~/.config/clawback/agent-token`; never prints the value)
- App image: `make app-image` (`clawback-invoice-app:local`)
- Web build: `make build-web` (`tsc --noEmit` + Vite build into `web/dist`)
- Fixtures: `make seed` (requires Docker; real `pg_dump` from disposable source container; deterministic)
- Serve: `make serve` (loopback controller `127.0.0.1:8765`; static dashboard from `web/dist`)
- Lint: `.venv/bin/ruff check clawback tests`
- Format: `.venv/bin/ruff format clawback tests`
- Typecheck: `.venv/bin/mypy clawback` and `npm --prefix web run typecheck`
- Blind challenge (operator, controller running; random damage by default): `.venv/bin/python -m clawback.cli challenge create`
- Reproducible challenge: `.venv/bin/python -m clawback.cli challenge create --seed <seed-8-64-chars>`
- Custom surprise case: `.venv/bin/python -m clawback.cli challenge create --fault DAY:INVOICE_OR_database:FAULT_TYPE` (repeat `--fault`; types `missing_document`, `altered_document`, `damaged_dump`)
- Operator challenge views: `.venv/bin/python -m clawback.cli challenge show --id <CHALLENGE_ID>` / `challenge reveal --id <CHALLENGE_ID>` (reveal only after terminal verdict)
- Agent challenge join: `.venv/bin/python -m clawback.cli agent start --challenge <CHALLENGE_ID> --target-hours 24 --operation-key <key>`
- Agent probe: `.venv/bin/python -m clawback.cli agent probe --run <RUN_ID> --base <SNAPSHOT_ID> --donor <SNAPSHOT_ID> --invoice <INVOICE_ID> --reason-code locate_donor_copy --operation-key <key>`
- Agent reconstruct: `.venv/bin/python -m clawback.cli agent reconstruct --run <RUN_ID> --base <SNAPSHOT_ID> --map <INVOICE_ID>=<DONOR_SNAPSHOT_ID> --reason-code repair_missing_document --operation-key <key>` (repeat `--map`)
- One test file: `.venv/bin/pytest -q tests/test_checks.py` (only after approval)
- All tests: `.venv/bin/pytest -q` (only after approval; Docker + `make build` needed for real drill tests)
- Reconcile/cleanup: `make reconcile`, `make clean-artifacts` (also remove run-scoped challenge copies)

## Environment and gotchas

- Python 3.12 venv only; no second environment. Frontend Node 22.22 + npm lockfile `web/package-lock.json`; one `npm ci` per checkout.
- Local OpenClaw 2026.12.13 needs Node >=24.16 <25 or >=26.1; it is installed project-locally under `.tools/` with Node v26.15.0 (`PATH="$PWD/.tools/node-v26.15.0-darwin-arm64/bin:$PATH" .tools/openclaw/node_modules/.bin/openclaw ...`). Do not modify global config. Runtime model is DeepSeek V4.1 Flash only; no fallbacks/paid overage/Ollama/OpenShell.
- OpenClaw skill lives at `skills/clawback/SKILL.md` and loads when the workspace is this repo root. `openclaw/schedule.example.json` is a disabled template; jobs live in OpenClaw SQLite state and must be created with `openclaw automations add ... --disabled`.
- Fixture clock is fixed `2026-12-16T12:00:00Z`; all fixture data is synthetic. Never present fixture measurements as live production data or a real outage recovery estimate.
- PostgreSQL readiness checks use TCP `127.0.0.1` (`pg_isready -h 127.0.0.1`), never the temporary init-phase Unix socket. Disposable PostgreSQL containers carry anonymous PGDATA volumes and are removed with scoped `rm -f -v`.
- Tests requiring Docker skip if the Docker daemon or `clawback-invoice-app:local` image is missing. Run `make build` first after approval.

## Backend (Python)

- Sync FastAPI + psycopg 3 + PostgreSQL 16; no SQLAlchemy/Alembic. SQL files `sql/control.sql`, `sql/invoices.sql`; parameterized queries only.
- `clawback/runs.py` owns transitions, idempotency via `operations`, verdict computation; `clawback/worker.py` is the single bounded in-process worker; `clawback/runtime.py` owns every privileged Docker call (arg arrays only, internal network, read-only stage volume, scoped label cleanup, no host ports/socket).
- Controller binds loopback only. Mutations need `X-Clawback-Token`; GET/dashboard is read-only. Host/Origin/Sec-Fetch-Site checked; no CORS; rate limited; no secrets in logs/reports.
- Typed check evidence only (`checks.py`); no SQL, PDFs, raw logs or credentials go to the model.
- Fixtures are immutable per drill via `run_snapshots`; never overwrite `snapshots` rows while a drill is active.

## Frontend (React/Vite/TS/Tailwind v4)

- `web/src/App.tsx`, `web/src/api.ts`, `web/src/styles.css`; strict TS, no `any`, no inline styles (CSP `style-src 'self'`).
- Tailwind v4 via `@tailwindcss/vite`; custom responsive table container queries, focus-visible outlines, visually-hidden live region, semantic landmarks/headings. Avoid spatial animations; honor reduced motion.
- Dashboard polls only active/unreachable states every 2s and stops on terminal states. Never fabricate progress or measurements.
- Read-only: no start/attempt/finish buttons in the dashboard.

## Testing

- Named pytest scope only (see `IMPLEMENTATION.md`): `tests/test_fixtures.py`, `test_checks.py`, `test_runs.py`, `test_api.py`, `test_cli.py`, `test_runtime.py`, `test_drill.py`, `test_challenge.py`, `test_reconstruction.py`. Reuse `tests/conftest.py` fixtures/fakes. No test runner during implementation without new approval.
- Blind challenge additions in scope: `test_challenge.py` (`test_seed_replays_damage`, `test_seven_broken_require_two_donors`, `test_custom_fault_validation`, `test_commitment_reveal_and_tamper`, `test_hidden_map_absent_from_agent_and_public_views`, `test_operator_auth_and_idempotency`, `test_multiple_agent_choices`, `test_bounds_and_interruption`, `test_existing_history_survives_migration`) and `test_reconstruction.py` (`test_wrong_version_rejected`, `test_cross_run_and_duplicate_mapping_rejected`, `test_symlink_escape_rejected`, `test_tamper_after_probe_rejected`, `test_unprobed_mapping_rejected`, `test_no_success_without_all_downloads`, `test_incomplete_is_not_exhaustion`, `test_older_base_reports_gap`, `test_cleanup_preserves_sources`). Real drill additions in `test_drill.py`: `test_real_blind_reconstruction_with_two_donors`, `test_real_unique_pdf_unrecoverable`, `test_real_broken_database_requires_older_base`.
- Real drill tests need Docker + `make build`; control DB tests always spin a disposable `postgres:16-alpine` container (no external DSN) and remove it with scoped `docker rm -f -v`.
