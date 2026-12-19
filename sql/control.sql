-- ClawBack local control store. All identifiers are UUIDs; all timestamps are UTC.

CREATE TABLE IF NOT EXISTS snapshots (
    id uuid PRIMARY KEY,
    scenario text NOT NULL CHECK (scenario IN ('standard', 'clean', 'exhausted')),
    day_index integer NOT NULL CHECK (day_index >= 0),
    label text NOT NULL,
    capture_time timestamptz NOT NULL,
    manifest_path text NOT NULL,
    manifest_digest text NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    dump_path text NOT NULL,
    dump_bytes bigint NOT NULL CHECK (dump_bytes > 0),
    dump_sha256 text NOT NULL CHECK (dump_sha256 ~ '^[0-9a-f]{64}$'),
    documents_dir text NOT NULL,
    invoice_count integer NOT NULL CHECK (invoice_count > 0),
    total_cents bigint NOT NULL CHECK (total_cents >= 0),
    receipt_job_id text NOT NULL,
    receipt_status text NOT NULL CHECK (receipt_status = 'succeeded'),
    receipt_recorded_at timestamptz NOT NULL,
    pg_dump_version text NOT NULL,
    UNIQUE (scenario, day_index)
);

CREATE TABLE IF NOT EXISTS runs (
    id uuid PRIMARY KEY,
    scenario text NOT NULL CHECK (scenario IN ('standard', 'clean', 'exhausted')),
    reference_time timestamptz NOT NULL,
    target_hours integer NOT NULL CHECK (target_hours BETWEEN 1 AND 168),
    status text NOT NULL CHECK (status IN ('queued', 'active', 'verified', 'exhausted', 'inconclusive', 'interrupted')),
    created_at timestamptz NOT NULL,
    started_at timestamptz,
    finished_at timestamptz,
    heartbeat_at timestamptz NOT NULL,
    verdict jsonb,
    artifacts_expired boolean NOT NULL DEFAULT false
);

CREATE UNIQUE INDEX IF NOT EXISTS runs_one_active
    ON runs ((true))
    WHERE status IN ('queued', 'active');

CREATE TABLE IF NOT EXISTS run_snapshots (
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    snapshot_id uuid NOT NULL REFERENCES snapshots(id),
    scenario text NOT NULL CHECK (scenario IN ('standard', 'clean', 'exhausted')),
    day_index integer NOT NULL CHECK (day_index >= 0),
    label text NOT NULL,
    capture_time timestamptz NOT NULL,
    manifest_path text NOT NULL,
    manifest_digest text NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    dump_path text NOT NULL,
    dump_bytes bigint NOT NULL CHECK (dump_bytes > 0),
    dump_sha256 text NOT NULL CHECK (dump_sha256 ~ '^[0-9a-f]{64}$'),
    documents_dir text NOT NULL,
    invoice_count integer NOT NULL CHECK (invoice_count > 0),
    total_cents bigint NOT NULL CHECK (total_cents >= 0),
    receipt_job_id text NOT NULL,
    receipt_status text NOT NULL CHECK (receipt_status = 'succeeded'),
    receipt_recorded_at timestamptz NOT NULL,
    pg_dump_version text NOT NULL,
    PRIMARY KEY (run_id, snapshot_id),
    UNIQUE (run_id, day_index)
);

CREATE TABLE IF NOT EXISTS attempts (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    snapshot_id uuid NOT NULL REFERENCES snapshots(id),
    sequence integer NOT NULL CHECK (sequence > 0),
    retry integer NOT NULL DEFAULT 0 CHECK (retry BETWEEN 0 AND 1),
    phase text NOT NULL CHECK (phase IN ('preflight', 'restore', 'integrity', 'application', 'cleanup', 'done')),
    outcome text CHECK (outcome IN ('passed', 'failed', 'infra_error')),
    error_category text,
    reason_code text NOT NULL CHECK (reason_code IN ('newest_first', 'previous_failed', 'retry_infra_error', 'operator_request')),
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    elapsed_ms integer CHECK (elapsed_ms IS NULL OR elapsed_ms >= 0),
    cleanup_status text NOT NULL DEFAULT 'pending' CHECK (cleanup_status IN ('pending', 'ok', 'failed')),
    UNIQUE (run_id, sequence),
    UNIQUE (run_id, snapshot_id, retry)
);

