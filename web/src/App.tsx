import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  ApiUnreachableError,
  fetchChallenges,
  fetchHealth,
  fetchRun,
  fetchRuns,
  fetchSnapshots,
} from "./api";
import type {
  Attempt,
  ChallengePublic,
  Health,
  RunDetail,
  RunEvent,
  RunSummary,
  Scenario,
  Snapshot,
  SnapshotInventoryResponse,
  Verdict,
  Verification,
} from "./api";
import ChallengeView, { PendingChallengeCard, recoveryTargetLine } from "./Challenge";
import DemoMode, { AppHeader } from "./DemoMode";
import LiveChallenge from "./LiveChallenge";
import {
  discoverDemoCatalog,
  hasSeenDemoIntro,
  markDemoIntroSeen,
  readDemoParam,
  readRunParam,
  writeDemoParam,
} from "./demo";
import type { DemoRoute } from "./demo";
import RecoverySummary, { Badge, EvidenceTable, ProofPanel, resultCopyFor } from "./RecoverySummary";
import { HowClawBackWorks } from "./TutorialSteps";
import {
  friendlyControllerError,
  plainRunOptionLabel,
  plainRunWhen,
  runPlainStatus,
} from "./plainLanguage";
import type { PlainError } from "./plainLanguage";

const DEFAULT_FIXTURE_CLOCK = "2026-12-16T12:00:00Z";

const SCENARIO_OPTIONS: ReadonlyArray<{ value: Scenario; label: string; note: string }> = [
  { value: "standard", label: "Standard", note: "Newest backups have different failures; an older one is intact." },
  { value: "clean", label: "Clean", note: "The newest snapshot is intact." },
  { value: "exhausted", label: "Exhausted", note: "Every snapshot carries a deterministic fault." },
];

const ERROR_CATEGORY_LABELS: Record<string, string> = {
  altered_dump: "Altered database dump",
  manifest_mismatch: "Manifest mismatch",
  missing_table: "Missing table",
  wrong_count: "Wrong row count",
  wrong_total: "Wrong invoice total",
  orphan_reference: "Orphaned reference",
  document_mapping_mismatch: "Document mapping mismatch",
  missing_document: "Missing PDF",
  document_size_mismatch: "PDF size mismatch",
  document_digest_mismatch: "PDF digest mismatch",
  application_probe_failed: "Application probe failed",
  download_mismatch: "Download mismatch",
  missing_evidence: "Missing evidence",
  restore_failed: "Restore failed",
  recovery_point_target: "Recovery target missed",
  infra_unavailable: "Infrastructure unavailable",
  attempt_timeout: "Attempt timed out",
  probe_transport: "Probe transport error",
  cleanup_failed: "Cleanup failed",
  proof_capture_failed: "Proof capture failed",
  interrupted: "Interrupted",
  incomplete: "Incomplete evidence",
  stale_probe_evidence: "Stale probe evidence",
  probe_required: "Probe evidence required",
  probe_invalid: "Probe evidence invalid",
  wrong_version: "Wrong document version",
  unsafe_donor_document: "Unsafe donor document",
  corrupted_manifest: "Corrupted manifest",
  duplicate_mapping: "Duplicate mapping",
  donor_validation: "Donor validation failed",
  cross_run_donor: "Cross-run donor rejected",
};

const UTC_FORMATTER = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

const SYNC_TIME_FORMATTER = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

