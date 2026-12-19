import type { ReactNode } from "react";
import type { Attempt, Check, RunDetail } from "./api";
import {
  capitalizeFirst,
  challengeResultCopy,
  donorIsVerified,
  incompleteResultCopy,
  naturalBackupLabel,
  verifiedReconstructedResultCopy,
} from "./Challenge";
import type { ResultCopy, ResultTone } from "./Challenge";
import {
  allCountsVerified,
  billNumberLabel,
  copyAgeFromNatural,
  numberWord,
  plainMissingBillsExplanation,
  plainStatusTagForVerdict,
  plural,
} from "./plainLanguage";

const UTC_FORMATTER = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  day: "2-digit",
  month: "short",
  year: "numeric",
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

function formatBytes(value: number): string {
  if (value < 1024) {
    return `${value} B`;
  }
  if (value < 1024 * 1024) {
    return `${(value / 1024).toFixed(1)} KB`;
  }
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

function uniqueStrings(values: Array<string | null | undefined>): string[] {
  return Array.from(new Set(values.filter((value): value is string => Boolean(value))));
}

export function Badge({ tone, children }: { tone: ResultTone; children: ReactNode }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

function checkOutcomeBadge(check: Check) {
  if (check.outcome === "pass") {
    return (
      <Badge tone="good">
        <span aria-hidden="true">✓</span> Pass
      </Badge>
    );
  }
  if (check.outcome === "fail") {
    return (
      <Badge tone="bad">
        <span aria-hidden="true">✕</span> Fail
      </Badge>
    );
  }
  return <Badge tone="neutral">Skipped</Badge>;
}

export function EvidenceTable({ attempt }: { attempt: Attempt }) {
  const orderedChecks = [...attempt.checks].sort(
    (left, right) => Number(right.outcome === "fail") - Number(left.outcome === "fail"),
  );
  return (
    <div className="table-shell" role="region" aria-labelledby="evidence-caption" tabIndex={0}>
      <table className="data-table">
        <caption id="evidence-caption" className="table-caption">
          Attempt {attempt.sequence} checks — expected and observed evidence
        </caption>
        <thead>
          <tr>
            <th scope="col">Check</th>
            <th scope="col">Phase</th>
            <th scope="col">Expected</th>
            <th scope="col">Observed</th>
            <th scope="col">Result</th>
            <th scope="col">Finding and suggested action</th>
          </tr>
        </thead>
        <tbody>
          {orderedChecks.map((check) => (
            <tr key={`${attempt.id}-${check.name}-${check.outcome}-${check.observed}`}>
              <th scope="row" className="hash mono">
                {check.name}
              </th>
              <td data-label="Phase">{check.phase}</td>
              <td data-label="Expected" className="hash mono">
                {check.expected}
              </td>
              <td data-label="Observed" className="hash mono">
                {check.observed}
              </td>
              <td data-label="Result">{checkOutcomeBadge(check)}</td>
              <td data-label="Finding and suggested action">
                {check.outcome === "fail" ? (
                  <div className="cell-stack">
                    <p className="finding-strong">{check.finding ?? "Check failed."}</p>
                    {check.recommended_action ? (
                      <p>
                        <span className="semibold">Suggested action:</span> {check.recommended_action}
                      </p>
                    ) : null}
                  </div>
                ) : (
                  <span className="muted-copy">—</span>
                )}
              </td>
            </tr>
          ))}
          {attempt.checks.length === 0 ? (
            <tr>
              <td colSpan={6} className="muted-copy">
                No checks have been persisted for this attempt yet.
              </td>
            </tr>
          ) : null}
        </tbody>
      </table>
    </div>
  );
}

function DownloadIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className="button-icon">
      <path
        d="M12 3v12m0 0 4-4m-4 4-4-4M5 20h14"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function FileIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className="file-icon">
      <path
        d="M6 3h8l4 4v14H6z"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinejoin="round"
      />
      <path
        d="M14 3v4h4M9 12h6M9 16h6"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function ProofPanel({ detail }: { detail: RunDetail | null }) {
  const proof = detail?.proof ?? null;
  const verdict = detail?.verdict ?? null;
  const run = detail?.run ?? null;
  if (proof?.available && proof.url) {
    return (
      <section className="card download-panel proof-panel has-proof" aria-labelledby="proof-heading">
        <div className="side-panel-head">
          <h2 id="proof-heading" className="side-title">
            Recovered invoice
          </h2>
          <Badge tone="good">Verified</Badge>
        </div>
        <div className="proof-file-row">
          <span className="proof-file-icon" aria-hidden="true">
            <FileIcon />
          </span>
          <div className="proof-file-meta">
            <p className="proof-filename">{proof.filename}</p>
            <p className="proof-size">
              {formatBytes(proof.byte_size)} ·{" "}
              {proof.recovery_basis === "reconstructed"
                ? "Repaired invoice from this check"
                : "Invoice from the checked copy"}
            </p>
          </div>
        </div>
        <a href={proof.url} download={proof.filename} className="button button-primary download-button">
          <DownloadIcon />
          Download PDF
        </a>
        <details className="disclosure inline-disclosure proof-disclosure">
          <summary>
            <span>Show file details</span>
          </summary>
          <div className="proof-details-body">
            <dl className="proof-facts">
              <div>
                <dt>Invoice ID</dt>
                <dd className="mono hash">{proof.invoice_id}</dd>
              </div>
              <div>
                <dt>Size</dt>
                <dd>{formatBytes(proof.byte_size)}</dd>
              </div>
              <div>
                <dt>SHA-256</dt>
                <dd className="mono hash">{proof.sha256}</dd>
              </div>
              <div>
                <dt>Captured</dt>
                <dd>{formatUtc(proof.captured_at)}</dd>
              </div>
            </dl>
            <p className="proof-note">{proof.label}</p>
            {run ? (
              <a href={`/api/runs/${run.id}/report`} className="text-link">
                View structured report (JSON)
              </a>
            ) : null}
          </div>
        </details>
      </section>
    );
  }

  let message: string;
  if (!detail) {
    message = "No invoice can be downloaded yet. One will appear here after a check passes.";
  } else if (proof?.expired) {
    message = "The saved invoice file has expired. The result and checks are still kept below.";
  } else if (proof) {
    message = "No invoice file is kept on this computer for this check. The result below is still saved.";
  } else if (verdict?.outcome === "incomplete") {
    message = "No invoice is ready to download because at least one invoice is still missing or not checked.";
  } else if (verdict?.outcome === "exhausted") {
    message = "No invoice is ready to download because no copy passed every check.";
  } else if (verdict?.outcome === "inconclusive") {
    message = "No invoice is ready to download because the check could not finish.";
  } else if (verdict?.outcome === "interrupted") {
    message = "No invoice is ready to download because the check stopped early.";
  } else if (verdict?.outcome === "verified") {
    message = "No invoice file was saved for this check.";
  } else {
    message = "No invoice is ready yet. One will appear here after the check passes.";
  }
  return (
    <section className="card download-panel proof-panel is-empty" aria-label="Invoice download status">
      <div className="side-panel-head">
        <h2 className="side-title">Recovered invoice</h2>
      </div>
      <p className="proof-muted">{message}</p>
    </section>
  );
}

export function resultCopyFor(detail: RunDetail): ResultCopy {
  const challengeCopy = challengeResultCopy(detail);
  if (challengeCopy) {
    return challengeCopy;
  }
  const verdict = detail.verdict;
  const run = detail.run;

  if (!verdict) {
    if (run.stale) {
      return {
        tone: "warn",
        tag: "Still checking",
        headline: "This check stopped updating",
        lede: "No new progress has been saved for a while. It may still be running, or it may have stopped.",
        nextAction: "Ask the operator to check it, then reload this page.",
      };
    }
    if (run.status === "queued") {
      return {
        tone: "info",
        tag: "Still checking",
        headline: "Waiting to start",
        lede: "This check is next in line. Stay on this page and it will update on its own.",
        nextAction: "Leave this page open.",
      };
    }
    return {
      tone: "info",
      tag: "Still checking",
      headline: "Still checking",
      lede: "The check is running now. This page updates on its own.",
      nextAction: "Leave this page open.",
    };
  }

  const basis = verdict.recovery_basis ?? verdict.recovery?.basis ?? null;

  if (verdict.outcome === "verified") {
    if (basis === "reconstructed") {
      return verifiedReconstructedResultCopy(detail);
    }
    const snapshot = verdict.verified_snapshot;
    const backupNatural = naturalBackupLabel(detail, snapshot?.snapshot_id, snapshot?.label ?? null);
    const backupAge = copyAgeFromNatural(backupNatural);
    const recovered = verdict.invoices_in_recovered;
    const reference = verdict.invoices_in_reference;
    const missing = verdict.missing_invoice_count;
    const targetMissed = verdict.target_met === false;
    const hasGap = missing !== null && missing > 0;
    const header = backupAge === "newest copy" ? "The newest copy" : `The ${backupAge}`;
    const sentences = [`${header} passed every check.`];
    if (recovered !== null && reference !== null && !hasGap) {
      sentences.push("The app opened every invoice.");
    }
    const gapSentence = plainMissingBillsExplanation(missing, backupNatural);
    if (gapSentence) {
      sentences.push(gapSentence);
    }
    const proofReady = Boolean(detail.proof?.available && detail.proof.url);
    let nextAction: string;
    if (hasGap || targetMissed) {
      nextAction = "Ask the shop for the invoices that are not in this copy.";
    } else if (proofReady) {
      nextAction = "Download one checked invoice on this page.";
    } else {
      nextAction = "No action needed. The result is saved above.";
    }
    let headline = "All invoices found and checked";
    if (recovered !== null && reference !== null) {
      headline =
        recovered === reference
          ? `All ${reference} invoices found and checked`
          : `${recovered} of ${reference} invoices found and checked`;
    }
    return {
      tone: hasGap || targetMissed ? "warn" : "good",
      tag: plainStatusTagForVerdict(verdict),
      headline,
      lede: sentences.join(" "),
      nextAction,
    };
  }

  if (verdict.outcome === "exhausted") {
    const tested = Math.max(
      detail.attempts.length,
      detail.inventory.filter((snapshot) => snapshot.verification.state !== "untested").length,
    );
    const tried =
      tested > 0
        ? `We tried ${tested} ${plural(tested, "copy", "copies")}.`
        : "Every copy we could check failed.";
    return {
      tone: "bad",
      tag: "No usable copy was found",
      headline: "No copy passed every check",
      lede: `${tried} Each one failed at least one check. This does not mean the invoices are gone for good.`,
      nextAction: "Ask the shop for the original invoices, then make a new copy and check again.",
    };
  }

  if (verdict.outcome === "incomplete") {
    return incompleteResultCopy(detail);
  }

  if (verdict.outcome === "interrupted") {
    return {
      tone: "warn",
      tag: "We couldn’t finish the check",
      headline: "The check stopped early",
      lede: "It stopped before we could confirm a working invoice.",
      nextAction: "Start the check again when you are ready.",
    };
  }

  if (verdict.outcome === "inconclusive") {
    return {
      tone: "warn",
      tag: "We couldn’t finish the check",
      headline: "The check could not finish",
      lede: "A technical problem got in the way. It is not a sign that a copy is broken.",
      nextAction: "Try the check again in a moment.",
    };
  }

  return {
    tone: "neutral",
    tag: "Saved result",
    headline: "The check has a saved result",
    lede: "This result is saved with a status this page does not recognize. Open the details for the full record.",
    nextAction: "Open the details below for the saved evidence.",
  };
}

interface StoryCard {
  key: string;
  step: string;
  title: string;
  metric?: string;
  body: string;
  tone: ResultTone;
}

function storyCardsFor(detail: RunDetail): StoryCard[] {
  const verdict = detail.verdict;
  if (!verdict) {
    return [];
  }
  const basis = verdict.recovery_basis ?? verdict.recovery?.basis ?? null;

  if (verdict.outcome === "verified") {
    if (basis === "reconstructed") {
      const recovery = verdict.recovery;
      const before = recovery?.before_counts ?? null;
      const after = recovery?.after_counts ?? null;
      const donors = recovery?.donors ?? [];
      const verifiedDonors = donors.filter(donorIsVerified);
      const backupAge = copyAgeFromNatural(
        naturalBackupLabel(
          detail,
          recovery?.base_snapshot_id ?? verdict.verified_snapshot?.snapshot_id,
          recovery?.base_label ?? verdict.verified_snapshot?.label ?? null,
        ),
      );
      const beforeText =
        before && before.verified_documents !== null && before.total_documents !== null
          ? `${before.verified_documents} of ${before.total_documents} invoices worked`
          : "Did not pass on its own";
      const afterText =
        after && after.verified_documents !== null && after.total_documents !== null
          ? `${after.verified_documents} of ${after.total_documents} invoices passed`
          : "Repaired copy passed";
      const donorsText =
        verifiedDonors.length > 0
          ? verifiedDonors
              .map((donor) => {
                const donorAge = copyAgeFromNatural(
                  naturalBackupLabel(detail, donor.donor_snapshot_id, donor.donor_label),
                );
                const source = donorAge === "newest copy" ? "the newest copy" : `the ${donorAge}`;
                return `${billNumberLabel(donor.filename)} from ${source}`;
              })
              .join("; ")
          : "No older-copy files were needed.";
      const opened = donors.length > 0 && donors.every((donor) => donor.downloaded);
      return [
        {
          key: "base",
          step: "1 · Newest copy",
          title: backupAge === "newest copy" ? "Newest copy" : capitalizeFirst(backupAge),
          metric: beforeText,
          body: "Still recorded as broken on its own.",
          tone: "bad",
        },
        {
          key: "donors",
          step: "2 · Older copies",
          title: `${verifiedDonors.length} good ${plural(verifiedDonors.length, "file")} found`,
          body: donorsText,
          tone: verifiedDonors.length > 0 ? "good" : "warn",
        },
        {
          key: "result",
          step: "3 · New copy",
          title: allCountsVerified(after) ? "Invoices checked" : "New copy checked",
          metric: afterText,
          body: opened ? "The newest list stayed. The app opened the fixed files." : "The newest list stayed.",
          tone: allCountsVerified(after) ? "good" : "warn",
        },
      ];
    }
    const snapshot = verdict.verified_snapshot;
    const backupAge = copyAgeFromNatural(
      naturalBackupLabel(detail, snapshot?.snapshot_id, snapshot?.label ?? null),
    );
    const recovered = verdict.invoices_in_recovered;
    const reference = verdict.invoices_in_reference;
    const metric =
      recovered !== null && reference !== null ? `${recovered} of ${reference} invoices` : "Checked invoices";
    const hasGap = (verdict.missing_invoice_count ?? 0) > 0 || verdict.target_met === false;
    return [
      {
        key: "copy",
        step: "1 · Checked copy",
        title: backupAge === "newest copy" ? "Newest copy" : capitalizeFirst(backupAge),
        body: "Passed the restore and opening checks.",
        tone: "good",
      },
      {
        key: "result",
        step: "2 · Result",
        title: hasGap ? "Some invoices are not in this copy" : "Every invoice found",
        metric,
        body: hasGap ? "The copy works, but it does not hold every expected invoice." : "The app opened the invoices.",
        tone: hasGap ? "warn" : "good",
      },
    ];
  }

  if (verdict.outcome === "incomplete") {
    const unresolved = verdict.unresolved_documents ?? [];
    const names = uniqueStrings(unresolved.map((item) => item.filename));
    const allMissing = unresolved.length > 0 && unresolved.every((item) => item.error_category === "missing_document");
    const probes = detail.probes ?? [];
    const donorIds = uniqueStrings(probes.map((probe) => probe.donor_snapshot_id));
    const matched = probes.some((probe) => probe.outcome === "valid");
    const allMissingProbes = probes.length > 0 && probes.every((probe) => probe.outcome === "missing");
    const unresolvedBaseIds = new Set(uniqueStrings(unresolved.map((item) => item.base_snapshot_id)));
    const olderIds = detail.inventory
      .filter((snapshot) => !unresolvedBaseIds.has(snapshot.id))
      .map((snapshot) => snapshot.id);
    const checkedAllOlder =
      allMissingProbes && olderIds.length > 0 && olderIds.every((id) => donorIds.includes(id));
    const first = unresolved[0];
    const baseAge = first
      ? copyAgeFromNatural(naturalBackupLabel(detail, first.base_snapshot_id, first.base_label))
      : "newest copy";
    const fileText =
      names.length === 0
        ? "invoice file"
        : names.length === 1
          ? billNumberLabel(names[0])
          : `${names.length} invoice files`;
    const olderMetric =
      probes.length === 0
        ? "Not checked"
        : checkedAllOlder
          ? `All ${numberWord(donorIds.length)} older ${plural(donorIds.length, "copy", "copies")}`
          : `${numberWord(donorIds.length)} older ${plural(donorIds.length, "copy", "copies")}`;
    let olderBody: string;
    if (probes.length === 0) {
      olderBody = "No older copies were checked for this invoice.";
    } else if (allMissingProbes) {
      olderBody = "None of the older copies had this invoice.";
    } else if (matched) {
      olderBody = "A matching copy turned up, but the whole set could not be fixed.";
    } else {
      olderBody = "No usable copy was found.";
    }
    return [
      {
        key: "base",
        step: "1 · Newest copy",
        title: baseAge === "newest copy" ? "Newest copy" : capitalizeFirst(baseAge),
        metric: names.length === 0 ? "Not complete" : allMissing ? `No file for ${fileText}` : `Did not match for ${fileText}`,
        body: allMissing
          ? "The list was there, but this invoice file was not."
          : "This invoice file did not pass its check.",
        tone: "bad",
      },
      {
        key: "older",
        step: "2 · Older copies",
        title: "Looked for another copy",
        metric: olderMetric,
        body: olderBody,
        tone: "warn",
      },
      {
        key: "result",
        step: "3 · Result",
        title: "The set is not complete",
        metric: names.length > 1 ? `${names.length} missing` : "Not finished",
        body: "No complete invoice set was confirmed. This does not mean the invoice is gone for good.",
        tone: "warn",
      },
    ];
  }

  if (verdict.outcome === "exhausted") {
    const tested = Math.max(
      detail.attempts.length,
      detail.inventory.filter((snapshot) => snapshot.verification.state !== "untested").length,
    );
    const failed = detail.attempts.filter((attempt) => attempt.outcome === "failed").length;
    return [
      {
        key: "tried",
        step: "1 · Copies tried",
        title: `${tested} ${plural(tested, "copy", "copies")} tried`,
        metric: failed > 0 ? `${failed} failed` : "All failed",
        body: "Every copy failed at least one check.",
        tone: "bad",
      },
      {
        key: "result",
        step: "2 · Result",
        title: "No usable copy",
        body: "Not finding one here does not mean the invoices are gone for good.",
        tone: "bad",
      },
    ];
  }

  if (verdict.outcome === "inconclusive" || verdict.outcome === "interrupted") {
    const stopped = verdict.outcome === "interrupted";
    return [
      {
        key: "state",
        step: "1 · Check",
        title: stopped ? "Stopped early" : "Could not finish",
        body: stopped ? "The check did not reach a result." : "A technical problem got in the way.",
        tone: "warn",
      },
      {
        key: "result",
        step: "2 · Result",
        title: "No working invoice confirmed",
        body: "This is not a sign that a copy is broken.",
        tone: "warn",
      },
    ];
  }

  return [];
}

function storyIconKind(index: number, total: number, tone: ResultTone): "bad" | "good" | "search" | "warn" {
  if (index > 0 && index < total - 1) {
    return "search";
  }
  if (tone === "bad") {
    return "bad";
  }
  if (tone === "good") {
    return "good";
  }
  return "warn";
}

function StoryIcon({ kind }: { kind: "bad" | "good" | "search" | "warn" }) {
  if (kind === "bad") {
    return (
      <svg aria-hidden="true" viewBox="0 0 24 24" className="story-icon-svg">
        <path d="m7 7 10 10M17 7 7 17" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />
      </svg>
    );
  }
  if (kind === "good") {
    return (
      <svg aria-hidden="true" viewBox="0 0 24 24" className="story-icon-svg">
        <path
          d="m5 12.5 4.5 4.5L19 7"
          fill="none"
          stroke="currentColor"
          strokeWidth="2.2"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  if (kind === "search") {
    return (
      <svg aria-hidden="true" viewBox="0 0 24 24" className="story-icon-svg">
        <circle cx="11" cy="11" r="6" fill="none" stroke="currentColor" strokeWidth="2" />
        <path d="m16 16 4.5 4.5" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
      </svg>
    );
  }
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className="story-icon-svg">
      <path
        d="M12 7v6m0 3.5v.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="2.2"
        strokeLinecap="round"
      />
    </svg>
  );
}

function RecoveryStory({ detail, copy }: { detail: RunDetail; copy: ResultCopy }) {
  const cards = storyCardsFor(detail);
  if (cards.length === 0) {
    return null;
  }
  return (
    <section className="recovery-story" aria-labelledby="recovery-story-heading">
      <div className="story-head">
        <h2 id="recovery-story-heading" className="story-title">
          What happened
        </h2>
        <p className="story-sub">A quick view of the saved result.</p>
      </div>
      <ol className={`story-flow cards-${cards.length}`} role="list">
        {cards.map((card, index) => {
          const iconKind = storyIconKind(index, cards.length, card.tone);
          return (
            <li key={card.key} className="story-card">
              <span className={`story-icon story-icon-${iconKind}`} aria-hidden="true">
                <StoryIcon kind={iconKind} />
              </span>
              <p className="story-step">{card.step}</p>
              <p className="story-metric">{card.metric ?? card.title}</p>
              <p className="story-body">{card.body}</p>
            </li>
          );
        })}
      </ol>
      <p className="story-foot">{copy.tag === "All invoices found" ? "The result is saved on this computer." : "Only what was recorded is shown."}</p>
    </section>
  );
}

export default function RecoverySummary({ detail, aside }: { detail: RunDetail; aside?: ReactNode }) {
  const copy = resultCopyFor(detail);
  return (
    <div className="recovery-summary">
      <article className="card result-card">
        <div className="result-top">
          <div className="result-header">
            <div className="result-kicker-row">
              <Badge tone={copy.tone}>{copy.tag}</Badge>
            </div>
            <h1 id="result-heading" className="result-title">
              {copy.headline}
            </h1>
            {copy.missingFiles && copy.missingFiles.length > 0 ? (
              <p className="result-missing-file">
                {copy.missingFiles.map((name) => billNumberLabel(name)).join("   ")}
              </p>
            ) : null}
            <p className="result-lede">{copy.lede}</p>
          </div>
          {aside ? <div className="result-aside">{aside}</div> : null}
        </div>
        <RecoveryStory detail={detail} copy={copy} />
      </article>
    </div>
  );
}
