import { fetchRun } from "./api";
import type {
  Attempt,
  ChallengeReveal,
  Check,
  DocumentCounts,
  InjectedFault,
  Probe,
  Reconstruction,
  RecoveryDonor,
  RunDetail,
  RunSummary,
  Snapshot,
} from "./api";

export type DemoRoute = "intro" | "tour";

export const DEMO_STEP_COUNT = 5;
export const MAX_DISCOVERY_FETCHES = 10;
const MAX_CANDIDATES_PER_CASE = 4;
const INTRO_SEEN_KEY = "clawback.demo.introSeen.v1";

export interface RecordedCase {
  run: RunSummary;
  detail: RunDetail;
}

export interface DemoCatalogData {
  primary: RecordedCase | null;
  incomplete: RecordedCase | null;
}

export interface DemoCatalog extends DemoCatalogData {
  status: "loading" | "ready";
}

export interface ReceiptEvidence {
  snapshotId: string;
  label: string;
  dayIndex: number;
  captureTime: string;
  jobId: string;
  recordedAt: string;
  dumpBytes: number;
  pgDumpVersion: string;
  documentCount: number | null;
}

export interface RevealSummary {
  verified: boolean;
  mode: "random" | "custom";
  seed: string | null;
  commitment: string;
  algorithm: string;
  faultCount: number;
  detectedCount: number;
  repairedCount: number;
  faults: InjectedFault[];
}

export interface PrimaryEvidence {
  receipts: ReceiptEvidence[];
  baseAttempt: Attempt | null;
  baseSnapshot: Snapshot | null;
  failingChecks: Check[];
  failedFiles: string[];
  databaseValid: boolean | null;
  baseErrorCategory: string | null;
  baseVerificationState: string | null;
  probes: Probe[];
  validProbeCount: number;
  rejectedProbeCount: number;
  passedReconstruction: Reconstruction | null;
  latestReconstruction: Reconstruction | null;
  donors: RecoveryDonor[];
  beforeCounts: DocumentCounts | null;
  afterCounts: DocumentCounts | null;
  reveal: ChallengeReveal | null;
  revealSummary: RevealSummary | null;
  commitment: string | null;
  challengeAlgorithm: string | null;
}

export type StoryInvoiceStatus = "good" | "missing" | "damaged";

export interface StoryInvoiceFact {
  key: string;
  label: string;
  invoiceNumber: string | null;
  status: StoryInvoiceStatus;
  reason: string | null;
  repaired: boolean;
  donorAgeLabel: string | null;
}

export interface StoryCopyFact {
  snapshotId: string;
  label: string;
  ageLabel: string;
  isNewest: boolean;
  isDonor: boolean;
  donorFor: string[];
}

export interface StoryPickFact {
  invoiceLabel: string;
  copyAgeLabel: string;
}

export interface StoryTourFacts {
  totalInvoices: number;
  goodInvoices: number;
  badInvoices: number;
  invoices: StoryInvoiceFact[];
  copies: StoryCopyFact[];
  donorCopies: StoryCopyFact[];
  failedInvoices: StoryInvoiceFact[];
  picks: StoryPickFact[];
  allRecovered: boolean;
  source: "recorded" | "fallback";
}

export interface DiscoverOptions {
  isCurrent: () => boolean;
  maxFetches?: number;
}

class BudgetExhaustedError extends Error {
  constructor() {
    super("Discovery fetch budget exhausted.");
    this.name = "BudgetExhaustedError";
  }
}

export function readRunParam(): string | null {
  if (typeof window === "undefined") {
    return null;
  }
  return new URLSearchParams(window.location.search).get("run");
}

export function readDemoParam(): "1" | "tour" | null {
  if (typeof window === "undefined") {
    return null;
  }
  const value = new URLSearchParams(window.location.search).get("demo");
  if (value === "tour") {
    return "tour";
  }
  return value === "1" ? "1" : null;
}

export function writeDemoParam(value: "1" | "tour" | null): void {
  if (typeof window === "undefined") {
    return;
  }
  const url = new URL(window.location.href);
  if (value) {
    url.searchParams.set("demo", value);
  } else {
    url.searchParams.delete("demo");
  }
  window.history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
}

export function hasSeenDemoIntro(): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  try {
    return window.localStorage.getItem(INTRO_SEEN_KEY) === "1";
  } catch {
    return false;
  }
}

export function markDemoIntroSeen(): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.localStorage.setItem(INTRO_SEEN_KEY, "1");
  } catch {
    // Storage can be blocked or full in private contexts; the demo must still work per visit.
  }
}

