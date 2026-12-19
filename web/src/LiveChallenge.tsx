import { useCallback, useEffect, useMemo, useState } from "react";
import type { FormEvent } from "react";
import {
  ApiClientError,
  ApiUnreachableError,
  fetchLiveStatus,
  startLiveChallenge,
  type LiveLaunchInfo,
  type LiveStatus,
  type RunSummary,
} from "./api";

interface LiveChallengeProps {
  runs: RunSummary[];
  activeRun: RunSummary | null;
  unreachable: boolean;
  onSelectRun: (run: RunSummary) => void;
  onRefreshRuns: () => Promise<void>;
}

function disabledReasonCopy(reason: string | null): string {
  if (reason === "access_code_missing" || reason === "access_code_unsafe") {
    return "Live runs are not switched on for this server yet. The recorded checks still work.";
  }
  if (reason === "openclaw_missing") {
    return "Live runs are not available on this server right now. The recorded checks still work.";
  }
  return "Live runs are not available right now. The recorded checks still work.";
}

function runFinishedCopy(run: RunSummary): string {
  switch (run.status) {
    case "verified":
      return "Finished — a backup passed and the invoices were recovered.";
    case "exhausted":
      return "Finished — no tested backup passed.";
    case "incomplete":
      return "Finished — some invoice files could not be repaired.";
    case "inconclusive":
      return "Finished — no clear verdict because of a server problem.";
    case "interrupted":
      return "Stopped before finishing.";
    default:
      return "Finished.";
  }
}

function runFinishedTone(run: RunSummary): string {
  if (run.status === "verified") return "badge-good";
  if (run.status === "incomplete" || run.status === "inconclusive") return "badge-warn";
  return "badge-neutral";
}