CREATE TABLE IF NOT EXISTS checks (
    id bigserial PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    attempt_id uuid NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    snapshot_id uuid NOT NULL REFERENCES snapshots(id),
    sequence integer NOT NULL CHECK (sequence > 0),
    phase text NOT NULL CHECK (phase IN ('preflight', 'restore', 'integrity', 'application', 'cleanup')),
    name text NOT NULL,
    expected text NOT NULL,
    observed text NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('pass', 'fail', 'skipped')),
    error_category text,
    finding text,
    recommended_action text,
    UNIQUE (attempt_id, sequence)
);

CREATE TABLE IF NOT EXISTS events (
    id bigserial PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq integer NOT NULL CHECK (seq > 0),
    at timestamptz NOT NULL,
    actor text NOT NULL CHECK (actor IN ('operator', 'agent', 'controller')),
    kind text NOT NULL,
    detail text NOT NULL,
    attempt_id uuid,
    UNIQUE (run_id, seq)
);

CREATE TABLE IF NOT EXISTS operations (
    operation_key text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('create_run', 'create_attempt', 'finish_run')),
    request_hash text NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    run_id uuid,
    status_code integer NOT NULL,
    response_body jsonb NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS controller_state (
    id integer PRIMARY KEY CHECK (id = 1),
    cleanup_blocked boolean NOT NULL DEFAULT false,
    cleanup_blocked_reason text,
    cleanup_blocked_at timestamptz,
    updated_at timestamptz NOT NULL
);

INSERT INTO controller_state (id, cleanup_blocked, updated_at)
VALUES (1, false, now())
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS proofs (
    run_id uuid PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    attempt_id uuid NOT NULL REFERENCES attempts(id),
    snapshot_id uuid NOT NULL REFERENCES snapshots(id),
    invoice_id uuid NOT NULL,
    filename text NOT NULL,
    storage_path text NOT NULL,
    byte_size integer NOT NULL CHECK (byte_size > 0),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    captured_at timestamptz NOT NULL,
    expired boolean NOT NULL DEFAULT false
);

-- Additive blind-challenge extension. Repeatable on existing control stores; no data is dropped.

CREATE TABLE IF NOT EXISTS challenges (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL,
    mode text NOT NULL CHECK (mode IN ('random', 'custom')),
    seed text,
    salt text NOT NULL,
    commitment text NOT NULL CHECK (commitment ~ '^[0-9a-f]{64}$'),
    sealed_plan jsonb NOT NULL,
    source_scenario text NOT NULL DEFAULT 'clean' CHECK (source_scenario = 'clean'),
    revealed_at timestamptz,
    operation_key text
);

ALTER TABLE runs ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'scenario';
ALTER TABLE runs ADD COLUMN IF NOT EXISTS challenge_id uuid REFERENCES challenges(id);
CREATE UNIQUE INDEX IF NOT EXISTS runs_challenge_unique
    ON runs (challenge_id)
    WHERE challenge_id IS NOT NULL;

