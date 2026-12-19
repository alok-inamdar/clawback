export type Scenario = "standard" | "clean" | "exhausted";
export type RunMode = "scenario" | "challenge";
export type RunStatus =
  | "queued"
  | "active"
  | "verified"
  | "exhausted"
  | "inconclusive"
  | "interrupted"
  | "incomplete";
export type AttemptOutcome = "passed" | "failed" | "infra_error";
export type CheckOutcome = "pass" | "fail" | "skipped";
export type RecoveryBasis = "original" | "reconstructed" | null;
export type FaultType = "missing_document" | "altered_document" | "damaged_dump";
export type ProbeOutcome =
  | "valid"
  | "missing"
  | "document_size_mismatch"
  | "document_digest_mismatch"
  | "identity_mismatch"
  | "unsafe";

export interface SnapshotDocument {
  invoice_id: string;
  invoice_number: string;
  filename: string;
}

export interface Receipt {
  job_id: string;
  status: "succeeded";
  recorded_at: string;
  pg_dump_version: string;
  dump_bytes: number;
}

export interface Verification {
  state: "untested" | "running" | "passed" | "failed" | "infra_error" | "cleanup_failed";
  attempt_id: string | null;
  error_category: string | null;
  retry?: number;
  cleanup_blocked?: boolean;
}

export interface Snapshot {
  id: string;
  label: string;
  day_index: number;
  capture_time: string;
  receipt: Receipt;
  verification: Verification;
  documents?: SnapshotDocument[];
}

export interface SnapshotInventoryResponse {
  schema_version: string;
  scenario: Scenario;
  synthetic: boolean;
  fixture_clock: string;
  reference_time: string;
  snapshots: Snapshot[];
}

export interface Health {
  schema_version: string;
  status: "ok" | "degraded";
  service: string;
  version?: string;
  time: string;
  database: boolean;
  seeded: boolean;
  cleanup_blocked: boolean;
}

export interface Check {
  name: string;
  phase: string;
  expected: string;
  observed: string;
  outcome: CheckOutcome;
  finding: string | null;
  recommended_action: string | null;
  error_category: string | null;
}

export interface Attempt {
  id: string;
  run_id: string;
  snapshot_id: string;
  sequence: number;
  retry: number;
  kind?: "base" | "reconstruction";
  phase: string;
  outcome: AttemptOutcome | null;
  error_category: string | null;
  reason_code: string;
  started_at: string;
  finished_at: string | null;
  elapsed_ms: number | null;
  cleanup_status: "pending" | "ok" | "failed";
  database_valid?: boolean | null;
  checks: Check[];
}

export interface RunEvent {
  seq: number;
  at: string;
  actor: string;
  kind: string;
  detail: string;
  attempt_id: string | null;
}

export interface Finding {
  snapshot_id: string | null;
  snapshot_label: string | null;
  attempt_id: string | null;
  attempt_sequence: number | null;
  phase: string | null;
  check: string;
  expected: string;
  observed: string;
  outcome: string;
  error_category: string | null;
  finding: string;
  recommended_action: string;
}

export interface Measured {
  attempts_total: number;
  passed_attempts: number;
  data_failures: number;
  infrastructure_failures: number;
  retried_attempts: number;
  attempt_elapsed_ms: number[];
  total_attempt_seconds: number;
  whole_drill_seconds: number;
  real_outage_recovery_estimate: null;
  measurement_note: string;
}

export interface DocumentCounts {
  total_documents: number | null;
  verified_documents: number | null;
}

export interface RecoveryDonor {
  invoice_id: string;
  filename: string;
  donor_snapshot_id: string;
  donor_label: string;
  probe_id: string;
  expected_size: number;
  expected_sha256: string;
  observed_sha256: string;
  downloaded: boolean;
  download_status: number | null;
  downloaded_size: number | null;
  downloaded_sha256: string | null;
}

export interface Recovery {
  basis: RecoveryBasis;
  original_backup_verified: boolean;
  reconstructed_backup_verified: boolean;
  base_snapshot_id: string | null;
  base_label: string | null;
  base_attempt_id: string | null;
  reconstruction_id: string | null;
  reconstruction_attempt_id: string | null;
  repaired_invoice_ids: string[];
  donors: RecoveryDonor[];
  before_counts: DocumentCounts | null;
  after_counts: DocumentCounts | null;
}

export interface UnresolvedDocument {
  base_snapshot_id: string;
  base_label: string;
  invoice_id: string | null;
  filename: string;
  check: string;
  error_category: string | null;
  expected: string;
  observed: string;
  finding: string | null;
  recommended_action: string;
}

