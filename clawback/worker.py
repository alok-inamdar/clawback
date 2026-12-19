"""Single bounded worker executing one recovery attempt at a time."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import UUID

import psycopg

from clawback.checks import (
    all_passed,
    check_database,
    check_documents,
    check_download,
    check_repaired_download,
    document_check_counts,
    infra_check,
    manifest_integrity_checks,
    observe_documents,
    primary_error_category,
    recommended_action,
    verify_dump_file,
)
from clawback.config import Settings
from clawback.reconstruction import (
    DonorError,
    ValidatedRepair,
    revalidate_repair_for_worker,
    stage_reconstruction_documents,
    target_document_for_invoice,
)
from clawback.runs import (
    _within,
    inventory_for,
    load_frozen_manifest,
    run_row,
)
from clawback.runtime import (
    AttemptContext,
    AttemptTimeout,
    CleanupError,
    DockerRuntime,
    DockerUnavailable,
    IsolationError,
    ProbeTransportError,
    RestoreError,
    ephemeral_password,
    resource_names,
)
from clawback.store import (
    Database,
    Redactor,
    append_action,
    append_event,
    set_cleanup_blocked,
    sha256_bytes,
    to_iso,
    utcnow,
)

logger = logging.getLogger("clawback.worker")

JsonDict = dict[str, Any]


def _safe_pdf_filename(filename: object) -> str:
    import re

    if isinstance(filename, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pdf", filename):
        return filename
    raise ValueError("unsafe document filename")


class AttemptExecutor:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        runtime_factory: Any = None,
        clock: Any = time.monotonic,
        sleep: Any = time.sleep,
    ):
        self.settings = settings
        self.database = database
        self.runtime_factory = runtime_factory or (lambda: DockerRuntime(settings, sleep=sleep))
        self.clock = clock
        self.sleep = sleep
        self.redactor = Redactor(settings)

    # ------------------------------------------------------------ db helpers
    def _insert_checks(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        run_id: UUID,
        attempt_id: UUID,
        snapshot_id: UUID,
        checks: list[JsonDict],
        start_index: int,
    ) -> int:
        index = start_index
        for check in checks[start_index:]:
            index += 1
            conn.execute(
                """
                INSERT INTO checks (
                    run_id, attempt_id, snapshot_id, sequence, phase, name, expected, observed,
                    outcome, error_category, finding, recommended_action
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(run_id),
                    str(attempt_id),
                    str(snapshot_id),
                    index,
                    check["phase"],
                    check["name"],
                    check["expected"],
                    check["observed"],
                    check["outcome"],
                    check.get("error_category"),
                    self.redactor.text(check["finding"])[:400] if check.get("finding") else None,
                    self.redactor.text(check["recommended_action"])[:400] if check.get("recommended_action") else None,
                ),
            )
        return index

    def _set_phase(
        self,
        run_id: UUID,
        attempt_id: UUID,
        snapshot_id: UUID,
        phase: str,
        checks: list[JsonDict],
        persisted: int,
        sequence: int,
    ) -> int:
        with self.database.session() as conn:
            row = conn.execute("SELECT status FROM runs WHERE id = %s FOR UPDATE", (str(run_id),)).fetchone()
            new_index = self._insert_checks(conn, run_id, attempt_id, snapshot_id, checks, persisted)
            conn.execute("UPDATE attempts SET phase = %s WHERE id = %s", (phase, str(attempt_id)))
            now = utcnow()
            status = str(row["status"]) if row else "active"
            if status in ("queued", "active"):
                conn.execute(
                    "UPDATE runs SET status = CASE WHEN status = 'queued' THEN 'active' ELSE status END, "
                    "heartbeat_at = %s WHERE id = %s",
                    (now, str(run_id)),
                )
            if phase != "preflight":
                append_event(
                    conn,
                    run_id,
                    "controller",
                    "attempt_phase",
                    f"Attempt {sequence} entered {phase} phase.",
                    self.redactor,
                    attempt_id=attempt_id,
                    at=now,
                )
            return new_index

    def _heartbeat_loop(self, run_id: UUID, stop: threading.Event) -> None:
        while not stop.wait(2.0):
            try:
                with self.database.session() as conn:
                    conn.execute(
                        "UPDATE runs SET heartbeat_at = %s WHERE id = %s AND status IN ('queued', 'active')",
                        (utcnow(), str(run_id)),
                    )
            except Exception:
                # Heartbeat failures are reflected as stale status by the controller.
                return

    # ------------------------------------------------------------ execute
    def execute(self, run_id: UUID, attempt_id: UUID) -> None:
        t0 = self.clock()
        stop_heartbeat = threading.Event()
        heartbeat: threading.Thread | None = None
        try:
            with self.database.session() as conn:
                run = run_row(conn, run_id)
                attempt_row = conn.execute(
                    "SELECT * FROM attempts WHERE id = %s AND run_id = %s",
                    (str(attempt_id), str(run_id)),
                ).fetchone()
                if not run or not attempt_row:
                    return
                attempt = dict(attempt_row)
                snapshots = inventory_for(conn, run_id)
                snap = next((s for s in snapshots if str(s["snapshot_id"]) == str(attempt["snapshot_id"])), None)
                if snap is None:
                    return
                sequence = int(attempt["sequence"])
                snapshot_id = UUID(str(snap["snapshot_id"]))
                label = str(snap["label"])
                kind = str(attempt.get("kind") or "base")
                mode = str(run.get("mode") or "scenario")
                manifest_bytes, manifest, manifest_error = load_frozen_manifest(self.settings, snap)
            heartbeat = threading.Thread(target=self._heartbeat_loop, args=(run_id, stop_heartbeat), daemon=True)
            heartbeat.start()
            if kind == "reconstruction":
                self._run_reconstruction(
                    run_id=run_id,
                    attempt_id=attempt_id,
                    attempt=attempt,
                    run=run,
                    t0=t0,
                )
            else:
                self._run_attempt(
                    run_id=run_id,
                    attempt_id=attempt_id,
                    snapshot_id=snapshot_id,
                    snap=snap,
                    label=label,
                    sequence=sequence,
                    retry=int(attempt["retry"]),
                    manifest_bytes=manifest_bytes,
                    manifest=manifest,
                    manifest_error=manifest_error,
                    t0=t0,
                    mode=mode,
                )
        except Exception as exc:  # keep the worker process alive; record typed infra failure if possible
            logger.error("Attempt worker failed to persist attempt state: %s", self.redactor.text(type(exc).__name__))
            try:
                self._fail_hard(run_id, attempt_id, t0)
            except Exception:
                logger.error("Attempt worker could not record hard failure.")
        finally:
            stop_heartbeat.set()
            if heartbeat is not None:
                heartbeat.join(timeout=3.0)

    def _fail_hard(self, run_id: UUID, attempt_id: UUID, t0: float) -> None:
        now = utcnow()
        elapsed = max(0, int((self.clock() - t0) * 1000))
        with self.database.session() as conn:
            row = conn.execute(
                "SELECT snapshot_id, kind FROM attempts WHERE id = %s AND run_id = %s",
                (str(attempt_id), str(run_id)),
            ).fetchone()
            if not row:
                return
            conn.execute(
                """
                UPDATE attempts
                SET phase = 'done', outcome = 'infra_error', error_category = 'infra_unavailable',
                    finished_at = %s, elapsed_ms = %s
                WHERE id = %s
                """,
                (now, elapsed, str(attempt_id)),
            )
            if str(row.get("kind") or "base") == "reconstruction":
                conn.execute(
                    """
                    UPDATE reconstructions
                    SET outcome = 'infra_error', error_category = 'infra_unavailable', finished_at = %s,
                        elapsed_ms = %s
                    WHERE attempt_id = %s AND outcome IS NULL
                    """,
                    (now, elapsed, str(attempt_id)),
                )
            conn.execute("UPDATE runs SET heartbeat_at = %s WHERE id = %s", (now, str(run_id)))
            append_event(
                conn,
                run_id,
                "controller",
                "attempt_failed",
                f"Attempt state persistence failed; recorded infrastructure error for attempt {str(attempt_id)[:8]}.",
                self.redactor,
                attempt_id=attempt_id,
                at=now,
            )

    def _run_attempt(
        self,
        *,
        run_id: UUID,
        attempt_id: UUID,
        snapshot_id: UUID,
        snap: JsonDict,
        label: str,
        sequence: int,
        retry: int,
        manifest_bytes: bytes | None,
        manifest: JsonDict | None,
        manifest_error: str | None,
        t0: float,
        mode: str = "scenario",
    ) -> None:
        deadline = t0 + self.settings.attempt_timeout_seconds
        names = resource_names(attempt_id)
        artifacts_run_dir = (self.settings.artifacts_dir / str(run_id)).resolve()
        attempt_dir = (artifacts_run_dir / str(attempt_id)).resolve()
        staging_dir = attempt_dir / "stage"
        checks: list[JsonDict] = []
        persisted = 0
        outcome: str | None = None
        error_category: str | None = None
        cleanup_status = "pending"
        database_valid: bool | None = None
        proof_bytes: bytes | None = None
        proof_invoice_id: str | None = None
        proof_filename: str | None = None
        proof_storage_rel: str | None = None
        resources_touched = False
        runtime: DockerRuntime | None = None

        try:
            runtime = self.runtime_factory()
            # Preflight: Docker isolation prerequisite before judging backup data.
            runtime.check_available(deadline)
            preflight: list[JsonDict] = []
            preflight.extend(manifest_integrity_checks(manifest_bytes, str(snap["manifest_digest"])))
            if manifest is not None and manifest_error is None:
                frozen_match = manifest.get("capture_time") == to_iso(snap["capture_time"]) and manifest.get(
                    "day_index"
                ) == int(snap["day_index"])
                preflight.append(
                    {
                        "name": "manifest_inventory_match",
                        "phase": "preflight",
                        "expected": f"day_index {snap['day_index']} capture_time {to_iso(snap['capture_time'])}",
                        "observed": f"day_index {manifest.get('day_index')} "
                        f"capture_time {manifest.get('capture_time')}",
                        "outcome": "pass" if frozen_match else "fail",
                        "finding": None
                        if frozen_match
                        else "Trusted manifest metadata does not match the frozen inventory.",
                        "recommended_action": None if frozen_match else recommended_action("manifest_mismatch"),
                        "error_category": None if frozen_match else "manifest_mismatch",
                    }
                )
                docs_valid = False
                try:
                    docs_list = manifest.get("documents")
                    known_id = str(manifest.get("known_invoice_id"))
                    UUID(known_id)
                    docs_valid = (
                        isinstance(docs_list, list)
                        and len(docs_list) > 0
                        and all(_safe_pdf_filename(d.get("filename")) for d in docs_list)
                        and any(str(d.get("invoice_id")) == known_id for d in docs_list)
                    )
                except (ValueError, TypeError, AttributeError):
                    docs_valid = False
                preflight.append(
                    {
                        "name": "manifest_documents",
                        "phase": "preflight",
                        "expected": "safe PDF filenames and a known invoice document in the trusted manifest",
                        "observed": "valid" if docs_valid else "invalid or missing",
                        "outcome": "pass" if docs_valid else "fail",
                        "finding": None
                        if docs_valid
                        else "Trusted manifest document references are unsafe or incomplete.",
                        "recommended_action": None if docs_valid else recommended_action("manifest_mismatch"),
                        "error_category": None if docs_valid else "manifest_mismatch",
                    }
                )
            try:
                dump_path = _within(self.settings.state_dir, str(snap["dump_path"]))
                documents_dir = _within(self.settings.state_dir, str(snap["documents_dir"]))
                scenario_root = (
                    (self.settings.challenges_dir / str(run_id)).resolve()
                    if mode == "challenge"
                    else (self.settings.fixtures_dir / str(snap["scenario"])).resolve()
                )
                containment_ok = dump_path.is_relative_to(scenario_root) and documents_dir.is_relative_to(scenario_root)
            except Exception:
                dump_path = self.settings.fixtures_dir / "__invalid__"
                documents_dir = self.settings.fixtures_dir / "__invalid__"
                containment_ok = False
            preflight.append(
                {
                    "name": "fixture_containment",
                    "phase": "preflight",
                    "expected": "dump and documents resolve inside this scenario's fixture directory",
                    "observed": "contained" if containment_ok else "outside fixture root",
                    "outcome": "pass" if containment_ok else "fail",
                    "finding": None if containment_ok else "Fixture file paths escaped the private fixture directory.",
                    "recommended_action": None if containment_ok else recommended_action("altered_dump"),
                    "error_category": None if containment_ok else "altered_dump",
                }
            )
            if manifest is not None and manifest_error is None and containment_ok:
                preflight.extend(verify_dump_file(dump_path, manifest.get("dump_bytes"), manifest.get("dump_sha256")))
            checks.extend(preflight)
            if not all_passed(preflight):
                persisted = self._set_phase(run_id, attempt_id, snapshot_id, "preflight", checks, persisted, sequence)
                outcome = "failed"
                error_category = primary_error_category(preflight) or "manifest_mismatch"
                database_valid = False
            elif manifest is None or manifest_error is not None:
                persisted = self._set_phase(run_id, attempt_id, snapshot_id, "preflight", checks, persisted, sequence)
                outcome = "failed"
                error_category = "manifest_mismatch"
                database_valid = False
            else:
                persisted = self._set_phase(run_id, attempt_id, snapshot_id, "restore", checks, persisted, sequence)
                # Stage the one selected snapshot into a private directory, then copy read-only into a scoped volume.
                if attempt_dir.exists():
                    shutil.rmtree(attempt_dir)
                (staging_dir / "documents").mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(attempt_dir, 0o700)
                os.chmod(staging_dir, 0o700)
                shutil.copyfile(dump_path, staging_dir / "dump.pgcustom")
                for doc in manifest.get("documents", []):
                    filename = _safe_pdf_filename(doc.get("filename"))
                    source = documents_dir / filename
                    if source.is_file() and source.resolve().is_relative_to(documents_dir.resolve()):
                        shutil.copyfile(source, staging_dir / "documents" / filename)
                ctx = AttemptContext(
                    run_id=run_id,
                    attempt_id=attempt_id,
                    staging_dir=staging_dir,
                    manifest=manifest,
                    deadline=deadline,
                    names=names,
                )
                super_pw = ephemeral_password()
                owner_pw = ephemeral_password()
                app_pw = ephemeral_password()
                resources_touched = True
                runtime.create_network(ctx)
                runtime.create_volume(ctx)
                runtime.stage_files(ctx)
                runtime.start_postgres(ctx, super_pw)
                runtime.wait_postgres(ctx)
                runtime.configure_database(ctx, owner_pw, app_pw)
                try:
                    runtime.restore_dump(ctx, owner_pw)
                    runtime.apply_readonly_grants(ctx)
                except RestoreError as exc:
                    if exc.infra:
                        raise
                    checks.append(
                        {
                            "name": "pg_restore",
                            "phase": "restore",
                            "expected": "pg_restore exits 0 into empty database owned by non-superuser",
                            "observed": "pg_restore reported a data error",
                            "outcome": "fail",
                            "finding": "pg_restore could not restore this dump cleanly.",
                            "recommended_action": recommended_action("restore_failed"),
                            "error_category": "restore_failed",
                        }
                    )
                    persisted = self._set_phase(
                        run_id, attempt_id, snapshot_id, "integrity", checks, persisted, sequence
                    )
                    outcome = "failed"
                    error_category = "restore_failed"
                    database_valid = False
                if outcome is None:
                    persisted = self._set_phase(
                        run_id, attempt_id, snapshot_id, "integrity", checks, persisted, sequence
                    )
                    observation = runtime.observe_database(ctx)
                    database_checks = check_database(manifest, observation)
                    database_valid = all_passed(database_checks)
                    integrity_checks = list(database_checks)
                    observations = observe_documents(manifest, documents_dir)
                    integrity_checks.extend(check_documents(manifest, observations))
                    checks.extend(integrity_checks)
                    persisted = self._set_phase(
                        run_id, attempt_id, snapshot_id, "application", checks, persisted, sequence
                    )
                    runtime.start_app(ctx, app_pw)
                    known_invoice_id = str(manifest.get("known_invoice_id"))
                    probe = runtime.run_probe(ctx, known_invoice_id)
                    download_checks, pdf = check_download(manifest, probe)
                    checks.extend(download_checks)
                    if all_passed(checks):
                        if pdf is None:
                            checks.append(
                                infra_check(
                                    "proof_capture_failed",
                                    "Validated PDF bytes were not captured.",
                                    "missing proof bytes",
                                    phase="application",
                                )
                            )
                            outcome = "infra_error"
                            error_category = "proof_capture_failed"
                        else:
                            outcome = "passed"
                            known_doc = next(
                                d for d in manifest["documents"] if str(d["invoice_id"]) == known_invoice_id
                            )
                            proof_bytes = pdf
                            proof_invoice_id = known_invoice_id
                            proof_filename = _safe_pdf_filename(known_doc.get("filename"))
                    else:
                        outcome = "failed"
                        error_category = primary_error_category(checks) or "missing_evidence"

        except AttemptTimeout:
            outcome = "infra_error"
            error_category = "attempt_timeout"
            checks.append(
                infra_check(
                    "attempt_timeout",
                    "Attempt exceeded its bounded time limit; this is an infrastructure timeout, not proof the backup "
                    "is broken.",
                    f"exceeded {int(self.settings.attempt_timeout_seconds)}s attempt limit",
                )
            )
        except DockerUnavailable as exc:
            outcome = "infra_error"
            error_category = "infra_unavailable"
            checks.append(
                infra_check(
                    "infra_unavailable",
                    "Docker daemon or recovery environment was unavailable; the backup was not evaluated or "
                    "classified as broken.",
                    self.redactor.text(str(exc))[:80] or "docker_unavailable",
                )
            )
        except IsolationError as exc:
            outcome = "infra_error"
            error_category = "infra_unavailable"
            checks.append(
                infra_check(
                    "infra_unavailable",
                    "Recovery isolation prerequisites failed; the backup was not evaluated.",
                    self.redactor.text(str(exc))[:80] or "isolation_failed",
                )
            )
        except RestoreError as exc:
            if exc.infra:
                outcome = "infra_error"
                error_category = "infra_unavailable"
                checks.append(
                    infra_check(
                        "infra_unavailable",
                        "Recovery network or database was unreachable during restore; the backup was not evaluated.",
                        "restore_infrastructure_failed",
                        phase="restore",
                    )
                )
            else:
                outcome = "failed"
                error_category = "restore_failed"
                checks.append(
                    {
                        "name": "pg_restore",
                        "phase": "restore",
                        "expected": "pg_restore exits 0 into empty database owned by non-superuser",
                        "observed": "restore command failed",
                        "outcome": "fail",
                        "finding": "pg_restore could not restore this dump cleanly.",
                        "recommended_action": recommended_action("restore_failed"),
                        "error_category": "restore_failed",
                    }
                )
        except ProbeTransportError as exc:
            outcome = "infra_error"
            error_category = "probe_transport"
            checks.append(
                infra_check(
                    "probe_transport",
                    "The disposable invoice application probe could not complete over the internal recovery network.",
                    self.redactor.text(str(exc))[:80] or "probe_transport_error",
                    phase="application",
                )
            )
        except CleanupError:
            raise
        except Exception as exc:
            outcome = "infra_error"
            error_category = "infra_unavailable"
            logger.error("Unhandled attempt runtime failure: %s", self.redactor.text(type(exc).__name__))
            checks.append(
                infra_check(
                    "infra_unavailable",
                    "Recovery environment failed before a data verdict could be reached; the backup was not "
                    "classified as broken.",
                    "runtime_failure",
                )
            )
        finally:
            # Cleanup always runs in a bounded, scoped way for resources touched by this attempt.
            cleanup_ok = True
            if resources_touched and runtime is not None:
                try:
                    runtime.cleanup_scope(run_id, attempt_id)
                    cleanup_status = "ok"
                except CleanupError as exc:
                    cleanup_ok = False
                    cleanup_status = "failed"
                    outcome = "infra_error"
                    error_category = "cleanup_failed"
                    checks.append(
                        infra_check(
                            "cleanup_failed",
                            "Scoped cleanup failed; further attempts are blocked until project-labelled resources are "
                            "reconciled.",
                            self.redactor.text(str(exc))[:80] or "cleanup_failed",
                            phase="cleanup",
                        )
                    )
                    with self.database.session() as conn:
                        set_cleanup_blocked(conn, True, f"attempt_cleanup_failed:{str(attempt_id)[:8]}", self.redactor)
            else:
                cleanup_status = "ok"

            # Persist proof only for a fully passed attempt with successful cleanup.
            if outcome == "passed" and cleanup_ok and proof_bytes and proof_invoice_id and proof_filename:
                try:
                    proof_dir = artifacts_run_dir / "proof"
                    proof_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    proof_path = (proof_dir / proof_filename).resolve()
                    if not proof_path.is_relative_to(artifacts_run_dir):
                        raise OSError("proof path escaped run directory")
                    tmp_path = proof_path.with_suffix(".tmp")
                    tmp_path.write_bytes(proof_bytes)
                    os.chmod(tmp_path, 0o600)
                    os.replace(tmp_path, proof_path)
                    proof_storage_rel = proof_path.relative_to(self.settings.artifacts_dir.resolve()).as_posix()
                except OSError:
                    outcome = "infra_error"
                    error_category = "proof_capture_failed"
                    checks.append(
                        infra_check(
                            "proof_capture_failed",
                            "Validated proof PDF could not be stored; the attempt cannot be verified without evidence.",
                            "proof storage failed",
                            phase="cleanup",
                        )
                    )
                    proof_storage_rel = None
                    proof_bytes = None

            # Persist cleanup phase before final state.
            try:
                persisted = self._set_phase(run_id, attempt_id, snapshot_id, "cleanup", checks, persisted, sequence)
            except Exception:
                logger.error("Could not persist cleanup phase for attempt.")

            finished_at = utcnow()
            elapsed_ms = max(0, int((self.clock() - t0) * 1000))
            try:
                with self.database.session() as conn:
                    conn.execute("SELECT id FROM runs WHERE id = %s FOR UPDATE", (str(run_id),))
                    persisted = self._insert_checks(conn, run_id, attempt_id, snapshot_id, checks, persisted)
                    conn.execute(
                        """
                        UPDATE attempts
                        SET phase = 'done', outcome = %s, error_category = %s, finished_at = %s,
                            elapsed_ms = %s, cleanup_status = %s, database_valid = %s
                        WHERE id = %s
                        """,
                        (
                            outcome,
                            error_category if outcome != "passed" else None,
                            finished_at,
                            elapsed_ms,
                            cleanup_status,
                            database_valid,
                            str(attempt_id),
                        ),
                    )
                    conn.execute("UPDATE runs SET heartbeat_at = %s WHERE id = %s", (finished_at, str(run_id)))
                    if (
                        outcome == "passed"
                        and proof_storage_rel
                        and proof_invoice_id
                        and proof_filename
                        and proof_bytes
                    ):
                        conn.execute(
                            """
                            INSERT INTO proofs (
                                run_id, attempt_id, snapshot_id, invoice_id, filename, storage_path,
                                byte_size, sha256, captured_at, expired
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, false)
                            ON CONFLICT (run_id) DO NOTHING
                            """,
                            (
                                str(run_id),
                                str(attempt_id),
                                str(snapshot_id),
                                proof_invoice_id,
                                proof_filename,
                                proof_storage_rel,
                                len(proof_bytes),
                                sha256_bytes(proof_bytes),
                                finished_at,
                            ),
                        )
                        append_event(
                            conn,
                            run_id,
                            "controller",
                            "proof_captured",
                            f"Captured verified synthetic invoice PDF for {label} after teardown; "
                            "awaiting finish verdict.",
                            self.redactor,
                            attempt_id=attempt_id,
                            at=finished_at,
                        )
                    if outcome == "passed":
                        detail = f"Attempt {sequence} on {label} passed every check in {elapsed_ms} ms; cleanup ok."
                        kind = "attempt_passed"
                    elif outcome == "failed":
                        detail = (
                            f"Attempt {sequence} on {label} failed deterministic checks "
                            f"({error_category}) in {elapsed_ms} ms; cleanup ok."
                        )
                        kind = "attempt_failed"
                    else:
                        cleanup_note = "cleanup failed and is blocked" if cleanup_status == "failed" else "cleanup ok"
                        detail = (
                            f"Attempt {sequence} on {label} recorded infrastructure error "
                            f"({error_category}) in {elapsed_ms} ms; {cleanup_note}."
                        )
                        kind = "attempt_infra_error"
                    append_event(
                        conn,
                        run_id,
                        "controller",
                        kind,
                        detail,
                        self.redactor,
                        attempt_id=attempt_id,
                        at=finished_at,
                    )
                    if mode == "challenge":
                        append_action(
                            conn,
                            run_id,
                            "controller",
                            "base_result",
                            {
                                "attempt_id": str(attempt_id),
                                "sequence": sequence,
                                "snapshot_id": str(snapshot_id),
                                "snapshot_label": label,
                                "outcome": outcome,
                                "error_category": error_category if outcome != "passed" else None,
                                "database_valid": database_valid,
                                "cleanup_status": cleanup_status,
                                "elapsed_ms": elapsed_ms,
                            },
                            self.redactor,
                            at=finished_at,
                        )
            except Exception:
                logger.error("Could not persist final attempt state for attempt %s", str(attempt_id)[:8])
            finally:
                # Remove the per-attempt staging copy; only validated proof remains for playback.
                shutil.rmtree(attempt_dir, ignore_errors=True)


    def _checks_for_attempt(self, conn: psycopg.Connection[dict[str, Any]], attempt_id: UUID) -> list[JsonDict]:
        rows = conn.execute(
            "SELECT name, phase, expected, observed, outcome, error_category, finding, recommended_action "
            "FROM checks WHERE attempt_id = %s ORDER BY sequence ASC",
            (str(attempt_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    def _run_reconstruction(
        self,
        *,
        run_id: UUID,
        attempt_id: UUID,
        attempt: JsonDict,
        run: JsonDict,
        t0: float,
    ) -> None:
        deadline = t0 + self.settings.reconstruction_timeout_seconds
        names = resource_names(attempt_id)
        artifacts_run_dir = (self.settings.artifacts_dir / str(run_id)).resolve()
        attempt_dir = (artifacts_run_dir / str(attempt_id)).resolve()
        staging_dir = attempt_dir / "stage"
        snapshot_id = UUID(str(attempt["snapshot_id"]))
        sequence = int(attempt["sequence"])
        checks: list[JsonDict] = []
        persisted = 0
        outcome: str | None = None
        error_category: str | None = None
        cleanup_status = "pending"
        database_valid: bool | None = None
        proof_bytes: bytes | None = None
        proof_invoice_id: str | None = None
        proof_filename: str | None = None
        proof_storage_rel: str | None = None
        resources_touched = False
        runtime: DockerRuntime | None = None
        reconstruction_id: str | None = None
        base_label = "snapshot"
        repair_records: list[JsonDict] = []
        download_records: dict[str, JsonDict] = {}
        before_counts: JsonDict | None = None
        after_counts: JsonDict | None = None
        base_manifest: JsonDict | None = None
        base_checks: list[JsonDict] = []
        try:
            with self.database.session() as conn:
                recon_raw = conn.execute(
                    "SELECT * FROM reconstructions WHERE attempt_id = %s AND run_id = %s",
                    (str(attempt_id), str(run_id)),
                ).fetchone()
                if not recon_raw:
                    return
                recon = dict(recon_raw)
                reconstruction_id = str(recon["id"])
                base_snap_raw = conn.execute(
                    "SELECT * FROM run_snapshots WHERE run_id = %s AND snapshot_id = %s",
                    (str(run_id), str(recon["base_snapshot_id"])),
                ).fetchone()
                if not base_snap_raw:
                    return
                base_snap = dict(base_snap_raw)
                base_label = str(base_snap["label"])
                base_attempt_raw = conn.execute(
                    "SELECT id FROM attempts WHERE id = %s AND run_id = %s",
                    (str(recon["base_attempt_id"]), str(run_id)),
                ).fetchone()
                if base_attempt_raw:
                    base_checks = self._checks_for_attempt(conn, UUID(str(recon["base_attempt_id"])))
                inventory_rows = inventory_for(conn, run_id)
                donor_lookup = {str(s["snapshot_id"]): s for s in inventory_rows}
                probe_rows = conn.execute(
                    "SELECT * FROM probes WHERE run_id = %s", (str(run_id),)
                ).fetchall()
                probes_by_id = {str(p["id"]): dict(p) for p in probe_rows}
                mapping_raw = recon.get("mapping")
                if not isinstance(mapping_raw, list) or not mapping_raw:
                    raise RuntimeError("reconstruction mapping missing")
            runtime = self.runtime_factory()
            runtime.check_available(deadline)
            preflight: list[JsonDict] = []
            base_manifest_bytes, base_manifest, base_manifest_error = load_frozen_manifest(self.settings, base_snap)
            preflight.extend(manifest_integrity_checks(base_manifest_bytes, str(base_snap["manifest_digest"])))
            if base_manifest is not None and base_manifest_error is None:
                frozen_match = base_manifest.get("capture_time") == to_iso(
                    base_snap["capture_time"]
                ) and base_manifest.get("day_index") == int(base_snap["day_index"])
                preflight.append(
                    {
                        "name": "manifest_inventory_match",
                        "phase": "preflight",
                        "expected": f"day_index {base_snap['day_index']} capture_time "
                        f"{to_iso(base_snap['capture_time'])}",
                        "observed": f"day_index {base_manifest.get('day_index')} "
                        f"capture_time {base_manifest.get('capture_time')}",
                        "outcome": "pass" if frozen_match else "fail",
                        "finding": None
                        if frozen_match
                        else "Trusted manifest metadata does not match the frozen inventory.",
                        "recommended_action": None if frozen_match else recommended_action("manifest_mismatch"),
                        "error_category": None if frozen_match else "manifest_mismatch",
                    }
                )
            try:
                dump_path = _within(self.settings.state_dir, str(base_snap["dump_path"]))
                base_documents_dir = _within(self.settings.state_dir, str(base_snap["documents_dir"]))
                scenario_root = (self.settings.challenges_dir / str(run_id)).resolve()
                containment_ok = dump_path.is_relative_to(scenario_root) and base_documents_dir.is_relative_to(
                    scenario_root
                )
            except Exception:
                dump_path = self.settings.challenges_dir / "__invalid__"
                base_documents_dir = self.settings.challenges_dir / "__invalid__"
                containment_ok = False
            preflight.append(
                {
                    "name": "fixture_containment",
                    "phase": "preflight",
                    "expected": "base dump and document paths resolve inside this run's private challenge copy",
                    "observed": "contained" if containment_ok else "outside run copy",
                    "outcome": "pass" if containment_ok else "fail",
                    "finding": None if containment_ok else "Base reconstruction paths escaped the private run copy.",
                    "recommended_action": None if containment_ok else recommended_action("altered_dump"),
                    "error_category": None if containment_ok else "altered_dump",
                }
            )
            if base_manifest is not None and base_manifest_error is None and containment_ok:
                preflight.extend(verify_dump_file(dump_path, base_snap.get("dump_bytes"), base_snap.get("dump_sha256")))
            before_counts = document_check_counts(base_manifest, base_checks) if base_manifest is not None else None
            repairs: list[ValidatedRepair] = []
            if all_passed(preflight) and base_manifest is not None and base_manifest_error is None:
                for item in mapping_raw:
                    if not isinstance(item, dict):
                        preflight.append(
                            {
                                "name": "donor_validation",
                                "phase": "preflight",
                                "expected": "well-formed mapping entry with valid probe evidence",
                                "observed": "malformed mapping item",
                                "outcome": "fail",
                                "finding": "Reconstruction mapping entry is malformed.",
                                "recommended_action": recommended_action("missing_evidence"),
                                "error_category": "missing_evidence",
                            }
                        )
                        break
                    invoice_id = str(item.get("invoice_id"))
                    donor_sid = str(item.get("donor_snapshot_id"))
                    probe_id = str(item.get("probe_id") or "")
                    donor_snap = donor_lookup.get(donor_sid)
                    if donor_snap is None:
                        preflight.append(
                            {
                                "name": "donor_validation",
                                "phase": "preflight",
                                "expected": "donor snapshot from this run inventory",
                                "observed": "cross-run or unknown donor",
                                "outcome": "fail",
                                "finding": "Donor snapshot is not part of this run's frozen inventory.",
                                "recommended_action": recommended_action("missing_evidence"),
                                "error_category": "cross_run_donor",
                            }
                        )
                        break
                    probe_row = probes_by_id.get(probe_id)
                    if probe_row is None:
                        probe_row = next(
                            (
                                p
                                for p in probes_by_id.values()
                                if str(p["base_snapshot_id"]) == str(base_snap["snapshot_id"])
                                and str(p["donor_snapshot_id"]) == donor_sid
                                and str(p["invoice_id"]) == invoice_id
                            ),
                            None,
                        )
                    try:
                        if probe_row is None:
                            raise DonorError(
                                "probe_required",
                                "Observed donor probe evidence is required before reconstruction.",
                            )
                        _, donor_manifest, donor_error = load_frozen_manifest(self.settings, donor_snap)
                        if donor_error or donor_manifest is None:
                            raise DonorError("corrupted_manifest", "Donor frozen manifest is missing or corrupted.")
                        donor_dir = _within(self.settings.state_dir, str(donor_snap["documents_dir"]))
                        donor_root = (self.settings.challenges_dir / str(run_id) / "fixtures").resolve()
                        if not donor_dir.is_relative_to(donor_root) or not donor_dir.is_dir():
                            raise DonorError(
                                "unsafe_donor_document", "Donor documents directory escaped the private run copy."
                            )
                        repair = revalidate_repair_for_worker(
                            base_snapshot_id=str(base_snap["snapshot_id"]),
                            donor_snapshot_id=donor_sid,
                            target_manifest=base_manifest,
                            donor_manifest=donor_manifest,
                            donor_documents_dir=donor_dir,
                            invoice_id=invoice_id,
                            probe_row=probe_row,
                        )
                    except DonorError as exc:
                        preflight.append(
                            {
                                "name": "donor_validation",
                                "phase": "preflight",
                                "expected": "valid prior probe and unchanged donor bytes matching target reference",
                                "observed": exc.code,
                                "outcome": "fail",
                                "finding": exc.message,
                                "recommended_action": recommended_action(exc.code),
                                "error_category": exc.code,
                            }
                        )
                        break
                    repairs.append(repair)
                    repair_records.append(
                        {
                            "invoice_id": invoice_id,
                            "filename": repair.filename,
                            "donor_snapshot_id": donor_sid,
                            "probe_id": repair.probe_id,
                        }
                    )
            if all_passed(preflight) and base_manifest is not None and base_manifest_error is None:
                try:
                    if attempt_dir.exists():
                        shutil.rmtree(attempt_dir)
                    (staging_dir / "documents").mkdir(parents=True, exist_ok=True, mode=0o700)
                    os.chmod(attempt_dir, 0o700)
                    os.chmod(staging_dir, 0o700)
                    shutil.copyfile(dump_path, staging_dir / "dump.pgcustom")
                    stage_reconstruction_documents(
                        target_manifest=base_manifest,
                        base_documents_dir=base_documents_dir,
                        repairs=repairs,
                        staging_documents_dir=staging_dir / "documents",
                    )
                except (DonorError, OSError) as exc:
                    code = exc.code if isinstance(exc, DonorError) else "staging_failed"
                    message = (
                        exc.message
                        if isinstance(exc, DonorError)
                        else "Reconstruction staging copy could not be written."
                    )
                    preflight.append(
                        {
                            "name": "reconstruction_staging",
                            "phase": "preflight",
                            "expected": "fresh private staging of base and validated donor documents",
                            "observed": code,
                            "outcome": "fail",
                            "finding": message,
                            "recommended_action": recommended_action(code),
                            "error_category": code,
                        }
                    )
            checks.extend(preflight)
            if not all_passed(preflight) or base_manifest is None or base_manifest_error is not None:
                persisted = self._set_phase(run_id, attempt_id, snapshot_id, "preflight", checks, persisted, sequence)
                outcome = "failed"
                error_category = primary_error_category(preflight) or "manifest_mismatch"
                database_valid = False
            else:
                persisted = self._set_phase(run_id, attempt_id, snapshot_id, "restore", checks, persisted, sequence)
                ctx = AttemptContext(
                    run_id=run_id,
                    attempt_id=attempt_id,
                    staging_dir=staging_dir,
                    manifest=base_manifest,
                    deadline=deadline,
                    names=names,
                )
                super_pw = ephemeral_password()
                owner_pw = ephemeral_password()
                app_pw = ephemeral_password()
                resources_touched = True
                runtime.create_network(ctx)
                runtime.create_volume(ctx)
                runtime.stage_files(ctx)
                runtime.start_postgres(ctx, super_pw)
                runtime.wait_postgres(ctx)
                runtime.configure_database(ctx, owner_pw, app_pw)
                try:
                    runtime.restore_dump(ctx, owner_pw)
                    runtime.apply_readonly_grants(ctx)
                except RestoreError as exc:
                    if exc.infra:
                        raise
                    checks.append(
                        {
                            "name": "pg_restore",
                            "phase": "restore",
                            "expected": "pg_restore exits 0 into empty database owned by non-superuser",
                            "observed": "pg_restore reported a data error",
                            "outcome": "fail",
                            "finding": "pg_restore could not restore the base database cleanly.",
                            "recommended_action": recommended_action("restore_failed"),
                            "error_category": "restore_failed",
                        }
                    )
                    persisted = self._set_phase(
                        run_id, attempt_id, snapshot_id, "integrity", checks, persisted, sequence
                    )
                    outcome = "failed"
                    error_category = "restore_failed"
                    database_valid = False
                if outcome is None:
                    persisted = self._set_phase(
                        run_id, attempt_id, snapshot_id, "integrity", checks, persisted, sequence
                    )
                    observation = runtime.observe_database(ctx)
                    db_checks = check_database(base_manifest, observation)
                    database_valid = all_passed(db_checks)
                    checks.extend(db_checks)
                    observations = observe_documents(base_manifest, staging_dir / "documents")
                    checks.extend(check_documents(base_manifest, observations))
                    persisted = self._set_phase(
                        run_id, attempt_id, snapshot_id, "application", checks, persisted, sequence
                    )
                    runtime.start_app(ctx, app_pw)
                    known_invoice_id = str(base_manifest.get("known_invoice_id"))
                    known_probe = runtime.run_probe(ctx, known_invoice_id)
                    known_checks, _known_pdf = check_download(base_manifest, known_probe)
                    checks.extend(known_checks)
                    mapped_invoices = sorted({repair.invoice_id for repair in repairs})
                    for invoice_id in mapped_invoices:
                        probe_result = (
                            known_probe if invoice_id == known_invoice_id else runtime.run_probe(ctx, invoice_id)
                        )
                        download_checks, pdf = check_repaired_download(base_manifest, invoice_id, probe_result)
                        checks.extend(download_checks)
                        doc = target_document_for_invoice(base_manifest, invoice_id)
                        download_records[invoice_id] = {
                            "downloaded": bool(pdf is not None and all_passed(download_checks)),
                            "download_status": probe_result.get("download_status")
                            if isinstance(probe_result, dict)
                            else None,
                            "downloaded_size": len(pdf) if pdf is not None else None,
                            "downloaded_sha256": sha256_bytes(pdf) if pdf is not None else None,
                        }
                        if pdf is not None and proof_bytes is None:
                            proof_bytes = pdf
                            proof_invoice_id = invoice_id
                            proof_filename = str(doc["filename"])
                    after_counts = document_check_counts(base_manifest, checks)
                    if all_passed(checks):
                        if proof_bytes is None or proof_invoice_id is None or proof_filename is None:
                            checks.append(
                                infra_check(
                                    "proof_capture_failed",
                                    "Validated repaired PDF bytes were not captured.",
                                    "missing proof bytes",
                                    phase="application",
                                )
                            )
                            outcome = "infra_error"
                            error_category = "proof_capture_failed"
                        else:
                            outcome = "passed"
                    else:
                        outcome = "failed"
                        error_category = primary_error_category(checks) or "missing_evidence"
        except AttemptTimeout:
            outcome = "infra_error"
            error_category = "attempt_timeout"
            checks.append(
                infra_check(
                    "attempt_timeout",
                    "Reconstruction exceeded its bounded time limit; this is an infrastructure timeout, not proof "
                    "the base or donor documents are broken.",
                    f"exceeded {int(self.settings.reconstruction_timeout_seconds)}s reconstruction limit",
                )
            )
        except DockerUnavailable as exc:
            outcome = "infra_error"
            error_category = "infra_unavailable"
            checks.append(
                infra_check(
                    "infra_unavailable",
                    "Docker daemon or recovery environment was unavailable during reconstruction; no data verdict "
                    "was reached.",
                    self.redactor.text(str(exc))[:80] or "docker_unavailable",
                )
            )
        except IsolationError as exc:
            outcome = "infra_error"
            error_category = "infra_unavailable"
            checks.append(
                infra_check(
                    "infra_unavailable",
                    "Reconstruction isolation prerequisites failed; no data verdict was reached.",
                    self.redactor.text(str(exc))[:80] or "isolation_failed",
                )
            )
        except RestoreError as exc:
            if exc.infra:
                outcome = "infra_error"
                error_category = "infra_unavailable"
                checks.append(
                    infra_check(
                        "infra_unavailable",
                        "Recovery network or database was unreachable during reconstruction restore.",
                        "restore_infrastructure_failed",
                        phase="restore",
                    )
                )
            else:
                outcome = "failed"
                error_category = "restore_failed"
                database_valid = False
                checks.append(
                    {
                        "name": "pg_restore",
                        "phase": "restore",
                        "expected": "pg_restore exits 0 into empty database owned by non-superuser",
                        "observed": "restore command failed",
                        "outcome": "fail",
                        "finding": "pg_restore could not restore the base database cleanly.",
                        "recommended_action": recommended_action("restore_failed"),
                        "error_category": "restore_failed",
                    }
                )
        except ProbeTransportError as exc:
            outcome = "infra_error"
            error_category = "probe_transport"
            checks.append(
                infra_check(
                    "probe_transport",
                    "The disposable invoice application probe could not complete during reconstruction.",
                    self.redactor.text(str(exc))[:80] or "probe_transport_error",
                    phase="application",
                )
            )
        except CleanupError:
            raise
        except Exception as exc:
            outcome = "infra_error"
            error_category = "infra_unavailable"
            logger.error("Unhandled reconstruction runtime failure: %s", self.redactor.text(type(exc).__name__))
            checks.append(
                infra_check(
                    "infra_unavailable",
                    "Reconstruction environment failed before a data verdict was reached.",
                    "runtime_failure",
                )
            )
        finally:
            cleanup_ok = True
            if resources_touched and runtime is not None:
                try:
                    runtime.cleanup_scope(run_id, attempt_id)
                    cleanup_status = "ok"
                except CleanupError as exc:
                    cleanup_ok = False
                    cleanup_status = "failed"
                    outcome = "infra_error"
                    error_category = "cleanup_failed"
                    checks.append(
                        infra_check(
                            "cleanup_failed",
                            "Scoped cleanup failed; further attempts and reconstructions are blocked until "
                            "project-labelled resources are reconciled.",
                            self.redactor.text(str(exc))[:80] or "cleanup_failed",
                            phase="cleanup",
                        )
                    )
                    with self.database.session() as conn:
                        set_cleanup_blocked(
                            conn, True, f"attempt_cleanup_failed:{str(attempt_id)[:8]}", self.redactor
                        )
            else:
                cleanup_status = "ok"
            if outcome == "passed" and cleanup_ok and proof_bytes and proof_invoice_id and proof_filename:
                try:
                    proof_dir = artifacts_run_dir / "proof"
                    proof_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    proof_path = (proof_dir / proof_filename).resolve()
                    if not proof_path.is_relative_to(artifacts_run_dir):
                        raise OSError("proof path escaped run directory")
                    tmp_path = proof_path.with_suffix(".tmp")
                    tmp_path.write_bytes(proof_bytes)
                    os.chmod(tmp_path, 0o600)
                    os.replace(tmp_path, proof_path)
                    proof_storage_rel = proof_path.relative_to(self.settings.artifacts_dir.resolve()).as_posix()
                except OSError:
                    outcome = "infra_error"
                    error_category = "proof_capture_failed"
                    checks.append(
                        infra_check(
                            "proof_capture_failed",
                            "Validated repaired proof PDF could not be stored; the reconstruction cannot be verified.",
                            "proof storage failed",
                            phase="cleanup",
                        )
                    )
                    proof_storage_rel = None
                    proof_bytes = None
            if base_manifest is not None:
                after_counts = document_check_counts(base_manifest, checks)
            try:
                persisted = self._set_phase(run_id, attempt_id, snapshot_id, "cleanup", checks, persisted, sequence)
            except Exception:
                logger.error("Could not persist cleanup phase for reconstruction attempt.")
            finished_at = utcnow()
            elapsed_ms = max(0, int((self.clock() - t0) * 1000))
            try:
                with self.database.session() as conn:
                    conn.execute("SELECT id FROM runs WHERE id = %s FOR UPDATE", (str(run_id),))
                    persisted = self._insert_checks(conn, run_id, attempt_id, snapshot_id, checks, persisted)
                    conn.execute(
                        """
                        UPDATE attempts
                        SET phase = 'done', outcome = %s, error_category = %s, finished_at = %s,
                            elapsed_ms = %s, cleanup_status = %s, database_valid = %s
                        WHERE id = %s
                        """,
                        (
                            outcome,
                            error_category if outcome != "passed" else None,
                            finished_at,
                            elapsed_ms,
                            cleanup_status,
                            database_valid,
                            str(attempt_id),
                        ),
                    )
                    conn.execute("UPDATE runs SET heartbeat_at = %s WHERE id = %s", (finished_at, str(run_id)))
                    if reconstruction_id is not None:
                        conn.execute(
                            """
                            UPDATE reconstructions
                            SET outcome = %s, error_category = %s, finished_at = %s, elapsed_ms = %s,
                                cleanup_status = %s, base_document_count = %s, base_documents_verified = %s,
                                recovered_documents_verified = %s
                            WHERE id = %s
                            """,
                            (
                                outcome,
                                error_category if outcome != "passed" else None,
                                finished_at,
                                elapsed_ms,
                                cleanup_status,
                                int(before_counts["total_documents"]) if before_counts else None,
                                int(before_counts["verified_documents"]) if before_counts else None,
                                int(after_counts["verified_documents"])
                                if after_counts and after_counts.get("verified_documents") is not None
                                else None,
                                reconstruction_id,
                            ),
                        )
                        for record in repair_records:
                            download_record = download_records.get(str(record["invoice_id"]), {})
                            conn.execute(
                                """
                                UPDATE reconstruction_files
                                SET verified = %s, downloaded = %s, download_status = %s,
                                    downloaded_size = %s, downloaded_sha256 = %s
                                WHERE reconstruction_id = %s AND invoice_id = %s
                                """,
                                (
                                    True,
                                    bool(download_record.get("downloaded")),
                                    download_record.get("download_status"),
                                    download_record.get("downloaded_size"),
                                    download_record.get("downloaded_sha256"),
                                    reconstruction_id,
                                    str(record["invoice_id"]),
                                ),
                            )
                    if (
                        outcome == "passed"
                        and proof_storage_rel
                        and proof_invoice_id
                        and proof_filename
                        and proof_bytes
                    ):
                        conn.execute(
                            """
                            INSERT INTO proofs (
                                run_id, attempt_id, snapshot_id, invoice_id, filename, storage_path,
                                byte_size, sha256, captured_at, expired
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, false)
                            ON CONFLICT (run_id) DO NOTHING
                            """,
                            (
                                str(run_id),
                                str(attempt_id),
                                str(snapshot_id),
                                proof_invoice_id,
                                proof_filename,
                                proof_storage_rel,
                                len(proof_bytes),
                                sha256_bytes(proof_bytes),
                                finished_at,
                            ),
                        )
                        append_event(
                            conn,
                            run_id,
                            "controller",
                            "proof_captured",
                            f"Captured verified repaired synthetic invoice PDF for {base_label} after reconstruction "
                            "teardown; awaiting finish verdict.",
                            self.redactor,
                            attempt_id=attempt_id,
                            at=finished_at,
                        )
                    if outcome == "passed":
                        kind = "reconstruction_passed"
                        detail = (
                            f"Reconstruction attempt {sequence} on base {base_label} passed every check with "
                            f"{len(repair_records)} repaired file(s) in {elapsed_ms} ms; cleanup ok."
                        )
                    elif outcome == "failed":
                        kind = "reconstruction_failed"
                        detail = (
                            f"Reconstruction attempt {sequence} on base {base_label} failed deterministic checks "
                            f"({error_category}) in {elapsed_ms} ms; cleanup ok."
                        )
                    else:
                        cleanup_note = "cleanup failed and is blocked" if cleanup_status == "failed" else "cleanup ok"
                        kind = "reconstruction_infra_error"
                        detail = (
                            f"Reconstruction attempt {sequence} on base {base_label} recorded infrastructure error "
                            f"({error_category}) in {elapsed_ms} ms; {cleanup_note}."
                        )
                    append_event(
                        conn,
                        run_id,
                        "controller",
                        kind,
                        detail,
                        self.redactor,
                        attempt_id=attempt_id,
                        at=finished_at,
                    )
                    append_action(
                        conn,
                        run_id,
                        "controller",
                        "reconstruction_result",
                        {
                            "reconstruction_id": reconstruction_id,
                            "attempt_id": str(attempt_id),
                            "sequence": sequence,
                            "base_snapshot_id": str(snapshot_id),
                            "base_label": base_label,
                            "outcome": outcome,
                            "error_category": error_category if outcome != "passed" else None,
                            "cleanup_status": cleanup_status,
                            "elapsed_ms": elapsed_ms,
                            "repaired_invoice_ids": [str(r["invoice_id"]) for r in repair_records],
                            "before_counts": before_counts,
                            "after_counts": after_counts,
                        },
                        self.redactor,
                        at=finished_at,
                    )
            except Exception:
                logger.error("Could not persist final reconstruction state for attempt %s", str(attempt_id)[:8])
            finally:
                shutil.rmtree(attempt_dir, ignore_errors=True)


class AttemptWorkerPool:
    """Single bounded in-process worker; the database enforces one active drill."""

    def __init__(self, executor: AttemptExecutor):
        self.executor = executor
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clawback-worker")
        self._lock = threading.Lock()
        self._pending: set[str] = set()
        self._closed = False

    def submit(self, run_id: UUID, attempt_id: UUID) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("worker pool is closed")
            self._pending.add(str(attempt_id))
        self._pool.submit(self._run, run_id, attempt_id)

    def _run(self, run_id: UUID, attempt_id: UUID) -> None:
        try:
            self.executor.execute(run_id, attempt_id)
        finally:
            with self._lock:
                self._pending.discard(str(attempt_id))

    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            self._closed = True
        self._pool.shutdown(wait=wait, cancel_futures=False)