ALTER TABLE attempts ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'base';
ALTER TABLE attempts ADD COLUMN IF NOT EXISTS database_valid boolean;
ALTER TABLE attempts ADD COLUMN IF NOT EXISTS base_attempt_id uuid;
ALTER TABLE attempts DROP CONSTRAINT IF EXISTS attempts_run_id_snapshot_id_retry_key;
CREATE UNIQUE INDEX IF NOT EXISTS attempts_base_snapshot_retry
    ON attempts (run_id, snapshot_id, retry)
    WHERE kind = 'base';

ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_status_check;
ALTER TABLE runs ADD CONSTRAINT runs_status_check
    CHECK (status IN ('queued', 'active', 'verified', 'exhausted', 'inconclusive', 'interrupted', 'incomplete'));

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'runs_mode_check') THEN
        ALTER TABLE runs ADD CONSTRAINT runs_mode_check CHECK (mode IN ('scenario', 'challenge'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'attempts_kind_check') THEN
        ALTER TABLE attempts ADD CONSTRAINT attempts_kind_check CHECK (kind IN ('base', 'reconstruction'));
    END IF;
END $$;

ALTER TABLE operations DROP CONSTRAINT IF EXISTS operations_kind_check;
ALTER TABLE operations ADD CONSTRAINT operations_kind_check
    CHECK (kind IN ('create_run', 'create_attempt', 'finish_run', 'create_challenge', 'create_probe',
                    'create_reconstruction'));

CREATE TABLE IF NOT EXISTS challenge_faults (
    id bigserial PRIMARY KEY,
    challenge_id uuid NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
    day_index integer NOT NULL CHECK (day_index BETWEEN 0 AND 6),
    snapshot_id uuid NOT NULL,
    fault_key text NOT NULL,
    invoice_id uuid,
    filename text,
    fault_type text NOT NULL CHECK (fault_type IN ('missing_document', 'altered_document', 'damaged_dump')),
    created_at timestamptz NOT NULL,
    UNIQUE (challenge_id, day_index, fault_key)
);

CREATE TABLE IF NOT EXISTS challenge_actions (
    id bigserial PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq integer NOT NULL CHECK (seq > 0),
    at timestamptz NOT NULL,
    actor text NOT NULL CHECK (actor IN ('operator', 'agent', 'controller')),
    action text NOT NULL,
    detail jsonb NOT NULL,
    UNIQUE (run_id, seq)
);

CREATE TABLE IF NOT EXISTS probes (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    sequence integer NOT NULL CHECK (sequence > 0),
    base_snapshot_id uuid NOT NULL,
    donor_snapshot_id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    filename text NOT NULL,
    reason_code text NOT NULL,
    requested_at timestamptz NOT NULL,
    outcome text NOT NULL CHECK (outcome IN (
        'valid', 'missing', 'document_size_mismatch', 'document_digest_mismatch',
        'identity_mismatch', 'unsafe'
    )),
    expected_size integer,
    expected_sha256 text,
    observed_size integer,
    observed_sha256 text,
    finding text NOT NULL,
    UNIQUE (run_id, sequence),
    UNIQUE (run_id, base_snapshot_id, donor_snapshot_id, invoice_id)
);

CREATE TABLE IF NOT EXISTS reconstructions (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    attempt_id uuid NOT NULL UNIQUE REFERENCES attempts(id) ON DELETE CASCADE,
    base_snapshot_id uuid NOT NULL,
    base_attempt_id uuid NOT NULL,
    reason_code text NOT NULL,
    created_at timestamptz NOT NULL,
    finished_at timestamptz,
    elapsed_ms integer CHECK (elapsed_ms IS NULL OR elapsed_ms >= 0),
    outcome text CHECK (outcome IN ('passed', 'failed', 'infra_error')),
    error_category text,
    cleanup_status text NOT NULL DEFAULT 'pending' CHECK (cleanup_status IN ('pending', 'ok', 'failed')),
    mapping jsonb NOT NULL,
    base_document_count integer,
    base_documents_verified integer,
    recovered_documents_verified integer
);

CREATE TABLE IF NOT EXISTS reconstruction_files (
    id bigserial PRIMARY KEY,
    reconstruction_id uuid NOT NULL REFERENCES reconstructions(id) ON DELETE CASCADE,
    base_snapshot_id uuid NOT NULL,
    donor_snapshot_id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    filename text NOT NULL,
    expected_size integer NOT NULL,
    expected_sha256 text NOT NULL,
    observed_sha256 text NOT NULL,
    probe_id uuid NOT NULL REFERENCES probes(id),
    verified boolean NOT NULL DEFAULT false,
    downloaded boolean NOT NULL DEFAULT false,
    download_status integer,
    downloaded_size integer,
    downloaded_sha256 text,
    UNIQUE (reconstruction_id, invoice_id)
);

-- Public live-challenge launch audit. Only salted hashes of client IPs are stored, never raw IPs.
CREATE TABLE IF NOT EXISTS live_launches (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL,
    client_ip_hash text NOT NULL CHECK (client_ip_hash ~ '^[0-9a-f]{64}$'),
    challenge_id uuid REFERENCES challenges(id) ON DELETE SET NULL,
    run_id uuid REFERENCES runs(id) ON DELETE SET NULL,
    status text NOT NULL CHECK (status IN (
        'starting', 'running', 'completed', 'failed', 'interrupted', 'rejected_code'
    )),
    finished_at timestamptz
);

CREATE INDEX IF NOT EXISTS live_launches_ip_created
    ON live_launches (client_ip_hash, created_at DESC);

CREATE INDEX IF NOT EXISTS live_launches_created
    ON live_launches (created_at DESC);