function formatUtc(value: string | null | undefined): string {
  if (!value) {
    return "—";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return `${UTC_FORMATTER.format(date).replace(",", "")} UTC`;
}

function formatSyncTime(value: string | null | undefined): string {
  if (!value) {
    return "—";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return `${SYNC_TIME_FORMATTER.format(date)} UTC`;
}

function formatShortTime(value: string | null | undefined): string {
  if (!value) {
    return "—";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return `${new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).format(date)} UTC`;
}

function formatMs(value: number | null | undefined): string {
  if (value === null || value === undefined) {
    return "—";
  }
  return value < 1000 ? `${value} ms` : `${(value / 1000).toFixed(1)} s`;
}

function formatBytes(value: number): string {
  if (value < 1024) {
    return `${value} B`;
  }
  if (value < 1024 * 1024) {
    return `${(value / 1024).toFixed(1)} KB`;
  }
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

function scenarioLabel(scenario: Scenario): string {
  return SCENARIO_OPTIONS.find((item) => item.value === scenario)?.label ?? scenario;
}

function categoryLabel(category: string | null | undefined): string {
  if (!category) {
    return "None";
  }
  return ERROR_CATEGORY_LABELS[category] ?? category.replaceAll("_", " ");
}

function actorLabel(actor: string): string {
  if (actor === "agent") {
    return "OpenClaw agent";
  }
  if (actor === "operator") {
    return "Operator";
  }
  return "Controller";
}

function writeRunParam(runId: string | null) {
  if (typeof window === "undefined") {
    return;
  }
  const url = new URL(window.location.href);
  if (runId) {
    url.searchParams.set("run", runId);
  } else {
    url.searchParams.delete("run");
  }
  window.history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
}

function checkFilename(check: string): string | null {
  if (!check.includes(":")) {
    return null;
  }
  return check.split(":").slice(1).join(":");
}

function VerificationView({ verification }: { verification: Verification }) {
  switch (verification.state) {
    case "passed":
      return (
        <Badge tone="good">
          <span aria-hidden="true">✓</span> Restore + download verified
        </Badge>
      );
    case "failed":
      return (
        <Badge tone="bad">
          <span aria-hidden="true">✕</span> Failed · {categoryLabel(verification.error_category)}
        </Badge>
      );
    case "running":
      return (
        <Badge tone="info">
          <span aria-hidden="true">…</span> Attempt running
        </Badge>
      );
    case "cleanup_failed":
      return (
        <div className="badge-stack">
          <Badge tone="bad">
            <span aria-hidden="true">✕</span> Cleanup failed · retries blocked
          </Badge>
          <p className="cell-sub">Reconcile scoped recovery resources before continuing.</p>
        </div>
      );
    case "infra_error":
      return (
        <div className="badge-stack">
          <Badge tone="warn">
            <span aria-hidden="true">!</span>{" "}
            {(verification.retry ?? 0) >= 1 ? "Infrastructure failure · retry used" : "Infrastructure error · retry permitted"}
          </Badge>
          <p className="cell-sub">Not classified as a broken backup.</p>
        </div>
      );
    case "untested":
      return (
        <div className="badge-stack">
          <Badge tone="neutral">Untested</Badge>
          <p className="cell-sub">No restore verification in this drill.</p>
        </div>
      );
  }
}

function AttemptOutcomeBadge({ attempt }: { attempt: Attempt }) {
  if (attempt.outcome === "passed") {
    return (
      <Badge tone="good">
        <span aria-hidden="true">✓</span> Passed
      </Badge>
    );
  }
  if (attempt.outcome === "failed") {
    return (
      <Badge tone="bad">
        <span aria-hidden="true">✕</span> Failed · {categoryLabel(attempt.error_category)}
      </Badge>
    );
  }
  if (attempt.outcome === "infra_error") {
    return (
      <Badge tone="warn">
        <span aria-hidden="true">!</span> Infrastructure error · {categoryLabel(attempt.error_category)}
      </Badge>
    );
  }
  return (
    <Badge tone="info">
      <span aria-hidden="true">…</span> Running · {attempt.phase}
    </Badge>
  );
}

function ReceiptsTable({
  snapshots,
  verificationBySnapshot,
  hasSelectedRun,
  runScenario,
  viewedScenario,
  isChallenge,
}: {
  snapshots: Snapshot[];
  verificationBySnapshot: Map<string, Verification>;
  hasSelectedRun: boolean;
  runScenario: Scenario | null;
  viewedScenario: Scenario;
  isChallenge?: boolean;
}) {
  const runMatches = hasSelectedRun && runScenario === viewedScenario;
  if (snapshots.length === 0) {
    return (
      <p className="empty-note">
        No backup receipts are available for this scenario yet. Seed the fixtures (<code>make seed</code>) and reload.
      </p>
    );
  }
  return (
    <div className="table-shell" role="region" aria-labelledby="receipts-caption" tabIndex={0}>
      <table className="data-table">
        <caption id="receipts-caption" className="table-caption">
          {isChallenge
            ? "Backup job receipts and run-scoped base verification for this blind challenge"
            : `Seven backup job receipts for the ${scenarioLabel(viewedScenario).toLowerCase()} scenario`}
        </caption>
        <thead>
          <tr>
            <th scope="col">Snapshot</th>
            <th scope="col">Captured (UTC)</th>
            <th scope="col">Backup job receipt (creation)</th>
            <th scope="col">Restore verification (separate)</th>
          </tr>
        </thead>
        <tbody>
          {snapshots.map((snapshot) => {
            const verification = runMatches
              ? verificationBySnapshot.get(snapshot.id) ?? {
                  state: "untested" as const,
                  attempt_id: null,
                  error_category: null,
                }
              : { state: "untested" as const, attempt_id: null, error_category: null };
            return (
              <tr key={snapshot.id}>
                <th scope="row">
                  <span>{snapshot.label}</span>
                  <span className="cell-sub mono">{snapshot.id.slice(0, 8)}</span>
                </th>
                <td data-label="Captured (UTC)">{formatUtc(snapshot.capture_time)}</td>
                <td data-label="Backup job receipt (creation)">
                  <div className="badge-stack">
                    <Badge tone="good">
                      <span aria-hidden="true">✓</span> Job succeeded
                    </Badge>
                    <p className="mono text-small">{snapshot.receipt.job_id}</p>
                    <p className="cell-sub">
                      Recorded {formatUtc(snapshot.receipt.recorded_at)} · {formatBytes(snapshot.receipt.dump_bytes)} ·{" "}
                      {snapshot.receipt.pg_dump_version}
                    </p>
                  </div>
                </td>
                <td data-label="Restore verification (separate)">
                  <VerificationView verification={verification} />
                  {!runMatches && hasSelectedRun && !isChallenge ? (
                    <p className="cell-sub">
                      Selected drill is for the {runScenario ? scenarioLabel(runScenario).toLowerCase() : "other"} scenario.
                    </p>
                  ) : null}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function ActivityFeed({ events }: { events: RunEvent[] }) {
  if (events.length === 0) {
    return <p className="empty-note">No activity recorded yet.</p>;
  }
  return (
    <div className="activity-feed" role="region" aria-label="Activity log entries" tabIndex={0}>
      <ol className="activity-list">
        {events.map((event) => (
          <li key={`${event.seq}-${event.at}`} className="activity-item">
            <div className="activity-meta">
              <span className="activity-seq">#{event.seq}</span>
              <time dateTime={event.at}>{formatShortTime(event.at)}</time>
              <span aria-hidden="true">·</span>
              <span>{actorLabel(event.actor)}</span>
              <span aria-hidden="true">·</span>
              <span className="activity-kind">{event.kind.replaceAll("_", " ")}</span>
            </div>
            <p className="activity-detail">{event.detail}</p>
          </li>
        ))}
      </ol>
    </div>
  );
}

interface FindingItem {
  key: string;
  snapshot: string;
  filename: string | null;
  category: string | null;
  expected: string;
  observed: string;
  finding: string | null;
  action: string | null;
}

function FindingsList({ items }: { items: FindingItem[] }) {
  return (
    <ul className="finding-list">
      {items.map((item) => (
        <li key={item.key} className="finding-item">
          <div className="finding-head">
            <p className="finding-title">
              {item.snapshot}
              {item.filename ? (
                <>
                  {" "}
                  · <span className="mono">{item.filename}</span>
                </>
              ) : null}
            </p>
            <span className="finding-category">{categoryLabel(item.category)}</span>
          </div>
          {item.finding ? <p className="finding-body">{item.finding}</p> : null}
          <dl className="finding-facts">
            <div>
              <dt>Expected</dt>
              <dd>{item.expected}</dd>
            </div>
            <div>
              <dt>Observed</dt>
              <dd>{item.observed}</dd>
            </div>
          </dl>
          {item.action ? (
            <p className="finding-action">
              <span className="semibold">Suggested action:</span> {item.action}
            </p>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

function NextDecisionDetails({ detail }: { detail: RunDetail }) {
  return (
    <div className="decision-details">
      <p className="decision-note">{detail.next.why}</p>
      {detail.next.blocked_reason ? (
        <p className="inline-warning">
          Blocked: {detail.next.blocked_reason}. Reconcile cleanup with the operator CLI before continuing.
        </p>
      ) : null}
      {detail.next.actions.length > 0 ? (
        <p className="muted-copy">
          Permitted next decision{detail.next.actions.length === 1 ? "" : "s"}:{" "}
          {detail.next.actions
            .map((action) =>
              action.action === "attempt"
                ? `attempt snapshot ${action.candidate_id?.slice(0, 8) ?? "unknown"}${action.retry ? ` (retry ${action.retry})` : ""}`
                : "finish the drill",
            )
            .join("; ")}
          .
        </p>
      ) : null}
      {detail.available_actions ? (
        <div className="bounds-box">
          <p className="bounds-title">Bounded choices available to the agent</p>
          <p className="muted-copy">
            Base choices:{" "}
            {detail.available_actions.base_attempts.length > 0
              ? detail.available_actions.base_attempts
                  .map((choice) => `${choice.label}${choice.retry ? ` (retry ${choice.retry})` : ""}`)
                  .join(", ")
              : "none currently permitted"}
            . Probes remaining: {detail.available_actions.probes.remaining}; reconstructions remaining:{" "}
            {detail.available_actions.reconstructions.remaining} (eligible bases:{" "}
            {detail.available_actions.reconstructions.eligible_bases.length > 0
              ? detail.available_actions.reconstructions.eligible_bases.map((base) => base.label).join(", ")
              : "none yet"}
            ).
          </p>
          <p className="cell-sub">
            No next candidate or donor mapping is recommended by the controller; OpenClaw chooses from observed
            evidence.
          </p>
        </div>
      ) : null}
    </div>
  );
}

const DEFAULT_LIMITATIONS = [
  "Synthetic fixtures only; no real customer data is used.",
  "A passing drill verifies one snapshot, not full business recovery.",
  "A recovery point gap is not confirmed data loss.",
  "Measured timings are local synthetic measurements, not a real outage recovery estimate.",
] as const;

function LimitationsDetails({ verdict, fixtureClock }: { verdict: Verdict | null; fixtureClock: string }) {
  const limitations = verdict?.limitations ?? DEFAULT_LIMITATIONS;
  const targetLine = verdict ? recoveryTargetLine(verdict) : "";
  return (
    <div className="limits-details">
      <ul className="limits-list">
        {limitations.map((limitation) => (
          <li key={limitation}>{limitation}</li>
        ))}
      </ul>
      {verdict ? (
        <dl className="measured-grid">
          <div>
            <dt>Attempts</dt>
            <dd>
              {verdict.measured.attempts_total} total · {verdict.measured.data_failures} data failures ·{" "}
              {verdict.measured.infrastructure_failures} infrastructure · {verdict.measured.retried_attempts} retried
            </dd>
          </div>
          <div>
            <dt>Measured attempt time</dt>
            <dd>{verdict.measured.total_attempt_seconds}s total across attempts</dd>
          </div>
          <div>
            <dt>Measured whole drill time</dt>
            <dd>{verdict.measured.whole_drill_seconds}s</dd>
          </div>
          <div>
            <dt>Real outage recovery estimate</dt>
            <dd>Not estimated</dd>
          </div>
          {targetLine ? (
            <div>
              <dt>Recovery target</dt>
              <dd>{targetLine}</dd>
            </div>
          ) : null}
        </dl>
      ) : null}
      <p className="cell-sub">
        Fixed fixture clock: {formatUtc(fixtureClock)}.{" "}
        {verdict?.measured.measurement_note ?? "Measured timings are local synthetic measurements."}
      </p>
    </div>
  );
}

function ChevronIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 20 20" className="select-chevron">
      <path d="m5 7.5 5 5 5-5" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

export default function App() {
  const initialParamsRef = useRef<{ run: string | null; demo: string | null }>({
    run: readRunParam(),
    demo: readDemoParam(),
  });
  const initialUrlRunIdRef = useRef<string | null>(initialParamsRef.current.run);
  const [health, setHealth] = useState<Health | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [challenges, setChallenges] = useState<ChallengePublic[]>([]);
  const [runsCleanupBlocked, setRunsCleanupBlocked] = useState(false);
  const [snapshots, setSnapshots] = useState<SnapshotInventoryResponse | null>(null);
  const [viewedScenario, setViewedScenario] = useState<Scenario>("standard");
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [selectedAttemptId, setSelectedAttemptId] = useState<string | null>(null);
  const [initialLoading, setInitialLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [unreachable, setUnreachable] = useState(false);
  const [errorInfo, setErrorInfo] = useState<PlainError | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const [liveMessage, setLiveMessage] = useState("");
  const [runNotice, setRunNotice] = useState<string | null>(null);
  const [linkCopied, setLinkCopied] = useState(false);
  const [demoView, setDemoView] = useState<"intro" | "tour" | null>(() => {
    if (initialParamsRef.current.run) {
      return null;
    }
    const demo = initialParamsRef.current.demo;
    if (demo === "tour") {
      return "tour";
    }
    return demo === "1" ? "intro" : null;
  });
  const [introDecisionResolved, setIntroDecisionResolved] = useState<boolean>(
    () =>
      Boolean(initialParamsRef.current.demo || initialParamsRef.current.run) ||
      hasSeenDemoIntro(),
  );
  const [pendingLiveScroll, setPendingLiveScroll] = useState(false);
  const demoEntryButtonRef = useRef<HTMLButtonElement | null>(null);
  const mainRef = useRef<HTMLElement | null>(null);
  const pendingFocusRef = useRef<"trigger" | "main" | null>(null);

  const viewedScenarioRef = useRef<Scenario>("standard");
  const selectedRunIdRef = useRef<string | null>(null);
  const selectionModeRef = useRef<"follow" | "pinned">(initialUrlRunIdRef.current ? "pinned" : "follow");
  const pinnedRunIdRef = useRef<string | null>(initialUrlRunIdRef.current);
  const demoCatalogCacheRef = useRef<Map<string, RunDetail>>(new Map());
  const loadSeqRef = useRef(0);

  const handleError = useCallback((error: unknown) => {
    if (error instanceof ApiUnreachableError) {
      setUnreachable(true);
      setErrorInfo(null);
    } else if (error instanceof ApiClientError) {
      setUnreachable(false);
      setErrorInfo(friendlyControllerError(error.status, error.code, error.message));
    } else {
      setUnreachable(true);
      setErrorInfo(null);
    }
    setInitialLoading(false);
    setDetailLoading(false);
  }, []);

  const refresh = useCallback(async () => {
    const requestId = ++loadSeqRef.current;
    try {
      const [healthRes, runsRes, snapshotsRes, challengesRes] = await Promise.all([
        fetchHealth(),
        fetchRuns(),
        fetchSnapshots(viewedScenarioRef.current),
        fetchChallenges(),
      ]);
      if (requestId !== loadSeqRef.current) {
        return;
      }
      setHealth(healthRes);
      const nextRuns = runsRes.runs;
      setRuns(nextRuns);
      setChallenges(challengesRes.challenges);
      setRunsCleanupBlocked(runsRes.cleanup_blocked);

      let activeScenario = viewedScenarioRef.current;
      let activeSnapshots = snapshotsRes;
      const newest = nextRuns[0] ?? null;
      const previousTarget = selectedRunIdRef.current;
      let targetRun: RunSummary | null = null;
      let notice: string | null = null;

      if (selectionModeRef.current === "pinned") {
        const pinnedId = pinnedRunIdRef.current;
        targetRun = pinnedId ? nextRuns.find((item) => item.id === pinnedId) ?? null : null;
        if (!targetRun) {
          if (pinnedId) {
            notice = "That saved check was not found. Showing the latest one instead.";
          }
          selectionModeRef.current = "follow";
          pinnedRunIdRef.current = null;
          writeRunParam(null);
          targetRun = newest;
        }
      } else {
        const hasLiveRun = nextRuns.some((item) => item.status === "queued" || item.status === "active");
        if (hasLiveRun) {
          targetRun = newest;
        } else {
          const catalog = await discoverDemoCatalog(nextRuns, demoCatalogCacheRef.current, {
            isCurrent: () => requestId === loadSeqRef.current,
          });
          if (requestId !== loadSeqRef.current) {
            return;
          }
          const primaryId = catalog.primary?.run.id ?? null;
          targetRun = (primaryId ? nextRuns.find((item) => item.id === primaryId) ?? null : null) ?? newest;
        }
      }

      const targetRunId = targetRun?.id ?? null;

      if (targetRun && targetRun.id !== previousTarget && targetRun.scenario !== viewedScenarioRef.current) {
        activeScenario = targetRun.scenario;
        activeSnapshots = await fetchSnapshots(activeScenario);
        if (requestId !== loadSeqRef.current) {
          return;
        }
      }
      if (activeScenario !== viewedScenarioRef.current) {
        setViewedScenario(activeScenario);
        viewedScenarioRef.current = activeScenario;
      }
      setSnapshots(activeSnapshots);

      if (targetRunId) {
        if (targetRunId !== previousTarget) {
          setSelectedAttemptId(null);
        }
        setSelectedRunId(targetRunId);
        selectedRunIdRef.current = targetRunId;
        const detailRes = await fetchRun(targetRunId);
        if (requestId !== loadSeqRef.current) {
          return;
        }
        setDetail(detailRes);
      } else {
        setSelectedRunId(null);
        selectedRunIdRef.current = null;
        setDetail(null);
        setSelectedAttemptId(null);
      }
      setLastSyncedAt(new Date().toISOString());
      setUnreachable(false);
      setErrorInfo(null);
      setInitialLoading(false);
      setDetailLoading(false);
      if (notice) {
        setRunNotice(notice);
      }
    } catch (error) {
      if (requestId !== loadSeqRef.current) {
        return;
      }
      handleError(error);
    }
  }, [handleError]);

  const selectRun = useCallback(
    (run: RunSummary) => {
      const requestId = ++loadSeqRef.current;
      selectionModeRef.current = "pinned";
      pinnedRunIdRef.current = run.id;
      setRunNotice(null);
      setLinkCopied(false);
      setSelectedRunId(run.id);
      selectedRunIdRef.current = run.id;
      setSelectedAttemptId(null);
      setDetail(null);
      setDetailLoading(true);
      setViewedScenario(run.scenario);
      viewedScenarioRef.current = run.scenario;
      writeRunParam(run.id);
      Promise.all([fetchRun(run.id), fetchSnapshots(run.scenario)])
        .then(([runResponse, snapshotsResponse]) => {
          if (requestId !== loadSeqRef.current) {
            return;
          }
          setDetail(runResponse);
          setSnapshots(snapshotsResponse);
          setDetailLoading(false);
          setUnreachable(false);
          setErrorInfo(null);
          setLastSyncedAt(new Date().toISOString());
        })
        .catch((error: unknown) => {
          if (requestId !== loadSeqRef.current) {
            return;
          }
          handleError(error);
        });
    },
    [handleError],
  );

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const selectScenario = (scenario: Scenario) => {
    setViewedScenario(scenario);
    viewedScenarioRef.current = scenario;
    void fetchSnapshots(scenario)
      .then((response) => {
        if (viewedScenarioRef.current === scenario) {
          setSnapshots(response);
        }
      })
      .catch(handleError);
  };

  const copyRunLink = async () => {
    if (!selectedRunId) {
      return;
    }
    const url = new URL(window.location.href);
    url.searchParams.set("run", selectedRunId);
    try {
      await navigator.clipboard.writeText(url.toString());
      setLinkCopied(true);
    } catch {
      setRunNotice("Could not copy the link. Copy the address bar instead.");
    }
  };

  const activeRun = runs.find((item) => item.status === "queued" || item.status === "active") ?? null;
  const selectedRun = runs.find((item) => item.id === selectedRunId) ?? null;
  const hasActiveRun =
    runs.some((item) => item.status === "queued" || item.status === "active") ||
    detail?.run.status === "queued" ||
    detail?.run.status === "active";
  const isIdleWithNoSelection = !initialLoading && !detail && runs.length === 0;

  useEffect(() => {
    if (!hasActiveRun && !unreachable && !isIdleWithNoSelection) {
      return;
    }
    const timer = window.setInterval(() => {
      void refresh();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [hasActiveRun, unreachable, isIdleWithNoSelection, refresh]);

  useEffect(() => {
    if (introDecisionResolved || initialLoading) {
      return;
    }
    setIntroDecisionResolved(true);
    if (hasActiveRun || initialUrlRunIdRef.current || initialParamsRef.current.demo) {
      return;
    }
    if (!hasSeenDemoIntro()) {
      setDemoView("intro");
    }
  }, [introDecisionResolved, initialLoading, hasActiveRun]);

  const openRunFromDemo = useCallback(
    (runId: string) => {
      markDemoIntroSeen();
      writeDemoParam(null);
      pendingFocusRef.current = "main";
      setDemoView(null);
      const run = runs.find((item) => item.id === runId);
      if (run) {
        selectRun(run);
        return;
      }
      setRunNotice("That saved check was not found in Past checks. Showing the latest one instead.");
      void refresh();
    },
    [runs, selectRun, refresh],
  );

  const exitDemo = useCallback(
    (primaryRunId?: string | null) => {
      if (primaryRunId) {
        openRunFromDemo(primaryRunId);
        return;
      }
      markDemoIntroSeen();
      writeDemoParam(null);
      pendingFocusRef.current = "trigger";
      setDemoView(null);
    },
    [openRunFromDemo],
  );

  const tryLiveRunFromDemo = useCallback(
    (primaryRunId?: string | null) => {
      exitDemo(primaryRunId);
      pendingFocusRef.current = null;
      setPendingLiveScroll(true);
    },
    [exitDemo],
  );

  const handleDemoRoute = useCallback((route: DemoRoute) => {
    if (route === "tour") {
      markDemoIntroSeen();
    }
    writeDemoParam(route === "tour" ? "tour" : "1");
  }, []);

  const openDemoIntro = useCallback(() => {
    writeRunParam(null);
    writeDemoParam("1");
    setDemoView("intro");
  }, []);

  useEffect(() => {
    if (demoView !== null) {
      return;
    }
    const target = pendingFocusRef.current;
    if (!target) {
      return;
    }
    pendingFocusRef.current = null;
    const frame = window.requestAnimationFrame(() => {
      if (target === "trigger") {
        demoEntryButtonRef.current?.focus();
        return;
      }
      mainRef.current?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [demoView]);

  useEffect(() => {
    if (!pendingLiveScroll || demoView !== null) {
      return;
    }
    if (initialLoading || detailLoading) {
      return;
    }
    const selectedRunReady =
      selectedRunId === null || detail?.run.id === selectedRunId || errorInfo !== null || unreachable;
    if (!selectedRunReady) {
      return;
    }
    const frame = window.requestAnimationFrame(() => {
      const liveCard = document.getElementById("live-challenge");
      if (!liveCard) {
        return;
      }
      liveCard.scrollIntoView({ block: "start" });
      liveCard.focus({ preventScroll: true });
      setPendingLiveScroll(false);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [pendingLiveScroll, demoView, initialLoading, detailLoading, selectedRunId, detail, errorInfo, unreachable]);

  const run = detail?.run ?? null;
  const verdict = detail?.verdict ?? null;
  const selectedAttempt = useMemo(() => {
    const attempts = detail?.attempts ?? [];
    return attempts.find((item) => item.id === selectedAttemptId) ?? attempts[attempts.length - 1] ?? null;
  }, [detail, selectedAttemptId]);

  const verificationBySnapshot = useMemo(() => {
    const map = new Map<string, Verification>();
    if (detail) {
      for (const snapshot of detail.inventory) {
        map.set(snapshot.id, snapshot.verification);
      }
    }
    return map;
  }, [detail]);

  const findingsItems = useMemo<FindingItem[]>(() => {
    if (!verdict) {
      return [];
    }
    const items: FindingItem[] = [];
    const seen = new Set<string>();
    const push = (item: FindingItem) => {
      if (seen.has(item.key)) {
        return;
      }
      seen.add(item.key);
      items.push(item);
    };
    for (const unresolved of verdict.unresolved_documents ?? []) {
      push({
        key: `${unresolved.base_label}|${unresolved.check}|${unresolved.observed}`,
        snapshot: unresolved.base_label,
        filename: unresolved.filename,
        category: unresolved.error_category,
        expected: unresolved.expected,
        observed: unresolved.observed,
        finding: unresolved.finding,
        action: unresolved.recommended_action,
      });
    }
    for (const finding of verdict.findings) {
      if (finding.outcome === "pass") {
        continue;
      }
      push({
        key: `${finding.snapshot_label ?? "snapshot"}|${finding.check}|${finding.observed}`,
        snapshot: finding.snapshot_label ?? "snapshot",
        filename: checkFilename(finding.check),
        category: finding.error_category,
        expected: finding.expected,
        observed: finding.observed,
        finding: finding.finding,
        action: finding.recommended_action,
      });
    }
    return items;
  }, [verdict]);

  const fixtureClock = verdict?.fixture_clock ?? run?.fixture_clock ?? snapshots?.fixture_clock ?? DEFAULT_FIXTURE_CLOCK;
  const statusKey = detail
    ? `${detail.run.status}:${detail.run.stale ? "stale" : "fresh"}:${detail.verdict?.outcome ?? "none"}`
    : runs.length === 0
      ? "empty"
      : "none";

  useEffect(() => {
    if (initialLoading) {
      return;
    }
    if (unreachable) {
      setLiveMessage("Controller unreachable. Showing the last received state.");
      return;
    }
    if (!detail) {
      if (runs.length === 0) {
        setLiveMessage("No past checks yet.");
      }
      return;
    }
    const copy = resultCopyFor(detail);
    if (copy) {
      const missingText =
        copy.missingFiles && copy.missingFiles.length > 0 ? ` ${copy.missingFiles.join(", ")}.` : "";
      setLiveMessage(`${copy.tag}. ${copy.headline}.${missingText} ${copy.lede}`);
    }
  }, [statusKey, initialLoading, unreachable, runs.length, detail]);

  const attempts = detail?.attempts ?? [];
  const totalChecks = attempts.reduce((sum, attempt) => sum + attempt.checks.length, 0);
  const passedChecks = selectedAttempt ? selectedAttempt.checks.filter((check) => check.outcome === "pass").length : 0;
  const failingChecks = selectedAttempt ? selectedAttempt.checks.filter((check) => check.outcome === "fail") : [];
  const skippedChecks = selectedAttempt ? selectedAttempt.checks.filter((check) => check.outcome === "skipped").length : 0;

  const challengeSelected = run?.mode === "challenge";
  const receiptSnapshotList = challengeSelected && detail ? detail.inventory : snapshots?.snapshots ?? [];
  const pendingChallenge = challenges.find((item) => item.status === "sealed") ?? null;
  const pendingToDisplay =
    pendingChallenge && pendingChallenge.id !== detail?.challenge?.id ? pendingChallenge : null;

  let runContext = "No past checks yet.";
  if (selectedRun) {
    const status = runPlainStatus(selectedRun);
    if (status.live) {
      const prefix = status.stale ? "Last saved state" : "Live check";
      runContext = `${prefix} · updated ${formatSyncTime(lastSyncedAt ?? selectedRun.heartbeat_at)}`;
    } else {
      runContext = `Saved ${plainRunWhen(selectedRun)}`;
    }
  }

  const showDetailLoading = initialLoading || detailLoading;
  const receiptNote = SCENARIO_OPTIONS.find((option) => option.value === viewedScenario)?.note ?? "";
  const limitationsCount = verdict?.limitations.length ?? DEFAULT_LIMITATIONS.length;
  const showLiveJump = Boolean(activeRun && activeRun.id !== selectedRunId);
  const autoIntroPending =
    demoView === null &&
    !introDecisionResolved &&
    !initialParamsRef.current.demo &&
    !initialUrlRunIdRef.current;

  return (
    <div className="app-shell" id="top">
      <a className="skip-link" href="#main">
        Skip to main content
      </a>
      {demoView === null && !autoIntroPending ? (
        <div className="visually-hidden" aria-live="polite" aria-atomic="true">
          {liveMessage}
        </div>
      ) : null}

      {unreachable ? (
        <div role="alert" className="alert-banner tone-bad">
          <div className="alert-inner">
            <p>Can’t reach the local controller. Showing the last saved state.</p>
            <button type="button" onClick={() => void refresh()} className="button button-small button-ghost">
              Retry now
            </button>
          </div>
        </div>
      ) : null}
      {errorInfo ? (
        <div role="alert" className="alert-banner tone-warn">
          <div className="alert-inner">
            <p>{errorInfo.plain}</p>
            {errorInfo.detail ? (
              <details className="alert-details">
                <summary>Show details</summary>
                <span className="mono">{errorInfo.detail}</span>
              </details>
            ) : null}
            <button type="button" onClick={() => void refresh()} className="button button-small button-ghost">
              Retry
            </button>
          </div>
        </div>
      ) : null}
      {health && health.status === "degraded" ? (
        <div role="alert" className="alert-banner tone-warn">
          <div className="alert-inner">
            <p>The controller is having trouble with its saved data. Past checks can’t be read right now.</p>
          </div>
        </div>
      ) : null}
      {health && health.status === "ok" && !health.seeded ? (
        <div role="status" className="alert-banner tone-info">
          <div className="alert-inner">
            <p>
              No practice files are set up yet. An operator can run <code>make seed</code> to add them.
            </p>
          </div>
        </div>
      ) : null}
      {runsCleanupBlocked || detail?.cleanup_blocked ? (
        <div role="alert" className="alert-banner tone-warn">
          <div className="alert-inner">
            <p>
              Cleanup from an earlier check is still blocked. Ask the operator to tidy up before another check.
              {detail?.cleanup_blocked_reason ? (
                <span className="alert-more"> Reason: {detail.cleanup_blocked_reason}</span>
              ) : null}
            </p>
          </div>
        </div>
      ) : null}

      {demoView === null ? (
        <AppHeader>
          <button
            type="button"
            ref={demoEntryButtonRef}
            onClick={openDemoIntro}
            className="button button-primary button-small"
          >
            Replay tour
          </button>
        </AppHeader>
      ) : null}

      <main
        ref={mainRef}
        id="main"
        tabIndex={-1}
        className={demoView !== null ? "page-main page-main-demo" : "page-main"}
      >
        {demoView !== null ? (
          <DemoMode
            initialView={demoView}
            runs={runs}
            historyLoading={initialLoading}
            onExitDemo={exitDemo}
            onTryLiveRun={tryLiveRunFromDemo}
            onRouteChange={handleDemoRoute}
          />
        ) : autoIntroPending ? (
          <div className="state-panel" role="status">
            <p className="eyebrow">ClawBack</p>
            <p className="state-title">Preparing the practice story…</p>
            <p className="result-lede">Reading saved results from this computer.</p>
          </div>
        ) : (
          <>
            <section className="past-section" aria-label="Past checks and result">
              <div className="past-bar">
                <div className="past-controls">
                  <div className="picker-field">
                    <label htmlFor="run-picker" className="field-label">
                      Past checks
                    </label>
                    <div className="select-wrap">
                      <select
                        id="run-picker"
                        className="run-select"
                        value={selectedRunId ?? ""}
                        onChange={(event) => {
                          const chosen = runs.find((item) => item.id === event.target.value);
                          if (chosen) {
                            selectRun(chosen);
                          }
                        }}
                        disabled={runs.length === 0}
                        aria-describedby="run-context"
                      >
                        {runs.length === 0 ? (
                          <option value="">No past checks yet</option>
                        ) : (
                          runs.map((item) => (
                            <option key={item.id} value={item.id}>
                              {plainRunOptionLabel(item)}
                            </option>
                          ))
                        )}
                      </select>
                      <ChevronIcon />
                    </div>
                  </div>
                  {selectedRunId ? (
                    <button
                      type="button"
                      className="button button-ghost past-copy-button"
                      onClick={() => void copyRunLink()}
                    >
                      {linkCopied ? "Link copied" : "Copy link"}
                    </button>
                  ) : null}
                  {showLiveJump && activeRun ? (
                    <button type="button" className="live-jump" onClick={() => selectRun(activeRun)}>
                      <span className="live-dot" aria-hidden="true" />
                      View live check
                    </button>
                  ) : null}
                </div>
                <div className="past-meta">
                  <span>Refreshed {lastSyncedAt ? formatSyncTime(lastSyncedAt) : "Connecting…"}</span>
                  <button type="button" onClick={() => void refresh()} className="button button-ghost button-small">
                    Refresh
                  </button>
                </div>
              </div>
              <p id="run-context" className="run-context">
                {runContext}
              </p>
              {runNotice ? (
                <div className="notice-banner" role="status">
                  {runNotice}
                </div>
              ) : null}

              {showDetailLoading ? (
                <div className="state-panel" role="status">
                  <p className="eyebrow">Past checks</p>
                  <p className="state-title">{initialLoading ? "Loading past checks…" : "Loading this saved check…"}</p>
                  <p className="result-lede">Reading saved results from this computer.</p>
                </div>
              ) : unreachable && !detail ? (
                <div className="state-panel tone-bad" role="status">
                  <p className="eyebrow">Past checks</p>
                  <h1 id="result-heading" className="result-title">
                    Can’t reach the local controller
                  </h1>
                  <p className="result-lede">
                    Start the local controller (<code>make serve</code>) and try again. No live progress is shown while
                    it can’t be reached.
                  </p>
                  <button type="button" onClick={() => void refresh()} className="button button-primary">
                    Retry now
                  </button>
                </div>
              ) : errorInfo && !detail ? (
                <div className="state-panel tone-warn" role="alert">
                  <p className="eyebrow">Past checks</p>
                  <h1 id="result-heading" className="result-title">
                    Could not load this check
                  </h1>
                  <p className="result-lede">{errorInfo.plain}</p>
                  {errorInfo.detail ? (
                    <details className="disclosure detail-disclosure">
                      <summary>
                        <span className="summary-label">Show details</span>
                        <span className="summary-count">Controller reply</span>
                      </summary>
                      <div className="disclosure-body">
                        <p className="mono hash">{errorInfo.detail}</p>
                      </div>
                    </details>
                  ) : null}
                  <button type="button" onClick={() => void refresh()} className="button button-primary">
                    Retry now
                  </button>
                </div>
              ) : detail ? (
                <RecoverySummary detail={detail} aside={<ProofPanel detail={detail} />} />
              ) : (
                <article className="card result-card empty-card">
                  <p className="result-question">Can we get the invoices back?</p>
                  <h1 id="result-heading" className="result-title">
                    No past checks yet
                  </h1>
                  <p className="result-lede">
                    Nothing has been checked on this computer yet. You can replay the tour, or an operator can
                    ask OpenClaw to run a check.
                  </p>
                  <div className="scene-actions">
                    <button type="button" className="button button-primary" onClick={openDemoIntro}>
                      Try the practice story
                    </button>
                  </div>
                  <details className="disclosure detail-disclosure">
                    <summary>
                      <span className="summary-label">For developers · How to start a check</span>
                      <span className="summary-count">Command &amp; prompt</span>
                    </summary>
                    <div className="disclosure-body">
                      <p className="muted-copy">
                        A backup job receipt only shows that a copy was saved. It does not show that the invoices can be
                        opened. Ask OpenClaw:{" "}
                        <span className="semibold">
                          “Can customers download their invoices after losing the database and document store?”
                        </span>{" "}
                        or start a check with <code>clawback agent start</code>.
                      </p>
                    </div>
                  </details>
                </article>
              )}
            </section>

            <LiveChallenge
              runs={runs}
              activeRun={activeRun}
              unreachable={unreachable}
              onSelectRun={selectRun}
              onRefreshRuns={refresh}
            />

            {pendingToDisplay ? <PendingChallengeCard challenge={pendingToDisplay} /> : null}

            <HowClawBackWorks />

            {detail ? (
              <section className="dev-section" aria-label="Technical details">
                <details className="disclosure card dev-master">
                  <summary>
                    <span className="summary-label">Technical details</span>
                    <span className="summary-count">Checks, receipts and audit log</span>
                  </summary>
                  <div className="disclosure-body">
                    <p className="muted-copy">
                      Every saved attempt, check, receipt, copy probe, hidden-plan reveal and limit for this check. These
                      details use the technical names from the saved record.
                    </p>
                    <div className="disclosure-stack">
                      {findingsItems.length > 0 ? (
                        <details className="disclosure nested-disclosure" open={verdict?.outcome === "incomplete"}>
                          <summary>
                            <span className="summary-label">Failures &amp; unresolved findings</span>
                            <span className="summary-count">{findingsItems.length}</span>
                          </summary>
                          <div className="disclosure-body">
                            <FindingsList items={findingsItems} />
                          </div>
                        </details>
                      ) : null}

                      {verdict && verdict.actions.length > 0 ? (
                        <details className="disclosure nested-disclosure">
                          <summary>
                            <span className="summary-label">Recorded suggestions</span>
                            <span className="summary-count">
                              {verdict.actions.length} action{verdict.actions.length === 1 ? "" : "s"}
                            </span>
                          </summary>
                          <div className="disclosure-body">
                            <ol className="step-list">
                              {verdict.actions.map((action, index) => (
                                <li key={`${action}-${index}`} className="step-item">
                                  {action}
                                </li>
                              ))}
                            </ol>
                          </div>
                        </details>
                      ) : null}

                      <details className="disclosure nested-disclosure">
                        <summary>
                          <span className="summary-label">Attempt evidence</span>
                          <span className="summary-count">
                            {attempts.length} attempt{attempts.length === 1 ? "" : "s"} · {totalChecks} checks
                          </span>
                        </summary>
                        <div className="disclosure-body">
                          <div className="attempt-head">
                            <p className="muted-copy">
                              Expected and observed values for one snapshot attempt. Database restore alone is never
                              enough.
                            </p>
                            {attempts.length > 0 ? (
                              <div className="attempt-selector">
                                <label htmlFor="attempt-select" className="field-label">
                                  Attempt
                                </label>
                                <div className="select-wrap select-wrap-compact">
                                  <select
                                    id="attempt-select"
                                    className="select-control"
                                    value={selectedAttempt?.id ?? ""}
                                    onChange={(event) => setSelectedAttemptId(event.target.value)}
                                  >
                                    {attempts.map((attempt) => {
                                      const snapshotLabel =
                                        detail.inventory.find((item) => item.id === attempt.snapshot_id)?.label ??
                                        "snapshot";
                                      const outcomeText =
                                        attempt.outcome === null
                                          ? "running"
                                          : attempt.outcome === "passed"
                                            ? "passed"
                                            : attempt.outcome === "failed"
                                              ? `failed (${categoryLabel(attempt.error_category)})`
                                              : `infrastructure error (${categoryLabel(attempt.error_category)})`;
                                      return (
                                        <option key={attempt.id} value={attempt.id}>
                                          #{attempt.sequence} ·{" "}
                                          {attempt.kind === "reconstruction" ? "reconstruction · " : "base · "}
                                          {snapshotLabel} · {outcomeText}
                                          {attempt.retry > 0 ? " · retry" : ""}
                                        </option>
                                      );
                                    })}
                                  </select>
                                  <ChevronIcon />
                                </div>
                              </div>
                            ) : null}
                          </div>

                          {selectedAttempt ? (
                            <>
                              <dl className="meta-grid meta-grid-4">
                                <div>
                                  <dt className="meta-label">Snapshot</dt>
                                  <dd>
                                    {detail.inventory.find((item) => item.id === selectedAttempt.snapshot_id)?.label ??
                                      "—"}
                                  </dd>
                                </div>
                                <div>
                                  <dt className="meta-label">Outcome</dt>
                                  <dd>
                                    <AttemptOutcomeBadge attempt={selectedAttempt} />
                                  </dd>
                                </div>
                                <div>
                                  <dt className="meta-label">Measured attempt time</dt>
                                  <dd>{formatMs(selectedAttempt.elapsed_ms)}</dd>
                                </div>
                                <div>
                                  <dt className="meta-label">Cleanup</dt>
                                  <dd>
                                    {selectedAttempt.cleanup_status === "ok"
                                      ? "Scoped cleanup ok"
                                      : selectedAttempt.cleanup_status === "failed"
                                        ? "Cleanup failed — blocked"
                                        : "Cleanup pending"}
                                  </dd>
                                </div>
                              </dl>
                              <p className="muted-copy attempt-summary">
                                Sequence {selectedAttempt.sequence} · retry {selectedAttempt.retry} · reason{" "}
                                <code>{selectedAttempt.reason_code}</code> · {passedChecks} passed,{" "}
                                {failingChecks.length} failed, {skippedChecks} skipped checks.
                              </p>

                              {failingChecks.length > 0 ? (
                                <div className="check-failures">
                                  {failingChecks.map((check) => (
                                    <div key={`${check.name}-${check.expected}`} className="check-failure">
                                      <p className="finding-strong">
                                        {check.name}: {check.finding ?? "Check failed."}
                                      </p>
                                      <p>
                                        <span className="semibold">Expected:</span> {check.expected}
                                      </p>
                                      <p>
                                        <span className="semibold">Observed:</span> {check.observed}
                                      </p>
                                      {check.recommended_action ? (
                                        <p>
                                          <span className="semibold">Suggested action:</span>{" "}
                                          {check.recommended_action}
                                        </p>
                                      ) : null}
                                    </div>
                                  ))}
                                </div>
                              ) : null}

                              <EvidenceTable attempt={selectedAttempt} />
                            </>
                          ) : (
                            <p className="empty-note">
                              No attempts yet. Select a snapshot candidate through OpenClaw or the agent CLI; expected
                              and observed evidence appears here after each attempt.
                            </p>
                          )}
                        </div>
                      </details>

                      <details className="disclosure nested-disclosure">
                        <summary>
                          <span className="summary-label">Backup receipts &amp; inventory</span>
                          <span className="summary-count">
                            {receiptSnapshotList.length} snapshot{receiptSnapshotList.length === 1 ? "" : "s"}
                          </span>
                        </summary>
                        <div className="disclosure-body">
                          <p className="muted-copy">
                            Creation and restore verification are displayed separately. A green job receipt means{" "}
                            <code>pg_dump</code> succeeded — it does not mean the snapshot restores or that customers
                            can download invoices.
                          </p>
                          {challengeSelected ? (
                            <p className="inline-note">
                              Restore verification applies to the run-scoped challenge copies. Revealed injected faults
                              and source comparisons are in the blind challenge audit below.
                            </p>
                          ) : (
                            <div className="scenario-switch" role="group" aria-label="Fixture scenario for receipts">
                              {SCENARIO_OPTIONS.map((option) => {
                                const active = option.value === viewedScenario;
                                return (
                                  <button
                                    key={option.value}
                                    type="button"
                                    aria-pressed={active}
                                    onClick={() => selectScenario(option.value)}
                                    className={`scenario-button ${active ? "is-active" : ""}`}
                                  >
                                    {option.label}
                                  </button>
                                );
                              })}
                              <span className="muted-copy">{receiptNote}</span>
                            </div>
                          )}
                          <ReceiptsTable
                            snapshots={receiptSnapshotList}
                            verificationBySnapshot={verificationBySnapshot}
                            hasSelectedRun={Boolean(run)}
                            runScenario={run?.scenario ?? null}
                            viewedScenario={viewedScenario}
                            isChallenge={challengeSelected}
                          />
                        </div>
                      </details>

                      {detail.challenge ? (
                        <ChallengeView detail={detail} pendingChallenge={pendingToDisplay} />
                      ) : null}

                      <details className="disclosure nested-disclosure">
                        <summary>
                          <span className="summary-label">Activity log</span>
                          <span className="summary-count">
                            {detail.events.length} event{detail.events.length === 1 ? "" : "s"}
                          </span>
                        </summary>
                        <div className="disclosure-body">
                          <p className="muted-copy">Chronological, oldest first.</p>
                          <ActivityFeed events={detail.events} />
                        </div>
                      </details>

                      <details className="disclosure nested-disclosure">
                        <summary>
                          <span className="summary-label">Next decision &amp; agent bounds</span>
                          <span className="summary-count">
                            {detail.next.actions.length} next action{detail.next.actions.length === 1 ? "" : "s"}
                          </span>
                        </summary>
                        <div className="disclosure-body">
                          <NextDecisionDetails detail={detail} />
                        </div>
                      </details>

                      <details className="disclosure nested-disclosure">
                        <summary>
                          <span className="summary-label">Method, timings &amp; limits</span>
                          <span className="summary-count">
                            {limitationsCount} note{limitationsCount === 1 ? "" : "s"}
                          </span>
                        </summary>
                        <div className="disclosure-body">
                          <LimitationsDetails verdict={verdict} fixtureClock={fixtureClock} />
                        </div>
                      </details>
                    </div>
                  </div>
                </details>
              </section>
            ) : null}
          </>
        )}
      </main>

      <footer className="site-footer">
        <div className="footer-inner">
          <p>ClawBack · Invoice recovery check · Practice files only · Read-only page.</p>
        </div>
      </footer>
    </div>
  );
}
