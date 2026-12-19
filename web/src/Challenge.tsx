import type { ReactNode } from "react";
import type {
  ChallengeAction,
  ChallengePublic,
  ChallengeReveal,
  DocumentCounts,
  Probe,
  ProbeOutcome,
  RecoveryDonor,
  Reconstruction,
  RunDetail,
  Snapshot,
  Verdict,
  Verification,
} from "./api";
import {
  allCountsVerified,
  copyAgeFromNatural,
  plainMissingBillsExplanation,
  plainStatusTagForVerdict,
  plural,
} from "./plainLanguage";

export type ResultTone = "good" | "bad" | "warn" | "info" | "neutral";

export interface ResultCopy {
  tone: ResultTone;
  tag: string;
  headline: string;
  lede: string;
  nextAction?: string;
  missingFiles?: string[];
  mentionsReveal?: boolean;
}

const CATEGORY_LABELS: Record<string, string> = {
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

export function categoryLabel(category: string | null | undefined): string {
  if (!category) {
    return "None";
  }
  return CATEGORY_LABELS[category] ?? category.replaceAll("_", " ");
}

function uniqueStrings(values: Array<string | null | undefined>): string[] {
  return Array.from(new Set(values.filter((value): value is string => Boolean(value))));
}

export function capitalizeFirst(value: string): string {
  return value ? `${value[0]?.toUpperCase() ?? ""}${value.slice(1)}` : value;
}

export function numberWord(value: number): string {
  const words = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"];
  return words[value] ?? String(value);
}

function formatDurationHours(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return "";
  }
  if (value < 1) {
    const minutes = Math.max(1, Math.round(value * 60));
    return `${minutes} minute${minutes === 1 ? "" : "s"}`;
  }
  const rounded = Number.isInteger(value) ? String(value) : value.toFixed(1);
  return `${rounded} hour${value === 1 ? "" : "s"}`;
}

function hoursBetween(reference: string, capture: string): number | null {
  const referenceMs = new Date(reference).getTime();
  const captureMs = new Date(capture).getTime();
  if (Number.isNaN(referenceMs) || Number.isNaN(captureMs)) {
    return null;
  }
  return Math.max(0, (referenceMs - captureMs) / 3_600_000);
}

export function naturalBackupLabel(
  detail: RunDetail,
  snapshotId?: string | null,
  fallbackLabel?: string | null,
): string {
  const snapshot =
    (snapshotId ? detail.inventory.find((item) => item.id === snapshotId) : undefined) ??
    (fallbackLabel ? detail.inventory.find((item) => item.label === fallbackLabel) : undefined) ??
    null;
  const reference = detail.run.reference_time ?? detail.verdict?.fixture_clock ?? detail.run.fixture_clock;
  const age = snapshot && reference ? hoursBetween(reference, snapshot.capture_time) : null;
  if (age !== null) {
    if (age < 0.5) {
      return "newest backup";
    }
    const days = Math.round(age / 24);
    if (days >= 1 && Math.abs(age - days * 24) < 0.5) {
      return `${days}-day-old backup`;
    }
    const hours = Number.isInteger(age) ? String(age) : age.toFixed(1);
    return `${hours}-hour-old backup`;
  }
  const match = fallbackLabel?.match(/^day\s*-?(\d+)$/i);
  if (match) {
    const day = Number(match[1]);
    return day === 0 ? "newest backup" : `${day}-day-old backup`;
  }
  return "older backup";
}

export function donorIsVerified(donor: RecoveryDonor): boolean {
  return (
    donor.downloaded &&
    donor.expected_sha256 === donor.observed_sha256 &&
    (donor.downloaded_sha256 === null || donor.downloaded_sha256 === donor.expected_sha256)
  );
}

export function recoveryTargetLine(verdict: Verdict): string {
  if (verdict.target_met === true) {
    return verdict.target_hours > 0 ? `Within the ${verdict.target_hours}-hour recovery target` : "Recovery target met";
  }
  if (verdict.target_met === false) {
    const beyond =
      verdict.beyond_target_hours !== null && verdict.beyond_target_hours > 0
        ? ` by ${formatDurationHours(verdict.beyond_target_hours)}`
        : "";
    return verdict.target_hours > 0
      ? `Misses the ${verdict.target_hours}-hour recovery target${beyond}`
      : "Recovery target missed";
  }
  return "";
}

