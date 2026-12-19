# ClawBack

**Your backup job says "saved". Can you actually get the files back?**

ClawBack is a backup recovery drill for a small invoicing app, with an OpenClaw agent doing the detective work. It restores each night's backup copy into a throwaway sandbox, tries to download every invoice for real, and reports what came back. When files are missing or damaged, OpenClaw searches older backup copies for good versions, explains each pick, and asks ClawBack to rebuild a complete copy. ClawBack, not the agent, decides whether the result passes.

Everything is practice data: 8 made-up invoices, seven nightly backups, and a fixed clock (16 December 2026, 12:00 UTC). A database restore alone never counts as proof; every invoice must download with the exact bytes expected.

## Try it live

- **Public URL:** <https://clawback.130-210-88-87.sslip.io>
- **The 1-minute tour** starts on first visit. It tells the story of one recorded check in five steps, and needs no access code.
- **Live run:** on the dashboard, find **Run a live challenge**, enter the access code from the DEV submission post, and press **Run**. The server seals a fresh random challenge (it damages some invoices in some backups and hides which), then starts one headless OpenClaw turn with the ClawBack skill. The dashboard follows it live; a run usually finishes in 1–3 minutes (hard limit 15). It ends on the verdict and, if recovered, a downloadable proof PDF.
- One live run at a time; 3 per visitor per hour and 25 per day. If the model quota runs out, live runs pause and the tour and past checks still work.
- The access code is only in the DEV post, never in this repository or the page source.

## What OpenClaw does

1. Joins the sealed challenge through the ClawBack agent CLI. It sees an inventory of seven backup days, not the damage plan.
2. Restores a backup day (usually the newest) and reads the typed check results: which invoices are missing, which have the wrong bytes, whether the database itself is broken.
3. Probes older days for each bad invoice. ClawBack compares the real donor bytes against the expected size and SHA-256, and returns `valid`, `missing` or a mismatch.
4. Submits a mapping (invoice → donor day) with a reason code. ClawBack re-checks every file, rebuilds the copy in a fresh sandbox, and downloads every repaired invoice over HTTP.
5. Finishes. The controller computes the verdict (`verified`, `incomplete`, `exhausted` or `inconclusive`) from stored evidence, rejects any claim the evidence doesn't support, and then reveals the sealed damage plan so you can compare.

The agent chooses; it cannot change the checks, read hidden state, run Docker or SQL, or mark its own work green.

## Run it yourself

Prerequisites: Python 3.12, Node 22+ (OpenClaw needs Node >= 24.16 < 25 or >= 26.1 for live runs), Docker, and a PostgreSQL 16 control database provided by the local compose file.

```bash
make setup            # .venv with locked Python deps and web deps
make control-db-up    # loopback-only control PostgreSQL on 127.0.0.1:55432
make migrate          # apply sql/control.sql
make seed             # deterministic synthetic fixtures (requires Docker)
make build            # dashboard build + clawback-invoice-app:local image
make serve            # loopback controller on 127.0.0.1:8765
```

Open <http://127.0.0.1:8765/> for the read-only dashboard. Operator and agent mutations use the owner-only token from `make token`; never print or commit it.

Live challenges locally require an owner-only access-code file and the project-local OpenClaw binary:

```bash
mkdir -p ~/.config/clawback && chmod 700 ~/.config/clawback
python3 -c 'import secrets; print(secrets.token_hex(16))' > ~/.config/clawback/live-access-code
chmod 600 ~/.config/clawback/live-access-code
CLAWBACK_OPENCLAW_BIN="$PWD/.tools/openclaw/node_modules/.bin/openclaw" \
CLAWBACK_OPENCLAW_STATE_DIR="$HOME/.openclaw" \
CLAWBACK_LIVE_ACCESS_CODE_FILE="$HOME/.config/clawback/live-access-code" \
make serve
```

Live environment variables (all optional; live stays off unless the access-code file and executable OpenClaw binary exist):

| Variable | Default | Purpose |
|---|---|---|
| `CLAWBACK_PUBLIC_HOSTNAME` | unset | Extra allowed Host/Origin for the public HTTPS site; bind host remains loopback-only. |
| `CLAWBACK_LIVE_ACCESS_CODE_FILE` | `~/.config/clawback/live-access-code` | Owner-only access-code file; rewrite it to rotate without restart. |
| `CLAWBACK_LIVE_DAILY_CAP` | `25` | Global live runs per UTC day. |
| `CLAWBACK_LIVE_PER_IP_HOURLY` | `3` | Live launches per hashed client per hour. |
| `CLAWBACK_OPENCLAW_BIN` | `.tools/.../bin/openclaw` | OpenClaw executable for live runs. |
| `CLAWBACK_OPENCLAW_STATE_DIR` | `<state>/openclaw-state` | OpenClaw state directory passed to the launcher. |
| `CLAWBACK_LIVE_LOG_DIR` | `<state>/live-logs` | Private server-side launcher logs and message files (never served over HTTP). |