export interface Verdict {
  schema_version: string;
  outcome: "verified" | "exhausted" | "inconclusive" | "interrupted" | "incomplete";
  run_status: string;
  question: string;
  answer: "yes" | "no" | "unknown";
  summary: string;
  synthetic: boolean;
  fixture_clock: string;
  target_hours: number;
  verified_snapshot: {
    snapshot_id: string;
    label: string;
    day_index: number;
    capture_time: string;
    attempt_id: string;
    proof_attempted: boolean;
    recovery_basis?: RecoveryBasis;
    source?: "original" | "reconstructed_composite";
    base_attempt_id?: string;
    reconstruction_id?: string;
    original_base_outcome?: string;
  } | null;
  verified_capture_time: string | null;
  recovery_point_age_hours: number | null;
  recovery_point_gap_hours: number | null;
  target_met: boolean | null;
  beyond_target_hours: number | null;
  invoices_in_reference: number | null;
  invoices_in_recovered: number | null;
  missing_invoice_count: number | null;
  missing_invoice_ids: string[] | null;
  unresolved_invoice_ids?: string[] | null;
  unresolved_documents?: UnresolvedDocument[];
  missing_invoices_note: string;
  findings: Finding[];
  actions: string[];
  measured: Measured;
  limitations: string[];
  generated_at: string;
  mode?: RunMode;
  challenge_id?: string | null;
  original_backup_verified?: boolean;
  reconstructed_backup_verified?: boolean;
  recovery_basis?: RecoveryBasis;
  recovery?: Recovery;
}

export interface RunInfo {
  id: string;
  scenario: Scenario;
  mode?: RunMode;
  challenge_id?: string | null;
  status: RunStatus;
  reference_time: string;
  fixture_clock: string;
  target_hours: number;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  heartbeat_at: string;
  stale: boolean;
  artifacts_expired: boolean;
  synthetic: boolean;
}

export interface RunSummary {
  id: string;
  scenario: Scenario;
  mode?: RunMode;
  challenge_id?: string | null;
  status: RunStatus;
  reference_time: string;
  target_hours: number;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  heartbeat_at: string;
  verdict: Verdict | null;
  attempt_count: number;
  stale: boolean;
}

export interface NextAction {
  action: "attempt" | "finish";
  candidate_id: string | null;
  retry: number | null;
  reason_codes: string[];
  why: string;
}

export interface BaseChoice {
  snapshot_id: string;
  label: string;
  retry: number;
  reason_codes: string[];
}

export interface EligibleBase {
  snapshot_id: string;
  label: string;
  base_attempt_id: string;
}

export interface AvailableActions {
  base_attempts: BaseChoice[];
  probes: { remaining: number; reason_codes: string[] };
  reconstructions: { remaining: number; reason_codes: string[]; eligible_bases: EligibleBase[] };
  actions_in_progress: boolean;
}

export interface NextInfo {
  actions: NextAction[];
  finish_allowed: boolean;
  terminal: boolean;
  blocked_reason: string | null;
  why: string;
  available?: AvailableActions;
}

export interface Proof {
  available: boolean;
  expired: boolean;
  url: string | null;
  invoice_id: string;
  filename: string;
  byte_size: number;
  sha256: string;
  captured_at: string;
  attempt_id?: string | null;
  recovery_basis?: "original" | "reconstructed";
  label: string;
  synthetic: boolean;
}

export interface InjectedFault {
  day_index: number;
  snapshot_id: string;
  snapshot_label?: string;
  fault_key: string;
  invoice_id: string | null;
  filename: string | null;
  fault_type: FaultType;
}

export interface MatchedCheck {
  name: string;
  outcome: string;
  expected: string;
  observed: string;
  error_category: string | null;
}

export interface RevealComparison {
  injected_fault: InjectedFault;
  observed: {
    attempt_id: string | null;
    attempt_sequence: number | null;
    outcome: string | null;
    error_category: string | null;
    detected: boolean;
    matched_checks: MatchedCheck[];
    repaired: boolean;
    repair: {
      reconstruction_id: string;
      donor_snapshot_id: string;
      probe_id: string;
      expected_sha256: string;
      observed_sha256: string;
      downloaded: boolean;
      download_status: number | null;
    } | null;
    summary: string;
  };
}

export interface ChallengeReveal {
  schema_version: string;
  challenge_id: string;
  mode: "random" | "custom";
  seed: string | null;
  salt: string;
  commitment: string;
  algorithm: string;
  commitment_verified: boolean;
  faults: InjectedFault[];
  inventory: Array<{
    snapshot_id: string;
    day_index: number;
    label: string;
    capture_time: string;
    documents: Array<{
      invoice_id: string;
      invoice_number: string;
      filename: string;
      size: number;
      sha256: string;
    }>;
  }>;
  comparison: RevealComparison[];
  revealed_at: string;
  synthetic: boolean;
  note: string;
}

export interface ChallengePublic {
  schema_version: string;
  id: string;
  mode: "random" | "custom";
  commitment: string;
  algorithm: string;
  source_scenario: string;
  synthetic: boolean;
  status: "sealed" | "revealed";
  created_at: string;
  revealed_at: string | null;
  run_id: string | null;
  reveal?: ChallengeReveal;
}

export interface ChallengesResponse {
  schema_version: string;
  synthetic: boolean;
  challenges: ChallengePublic[];
}