export function verifiedReconstructedResultCopy(detail: RunDetail): ResultCopy {
  const verdict = detail.verdict;
  if (!verdict) {
    return { tone: "neutral", tag: "Saved result", headline: "Result saved", lede: "" };
  }
  const recovery = verdict.recovery;
  const before = recovery?.before_counts ?? null;
  const after = recovery?.after_counts ?? null;
  const donors = recovery?.donors ?? [];
  const afterVerified = after?.verified_documents ?? null;
  const afterTotal = after?.total_documents ?? null;
  const allVerified = allCountsVerified(after);
  const verifiedDonors = donors.filter(donorIsVerified);
  const matchedFileCount = new Set(verifiedDonors.map((donor) => donor.filename || donor.invoice_id)).size;
  const donorCopies = new Set(verifiedDonors.map((donor) => donor.donor_snapshot_id)).size;
  const openedInApp = donors.length > 0 && donors.every((donor) => donor.downloaded);
  const gap = (verdict.missing_invoice_count ?? 0) > 0 || verdict.target_met === false;
  const backupNatural = naturalBackupLabel(
    detail,
    recovery?.base_snapshot_id ?? verdict.verified_snapshot?.snapshot_id,
    recovery?.base_label ?? verdict.verified_snapshot?.label ?? null,
  );
  const gapSentence = plainMissingBillsExplanation(verdict.missing_invoice_count, backupNatural);
  const backupAge = copyAgeFromNatural(backupNatural);
  const headline =
    afterVerified !== null && afterTotal !== null
      ? allVerified
        ? `All ${afterTotal} invoices found and checked`
        : `${afterVerified} of ${afterTotal} invoices found and checked`
      : "Invoices found in a new copy";

  const sentences: string[] = [];
  if (before && before.verified_documents !== null && before.total_documents !== null && allVerified) {
    sentences.push(`The ${backupAge} only had ${before.verified_documents} of ${before.total_documents} invoices working.`);
  } else {
    sentences.push(`The ${backupAge} did not pass on its own.`);
  }
  if (allVerified) {
    const fromCopies =
      donorCopies <= 1
        ? "an older copy"
        : `${numberWord(donorCopies)} older copies`;
    sentences.push(
      matchedFileCount > 0
        ? `A new copy kept the list and added ${matchedFileCount} good ${plural(matchedFileCount, "file")} from ${fromCopies}.`
        : "A new copy kept the list and passed every check.",
    );
    if (openedInApp) {
      sentences.push("The app opened the fixed files.");
    }
  } else if (afterVerified !== null && afterTotal !== null) {
    sentences.push(`A new copy fixed ${afterVerified} of ${afterTotal} invoices, but not every invoice passed.`);
  } else {
    sentences.push("A new copy was built from matched files, but not every count was saved.");
  }
  if (gapSentence) {
    sentences.push(gapSentence);
  }
  const proofReady = Boolean(detail.proof?.available && detail.proof.url);
  let nextAction: string | undefined;
  if (gap) {
    nextAction = "Ask the shop for the invoices that are not in this copy.";
  } else if (proofReady) {
    nextAction = "Download one checked invoice on this page.";
  } else {
    nextAction = "No action needed. The result is saved above.";
  }

  return {
    tone: gap ? "warn" : "good",
    tag: plainStatusTagForVerdict(verdict),
    headline,
    lede: sentences.join(" "),
    nextAction,
  };
}

