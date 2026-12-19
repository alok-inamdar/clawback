# ClawBack — can we recover yesterday’s invoices?

Decision brief • December 16, 2026 • Proposed implementation, awaiting approval

Build a local disaster recovery drill for a small SaaS team. A founder asks OpenClaw whether customers could retrieve their invoices after losing the primary database and document store. The answer must identify the newest verified snapshot, show exactly what failed in newer ones, and quantify the gap. A successful database restore alone cannot answer the question.

## Competition and scope

Enter Workshop Wonders. For a legal resident of India, the main track ($1,000 in Requesty credits) and Best Overall (additional $2,000) are available subject to general eligibility. India is outside NVIDIA’s award list. Skip sponsor opt-in and the survey for this profile. Docker provides the local recovery environment. Docker is the only recovery sandbox in scope.

- [Contest-specific rules](https://dev.to/page/openclaw-2026-12-16-contest-rules) and [general eligibility](https://dev.to/page/official-hackathon-rules)
- [Challenge, template and FAQ](https://dev.to/challenges/openclaw-2026-12-16)
- Deadline December 23, 2026 at 11:59 PM PST, December 24 at 1:29 PM IST. Aim for December 22. One new project, one entry, one main track. Use English for prize judging.
- Required product path covers one synthetic tenant, PostgreSQL, invoice files, one local dashboard, one OpenClaw skill, interactive and nightly execution, and a report in the current OpenClaw session. No external messaging, hosted dashboard, real customer records, live restoration, repair writes, multi-tenancy, billing or arbitrary backup uploads.

## What the judge can verify

Start with seven green backup job receipts. Display backup creation and restore verification separately. Select a fixed fixture clock and label it clearly. With the newest snapshot at day 0 and a 24-hour recovery point target, omit one PDF from day 0, replace one PDF with different bytes on day −1 and leave day −2 intact. All seven database dumps must actually restore in the standard scenario. Preserve every original manifest. The first two attempts should fail different checks. Day −2 should pass, leaving a 48-hour gap, 24 hours beyond target. Mark older untested snapshots as untested. Never report that gap as confirmed data loss.

The final proof is a working invoice download from the recovered application. Let the judge choose a second scenario where the newest snapshot passes, or one with no valid snapshot. The agent’s activity and evidence must change. Record actual elapsed times and attempts. Compare manual and agent-assisted operator steps on the same fixtures before claiming savings.

## Local prerequisites and decisions

- Observed on the target Mac (arm64) — Docker Engine 29.8.2 responds, Compose v5.5.1, Python 3.12, Node 22.22 and psql available. OpenClaw was absent from PATH. Confirm supported Node version for the selected OpenClaw release, available memory, disk and model tool support before installation. No GPU requirement for the application.
- For live drills OpenClaw uses DeepSeek V4.1 Flash. Confirm the model appears in OpenClaw's provider catalog and verify tool calling during acceptance. Keep credentials outside the project.
- The model provider is a paid subscription. Reuse only the existing entitlement with approval. No new purchase, paid overage, alternate provider or local model download. If unavailable, report the runtime blocker. OpenClaw itself is free and open source.
- Use local Python 3.12, FastAPI, Pydantic, psycopg 3 and PostgreSQL 16. Pair pg_dump and pg_restore with the server major version. React, Vite, TypeScript and Tailwind build static assets served by FastAPI. Keep one Python environment and one npm lockfile. Pin compatible versions after resolving for arm64. Use existing Docker for disposable work only.
- Local-only design. Bind the controller to loopback. Require a private random token for agent mutations, stored outside the repo with owner-only access. The dashboard is read-only. Restrict Host and Origin, no cross-origin access, rate-limit requests and suppress request credentials in logs. No browser-visible secrets. Reject unrecognized IDs, paths, URLs and extra fields.
- The owner starts the controller explicitly. No background service registration, Git initialization, commit, deployment, publication or automatic submission. Plan for a cold start with network access to fetch dependencies and images, and continued connectivity for model inference. Keep database and document processing local.

## Architecture and trust boundaries

1. Fixture builder creates a small invoicing schema with synthetic customers, invoices and document references. Each day adds invoices. Create deterministic PDF bytes and a trusted reference manifest from source records before introducing faults. Include UTC capture time, counts, integer-cent totals, file sizes, SHA-256 values, known invoice ID and dump digest. Store manifests separately from candidate files. Persist receipts only after pg_dump succeeds. The fixture generator owns a separate disposable source database.
2. OpenClaw owns the conversation and drill decisions. Its skill invokes a narrow local CLI for inventory, start, attempt, inspect, finish and report. Each command returns versioned compact JSON. The agent chooses the next candidate using evidence, explains the failed check, handles transient retries and delivers the result. A single attempt checks one snapshot only. No hidden backend loop chooses the winner. Treat all data as untrusted. Send typed outcomes and counts to the model, never SQL, documents, raw logs or credentials.
3. A trusted local FastAPI process owns the PostgreSQL control store and a single bounded worker. Only this process may invoke fixed Docker operations. Use argument arrays and validated inventory IDs. Never expose the Docker socket to a model, restored app or database. Docker access is privileged. Run only generated fixtures, never third-party dumps. The CLI capability boundary assumes a trusted local operator and restricted agent tools. Verify the selected OpenClaw version can restrict execution before claiming isolation.
4. Per attempt create a labelled private internal Docker network, a fresh PostgreSQL instance and a disposable invoice API. No published recovery ports, host networking, production credentials or shared control database. Stage selected files read-only. Restrict privileges, CPU, memory, process count and duration. Restore into an empty database with a non-superuser owner, no source ownership or grants, and exit on error. The app uses a read-only role. Run HTTP probes inside the recovery network. Wait for PostgreSQL over TCP loopback (`pg_isready -h 127.0.0.1`) rather than the temporary init-phase Unix socket. Copy out only validated evidence and one verified synthetic PDF for dashboard playback. Label that PDF as a captured artifact after teardown.
5. Clean up only resources bearing matching project, run and attempt labels in a finally block. Remove matched containers with `docker rm -f -v` so anonymous PostgreSQL PGDATA volumes are deleted with their owning container; never remove unlabeled or foreign resources. On restart reconcile interrupted runs and stale resources, including stale labelled fixture containers and their anonymous volumes. Record cleanup failures and block further attempts until safe. Never use global prune. Refuse to run if Docker or isolation prerequisites fail.

## Data, API and decision rules

Store UUIDs and UTC times. Use SQL migrations with constraints and parameterized queries. Inventory is immutable per drill. Tables comprise snapshots (capture, manifest digest, receipt), runs (scenario, reference clock, target, status, heartbeat, verdict), attempts (snapshot, sequence, retry, timing, error category, cleanup), checks (expected, observed, outcome), and events (ordered run sequence, actor, kind, sanitized detail). Enforce one active drill locally and unique operation keys for replay. Keep generated artifacts under a private run directory. Delete only expired project-owned artifacts after seven days, keeping summaries with an expired marker.

| Controller operation | Contract |
|---|---|
| GET /api/health and /api/snapshots | Readiness and safe inventory metadata |
| POST /api/runs | Scenario enum, operation key and target hours. Freeze inventory and return run ID |
| POST /api/runs/{id}/attempts | Candidate ID, operation key and bounded reason code. Return 202 and attempt ID |
| GET /api/runs and /api/runs/{id} | History, current checks, ordered events and permitted next decisions |
| POST /api/runs/{id}/finish | Verify evidence and compute verdict server-side. Reject unsupported success claims |
| GET /api/runs/{id}/report and /api/runs/{id}/proof | Structured report and verified PDF attachment scoped to that run |

Use 404 for unknown IDs, 409 for competing or invalid transitions, 422 for malformed input and 429 for excess calls. A repeated operation key with the same inputs returns the original result. Reject conflicting reuse. Dashboard polls active runs every two seconds and stops on terminal states. No public start endpoint without authentication.

- Run transitions from queued to active to verified, exhausted, inconclusive or interrupted. Attempts progress through preflight, restore, integrity, application probe and cleanup. Persist each transition before returning it. Use monotonic elapsed timing. Set initial limits of 120 seconds per attempt and 15 minutes per drill. Revisit after measurement.
- Before restore verify dump checksum and fixture containment. Check expected tables, nonzero customer and invoice counts, exact totals, foreign keys and document mapping. For every expected PDF check presence, length and digest. Exercise invoice listing and a known invoice download over HTTP. Validate response bytes against the independent manifest. No pass when required evidence is missing.
- For deterministic data failures, OpenClaw requests the next older candidate. For infrastructure errors allow one retry in a fresh environment. On repeated infrastructure failure stop inconclusive. Never label an unreachable Docker daemon as a broken backup. Exhaustion requires failures for every candidate. Guard against skipped newer snapshots, duplicate attempts, overlapping runs and unlimited retries. Recover abandoned sessions from persisted state or explicitly mark interruption.
- Compute recovery point age from reference time minus verified capture time. Compare with the target separately from verification. Report measured attempt time and whole drill time separately from a real outage recovery estimate. Calculate invoices absent from the recovered snapshot using reference IDs. When none passes, leave age and missing invoice count unknown. Show the failing check and a suggested human action for every finding. Never promise full business recovery from limited checks.
- Nightly mode uses the approved OpenClaw scheduler at 02:00 in an explicitly selected zone. Supply a disabled example only. Report to the existing session. On missed or overlapping runs expose stale status. A sleeping laptop cannot guarantee scheduled execution.

## Dashboard and demo

Lead with “Can customers download their invoices?” Show the verified capture time, recovery target and measured gap above the fold. Separate the seven job receipts from verification badges. Include a chronological activity feed, selected attempt evidence with expected and observed values, a proof download and a concise action list. Support narrow screens, keyboard access, text status alongside color, readable focus and reduced motion. Include loading, stale, empty, interrupted, unreachable and exhausted states. Never show seeded progress or fabricated measurements as live.

Record a 90–120 second walkthrough using the actual running system. Show green receipts, the OpenClaw prompt, two distinct failures, the agent’s next choices, and the recovered PDF. Close with the measured gap and a manual remediation recommendation. Label time cuts and synthetic data. Show a clean scenario briefly to establish that the result changes. Keep the DEV post in English, use the official template and #openclawchallenge, explain reproduction, credit AI/model, dependencies and prior work, and include the required video. Public source is encouraged. Recording, publication and sharing require separate instructions.

## File inventory

All paths relative to this folder. Each grouped name denotes a separate file. No generated runtime data, environment files or secrets in source.

| Files | Responsibility |
|---|---|
| IMPLEMENTATION.md | Durable project plan requested by owner |
| AGENTS.md, .gitignore, .dockerignore | Adapt local template and exclude scratch plans, artifacts, credentials and build output |
| pyproject.toml, requirements.lock | Python runtime, quality tools and exact resolved packages |
| compose.yaml, Dockerfile, Makefile | Local control database, disposable app image and explicit setup, seed, build, serve and cleanup targets |
| sql/control.sql, sql/invoices.sql | Versioned control schema and fixture-only invoicing schema |
| clawback/__init__.py, clawback/config.py, clawback/contracts.py | Package, bounded settings, typed requests and evidence |
| clawback/store.py, clawback/runs.py | Transactions, idempotency, state guards, verdict and timing |
| clawback/fixtures.py, clawback/invoice_app.py | Generate scenarios, real dumps and PDFs, serve disposable invoice reads |
| clawback/runtime.py, clawback/checks.py, clawback/worker.py | Docker lifecycle, integrity and HTTP probes, single-attempt work and reconciliation |
| clawback/api.py, clawback/cli.py | Local API, static delivery, narrow agent commands and redaction |
| skills/clawback/SKILL.md, openclaw/schedule.example.json | Evidence-driven agent instructions and opt-in nightly configuration matched to installed version |
| web/package.json, web/package-lock.json, web/tsconfig.json, web/vite.config.ts | Frontend dependency lock, build, Tailwind and type configuration |
| web/index.html, web/src/main.tsx, web/src/api.ts, web/src/App.tsx, web/src/styles.css | Accessible dashboard, typed API, polling, evidence and responsive presentation |
| tests/conftest.py | Isolated Docker-only disposable test database fixture (no external DSN), fixture factories and scoped teardown with anonymous-volume removal |
| Test files below | Only the cases listed below |

## Named test scope

- tests/test_fixtures.py — test_manifest_precedes_faults, test_seven_receipts, test_clean_and_exhausted_scenarios
- tests/test_checks.py — test_rejects_altered_dump, test_missing_pdf, test_same_size_wrong_digest, test_wrong_invoice_total, test_orphan_reference, test_download_mismatch, test_missing_evidence
- tests/test_runs.py — test_latest_pass_stops, test_rejects_skipped_candidate, test_retry_once_then_inconclusive, test_exhaustion_has_no_age, test_verified_but_outside_target, test_overlap_rejected, test_replay_is_idempotent, test_interruption_reconciled
- tests/test_api.py — test_mutation_requires_token, test_rejects_foreign_origin, test_rejects_path_input, test_proof_scoped_to_run, test_reports_redact_secrets, test_rate_limit
- tests/test_cli.py — test_json_contract, test_agent_resumes_run, test_rejects_arbitrary_command
- tests/test_runtime.py — test_scoped_cleanup_on_timeout, test_cleanup_failure_blocks_retry, test_no_host_ports_or_socket
- tests/test_drill.py — test_real_postgres_fallback_and_pdf, test_clean_first_attempt, test_no_recoverable_snapshot, test_docker_unavailable_is_inconclusive
- Manual acceptance after test approval — live OpenClaw selects next candidate from tool output, dashboard reflects true states on desktop and mobile, keyboard access works, repeated run changes outcome with fixture selection, no leftover recovery resources. Verify the scheduling example without enabling a recurring job.

## Delivery checklist and review gates

- [x] Check contest eligibility, local prerequisites and target directory.
- [x] Approve plan, OpenClaw integration and use of the existing model subscription for runtime. Confirmed: OpenClaw 2026.12.13 requires Node >=24.16 <25 or >=26.1; installed Node v26.15.0 and OpenClaw 2026.12.13 project-locally under `.tools/` (no global config). Runtime model is DeepSeek V4.1 Flash only. Python 3.12.6 venv, FastAPI 0.168.1, Pydantic 2.14.4, psycopg 3.3.10, uvicorn 0.58.0; React 19.3.1, Vite 8.4.4, TypeScript 5.9.3, Tailwind 4.3.5; PostgreSQL 16 local tools 16.14; Docker Engine 29.8.2 / Compose 5.5.1. Versions resolved in `requirements.lock` and `web/package-lock.json`; Dockerfile psycopg pinned to 3.3.10.
- [x] Dec 16–17 — establish dependency versions, recovery isolation, control schema, fixtures and invoice application (implemented; live Docker verification awaits approval).
- [x] Dec 18 — implement one real restoration, file checks, application proof and cleanup (implemented in `runtime.py`, `worker.py`, `invoice_app.py`; live Docker tests await approval).
- [x] Dec 19 — implement persistence, API, retry rules and OpenClaw decisions (implemented; `skills/clawback/SKILL.md` and narrow agent CLI).
- [x] Dec 20 — implement dashboard, report and opt-in nightly example (implemented; disabled `openclaw/schedule.example.json` matched to 2026.12.13).
- [x] Dec 21 — finish named tests, review actual diff and run local lint, typecheck and build. Use Ruff, mypy, TypeScript noEmit and Vite build. (Named tests written; review corrections applied: Docker-only test DB, scoped `rm -f -v` for fixture/runtime/test teardown, TCP `pg_isready`; Ruff, mypy, TypeScript noEmit and Vite build pass. Owner approved pytest: fixed create-run snapshot key (`snapshots.id`), operator CLI unsupported-command exit code 2, isolation scan scoped to `docker run`/`create` so `pg_isready -p` is not rejected, password validation compatible with test fixtures, and probe uses container WORKDIR path. Full suite `34 passed`, no skips, including real Docker drills; no leftover labelled Docker resources; Ruff, mypy and TypeScript typecheck pass.)
- [x] Owner approved the suite. Independent verification passed all 34 tests in 107.70 seconds with one Starlette TestClient deprecation warning. The dashboard and invoice image built successfully.
- [x] Approved launch and live OpenClaw verification with DeepSeek V4.1 Flash. Standard recovered day −2, clean recovered day 0, exhausted failed all seven. Two PDFs matched checksums and exhausted had no proof. All nine layout combinations fit at 320, 390 and 1280 px after rebuilding. Selecting attempt 2 updates evidence.
- [ ] Keyboard-only selection remains unconfirmed in the embedded browser. Focus reached the selector but simulated keys did not change the selected index.
- [ ] Dec 22 — capture real timing and judge walkthrough if requested. Review submission disclosures and remove private data. Leave publication to explicit authorization.
- [ ] Dec 23 — reserve for issues. Keep durable plan, remove scratch checklist after verification.

Release gate: a real OpenClaw session must drive the clean, fallback and exhausted cases. A scripted CLI demonstration alone leaves the integration unverified. If time is short, prioritize the real restore, visible evidence and agent decisions over visual polish. Document any unmet acceptance criterion.

## Blind challenge reconstruction upgrade (Dec 17, 2026)

Additive upgrade scoped by `PLAN-clawback-reconstruction.md`. Existing scenarios, original fixtures/manifests, three scenario flows, API defaults, auth/token rules, single-active-run guard, retry rules, cleanup/retention and the live OpenClaw runtime settings remain unchanged. No new dependencies, providers, CI, deployment or model changes.

### Scope and trust model

- The operator creates a sealed challenge from the seven pristine `clean` snapshots. A private run-scoped copy is built when the openclaw agent starts a run with the public challenge ID; originals, source manifests and earlier runs are never mutated.
- Default random challenges independently damage every day with missing or altered PDF bytes. Each seed chooses an existing day-0 invoice matching across all seven manifests as an anchor and a variable second day-0 invoice with at least two matching older donor days, keeping newest unique invoices intact. Every older day faults one target—days naturally missing the second fault the anchor—so all seven days fail and both day-0 targets have non-empty disjoint donor sets requiring at least two donor days; no single older day can supply both missing files. Feasibility is checked from actual manifest intersections and hashes before writes.
- The public view shows only the challenge ID, salted SHA-256 commitment (`sha256(canonical_json({salt, payload}))` over inventory + canonical faults), mode, status and timestamps. Seed, salt and fault plan are stored in the control store and revealed only after a terminal verdict; the dashboard is read-only.
- Operator custom faults use `DAY:DOCUMENT:FAULT_TYPE` (repeatable `--fault`): `missing_document` and `altered_document` require an existing synthetic invoice in that day's manifest (invoice number or `INV-...pdf`), `damaged_dump` requires document `database`. Inputs are bounded (days 0–6, 1–64 faults, no duplicates/conflicts, bounded seed/operation key) and rejected before writes. A custom case may be impossible (for example missing the unique newest PDF); the controller never fabricates a donor or file.

### Commands (exact examples)

Controller must be running (`make serve`) with token file configured; `make seed` must have created the clean snapshots.

Random damage, hidden seed (default):

```bash
.venv/bin/python -m clawback.cli challenge create
```

Reproducible challenge seed (same seed replays the same faults and commitment):

```bash
.venv/bin/python -m clawback.cli challenge create --seed demo-seed-2026
```

Validated surprise custom case (unique newest PDF lost and damaged database on day -2):

```bash
.venv/bin/python -m clawback.cli challenge create \
  --fault 0:INV-2026-0008:missing_document \
  --fault 2:database:damaged_dump
```

Inspect/reveal public challenge metadata. `reveal` fails with `challenge_not_revealed` until the run is terminal:

```bash
.venv/bin/python -m clawback.cli challenge show --id <CHALLENGE_ID>
.venv/bin/python -m clawback.cli challenge reveal --id <CHALLENGE_ID>
```

OpenClaw joins only by the public challenge ID (do not pass a scenario):

```bash
.venv/bin/python -m clawback.cli agent start --challenge <CHALLENGE_ID> --target-hours 24 --operation-key agent-challenge-start-01
.venv/bin/python -m clawback.cli agent inspect --run <RUN_ID>
```

Agent chooses a base, probes donor documents against that target reference, and submits a mapped reconstruction only after observed valid probes:

```bash
.venv/bin/python -m clawback.cli agent attempt --run <RUN_ID> --candidate <BASE_SNAPSHOT_ID> --reason-code newest_first --operation-key agent-base-01
.venv/bin/python -m clawback.cli agent probe --run <RUN_ID> --base <BASE_SNAPSHOT_ID> --donor <DONOR_SNAPSHOT_ID> --invoice <INVOICE_ID> --reason-code locate_donor_copy --operation-key agent-probe-01
.venv/bin/python -m clawback.cli agent reconstruct --run <RUN_ID> --base <BASE_SNAPSHOT_ID> \
  --map <INVOICE_ID_1>=<DONOR_SNAPSHOT_ID_1> --map <INVOICE_ID_2>=<DONOR_SNAPSHOT_ID_2> \
  --reason-code repair_missing_document --operation-key agent-reconstruct-01
.venv/bin/python -m clawback.cli agent finish --run <RUN_ID> --operation-key agent-finish-01 --claim incomplete
.venv/bin/python -m clawback.cli agent report --run <RUN_ID>
```

### Decisions, evidence and verdict rules

- Challenge state lives in additive, repeatable tables (`challenges`, `challenge_faults`, `challenge_actions`, `probes`, `reconstructions`, `reconstruction_files`) plus additive columns on `runs` (`mode`, `challenge_id`) and `attempts` (`kind`, `database_valid`, `base_attempt_id`). Existing rows migrate to `mode='scenario'`, `kind='base'`; no data is dropped. Existing run status/schema limits are widened only to add `incomplete` and operation kinds `create_challenge`, `create_probe`, `create_reconstruction`.
- Base attempts use real Docker isolation. A failed base with `database_valid=true` is eligible for file reconstruction; a damaged database (`damaged_dump` / database failure) has `database_valid=false` and must be replaced by another base attempt, never silently substituted.
- Probes compare actual donor bytes to the target reference manifest invoice identity, filename, byte length and SHA-256—not just the donor's own manifest. Mapping submission requires observed `valid` probe evidence for the exact base+donor+invoice tuple and revalidates actual bytes again; tampering, symlinks, path escapes, duplicates, cross-run evidence, corrupted manifests, wrong versions and unbounded/excess actions are rejected before writes. Limits: 64 probes/run, 3 reconstructions/run, one base attempt per snapshot plus one infrastructure retry, 120s attempt, 120s reconstruction, 5s probe timeout, 15-minute drill deadline.
- Reconstruction restores the base database again in fresh Docker isolation with staged base surviving files + validated donor bytes; existing database checks, every target PDF presence/length/SHA-256, known invoice download, and actual application download of every repaired invoice are required. A real repaired PDF is captured as the downloadable proof only when the reconstruction passes; provenance records target base, donor day per file, probe evidence, digests, verified/download flags, before/after counts, timings, cleanup and error category.
- Verdicts require complete persisted evidence and keep original vs reconstructed success separate (`recovery_basis`, `original_backup_verified`, `reconstructed_backup_verified`, `recovery` provenance). A composite reconstruction never marks the original base snapshot green in inventory. Reference invoice gaps/missing IDs, recovery age and target comparison are computed separately; older-base composites report reference gaps. Exhaustion requires deterministic base failure coverage for every snapshot; an eligible failed base with unresolved document evidence yields `incomplete` with `unresolved_documents`/`unresolved_invoice_ids` and no proof when no donor matches. Infrastructure failures stay `infra_error`/`inconclusive`, not broken backups.
- Terminal finish (or interruption reconciliation) marks the challenge revealed; detail/report include the commitment verification and a comparison of injected faults (sealed inputs) vs observed actual attempt/detection/repair evidence. Copies, scoped Docker resources, staging dirs and expired proof artifacts are cleaned; sources are preserved.

### Limits and verification status

- Blindness here means withheld from agent tool outputs and dashboard views until verdict, not protection from a malicious host operator with database/filesystem access. Tests and fixtures are synthetic; measurements are local synthetic timings, not outage recovery estimates. No arbitrary corruption diagnosis or full business recovery is promised.
- Docker commands that carry an attempt/reconstruction deadline now use the remaining 120s attempt/reconstruction deadline when no shorter explicit timeout applies; explicit readiness/probe/cleanup timeouts are unchanged. This fixes a premature 25s command cap that could misclassify a slow but valid restore as `attempt_timeout` under host load.
- Scoped cleanup no longer gates on a hard 8s `docker info` preflight, which could time out under host load and strand labelled containers/network/volume after an otherwise passing reconstruction. `cleanup_scope` and `cleanup_orphans` now use one bounded budget (`cleanup_timeout_seconds * 2`, each command capped by remaining time) with up to three idempotent scoped passes on transient timeout/failure; exact project+run+attempt labels, identifier validation, `rm -f -v`, leftover verification and no-prune rules are unchanged.
- Static verification: Ruff (`clawback`, `tests`), mypy (`clawback`), `npm --prefix web run typecheck` and Vite build (`web/dist`) pass. Pytest suite (existing 34 + new named challenge/reconstruction/drill tests) was not run in the Dec 17 live-upgrade session; live validation used the running controller and actual local OpenClaw runtime.
- Post-cleanup-fix verification (Dec 17, 2026): targeted `tests/test_runtime.py` (3 passed) and `tests/test_drill.py::test_real_blind_reconstruction_with_two_donors` (passed) plus the full approved suite passed 55/55 in 213.83s under host load with no labelled leftovers; local controller reloaded while idle preserving all seven run history entries.
- Live validation (Dec 17, 2026; project-local OpenClaw 2026.12.13, DeepSeek V4.1 Flash, existing login store via environment only, fresh agent sessions given only challenge ID and day-0 recovery goal):
  - Random challenge `92fbad6a-af49-4a06-aed7-07177350c18d` (run `a5266a00-9a02-47c3-b81a-83ab0b41de09`): `verified` via composite reconstruction; base day 0 database valid with 6/8 documents; donors day -4 (`INV-2026-0001.pdf`) and day -1 (`INV-2026-0004.pdf`); 8/8 after; repaired downloads HTTP 200; proof SHA-256 `e4c3e5d26172e436e34927ef9d0c14e4ba05b6f66493930f06dde220c65aa4f2`; commitment verified; cleanup ok.
  - Custom challenge `131cc593-3131-4228-9f83-119b6673111b` (`--fault 0:INV-2026-0008:missing_document`, run `167109e9-35f6-4402-9808-f28c39b6c247`): `inconclusive` due the premature 25s command cap under host load (preserved in history); exposed the timeout blocker above.
  - Revalidation after fix — random challenge `2995d047-27f8-440b-9399-021b4994980f` (run `e1b1bc64-fc71-4b6f-9466-c9503680347c`): `verified` via composite reconstruction; base day 0 database valid with 6/8 documents; donors day -1 (`INV-2026-0001.pdf`) and day -6 (`INV-2026-0002.pdf`); 8/8 after; repaired downloads HTTP 200; proof SHA-256 `fc1c09d874f6f54865b4f4a0f0fe34f0fa8721a07935f1f177c621d49d0b43e9`; commitment verified; cleanup ok.
  - Revalidation after fix — custom challenge `9a41dab7-d504-4f74-b9a1-e2b3aabba5dc` (run `38f18b8a-6dcd-4fc0-b2e3-7517fed9d27b`): honest `incomplete`; day 0 base failed `missing_document` for `INV-2026-0008.pdf` with valid database; all six older donors probed `missing`; no reconstruction; no proof (`404 proof_not_available`); commitment verified; cleanup ok.
  - Existing three scenario runs, fixtures and history preserved through additive migration; private pre-migration DB backup at `~/.local/state/clawback/backups/clawback-control-20261217T155523Z.dump`. Evidence directory: `~/.local/state/clawback/validation-20261217`.

### Demo story (judge walkthrough)

1. Run `challenge create --seed <demo>`; show public challenge ID and 64-hex salted commitment; no seed/salt/fault plan visible.
2. Ask OpenClaw (skill loads from `skills/clawback/SKILL.md`) to join by ID; dashboard follows the new run from idle, shows seven green backup receipts, commitment and bounded choices (without overriding manually selected history).
3. OpenClaw chooses day 0; base attempt fails document checks with database valid; dashboard shows per-day findings and failed evidence.
4. OpenClaw probes two affected shared documents across older days; sees valid surviving matching copies on separate donor days and invalid/missing/wrong-content on others; submits a two-donor mapping.
5. Reconstruction restores the base database again with donor files; dashboard shows before/after counts (for example 6 of 8 -> 8 of 8), donor provenance, verified downloads and proof link; composite success is distinct from the still-failed original snapshot.
6. Finish reveals commitment-verified seed/salt/faults and comparison of injected faults vs observed results.
7. Repeat with a custom unique newest PDF lost (`--fault 0:INV-2026-0008:missing_document`); OpenClaw probes older days, finds no donor, finishes honest `incomplete`, shows unresolved document evidence and no proof—no invented file.