export interface Probe {
  id: string;
  sequence: number;
  base_snapshot_id: string;
  base_label: string;
  donor_snapshot_id: string;
  donor_label: string;
  invoice_id: string;
  filename: string;
  reason_code: string;
  requested_at: string;
  outcome: ProbeOutcome;
  expected_size: number | null;
  expected_sha256: string | null;
  observed_size: number | null;
  observed_sha256: string | null;
  finding: string;
}

export interface ReconstructionMapping {
  invoice_id: string;
  filename: string;
  donor_snapshot_id: string;
  donor_label?: string;
  probe_id: string;
  expected_size: number | null;
  expected_sha256: string | null;
  observed_sha256: string | null;
  verified: boolean;
  downloaded: boolean;
  download_status: number | null;
  downloaded_size: number | null;
  downloaded_sha256: string | null;
}

export interface Reconstruction {
  id: string;
  run_id: string;
  attempt_id: string;
  attempt_sequence: number;
  base_snapshot_id: string;
  base_attempt_id: string;
  base_label?: string;
  reason_code: string;
  created_at: string;
  finished_at: string | null;
  elapsed_ms: number | null;
  outcome: "passed" | "failed" | "infra_error" | null;
  error_category: string | null;
  cleanup_status: "pending" | "ok" | "failed";
  mapping: ReconstructionMapping[];
  before_counts: DocumentCounts | null;
  after_counts: DocumentCounts | null;
}

export interface ChallengeAction {
  seq: number;
  at: string;
  actor: string;
  action: string;
  detail: Record<string, unknown>;
}

export interface RunDetail {
  schema_version: string;
  run: RunInfo;
  verdict: Verdict | null;
  inventory: Snapshot[];
  attempts: Attempt[];
  checks: Check[];
  events: RunEvent[];
  next: NextInfo;
  proof: Proof | null;
  cleanup_blocked: boolean;
  cleanup_blocked_reason: string | null;
  challenge?: ChallengePublic;
  probes?: Probe[];
  reconstructions?: Reconstruction[];
  actions?: ChallengeAction[];
  available_actions?: AvailableActions | null;
}

export interface RunsResponse {
  schema_version: string;
  synthetic: boolean;
  runs: RunSummary[];
  cleanup_blocked: boolean;
}

export interface LiveLaunchInfo {
  id: string;
  state: "starting" | "running" | "completed" | "failed" | "interrupted";
  challenge_id: string;
  run_id: string | null;
  created_at: string;
}

export interface LiveStatus {
  schema_version: string;
  synthetic: boolean;
  enabled: boolean;
  disabled_reason: string | null;
  daily_cap: number;
  used_today: number;
  remaining_today: number;
  active_launch: LiveLaunchInfo | null;
  active_run_id: string | null;
}

export interface LiveChallengeResponse {
  schema_version: string;
  synthetic: boolean;
  launch: LiveLaunchInfo;
}

export class ApiClientError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiClientError";
    this.status = status;
    this.code = code;
  }
}

export class ApiUnreachableError extends Error {
  constructor(message = "The local ClawBack controller is unreachable.") {
    super(message);
    this.name = "ApiUnreachableError";
  }
}

async function parseResponse<T>(response: Response): Promise<T> {
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const error = (payload as { error?: { code?: string; message?: string } } | null)?.error;
    throw new ApiClientError(
      response.status,
      error?.code ?? "request_failed",
      error?.message ?? `Controller returned HTTP ${response.status}.`,
    );
  }
  return payload as T;
}

async function getJson<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method: "GET",
      cache: "no-store",
      credentials: "omit",
      headers: { Accept: "application/json" },
    });
  } catch {
    throw new ApiUnreachableError();
  }
  return parseResponse<T>(response);
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method: "POST",
      cache: "no-store",
      credentials: "omit",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    throw new ApiUnreachableError();
  }
  return parseResponse<T>(response);
}

export function fetchHealth(): Promise<Health> {
  return getJson<Health>("/api/health");
}

export function fetchRuns(): Promise<RunsResponse> {
  return getJson<RunsResponse>("/api/runs");
}

export function fetchChallenges(): Promise<ChallengesResponse> {
  return getJson<ChallengesResponse>("/api/challenges");
}

export function fetchSnapshots(scenario: Scenario): Promise<SnapshotInventoryResponse> {
  return getJson<SnapshotInventoryResponse>(`/api/snapshots?scenario=${encodeURIComponent(scenario)}`);
}

export function fetchRun(runId: string): Promise<RunDetail> {
  return getJson<RunDetail>(`/api/runs/${encodeURIComponent(runId)}`);
}

export function fetchLiveStatus(): Promise<LiveStatus> {
  return getJson<LiveStatus>("/api/live-challenges/status");
}

export function startLiveChallenge(accessCode: string): Promise<LiveChallengeResponse> {
  return postJson<LiveChallengeResponse>("/api/live-challenges", { access_code: accessCode });
}