export function incompleteResultCopy(detail: RunDetail): ResultCopy {
  const verdict = detail.verdict;
  if (!verdict) {
    return { tone: "neutral", tag: "Saved result", headline: "Result saved", lede: "" };
  }
  const unresolved = verdict.unresolved_documents ?? [];
  const filenames = uniqueStrings(unresolved.map((item) => item.filename));
  const allMissingDocs = unresolved.length > 0 && unresolved.every((item) => item.error_category === "missing_document");
  const firstSentence =
    unresolved.length === 0
      ? "Some evidence needed to finish this check was not saved."
      : allMissingDocs
        ? filenames.length > 1
          ? "Some invoice files were not in the newest copy."
          : "This invoice file was not in the newest copy."
        : unresolved[0]?.error_category === "document_digest_mismatch" ||
            unresolved[0]?.error_category === "document_size_mismatch"
          ? "This invoice file did not match its saved mark in the newest copy."
          : "The newest copy failed its checks for this invoice.";

  const probes = detail.probes ?? [];
  const donorIds = uniqueStrings(probes.map((probe) => probe.donor_snapshot_id));
  const allMissingProbes = probes.length > 0 && probes.every((probe) => probe.outcome === "missing");
  const matchedProbes = probes.some((probe) => probe.outcome === "valid");
  const unresolvedBaseIds = new Set(uniqueStrings(unresolved.map((item) => item.base_snapshot_id)));
  const olderIds = detail.inventory
    .filter((snapshot) => !unresolvedBaseIds.has(snapshot.id))
    .map((snapshot) => snapshot.id);
  const checkedAllOlder =
    allMissingProbes && olderIds.length > 0 && olderIds.every((id) => donorIds.includes(id));

  let coverage: string;
  if (probes.length === 0) {
    coverage = "No older copies were checked for this invoice.";
  } else if (olderIds.length === 0) {
    coverage = "There were no older copies to check.";
  } else if (allMissingProbes) {
    coverage = checkedAllOlder
      ? donorIds.length === 1
        ? "OpenClaw looked in the only older copy. It did not have this invoice."
        : `OpenClaw looked in all ${numberWord(donorIds.length)} older copies. None had this invoice.`
      : `OpenClaw looked in ${numberWord(donorIds.length)} older ${plural(donorIds.length, "copy", "copies")}. None had this invoice.`;
  } else if (matchedProbes) {
    coverage = "A matching copy turned up, but the whole set could not be fixed.";
  } else {
    coverage = "No usable copy was found in the older copies checked.";
  }

  const headline =
    allMissingDocs && filenames.length === 1
      ? "One invoice is still missing"
      : allMissingDocs && filenames.length > 1
        ? `${filenames.length} invoices are still missing`
        : filenames.length === 1
          ? "One invoice could not be checked"
          : filenames.length > 1
            ? `${filenames.length} invoices could not be checked`
            : "This check did not finish";

  return {
    tone: "warn",
    tag: plainStatusTagForVerdict(verdict),
    headline,
    lede: `${firstSentence} ${coverage}`,
    nextAction:
      filenames.length > 1
        ? "Ask the shop for another copy of these invoices."
        : "Ask the shop for another copy of this invoice.",
    missingFiles: filenames.length > 0 ? filenames : undefined,
  };
}

export function challengeResultCopy(detail: RunDetail): ResultCopy | null {
  if (!detail.challenge) {
    return null;
  }
  const verdict = detail.verdict;
  if (!verdict) {
    return null;
  }
  const basis = verdict.recovery_basis ?? verdict.recovery?.basis ?? null;
  if (verdict.outcome === "verified" && basis === "reconstructed") {
    return verifiedReconstructedResultCopy(detail);
  }
  if (verdict.outcome === "incomplete") {
    return incompleteResultCopy(detail);
  }
  return null;
}

