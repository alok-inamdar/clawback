"""Run state machine, idempotent operations, reconciliation and server-side verdicts."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from clawback.challenge import (
    build_run_copy,
    cleanup_challenge_copies,
    load_clean_inventory,
    public_challenge,
    public_challenge_inventory,
    remove_challenge_copy,
    reveal_challenge,
    seal_custom_challenge,
    seal_random_challenge,
)
from clawback.checks import document_check_counts, recommended_action
from clawback.config import Settings
from clawback.contracts import (
    API_SCHEMA_VERSION,
    CHALLENGE_SCHEMA_VERSION,
    CLAIMED_STATUSES,
    MAX_PROBES_PER_RUN,
    MAX_RECONSTRUCTIONS_PER_RUN,
    PROBE_REASON_CODES,
    RECONSTRUCTION_REASON_CODES,
    REPORT_SCHEMA_VERSION,
    SCENARIOS,
    ApiError,
    CreateAttemptRequest,
    CreateChallengeRequest,
    CreateProbeRequest,
    CreateReconstructionRequest,
    CreateRunRequest,
    FinishRunRequest,
    MappingEntry,
    is_terminal,
)
from clawback.reconstruction import (
    DonorError,
    ValidatedRepair,
    compare_faults_to_observed,
    evaluate_donor_document,
    target_document_for_invoice,
    validate_repair_at_use,
)
from clawback.store import (
    Database,
    Redactor,
    append_action,
    append_event,
    canonical_json,
    get_controller_state,
    insert_operation,
    jsonable,
    lookup_operation,
    set_cleanup_blocked,
    sha256_bytes,
    to_iso,
    utcnow,
)

JsonDict = dict[str, Any]

LIMITATIONS = [
    "Synthetic fixtures only; no real customer data is used.",
    "A passing drill verifies one snapshot's database restore, document digests, invoice listing and one known "
    "invoice download; it does not promise full business recovery.",
    "The recovery point gap counts reference invoices absent from the recovered snapshot; it is not confirmed "
    "data loss.",
    "Measured attempt and drill times describe this local synthetic exercise, not a real outage recovery estimate.",
]


def _within(base: Path, rel: str) -> Path:
    root = base.resolve()
    candidate = (base / rel).resolve()
    if not candidate.is_relative_to(root):
        raise ApiError(409, "containment_violation", "Stored artifact path escaped its private directory.")
    return candidate


def load_frozen_manifest(settings: Settings, row: JsonDict) -> tuple[bytes | None, JsonDict | None, str | None]:
    """Read a frozen snapshot's trusted manifest and verify its digest."""
    try:
        manifest_path = _within(settings.state_dir, str(row["manifest_path"]))
    except ApiError:
        return None, None, "manifest_path_outside_root"
    if not (
        manifest_path.is_relative_to(settings.manifests_dir.resolve())
        or manifest_path.is_relative_to(settings.challenges_dir.resolve())
    ):
        return None, None, "manifest_path_outside_root"
    if not manifest_path.is_file():
        return None, None, "manifest_missing"
    data = manifest_path.read_bytes()
    if sha256_bytes(data) != str(row["manifest_digest"]):
        return data, None, "manifest_digest_mismatch"
    try:
        import json

        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return data, None, "manifest_invalid_json"
    if not isinstance(parsed, dict):
        return data, None, "manifest_invalid_shape"
    return data, parsed, None


