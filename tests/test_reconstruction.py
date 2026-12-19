"""Blind reconstruction validation, evidence-bound mappings, incomplete verdicts and cleanup."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from conftest import (
    RuntimeController,
    api_error,
    challenge_doc,
    challenge_snapshot_id,
    create_challenge,
    executor_for,
    finish,
    make_controller,
    probe_donor,
    reconstruct_and_execute,
    request_attempt,
    start_challenge_run,
)

from clawback.challenge import load_clean_inventory
from clawback.config import Settings
from clawback.contracts import (
    CreateProbeRequest,
    CreateReconstructionRequest,
    FinishRunRequest,
    MappingEntry,
)
from clawback.fixtures import replace_pdf_bytes
from clawback.runs import RunService
from clawback.store import Database, sha256_bytes, sha256_file, utcnow

CUSTOM_MISSING_0001 = [
    {"day_index": 0, "document": "INV-2026-0001", "fault_type": "missing_document"}
]


def _service(settings: Settings, database: Database, controller: RuntimeController) -> tuple[RunService, Any]:
    service = RunService(settings, database, runtime_factory=controller)
    return service, executor_for(settings, database, controller)


def _source_fingerprint(settings: Settings) -> dict[str, str]:
    result: dict[str, str] = {}
    for root in (settings.fixtures_dir / "clean", settings.manifests_dir / "clean"):
        for path in sorted(root.rglob("*")):
            if path.is_file():
                result[path.relative_to(settings.state_dir).as_posix()] = sha256_file(path)
    return result


def _doc_path(settings: Settings, run_id: UUID, day_index: int, filename: str) -> Path:
    return settings.challenges_dir / str(run_id) / "fixtures" / f"day-{day_index:02d}" / "documents" / filename


def _run_copy(settings: Settings, run_id: UUID) -> Path:
    return settings.challenges_dir / str(run_id)


def test_wrong_version_rejected(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    challenge = create_challenge(service, faults=CUSTOM_MISSING_0001, key="wrongver-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="wrongver-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    invoice_id = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "wrongver-attempt-01")
    assert attempt["outcome"] == "failed" and attempt["database_valid"] is True

    donor_file = _doc_path(seeded_settings, run_id, 1, "INV-2026-0001.pdf")
    donor_file.write_bytes(replace_pdf_bytes(donor_file.read_bytes()))
    probe = probe_donor(service, run_id, day0, day1, invoice_id, key="wrongver-probe-01")
    assert probe["outcome"] in ("document_digest_mismatch", "document_size_mismatch")
    assert probe["outcome"] != "valid"
    assert probe["observed_sha256"] != probe["expected_sha256"]
    error = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="wrongver-reconstruct-01",
        ),
    )
    assert error.status_code == 409
    assert error.code == "probe_invalid"
    detail_after = service.get_run_detail(run_id)
    assert detail_after["reconstructions"] == []
    assert len(detail_after["attempts"]) == 1


def test_cross_run_and_duplicate_mapping_rejected(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    first = create_challenge(service, faults=CUSTOM_MISSING_0001, key="crossrun-ch-0001")
    run_one, _started = start_challenge_run(service, first["id"], key="crossrun-run-0001")
    detail = service.get_run_detail(run_one)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    invoice_id = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    attempt = request_attempt(service, executor, run_one, day0, "newest_first", "crossrun-attempt-01")
    assert attempt["outcome"] == "failed" and attempt["database_valid"] is True
    valid_probe = probe_donor(service, run_one, day0, day1, invoice_id, key="crossrun-probe-01")
    assert valid_probe["outcome"] == "valid"
    first_probe_id = valid_probe["id"]

    duplicate_entries = [
        MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(day1)),
        MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(day1)),
    ]
    duplicate_error = api_error(
        service.create_reconstruction,
        run_one,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=duplicate_entries,
            reason_code="repair_missing_document",
            operation_key="crossrun-reconstruct-dup",
        ),
    )
    assert duplicate_error.status_code == 409
    assert duplicate_error.code == "duplicate_mapping"
    assert service.get_run_detail(run_one)["reconstructions"] == []
    assert len(service.get_run_detail(run_one)["attempts"]) == 1

    body = finish(service, run_one, key="crossrun-finish-01")
    assert body["status"] == "incomplete"

    second = create_challenge(service, faults=CUSTOM_MISSING_0001, key="crossrun-ch-0002")
    run_two, _started_two = start_challenge_run(service, second["id"], key="crossrun-run-0002")
    detail_two = service.get_run_detail(run_two)
    assert detail_two["probes"] == []
    day0_two = challenge_snapshot_id(detail_two, 0)
    day1_two = challenge_snapshot_id(detail_two, 1)
    invoice_two = str(challenge_doc(detail_two, 0, "INV-2026-0001")["invoice_id"])
    attempt_two = request_attempt(service, executor, run_two, day0_two, "newest_first", "crossrun-attempt-02")
    assert attempt_two["outcome"] == "failed" and attempt_two["database_valid"] is True
    cross_run_error = api_error(
        service.create_reconstruction,
        run_two,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0_two),
            mapping=[MappingEntry(invoice_id=UUID(invoice_two), donor_snapshot_id=UUID(day1_two))],
            reason_code="repair_missing_document",
            operation_key="crossrun-reconstruct-02",
        ),
    )
    assert cross_run_error.status_code == 409
    assert cross_run_error.code == "probe_required"
    assert first_probe_id not in {p["id"] for p in service.get_run_detail(run_two)["probes"]}


def test_symlink_escape_rejected(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    challenge = create_challenge(service, faults=CUSTOM_MISSING_0001, key="symlink-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="symlink-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    invoice_id = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "symlink-attempt-01")
    assert attempt["outcome"] == "failed" and attempt["database_valid"] is True

    donor_file = _doc_path(seeded_settings, run_id, 1, "INV-2026-0001.pdf")
    outside = seeded_settings.manifests_dir / "clean" / "day-00" / f"{UUID(day0)}.json"
    donor_file.unlink()
    os.symlink(str(outside), str(donor_file))
    error = api_error(
        service.create_probe,
        run_id,
        CreateProbeRequest(
            base_snapshot_id=UUID(day0),
            donor_snapshot_id=UUID(day1),
            invoice_id=UUID(invoice_id),
            reason_code="locate_donor_copy",
            operation_key="symlink-probe-01",
        ),
    )
    assert error.status_code == 409
    assert error.code == "unsafe_donor_document"
    detail_after = service.get_run_detail(run_id)
    assert detail_after["probes"] == []
    assert detail_after["reconstructions"] == []


def test_tamper_after_probe_rejected(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    challenge = create_challenge(service, faults=CUSTOM_MISSING_0001, key="tamper-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="tamper-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    invoice_id = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "tamper-attempt-01")
    assert attempt["outcome"] == "failed" and attempt["database_valid"] is True
    probe = probe_donor(service, run_id, day0, day1, invoice_id, key="tamper-probe-01")
    assert probe["outcome"] == "valid"
    donor_file = _doc_path(seeded_settings, run_id, 1, "INV-2026-0001.pdf")
    donor_file.write_bytes(replace_pdf_bytes(donor_file.read_bytes()))
    error = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="tamper-reconstruct-01",
        ),
    )
    assert error.status_code == 409
    assert error.code == "stale_probe_evidence"
    detail_after = service.get_run_detail(run_id)
    assert detail_after["reconstructions"] == []
    assert len(detail_after["attempts"]) == 1


def test_unprobed_mapping_rejected(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    challenge = create_challenge(service, faults=CUSTOM_MISSING_0001, key="unprobed-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="unprobed-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    invoice_one = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    invoice_unique = str(challenge_doc(detail, 0, "INV-2026-0008")["invoice_id"])
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "unprobed-attempt-01")
    assert attempt["outcome"] == "failed" and attempt["database_valid"] is True

    no_probe = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(invoice_one), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="unprobed-reconstruct-01",
        ),
    )
    assert no_probe.status_code == 409
    assert no_probe.code == "probe_required"

    missing_probe = probe_donor(service, run_id, day0, day1, invoice_unique, key="unprobed-probe-01")
    assert missing_probe["outcome"] == "missing"
    invalid_probe = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(invoice_unique), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="unprobed-reconstruct-02",
        ),
    )
    assert invalid_probe.status_code == 409
    assert invalid_probe.code == "probe_invalid"
    assert service.get_run_detail(run_id)["reconstructions"] == []


def test_no_success_without_all_downloads(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    challenge = create_challenge(service, faults=CUSTOM_MISSING_0001, key="downloads-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="downloads-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    invoice_id = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "downloads-attempt-01")
    assert attempt["outcome"] == "failed" and attempt["database_valid"] is True
    probe = probe_donor(service, run_id, day0, day1, invoice_id, key="downloads-probe-01")
    assert probe["outcome"] == "valid"

    controller.probe_deny_invoices.add(invoice_id)
    reconstruct_and_execute(
        service,
        executor,
        run_id,
        day0,
        [(invoice_id, day1)],
        key="downloads-reconstruct-01",
    )
    detail_after = service.get_run_detail(run_id)
    reconstruction = detail_after["reconstructions"][0]
    assert reconstruction["outcome"] == "failed"
    assert reconstruction["cleanup_status"] == "ok"
    recon_attempt = next(a for a in detail_after["attempts"] if a["id"] == reconstruction["attempt_id"])
    assert recon_attempt["outcome"] == "failed"
    failed_names = {c["name"] for c in recon_attempt["checks"] if c["outcome"] == "fail"}
    assert any(name.startswith("repaired_download") for name in failed_names)
    assert detail_after["proof"] is None
    with database.session() as conn:
        proof_count = conn.execute("SELECT count(*) AS total FROM proofs").fetchone()
        assert proof_count is not None and int(proof_count["total"]) == 0

    claim_error = api_error(
        service.finish_run,
        run_id,
        FinishRunRequest(operation_key="downloads-finish-claim", claimed_status="verified"),
    )
    assert claim_error.status_code == 409
    assert claim_error.code == "unsupported_claim"
    body = finish(service, run_id, key="downloads-finish-01")
    assert body["status"] == "incomplete"
    verdict = body["verdict"]
    assert verdict["outcome"] == "incomplete"
    assert verdict["verified_snapshot"] is None
    assert verdict["reconstructed_backup_verified"] is False
    assert verdict["original_backup_verified"] is False
    assert invoice_id in (verdict["unresolved_invoice_ids"] or [])
    assert body["challenge"]["reveal"]["commitment_verified"] is True
    proof_error = api_error(service.get_proof, run_id)
    assert proof_error.status_code == 404
    assert proof_error.code == "proof_not_available"


def test_incomplete_is_not_exhaustion(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    unique_fault = [{"day_index": 0, "document": "INV-2026-0008", "fault_type": "missing_document"}]
    challenge = create_challenge(service, faults=unique_fault, key="incomplete-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="incomplete-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    day0_doc = challenge_doc(detail, 0, "INV-2026-0008")
    invoice_id = str(day0_doc["invoice_id"])
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "incomplete-attempt-01")
    assert attempt["outcome"] == "failed"
    assert attempt["error_category"] == "missing_document"
    assert attempt["database_valid"] is True
    probe = probe_donor(service, run_id, day0, day1, invoice_id, key="incomplete-probe-01")
    assert probe["outcome"] == "missing"
    mapping_error = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="incomplete-reconstruct-01",
        ),
    )
    assert mapping_error.status_code == 409
    assert mapping_error.code == "probe_invalid"

    exhausted_error = api_error(
        service.finish_run,
        run_id,
        FinishRunRequest(operation_key="incomplete-finish-exhausted", claimed_status="exhausted"),
    )
    assert exhausted_error.status_code == 409
    assert exhausted_error.code == "unsupported_claim"

    body = finish(service, run_id, key="incomplete-finish-01")
    assert body["status"] == "incomplete"
    verdict = body["verdict"]
    assert verdict["outcome"] == "incomplete"
    assert verdict["answer"] == "no"
    assert verdict["recovery_point_age_hours"] is None
    assert verdict["missing_invoice_count"] is None
    assert verdict["target_met"] is None
    assert verdict["verified_snapshot"] is None
    assert verdict["original_backup_verified"] is False
    assert verdict["reconstructed_backup_verified"] is False
    assert verdict["recovery_basis"] is None
    assert invoice_id in (verdict["unresolved_invoice_ids"] or [])
    unresolved_names = {item["filename"] for item in verdict["unresolved_documents"]}
    assert "INV-2026-0008.pdf" in unresolved_names
    assert "INCOMPLETE" in verdict["summary"]
    assert service.get_run_detail(run_id)["proof"] is None
    reveal = body["challenge"]["reveal"]
    assert reveal["commitment_verified"] is True
    comparison = reveal["comparison"]
    day0_entries = [entry for entry in comparison if int(entry["injected_fault"]["day_index"]) == 0]
    assert day0_entries and day0_entries[0]["observed"]["detected"] is True
    assert day0_entries[0]["observed"]["repaired"] is False
    assert _run_copy(seeded_settings, run_id).exists() is False

    db_damage = [{"day_index": 0, "document": "database", "fault_type": "damaged_dump"}]
    challenge_two = create_challenge(service, faults=db_damage, key="incomplete-ch-0002")
    run_two, _started_two = start_challenge_run(service, challenge_two["id"], key="incomplete-run-0002")
    detail_two = service.get_run_detail(run_two)
    day0_two = challenge_snapshot_id(detail_two, 0)
    attempt_two = request_attempt(service, executor, run_two, day0_two, "newest_first", "incomplete-attempt-02")
    assert attempt_two["outcome"] == "failed"
    assert attempt_two["error_category"] == "altered_dump"
    assert attempt_two["database_valid"] is False
    coverage_error = api_error(
        service.finish_run,
        run_two,
        FinishRunRequest(operation_key="incomplete-finish-coverage"),
    )
    assert coverage_error.status_code == 409
    assert coverage_error.code == "incomplete_evidence"


def test_older_base_reports_gap(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    faults = [{"day_index": 1, "document": "INV-2026-0001", "fault_type": "missing_document"}]
    challenge = create_challenge(service, faults=faults, key="olderbase-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="olderbase-run-0001", target_hours=24)
    detail = service.get_run_detail(run_id)
    day1 = challenge_snapshot_id(detail, 1)
    day2 = challenge_snapshot_id(detail, 2)
    invoice_one = str(challenge_doc(detail, 1, "INV-2026-0001")["invoice_id"])
    invoice_newest = str(challenge_doc(detail, 0, "INV-2026-0008")["invoice_id"])
    base_attempt = request_attempt(service, executor, run_id, day1, "newest_first", "olderbase-attempt-01")
    assert base_attempt["outcome"] == "failed"
    assert base_attempt["error_category"] == "missing_document"
    assert base_attempt["database_valid"] is True
    probe = probe_donor(service, run_id, day1, day2, invoice_one, key="olderbase-probe-01")
    assert probe["outcome"] == "valid"
    reconstruct_and_execute(
        service, executor, run_id, day1, [(invoice_one, day2)], key="olderbase-reconstruct-01"
    )
    detail_after = service.get_run_detail(run_id)
    reconstruction = detail_after["reconstructions"][0]
    assert reconstruction["outcome"] == "passed"
    assert reconstruction["before_counts"] == {"total_documents": 7, "verified_documents": 6}
    assert reconstruction["after_counts"] == {"total_documents": 7, "verified_documents": 7}
    base_inventory = next(s for s in detail_after["inventory"] if s["id"] == day1)
    assert base_inventory["verification"]["state"] == "failed"
    assert detail_after["proof"] is not None
    assert detail_after["proof"]["available"] is True
    assert detail_after["proof"]["recovery_basis"] == "reconstructed"

    body = finish(service, run_id, key="olderbase-finish-01", claim="verified")
    assert body["status"] == "verified"
    verdict = body["verdict"]
    assert verdict["outcome"] == "verified"
    assert verdict["answer"] == "yes"
    assert verdict["recovery_basis"] == "reconstructed"
    assert verdict["original_backup_verified"] is False
    assert verdict["reconstructed_backup_verified"] is True
    assert verdict["verified_snapshot"]["label"] == "day -1"
    assert verdict["verified_snapshot"]["recovery_basis"] == "reconstructed"
    assert verdict["verified_snapshot"]["source"] == "reconstructed_composite"
    assert verdict["verified_snapshot"]["original_base_outcome"] == "failed"
    assert verdict["recovery_point_age_hours"] == 24.0
    assert verdict["target_met"] is True
    assert verdict["invoices_in_reference"] == 8
    assert verdict["invoices_in_recovered"] == 7
    assert verdict["missing_invoice_count"] == 1
    assert verdict["missing_invoice_ids"] == [invoice_newest]
    recovery = verdict["recovery"]
    assert recovery["basis"] == "reconstructed"
    assert recovery["repaired_invoice_ids"] == [invoice_one]
    assert len(recovery["donors"]) == 1
    assert recovery["donors"][0]["donor_label"] == "day -2"
    assert recovery["donors"][0]["downloaded"] is True
    assert recovery["before_counts"]["verified_documents"] == 6
    assert recovery["after_counts"]["verified_documents"] == 7
    assert any(f["check"] == "document_presence:INV-2026-0001.pdf" for f in verdict["findings"])
    proof_row, proof_path = service.get_proof(run_id)
    proof_bytes = proof_path.read_bytes()
    assert proof_row["invoice_id"] == invoice_one
    assert proof_row["filename"] == "INV-2026-0001.pdf"
    assert sha256_bytes(proof_bytes) == proof_row["sha256"]
    day1_manifest_path = seeded_settings.manifests_dir / "clean" / "day-01" / f"{UUID(day1)}.json"
    day1_manifest = json.loads(day1_manifest_path.read_text(encoding="utf-8"))
    expected_doc = next(d for d in day1_manifest["documents"] if str(d["invoice_id"]) == invoice_one)
    assert proof_row["sha256"] == expected_doc["sha256"]
    assert len(proof_bytes) == expected_doc["size"]


def test_cleanup_preserves_sources(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    before = _source_fingerprint(seeded_settings)
    challenge = create_challenge(service, faults=CUSTOM_MISSING_0001, key="cleanup-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="cleanup-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    invoice_id = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    assert _run_copy(seeded_settings, run_id).is_dir()
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "cleanup-attempt-01")
    assert attempt["outcome"] == "failed" and attempt["database_valid"] is True
    probe = probe_donor(service, run_id, day0, day1, invoice_id, key="cleanup-probe-01")
    assert probe["outcome"] == "valid"
    reconstruct_and_execute(
        service, executor, run_id, day0, [(invoice_id, day1)], key="cleanup-reconstruct-01"
    )
    body = finish(service, run_id, key="cleanup-finish-01", claim="verified")
    assert body["status"] == "verified"
    assert body["verdict"]["recovery_basis"] == "reconstructed"
    assert body["verdict"]["original_backup_verified"] is False

    assert not _run_copy(seeded_settings, run_id).exists()
    assert _source_fingerprint(seeded_settings) == before
    with database.session() as conn:
        clean = load_clean_inventory(seeded_settings, conn)
    assert len(clean.snapshots) == 7
    artifacts_run_dir = seeded_settings.artifacts_dir / str(run_id)
    assert (artifacts_run_dir / "proof" / "INV-2026-0001.pdf").is_file()
    for attempt_row in service.get_run_detail(run_id)["attempts"]:
        assert not (artifacts_run_dir / str(attempt_row["id"])).exists()

    future = utcnow() + timedelta(days=seeded_settings.artifact_ttl_days + 1)
    expired = service.expire_old_artifacts(now=future)
    assert str(run_id) in expired
    proof_error = api_error(service.get_proof, run_id)
    assert proof_error.status_code == 404
    assert proof_error.code == "proof_expired"
    assert _source_fingerprint(seeded_settings) == before
    assert service.cleanup_challenge_orphans() == []