## Tracing (optional)

Tracing is off by default. Leave `CLAWBACK_OTEL_TRACES_ENDPOINT` and `CLAWBACK_OTEL_HEADERS_FILE` unset and the launcher environment is unchanged. When both are set, the live launcher adds `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_HEADERS` (read from the owner-only mode-600 headers file, never logged; values such as `sentry_key=CHANGE_ME` are redacted from logs), `OTEL_SERVICE_NAME=clawback-openclaw`, a W3C `TRACEPARENT` derived from the launch ID, and `OTEL_RESOURCE_ATTRIBUTES=clawback.launch_id=<launch id>`. Prompt capture is set in the OpenClaw config (`openclaw/diagnostics-otel.example.json`), not here.

On the OpenClaw side, install `@openclaw/diagnostics-otel` into that instance's OpenClaw state dir only (it is not bundled in OpenClaw 2026.12.13), then merge the `plugins` and `diagnostics` block from `openclaw/diagnostics-otel.example.json` into that state dir's `openclaw.json`. A second instance keeps its own `CLAWBACK_INSTANCE` (for example `clawback-sentry`, which changes the Docker labels and therefore its own cleanup scope), env file, systemd unit and Caddy site block; see `deploy/clawback-sentry.env.example`, `deploy/clawback-sentry.service`, `deploy/Caddyfile.sentry-snippet`, and `deploy/deploy.sh` (`CLAWBACK_REMOTE_DIR`, `CLAWBACK_HEALTH_PORT`, `CLAWBACK_SKIP_CONTROL_DB=1`).

Deployment helpers live in `deploy/`: `deploy.sh` (local web build, rsync to `/srv/clawback/current`, remote `make setup-server` (venv with `--copies`), `make control-db-up`, `make migrate`, `make app-image`, restart and health check), `clawback.service` with a dedicated `clawback` user and systemd hardening, `clawback-cleanup.service`/`.timer` (hourly artifact cleanup; reconcile runs only at controller startup, so active runs are never interrupted), `Caddyfile.snippet` (own site block for `clawback.130-210-88-87.sslip.io`), `migrate-demo-data.sh` (copies the local control DB dump and recorded fixtures/manifests/artifacts), and `clawback.env.example` with placeholders only. Append the Caddy snippet without touching the existing `130-210-88-87.sslip.io` site block, validate with `caddy validate`, then reload Caddy. Keep `/etc/clawback/clawback.env` mode 600 and secrets under `/srv/clawback/secrets` owner-only.

Useful operator commands:

```bash
.venv/bin/python -m clawback.cli challenge create
.venv/bin/python -m clawback.cli agent start --challenge <CHALLENGE_ID> --target-hours 24 --operation-key agent-challenge-start-01
.venv/bin/python -m clawback.cli agent inspect --run <RUN_ID>
make reconcile
make clean-artifacts
```

Pytest runs only with explicit approval: `.venv/bin/pytest -q` (Docker and `make build` are required for the real drill tests).

## Architecture and where OpenClaw fits