function uniqueStrings(values: Array<string | null | undefined>): string[] {
  return Array.from(new Set(values.filter((value): value is string => Boolean(value))));
}

function recencyTime(run: RunSummary): number {
  const raw = run.finished_at ?? run.created_at;
  const parsed = Date.parse(raw);
  return Number.isNaN(parsed) ? 0 : parsed;
}

export function isTerminalRun(run: RunSummary): boolean {
  return run.status !== "queued" && run.status !== "active" && run.verdict !== null;
}

export function checkFilenameFromName(checkName: string): string | null {
  if (!checkName.includes(":")) {
    return null;
  }
  const value = checkName.split(":").slice(1).join(":");
  return value || null;
}

function reconstructionList(detail: RunDetail): Reconstruction[] {
  return [...(detail.reconstructions ?? [])].sort((left, right) => left.attempt_sequence - right.attempt_sequence);
}

export function pickPassedReconstruction(detail: RunDetail): Reconstruction | null {
  const list = detail.reconstructions ?? [];
  const wantedId = detail.verdict?.recovery?.reconstruction_id ?? null;
  const wanted = wantedId ? list.find((item) => item.id === wantedId) : undefined;
  if (wanted?.outcome === "passed") {
    return wanted;
  }
  const passed = list.filter((item) => item.outcome === "passed");
  return passed[passed.length - 1] ?? null;
}

export function pickLatestReconstruction(detail: RunDetail): Reconstruction | null {
  const sorted = reconstructionList(detail);
  return sorted[sorted.length - 1] ?? null;
}

export function latestSnapshotOf(inventory: Snapshot[]): Snapshot | null {
  let latest: Snapshot | null = null;
  let latestTime = -Infinity;
  for (const snapshot of inventory) {
    const parsed = Date.parse(snapshot.capture_time);
    if (Number.isNaN(parsed)) {
      continue;
    }
    if (parsed > latestTime) {
      latestTime = parsed;
      latest = snapshot;
    }
  }
  if (latest) {
    return latest;
  }
  for (const snapshot of inventory) {
    if (!latest || snapshot.day_index < latest.day_index) {
      latest = snapshot;
    }
  }
  return latest;
}

export function derivePrimaryEvidence(detail: RunDetail): PrimaryEvidence {
  const baseAttempts = detail.attempts
    .filter((attempt) => (attempt.kind ?? "base") === "base")
    .sort((left, right) => left.sequence - right.sequence);
  const wantedBaseAttemptId = detail.verdict?.recovery?.base_attempt_id ?? null;
  const baseAttempt =
    (wantedBaseAttemptId ? baseAttempts.find((attempt) => attempt.id === wantedBaseAttemptId) : undefined) ??
    baseAttempts.find((attempt) => attempt.outcome === "failed") ??
    baseAttempts[baseAttempts.length - 1] ??
    null;
  const baseSnapshotId = detail.verdict?.recovery?.base_snapshot_id ?? baseAttempt?.snapshot_id ?? null;
  const baseSnapshot =
    (baseSnapshotId ? detail.inventory.find((snapshot) => snapshot.id === baseSnapshotId) : undefined) ?? null;
  const failingChecks = baseAttempt ? baseAttempt.checks.filter((check) => check.outcome === "fail") : [];
  const probes = [...(detail.probes ?? [])].sort((left, right) => left.sequence - right.sequence);
  const validProbeCount = probes.filter((probe) => probe.outcome === "valid").length;
  const passedReconstruction = pickPassedReconstruction(detail);
  const latestReconstruction = pickLatestReconstruction(detail);
  const recovery = detail.verdict?.recovery ?? null;
  const reveal = detail.challenge?.reveal ?? null;
  const revealSummary: RevealSummary | null = reveal
    ? {
        verified: reveal.commitment_verified,
        mode: reveal.mode,
        seed: reveal.seed,
        commitment: reveal.commitment,
        algorithm: reveal.algorithm,
        faultCount: reveal.faults.length,
        detectedCount: reveal.comparison.filter((entry) => entry.observed.detected).length,
        repairedCount: reveal.comparison.filter((entry) => entry.observed.repaired).length,
        faults: reveal.faults,
      }
    : null;
  const receipts: ReceiptEvidence[] = detail.inventory.map((snapshot) => ({
    snapshotId: snapshot.id,
    label: snapshot.label,
    dayIndex: snapshot.day_index,
    captureTime: snapshot.capture_time,
    jobId: snapshot.receipt.job_id,
    recordedAt: snapshot.receipt.recorded_at,
    dumpBytes: snapshot.receipt.dump_bytes,
    pgDumpVersion: snapshot.receipt.pg_dump_version,
    documentCount: snapshot.documents ? snapshot.documents.length : null,
  }));
  return {
    receipts,
    baseAttempt,
    baseSnapshot,
    failingChecks,
    failedFiles: uniqueStrings(failingChecks.map((check) => checkFilenameFromName(check.name))),
    databaseValid: baseAttempt ? baseAttempt.database_valid ?? null : null,
    baseErrorCategory: baseAttempt?.error_category ?? baseSnapshot?.verification.error_category ?? null,
    baseVerificationState: baseSnapshot?.verification.state ?? null,
    probes,
    validProbeCount,
    rejectedProbeCount: probes.length - validProbeCount,
    passedReconstruction,
    latestReconstruction,
    donors: recovery?.donors ?? [],
    beforeCounts: recovery?.before_counts ?? passedReconstruction?.before_counts ?? latestReconstruction?.before_counts ?? null,
    afterCounts: recovery?.after_counts ?? passedReconstruction?.after_counts ?? latestReconstruction?.after_counts ?? null,
    reveal,
    revealSummary,
    commitment: detail.challenge?.commitment ?? null,
    challengeAlgorithm: detail.challenge?.algorithm ?? null,
  };
}

