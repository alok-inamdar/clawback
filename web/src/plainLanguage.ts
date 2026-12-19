import type { DocumentCounts, RunDetail, RunSummary, Verdict } from "./api";

export type PlainTone = "good" | "bad" | "warn" | "info" | "neutral";

const NUMBER_WORDS = [
  "zero",
  "one",
  "two",
  "three",
  "four",
  "five",
  "six",
  "seven",
  "eight",
  "nine",
  "ten",
  "eleven",
  "twelve",
] as const;

export function numberWord(value: number): string {
  return NUMBER_WORDS[value] ?? String(value);
}

export function plural(count: number, singular: string, pluralForm = `${singular}s`): string {
  return count === 1 ? singular : pluralForm;
}

export function shortBillNumber(value: string | null | undefined): string {
  if (!value) {
    return "Invoice";
  }
  const base = value.replace(/\.pdf$/i, "").trim();
  const match = /(\d+)$/.exec(base);
  if (!match) {
    return base || "Invoice";
  }
  const digits = match[1] ?? "";
  return `#${digits.length < 4 ? digits.padStart(4, "0") : digits}`;
}

export function billNumberLabel(value: string | null | undefined): string {
  const number = shortBillNumber(value);
  return number === "Invoice" ? "Invoice" : `Invoice ${number}`;
}

function ms(value: string | null | undefined): number | null {
  if (!value) {
    return null;
  }
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : parsed;
}

export function agePhraseFromNatural(natural: string | null | undefined): string {
  if (!natural || natural === "newest backup") {
    return "newest copy";
  }
  const day = /^(\d+)-day-old backup$/.exec(natural);
  if (day) {
    const count = Number(day[1] ?? "0");
    return `${count} ${plural(count, "day")} earlier`;
  }
  const hour = /^(\d+(?:\.\d+)?)-hour-old backup$/.exec(natural);
  if (hour) {
    const raw = Number(hour[1] ?? "0");
    const count = Math.max(1, Math.round(raw));
    return `${count} ${plural(count, "hour")} earlier`;
  }
  return "older copy";
}

export function shortAgeLabel(daysAgo: number): string {
  if (daysAgo <= 0) {
    return "Newest";
  }
  return `−${daysAgo} ${plural(daysAgo, "day")}`;
}

export function copyAgeFromNatural(natural: string | null | undefined): string {
  const phrase = agePhraseFromNatural(natural);
  if (phrase === "newest copy") {
    return "newest copy";
  }
  if (phrase === "older copy") {
    return "older copy";
  }
  return `copy from ${phrase}`;
}

export function agePhraseFromIso(captureIso: string | null | undefined, referenceIso: string | null | undefined): string {
  const captured = ms(captureIso);
  const reference = ms(referenceIso);
  if (captured === null || reference === null) {
    return "older copy";
  }
  const hours = (reference - captured) / 3_600_000;
  if (hours < 0) {
    return "newer copy";
  }
  if (hours < 18) {
    return "newest copy";
  }
  const days = Math.round(hours / 24);
  if (days >= 1 && Math.abs(hours - days * 24) < 12) {
    return `${days} ${plural(days, "day")} earlier`;
  }
  const whole = Math.max(1, Math.round(hours));
  return `${whole} ${plural(whole, "hour")} earlier`;
}

export function copyAgeFromIso(captureIso: string | null | undefined, referenceIso: string | null | undefined): string {
  const phrase = agePhraseFromIso(captureIso, referenceIso);
  if (phrase === "newest copy" || phrase === "newer copy" || phrase === "older copy") {
    return phrase;
  }
  return `copy from ${phrase}`;
}

export function copyAgeOldFromNatural(natural: string | null | undefined): string {
  const phrase = agePhraseFromNatural(natural);
  if (phrase === "newest copy") {
    return "newest";
  }
  if (phrase === "older copy") {
    return "older";
  }
  const match = /^(\d+)/.exec(phrase);
  if (!match) {
    return phrase;
  }
  const digits = match[1] ?? "0";
  const rest = phrase.slice(digits.length).replace(/ earlier$/, " old");
  return `${numberWord(Number(digits))}${rest}`;
}