- **Controller (`clawback/api.py`, `clawback/runs.py`)**: sync FastAPI + psycopg 3 + PostgreSQL 16, bound to `127.0.0.1:8765`. It owns the control store, run state transitions, idempotency, verdict computation, reports and proofs. On the public host, Caddy terminates TLS and reverse-proxies to this loopback port; no new ports are opened.
- **Recovery runtime (`clawback/runtime.py`, `clawback/worker.py`)**: only the controller invokes Docker, always with argument arrays. Each attempt or reconstruction creates a private internal network, a labelled stage volume, a fresh PostgreSQL container, a disposable invoice API and probes over that internal network; no host ports, host networking or Docker socket are exposed. Cleanup is scoped by project/run/attempt labels. A single bounded worker runs one attempt at a time.
- **OpenClaw**: the conversational agent. On the server its exec tool runs in allowlist mode with a single entry: the venv Python with `-m clawback.cli agent <inventory|start|attempt|probe|reconstruct|inspect|finish|report>` and safe argument characters only; everything else is denied. The ClawBack skill at `skills/clawback/SKILL.md` teaches it to use only the narrow agent CLI (`.venv/bin/python -m clawback.cli agent ...`) for inventory, start, inspect, attempt, probe, reconstruct, finish and report. The controller never asks the model to pick a winner from hidden state; it returns typed outcomes and counts only and computes verdicts server-side.
- **Live launcher (`clawback/live.py`)**: the only public mutation, `POST /api/live-challenges` with just `{access_code}`, seals a random challenge through the existing challenge code and starts one in-process worker. The worker runs `openclaw agent --local --json --session-key agent:main:live-<launch id> --timeout 900 --message-file <fixed template>` (a fresh OpenClaw session per launch, so judge runs never share history) with cwd at the repo root, a clean env (PATH, HOME, OpenClaw state dir, ClawBack token-file path), a single fixed message template containing only the new challenge ID, a per-launch operation-key prefix, stdout/stderr to a private log file, and process-group kill on timeout or controller shutdown. A timeout or crash marks the run interrupted through the existing reconcile path.
- **Dashboard (`web/`)**: React/Vite/TypeScript static build served by the controller. Read-only except the live-challenge card. It polls every 2 seconds while a run is active and stops on terminal states.

## Security model

- **Loopback-only controller**: bind host stays `127.0.0.1`. `CLAWBACK_PUBLIC_HOSTNAME` only extends the allowed Host/Origin allow-list for the Caddy-fronted HTTPS hostname. Cross-origin requests, bad Host and bad `Sec-Fetch-Site` are rejected; there is no CORS.
- **Two mutation paths**:
  - Operator/agent endpoints require `X-Clawback-Token` (owner-only file, constant-time compare), and Caddy blocks every non-GET `/api/*` request except `POST /api/live-challenges`, so those endpoints are unreachable from the internet even with a token. The local agent CLI talks to `127.0.0.1` directly.
  - The public live endpoint accepts only `access_code` in the body, rejects extra fields, has a 4 KiB body limit (64 KiB elsewhere), and returns generic errors with stable codes. The access code is stored owner-only (mode 600, 24+ characters), checked with a constant-time compare, and re-read on every request so rewriting the file rotates it without restart. Ten wrong codes from one client hash within an hour lock that client out for the hour.
- **Rate and abuse limits**: controller-wide rate limiter, 3 live launches per salted client-IP hash per hour, 25 live launches per UTC day, one active run at a time. Only salted SHA-256 hashes of client IPs are stored, never raw IPs; `X-Forwarded-For` is trusted only from the 127.0.0.1 Caddy peer. Live runs are disabled unless the access-code file and OpenClaw executable exist.
- **Drill isolation**: per-container memory/CPU/PID limits, `--cap-drop ALL`, `no-new-privileges`, read-only root where the image supports it with tmpfs for writable paths, internal network only, label-scoped cleanup; launching refuses if free disk is under 5 GiB or too many project-labelled containers exist.
- **Secrets and disclosure**: no secrets, raw IPs, internal paths, raw logs or hidden challenge maps in GET responses, logs or reports; redaction scrubs tokens and credentials. Typed check evidence only reaches the model. Pages carry CSP, HSTS, nosniff, no-referrer and minimal Permissions-Policy headers from Caddy, with the `Server` header removed.
- **Synthetic scope**: fixtures are generated, never third-party dumps or real customer data. OpenClaw runs as the unprivileged `clawback` service user with no browser, channels or exposed gateway. The controller stores no payment or customer data.

## Disclosures

- **Model**: live runs use DeepSeek V4.1 Flash through OpenClaw. No fallback models or local model downloads. If model quota is unavailable, live runs pause and the recorded checks remain.
- **OpenClaw**: open-source agent runtime (project-local 2026.12.13 with Node 26.15 for local runs), used for conversational drill execution and the nightly scheduling example. The ClawBack skill is in `skills/clawback/SKILL.md`.
- **Third-party open-source libraries and tools**: Python 3.12, FastAPI, Pydantic, psycopg 3, Uvicorn (backend); React, Vite, TypeScript, Tailwind CSS, Inter font (frontend); PostgreSQL 16 and Docker for disposable recovery environments; Ruff, mypy, pytest for local development checks. Exact versions are pinned in `requirements.lock` and `web/package-lock.json`.
- **Prior work and limits**: this is a new project for the contest. Fixtures and measurements are synthetic and limited in scope; a passing drill shows limited checks succeeded, not full business recovery or a real outage recovery estimate.