export default function LiveChallenge({
  runs,
  activeRun,
  unreachable,
  onSelectRun,
  onRefreshRuns,
}: LiveChallengeProps) {
  const [status, setStatus] = useState<LiveStatus | null>(null);
  const [statusError, setStatusError] = useState(false);
  const [accessCode, setAccessCode] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [launch, setLaunch] = useState<LiveLaunchInfo | null>(null);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [launchStalled, setLaunchStalled] = useState(false);

  const reloadStatus = useCallback(async (): Promise<LiveStatus | null> => {
    try {
      const next = await fetchLiveStatus();
      setStatus(next);
      setStatusError(false);
      return next;
    } catch {
      setStatusError(true);
      return null;
    }
  }, []);

  useEffect(() => {
    void reloadStatus();
  }, [reloadStatus, runs.length]);

  const linkedRun = useMemo(() => {
    if (!launch) return null;
    return (
      runs.find((item) => item.id === launch.run_id || item.challenge_id === launch.challenge_id) ?? null
    );
  }, [launch, runs]);
  const linkedRunId = linkedRun?.id ?? null;
  const linkedRunActive = linkedRun ? linkedRun.status === "queued" || linkedRun.status === "active" : false;
  const linkedRunTerminal = linkedRun !== null && !linkedRunActive;
  const activeLaunch = status?.active_launch ?? null;
  const stillStarting = launch !== null && !linkedRun && !launchStalled && activeLaunch === null;
  const shouldPoll = Boolean(activeLaunch) || Boolean(activeRun) || Boolean(launch && !linkedRunTerminal);

  useEffect(() => {
    if (!shouldPoll) return;
    let ticks = 0;
    const timer = window.setInterval(() => {
      ticks += 1;
      void reloadStatus().then((next) => {
        if (!next) return;
        if (stillStarting && ticks >= 15 && !next.active_launch && !next.active_run_id) {
          setLaunchStalled(true);
          setFeedback("The live run did not start. Please try again in a moment.");
          return;
        }
        if ((next.active_launch?.run_id || next.active_run_id) && !linkedRunId) {
          void onRefreshRuns();
        }
      });
    }, 2000);
    return () => window.clearInterval(timer);
  }, [shouldPoll, stillStarting, linkedRunId, reloadStatus, onRefreshRuns]);

  const enabled = status?.enabled ?? false;
  const paused = enabled && status !== null && status.remaining_today <= 0;
  const running = enabled && linkedRunActive;
  const finished = linkedRunTerminal && linkedRun !== null;
  const starting =
    enabled &&
    !running &&
    !linkedRunTerminal &&
    (Boolean(activeLaunch) || (launch !== null && !launchStalled));
  const otherBusy = enabled && !starting && !running && !finished && activeRun !== null;
  const canSubmit = enabled && !paused && !starting && !running && !finished && !otherBusy && !submitting;

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const code = accessCode.trim();
    if (!code || submitting) return;
    setSubmitting(true);
    setFeedback(null);
    setLaunchStalled(false);
    try {
      const result = await startLiveChallenge(code);
      setLaunch(result.launch);
      setAccessCode("");
      setFeedback("OpenClaw is starting the live check. This page updates as it runs.");
      void reloadStatus();
      void onRefreshRuns();
    } catch (error) {
      if (error instanceof ApiClientError) {
        if (error.code === "invalid_access_code") {
          setFeedback("That access code wasn’t accepted. Check the code in the DEV post and try again.");
        } else if (error.code === "live_daily_cap_reached") {
          setFeedback("Live runs are paused for today. The recorded checks above still work.");
          void reloadStatus();
        } else if (error.code === "live_ip_limit_reached") {
          setFeedback("Too many live runs from this connection. Try again in an hour.");
        } else if (error.code === "run_already_active") {
          setFeedback("A check is already running. It will appear on the dashboard when it starts.");
          void reloadStatus();
          void onRefreshRuns();
        } else if (error.code === "live_disabled") {
          setFeedback("Live runs are not available right now.");
          void reloadStatus();
        } else if (error.code === "live_insufficient_disk") {
          setFeedback("Live runs are paused for now while the server tidies up.");
        } else {
          setFeedback("The live check could not start. Please try again in a moment.");
        }
      } else if (error instanceof ApiUnreachableError) {
        setFeedback("Can’t reach the controller. Check your connection and try again.");
      } else {
        setFeedback("The live check could not start. Please try again in a moment.");
      }
    } finally {
      setSubmitting(false);
    }
  };

  let badgeLabel = "Ready";
  let badgeTone = "badge-neutral";
  if (statusError && status === null) {
    badgeLabel = "Checking…";
  } else if (status === null) {
    badgeLabel = "Checking…";
  } else if (!enabled) {
    badgeLabel = "Not available";
  } else if (finished && linkedRun) {
    badgeLabel = linkedRun.status === "verified" ? "Finished — recovered" : "Finished";
    badgeTone = runFinishedTone(linkedRun);
  } else if (running) {
    badgeLabel = "Running";
    badgeTone = "badge-info";
  } else if (starting) {
    badgeLabel = activeLaunch?.state === "running" ? "Running" : "Starting";
    badgeTone = "badge-info";
  } else if (paused) {
    badgeLabel = "Paused for today";
    badgeTone = "badge-warn";
  } else if (otherBusy) {
    badgeLabel = "Busy";
    badgeTone = "badge-warn";
  }

  return (
    <section
      id="live-challenge"
      tabIndex={-1}
      aria-labelledby="live-challenge-heading"
      className="card panel live-challenge"
    >
      <div className="live-head">
        <div>
          <p className="eyebrow">Live demo</p>
          <h2 id="live-challenge-heading" className="section-title">
            Run a live challenge
          </h2>
        </div>
        <span className={`badge ${badgeTone}`}>{badgeLabel}</span>
      </div>
      <p className="section-lede">
        Enter the access code from the DEV post. OpenClaw runs a fresh sealed blind check on this server, one at a time,
        and the result appears below.
      </p>

      {status === null ? (
        <p className="inline-note" role="status">
          {unreachable ? "Can’t reach the controller right now." : "Checking whether live runs are available…"}
        </p>
      ) : !enabled ? (
        <p className="inline-note">{disabledReasonCopy(status.disabled_reason)}</p>
      ) : finished && linkedRun ? (
        <div className="live-status-row" role="status">
          <p className="inline-note">{runFinishedCopy(linkedRun)}</p>
          <button
            type="button"
            className="button button-ghost button-small"
            onClick={() => onSelectRun(linkedRun)}
          >
            View this check
          </button>
        </div>
      ) : running || starting ? (
        <div className="live-status-row" role="status">
          <p className="inline-note">
            {starting
              ? "Starting OpenClaw and sealing a new blind challenge…"
              : "A live check is running now. The dashboard follows it automatically."}
          </p>
          {linkedRun ? (
            <button
              type="button"
              className="button button-ghost button-small"
              onClick={() => onSelectRun(linkedRun)}
            >
              Watch this check
            </button>
          ) : null}
        </div>
      ) : paused ? (
        <p className="inline-note" role="status">
          Live runs are paused for today. The recorded checks above still work.
        </p>
      ) : otherBusy ? (
        <div className="live-status-row" role="status">
          <p className="inline-note">Another check is running right now. Finish it before starting a live one.</p>
          <button
            type="button"
            className="button button-ghost button-small"
            onClick={() => {
              if (activeRun) onSelectRun(activeRun);
            }}
          >
            View running check
          </button>
        </div>
      ) : (
        <form className="live-form" onSubmit={(event) => void handleSubmit(event)}>
          <label htmlFor="live-access-code" className="field-label">
            Access code
          </label>
          <div className="live-form-row">
            <input
              id="live-access-code"
              className="text-input"
              type="text"
              name="access_code"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              value={accessCode}
              onChange={(event) => setAccessCode(event.target.value)}
              disabled={submitting}
              aria-describedby="live-challenge-help"
            />
            <button
              type="submit"
              className={`button button-primary${submitting ? " is-loading" : ""}`}
              disabled={!canSubmit || accessCode.trim().length === 0}
            >
              {submitting ? "Starting…" : "Run"}
            </button>
          </div>
          <p id="live-challenge-help" className="inline-note">
            Live runs usually take 1–3 minutes. {status.remaining_today} of {status.daily_cap} left today.
          </p>
        </form>
      )}

      {feedback ? (
        <p className="inline-note live-feedback" role="status">
          {feedback}
        </p>
      ) : null}
    </section>
  );
}