const FALLBACK_STORY_INVOICE_COUNT = 8;
const FALLBACK_STORY_BAD_COUNT = 2;
const FALLBACK_STORY_COPY_COUNT = 7;

function storyAgeLabel(dayIndex: number): string {
  if (!Number.isFinite(dayIndex) || dayIndex <= 0) {
    return "Newest";
  }
  const days = Math.round(dayIndex);
  return `${days} ${days === 1 ? "day" : "days"} old`;
}

function fallbackStoryFacts(): StoryTourFacts {
  const invoices: StoryInvoiceFact[] = Array.from({ length: FALLBACK_STORY_INVOICE_COUNT }, (_, index) => {
    const n = index + 1;
    const broken = n === 1 ? "missing" : n === 2 ? "damaged" : null;
    return {
      key: `fallback-invoice-${n}`,
      label: `Invoice ${n}`,
      invoiceNumber: null,
      status: broken ?? "good",
      reason: broken === "missing" ? "File missing" : broken === "damaged" ? "File damaged" : null,
      repaired: broken !== null,
      donorAgeLabel: n === 1 ? "1 day old" : n === 2 ? "6 days old" : null,
    };
  });
  const copies: StoryCopyFact[] = Array.from({ length: FALLBACK_STORY_COPY_COUNT }, (_, day) => ({
    snapshotId: `fallback-copy-${day}`,
    label: day === 0 ? "day 0" : `day -${day}`,
    ageLabel: storyAgeLabel(day),
    isNewest: day === 0,
    isDonor: day === 1 || day === 6,
    donorFor: day === 1 ? ["Invoice 1"] : day === 6 ? ["Invoice 2"] : [],
  }));
  const picks: StoryPickFact[] = [
    { invoiceLabel: "Invoice 1", copyAgeLabel: "1 day old" },
    { invoiceLabel: "Invoice 2", copyAgeLabel: "6 days old" },
  ];
  return {
    totalInvoices: FALLBACK_STORY_INVOICE_COUNT,
    goodInvoices: FALLBACK_STORY_INVOICE_COUNT - FALLBACK_STORY_BAD_COUNT,
    badInvoices: FALLBACK_STORY_BAD_COUNT,
    invoices,
    copies,
    donorCopies: copies.filter((copy) => copy.isDonor),
    failedInvoices: invoices.filter((invoice) => invoice.status !== "good"),
    picks,
    allRecovered: true,
    source: "fallback",
  };
}

function dayIndexFromLabel(label: string | null | undefined): number | null {
  if (!label) {
    return null;
  }
  const match = /day\s*-?\s*(\d+)/i.exec(label);
  if (!match) {
    return null;
  }
  const value = Number(match[1]);
  if (!Number.isFinite(value)) {
    return null;
  }
  return /day\s*-/i.test(label) ? Math.abs(value) : 0;
}

/**
 * Derives the plain story-tour facts (counts, broken invoices with a short reason,
 * donor copy ages and which copy each repaired invoice came from) from a recorded run.
 * Falls back to the fixed practice story when the run data is missing.
 */
