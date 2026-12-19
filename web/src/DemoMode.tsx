import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { RunDetail, RunSummary } from "./api";
import { Badge } from "./RecoverySummary";
import {
  DEMO_STEP_COUNT,
  derivePrimaryEvidence,
  deriveStoryTourFacts,
  discoverDemoCatalog,
  markDemoIntroSeen,
} from "./demo";
import type { DemoCatalog, DemoCatalogData, DemoRoute, PrimaryEvidence } from "./demo";
import { billNumberLabel, shortAgeLabel } from "./plainLanguage";
import { STORY_STEP_NAMES, StoryStepBody, storyStepHeadline } from "./StoryTour";
import { BillArt, HowItWorksSteps } from "./TutorialSteps";

interface DemoModeProps {
  initialView: DemoRoute;
  runs: RunSummary[];
  historyLoading: boolean;
  onExitDemo: (primaryRunId?: string | null) => void;
  onTryLiveRun: (primaryRunId?: string | null) => void;
  onRouteChange: (route: DemoRoute) => void;
}

function introTileAge(captureTime: string | null | undefined, index: number, referenceTime: string | null): string {
  const captured = captureTime ? Date.parse(captureTime) : Number.NaN;
  const reference = referenceTime ? Date.parse(referenceTime) : Number.NaN;
  if (Number.isNaN(captured) || Number.isNaN(reference)) {
    return shortAgeLabel(index);
  }
  return shortAgeLabel(Math.max(0, Math.round((reference - captured) / 86_400_000)));
}

export function AppHeader({ children }: { children?: ReactNode }) {
  return (
    <header className="site-header">
      <div className="app-header">
        <div className="brand">
          <span aria-hidden="true" className="brand-mark">
            <svg viewBox="0 0 24 24" className="brand-icon" fill="none" stroke="currentColor" strokeWidth="2">
              <path d="M12 3 4.5 6v5.5c0 4.4 3.1 8.2 7.5 9.5 4.4-1.3 7.5-5.1 7.5-9.5V6L12 3Z" />
              <path d="m8.5 12 2.4 2.4 4.6-4.8" />
            </svg>
          </span>
          <span className="brand-name">ClawBack</span>
        </div>
        <div className="app-header-actions">
          <Badge tone="neutral">Practice data</Badge>
          {children}
        </div>
      </div>
    </header>
  );
}

function IntroVisual({
  evidence,
  billFilename,
  referenceTime,
  loading,
}: {
  evidence: PrimaryEvidence | null;
  billFilename: string | null;
  referenceTime: string | null;
  loading: boolean;
}) {
  const captionId = useId();
  const receipts = evidence
    ? [...evidence.receipts].sort((left, right) => left.dayIndex - right.dayIndex)
    : [];
  const count = receipts.length;
  return (
    <figure className="card intro-visual" aria-labelledby={captionId}>
      <div className="intro-stage" aria-hidden="true">
        <div className="intro-bill">
          <BillArt className="intro-bill-art" />
          <span className="intro-bill-number">{billFilename ? billNumberLabel(billFilename) : "The invoice"}</span>
          <span className="intro-bill-sub">Needed today</span>
        </div>
        <div className="intro-copies">
          <p className="intro-copies-title">{count > 0 ? `${count} saved copies` : "Saved copies"}</p>
          <ol className="intro-copy-strip" role="list">
            {loading
              ? Array.from({ length: 7 }, (_, index) => (
                  <li key={index} className="intro-tile is-skeleton">
                    <span className="skeleton-line skeleton-title" />
                    <span className="skeleton-line skeleton-age" />
                  </li>
                ))
              : receipts.map((receipt, index) => (
                  <li key={receipt.snapshotId} className={`intro-tile${index === 0 ? " is-newest" : ""}`}>
                    <span className="intro-tile-num">Copy {index + 1}</span>
                    <span className="intro-tile-age">{introTileAge(receipt.captureTime, index, referenceTime)}</span>
                  </li>
                ))}
          </ol>
        </div>
      </div>
      <figcaption id={captionId} className="intro-caption">
        The story: one invoice, 7 saved copies, one from each day.
      </figcaption>
    </figure>
  );
}