def inventory_for(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> list[JsonDict]:
    rows = conn.execute(
        "SELECT * FROM run_snapshots WHERE run_id = %s ORDER BY day_index ASC",
        (str(run_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def attempts_for(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> list[JsonDict]:
    attempt_rows = conn.execute(
        "SELECT * FROM attempts WHERE run_id = %s ORDER BY sequence ASC", (str(run_id),)
    ).fetchall()
    check_rows = conn.execute(
        "SELECT * FROM checks WHERE run_id = %s ORDER BY attempt_id, sequence ASC", (str(run_id),)
    ).fetchall()
    checks_by_attempt: dict[str, list[JsonDict]] = {}
    for check in check_rows:
        checks_by_attempt.setdefault(str(check["attempt_id"]), []).append(
            {
                "name": check["name"],
                "phase": check["phase"],
                "expected": check["expected"],
                "observed": check["observed"],
                "outcome": check["outcome"],
                "finding": check["finding"],
                "recommended_action": check["recommended_action"],
                "error_category": check["error_category"],
            }
        )
    result: list[JsonDict] = []
    for row in attempt_rows:
        attempt = jsonable(dict(row))
        attempt["checks"] = checks_by_attempt.get(str(row["id"]), [])
        result.append(attempt)
    return result


def events_for(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> list[JsonDict]:
    rows = conn.execute(
        "SELECT seq, at, actor, kind, detail, attempt_id FROM events WHERE run_id = %s ORDER BY seq ASC",
        (str(run_id),),
    ).fetchall()
    return [jsonable(dict(r)) for r in rows]


def run_row(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> JsonDict | None:
    row = conn.execute("SELECT * FROM runs WHERE id = %s", (str(run_id),)).fetchone()
    return dict(row) if row else None


def snapshot_public(row: JsonDict, verification: JsonDict | None = None) -> JsonDict:
    snap_id = row["snapshot_id"] if "snapshot_id" in row else row["id"]
    return {
        "id": str(snap_id),
        "label": row["label"],
        "day_index": int(row["day_index"]),
        "capture_time": to_iso(row["capture_time"]),
        "receipt": {
            "job_id": row["receipt_job_id"],
            "status": row["receipt_status"],
            "recorded_at": to_iso(row["receipt_recorded_at"]),
            "pg_dump_version": row["pg_dump_version"],
            "dump_bytes": int(row["dump_bytes"]),
        },
        "verification": verification or {"state": "untested", "attempt_id": None, "error_category": None},
    }


def _snapshot_verification(attempt: JsonDict | None, cleanup_blocked: bool) -> JsonDict:
    if attempt is None:
        return {"state": "untested", "attempt_id": None, "error_category": None}
    state: str
    if attempt.get("outcome") is None:
        state = "running"
    elif attempt["outcome"] == "passed":
        state = "passed"
    elif attempt["outcome"] == "failed":
        state = "failed"
    elif attempt.get("cleanup_status") == "failed":
        state = "cleanup_failed"
    else:
        state = "infra_error"
    return {
        "state": state,
        "attempt_id": str(attempt["id"]),
        "error_category": attempt.get("error_category"),
        "retry": int(attempt.get("retry", 0)),
        "cleanup_blocked": cleanup_blocked and state in ("cleanup_failed", "infra_error"),
    }


def proof_metadata(settings: Settings, row: JsonDict | None, run: JsonDict) -> JsonDict | None:
    if row is None:
        return None
    expired = bool(row.get("expired")) or bool(run.get("artifacts_expired"))
    available = False
    if not expired:
        try:
            path = _within(settings.artifacts_dir, str(row["storage_path"]))
            available = path.is_file()
        except ApiError:
            available = False
    return {
        "available": available,
        "expired": expired,
        "url": f"/api/runs/{run['id']}/proof" if available else None,
        "invoice_id": str(row["invoice_id"]),
        "filename": row["filename"],
        "byte_size": int(row["byte_size"]),
        "sha256": row["sha256"],
        "captured_at": to_iso(row["captured_at"]),
        "attempt_id": str(row.get("attempt_id")) if row.get("attempt_id") else None,
        "label": "Captured artifact after teardown; synthetic fixture PDF.",
        "synthetic": True,
    }


def compute_next(
    run: JsonDict,
    inventory: list[JsonDict],
    attempts: list[JsonDict],
    cleanup_blocked: bool,
    now: datetime,
    drill_timeout_seconds: float,
) -> JsonDict:
    status = str(run["status"])
    if is_terminal(status):
        return {
            "actions": [],
            "finish_allowed": False,
            "terminal": True,
            "blocked_reason": None,
            "why": "Run is terminal.",
        }
    if cleanup_blocked:
        return {
            "actions": [],
            "finish_allowed": False,
            "terminal": False,
            "blocked_reason": "cleanup_blocked",
            "why": "Cleanup failed for a previous attempt; reconcile stale project-labelled resources before "
            "continuing.",
        }
    created_at = run["created_at"]
    if (now - created_at).total_seconds() > drill_timeout_seconds:
        return {
            "actions": [
                {
                    "action": "finish",
                    "candidate_id": None,
                    "retry": None,
                    "reason_codes": [],
                    "why": "Drill time limit reached; finish the drill as inconclusive.",
                }
            ],
            "finish_allowed": True,
            "terminal": False,
            "blocked_reason": None,
            "why": "Drill time limit reached; finish the drill as inconclusive.",
        }
    by_id = {str(s["snapshot_id"]): s for s in inventory}
    if not inventory:
        return {
            "actions": [],
            "finish_allowed": False,
            "terminal": False,
            "blocked_reason": "fixtures_missing",
            "why": "Run has no frozen inventory.",
        }
    if not attempts:
        candidate = inventory[0]
        return {
            "actions": [
                {
                    "action": "attempt",
                    "candidate_id": str(candidate["snapshot_id"]),
                    "retry": 0,
                    "reason_codes": ["newest_first"],
                    "why": f"Start with the newest snapshot ({candidate['label']}).",
                }
            ],
            "finish_allowed": False,
            "terminal": False,
            "blocked_reason": None,
            "why": f"Start with the newest snapshot ({candidate['label']}).",
        }
    last = attempts[-1]
    if last.get("outcome") is None:
        why = "An attempt is currently running for this drill; wait for it to complete before choosing again."
        return {
            "actions": [],
            "finish_allowed": False,
            "terminal": False,
            "blocked_reason": "attempt_in_progress",
            "why": why,
        }
    if last.get("outcome") == "infra_error":
        if int(last.get("retry", 0)) == 0:
            retry_candidate = by_id.get(str(last["snapshot_id"]))
            label = retry_candidate["label"] if retry_candidate else "candidate"
            why = (
                f"Infrastructure failure on {label}; one retry in a fresh environment is permitted "
                "before concluding the drill is inconclusive."
            )
            return {
                "actions": [
                    {
                        "action": "attempt",
                        "candidate_id": str(last["snapshot_id"]),
                        "retry": 1,
                        "reason_codes": ["retry_infra_error"],
                        "why": why,
                    }
                ],
                "finish_allowed": False,
                "terminal": False,
                "blocked_reason": None,
                "why": why,
            }
        why = "Infrastructure failure persisted; finish the drill as inconclusive."
        return {
            "actions": [
                {
                    "action": "finish",
                    "candidate_id": None,
                    "retry": None,
                    "reason_codes": [],
                    "why": why,
                }
            ],
            "finish_allowed": True,
            "terminal": False,
            "blocked_reason": None,
            "why": why,
        }
    if last.get("outcome") == "passed":
        why = "The verified snapshot passed every check; finish the drill to compute the verdict."
        return {
            "actions": [{"action": "finish", "candidate_id": None, "retry": None, "reason_codes": [], "why": why}],
            "finish_allowed": True,
            "terminal": False,
            "blocked_reason": None,
            "why": why,
        }
    attempted = {str(a["snapshot_id"]) for a in attempts}
    untried = [s for s in inventory if str(s["snapshot_id"]) not in attempted]
    if untried:
        candidate = untried[0]
        why = (
            f"Previous snapshot failed deterministic checks; try the next older untested snapshot "
            f"({candidate['label']})."
        )
        return {
            "actions": [
                {
                    "action": "attempt",
                    "candidate_id": str(candidate["snapshot_id"]),
                    "retry": 0,
                    "reason_codes": ["previous_failed", "operator_request"],
                    "why": why,
                }
            ],
            "finish_allowed": False,
            "terminal": False,
            "blocked_reason": None,
            "why": why,
        }
    why = "Every frozen snapshot has a deterministic failure; finish the drill to record exhaustion."
    return {
        "actions": [{"action": "finish", "candidate_id": None, "retry": None, "reason_codes": [], "why": why}],
        "finish_allowed": True,
        "terminal": False,
        "blocked_reason": None,
        "why": why,
    }


def _finding_from_check(attempt: JsonDict, check: JsonDict) -> JsonDict:
    category = check.get("error_category")
    action = check.get("recommended_action") or recommended_action(category)
    finding_text = check.get("finding") or (
        f"{check['name']} failed: expected {check['expected']}, observed {check['observed']}."
    )
    return {
        "snapshot_id": str(attempt["snapshot_id"]),
        "snapshot_label": attempt.get("snapshot_label"),
        "attempt_id": str(attempt["id"]),
        "attempt_sequence": int(attempt["sequence"]),
        "phase": check.get("phase"),
        "check": check["name"],
        "expected": check["expected"],
        "observed": check["observed"],
        "outcome": check["outcome"],
        "error_category": category,
        "finding": finding_text,
        "recommended_action": action,
    }


def challenge_for_run(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> JsonDict | None:
    row = conn.execute(
        """
        SELECT c.* FROM challenges c
        JOIN runs r ON r.challenge_id = c.id
        WHERE r.id = %s
        """,
        (str(run_id),),
    ).fetchone()
    return dict(row) if row else None


def probes_for(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> list[JsonDict]:
    rows = conn.execute(
        "SELECT * FROM probes WHERE run_id = %s ORDER BY sequence ASC", (str(run_id),)
    ).fetchall()
    return [dict(r) for r in rows]


def reconstruction_files_for(
    conn: psycopg.Connection[dict[str, Any]], reconstruction_id: str
) -> list[JsonDict]:
    rows = conn.execute(
        "SELECT * FROM reconstruction_files WHERE reconstruction_id = %s ORDER BY filename ASC, invoice_id ASC",
        (reconstruction_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def reconstructions_for(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> list[JsonDict]:
    rows = conn.execute(
        """
        SELECT r.*, a.sequence AS attempt_sequence
        FROM reconstructions r
        JOIN attempts a ON a.id = r.attempt_id
        WHERE r.run_id = %s
        ORDER BY a.sequence ASC
        """,
        (str(run_id),),
    ).fetchall()
    result: list[JsonDict] = []
    for raw in rows:
        row = dict(raw)
        files = reconstruction_files_for(conn, str(row["id"]))
        files_by_invoice = {str(f["invoice_id"]): f for f in files}
        mapping_raw = row.get("mapping")
        mapping_out: list[JsonDict] = []
        for item in mapping_raw if isinstance(mapping_raw, list) else []:
            if not isinstance(item, dict):
                continue
            invoice_id = str(item.get("invoice_id"))
            file_row = files_by_invoice.get(invoice_id, {})
            mapping_out.append(
                {
                    "invoice_id": invoice_id,
                    "filename": item.get("filename", file_row.get("filename")),
                    "donor_snapshot_id": str(item.get("donor_snapshot_id")),
                    "probe_id": str(item.get("probe_id", file_row.get("probe_id", ""))),
                    "expected_size": item.get("expected_size", file_row.get("expected_size")),
                    "expected_sha256": item.get("expected_sha256", file_row.get("expected_sha256")),
                    "observed_sha256": item.get("observed_sha256", file_row.get("observed_sha256")),
                    "verified": bool(file_row.get("verified", False)),
                    "downloaded": bool(file_row.get("downloaded", False)),
                    "download_status": file_row.get("download_status"),
                    "downloaded_size": file_row.get("downloaded_size"),
                    "downloaded_sha256": file_row.get("downloaded_sha256"),
                }
            )
        result.append(
            {
                "id": str(row["id"]),
                "run_id": str(row["run_id"]),
                "attempt_id": str(row["attempt_id"]),
                "attempt_sequence": int(row["attempt_sequence"]),
                "base_snapshot_id": str(row["base_snapshot_id"]),
                "base_attempt_id": str(row["base_attempt_id"]),
                "reason_code": row["reason_code"],
                "created_at": to_iso(row["created_at"]),
                "finished_at": to_iso(row.get("finished_at")),
                "elapsed_ms": row.get("elapsed_ms"),
                "outcome": row.get("outcome"),
                "error_category": row.get("error_category"),
                "cleanup_status": row["cleanup_status"],
                "mapping": mapping_out,
                "before_counts": {
                    "total_documents": row.get("base_document_count"),
                    "verified_documents": row.get("base_documents_verified"),
                }
                if row.get("base_document_count") is not None
                else None,
                "after_counts": {
                    "total_documents": row.get("base_document_count"),
                    "verified_documents": row.get("recovered_documents_verified"),
                }
                if row.get("base_document_count") is not None
                else None,
            }
        )
    return result


def challenge_actions_for(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> list[JsonDict]:
    rows = conn.execute(
        "SELECT seq, at, actor, action, detail FROM challenge_actions WHERE run_id = %s ORDER BY seq ASC",
        (str(run_id),),
    ).fetchall()
    return [jsonable(dict(r)) for r in rows]


def _labels_by_snapshot(inventory: list[JsonDict]) -> dict[str, str]:
    return {str(s["snapshot_id"]): str(s["label"]) for s in inventory}


def probe_public(row: JsonDict, labels: dict[str, str]) -> JsonDict:
    return {
        "id": str(row["id"]),
        "sequence": int(row["sequence"]),
        "base_snapshot_id": str(row["base_snapshot_id"]),
        "base_label": labels.get(str(row["base_snapshot_id"]), "snapshot"),
        "donor_snapshot_id": str(row["donor_snapshot_id"]),
        "donor_label": labels.get(str(row["donor_snapshot_id"]), "snapshot"),
        "invoice_id": str(row["invoice_id"]),
        "filename": row["filename"],
        "reason_code": row["reason_code"],
        "requested_at": to_iso(row["requested_at"]),
        "outcome": row["outcome"],
        "expected_size": row.get("expected_size"),
        "expected_sha256": row.get("expected_sha256"),
        "observed_size": row.get("observed_size"),
        "observed_sha256": row.get("observed_sha256"),
        "finding": row["finding"],
    }


def _base_attempts_latest(attempts: list[JsonDict]) -> dict[str, JsonDict]:
    latest: dict[str, JsonDict] = {}
    for attempt in attempts:
        if str(attempt.get("kind", "base")) == "base":
            latest[str(attempt["snapshot_id"])] = attempt
    return latest


def _reconstructions_public(
    rows: list[JsonDict], labels: dict[str, str]
) -> list[JsonDict]:
    result: list[JsonDict] = []
    for row in rows:
        item = dict(row)
        item["base_label"] = labels.get(str(row.get("base_snapshot_id")), "snapshot")
        mapping = []
        for entry in row.get("mapping", []):
            enriched = dict(entry)
            enriched["donor_label"] = labels.get(str(entry.get("donor_snapshot_id")), "snapshot")
            mapping.append(enriched)
        item["mapping"] = mapping
        result.append(item)
    return result


def _recon_repairs_map(conn: psycopg.Connection[dict[str, Any]], run_id: UUID) -> dict[tuple[str, str], JsonDict]:
    rows = conn.execute(
        """
        SELECT rf.*, r.base_snapshot_id, r.outcome AS reconstruction_outcome
        FROM reconstruction_files rf
        JOIN reconstructions r ON r.id = rf.reconstruction_id
        WHERE r.run_id = %s AND r.outcome = 'passed' AND rf.verified = true AND rf.downloaded = true
        ORDER BY r.created_at ASC, rf.invoice_id ASC
        """,
        (str(run_id),),
    ).fetchall()
    result: dict[tuple[str, str], JsonDict] = {}
    for raw in rows:
        row = dict(raw)
        result[(str(row["base_snapshot_id"]), str(row["invoice_id"]))] = {
            "reconstruction_id": str(row["reconstruction_id"]),
            "donor_snapshot_id": str(row["donor_snapshot_id"]),
            "probe_id": str(row["probe_id"]),
            "expected_sha256": row["expected_sha256"],
            "observed_sha256": row["observed_sha256"],
            "downloaded": bool(row["downloaded"]),
            "download_status": row.get("download_status"),
        }
    return result


def _reveal_for_run(
    conn: psycopg.Connection[dict[str, Any]],
    challenge_row: JsonDict,
    run_id: UUID,
    inventory: list[JsonDict],
    attempts: list[JsonDict],
) -> JsonDict | None:
    if challenge_row.get("revealed_at") is None:
        return None
    labels = _labels_by_snapshot(inventory)
    base_attempts = [a for a in attempts if str(a.get("kind", "base")) == "base"]
    attempts_by_day: dict[int, list[JsonDict]] = {}
    for attempt in base_attempts:
        snap = next((s for s in inventory if str(s["snapshot_id"]) == str(attempt["snapshot_id"])), None)
        if snap is None:
            continue
        day = int(snap["day_index"])
        item = dict(attempt)
        item["label"] = labels.get(str(attempt["snapshot_id"]), "snapshot")
        attempts_by_day.setdefault(day, []).append(item)
    for items in attempts_by_day.values():
        items.sort(key=lambda a: int(a.get("sequence", 0)))
    raw_faults = list((challenge_row.get("sealed_plan") or {}).get("faults", []))
    labelled_faults: list[JsonDict] = []
    for raw_fault in raw_faults:
        if isinstance(raw_fault, dict):
            fault_copy = dict(raw_fault)
            fault_copy["snapshot_label"] = labels.get(str(fault_copy.get("snapshot_id")), "snapshot")
            labelled_faults.append(fault_copy)
    comparison = compare_faults_to_observed(
        labelled_faults,
        attempts_by_day=attempts_by_day,
        repairs_by_base_invoice=_recon_repairs_map(conn, run_id),
    )
    return reveal_challenge(challenge_row, comparison=comparison)


def compute_challenge_available(
    inventory: list[JsonDict],
    attempts: list[JsonDict],
    probes: list[JsonDict],
    reconstructions: list[JsonDict],
) -> JsonDict:
    latest = _base_attempts_latest(attempts)
    base_choices: list[JsonDict] = []
    eligible_bases: list[JsonDict] = []
    any_in_progress = False
    for attempt in attempts:
        if attempt.get("outcome") is None:
            any_in_progress = True
    for snap in inventory:
        sid = str(snap["snapshot_id"])
        previous = latest.get(sid)
        if previous is None:
            base_choices.append(
                {
                    "snapshot_id": sid,
                    "label": snap["label"],
                    "retry": 0,
                    "reason_codes": ["newest_first", "previous_failed", "operator_request"],
                }
            )
        elif previous.get("outcome") == "infra_error" and int(previous.get("retry", 0)) == 0:
            base_choices.append(
                {
                    "snapshot_id": sid,
                    "label": snap["label"],
                    "retry": 1,
                    "reason_codes": ["retry_infra_error", "operator_request"],
                }
            )
        if (
            previous is not None
            and previous.get("outcome") == "failed"
            and bool(previous.get("database_valid"))
        ):
            eligible_bases.append(
                {
                    "snapshot_id": sid,
                    "label": snap["label"],
                    "base_attempt_id": str(previous["id"]),
                }
            )
    return {
        "base_attempts": base_choices,
        "probes": {
            "remaining": max(0, MAX_PROBES_PER_RUN - len(probes)),
            "reason_codes": list(PROBE_REASON_CODES),
        },
        "reconstructions": {
            "remaining": max(0, MAX_RECONSTRUCTIONS_PER_RUN - len(reconstructions)),
            "reason_codes": list(RECONSTRUCTION_REASON_CODES),
            "eligible_bases": eligible_bases,
        },
        "actions_in_progress": any_in_progress,
    }


def compute_challenge_next(
    run: JsonDict,
    inventory: list[JsonDict],
    attempts: list[JsonDict],
    probes: list[JsonDict],
    reconstructions: list[JsonDict],
    cleanup_blocked: bool,
    now: datetime,
    drill_timeout_seconds: float,
) -> JsonDict:
    status = str(run["status"])
    if is_terminal(status):
        return {
            "actions": [],
            "finish_allowed": False,
            "terminal": True,
            "blocked_reason": None,
            "why": "Run is terminal.",
            "available": compute_challenge_available(inventory, attempts, probes, reconstructions),
        }
    if cleanup_blocked:
        return {
            "actions": [],
            "finish_allowed": False,
            "terminal": False,
            "blocked_reason": "cleanup_blocked",
            "why": "Cleanup failed for a previous attempt; reconcile stale project-labelled resources before "
            "continuing.",
            "available": compute_challenge_available(inventory, attempts, probes, reconstructions),
        }
    available = compute_challenge_available(inventory, attempts, probes, reconstructions)
    if available["actions_in_progress"]:
        return {
            "actions": [],
            "finish_allowed": False,
            "terminal": False,
            "blocked_reason": "attempt_in_progress",
            "why": "An attempt or reconstruction is currently running; wait for it to finish before acting.",
            "available": available,
        }
    deadline_exceeded = (now - run["created_at"]).total_seconds() > drill_timeout_seconds
    if deadline_exceeded:
        why = "Drill time limit reached; finish the drill to compute the verdict."
        return {
            "actions": [],
            "finish_allowed": True,
            "terminal": False,
            "blocked_reason": None,
            "why": why,
            "available": available,
        }
    has_evidence = any(a.get("outcome") is not None for a in attempts)
    why = (
        "Blind challenge: choose any listed base snapshot, probe a donor day/document against the target "
        "reference, submit a probed donor mapping for a failed base with a valid database, or finish to "
        "compute the server verdict. No candidate or mapping is recommended."
    )
    return {
        "actions": [],
        "finish_allowed": bool(has_evidence),
        "terminal": False,
        "blocked_reason": None,
        "why": why,
        "available": available,
    }


def _measured(run: JsonDict, attempts: list[JsonDict]) -> JsonDict:
    durations = [int(a["elapsed_ms"]) for a in attempts if a.get("elapsed_ms") is not None]
    finished_at = run.get("finished_at") or utcnow()
    whole = max(0.0, (finished_at - run["created_at"]).total_seconds())
    return {
        "attempts_total": len(attempts),
        "passed_attempts": sum(1 for a in attempts if a.get("outcome") == "passed"),
        "data_failures": sum(1 for a in attempts if a.get("outcome") == "failed"),
        "infrastructure_failures": sum(1 for a in attempts if a.get("outcome") == "infra_error"),
        "retried_attempts": sum(1 for a in attempts if int(a.get("retry", 0)) > 0),
        "attempt_elapsed_ms": durations,
        "total_attempt_seconds": round(sum(durations) / 1000.0, 2),
        "whole_drill_seconds": round(whole, 2),
        "real_outage_recovery_estimate": None,
        "measurement_note": (
            "Measured attempt time and whole drill time are local synthetic measurements; "
            "no real outage recovery estimate is claimed."
        ),
    }


class RunService:
    """All run, attempt request, finish and reconciliation transitions."""

    def __init__(self, settings: Settings, database: Database, runtime_factory: Any = None):
        from clawback.runtime import DockerRuntime

        self.settings = settings
        self.database = database
        self.runtime_factory = runtime_factory or (lambda: DockerRuntime(settings))
        self.redactor = Redactor(settings)

    # ---------------------------------------------------------------- inventory
    def list_snapshots(self, scenario: str) -> JsonDict:
        if scenario not in SCENARIOS:
            raise ApiError(422, "invalid_scenario", "Unknown scenario.")
        with self.database.session() as conn:
            rows = conn.execute(
                "SELECT * FROM snapshots WHERE scenario = %s ORDER BY day_index ASC", (scenario,)
            ).fetchall()
            if not rows:
                raise ApiError(409, "fixtures_not_seeded", f"Scenario {scenario} fixtures are not seeded.")
            from clawback.contracts import REFERENCE_TIME

            return {
                "schema_version": API_SCHEMA_VERSION,
                "scenario": scenario,
                "synthetic": True,
                "fixture_clock": to_iso(REFERENCE_TIME),
                "reference_time": to_iso(REFERENCE_TIME),
                "snapshots": [snapshot_public(dict(r)) for r in rows],
            }

    # ---------------------------------------------------------------- challenges
    def create_challenge(self, req: CreateChallengeRequest, actor: str = "operator") -> tuple[int, JsonDict, bool]:
        faults_canonical = (
            [
                {"day_index": int(f.day_index), "document": f.document, "fault_type": f.fault_type}
                for f in sorted(req.faults, key=lambda f: (f.day_index, f.document, f.fault_type))
            ]
            if req.faults is not None
            else None
        )
        request_hash = sha256_bytes(
            canonical_json(
                {
                    "kind": "create_challenge",
                    "mode": req.mode,
                    "seed": req.seed,
                    "faults": faults_canonical,
                }
            )
        )
        with self.database.session() as conn:
            replay = lookup_operation(conn, req.operation_key, "create_challenge", request_hash)
            if replay is not None:
                return replay[0], replay[1], False
            clean = load_clean_inventory(self.settings, conn)
            if req.mode == "custom":
                if req.faults is None:
                    raise ApiError(422, "invalid_custom_fault", "Custom challenges require bounded faults.")
                sealed = seal_custom_challenge(clean, list(req.faults))
            else:
                sealed = seal_random_challenge(clean, req.seed)
            now = utcnow()
            challenge_id = uuid4()
            conn.execute(
                """
                INSERT INTO challenges (
                    id, created_at, mode, seed, salt, commitment, sealed_plan, source_scenario, operation_key
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'clean', %s)
                """,
                (
                    str(challenge_id),
                    now,
                    sealed.mode,
                    sealed.seed,
                    sealed.salt,
                    sealed.commitment,
                    Jsonb(sealed.payload),
                    req.operation_key,
                ),
            )
            for fault in sealed.faults:
                conn.execute(
                    """
                    INSERT INTO challenge_faults (
                        challenge_id, day_index, snapshot_id, fault_key, invoice_id, filename, fault_type, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        str(challenge_id),
                        int(fault["day_index"]),
                        str(fault["snapshot_id"]),
                        str(fault["fault_key"]),
                        str(fault["invoice_id"]) if fault.get("invoice_id") else None,
                        str(fault["filename"]) if fault.get("filename") else None,
                        str(fault["fault_type"]),
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM challenges WHERE id = %s", (str(challenge_id),)).fetchone()
            assert row is not None
            body: JsonDict = {
                "schema_version": API_SCHEMA_VERSION,
                "challenge": public_challenge(dict(row)),
                "synthetic": True,
            }
            insert_operation(conn, req.operation_key, "create_challenge", request_hash, None, 201, body)
            return 201, body, True

    def list_challenges(self) -> JsonDict:
        with self.database.session() as conn:
            rows = conn.execute(
                """
                SELECT c.*, r.id AS run_id
                FROM challenges c
                LEFT JOIN runs r ON r.challenge_id = c.id
                ORDER BY c.created_at DESC
                LIMIT 50
                """
            ).fetchall()
            return {
                "schema_version": API_SCHEMA_VERSION,
                "synthetic": True,
                "challenges": [
                    public_challenge(dict(r), run_id=str(r["run_id"]) if r.get("run_id") else None)
                    for r in rows
                ],
            }

    def get_challenge(self, challenge_id: UUID) -> JsonDict:
        with self.database.session() as conn:
            raw = conn.execute("SELECT * FROM challenges WHERE id = %s", (str(challenge_id),)).fetchone()
            if not raw:
                raise ApiError(404, "challenge_not_found", "Unknown challenge ID.")
            row = dict(raw)
            run_raw = conn.execute("SELECT * FROM runs WHERE challenge_id = %s", (str(challenge_id),)).fetchone()
            run_id = str(run_raw["id"]) if run_raw else None
            public = public_challenge(row, run_id=run_id)
            if row.get("revealed_at") is not None and run_raw is not None:
                run_row_dict = dict(run_raw)
                run_uuid = UUID(str(run_row_dict["id"]))
                reveal = _reveal_for_run(
                    conn,
                    row,
                    run_uuid,
                    inventory_for(conn, run_uuid),
                    attempts_for(conn, run_uuid),
                )
                if reveal is not None:
                    public["reveal"] = reveal
            return {"schema_version": CHALLENGE_SCHEMA_VERSION, "challenge": public, "synthetic": True}

    # ---------------------------------------------------------------- detail
    def _detail(self, conn: psycopg.Connection[dict[str, Any]], row: JsonDict, now: datetime | None = None) -> JsonDict:
        run_id = UUID(str(row["id"]))
        now = now or utcnow()
        mode = str(row.get("mode") or "scenario")
        inventory = inventory_for(conn, run_id)
        attempts = attempts_for(conn, run_id)
        latest_by_snapshot: dict[str, JsonDict] = {}
        for attempt in attempts:
            if str(attempt.get("kind", "base")) == "base":
                latest_by_snapshot[str(attempt["snapshot_id"])] = attempt
        state = get_controller_state(conn)
        cleanup_blocked = bool(state["cleanup_blocked"])
        challenge_row = challenge_for_run(conn, run_id) if mode == "challenge" else None
        docs_by_snapshot: dict[str, list[JsonDict]] = {}
        if challenge_row is not None:
            payload = challenge_row.get("sealed_plan")
            if isinstance(payload, dict):
                for item in public_challenge_inventory(payload):
                    docs_by_snapshot[str(item["snapshot_id"])] = list(item["documents"])
        inventory_public = []
        for snap in inventory:
            latest = latest_by_snapshot.get(str(snap["snapshot_id"]))
            verification = _snapshot_verification(latest, cleanup_blocked)
            public_snap = snapshot_public(snap, verification)
            if challenge_row is not None:
                public_snap["documents"] = docs_by_snapshot.get(str(snap["snapshot_id"]), [])
            inventory_public.append(public_snap)
        events = events_for(conn, run_id)
        proof_row = conn.execute("SELECT * FROM proofs WHERE run_id = %s", (str(run_id),)).fetchone()
        probes_rows = probes_for(conn, run_id) if mode == "challenge" else []
        reconstruction_rows = reconstructions_for(conn, run_id) if mode == "challenge" else []
        if mode == "challenge":
            next_info = compute_challenge_next(
                row,
                inventory,
                attempts,
                probes_rows,
                reconstruction_rows,
                cleanup_blocked,
                now,
                self.settings.drill_timeout_seconds,
            )
        else:
            next_info = compute_next(
                row,
                inventory,
                attempts,
                cleanup_blocked,
                now,
                self.settings.drill_timeout_seconds,
            )
        stale = (
            str(row["status"]) in ("queued", "active")
            and (now - row["heartbeat_at"]).total_seconds() > self.settings.stale_after_seconds
        )
        latest_attempt = attempts[-1] if attempts else None
        proof = proof_metadata(self.settings, dict(proof_row) if proof_row else None, row)
        detail: JsonDict = {
            "schema_version": API_SCHEMA_VERSION,
            "run": {
                "id": str(row["id"]),
                "scenario": row["scenario"],
                "mode": mode,
                "challenge_id": str(row["challenge_id"]) if row.get("challenge_id") else None,
                "status": row["status"],
                "reference_time": to_iso(row["reference_time"]),
                "fixture_clock": to_iso(row["reference_time"]),
                "target_hours": int(row["target_hours"]),
                "created_at": to_iso(row["created_at"]),
                "started_at": to_iso(row["started_at"]),
                "finished_at": to_iso(row["finished_at"]),
                "heartbeat_at": to_iso(row["heartbeat_at"]),
                "stale": bool(stale),
                "artifacts_expired": bool(row["artifacts_expired"]),
                "synthetic": True,
            },
            "verdict": jsonable(row["verdict"]) if row.get("verdict") is not None else None,
            "inventory": inventory_public,
            "attempts": attempts,
            "checks": latest_attempt["checks"] if latest_attempt else [],
            "events": events,
            "next": next_info,
            "proof": proof,
            "cleanup_blocked": cleanup_blocked,
            "cleanup_blocked_reason": state.get("cleanup_blocked_reason") if cleanup_blocked else None,
        }
        if mode == "challenge" and challenge_row is not None:
            labels = _labels_by_snapshot(inventory)
            challenge_public = public_challenge(challenge_row, run_id=str(run_id))
            if challenge_row.get("revealed_at") is not None:
                reveal = _reveal_for_run(conn, challenge_row, run_id, inventory, attempts)
                if reveal is not None:
                    challenge_public["reveal"] = reveal
            probes_public = [probe_public(p, labels) for p in probes_rows]
            reconstructions_public = _reconstructions_public(reconstruction_rows, labels)
            recon_attempt_ids = {str(r["attempt_id"]) for r in reconstruction_rows}
            if proof is not None and proof.get("attempt_id"):
                proof["recovery_basis"] = (
                    "reconstructed" if str(proof["attempt_id"]) in recon_attempt_ids else "original"
                )
            detail["challenge"] = challenge_public
            detail["probes"] = probes_public
            detail["reconstructions"] = reconstructions_public
            detail["actions"] = challenge_actions_for(conn, run_id)
            detail["available_actions"] = next_info.get("available")
        return detail

    def get_run_detail(self, run_id: UUID) -> JsonDict:
        with self.database.session() as conn:
            row = run_row(conn, run_id)
            if not row:
                raise ApiError(404, "run_not_found", "Unknown run ID.")
            return self._detail(conn, row)

    def list_runs(self) -> JsonDict:
        with self.database.session() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT 100").fetchall()
            runs: list[JsonDict] = []
            for raw in rows:
                row = dict(raw)
                run_id = UUID(str(row["id"]))
                attempts = attempts_for(conn, run_id)
                verdict = row.get("verdict")
                runs.append(
                    {
                        "id": str(row["id"]),
                        "scenario": row["scenario"],
                        "mode": str(row.get("mode") or "scenario"),
                        "challenge_id": str(row["challenge_id"]) if row.get("challenge_id") else None,
                        "status": row["status"],
                        "reference_time": to_iso(row["reference_time"]),
                        "target_hours": int(row["target_hours"]),
                        "created_at": to_iso(row["created_at"]),
                        "started_at": to_iso(row["started_at"]),
                        "finished_at": to_iso(row["finished_at"]),
                        "heartbeat_at": to_iso(row["heartbeat_at"]),
                        "verdict": jsonable(verdict) if verdict is not None else None,
                        "attempt_count": len(attempts),
                        "stale": str(row["status"]) in ("queued", "active")
                        and (utcnow() - row["heartbeat_at"]).total_seconds() > self.settings.stale_after_seconds,
                    }
                )
            state = get_controller_state(conn)
            return {
                "schema_version": API_SCHEMA_VERSION,
                "synthetic": True,
                "runs": runs,
                "cleanup_blocked": bool(state["cleanup_blocked"]),
            }

    # ---------------------------------------------------------------- create run
    def create_run(self, req: CreateRunRequest, actor: str = "agent") -> tuple[int, JsonDict, bool]:
        request_hash = sha256_bytes(
            canonical_json(
                {
                    "kind": "create_run",
                    "scenario": req.scenario,
                    "challenge_id": str(req.challenge_id) if req.challenge_id is not None else None,
                    "target_hours": req.target_hours,
                }
            )
        )
        copied_run_id: UUID | None = None
        try:
            with self.database.session() as conn:
                replay = lookup_operation(conn, req.operation_key, "create_run", request_hash)
                if replay is not None:
                    return replay[0], replay[1], False
                active = conn.execute("SELECT id FROM runs WHERE status IN ('queued', 'active') LIMIT 1").fetchone()
                if active:
                    raise ApiError(409, "run_already_active", "Another drill is active; finish or interrupt it first.")
                from clawback.contracts import REFERENCE_TIME

                now = utcnow()
                run_id = uuid4()
                mode = "challenge" if req.challenge_id is not None else "scenario"
                challenge_id = req.challenge_id
                if mode == "challenge":
                    challenge_raw = conn.execute(
                        "SELECT * FROM challenges WHERE id = %s FOR UPDATE", (str(req.challenge_id),)
                    ).fetchone()
                    if not challenge_raw:
                        raise ApiError(404, "challenge_not_found", "Unknown challenge ID.")
                    existing = conn.execute(
                        "SELECT id FROM runs WHERE challenge_id = %s", (str(req.challenge_id),)
                    ).fetchone()
                    if existing:
                        raise ApiError(
                            409, "challenge_already_started", "This blind challenge already has a run."
                        )
                    challenge_row = dict(challenge_raw)
                    copied_run_id = run_id
                    snapshot_rows = build_run_copy(self.settings, conn, run_id, challenge_row)
                    scenario = "clean"
                else:
                    scenario = str(req.scenario)
                    snapshots = conn.execute(
                        "SELECT * FROM snapshots WHERE scenario = %s ORDER BY day_index ASC",
                        (scenario,),
                    ).fetchall()
                    if len(snapshots) == 0:
                        raise ApiError(409, "fixtures_not_seeded", f"Scenario {scenario} fixtures are not seeded.")
                    if len(snapshots) != 7 or int(snapshots[0]["day_index"]) != 0:
                        raise ApiError(
                            409, "fixtures_incomplete", "Scenario fixtures are not a complete seven-snapshot inventory."
                        )
                    snapshot_rows = []
                    for raw in snapshots:
                        snap = dict(raw)
                        snapshot_rows.append(
                            {
                                "run_id": run_id,
                                "snapshot_id": str(snap["id"]),
                                "scenario": snap["scenario"],
                                "day_index": snap["day_index"],
                                "label": snap["label"],
                                "capture_time": snap["capture_time"],
                                "manifest_path": snap["manifest_path"],
                                "manifest_digest": snap["manifest_digest"],
                                "dump_path": snap["dump_path"],
                                "dump_bytes": snap["dump_bytes"],
                                "dump_sha256": snap["dump_sha256"],
                                "documents_dir": snap["documents_dir"],
                                "invoice_count": snap["invoice_count"],
                                "total_cents": snap["total_cents"],
                                "receipt_job_id": snap["receipt_job_id"],
                                "receipt_status": snap["receipt_status"],
                                "receipt_recorded_at": snap["receipt_recorded_at"],
                                "pg_dump_version": snap["pg_dump_version"],
                            }
                        )
                conn.execute(
                    """
                    INSERT INTO runs (
                        id, scenario, mode, challenge_id, reference_time, target_hours, status, created_at, heartbeat_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s, %s)
                    """,
                    (
                        str(run_id),
                        scenario,
                        mode,
                        str(challenge_id) if challenge_id is not None else None,
                        REFERENCE_TIME,
                        req.target_hours,
                        now,
                        now,
                    ),
                )
                for row_snap in snapshot_rows:
                    conn.execute(
                        """
                        INSERT INTO run_snapshots (
                            run_id, snapshot_id, scenario, day_index, label, capture_time, manifest_path,
                            manifest_digest, dump_path, dump_bytes, dump_sha256, documents_dir, invoice_count,
                            total_cents, receipt_job_id, receipt_status, receipt_recorded_at, pg_dump_version
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        )
                        """,
                        (
                            str(run_id),
                            str(row_snap["snapshot_id"]),
                            row_snap["scenario"],
                            row_snap["day_index"],
                            row_snap["label"],
                            row_snap["capture_time"],
                            row_snap["manifest_path"],
                            row_snap["manifest_digest"],
                            row_snap["dump_path"],
                            row_snap["dump_bytes"],
                            row_snap["dump_sha256"],
                            row_snap["documents_dir"],
                            row_snap["invoice_count"],
                            row_snap["total_cents"],
                            row_snap["receipt_job_id"],
                            row_snap["receipt_status"],
                            row_snap["receipt_recorded_at"],
                            row_snap["pg_dump_version"],
                        ),
                    )
                if mode == "challenge":
                    detail_text = (
                        f"Blind challenge {challenge_id} queued with a {req.target_hours}h recovery point target; "
                        f"{len(snapshot_rows)} private snapshot copies frozen. Synthetic fixtures. "
                        "Sealed faults are withheld until terminal verdict."
                    )
                else:
                    detail_text = (
                        f"Scenario {scenario} queued with a {req.target_hours}h recovery point target; "
                        f"{len(snapshot_rows)} backup receipts frozen. Synthetic fixtures."
                    )
                append_event(
                    conn,
                    run_id,
                    actor,
                    "run_queued",
                    detail_text,
                    self.redactor,
                    at=now,
                )
                row = run_row(conn, run_id)
                assert row is not None
                body = self._detail(conn, row, now=now)
                insert_operation(conn, req.operation_key, "create_run", request_hash, run_id, 201, body)
                return 201, body, True
        except psycopg.errors.UniqueViolation as exc:
            if copied_run_id is not None:
                remove_challenge_copy(self.settings, copied_run_id)
            raise ApiError(409, "run_already_active", "Another drill is active; finish or interrupt it first.") from exc
        except Exception:
            if copied_run_id is not None:
                remove_challenge_copy(self.settings, copied_run_id)
            raise

    # ---------------------------------------------------------------- create attempt
    def create_attempt(
        self, run_id: UUID, req: CreateAttemptRequest, actor: str = "agent"
    ) -> tuple[int, JsonDict, bool, UUID | None]:
        request_hash = sha256_bytes(
            canonical_json(
                {
                    "kind": "create_attempt",
                    "run_id": str(run_id),
                    "candidate_id": str(req.candidate_id),
                    "reason_code": req.reason_code,
                }
            )
        )
        with self.database.session() as conn:
            raw = conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (str(run_id),)).fetchone()
            if not raw:
                raise ApiError(404, "run_not_found", "Unknown run ID.")
            run = dict(raw)
            replay = lookup_operation(conn, req.operation_key, "create_attempt", request_hash)
            if replay is not None:
                replay_body = replay[1]
                return replay[0], replay_body, False, None
            if is_terminal(str(run["status"])):
                raise ApiError(409, "run_terminal", "Run is already terminal.")
            state = get_controller_state(conn)
            if bool(state["cleanup_blocked"]):
                raise ApiError(
                    409,
                    "cleanup_blocked",
                    "A previous attempt's cleanup failed; reconcile project-labelled recovery resources before "
                    "continuing.",
                )
            now = utcnow()
            inventory = inventory_for(conn, run_id)
            attempts = attempts_for(conn, run_id)
            by_id = {str(s["snapshot_id"]): s for s in inventory}
            candidate_s = str(req.candidate_id)
            if candidate_s not in by_id:
                raise ApiError(404, "unknown_candidate", "Candidate is not in this run's frozen inventory.")
            mode = str(run.get("mode") or "scenario")
            if mode == "challenge":
                if any(a.get("outcome") is None for a in attempts):
                    raise ApiError(
                        409,
                        "attempt_in_progress",
                        "An attempt or reconstruction is already running for this run; wait before requesting another.",
                    )
                if (now - run["created_at"]).total_seconds() > self.settings.drill_timeout_seconds:
                    raise ApiError(409, "run_not_attemptable", "Drill time limit reached; finish the drill.")
                prior_base = [
                    a
                    for a in attempts
                    if str(a.get("kind", "base")) == "base" and str(a["snapshot_id"]) == candidate_s
                ]
                if not prior_base:
                    retry = 0
                else:
                    last_base = prior_base[-1]
                    if last_base.get("outcome") == "infra_error" and int(last_base.get("retry", 0)) == 0:
                        retry = 1
                    else:
                        raise ApiError(
                            409,
                            "candidate_already_attempted",
                            "Candidate was already attempted; retries are only allowed once for infrastructure errors.",
                        )
            else:
                next_info = compute_next(
                    run, inventory, attempts, False, now, self.settings.drill_timeout_seconds
                )
                attempt_action = next((a for a in next_info["actions"] if a.get("action") == "attempt"), None)
                if attempt_action is None:
                    raise ApiError(
                        409, "run_not_attemptable", str(next_info.get("why") or "Run cannot accept another attempt.")
                    )
                if attempt_action.get("candidate_id") != candidate_s:
                    attempted = {str(a["snapshot_id"]) for a in attempts}
                    if candidate_s in attempted:
                        raise ApiError(
                            409,
                            "candidate_already_attempted",
                            "Candidate was already attempted; retries are only allowed once for infrastructure errors.",
                        )
                    raise ApiError(
                        409,
                        "candidate_out_of_order",
                        "Skipped newer untested snapshot; next permitted candidate is "
                        f"{attempt_action.get('candidate_id')}.",
                    )
                retry = int(attempt_action["retry"])
                if retry == 1 and req.reason_code not in ("retry_infra_error", "operator_request"):
                    # Retry semantics are derived server-side; reason code stays a bounded audit label.
                    retry = 1
            seq_row = conn.execute(
                "SELECT coalesce(max(sequence), 0) + 1 AS next_seq FROM attempts WHERE run_id = %s",
                (str(run_id),),
            ).fetchone()
            sequence = int(seq_row["next_seq"]) if seq_row else 1
            attempt_id = uuid4()
            conn.execute(
                """
                INSERT INTO attempts (
                    id, run_id, snapshot_id, sequence, retry, phase, outcome, error_category,
                    reason_code, started_at, cleanup_status
                ) VALUES (%s, %s, %s, %s, %s, 'preflight', NULL, NULL, %s, %s, 'pending')
                """,
                (
                    str(attempt_id),
                    str(run_id),
                    candidate_s,
                    sequence,
                    retry,
                    req.reason_code,
                    now,
                ),
            )
            first_attempt = not attempts
            conn.execute(
                """
                UPDATE runs
                SET status = 'active',
                    started_at = coalesce(started_at, %s),
                    heartbeat_at = %s
                WHERE id = %s
                """,
                (now, now, str(run_id)),
            )
            candidate_label = by_id[candidate_s]["label"]
            if first_attempt:
                append_event(
                    conn,
                    run_id,
                    "controller",
                    "run_activated",
                    "Drill activated on the first attempt request.",
                    self.redactor,
                    at=now,
                )
            append_event(
                conn,
                run_id,
                actor,
                "attempt_requested",
                f"Requested attempt {sequence} on {candidate_label} (retry {retry}, reason {req.reason_code}).",
                self.redactor,
                attempt_id=attempt_id,
                at=now,
            )
            if mode == "challenge":
                append_action(
                    conn,
                    run_id,
                    actor,
                    "base_attempt",
                    {
                        "attempt_id": str(attempt_id),
                        "sequence": sequence,
                        "snapshot_id": candidate_s,
                        "snapshot_label": candidate_label,
                        "retry": retry,
                        "reason_code": req.reason_code,
                        "outcome": "running",
                    },
                    self.redactor,
                    at=now,
                )
            body: JsonDict = {
                "schema_version": API_SCHEMA_VERSION,
                "attempt_id": str(attempt_id),
                "run_id": str(run_id),
                "sequence": sequence,
                "snapshot_id": candidate_s,
                "retry": retry,
                "kind": "base",
                "status": "accepted",
            }
            insert_operation(conn, req.operation_key, "create_attempt", request_hash, run_id, 202, body)
            return 202, body, True, attempt_id

    # ---------------------------------------------------------------- probe / reconstruction requests
    def create_probe(self, run_id: UUID, req: CreateProbeRequest, actor: str = "agent") -> tuple[int, JsonDict, bool]:
        request_hash = sha256_bytes(
            canonical_json(
                {
                    "kind": "create_probe",
                    "run_id": str(run_id),
                    "base_snapshot_id": str(req.base_snapshot_id),
                    "donor_snapshot_id": str(req.donor_snapshot_id),
                    "invoice_id": str(req.invoice_id),
                    "reason_code": req.reason_code,
                }
            )
        )
        with self.database.session() as conn:
            raw = conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (str(run_id),)).fetchone()
            if not raw:
                raise ApiError(404, "run_not_found", "Unknown run ID.")
            run = dict(raw)
            replay = lookup_operation(conn, req.operation_key, "create_probe", request_hash)
            if replay is not None:
                return replay[0], replay[1], False
            if str(run.get("mode") or "scenario") != "challenge":
                raise ApiError(409, "not_challenge_run", "Donor probes are available only for blind challenge runs.")
            if is_terminal(str(run["status"])):
                raise ApiError(409, "run_terminal", "Run is already terminal.")
            now = utcnow()
            if (now - run["created_at"]).total_seconds() > self.settings.drill_timeout_seconds:
                raise ApiError(409, "run_not_attemptable", "Drill time limit reached; finish the drill.")
            inventory = inventory_for(conn, run_id)
            labels = _labels_by_snapshot(inventory)
            by_id = {str(s["snapshot_id"]): s for s in inventory}
            base_s = str(req.base_snapshot_id)
            donor_s = str(req.donor_snapshot_id)
            if base_s not in by_id or donor_s not in by_id:
                raise ApiError(404, "unknown_candidate", "Snapshot is not in this run's frozen inventory.")
            base_snap = by_id[base_s]
            donor_snap = by_id[donor_s]
            probes = probes_for(conn, run_id)
            if len(probes) >= MAX_PROBES_PER_RUN:
                raise ApiError(409, "action_limit_reached", "Donor probe limit reached for this run.")
            existing_probe = conn.execute(
                """
                SELECT id FROM probes
                WHERE run_id = %s AND base_snapshot_id = %s AND donor_snapshot_id = %s AND invoice_id = %s
                """,
                (str(run_id), base_s, donor_s, str(req.invoice_id)),
            ).fetchone()
            if existing_probe:
                raise ApiError(
                    409,
                    "duplicate_probe",
                    "This donor document was already probed for this target base; use the observed evidence.",
                )
            _, base_manifest, base_error = load_frozen_manifest(self.settings, base_snap)
            if base_error or base_manifest is None:
                raise ApiError(409, "corrupted_manifest", "Target frozen manifest is missing or corrupted.")
            _, donor_manifest, donor_error = load_frozen_manifest(self.settings, donor_snap)
            if donor_error or donor_manifest is None:
                raise ApiError(409, "corrupted_manifest", "Donor frozen manifest is missing or corrupted.")
            donor_dir = self._challenge_documents_dir(run_id, donor_snap)
            try:
                result = evaluate_donor_document(base_manifest, donor_manifest, donor_dir, str(req.invoice_id))
            except DonorError as exc:
                raise ApiError(exc.status_code, exc.code, exc.message) from exc
            seq_row = conn.execute(
                "SELECT coalesce(max(sequence), 0) + 1 AS next_seq FROM probes WHERE run_id = %s",
                (str(run_id),),
            ).fetchone()
            sequence = int(seq_row["next_seq"]) if seq_row else 1
            probe_id = uuid4()
            conn.execute(
                """
                INSERT INTO probes (
                    id, run_id, sequence, base_snapshot_id, donor_snapshot_id, invoice_id, filename,
                    reason_code, requested_at, outcome, expected_size, expected_sha256, observed_size,
                    observed_sha256, finding
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(probe_id),
                    str(run_id),
                    sequence,
                    base_s,
                    donor_s,
                    str(req.invoice_id),
                    result.filename,
                    req.reason_code,
                    now,
                    result.outcome,
                    result.expected_size,
                    result.expected_sha256,
                    result.observed_size,
                    result.observed_sha256,
                    result.finding,
                ),
            )
            fetched_probe = conn.execute("SELECT * FROM probes WHERE id = %s", (str(probe_id),)).fetchone()
            assert fetched_probe is not None
            probe_row = dict(fetched_probe)
            append_event(
                conn,
                run_id,
                actor,
                "probe_observed",
                f"Probe {sequence}: target base {labels.get(base_s, 'snapshot')} <- donor "
                f"{labels.get(donor_s, 'snapshot')} document {result.filename}: {result.outcome}.",
                self.redactor,
                at=now,
            )
            append_action(
                conn,
                run_id,
                actor,
                "probe",
                {
                    "probe_id": str(probe_id),
                    "sequence": sequence,
                    "base_snapshot_id": base_s,
                    "base_label": labels.get(base_s, "snapshot"),
                    "donor_snapshot_id": donor_s,
                    "donor_label": labels.get(donor_s, "snapshot"),
                    "invoice_id": str(req.invoice_id),
                    "filename": result.filename,
                    "reason_code": req.reason_code,
                    "outcome": result.outcome,
                },
                self.redactor,
                at=now,
            )
            conn.execute(
                """
                UPDATE runs
                SET status = CASE WHEN status = 'queued' THEN 'active' ELSE status END,
                    started_at = coalesce(started_at, %s),
                    heartbeat_at = %s
                WHERE id = %s
                """,
                (now, now, str(run_id)),
            )
            body: JsonDict = {
                "schema_version": API_SCHEMA_VERSION,
                "run_id": str(run_id),
                "probe": probe_public(probe_row, labels),
                "remaining_probes": max(0, MAX_PROBES_PER_RUN - (len(probes) + 1)),
            }
            insert_operation(conn, req.operation_key, "create_probe", request_hash, run_id, 201, body)
            return 201, body, True

    def _challenge_documents_dir(self, run_id: UUID, snap: JsonDict) -> Path:
        try:
            candidate = _within(self.settings.state_dir, str(snap["documents_dir"]))
        except ApiError as exc:
            raise ApiError(
                409, "unsafe_donor_document", "Snapshot documents directory escaped private storage."
            ) from exc
        root = (self.settings.challenges_dir / str(run_id) / "fixtures").resolve()
        if not candidate.is_relative_to(root) or not candidate.is_dir():
            raise ApiError(409, "unsafe_donor_document", "Snapshot documents directory is outside the run copy.")
        return candidate

    def create_reconstruction(
        self, run_id: UUID, req: CreateReconstructionRequest, actor: str = "agent"
    ) -> tuple[int, JsonDict, bool, UUID | None]:
        mapping_sorted = sorted(req.mapping, key=lambda entry: str(entry.invoice_id))
        request_hash = sha256_bytes(
            canonical_json(
                {
                    "kind": "create_reconstruction",
                    "run_id": str(run_id),
                    "base_snapshot_id": str(req.base_snapshot_id),
                    "mapping": [
                        {
                            "invoice_id": str(entry.invoice_id),
                            "donor_snapshot_id": str(entry.donor_snapshot_id),
                        }
                        for entry in mapping_sorted
                    ],
                    "reason_code": req.reason_code,
                }
            )
        )
        with self.database.session() as conn:
            raw = conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (str(run_id),)).fetchone()
            if not raw:
                raise ApiError(404, "run_not_found", "Unknown run ID.")
            run = dict(raw)
            replay = lookup_operation(conn, req.operation_key, "create_reconstruction", request_hash)
            if replay is not None:
                return replay[0], replay[1], False, None
            if str(run.get("mode") or "scenario") != "challenge":
                raise ApiError(
                    409, "not_challenge_run", "Document reconstruction is available only for blind challenge runs."
                )
            if is_terminal(str(run["status"])):
                raise ApiError(409, "run_terminal", "Run is already terminal.")
            state = get_controller_state(conn)
            if bool(state["cleanup_blocked"]):
                raise ApiError(
                    409,
                    "cleanup_blocked",
                    "A previous attempt's cleanup failed; reconcile project-labelled recovery resources first.",
                )
            now = utcnow()
            if (now - run["created_at"]).total_seconds() > self.settings.drill_timeout_seconds:
                raise ApiError(409, "run_not_attemptable", "Drill time limit reached; finish the drill.")
            inventory = inventory_for(conn, run_id)
            attempts = attempts_for(conn, run_id)
            if any(a.get("outcome") is None for a in attempts):
                raise ApiError(
                    409,
                    "attempt_in_progress",
                    "An attempt or reconstruction is already running for this run; wait before requesting another.",
                )
            labels = _labels_by_snapshot(inventory)
            by_id = {str(s["snapshot_id"]): s for s in inventory}
            base_s = str(req.base_snapshot_id)
            if base_s not in by_id:
                raise ApiError(404, "unknown_candidate", "Base snapshot is not in this run's frozen inventory.")
            base_snap = by_id[base_s]
            prior_base = [
                a
                for a in attempts
                if str(a.get("kind", "base")) == "base" and str(a["snapshot_id"]) == base_s
            ]
            if not prior_base:
                raise ApiError(
                    409,
                    "base_not_attempted",
                    "Attempt and observe the selected base snapshot before submitting a reconstruction.",
                )
            latest_base = prior_base[-1]
            if latest_base.get("outcome") == "passed":
                raise ApiError(409, "base_not_failed", "Selected base snapshot already passed every check.")
            if latest_base.get("outcome") == "infra_error":
                raise ApiError(
                    409,
                    "base_infrastructure_error",
                    "Selected base ended in an infrastructure error; retry it or choose another base.",
                )
            if latest_base.get("outcome") != "failed":
                raise ApiError(409, "base_not_eligible", "Selected base is not eligible for reconstruction.")
            if not bool(latest_base.get("database_valid")):
                raise ApiError(
                    409,
                    "base_database_invalid",
                    "Selected base database did not restore cleanly; choose another base instead of substituting a "
                    "different database.",
                )
            existing_recons = reconstructions_for(conn, run_id)
            if len(existing_recons) >= MAX_RECONSTRUCTIONS_PER_RUN:
                raise ApiError(409, "action_limit_reached", "Reconstruction limit reached for this run.")
            invoice_ids = [str(entry.invoice_id) for entry in mapping_sorted]
            if len(set(invoice_ids)) != len(invoice_ids):
                raise ApiError(409, "duplicate_mapping", "Duplicate invoice entries in donor mapping are rejected.")
            _, base_manifest, base_error = load_frozen_manifest(self.settings, base_snap)
            if base_error or base_manifest is None:
                raise ApiError(409, "corrupted_manifest", "Target frozen manifest is missing or corrupted.")
            probe_rows = probes_for(conn, run_id)
            probes_by_key = {
                (
                    str(p["base_snapshot_id"]),
                    str(p["donor_snapshot_id"]),
                    str(p["invoice_id"]),
                ): p
                for p in probe_rows
            }
            validated: list[tuple[MappingEntry, JsonDict, ValidatedRepair]] = []
            for entry in mapping_sorted:
                donor_s = str(entry.donor_snapshot_id)
                if donor_s not in by_id:
                    raise ApiError(404, "unknown_candidate", "Donor snapshot is not in this run's frozen inventory.")
                donor_snap = by_id[donor_s]
                invoice_s = str(entry.invoice_id)
                try:
                    target_doc = target_document_for_invoice(base_manifest, invoice_s)
                except DonorError as exc:
                    raise ApiError(exc.status_code, exc.code, exc.message) from exc
                probe_row = probes_by_key.get((base_s, donor_s, invoice_s))
                if probe_row is None:
                    raise ApiError(
                        409,
                        "probe_required",
                        "Observed donor probe evidence is required before submitting a donor mapping.",
                    )
                if str(probe_row.get("outcome")) != "valid":
                    raise ApiError(
                        409,
                        "probe_invalid",
                        "Observed probe for this donor mapping did not show a valid matching document.",
                    )
                _, donor_manifest, donor_error = load_frozen_manifest(self.settings, donor_snap)
                if donor_error or donor_manifest is None:
                    raise ApiError(409, "corrupted_manifest", "Donor frozen manifest is missing or corrupted.")
                donor_dir = self._challenge_documents_dir(run_id, donor_snap)
                try:
                    repair = validate_repair_at_use(
                        base_snapshot_id=base_s,
                        donor_snapshot_id=donor_s,
                        target_manifest=base_manifest,
                        donor_manifest=donor_manifest,
                        donor_documents_dir=donor_dir,
                        invoice_id=invoice_s,
                        probe_row=probe_row,
                    )
                except DonorError as exc:
                    raise ApiError(exc.status_code, exc.code, exc.message) from exc
                if repair.filename != str(target_doc["filename"]):
                    raise ApiError(409, "wrong_version", "Donor mapping does not match target document identity.")
                validated.append(
                    (
                        entry,
                        {
                            "invoice_id": invoice_s,
                            "filename": repair.filename,
                            "donor_snapshot_id": donor_s,
                            "probe_id": repair.probe_id,
                            "expected_size": repair.expected_size,
                            "expected_sha256": repair.expected_sha256,
                            "observed_sha256": repair.observed_sha256,
                        },
                        repair,
                    )
                )
            seq_row = conn.execute(
                "SELECT coalesce(max(sequence), 0) + 1 AS next_seq FROM attempts WHERE run_id = %s",
                (str(run_id),),
            ).fetchone()
            sequence = int(seq_row["next_seq"]) if seq_row else 1
            attempt_id = uuid4()
            reconstruction_id = uuid4()
            conn.execute(
                """
                INSERT INTO attempts (
                    id, run_id, snapshot_id, sequence, retry, phase, outcome, error_category,
                    reason_code, started_at, cleanup_status, kind, base_attempt_id
                ) VALUES (%s, %s, %s, %s, 0, 'preflight', NULL, NULL, 'operator_request', %s, 'pending',
                          'reconstruction', %s)
                """,
                (
                    str(attempt_id),
                    str(run_id),
                    base_s,
                    sequence,
                    now,
                    str(latest_base["id"]),
                ),
            )
            mapping_json = [item for _, item, _repair in validated]
            conn.execute(
                """
                INSERT INTO reconstructions (
                    id, run_id, attempt_id, base_snapshot_id, base_attempt_id, reason_code, created_at,
                    cleanup_status, mapping
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s)
                """,
                (
                    str(reconstruction_id),
                    str(run_id),
                    str(attempt_id),
                    base_s,
                    str(latest_base["id"]),
                    req.reason_code,
                    now,
                    Jsonb(mapping_json),
                ),
            )
            for _entry, item, repair in validated:
                conn.execute(
                    """
                    INSERT INTO reconstruction_files (
                        reconstruction_id, base_snapshot_id, donor_snapshot_id, invoice_id, filename,
                        expected_size, expected_sha256, observed_sha256, probe_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        str(reconstruction_id),
                        base_s,
                        item["donor_snapshot_id"],
                        item["invoice_id"],
                        item["filename"],
                        repair.expected_size,
                        repair.expected_sha256,
                        repair.observed_sha256,
                        repair.probe_id,
                    ),
                )
            conn.execute(
                """
                UPDATE runs
                SET status = 'active',
                    started_at = coalesce(started_at, %s),
                    heartbeat_at = %s
                WHERE id = %s
                """,
                (now, now, str(run_id)),
            )
            base_label = labels.get(base_s, "snapshot")
            append_event(
                conn,
                run_id,
                actor,
                "reconstruction_requested",
                f"Requested reconstruction attempt {sequence} for base {base_label} with "
                f"{len(mapping_json)} probed donor file(s) (reason {req.reason_code}).",
                self.redactor,
                attempt_id=attempt_id,
                at=now,
            )
            append_action(
                conn,
                run_id,
                actor,
                "submit_mapping",
                {
                    "reconstruction_id": str(reconstruction_id),
                    "attempt_id": str(attempt_id),
                    "sequence": sequence,
                    "base_snapshot_id": base_s,
                    "base_label": base_label,
                    "reason_code": req.reason_code,
                    "mapping": [
                        {
                            "invoice_id": item["invoice_id"],
                            "filename": item["filename"],
                            "donor_snapshot_id": item["donor_snapshot_id"],
                            "donor_label": labels.get(item["donor_snapshot_id"], "snapshot"),
                            "probe_id": item["probe_id"],
                        }
                        for item in mapping_json
                    ],
                },
                self.redactor,
                at=now,
            )
            body: JsonDict = {
                "schema_version": API_SCHEMA_VERSION,
                "reconstruction_id": str(reconstruction_id),
                "attempt_id": str(attempt_id),
                "run_id": str(run_id),
                "sequence": sequence,
                "base_snapshot_id": base_s,
                "status": "accepted",
            }
            insert_operation(conn, req.operation_key, "create_reconstruction", request_hash, run_id, 202, body)
            return 202, body, True, attempt_id

    # ---------------------------------------------------------------- finish
    def _passing_evidence_ok(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run_id: UUID,
        attempt: JsonDict,
        checks: list[JsonDict],
        inventory_by_id: dict[str, JsonDict],
    ) -> bool:
        if attempt.get("outcome") != "passed" or attempt.get("cleanup_status") != "ok":
            return False
        if not checks or any(c.get("outcome") != "pass" for c in checks):
            return False
        snap = inventory_by_id.get(str(attempt["snapshot_id"]))
        if snap is None:
            return False
        _, manifest, error = load_frozen_manifest(self.settings, snap)
        if error or manifest is None:
            return False
        proof = conn.execute("SELECT * FROM proofs WHERE run_id = %s", (str(run_id),)).fetchone()
        if not proof or str(proof["attempt_id"]) != str(attempt["id"]):
            return False
        if proof["expired"]:
            return False
        try:
            proof_path = _within(self.settings.artifacts_dir, str(proof["storage_path"]))
            if not proof_path.is_relative_to((self.settings.artifacts_dir / str(run_id)).resolve()):
                return False
        except ApiError:
            return False
        if not proof_path.is_file():
            return False
        data = proof_path.read_bytes()
        if sha256_bytes(data) != str(proof["sha256"]) or len(data) != int(proof["byte_size"]):
            return False
        known_id = str(manifest.get("known_invoice_id"))
        if str(proof["invoice_id"]) != known_id:
            return False
        docs = manifest.get("documents", [])
        doc = next((d for d in docs if str(d.get("invoice_id")) == known_id), None)
        return not (not doc or sha256_bytes(data) != str(doc.get("sha256")))

    def _build_verdict(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run: JsonDict,
        inventory: list[JsonDict],
        attempts: list[JsonDict],
        outcome: str,
        verified_attempt: JsonDict | None,
        generated_at: datetime,
    ) -> JsonDict:
        inventory_by_id = {str(s["snapshot_id"]): s for s in inventory}
        labels_by_id = {str(s["snapshot_id"]): s["label"] for s in inventory}
        for attempt in attempts:
            attempt["snapshot_label"] = labels_by_id.get(str(attempt["snapshot_id"]))
        findings: list[JsonDict] = []
        for attempt in attempts:
            for check in attempt.get("checks", []):
                if check.get("outcome") == "fail":
                    findings.append(_finding_from_check(attempt, check))
        target_hours = int(run["target_hours"])
        reference_time: datetime = run["reference_time"]
        verified_snapshot: JsonDict | None = None
        verified_capture_time: str | None = None
        age_hours: float | None = None
        target_met: bool | None = None
        beyond_target_hours: float | None = None
        missing_ids: list[str] | None = None
        missing_count: int | None = None
        invoices_in_reference: int | None = None
        invoices_in_recovered: int | None = None
        summary: str
        answer: str
        if outcome == "verified" and verified_attempt is not None:
            answer = "yes"
            snap = inventory_by_id[str(verified_attempt["snapshot_id"])]
            verified_snapshot = {
                "snapshot_id": str(snap["snapshot_id"]),
                "label": snap["label"],
                "day_index": int(snap["day_index"]),
                "capture_time": to_iso(snap["capture_time"]),
                "attempt_id": str(verified_attempt["id"]),
                "proof_attempted": True,
            }
            verified_capture_time = to_iso(snap["capture_time"])
            age_delta: timedelta = reference_time - snap["capture_time"]
            age_hours = round(age_delta.total_seconds() / 3600.0, 2)
            target_met = age_hours <= target_hours
            beyond_target_hours = round(max(0.0, age_hours - target_hours), 2)
            _, verified_manifest, _ = load_frozen_manifest(self.settings, snap)
            newest = inventory[0] if inventory else None
            _, reference_manifest, _ = (
                load_frozen_manifest(self.settings, newest) if newest is not None else (None, None, None)
            )
            if verified_manifest is not None and reference_manifest is not None:
                ref_ids = [str(i["invoice_id"]) for i in reference_manifest.get("invoices", [])]
                rec_ids = {str(i["invoice_id"]) for i in verified_manifest.get("invoices", [])}
                missing_ids = [i for i in ref_ids if i not in rec_ids]
                missing_count = len(missing_ids)
                invoices_in_reference = len(ref_ids)
                invoices_in_recovered = len(rec_ids)
            if target_met:
                summary = (
                    f"Yes. Verified snapshot {snap['label']} (captured {to_iso(snap['capture_time'])}) restored the "
                    f"database and invoice files, listed invoices, and served the known invoice PDF. Recovery point "
                    f"gap is {age_hours}h against a {target_hours}h target"
                    + (
                        f"; {missing_count} reference invoice(s) are absent from the recovered snapshot."
                        if missing_count
                        else "; no reference invoices are absent."
                    )
                )
            else:
                gap_text = (
                    f"{missing_count} reference invoice(s) are absent from the recovered snapshot."
                    if missing_count is not None
                    else "Missing invoice count is unknown."
                )
                summary = (
                    f"Yes, with a recovery point gap. Snapshot {snap['label']} can restore the database and invoice "
                    f"downloads, but its verified capture is {age_hours}h old: {beyond_target_hours}h beyond the "
                    f"{target_hours}h target. {gap_text} This is a gap, not confirmed data loss."
                )
                findings.append(
                    {
                        "snapshot_id": str(snap["snapshot_id"]),
                        "snapshot_label": snap["label"],
                        "attempt_id": str(verified_attempt["id"]),
                        "attempt_sequence": int(verified_attempt["sequence"]),
                        "phase": "verdict",
                        "check": "recovery_point_target",
                        "expected": f"capture age <= {target_hours}h",
                        "observed": f"capture age {age_hours}h ({beyond_target_hours}h beyond target)",
                        "outcome": "fail",
                        "error_category": "recovery_point_target",
                        "finding": (
                            f"Newest verified snapshot is {age_hours}h old, {beyond_target_hours}h beyond the "
                            f"{target_hours}h recovery point target."
                        ),
                        "recommended_action": recommended_action("recovery_point_target"),
                    }
                )
        elif outcome == "exhausted":
            answer = "no"
            summary = (
                "No. Every tested snapshot failed deterministic verification checks, so no snapshot restored both the "
                "database and invoice documents. This is not confirmed data loss: invoices may still be recoverable "
                "from source systems or older backups. Recovery point age and missing invoice count are unknown."
            )
        elif outcome == "interrupted":
            answer = "unknown"
            summary = (
                "Unknown. The drill was interrupted before a verdict. No backup was judged broken; reconcile and "
                "start a new drill."
            )
        else:
            outcome = "inconclusive"
            answer = "unknown"
            summary = (
                "Unknown. The drill could not verify or rule out recovery because of infrastructure failures. An "
                "unreachable Docker daemon or failed probe is not evidence that a backup is broken. Recovery point "
                "age and missing invoice count are unknown."
            )

        actions: list[str] = []
        for finding in findings:
            action = finding.get("recommended_action") or recommended_action(finding.get("error_category"))
            finding["recommended_action"] = action
            if action not in actions:
                actions.append(action)
        if not actions:
            actions.append("No remediation required for this drill. Keep backing up and verifying new snapshots.")

        limitations = list(LIMITATIONS)
        if outcome == "exhausted":
            limitations.append(
                "All tested snapshots failed; invoices may still exist in source systems or other backups."
            )
        if outcome == "inconclusive":
            limitations.append("Infrastructure failures do not show that any backup is broken.")
        if outcome == "verified" and target_met is False:
            limitations.append("The verified snapshot is older than the recovery point target.")

        measured = _measured(run, attempts)
        verdict: JsonDict = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "outcome": outcome,
            "run_status": outcome,
            "question": "Can customers download their invoices?",
            "answer": answer,
            "summary": summary,
            "synthetic": True,
            "fixture_clock": to_iso(reference_time),
            "target_hours": target_hours,
            "verified_snapshot": verified_snapshot,
            "verified_capture_time": verified_capture_time,
            "recovery_point_age_hours": age_hours,
            "recovery_point_gap_hours": age_hours,
            "target_met": target_met,
            "beyond_target_hours": beyond_target_hours,
            "invoices_in_reference": invoices_in_reference,
            "invoices_in_recovered": invoices_in_recovered,
            "missing_invoice_count": missing_count,
            "missing_invoice_ids": missing_ids,
            "missing_invoices_note": (
                "Invoices in the reference snapshot absent from the recovered snapshot; a gap, not confirmed data loss."
            ),
            "findings": findings,
            "actions": actions,
            "measured": measured,
            "limitations": limitations,
            "generated_at": to_iso(generated_at),
        }
        redacted = self.redactor.obj(verdict)
        assert isinstance(redacted, dict)
        return redacted

    # ---------------------------------------------------------------- challenge finish helpers
    def _reconstruction_evidence_ok(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run_id: UUID,
        attempt: JsonDict,
        checks: list[JsonDict],
        inventory_by_id: dict[str, JsonDict],
    ) -> bool:
        if (
            str(attempt.get("kind", "base")) != "reconstruction"
            or attempt.get("outcome") != "passed"
            or attempt.get("cleanup_status") != "ok"
        ):
            return False
        if not checks or any(c.get("outcome") != "pass" for c in checks):
            return False
        snap = inventory_by_id.get(str(attempt["snapshot_id"]))
        if snap is None:
            return False
        _, manifest, error = load_frozen_manifest(self.settings, snap)
        if error or manifest is None:
            return False
        recon_raw = conn.execute(
            "SELECT * FROM reconstructions WHERE attempt_id = %s AND run_id = %s",
            (str(attempt["id"]), str(run_id)),
        ).fetchone()
        if not recon_raw:
            return False
        recon = dict(recon_raw)
        if recon.get("outcome") != "passed" or recon.get("cleanup_status") != "ok":
            return False
        mapping_raw = recon.get("mapping")
        files = reconstruction_files_for(conn, str(recon["id"]))
        if not isinstance(mapping_raw, list) or not mapping_raw or len(mapping_raw) != len(files):
            return False
        files_by_invoice = {str(f["invoice_id"]): f for f in files}
        check_names = {str(c.get("name")): c for c in checks}
        mapped_ids: set[str] = set()
        for item in mapping_raw:
            if not isinstance(item, dict):
                return False
            invoice_id = str(item.get("invoice_id"))
            file_row = files_by_invoice.get(invoice_id)
            if file_row is None:
                return False
            try:
                doc = target_document_for_invoice(manifest, invoice_id)
            except DonorError:
                return False
            if (
                str(file_row.get("filename")) != str(doc["filename"])
                or int(file_row.get("expected_size", -1)) != int(doc["size"])
                or str(file_row.get("expected_sha256")) != str(doc["sha256"])
                or str(file_row.get("observed_sha256")) != str(doc["sha256"])
                or int(file_row.get("downloaded_size") or -1) != int(doc["size"])
                or str(file_row.get("downloaded_sha256")) != str(doc["sha256"])
                or not bool(file_row.get("verified"))
                or not bool(file_row.get("downloaded"))
                or int(file_row.get("download_status") or 0) != 200
            ):
                return False
            status_check = check_names.get(f"repaired_download_status:{doc['filename']}")
            integrity_check = check_names.get(f"repaired_download_integrity:{doc['filename']}")
            if (
                status_check is None
                or status_check.get("outcome") != "pass"
                or integrity_check is None
                or integrity_check.get("outcome") != "pass"
            ):
                return False
            mapped_ids.add(invoice_id)
        proof = conn.execute("SELECT * FROM proofs WHERE run_id = %s", (str(run_id),)).fetchone()
        if not proof or str(proof["attempt_id"]) != str(attempt["id"]):
            return False
        proof_dict = dict(proof)
        if proof_dict.get("expired"):
            return False
        try:
            proof_path = _within(self.settings.artifacts_dir, str(proof_dict["storage_path"]))
            if not proof_path.is_relative_to((self.settings.artifacts_dir / str(run_id)).resolve()):
                return False
        except ApiError:
            return False
        if not proof_path.is_file():
            return False
        data = proof_path.read_bytes()
        if sha256_bytes(data) != str(proof_dict["sha256"]) or len(data) != int(proof_dict["byte_size"]):
            return False
        proof_invoice = str(proof_dict["invoice_id"])
        if proof_invoice not in mapped_ids:
            return False
        try:
            doc = target_document_for_invoice(manifest, proof_invoice)
        except DonorError:
            return False
        return (
            str(proof_dict["filename"]) == str(doc["filename"])
            and sha256_bytes(data) == str(doc["sha256"])
            and len(data) == int(doc["size"])
        )

    def _base_attempts_by_id(self, attempts: list[JsonDict]) -> list[JsonDict]:
        return [a for a in attempts if str(a.get("kind", "base")) == "base"]

    def _build_challenge_success_verdict(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run: JsonDict,
        inventory: list[JsonDict],
        attempts: list[JsonDict],
        basis: str,
        verified_attempt: JsonDict,
        recon_row: JsonDict | None,
        generated_at: datetime,
    ) -> JsonDict:
        inventory_by_id = {str(s["snapshot_id"]): s for s in inventory}
        labels_by_id = {str(s["snapshot_id"]): s["label"] for s in inventory}
        attempts_for_verdict = [dict(a) for a in attempts]
        for attempt in attempts_for_verdict:
            attempt["snapshot_label"] = labels_by_id.get(str(attempt["snapshot_id"]))
        findings: list[JsonDict] = []
        for attempt in attempts_for_verdict:
            for check in attempt.get("checks", []):
                if check.get("outcome") == "fail":
                    findings.append(_finding_from_check(attempt, check))
        target_hours = int(run["target_hours"])
        reference_time: datetime = run["reference_time"]
        snap = inventory_by_id[str(verified_attempt["snapshot_id"])]
        _, verified_manifest, _ = load_frozen_manifest(self.settings, snap)
        newest = inventory[0] if inventory else None
        _, reference_manifest, _ = (
            load_frozen_manifest(self.settings, newest) if newest is not None else (None, None, None)
        )
        verified_capture_time = to_iso(snap["capture_time"])
        age_delta: timedelta = reference_time - snap["capture_time"]
        age_hours = round(age_delta.total_seconds() / 3600.0, 2)
        target_met = age_hours <= target_hours
        beyond_target_hours = round(max(0.0, age_hours - target_hours), 2)
        missing_ids: list[str] = []
        invoices_in_reference: int | None = None
        invoices_in_recovered: int | None = None
        if verified_manifest is not None and reference_manifest is not None:
            ref_ids = [str(i["invoice_id"]) for i in reference_manifest.get("invoices", [])]
            rec_ids = {str(i["invoice_id"]) for i in verified_manifest.get("invoices", [])}
            missing_ids = [i for i in ref_ids if i not in rec_ids]
            invoices_in_reference = len(ref_ids)
            invoices_in_recovered = len(rec_ids)
        missing_count = len(missing_ids) if invoices_in_reference is not None else None
        recovery: JsonDict = {
            "basis": basis,
            "original_backup_verified": basis == "original",
            "reconstructed_backup_verified": basis == "reconstructed",
            "base_snapshot_id": str(snap["snapshot_id"]),
            "base_label": str(snap["label"]),
            "base_attempt_id": str(recon_row["base_attempt_id"])
            if basis == "reconstructed" and recon_row is not None
            else str(verified_attempt["id"]),
            "reconstruction_id": str(recon_row["id"]) if recon_row is not None else None,
            "reconstruction_attempt_id": str(verified_attempt["id"]) if basis == "reconstructed" else None,
            "repaired_invoice_ids": [],
            "donors": [],
            "before_counts": None,
            "after_counts": None,
        }
        if basis == "reconstructed" and recon_row is not None and verified_manifest is not None:
            files = reconstruction_files_for(conn, str(recon_row["id"]))
            donors: list[JsonDict] = []
            repaired_ids: list[str] = []
            for file_row in files:
                invoice_id = str(file_row["invoice_id"])
                repaired_ids.append(invoice_id)
                donors.append(
                    {
                        "invoice_id": invoice_id,
                        "filename": file_row["filename"],
                        "donor_snapshot_id": str(file_row["donor_snapshot_id"]),
                        "donor_label": labels_by_id.get(str(file_row["donor_snapshot_id"]), "snapshot"),
                        "probe_id": str(file_row["probe_id"]),
                        "expected_size": int(file_row["expected_size"]),
                        "expected_sha256": file_row["expected_sha256"],
                        "observed_sha256": file_row["observed_sha256"],
                        "downloaded": bool(file_row["downloaded"]),
                        "download_status": file_row.get("download_status"),
                        "downloaded_size": file_row.get("downloaded_size"),
                        "downloaded_sha256": file_row.get("downloaded_sha256"),
                    }
                )
            recovery["repaired_invoice_ids"] = repaired_ids
            recovery["donors"] = donors
            base_attempt = next(
                (a for a in attempts_for_verdict if str(a["id"]) == str(recon_row["base_attempt_id"])), None
            )
            if base_attempt is not None:
                recovery["before_counts"] = document_check_counts(
                    verified_manifest, list(base_attempt.get("checks", []))
                )
            recovery["after_counts"] = document_check_counts(
                verified_manifest, list(verified_attempt.get("checks", []))
            )
        verified_snapshot: JsonDict = {
            "snapshot_id": str(snap["snapshot_id"]),
            "label": snap["label"],
            "day_index": int(snap["day_index"]),
            "capture_time": to_iso(snap["capture_time"]),
            "attempt_id": str(verified_attempt["id"]),
            "proof_attempted": True,
            "recovery_basis": basis,
            "source": "original" if basis == "original" else "reconstructed_composite",
        }
        if basis == "reconstructed" and recon_row is not None:
            verified_snapshot["base_attempt_id"] = str(recon_row["base_attempt_id"])
            verified_snapshot["reconstruction_id"] = str(recon_row["id"])
            verified_snapshot["original_base_outcome"] = "failed"
        if not target_met:
            findings.append(
                {
                    "snapshot_id": str(snap["snapshot_id"]),
                    "snapshot_label": snap["label"],
                    "attempt_id": str(verified_attempt["id"]),
                    "attempt_sequence": int(verified_attempt["sequence"]),
                    "phase": "verdict",
                    "check": "recovery_point_target",
                    "expected": f"capture age <= {target_hours}h",
                    "observed": f"capture age {age_hours}h ({beyond_target_hours}h beyond target)",
                    "outcome": "fail",
                    "error_category": "recovery_point_target",
                    "finding": (
                        f"Recovered capture is {age_hours}h old, {beyond_target_hours}h beyond the "
                        f"{target_hours}h recovery point target."
                    ),
                    "recommended_action": recommended_action("recovery_point_target"),
                }
            )
        gap_text = (
            f"{missing_count} reference invoice(s) are absent from the recovered snapshot."
            if missing_count is not None
            else "Missing invoice count is unknown."
        )
        if basis == "original":
            if target_met:
                summary = (
                    f"Yes. Blind challenge original snapshot {snap['label']} (captured {to_iso(snap['capture_time'])}) "
                    f"restored the database and invoice files, listed invoices, and served the verified invoice PDF. "
                    f"Recovery point gap is {age_hours}h against a {target_hours}h target"
                    + (
                        f"; {missing_count} reference invoice(s) are absent from the recovered snapshot."
                        if missing_count
                        else "; no reference invoices are absent."
                    )
                )
            else:
                summary = (
                    f"Yes, with a recovery point gap. Blind challenge original snapshot {snap['label']} can restore "
                    f"the database and invoice downloads, but its verified capture is {age_hours}h old: "
                    f"{beyond_target_hours}h beyond the {target_hours}h target. {gap_text} This is a gap, not "
                    "confirmed data loss."
                )
        else:
            donor_text = ", ".join(
                sorted({f"{d['donor_label']} ({d['filename']})" for d in recovery["donors"]})
            )
            before = recovery.get("before_counts") or {}
            after = recovery.get("after_counts") or {}
            summary = (
                f"Yes, as a composite reconstruction. Blind challenge base snapshot {snap['label']} failed its "
                "original document checks and is NOT marked as an originally verified backup; its database was "
                f"restored again in fresh isolation with {len(recovery['repaired_invoice_ids'])} repaired file(s) from "
                f"donor day(s) {donor_text or 'unknown'}. Every target PDF and actual application download for each "
                "repaired invoice was verified. Document counts: "
                f"{before.get('verified_documents', '?')} of {before.get('total_documents', '?')} before -> "
                f"{after.get('verified_documents', '?')} of {after.get('total_documents', '?')} after. Recovery point "
                f"age is {age_hours}h against a {target_hours}h target"
                + (
                    f", {beyond_target_hours}h beyond target"
                    if not target_met
                    else ", within target"
                )
                + f". {gap_text} This is a documented reference gap, not confirmed data loss."
            )
        actions: list[str] = []
        for finding in findings:
            action = finding.get("recommended_action") or recommended_action(finding.get("error_category"))
            finding["recommended_action"] = action
            if action not in actions:
                actions.append(action)
        if not actions:
            actions.append("No remediation required for this drill. Keep backing up and verifying new snapshots.")
        limitations = list(LIMITATIONS)
        if basis == "reconstructed":
            limitations.append(
                "Reconstructed success is a composite of one base snapshot database plus donor document files; "
                "the original base snapshot remains failed and is not marked green."
            )
            limitations.append(
                "Blind challenge faults are synthetic injected inputs, distinct from observed restore results."
            )
        if not target_met:
            limitations.append("The recovered capture is older than the recovery point target.")
        measured = _measured(run, attempts_for_verdict)
        basis_block: JsonDict = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "outcome": "verified",
            "run_status": "verified",
            "question": "Can customers download their invoices?",
            "answer": "yes",
            "summary": summary,
            "synthetic": True,
            "fixture_clock": to_iso(reference_time),
            "target_hours": target_hours,
            "verified_snapshot": verified_snapshot,
            "verified_capture_time": verified_capture_time,
            "recovery_point_age_hours": age_hours,
            "recovery_point_gap_hours": age_hours,
            "target_met": target_met,
            "beyond_target_hours": beyond_target_hours,
            "invoices_in_reference": invoices_in_reference,
            "invoices_in_recovered": invoices_in_recovered,
            "missing_invoice_count": missing_count,
            "missing_invoice_ids": missing_ids if invoices_in_reference is not None else None,
            "unresolved_invoice_ids": [],
            "unresolved_documents": [],
            "missing_invoices_note": (
                "Invoices in the reference snapshot absent from the recovered snapshot; a gap, not confirmed data loss."
            ),
            "findings": findings,
            "actions": actions,
            "measured": measured,
            "limitations": limitations,
            "generated_at": to_iso(generated_at),
            "mode": "challenge",
            "challenge_id": str(run.get("challenge_id")) if run.get("challenge_id") else None,
            "original_backup_verified": basis == "original",
            "reconstructed_backup_verified": basis == "reconstructed",
            "recovery_basis": basis,
            "recovery": recovery,
        }
        redacted = self.redactor.obj(basis_block)
        assert isinstance(redacted, dict)
        return redacted

    def _build_challenge_terminal_verdict(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run: JsonDict,
        inventory: list[JsonDict],
        attempts: list[JsonDict],
        outcome: str,
        generated_at: datetime,
    ) -> JsonDict:
        inventory_by_id = {str(s["snapshot_id"]): s for s in inventory}
        labels_by_id = {str(s["snapshot_id"]): s["label"] for s in inventory}
        attempts_for_verdict = [dict(a) for a in attempts]
        for attempt in attempts_for_verdict:
            attempt["snapshot_label"] = labels_by_id.get(str(attempt["snapshot_id"]))
        findings: list[JsonDict] = []
        for attempt in attempts_for_verdict:
            for check in attempt.get("checks", []):
                if check.get("outcome") == "fail":
                    findings.append(_finding_from_check(attempt, check))
        unresolved: list[JsonDict] = []
        unresolved_ids: set[str] = set()
        if outcome == "incomplete":
            latest_base = _base_attempts_latest(attempts_for_verdict)
            for snap in inventory:
                sid = str(snap["snapshot_id"])
                base_attempt = latest_base.get(sid)
                if (
                    not base_attempt
                    or base_attempt.get("outcome") != "failed"
                    or not bool(base_attempt.get("database_valid"))
                ):
                    continue
                snap_row = inventory_by_id[sid]
                _, manifest, _ = load_frozen_manifest(self.settings, snap_row)
                docs_by_name: dict[str, str] = {}
                if manifest is not None:
                    for doc in manifest.get("documents", []):
                        if isinstance(doc, dict):
                            docs_by_name[str(doc.get("filename"))] = str(doc.get("invoice_id"))
                for check in base_attempt.get("checks", []):
                    name = str(check.get("name", ""))
                    if check.get("outcome") != "fail":
                        continue
                    if not (
                        name.startswith("document_presence:")
                        or name.startswith("document_size:")
                        or name.startswith("document_digest:")
                    ):
                        continue
                    filename = name.split(":", 1)[1] if ":" in name else ""
                    invoice_id = docs_by_name.get(filename)
                    if invoice_id:
                        unresolved_ids.add(invoice_id)
                    unresolved.append(
                        {
                            "base_snapshot_id": sid,
                            "base_label": str(snap["label"]),
                            "invoice_id": invoice_id,
                            "filename": filename,
                            "check": name,
                            "error_category": check.get("error_category"),
                            "expected": check.get("expected"),
                            "observed": check.get("observed"),
                            "finding": check.get("finding"),
                            "recommended_action": check.get("recommended_action")
                            or recommended_action(check.get("error_category")),
                        }
                    )
        actions: list[str] = []
        for finding in findings:
            action = finding.get("recommended_action") or recommended_action(finding.get("error_category"))
            finding["recommended_action"] = action
            if action not in actions:
                actions.append(action)
        for item in unresolved:
            action = str(item.get("recommended_action") or "")
            if action and action not in actions:
                actions.append(action)
        if not actions:
            actions.append("Review the missing evidence and operator actions before another drill.")
        target_hours = int(run["target_hours"])
        reference_time: datetime = run["reference_time"]
        summary: str
        answer: str
        if outcome == "incomplete":
            answer = "no"
            detail_parts = [
                f"{item['base_label']} {item['filename'] or 'document'} ({item['error_category'] or 'unresolved'})"
                for item in unresolved[:12]
            ]
            detail_text = "; ".join(detail_parts) if detail_parts else "specific document evidence remains unresolved"
            summary = (
                "No, not all invoices could be verified for download. This is an honest INCOMPLETE verdict, not a "
                "claim that every candidate is exhausted or that data is permanently lost. Unresolved evidence: "
                f"{detail_text}. A donor mapping was not accepted or did not complete every required download."
            )
        elif outcome == "exhausted":
            answer = "no"
            summary = (
                "No. Every frozen blind challenge snapshot was attempted and failed deterministic checks before a "
                "valid database and complete document set could be recovered. Recovery point age and missing invoice "
                "count are unknown; this is not confirmed data loss."
            )
        elif outcome == "interrupted":
            answer = "unknown"
            summary = (
                "Unknown. The blind challenge drill was interrupted before a terminal evidence-based recovery verdict. "
                "No backup was judged broken; reconcile cleanup and start a new drill."
            )
        else:
            outcome = "inconclusive"
            answer = "unknown"
            summary = (
                "Unknown. Infrastructure failures prevented a complete blind challenge verdict. An unreachable Docker "
                "daemon, timeout or failed probe is not evidence that a backup or donor document is broken. Recovery "
                "point age and missing invoice count are unknown."
            )
        limitations = list(LIMITATIONS)
        limitations.append(
            "Blind challenge faults are synthetic injected inputs, distinct from observed restore results."
        )
        if outcome == "incomplete":
            limitations.append(
                "Incomplete means specific evidence remains unrepaired; it does not assert that all candidates are "
                "exhausted or that data is permanently lost."
            )
        if outcome == "exhausted":
            limitations.append(
                "All tested snapshots failed; invoices may still exist in source systems or other backups."
            )
        if outcome == "inconclusive":
            limitations.append("Infrastructure failures do not show that any backup or donor is broken.")
        measured = _measured(run, attempts_for_verdict)
        verdict: JsonDict = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "outcome": outcome,
            "run_status": outcome,
            "question": "Can customers download their invoices?",
            "answer": answer,
            "summary": summary,
            "synthetic": True,
            "fixture_clock": to_iso(reference_time),
            "target_hours": target_hours,
            "verified_snapshot": None,
            "verified_capture_time": None,
            "recovery_point_age_hours": None,
            "recovery_point_gap_hours": None,
            "target_met": None,
            "beyond_target_hours": None,
            "invoices_in_reference": None,
            "invoices_in_recovered": None,
            "missing_invoice_count": None,
            "missing_invoice_ids": None,
            "unresolved_invoice_ids": sorted(unresolved_ids) if outcome == "incomplete" else None,
            "unresolved_documents": unresolved if outcome == "incomplete" else [],
            "missing_invoices_note": (
                "No recovered snapshot was verified; recovery age and missing reference invoice count are unknown."
            ),
            "findings": findings,
            "actions": actions,
            "measured": measured,
            "limitations": limitations,
            "generated_at": to_iso(generated_at),
            "mode": "challenge",
            "challenge_id": str(run.get("challenge_id")) if run.get("challenge_id") else None,
            "original_backup_verified": False,
            "reconstructed_backup_verified": False,
            "recovery_basis": None,
            "recovery": {
                "basis": None,
                "original_backup_verified": False,
                "reconstructed_backup_verified": False,
                "base_snapshot_id": None,
                "base_label": None,
                "base_attempt_id": None,
                "reconstruction_id": None,
                "reconstruction_attempt_id": None,
                "repaired_invoice_ids": [],
                "donors": [],
                "before_counts": None,
                "after_counts": None,
            },
        }
        redacted = self.redactor.obj(verdict)
        assert isinstance(redacted, dict)
        return redacted

    def _resolve_challenge_outcome(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run: JsonDict,
        inventory: list[JsonDict],
        attempts: list[JsonDict],
        recon_rows: list[JsonDict],
        now: datetime,
    ) -> tuple[str | None, str | None, JsonDict | None, JsonDict | None, bool, str | None]:
        run_id = UUID(str(run["id"]))
        inventory_by_id = {str(s["snapshot_id"]): s for s in inventory}
        base_attempts = [a for a in attempts if str(a.get("kind", "base")) == "base"]
        attempts_by_id = {str(a["id"]): a for a in attempts}
        verified_original: JsonDict | None = None
        invalid_pass = False
        for attempt in base_attempts:
            if attempt.get("outcome") != "passed":
                continue
            checks = list(attempt.get("checks", []))
            if verified_original is None and self._passing_evidence_ok(
                conn, run_id, attempt, checks, inventory_by_id
            ):
                verified_original = attempt
            elif verified_original is not None:
                if not self._passing_evidence_ok(conn, run_id, attempt, checks, inventory_by_id):
                    invalid_pass = True
            else:
                invalid_pass = True
        if verified_original is not None:
            return "verified", "original", verified_original, None, invalid_pass, None
        verified_recon_attempt: JsonDict | None = None
        verified_recon_row: JsonDict | None = None
        for recon in recon_rows:
            recon_attempt = attempts_by_id.get(str(recon["attempt_id"]))
            if recon_attempt is None or recon_attempt.get("outcome") != "passed":
                continue
            checks = list(recon_attempt.get("checks", []))
            if self._reconstruction_evidence_ok(conn, run_id, recon_attempt, checks, inventory_by_id):
                verified_recon_attempt = recon_attempt
                verified_recon_row = recon
            else:
                invalid_pass = True
        if verified_recon_attempt is not None:
            return "verified", "reconstructed", verified_recon_attempt, verified_recon_row, invalid_pass, None
        if invalid_pass:
            return None, None, None, None, True, "unsupported_success_claim"
        latest_base = _base_attempts_latest(attempts)
        pending_retry = any(
            a.get("outcome") == "infra_error" and int(a.get("retry", 0)) == 0 for a in latest_base.values()
        )
        failed_valid = [
            a
            for a in latest_base.values()
            if a.get("outcome") == "failed" and bool(a.get("database_valid"))
        ]
        all_base_failed = bool(inventory) and all(
            str(s["snapshot_id"]) in latest_base
            and latest_base[str(s["snapshot_id"])].get("outcome") == "failed"
            for s in inventory
        )
        deadline_exceeded = (now - run["created_at"]).total_seconds() > self.settings.drill_timeout_seconds
        reconstruction_infra = any(
            a.get("outcome") == "infra_error"
            for a in attempts
            if str(a.get("kind", "base")) == "reconstruction"
        )
        if reconstruction_infra:
            return "inconclusive", None, None, None, False, None
        if failed_valid:
            return "incomplete", None, None, None, False, None
        if all_base_failed:
            return "exhausted", None, None, None, False, None
        infra_terminal = any(
            a.get("outcome") == "infra_error" and int(a.get("retry", 0)) >= 1 for a in base_attempts
        )
        if pending_retry and not deadline_exceeded:
            return None, None, None, None, False, "pending_infra_retry"
        if infra_terminal or deadline_exceeded:
            return "inconclusive", None, None, None, False, None
        return None, None, None, None, False, "incomplete_evidence"

    def finish_run(self, run_id: UUID, req: FinishRunRequest, actor: str = "agent") -> tuple[int, JsonDict]:
        request_hash = sha256_bytes(
            canonical_json({"kind": "finish_run", "run_id": str(run_id), "claimed_status": req.claimed_status})
        )
        cleanup_copy_id: UUID | None = None
        result_body: JsonDict | None = None
        with self.database.session() as conn:
            raw = conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (str(run_id),)).fetchone()
            if not raw:
                raise ApiError(404, "run_not_found", "Unknown run ID.")
            run = dict(raw)
            replay = lookup_operation(conn, req.operation_key, "finish_run", request_hash)
            if replay is not None:
                return replay[0], replay[1]
            if is_terminal(str(run["status"])):
                verdict = jsonable(run["verdict"])
                body = {
                    "schema_version": API_SCHEMA_VERSION,
                    "run_id": str(run_id),
                    "status": run["status"],
                    "verdict": verdict,
                }
                if str(run.get("mode") or "scenario") == "challenge":
                    ch_raw = conn.execute(
                        "SELECT * FROM challenges WHERE id = %s", (str(run.get("challenge_id")),)
                    ).fetchone()
                    if ch_raw:
                        ch_row = dict(ch_raw)
                        ch_public = public_challenge(ch_row, run_id=str(run_id))
                        reveal = _reveal_for_run(
                            conn, ch_row, run_id, inventory_for(conn, run_id), attempts_for(conn, run_id)
                        )
                        if reveal is not None:
                            ch_public["reveal"] = reveal
                        body["challenge"] = ch_public
                return 200, body
            now = utcnow()
            state = get_controller_state(conn)
            if bool(state["cleanup_blocked"]):
                raise ApiError(
                    409,
                    "cleanup_blocked",
                    "Cleanup is blocked by leftover recovery resources; reconcile before finishing.",
                )
            inventory = inventory_for(conn, run_id)
            attempts = attempts_for(conn, run_id)
            mode = str(run.get("mode") or "scenario")
            if mode == "challenge":
                challenge_raw = conn.execute(
                    "SELECT * FROM challenges WHERE id = %s FOR UPDATE", (str(run.get("challenge_id")),)
                ).fetchone()
                if not challenge_raw:
                    raise ApiError(409, "challenge_invalid", "Run is missing its sealed challenge record.")
                challenge_row = dict(challenge_raw)
                recon_rows = reconstructions_for(conn, run_id)
                computed, basis, verified_attempt, recon_row, invalid_pass, reason_code = (
                    self._resolve_challenge_outcome(conn, run, inventory, attempts, recon_rows, now)
                )
                if computed is None:
                    if invalid_pass or reason_code == "unsupported_success_claim":
                        code = "unsupported_success_claim"
                        message = "A passing attempt lacks complete verifiable evidence; success cannot be confirmed."
                    elif reason_code == "pending_infra_retry":
                        code = "incomplete_evidence"
                        message = (
                            "An infrastructure failure may still be retried once in a fresh environment; retry "
                            "before finishing or wait for the drill deadline."
                        )
                    elif req.claimed_status is not None:
                        code = "unsupported_claim"
                        message = "Claimed status is not supported by the persisted evidence."
                    else:
                        code = "incomplete_evidence"
                        message = (
                            "Blind challenge evidence is incomplete; attempt a base snapshot, retry infrastructure "
                            "failures, or submit a probed reconstruction before finishing."
                        )
                    raise ApiError(409, code, message)
                if req.claimed_status is not None and req.claimed_status not in CLAIMED_STATUSES:
                    raise ApiError(422, "invalid_claim", "Unknown claimed status.")
                if req.claimed_status is not None and req.claimed_status != computed:
                    raise ApiError(
                        409,
                        "unsupported_claim",
                        f"Claimed status '{req.claimed_status}' is not supported; server-side evidence gives "
                        f"'{computed}'.",
                    )
                finished = now
                run_for_verdict = dict(run)
                run_for_verdict["finished_at"] = finished
                if computed == "verified" and verified_attempt is not None:
                    verdict = self._build_challenge_success_verdict(
                        conn,
                        run_for_verdict,
                        inventory,
                        attempts,
                        basis or "original",
                        verified_attempt,
                        recon_row,
                        now,
                    )
                else:
                    verdict = self._build_challenge_terminal_verdict(
                        conn, run_for_verdict, inventory, attempts, computed, now
                    )
                conn.execute(
                    "UPDATE runs SET status = %s, finished_at = %s, heartbeat_at = %s, verdict = %s WHERE id = %s",
                    (computed, finished, finished, Jsonb(verdict), str(run_id)),
                )
                conn.execute(
                    "UPDATE challenges SET revealed_at = coalesce(revealed_at, %s) WHERE id = %s",
                    (finished, str(challenge_row["id"])),
                )
                append_event(
                    conn,
                    run_id,
                    "controller",
                    "run_finished",
                    f"Blind challenge finished with verdict '{computed}' computed from persisted evidence; "
                    "sealed faults revealed.",
                    self.redactor,
                    at=finished,
                )
                challenge_row["revealed_at"] = challenge_row.get("revealed_at") or finished
                challenge_public = public_challenge(challenge_row, run_id=str(run_id))
                reveal = _reveal_for_run(conn, challenge_row, run_id, inventory, attempts)
                if reveal is not None:
                    challenge_public["reveal"] = reveal
                body = {
                    "schema_version": API_SCHEMA_VERSION,
                    "run_id": str(run_id),
                    "status": computed,
                    "verdict": verdict,
                    "challenge": challenge_public,
                }
                insert_operation(conn, req.operation_key, "finish_run", request_hash, run_id, 200, body)
                cleanup_copy_id = run_id
                result_body = body
            else:
                inventory_by_id = {str(s["snapshot_id"]): s for s in inventory}
                latest_by_snapshot: dict[str, JsonDict] = {}
                for attempt in attempts:
                    latest_by_snapshot[str(attempt["snapshot_id"])] = attempt
                passed_attempts = [a for a in attempts if a.get("outcome") == "passed"]
                verified_attempt = None
                invalid_pass = False
                for attempt in passed_attempts:
                    checks = list(attempt.get("checks", []))
                    if self._passing_evidence_ok(conn, run_id, attempt, checks, inventory_by_id):
                        verified_attempt = attempt
                    else:
                        invalid_pass = True
                last = attempts[-1] if attempts else None
                computed = None
                if verified_attempt is not None:
                    computed = "verified"
                elif invalid_pass:
                    computed = None
                elif last is not None and last.get("outcome") == "infra_error" and int(last.get("retry", 0)) >= 1:
                    computed = "inconclusive"
                elif inventory and all(
                    str(s["snapshot_id"]) in latest_by_snapshot
                    and latest_by_snapshot[str(s["snapshot_id"])].get("outcome") == "failed"
                    for s in inventory
                ):
                    computed = "exhausted"
                if computed is None:
                    if invalid_pass:
                        code = "unsupported_success_claim"
                        message = "A passing attempt lacks complete verifiable evidence; success cannot be confirmed."
                    elif req.claimed_status is not None:
                        code = "unsupported_claim"
                        message = "Claimed status is not supported by the persisted evidence."
                    else:
                        code = "incomplete_evidence"
                        message = (
                            "Drill evidence is incomplete; verify more snapshots or handle infrastructure retries "
                            "first."
                        )
                    raise ApiError(409, code, message)
                if req.claimed_status is not None and req.claimed_status not in CLAIMED_STATUSES:
                    raise ApiError(422, "invalid_claim", "Unknown claimed status.")
                if req.claimed_status is not None and req.claimed_status != computed:
                    raise ApiError(
                        409,
                        "unsupported_claim",
                        f"Claimed status '{req.claimed_status}' is not supported; server-side evidence gives "
                        f"'{computed}'.",
                    )
                finished = now
                run_for_verdict = dict(run)
                run_for_verdict["finished_at"] = finished
                verdict = self._build_verdict(
                    conn, run_for_verdict, inventory, attempts, computed, verified_attempt, now
                )
                conn.execute(
                    "UPDATE runs SET status = %s, finished_at = %s, heartbeat_at = %s, verdict = %s WHERE id = %s",
                    (computed, finished, finished, Jsonb(verdict), str(run_id)),
                )
                append_event(
                    conn,
                    run_id,
                    "controller",
                    "run_finished",
                    f"Drill finished with verdict '{computed}' computed from persisted evidence.",
                    self.redactor,
                    at=finished,
                )
                body = {
                    "schema_version": API_SCHEMA_VERSION,
                    "run_id": str(run_id),
                    "status": computed,
                    "verdict": verdict,
                }
                insert_operation(conn, req.operation_key, "finish_run", request_hash, run_id, 200, body)
                result_body = body
        if cleanup_copy_id is not None:
            remove_challenge_copy(self.settings, cleanup_copy_id)
        assert result_body is not None
        return 200, result_body

    # ---------------------------------------------------------------- report / proof
    def get_report(self, run_id: UUID) -> JsonDict:
        with self.database.session() as conn:
            row = run_row(conn, run_id)
            if not row:
                raise ApiError(404, "run_not_found", "Unknown run ID.")
            detail = self._detail(conn, row)
            report = {
                "schema_version": REPORT_SCHEMA_VERSION,
                "generated_at": to_iso(utcnow()),
                "synthetic": True,
                "run": detail["run"],
                "verdict": detail["verdict"],
                "inventory": detail["inventory"],
                "attempts": detail["attempts"],
                "events": detail["events"],
                "proof": detail["proof"],
                "limitations": (
                    detail["verdict"].get("limitations", LIMITATIONS)
                    if isinstance(detail["verdict"], dict)
                    else LIMITATIONS
                ),
                "redaction": "Secrets and credentials are redacted; reports contain typed outcomes and counts only.",
            }
            if detail["run"].get("mode") == "challenge":
                report["challenge"] = detail.get("challenge")
                report["probes"] = detail.get("probes", [])
                report["reconstructions"] = detail.get("reconstructions", [])
                report["actions"] = detail.get("actions", [])
                report["available_actions"] = detail.get("available_actions")
            redacted = self.redactor.obj(report)
            assert isinstance(redacted, dict)
            return redacted

    def get_proof(self, run_id: UUID) -> tuple[JsonDict, Path]:
        with self.database.session() as conn:
            row = run_row(conn, run_id)
            if not row:
                raise ApiError(404, "run_not_found", "Unknown run ID.")
            proof = conn.execute("SELECT * FROM proofs WHERE run_id = %s", (str(run_id),)).fetchone()
            if not proof:
                raise ApiError(404, "proof_not_available", "No verified proof artifact exists for this run.")
            proof_dict = dict(proof)
            if proof_dict.get("expired") or row.get("artifacts_expired"):
                raise ApiError(
                    404, "proof_expired", "Proof artifact expired and was removed after the retention window."
                )
            try:
                path = _within(self.settings.artifacts_dir, str(proof_dict["storage_path"]))
                if not path.is_relative_to((self.settings.artifacts_dir / str(run_id)).resolve()):
                    raise ApiError(404, "proof_not_available", "Proof artifact is not scoped to this run.")
            except ApiError:
                raise ApiError(404, "proof_not_available", "Proof artifact is not available.") from None
            if not path.is_file():
                raise ApiError(404, "proof_not_available", "Proof artifact is not available.")
            data = path.read_bytes()
            if sha256_bytes(data) != str(proof_dict["sha256"]) or len(data) != int(proof_dict["byte_size"]):
                raise ApiError(404, "proof_not_available", "Proof artifact failed integrity verification.")
            return jsonable(proof_dict), path

    # ---------------------------------------------------------------- reconciliation / retention
    def reconcile_on_startup(self) -> JsonDict:
        now = utcnow()
        interrupted_ids: list[str] = []
        with self.database.session() as conn:
            previous_state = get_controller_state(conn)
            was_blocked = bool(previous_state["cleanup_blocked"])
            rows = conn.execute("SELECT * FROM runs WHERE status IN ('queued', 'active') FOR UPDATE").fetchall()
            for raw in rows:
                run = dict(raw)
                run_id = UUID(str(run["id"]))
                attempts = attempts_for(conn, run_id)
                for attempt in attempts:
                    if attempt.get("outcome") is None:
                        run_artifact_dir = (self.settings.artifacts_dir / str(run_id)).resolve()
                        attempt_artifact_dir = (run_artifact_dir / str(attempt["id"])).resolve()
                        if attempt_artifact_dir.is_relative_to(run_artifact_dir) and attempt_artifact_dir.exists():
                            shutil.rmtree(attempt_artifact_dir, ignore_errors=True)
                        conn.execute(
                            """
                            UPDATE attempts
                            SET phase = 'done', outcome = 'infra_error', error_category = 'interrupted',
                                finished_at = %s, elapsed_ms = coalesce(elapsed_ms, 0)
                            WHERE id = %s
                            """,
                            (now, str(attempt["id"])),
                        )
                        if str(attempt.get("kind", "base")) == "reconstruction":
                            conn.execute(
                                """
                                UPDATE reconstructions
                                SET outcome = 'infra_error', error_category = 'interrupted', finished_at = %s,
                                    cleanup_status = 'pending'
                                WHERE attempt_id = %s AND outcome IS NULL
                                """,
                                (now, str(attempt["id"])),
                            )
                        seq_row = conn.execute(
                            "SELECT coalesce(max(sequence), 0) + 1 AS next_seq FROM checks WHERE attempt_id = %s",
                            (str(attempt["id"]),),
                        ).fetchone()
                        seq = int(seq_row["next_seq"]) if seq_row else 1
                        conn.execute(
                            """
                            INSERT INTO checks (
                                run_id, attempt_id, snapshot_id, sequence, phase, name, expected, observed,
                                outcome, error_category, finding, recommended_action
                            ) VALUES (%s, %s, %s, %s, 'cleanup', 'environment_prerequisites',
                                      'controller remains running during attempt', 'controller stopped mid-attempt',
                                      'fail', 'interrupted',
                                      'The controller stopped before this attempt finished.',
                                      %s)
                            """,
                            (
                                str(run_id),
                                str(attempt["id"]),
                                str(attempt["snapshot_id"]),
                                seq,
                                recommended_action("interrupted"),
                            ),
                        )
                run_for_verdict = dict(run)
                run_for_verdict["status"] = "interrupted"
                run_for_verdict["finished_at"] = now
                inventory = inventory_for(conn, run_id)
                if str(run.get("mode") or "scenario") == "challenge":
                    attempts_after = attempts_for(conn, run_id)
                    verdict = self._build_challenge_terminal_verdict(
                        conn, run_for_verdict, inventory, attempts_after, "interrupted", now
                    )
                    conn.execute(
                        "UPDATE challenges SET revealed_at = coalesce(revealed_at, %s) WHERE id = %s",
                        (now, str(run.get("challenge_id"))),
                    )
                else:
                    verdict = self._build_verdict(conn, run_for_verdict, inventory, attempts, "interrupted", None, now)
                conn.execute(
                    "UPDATE runs SET status = 'interrupted', finished_at = %s, heartbeat_at = %s, "
                    "verdict = %s WHERE id = %s",
                    (now, now, Jsonb(verdict), str(run_id)),
                )
                append_event(
                    conn,
                    run_id,
                    "controller",
                    "run_interrupted",
                    "Controller restarted and reconciled an unfinished drill as interrupted.",
                    self.redactor,
                    at=now,
                )
                interrupted_ids.append(str(run_id))

        cleanup: JsonDict
        cleanup_ok = False
        try:
            runtime = self.runtime_factory()
            removed = runtime.cleanup_orphans(set())
            cleanup = {"ok": True, "removed": removed}
            cleanup_ok = True
        except Exception as exc:  # runtime errors are recorded, never fatal at startup
            cleanup = {"ok": False, "error": self.redactor.text(str(exc))[:160]}
        blocked = False
        with self.database.session() as conn:
            if cleanup_ok:
                set_cleanup_blocked(conn, False, None, self.redactor)
                conn.execute(
                    """
                    UPDATE attempts
                    SET cleanup_status = 'ok'
                    WHERE outcome = 'infra_error' AND error_category = 'interrupted' AND cleanup_status = 'pending'
                    """
                )
                conn.execute(
                    """
                    UPDATE reconstructions
                    SET cleanup_status = 'ok'
                    WHERE outcome = 'infra_error' AND error_category = 'interrupted' AND cleanup_status = 'pending'
                    """
                )
            elif interrupted_ids or was_blocked:
                set_cleanup_blocked(conn, True, "reconciliation_cleanup_failed", self.redactor)
                blocked = True
        removed_copies: list[str] = []
        copies_error: str | None = None
        try:
            removed_copies = cleanup_challenge_copies(self.settings, set())
        except OSError as exc:
            copies_error = self.redactor.text(str(exc))[:160]
        result: JsonDict = {
            "interrupted_run_ids": interrupted_ids,
            "cleanup": cleanup,
            "cleanup_blocked": blocked,
            "removed_challenge_copies": removed_copies,
        }
        if copies_error:
            result["challenge_copy_cleanup_error"] = copies_error
        return result

    def reconcile_cleanup(self) -> JsonDict:
        """Retry scoped cleanup for failed-cleanup attempts without interrupting active runs."""
        with self.database.session() as conn:
            rows = conn.execute(
                "SELECT id, run_id FROM attempts WHERE cleanup_status = 'failed' ORDER BY sequence ASC"
            ).fetchall()
        try:
            runtime = self.runtime_factory()
            cleaned: list[str] = []
            for raw in rows:
                runtime.cleanup_scope(UUID(str(raw["run_id"])), UUID(str(raw["id"])))
                cleaned.append(str(raw["id"]))
        except Exception as exc:
            message = self.redactor.text(str(exc))[:160]
            with self.database.session() as conn:
                set_cleanup_blocked(conn, True, f"cleanup_reconcile_failed:{message[:80]}", self.redactor)
            return {"ok": False, "cleaned_attempt_ids": [], "cleanup_blocked": True, "error": message}
        now = utcnow()
        with self.database.session() as conn:
            for attempt_id in cleaned:
                conn.execute(
                    "UPDATE attempts SET cleanup_status = 'ok' WHERE id = %s AND cleanup_status = 'failed'",
                    (attempt_id,),
                )
                row = conn.execute("SELECT run_id FROM attempts WHERE id = %s", (attempt_id,)).fetchone()
                if row:
                    append_event(
                        conn,
                        UUID(str(row["run_id"])),
                        "operator",
                        "cleanup_reconciled",
                        f"Scoped cleanup reconciled for attempt {attempt_id[:8]}; blocked retries released.",
                        self.redactor,
                        attempt_id=UUID(attempt_id),
                        at=now,
                    )
            set_cleanup_blocked(conn, False, None, self.redactor)
        return {"ok": True, "cleaned_attempt_ids": cleaned, "cleanup_blocked": False}

    def expire_old_artifacts(self, now: datetime | None = None) -> list[str]:
        now = now or utcnow()
        cutoff = now - timedelta(days=self.settings.artifact_ttl_days)
        expired: list[str] = []
        with self.database.session() as conn:
            rows = conn.execute(
                "SELECT id, artifacts_expired FROM runs WHERE finished_at IS NOT NULL "
                "AND finished_at < %s AND artifacts_expired = false",
                (cutoff,),
            ).fetchall()
            for raw in rows:
                run_id = str(raw["id"])
                run_dir = (self.settings.artifacts_dir / run_id).resolve()
                if run_dir.is_relative_to(self.settings.artifacts_dir.resolve()) and run_dir.exists():
                    shutil.rmtree(run_dir, ignore_errors=True)
                conn.execute("UPDATE runs SET artifacts_expired = true WHERE id = %s", (run_id,))
                conn.execute("UPDATE proofs SET expired = true WHERE run_id = %s", (run_id,))
                expired.append(run_id)
        return expired

    def cleanup_challenge_orphans(self) -> list[str]:
        with self.database.session() as conn:
            active = {
                str(r["id"])
                for r in conn.execute("SELECT id FROM runs WHERE status IN ('queued', 'active')").fetchall()
            }
        return cleanup_challenge_copies(self.settings, active)

    def cleanup_unused_artifacts(self) -> list[str]:
        """Remove any artifact directories not referenced by a run row (project-owned only)."""
        removed: list[str] = []
        with self.database.session() as conn:
            known = {str(r["id"]) for r in conn.execute("SELECT id FROM runs").fetchall()}
        root = self.settings.artifacts_dir
        if not root.exists():
            return removed
        uuid_like = {p.name for p in root.iterdir() if p.is_dir()}
        for name in uuid_like - known:
            target = (root / name).resolve()
            if target.is_relative_to(root.resolve()):
                shutil.rmtree(target, ignore_errors=True)
                removed.append(name)
        return removed

    def health(self) -> JsonDict:
        db_ok = self.database.ping()
        seeded = False
        cleanup_blocked = False
        if db_ok:
            try:
                with self.database.session() as conn:
                    row = conn.execute(
                        "SELECT count(*) AS complete FROM ("
                        "SELECT scenario FROM snapshots GROUP BY scenario "
                        "HAVING count(*) = 7 AND min(day_index) = 0"
                        ") AS complete_scenarios"
                    ).fetchone()
                    seeded = bool(row and int(row["complete"]) >= 1)
                    cleanup_blocked = bool(get_controller_state(conn)["cleanup_blocked"])
            except psycopg.Error:
                db_ok = False
        return {
            "schema_version": API_SCHEMA_VERSION,
            "status": "ok" if db_ok else "degraded",
            "service": "clawback",
            "time": to_iso(utcnow()),
            "database": db_ok,
            "seeded": seeded,
            "cleanup_blocked": cleanup_blocked,
        }