function sentenceCase(value: string): string {
  return value ? `${value[0]?.toUpperCase() ?? ""}${value.slice(1)}` : value;
}

export function plainMissingBillsExplanation(
  missing: number | null | undefined,
  natural: string | null | undefined,
): string {
  if (missing === null || missing === undefined || missing <= 0) {
    return "";
  }
  const ageOld = copyAgeOldFromNatural(natural);
  const ageSentence =
    ageOld === "newest"
      ? "This is the newest copy."
      : ageOld === "older"
        ? "This copy is older."
        : `This copy is ${ageOld}.`;
  const count = sentenceCase(missing === 1 ? "one" : numberWord(missing));
  const verb = missing === 1 ? "is" : "are";
  const missingSentence = `${count} newer ${plural(missing, "invoice")} ${verb} missing from it.`;
  const laterSentence = missing === 1 ? "It may still be somewhere else." : "They may still be somewhere else.";
  return `${ageSentence} ${missingSentence} ${laterSentence}`;
}

const UTC_CLOCK = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

const UTC_DATE = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  day: "2-digit",
  month: "short",
  year: "numeric",
});

const UTC_DATE_TIME = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

export function formatUtcClock(value: string | null | undefined): string {
  const parsed = ms(value);
  if (parsed === null) {
    return "—";
  }
  return `${UTC_CLOCK.format(new Date(parsed))} UTC`;
}

export function formatUtcDate(value: string | null | undefined): string {
  const parsed = ms(value);
  if (parsed === null) {
    return "—";
  }
  return UTC_DATE.format(new Date(parsed));
}

export function formatUtcDateTime(value: string | null | undefined): string {
  const parsed = ms(value);
  if (parsed === null) {
    return "—";
  }
  return `${UTC_DATE_TIME.format(new Date(parsed)).replace(",", "")} UTC`;
}

export function allCountsVerified(counts: DocumentCounts | null | undefined): boolean {
  return Boolean(
    counts &&
      counts.verified_documents !== null &&
      counts.total_documents !== null &&
      counts.verified_documents === counts.total_documents,
  );
}

function uniqueStrings(values: Array<string | null | undefined>): string[] {
  return Array.from(new Set(values.filter((value): value is string => Boolean(value))));
}

function unresolvedFilenames(verdict: Verdict): string[] {
  return uniqueStrings((verdict.unresolved_documents ?? []).map((item) => item.filename));
}

export function plainStatusTagForVerdict(verdict: Verdict): string {
  if (verdict.outcome === "verified") {
    const gap = (verdict.missing_invoice_count ?? 0) > 0 || verdict.target_met === false;
    return gap ? "We could only get older invoices" : "All invoices found";
  }
  if (verdict.outcome === "incomplete") {
    const names = unresolvedFilenames(verdict);
    const unresolved = verdict.unresolved_documents ?? [];
    const allMissing = unresolved.length > 0 && unresolved.every((item) => item.error_category === "missing_document");
    if (names.length > 1) {
      return allMissing ? `${names.length} invoices missing` : `${names.length} invoices not checked`;
    }
    if (names.length === 1) {
      return allMissing ? "One invoice missing" : "One invoice could not be checked";
    }
    return "We couldn’t finish the check";
  }
  if (verdict.outcome === "exhausted") {
    return "No usable copy was found";
  }
  return "We couldn’t finish the check";
}

export interface RunPlainStatus {
  tag: string;
  live: boolean;
  stale: boolean;
}

export function runPlainStatus(run: RunSummary): RunPlainStatus {
  const live = run.status === "queued" || run.status === "active";
  if (run.verdict) {
    return { tag: plainStatusTagForVerdict(run.verdict), live: false, stale: false };
  }
  if (run.stale) {
    return { tag: "Still checking · no update", live, stale: true };
  }
  if (live) {
    return { tag: "Still checking", live: true, stale: false };
  }
  return { tag: "We couldn’t finish the check", live: false, stale: false };
}