export default function DemoMode({
  initialView,
  runs,
  historyLoading,
  onExitDemo,
  onTryLiveRun,
  onRouteChange,
}: DemoModeProps) {
  const [screen, setScreen] = useState<DemoRoute>(initialView === "tour" ? "tour" : "intro");
  const [step, setStep] = useState(0);
  const [catalog, setCatalog] = useState<DemoCatalog>({
    status: "loading",
    primary: null,
    incomplete: null,
  });
  const [discoveryNonce, setDiscoveryNonce] = useState(0);
  const cacheRef = useRef<Map<string, RunDetail>>(new Map());
  const runsRef = useRef(runs);
  runsRef.current = runs;
  const discoverySeqRef = useRef(0);
  const screenHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const stepHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const historySignature = runs
    .map((run) => `${run.id}:${run.status}:${run.verdict?.outcome ?? ""}`)
    .join(",");
  const historySignatureRef = useRef(historySignature);
  historySignatureRef.current = historySignature;
  const discoverySignatureRef = useRef(historySignature);

  useEffect(() => {
    if (historyLoading) {
      return;
    }
    discoverySignatureRef.current = historySignatureRef.current;
    const seq = ++discoverySeqRef.current;
    setCatalog((previous) => ({ ...previous, status: "loading" }));
    const apply = (data: DemoCatalogData) => {
      if (seq !== discoverySeqRef.current) {
        return;
      }
      setCatalog({ status: "ready", ...data });
    };
    discoverDemoCatalog(runsRef.current, cacheRef.current, {
      isCurrent: () => seq === discoverySeqRef.current,
    })
      .then(apply)
      .catch(() => {
        if (seq !== discoverySeqRef.current) {
          return;
        }
        setCatalog({ status: "ready", primary: null, incomplete: null });
      });
    return () => {
      if (discoverySeqRef.current === seq) {
        discoverySeqRef.current += 1;
      }
    };
  }, [historyLoading, discoveryNonce]);

  useEffect(() => {
    if (screen === "tour") {
      return;
    }
    if (discoverySignatureRef.current === historySignature) {
      return;
    }
    discoverySignatureRef.current = historySignature;
    setDiscoveryNonce((value) => value + 1);
  }, [historySignature, screen]);

  useEffect(() => {
    onRouteChange(screen === "tour" ? "tour" : "intro");
  }, [screen, onRouteChange]);

  useEffect(() => {
    if (screen !== "tour") {
      return;
    }
    const frame = window.requestAnimationFrame(() => {
      stepHeadingRef.current?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [screen, step]);

  useEffect(() => {
    if (screen === "tour") {
      return;
    }
    const frame = window.requestAnimationFrame(() => {
      screenHeadingRef.current?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [screen]);

  useEffect(
    () => () => {
      discoverySeqRef.current += 1;
    },
    [],
  );

  const mainCase = catalog.primary;
  const mainDetail = mainCase?.detail ?? null;
  const primaryEvidence = useMemo(
    () => (mainDetail ? derivePrimaryEvidence(mainDetail) : null),
    [mainDetail],
  );
  const storyFacts = useMemo(() => deriveStoryTourFacts(mainDetail), [mainDetail]);

  const goTour = useCallback(() => {
    markDemoIntroSeen();
    setStep(0);
    setScreen("tour");
  }, []);

  const goToIntro = useCallback(() => {
    setScreen("intro");
  }, []);

  const skipToResults = useCallback(() => {
    onExitDemo(catalog.primary?.run.id ?? null);
  }, [catalog.primary, onExitDemo]);

  const tryLiveRun = useCallback(() => {
    onTryLiveRun(catalog.primary?.run.id ?? null);
  }, [catalog.primary, onTryLiveRun]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) {
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        skipToResults();
        return;
      }
      if (screen !== "tour") {
        return;
      }
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
        return;
      }
      const target = event.target;
      if (
        target instanceof Element &&
        target.closest("input, select, textarea, pre, .table-shell, [contenteditable='true']")
      ) {
        return;
      }
      event.preventDefault();
      if (event.key === "ArrowLeft") {
        setStep((current) => Math.max(0, current - 1));
      } else {
        setStep((current) => Math.min(DEMO_STEP_COUNT - 1, current + 1));
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [screen, skipToResults]);

  const storyLoading = screen === "tour" && !mainCase && catalog.status === "loading";
  const isFinalStep = step === DEMO_STEP_COUNT - 1;
  const stepTitle = storyLoading ? "Loading the saved story…" : storyStepHeadline(step, storyFacts);
  const baseAnnouncement =
    screen === "intro"
      ? "Practice story introduction."
      : storyLoading
        ? stepTitle
        : `Step ${step + 1} of ${DEMO_STEP_COUNT}: ${stepTitle}`;

  const topbar = (
    <AppHeader>
      <span className={screen === "intro" ? "tour-progress tour-progress-intro" : "tour-progress"}>
        {screen === "intro" ? `1-minute tour · ${DEMO_STEP_COUNT} steps` : `Step ${step + 1} of ${DEMO_STEP_COUNT}`}
      </span>
      <button type="button" className="button button-ghost button-small" onClick={skipToResults}>
        Skip to results
      </button>
    </AppHeader>
  );

  const liveRegion = (
    <div className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
      {baseAnnouncement}
    </div>
  );

  if (screen === "intro") {
    const introLoading = catalog.status === "loading";
    const startUnavailable = introLoading || !catalog.primary;
    return (
      <div className="story-shell">
        {topbar}
        {liveRegion}
        <article className="intro-page" aria-labelledby="demo-intro-title">
          <div className="intro-grid">
            <div className="intro-copy">
              <p className="intro-eyebrow">Backup recovery check · powered by OpenClaw</p>
              <h1 id="demo-intro-title" ref={screenHeadingRef} tabIndex={-1} className="intro-title">
                Your backups say “saved”. Can you really get your files back?
              </h1>
              <p className="intro-lede">
                Many businesses save a copy of their files every day. A copy can say “saved” and still be broken.
                ClawBack opens each copy and checks every file. When a file is broken, the OpenClaw agent searches older
                copies for a good one, and ClawBack builds a fixed copy you can trust.
              </p>
              <div className="intro-actions">
                <button
                  type="button"
                  className={`button button-primary button-xl${introLoading ? " is-loading" : ""}`}
                  onClick={goTour}
                  disabled={startUnavailable}
                  aria-busy={introLoading || undefined}
                  aria-describedby={startUnavailable ? "intro-start-note" : undefined}
                >
                  {introLoading ? (
                    <>
                      <span className="spinner" aria-hidden="true" />
                      Loading…
                    </>
                  ) : (
                    "Start the 1-minute tour"
                  )}
                </button>
                <button type="button" className="button button-ghost button-xl" onClick={skipToResults}>
                  Skip to results
                </button>
              </div>
              {introLoading ? (
                <p id="intro-start-note" className="intro-status" role="status">
                  Checking saved results on this computer…
                </p>
              ) : !catalog.primary ? (
                <p id="intro-start-note" className="intro-status">
                  No saved story is ready here yet. You can still skip to the results.
                </p>
              ) : null}
              <section className="intro-how" aria-labelledby="intro-how-title">
                <h2 id="intro-how-title" className="intro-how-title">
                  How it works
                </h2>
                <HowItWorksSteps />
              </section>
              <p className="intro-note">
                <svg aria-hidden="true" viewBox="0 0 24 24" className="intro-note-icon">
                  <circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" strokeWidth="1.8" />
                  <path d="M12 11v6m0-9.2v.2" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
                </svg>
                <span>
                  <span className="semibold">What you’ll see:</span> A 1-minute story from a check that already ran on
                  this computer: a shop needs Invoice #0002 back.
                </span>
              </p>
            </div>
            <IntroVisual
              evidence={primaryEvidence}
              billFilename={primaryEvidence?.failedFiles[0] ?? null}
              referenceTime={mainDetail?.run.reference_time ?? mainDetail?.run.fixture_clock ?? null}
              loading={introLoading}
            />
          </div>
        </article>
      </div>
    );
  }

  return (
    <div className="story-shell">
      {topbar}
      {liveRegion}
      <article className="story-page story-page-tour" aria-labelledby="demo-step-title">
        <section className="card step-card">
          {!storyLoading ? (
            <div className="step-progress">
              <p id="demo-progress-label" className="step-progress-count">
                Step {step + 1} of {DEMO_STEP_COUNT}
              </p>
              <ol className="step-progress-list" aria-labelledby="demo-progress-label">
                {STORY_STEP_NAMES.map((name, index) => (
                  <li
                    key={name}
                    className={`step-progress-item${index < step ? " is-done" : ""}${
                      index === step ? " is-current" : ""
                    }`}
                    aria-current={index === step ? "step" : undefined}
                  >
                    <span className="step-progress-bar" aria-hidden="true" />
                    <span className="step-progress-label">{name}</span>
                  </li>
                ))}
              </ol>
            </div>
          ) : null}
          <h1 id="demo-step-title" ref={stepHeadingRef} tabIndex={-1} className="step-title">
            {stepTitle}
          </h1>

          {storyLoading ? (
            <div className="state-panel" role="status">
              <p className="result-lede">Reading saved results from this computer.</p>
            </div>
          ) : (
            <StoryStepBody step={step} facts={storyFacts} />
          )}

          {!storyLoading ? (
            <nav className="story-nav" aria-label="Story steps">
              <button
                type="button"
                className="button button-ghost"
                onClick={step === 0 ? goToIntro : () => setStep((current) => Math.max(0, current - 1))}
              >
                Back
              </button>
              {isFinalStep ? (
                <div className="story-nav-next">
                  <button type="button" className="button button-ghost" onClick={tryLiveRun}>
                    Try a live run
                  </button>
                  <button type="button" className="button button-primary story-next" onClick={skipToResults}>
                    See the full results
                  </button>
                </div>
              ) : (
                <div className="story-nav-next">
                  <button
                    type="button"
                    className="button button-primary story-next"
                    onClick={() => setStep((current) => Math.min(DEMO_STEP_COUNT - 1, current + 1))}
                  >
                    Next
                    <svg aria-hidden="true" viewBox="0 0 20 20" className="button-icon">
                      <path
                        d="M4 10h12m0 0-4.5-4.5M16 10l-4.5 4.5"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="1.8"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      />
                    </svg>
                  </button>
                </div>
              )}
            </nav>
          ) : null}
        </section>
      </article>
    </div>
  );
}