export function deriveStoryTourFacts(detail?: RunDetail | null): StoryTourFacts {
  if (!detail) {
    return fallbackStoryFacts();
  }
  const evidence = derivePrimaryEvidence(detail);
  const baseSnapshot = evidence.baseSnapshot ?? latestSnapshotOf(detail.inventory);
  const documents = [...(baseSnapshot?.documents ?? [])].sort((left, right) =>
    left.invoice_number.localeCompare(right.invoice_number, undefined, { numeric: true }),
  );
  if (documents.length === 0) {
    return fallbackStoryFacts();
  }
  const snapshotById = new Map(detail.inventory.map((snapshot) => [snapshot.id, snapshot]));
  const ageBySnapshotId = (snapshotId: string, label?: string | null): string => {
    const snapshot = snapshotById.get(snapshotId);
    if (snapshot) {
      return storyAgeLabel(snapshot.day_index);
    }
    return storyAgeLabel(dayIndexFromLabel(label) ?? 0);
  };

  const failures = new Map<string, { status: StoryInvoiceStatus; reason: string }>();
  for (const check of evidence.failingChecks) {
    const filename = checkFilenameFromName(check.name);
    if (!filename) {
      continue;
    }
    const missing =
      check.error_category === "missing_document" ||
      check.error_category === "document_presence" ||
      check.name.startsWith("document_presence:");
    if (missing) {
      failures.set(filename, { status: "missing", reason: "File missing" });
    } else if (!failures.has(filename)) {
      failures.set(filename, { status: "damaged", reason: "File damaged" });
    }
  }
  for (const filename of evidence.failedFiles) {
    if (!failures.has(filename)) {
      failures.set(filename, { status: "damaged", reason: "File damaged" });
    }
  }

  const passed = evidence.passedReconstruction;
  const mapping = passed?.mapping ?? [];
  const recovery = detail.verdict?.recovery ?? null;
  const donorByFilename = new Map<string, { snapshotId: string; label: string | null | undefined }>();
  for (const item of mapping) {
    donorByFilename.set(item.filename, {
      snapshotId: item.donor_snapshot_id,
      label: item.donor_label ?? snapshotById.get(item.donor_snapshot_id)?.label,
    });
  }
  for (const donor of recovery?.donors ?? []) {
    if (!donorByFilename.has(donor.filename)) {
      donorByFilename.set(donor.filename, {
        snapshotId: donor.donor_snapshot_id,
        label: donor.donor_label ?? snapshotById.get(donor.donor_snapshot_id)?.label,
      });
    }
  }
  if (failures.size === 0) {
    for (const filename of donorByFilename.keys()) {
      failures.set(filename, { status: "damaged", reason: "File damaged" });
    }
  }

  const invoices: StoryInvoiceFact[] = documents.map((document, index) => {
    const failure = failures.get(document.filename) ?? null;
    const donor = donorByFilename.get(document.filename) ?? null;
    const repaired = failure !== null && donor !== null;
    const key = document.invoice_id || document.filename;
    return {
      key,
      label: `Invoice ${index + 1}`,
      invoiceNumber: document.invoice_number || null,
      status: failure?.status ?? "good",
      reason: failure?.reason ?? null,
      repaired,
      donorAgeLabel: repaired && donor ? ageBySnapshotId(donor.snapshotId, donor.label) : null,
    };
  });

  const invoiceByFilename = new Map(documents.map((document, index) => [document.filename, invoices[index] ?? null]));
  const picks: StoryPickFact[] = [];
  const donorSnapshotByInvoice = new Map<string, string>();
  for (const [filename, donor] of donorByFilename) {
    const invoice = invoiceByFilename.get(filename);
    if (!invoice) {
      continue;
    }
    picks.push({ invoiceLabel: invoice.label, copyAgeLabel: ageBySnapshotId(donor.snapshotId, donor.label) });
    donorSnapshotByInvoice.set(invoice.key, donor.snapshotId);
  }
  picks.sort((left, right) => left.invoiceLabel.localeCompare(right.invoiceLabel, undefined, { numeric: true }));

  const hasFailures = invoices.some((invoice) => invoice.status !== "good");
  if (hasFailures && picks.length === 0) {
    return fallbackStoryFacts();
  }

  const donorLabelsBySnapshot = new Map<string, string[]>();
  for (const invoice of invoices) {
    const snapshotId = donorSnapshotByInvoice.get(invoice.key);
    if (!snapshotId) {
      continue;
    }
    const list = donorLabelsBySnapshot.get(snapshotId) ?? [];
    list.push(invoice.label);
    donorLabelsBySnapshot.set(snapshotId, list);
  }

  const newestSnapshotId = baseSnapshot?.id ?? null;
  const copies: StoryCopyFact[] = [...detail.inventory]
    .sort((left, right) => left.day_index - right.day_index)
    .map((snapshot) => {
      const donorFor = donorLabelsBySnapshot.get(snapshot.id) ?? [];
      return {
        snapshotId: snapshot.id,
        label: snapshot.label,
        ageLabel: storyAgeLabel(snapshot.day_index),
        isNewest: snapshot.id === newestSnapshotId || snapshot.day_index === 0,
        isDonor: donorFor.length > 0,
        donorFor,
      };
    });

  const badCount = invoices.filter((invoice) => invoice.status !== "good").length;
  const afterCounts = evidence.afterCounts ?? passed?.after_counts ?? null;
  const allRecovered = afterCounts
    ? afterCounts.verified_documents === invoices.length && afterCounts.total_documents === invoices.length
    : invoices.every((invoice) => invoice.status === "good" || invoice.repaired);

  return {
    totalInvoices: invoices.length,
    goodInvoices: invoices.length - badCount,
    badInvoices: badCount,
    invoices,
    copies,
    donorCopies: copies.filter((copy) => copy.isDonor),
    failedInvoices: invoices.filter((invoice) => invoice.status !== "good"),
    picks,
    allRecovered,
    source: "recorded",
  };
}

