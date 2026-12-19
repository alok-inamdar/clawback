import type { StoryTourFacts } from "./demo";
import { BillArt } from "./TutorialSteps";

export const STORY_STEP_NAMES = ["The problem", "The test", "The AI agent", "The fix", "The answer"] as const;

function plural(count: number, singular: string, pluralForm = `${singular}s`): string {
  return count === 1 ? singular : pluralForm;
}

export function storyStepHeadline(step: number, facts: StoryTourFacts): string {
  const bad = facts.badInvoices;
  const total = facts.totalInvoices;
  switch (step) {
    case 0:
      return "Backups say “saved”. Nobody checks if the files come back.";
    case 1:
      return "ClawBack tries to get the files back from last night’s copy.";
    case 2:
      return "OpenClaw, an AI agent, looks for good versions in older copies.";
    case 3:
      return `A new copy: last night’s list plus ${bad} good ${plural(bad, "file")} from ${
        bad === 1 ? "an older copy" : "older copies"
      }.`;
    case 4:
      return facts.allRecovered
        ? `Yes — all ${total} invoices can be recovered.`
        : `No — not all ${total} invoices can be recovered.`;
    default:
      return "The story";
  }
}

function InvoiceTiles({
  facts,
  label,
  mode,
}: {
  facts: StoryTourFacts;
  label: string;
  mode: "plain" | "test" | "fixed";
}) {
  return (
    <div className="story-block">
      <p className="story-visual-label">{label}</p>
      <ul className="story-tile-grid" role="list" aria-label={label}>
        {facts.invoices.map((invoice) => {
          const plain = mode === "plain";
          const good = plain
            ? true
            : mode === "fixed"
              ? invoice.status === "good" || invoice.repaired
              : invoice.status === "good";
          const statusText = good ? "Opens fine" : (invoice.reason ?? "File damaged");
          const described = plain
            ? `${invoice.label}${invoice.invoiceNumber ? ` (${invoice.invoiceNumber})` : ""}`
            : `${invoice.label}: ${statusText}${invoice.invoiceNumber ? ` (${invoice.invoiceNumber})` : ""}`;
          const tileClass = plain ? "story-tile" : `story-tile is-${good ? "good" : "bad"}`;
          return (
            <li key={invoice.key} className={tileClass} aria-label={described}>
              <BillArt className="story-tile-art" />
              <span className="story-tile-name">{invoice.label}</span>
              {plain ? null : <span className="story-tile-status">{statusText}</span>}
              {mode === "fixed" && invoice.repaired ? (
                <span className="story-tile-tag">from an older copy</span>
              ) : null}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function ProblemStep({ facts }: { facts: StoryTourFacts }) {
  return (
    <div className="story-tour-step">
      <p className="story-text">
        A shop saves a copy of its {facts.totalInvoices} invoices every night. The backup says “saved”, but nobody opens
        the copy to check that the files work.
      </p>
      <div className="story-visual">
        <InvoiceTiles facts={facts} label={`The shop’s ${facts.totalInvoices} invoices`} mode="plain" />
        <div className="story-block">
          <p className="story-visual-label">Saved copies, one every night</p>
          <ul className="story-copy-row" role="list" aria-label="Saved copies, one every night">
            {facts.copies.map((copy) => (
              <li key={copy.snapshotId} className={`story-copy-chip${copy.isNewest ? " is-newest" : ""}`}>
                {copy.isNewest ? "Newest" : copy.ageLabel}
              </li>
            ))}
          </ul>
        </div>
      </div>
    </div>
  );
}

function TestStep({ facts }: { facts: StoryTourFacts }) {
  const bad = facts.badInvoices;
  const total = facts.totalInvoices;
  return (
    <div className="story-tour-step">
      <p className="story-text">
        ClawBack restores last night’s copy in a throwaway sandbox. The invoice list comes back, but {bad} of the {total}{" "}
        invoice files {bad === 1 ? "is" : "are"} missing or damaged.
      </p>
      <div className="story-visual">
        <InvoiceTiles
          facts={facts}
          label="Last night’s copy, opened in a throwaway sandbox"
          mode="test"
        />
      </div>
    </div>
  );
}

function joinWithAnd(values: string[]): string {
  if (values.length === 0) {
    return "";
  }
  if (values.length === 1) {
    return values[0] ?? "";
  }
  return `${values.slice(0, -1).join(", ")} and ${values[values.length - 1]}`;
}

function copyAgeAgoLabel(ageLabel: string): string {
  return ageLabel.endsWith(" old") ? `${ageLabel.slice(0, -4)} ago` : ageLabel;
}

function AgentStep({ facts }: { facts: StoryTourFacts }) {
  const pickedCount = facts.donorCopies.length;
  const damagedLabels = facts.failedInvoices.map((invoice) => invoice.label);
  const damagedText = damagedLabels.length > 0 ? joinWithAnd(damagedLabels) : "the damaged invoices";
  return (
    <div className="story-tour-step">
      <p className="story-text">
        It searches the older copies for working versions of {damagedText}. It must explain each pick, and it
        can’t change ClawBack’s checks.
      </p>
      <div className="story-visual">
        <div className="story-block">
          <p className="story-visual-label">Saved copies, newest to oldest</p>
          <ol className="story-timeline" role="list" aria-label="Saved copies, newest to oldest">
            {facts.copies.map((copy) => (
              <li
                key={copy.snapshotId}
                className={`story-copy-card${copy.isNewest ? " is-newest" : ""}${
                  copy.isDonor ? " is-donor" : ""
                }`}
              >
                <span className="story-copy-card-age">{copy.isNewest ? "Newest" : copy.ageLabel}</span>
                {copy.isDonor ? (
                  <span className="story-copy-pick">
                    Picked for {copy.donorFor.join(" and ")}
                  </span>
                ) : (
                  <span className="story-copy-skip">{copy.isNewest ? "Last night’s copy" : "Not picked"}</span>
                )}
              </li>
            ))}
          </ol>
        </div>
        <p className="story-visual-note">
          {pickedCount === 1 ? "1 older copy" : `${pickedCount} older copies`} held a good version of a missing or
          damaged invoice file. OpenClaw picked {pickedCount === 1 ? "it" : "them"} and gave a reason for each choice.
        </p>
      </div>
    </div>
  );
}

function FixStep({ facts }: { facts: StoryTourFacts }) {
  const recoveredCount = facts.invoices.filter(
    (invoice) => invoice.status === "good" || invoice.repaired,
  ).length;
  return (
    <div className="story-tour-step">
      <p className="story-text">
        ClawBack, not the AI, opens every file in the new copy and checks it matches the original.{" "}
        {facts.allRecovered
          ? `All ${facts.totalInvoices} invoices open and match.`
          : `${recoveredCount} of the ${facts.totalInvoices} invoices open and match.`}
      </p>
      <div className="story-visual">
        <InvoiceTiles
          facts={facts}
          label="The new copy, checked file by file"
          mode="fixed"
        />
      </div>
    </div>
  );
}

function AnswerStep({ facts }: { facts: StoryTourFacts }) {
  const picks = facts.picks;
  return (
    <div className="story-tour-step">
      <p className="story-text">
        OpenClaw found good files in older copies. ClawBack built the new copy and checked it file by file.
      </p>
      <div className="story-answer-grid">
        <section className="story-answer-card" aria-labelledby="story-openclaw-title">
          <p className="story-answer-eyebrow">Picked the copies</p>
          <h2 id="story-openclaw-title" className="story-answer-title">
            What OpenClaw did
          </h2>
          <ul className="story-answer-list" role="list">
            {picks.length > 0 ? (
              picks.map((pick) => (
                <li key={`${pick.invoiceLabel}-${pick.copyAgeLabel}`}>
                  <span className="story-answer-lead">
                    Picked the copy from {copyAgeAgoLabel(pick.copyAgeLabel)} for {pick.invoiceLabel}.
                  </span>
                  <span className="story-answer-sub">It gave a reason: the file matched the saved invoice.</span>
                </li>
              ))
            ) : (
              <li>
                <span className="story-answer-lead">Picked good files in older copies.</span>
                <span className="story-answer-sub">It gave a reason for each copy it picked.</span>
              </li>
            )}
          </ul>
        </section>
        <section className="story-answer-card is-proved" aria-labelledby="story-clawback-title">
          <p className="story-answer-eyebrow">Checked it itself</p>
          <h2 id="story-clawback-title" className="story-answer-title">
            What ClawBack proved
          </h2>
          <ul className="story-answer-list" role="list">
            <li>
              <span className="story-answer-lead">Restored the new copy in a throwaway sandbox.</span>
            </li>
            <li>
              <span className="story-answer-lead">Opened every invoice file.</span>
            </li>
            <li>
              <span className="story-answer-lead">Checked each one matches the original.</span>
            </li>
          </ul>
        </section>
      </div>
    </div>
  );
}

export function StoryStepBody({ step, facts }: { step: number; facts: StoryTourFacts }) {
  switch (step) {
    case 0:
      return <ProblemStep facts={facts} />;
    case 1:
      return <TestStep facts={facts} />;
    case 2:
      return <AgentStep facts={facts} />;
    case 3:
      return <FixStep facts={facts} />;
    default:
      return <AnswerStep facts={facts} />;
  }
}