export function plainRunWhen(run: RunSummary): string {
  const live = run.status === "queued" || run.status === "active";
  if (live) {
    const stamp = run.heartbeat_at ?? run.created_at;
    return `updated ${formatUtcDateTime(stamp)}`;
  }
  const stamp = run.finished_at ?? run.created_at;
  return formatUtcDateTime(stamp);
}

export function plainRunOptionLabel(run: RunSummary): string {
  const status = runPlainStatus(run);
  return `${status.tag} · ${plainRunWhen(run)}`;
}

const PLAIN_CATEGORY: Record<string, string> = {
  altered_dump: "The saved database was damaged",
  manifest_mismatch: "The saved file list did not match",
  missing_table: "A table was missing",
  wrong_count: "A record count was wrong",
  wrong_total: "An invoice total was wrong",
  orphan_reference: "A record pointed at nothing",
  document_mapping_mismatch: "An invoice pointed at the wrong file",
  missing_document: "An invoice file was missing",
  document_size_mismatch: "An invoice file was a different size",
  document_digest_mismatch: "An invoice file was different inside",
  application_probe_failed: "The app did not open an invoice correctly",
  download_mismatch: "The app sent a different file",
  missing_evidence: "Some evidence was missing",
  restore_failed: "A copy could not be restored",
  recovery_point_target: "The recovery target was missed",
  infra_unavailable: "A technical service was not available",
  attempt_timeout: "A check took too long",
  probe_transport: "A copy could not be read",
  cleanup_failed: "Tidy-up after a check failed",
  proof_capture_failed: "The invoice file could not be saved",
  interrupted: "The check was stopped",
  incomplete: "The check is not complete",
  stale_probe_evidence: "Old copy evidence was used",
  probe_required: "A copy was not checked first",
  probe_invalid: "A copy check was not accepted",
  wrong_version: "A file was the wrong version",
  unsafe_donor_document: "A copy pointed outside its folder",
  corrupted_manifest: "The saved file list was damaged",
  duplicate_mapping: "The same file was added twice",
  donor_validation: "A copy did not pass its check",
  cross_run_donor: "A copy came from a different check",
};

export function plainCategoryLabel(category: string | null | undefined): string {
  if (!category) {
    return "A check did not pass";
  }
  return PLAIN_CATEGORY[category] ?? "A check did not pass";
}

export function plainModeLabel(detail: Pick<RunDetail, "run" | "challenge">): string {
  if (detail.run.mode === "challenge" || detail.challenge) {
    return detail.challenge?.mode === "custom" ? "Custom saved check" : "Surprise saved check";
  }
  return "Saved example";
}

export interface PlainError {
  plain: string;
  detail: string | null;
}

export function friendlyControllerError(status: number, code: string, message: string): PlainError {
  const detail = message || (code ? `HTTP ${status} · ${code}` : `HTTP ${status}`);
  switch (code) {
    case "invalid_host":
    case "invalid_origin":
    case "cross_site":
    case "invalid_fetch_site":
    case "forbidden":
      return {
        plain: "This page is not allowed to read the controller from this address.",
        detail,
      };
    case "rate_limited":
      return {
        plain: "The controller is busy. Wait a moment and try again.",
        detail,
      };
    case "invalid_token":
    case "unauthorized":
      return {
        plain: "This page is not allowed to do that.",
        detail,
      };
    default:
      break;
  }
  if (status === 404) {
    return { plain: "That saved check was not found on this computer.", detail };
  }
  if (status === 429) {
    return { plain: "The controller is busy. Wait a moment and try again.", detail };
  }
  if (status >= 500) {
    return { plain: "The local controller hit a problem. Try again in a moment.", detail };
  }
  return { plain: "The local controller could not answer that request.", detail };
}