export async function discoverDemoCatalog(
  runs: RunSummary[],
  cache: Map<string, RunDetail>,
  options: DiscoverOptions,
): Promise<DemoCatalogData> {
  const isCurrent = options.isCurrent;
  const maxFetches = options.maxFetches ?? MAX_DISCOVERY_FETCHES;
  let fetches = 0;

  const loadDetail = async (runId: string): Promise<RunDetail> => {
    const cached = cache.get(runId);
    if (cached) {
      return cached;
    }
    if (fetches >= maxFetches) {
      throw new BudgetExhaustedError();
    }
    fetches += 1;
    const detail = await fetchRun(runId);
    cache.set(runId, detail);
    return detail;
  };

  const findCase = async (
    candidates: RunSummary[],
    predicate: (detail: RunDetail, run: RunSummary) => boolean,
  ): Promise<RecordedCase | null> => {
    let tried = 0;
    for (const run of candidates) {
      if (!isCurrent()) {
        return null;
      }
      if (tried >= MAX_CANDIDATES_PER_CASE) {
        break;
      }
      if (!cache.has(run.id) && fetches >= maxFetches) {
        break;
      }
      tried += 1;
      try {
        const detail = await loadDetail(run.id);
        if (!isCurrent()) {
          return null;
        }
        if (predicate(detail, run)) {
          return { run, detail };
        }
      } catch (error) {
        if (!isCurrent()) {
          return null;
        }
        if (error instanceof BudgetExhaustedError) {
          break;
        }
      }
    }
    return null;
  };

  const terminalRuns = runs.filter(isTerminalRun).sort((left, right) => recencyTime(right) - recencyTime(left));

  const primaryCandidates = terminalRuns
    .filter((run) => {
      const verdict = run.verdict;
      const basis = verdict?.recovery_basis ?? verdict?.recovery?.basis ?? null;
      return Boolean(
        verdict &&
          verdict.outcome === "verified" &&
          basis === "reconstructed" &&
          (run.mode === "challenge" || run.challenge_id),
      );
    })
    .sort((left, right) => {
      const donorDays = (run: RunSummary) =>
        new Set((run.verdict?.recovery?.donors ?? []).map((donor) => donor.donor_snapshot_id)).size;
      const leftMulti = donorDays(left) >= 2 ? 1 : 0;
      const rightMulti = donorDays(right) >= 2 ? 1 : 0;
      return rightMulti - leftMulti || recencyTime(right) - recencyTime(left);
    });

  const incompleteCandidates = terminalRuns
    .filter((run) => run.verdict?.outcome === "incomplete")
    .sort((left, right) => {
      const leftDocs = (left.verdict?.unresolved_documents?.length ?? 0) > 0 ? 1 : 0;
      const rightDocs = (right.verdict?.unresolved_documents?.length ?? 0) > 0 ? 1 : 0;
      return rightDocs - leftDocs || recencyTime(right) - recencyTime(left);
    });

  const primary = await findCase(primaryCandidates, (detail) => {
    const verdict = detail.verdict;
    const basis = verdict?.recovery_basis ?? verdict?.recovery?.basis ?? null;
    return Boolean(
      detail.challenge &&
        verdict &&
        verdict.outcome === "verified" &&
        basis === "reconstructed" &&
        (detail.reconstructions ?? []).some((item) => item.outcome === "passed") &&
        (verdict.recovery?.donors?.length ?? 0) > 0,
    );
  });
  const incomplete = await findCase(incompleteCandidates, (detail) => {
    const verdict = detail.verdict;
    return Boolean(verdict && verdict.outcome === "incomplete" && (verdict.unresolved_documents?.length ?? 0) > 0);
  });

  return { primary, incomplete };
}