function Badge({ tone, children }: { tone: ResultTone; children: ReactNode }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

function verificationTone(state: Verification["state"]): ResultTone {
  if (state === "passed") {
    return "good";
  }
  if (state === "failed" || state === "cleanup_failed") {
    return "bad";
  }
  if (state === "infra_error" || state === "running") {
    return "warn";
  }
  return "neutral";
}

function verificationText(verification: Verification): string {
  switch (verification.state) {
    case "passed":
      return "Original base passed";
    case "failed":
      return `Base failed · ${categoryLabel(verification.error_category)}`;
    case "running":
      return "Base running";
    case "cleanup_failed":
      return "Cleanup failed · blocked";
    case "infra_error":
      return "Infrastructure error · not broken backup";
    case "untested":
      return "Base not attempted";
  }
}

export function probeTone(outcome: ProbeOutcome): ResultTone {
  if (outcome === "valid") {
    return "good";
  }
  if (outcome === "missing" || outcome === "identity_mismatch" || outcome === "unsafe") {
    return "bad";
  }
  return "warn";
}

export function probeLabel(outcome: ProbeOutcome): string {
  switch (outcome) {
    case "valid":
      return "Valid match";
    case "missing":
      return "Missing";
    case "document_size_mismatch":
      return "Length mismatch";
    case "document_digest_mismatch":
      return "Wrong content / digest";
    case "identity_mismatch":
      return "Identity mismatch";
    case "unsafe":
      return "Unsafe path";
  }
}

export function faultLabel(faultType: string): string {
  switch (faultType) {
    case "missing_document":
      return "Injected missing PDF";
    case "altered_document":
      return "Injected altered PDF bytes";
    case "damaged_dump":
      return "Injected damaged database dump";
    default:
      return faultType.replaceAll("_", " ");
  }
}

function detailText(detail: Record<string, unknown>, key: string, fallback = "—"): string {
  const value = detail[key];
  if (typeof value === "string" || typeof value === "number") {
    return String(value);
  }
  return fallback;
}

function readableToken(value: string | null | undefined, fallback = "unknown"): string {
  if (!value) {
    return fallback;
  }
  return value.replaceAll("_", " ");
}

function describeOutcome(value: string): string {
  if (value === "infra_error") {
    return "infrastructure error";
  }
  if (value === "passed") {
    return "passed";
  }
  if (value === "failed") {
    return "failed";
  }
  return readableToken(value);
}

function describeAction(action: ChallengeAction): string {
  const detail = action.detail;
  const label = detailText(detail, "snapshot_label", detailText(detail, "base_label", "snapshot"));
  if (action.action === "base_attempt") {
    const retry = detailText(detail, "retry", "0");
    return `Chose base ${label} for attempt ${detailText(detail, "sequence")}${retry !== "0" ? ` (retry ${retry})` : ""}, reason ${readableToken(detailText(detail, "reason_code"))}.`;
  }
  if (action.action === "base_result") {
    const outcome = describeOutcome(detailText(detail, "outcome"));
    const category = typeof detail.error_category === "string" ? detail.error_category : null;
    const dbValid = detail.database_valid === true ? "database valid" : detail.database_valid === false ? "database invalid" : "database not evaluated";
    return `Base attempt ${detailText(detail, "sequence")} on ${label} ${outcome}${category ? ` (${categoryLabel(category)})` : ""} in ${formatMs(typeof detail.elapsed_ms === "number" ? detail.elapsed_ms : null)}; ${dbValid}.`;
  }
  if (action.action === "probe") {
    const outcome = readableToken(detailText(detail, "outcome"));
    return `Probed donor ${detailText(detail, "donor_label")} for ${detailText(detail, "filename")} against target ${label}: ${outcome}.`;
  }
  if (action.action === "submit_mapping") {
    const mapping = Array.isArray(detail.mapping) ? detail.mapping : [];
    return `Submitted ${mapping.length} probed donor mapping${mapping.length === 1 ? "" : "s"} for ${label}, reason ${readableToken(detailText(detail, "reason_code"))}.`;
  }
  if (action.action === "reconstruction_result") {
    const outcome = describeOutcome(detailText(detail, "outcome"));
    const error = typeof detail.error_category === "string" ? detail.error_category : null;
    return `Reconstruction attempt ${detailText(detail, "sequence")} on ${label}: ${outcome}${error ? ` (${categoryLabel(error)})` : ""} in ${formatMs(typeof detail.elapsed_ms === "number" ? detail.elapsed_ms : null)}.`;
  }
  return `${action.action.replaceAll("_", " ")} on ${label}.`;
}

function CountPair({ label, counts }: { label: string; counts: DocumentCounts | null }) {
  return (
    <div className="count-pair">
      <p className="meta-label">{label}</p>
      <p className="count-pair-value">
        {counts && counts.total_documents !== null
          ? `${counts.verified_documents ?? 0} of ${counts.total_documents} documents verified`
          : "Counts unavailable"}
      </p>
    </div>
  );
}

export function ProbesTable({ probes }: { probes: Probe[] }) {
  if (probes.length === 0) {
    return (
      <p className="empty-note">
        No donor probes observed yet. OpenClaw chooses a base day, donor day and synthetic document identifier to probe
        against the target reference.
      </p>
    );
  }
  return (
    <div className="table-shell" role="region" aria-labelledby="probes-caption" tabIndex={0}>
      <table className="data-table">
        <caption id="probes-caption" className="table-caption">
          Selective donor probes — actual bytes compared to the target reference
        </caption>
        <thead>
          <tr>
            <th scope="col">Probe</th>
            <th scope="col">Target base</th>
            <th scope="col">Donor day</th>
            <th scope="col">Document</th>
            <th scope="col">Observed result</th>
            <th scope="col">Expected vs observed</th>
          </tr>
        </thead>
        <tbody>
          {probes.map((probe) => (
            <tr key={probe.id}>
              <th scope="row">
                #{probe.sequence}
                <span className="cell-sub mono">
                  {probe.id.slice(0, 8)} · {readableToken(probe.reason_code)}
                </span>
              </th>
              <td data-label="Target base">{probe.base_label}</td>
              <td data-label="Donor day">{probe.donor_label}</td>
              <td data-label="Document" className="mono">
                {probe.filename}
                <span className="cell-sub">{probe.invoice_id.slice(0, 8)}</span>
              </td>
              <td data-label="Observed result">
                <Badge tone={probeTone(probe.outcome)}>{probeLabel(probe.outcome)}</Badge>
              </td>
              <td data-label="Expected vs observed">
                <div className="cell-stack">
                  <p>
                    {probe.expected_size ?? "?"} B · sha256 <span className="hash mono">{probe.expected_sha256 ?? "unavailable"}</span>
                  </p>
                  <p>
                    Observed: {probe.observed_size !== null ? `${probe.observed_size} B` : "not read"} · sha256{" "}
                    <span className="hash mono">{probe.observed_sha256 ?? "unavailable"}</span>
                  </p>
                  <p className="muted-copy">{probe.finding}</p>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ReconstructionCard({ reconstruction }: { reconstruction: Reconstruction }) {
  const baseLabel = reconstruction.base_label ?? reconstruction.base_snapshot_id.slice(0, 8);
  const outcomeTone: ResultTone =
    reconstruction.outcome === "passed"
      ? "good"
      : reconstruction.outcome === "failed"
        ? "bad"
        : reconstruction.outcome === "infra_error"
          ? "warn"
          : "info";
  return (
    <article className="card reconstruction-card">
      <div className="subsection-head">
        <h4 className="subsection-title">
          Reconstruction attempt {reconstruction.attempt_sequence} · base {baseLabel}
        </h4>
        <div className="badge-row">
          <Badge tone={outcomeTone}>
            {reconstruction.outcome === "passed"
              ? "Composite passed"
              : reconstruction.outcome === "failed"
                ? `Failed · ${categoryLabel(reconstruction.error_category)}`
                : reconstruction.outcome === "infra_error"
                  ? `Infrastructure error · ${categoryLabel(reconstruction.error_category)}`
                  : "Reconstruction running"}
          </Badge>
          <Badge tone={reconstruction.cleanup_status === "ok" ? "good" : "warn"}>
            Cleanup {reconstruction.cleanup_status}
          </Badge>
        </div>
      </div>
      <p className="muted-copy subsection-lede">
        Reason {readableToken(reconstruction.reason_code)} · measured {formatMs(reconstruction.elapsed_ms)} ·{" "}
        {reconstruction.mapping.length} donor file{reconstruction.mapping.length === 1 ? "" : "s"} · fresh isolated
        restore; never combines database rows.
      </p>
      <div className="count-grid">
        <CountPair label="Before repair (base attempt)" counts={reconstruction.before_counts} />
        <CountPair label="After reconstruction" counts={reconstruction.after_counts} />
      </div>
      <div className="table-shell" role="region" aria-labelledby={`source-caption-${reconstruction.id}`} tabIndex={0}>
        <table className="data-table">
          <caption id={`source-caption-${reconstruction.id}`} className="table-caption">
            Reconstruction sources and verified downloads
          </caption>
          <thead>
            <tr>
              <th scope="col">Repaired document</th>
              <th scope="col">Donor source day</th>
              <th scope="col">Probe evidence</th>
              <th scope="col">Verified bytes</th>
              <th scope="col">App download</th>
            </tr>
          </thead>
          <tbody>
            {reconstruction.mapping.map((item) => (
              <tr key={item.invoice_id}>
                <th scope="row" className="mono">
                  {item.filename}
                  <span className="cell-sub">{item.invoice_id.slice(0, 8)}</span>
                </th>
                <td data-label="Donor source day">{item.donor_label ?? item.donor_snapshot_id.slice(0, 8)}</td>
                <td data-label="Probe evidence" className="mono text-small">
                  {item.probe_id.slice(0, 8)}
                </td>
                <td data-label="Verified bytes">
                  <Badge tone={item.verified ? "good" : "bad"}>{item.verified ? "Verified" : "Not verified"}</Badge>
                  <p className="hash mono cell-sub">{item.observed_sha256 ?? "—"}</p>
                </td>
                <td data-label="App download">
                  <Badge tone={item.downloaded ? "good" : "bad"}>
                    {item.downloaded ? `HTTP ${item.download_status ?? 200} verified` : "Not verified"}
                  </Badge>
                  {item.downloaded_size !== null ? (
                    <p className="cell-sub">{item.downloaded_size} bytes served</p>
                  ) : null}
                </td>
              </tr>
            ))}
            {reconstruction.mapping.length === 0 ? (
              <tr>
                <td colSpan={5} className="muted-copy">
                  No donor mappings recorded for this reconstruction.
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </article>
  );
}

export function RevealView({ reveal }: { reveal: ChallengeReveal }) {
  return (
    <div className="reveal-view">
      <div className="subsection-head">
        <h4 id="reveal-heading" className="subsection-title">
          Terminal reveal — sealed faults vs observed results
        </h4>
        <Badge tone={reveal.commitment_verified ? "good" : "bad"}>
          {reveal.commitment_verified ? "Commitment verified" : "Commitment MISMATCH"}
        </Badge>
      </div>
      <p className="muted-copy subsection-lede">{reveal.note}</p>
      <dl className="hash-grid">
        <div>
          <dt className="meta-label">Revealed seed</dt>
          <dd className="hash mono">{reveal.seed ?? "custom challenge (no random seed)"}</dd>
        </div>
        <div>
          <dt className="meta-label">Revealed salt</dt>
          <dd className="hash mono">{reveal.salt}</dd>
        </div>
        <div className="hash-grid-wide">
          <dt className="meta-label">Salted commitment (public before finish)</dt>
          <dd className="hash mono">{reveal.commitment}</dd>
        </div>
      </dl>

      <h5 className="minor-heading">Injected faults (sealed challenge inputs)</h5>
      <ul className="fault-grid">
        {reveal.faults.map((fault) => (
          <li key={`${fault.day_index}-${fault.fault_key}`} className="fault-item">
            <p className="fault-title">
              {fault.snapshot_label ?? `day -${fault.day_index}`} · <span className="mono">{fault.filename ?? "database dump"}</span>
            </p>
            <p className="muted-copy">{faultLabel(fault.fault_type)}</p>
          </li>
        ))}
      </ul>

      <h5 className="minor-heading">Comparison with observed restore evidence</h5>
      <div className="table-shell" role="region" aria-labelledby="comparison-caption" tabIndex={0}>
        <table className="data-table">
          <caption id="comparison-caption" className="table-caption">
            Injected challenge fault compared with actual observed attempt evidence
          </caption>
          <thead>
            <tr>
              <th scope="col">Injected fault</th>
              <th scope="col">Observed base attempt result</th>
              <th scope="col">Fault detected</th>
              <th scope="col">Repaired by reconstruction</th>
            </tr>
          </thead>
          <tbody>
            {reveal.comparison.map((entry) => (
              <tr key={`${entry.injected_fault.day_index}-${entry.injected_fault.fault_key}`}>
                <th scope="row">
                  {entry.injected_fault.snapshot_label ?? `day -${entry.injected_fault.day_index}`} ·{" "}
                  <span className="mono">{entry.injected_fault.filename ?? "database"}</span>
                  <span className="cell-sub">{faultLabel(entry.injected_fault.fault_type)}</span>
                </th>
                <td data-label="Observed base attempt result">
                  <p>{entry.observed.summary}</p>
                  {entry.observed.matched_checks.map((check) => (
                    <p key={check.name} className="cell-sub">
                      <span className="mono">{check.name}</span>: {check.observed}
                    </p>
                  ))}
                </td>
                <td data-label="Fault detected">
                  <Badge tone={entry.observed.detected ? "good" : "neutral"}>
                    {entry.observed.detected ? "Detected in restore evidence" : "Not detected"}
                  </Badge>
                </td>
                <td data-label="Repaired by reconstruction">
                  <Badge tone={entry.observed.repaired ? "good" : "neutral"}>
                    {entry.observed.repaired ? "Repaired by verified donor mapping" : "Not repaired"}
                  </Badge>
                  {entry.observed.repair ? (
                    <p className="cell-sub">
                      donor {entry.observed.repair.donor_snapshot_id.slice(0, 8)} · probe{" "}
                      {entry.observed.repair.probe_id.slice(0, 8)}
                    </p>
                  ) : null}
                </td>
              </tr>
            ))}
            {reveal.comparison.length === 0 ? (
              <tr>
                <td colSpan={4} className="muted-copy">
                  No injected faults were recorded for this challenge.
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function InventoryTable({ snapshots }: { snapshots: Snapshot[] }) {
  return (
    <div className="table-shell" role="region" aria-labelledby="challenge-inventory-caption" tabIndex={0}>
      <table className="data-table">
        <caption id="challenge-inventory-caption" className="table-caption">
          Blind challenge inventory — seven private run copies; original backups are never mutated
        </caption>
        <thead>
          <tr>
            <th scope="col">Snapshot day</th>
            <th scope="col">Captured (UTC)</th>
            <th scope="col">Synthetic documents</th>
            <th scope="col">Original base verification</th>
          </tr>
        </thead>
        <tbody>
          {snapshots.map((snapshot) => (
            <tr key={snapshot.id}>
              <th scope="row">
                {snapshot.label}
                <span className="cell-sub mono">{snapshot.id.slice(0, 8)}</span>
              </th>
              <td data-label="Captured (UTC)">{formatUtc(snapshot.capture_time)}</td>
              <td data-label="Synthetic documents">
                <p className="text-small">
                  {snapshot.documents?.length ?? 0} document{(snapshot.documents?.length ?? 0) === 1 ? "" : "s"}
                </p>
                {snapshot.documents && snapshot.documents.length > 0 ? (
                  <p className="cell-sub">{snapshot.documents.map((doc) => doc.invoice_number).join(", ")}</p>
                ) : null}
              </td>
              <td data-label="Original base verification">
                <Badge tone={verificationTone(snapshot.verification.state)}>
                  {verificationText(snapshot.verification)}
                </Badge>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ActionsTimeline({ actions }: { actions: ChallengeAction[] }) {
  if (actions.length === 0) {
    return (
      <p className="empty-note">
        No agent choices recorded yet. OpenClaw joins with the public challenge ID and chooses bases, probes and donor
        mappings from the bounded CLI evidence.
      </p>
    );
  }
  return (
    <ol className="action-log">
      {actions.map((action) => (
        <li key={`${action.seq}-${action.at}`} className="action-log-item">
          <div className="action-log-meta">
            <span className="action-seq">#{action.seq}</span>
            <time dateTime={action.at}>{formatShortTime(action.at)}</time>
            <span>{action.actor === "agent" ? "OpenClaw agent" : action.actor === "operator" ? "Operator" : "Controller"}</span>
            <span className="action-kind">{readableToken(action.action)}</span>
          </div>
          <p className="action-log-detail">{describeAction(action)}</p>
        </li>
      ))}
    </ol>
  );
}

export function PendingChallengeCard({ challenge }: { challenge: ChallengePublic }) {
  return (
    <section aria-labelledby="pending-challenge-heading" className="card panel pending-challenge">
      <p className="eyebrow">Waiting to start</p>
      <h2 id="pending-challenge-heading" className="section-title">
        A saved check is waiting for OpenClaw
      </h2>
      <p className="section-lede">
        Share only the public check number with OpenClaw. The hidden details stay sealed until the check ends.
      </p>
      <details className="disclosure">
        <summary>
          <span className="summary-label">Show details</span>
          <span className="summary-count">Check number &amp; seal</span>
        </summary>
        <div className="disclosure-body">
          <dl className="meta-grid">
            <div>
              <dt className="meta-label">Public check number</dt>
              <dd className="hash mono">{challenge.id}</dd>
            </div>
            <div>
              <dt className="meta-label">Seal (commitment)</dt>
              <dd className="hash mono">{challenge.commitment}</dd>
            </div>
          </dl>
        </div>
      </details>
    </section>
  );
}

export default function ChallengeView({ detail, pendingChallenge }: { detail: RunDetail; pendingChallenge?: ChallengePublic | null }) {
  const challenge = detail.challenge;
  if (!challenge) {
    return null;
  }
  const probes = detail.probes ?? [];
  const reconstructions = detail.reconstructions ?? [];
  const actions = detail.actions ?? [];
  const reveal = challenge.reveal;
  return (
    <section className="challenge-audit" aria-labelledby="challenge-audit-heading">
      <div className="subsection-heading">
        <h3 id="challenge-audit-heading" className="subsection-heading-title">
          Blind check audit
        </h3>
        <p className="muted-copy">
          For developers: public seal, private run inventory, OpenClaw choices, donor probes, reconstruction sources and
          the revealed plan.
        </p>
      </div>

      <div className="disclosure-stack disclosure-stack-nested">
        <details className="disclosure">
          <summary>
            <span className="summary-label">Challenge provenance &amp; commitment</span>
            <span className="summary-count">1 challenge</span>
          </summary>
          <div className="disclosure-body">
            <dl className="meta-grid">
              <div>
                <dt className="meta-label">Public challenge ID</dt>
                <dd className="hash mono">{challenge.id}</dd>
              </div>
              <div>
                <dt className="meta-label">Salted SHA-256 commitment</dt>
                <dd className="hash mono">{challenge.commitment}</dd>
              </div>
              <div>
                <dt className="meta-label">Mode &amp; status</dt>
                <dd>
                  {challenge.mode} · {challenge.status === "revealed" ? "revealed after verdict" : "sealed until terminal verdict"}
                </dd>
              </div>
              <div>
                <dt className="meta-label">Created / revealed (UTC)</dt>
                <dd>
                  {formatUtc(challenge.created_at)} / {challenge.revealed_at ? formatUtc(challenge.revealed_at) : "sealed"}
                </dd>
              </div>
            </dl>
            {pendingChallenge && pendingChallenge.id !== challenge.id && !detail.verdict ? (
              <p className="muted-copy">
                Another sealed challenge ({pendingChallenge.id.slice(0, 8)}) is waiting; the selected run stays visible.
              </p>
            ) : null}
          </div>
        </details>

        <details className="disclosure">
          <summary>
            <span className="summary-label">Backup inventory</span>
            <span className="summary-count">{detail.inventory.length} backups</span>
          </summary>
          <div className="disclosure-body">
            <p className="muted-copy">
              Seven private run-scoped copies were created from the pristine clean snapshots. Originals and earlier runs
              are never modified.
            </p>
            <InventoryTable snapshots={detail.inventory} />
          </div>
        </details>

        <details className="disclosure">
          <summary>
            <span className="summary-label">OpenClaw agent choices</span>
            <span className="summary-count">{actions.length} actions</span>
          </summary>
          <div className="disclosure-body">
            <p className="muted-copy">
              Chronological choices from OpenClaw: base attempts, donor probes and submitted mappings. No deterministic
              solver recommends a candidate or solved mapping.
            </p>
            <ActionsTimeline actions={actions} />
          </div>
        </details>

        <details className="disclosure">
          <summary>
            <span className="summary-label">Donor probes</span>
            <span className="summary-count">{probes.length} probes</span>
          </summary>
          <div className="disclosure-body">
            <ProbesTable probes={probes} />
          </div>
        </details>

        <details className="disclosure">
          <summary>
            <span className="summary-label">Reconstruction sources</span>
            <span className="summary-count">{reconstructions.length} attempts</span>
          </summary>
          <div className="disclosure-body">
            {reconstructions.length === 0 ? (
              <p className="empty-note">
                No reconstruction submitted yet. A failed base with a valid database is eligible only after observed
                donor probe evidence is accepted.
              </p>
            ) : (
              <div className="reconstruction-list">
                {reconstructions.map((reconstruction) => (
                  <ReconstructionCard key={reconstruction.id} reconstruction={reconstruction} />
                ))}
              </div>
            )}
          </div>
        </details>

        {reveal ? (
          <details className="disclosure">
            <summary>
              <span className="summary-label">Fault reveal &amp; comparison</span>
              <span className="summary-count">{reveal.faults.length} faults</span>
            </summary>
            <div className="disclosure-body">
              <RevealView reveal={reveal} />
            </div>
          </details>
        ) : null}
      </div>
    </section>
  );
}
