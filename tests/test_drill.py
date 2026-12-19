"""Real Docker restoration drills plus unreachable-Docker classification."""

from __future__ import annotations

import json
import subprocess
from typing import Any
from uuid import UUID

import pytest
from conftest import (
    api_error,
    create_clean_run,
    executor_for,
    finish,
    install_fake_scenario,
    make_controller,
    request_attempt,
)

from clawback.config import Settings
from clawback.contracts import (
    CreateChallengeRequest,
    CreateProbeRequest,
    CreateReconstructionRequest,
    CreateRunRequest,
    CustomFaultInput,
    MappingEntry,
)
from clawback.fixtures import FixtureBuilder
from clawback.runs import RunService
from clawback.runtime import DockerRuntime
from clawback.store import Database, sha256_bytes
from clawback.worker import AttemptExecutor


def _docker(args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["docker", *args], capture_output=True, timeout=timeout, check=False)


def _require_docker_image(image: str) -> None:
    info = _docker(["info", "--format", "{{.ServerVersion}}"], timeout=15.0)
    if info.returncode != 0:
        pytest.skip("Docker daemon is unavailable; real drill test requires Docker.")
    inspect = _docker(["image", "inspect", image], timeout=15.0)
    if inspect.returncode != 0:
        pytest.skip(f"Container image {image} is not built; run make build before real drill tests.")


def _real_controller(settings: Settings) -> Any:
    return lambda: DockerRuntime(settings)


def _real_drill(settings: Settings, database: Database) -> tuple[RunService, AttemptExecutor]:
    service = RunService(settings, database, runtime_factory=_real_controller(settings))
    executor = AttemptExecutor(settings, database, runtime_factory=_real_controller(settings))
    return service, executor


def _leftovers(run_id: str) -> dict[str, list[str]]:
    filters = ["--filter", "label=clawback.project=clawback", "--filter", f"label=clawback.run={run_id}"]
    containers = [x for x in _docker(["ps", "-aq", *filters]).stdout.decode().split() if x]
    networks = [x for x in _docker(["network", "ls", "-q", *filters]).stdout.decode().split() if x]
    volumes = [x for x in _docker(["volume", "ls", "-q", *filters]).stdout.decode().split() if x]
    return {"containers": containers, "networks": networks, "volumes": volumes}


def _manifest_for(settings: Settings, scenario: str, snapshot_id: str, day_index: int) -> dict:
    path = settings.manifests_dir / scenario / f"day-{day_index:02d}" / f"{UUID(snapshot_id)}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_real_postgres_fallback_and_pdf(settings: Settings, database: Database) -> None:
    _require_docker_image("clawback-invoice-app:local")
    builder = FixtureBuilder(settings, database)
    builder.seed_scenario("standard", force=True)
    service, executor = _real_drill(settings, database)
    run_id = create_clean_run(service, scenario="standard", target_hours=24, key="drill-fallback-run-01")
    attempted: list[dict] = []
    for index in range(7):
        detail = service.get_run_detail(run_id)
        action = detail["next"]["actions"][0]
        if action["action"] != "attempt":
            break
        attempted.append(
            request_attempt(
                service,
                executor,
                run_id,
                action["candidate_id"],
                action["reason_codes"][0],
                f"drill-fallback-attempt-{index:02d}",
            )
        )
    assert [a["outcome"] for a in attempted] == ["failed", "failed", "passed"]
    assert attempted[0]["error_category"] == "missing_document"
    assert attempted[1]["error_category"] == "document_digest_mismatch"
    assert attempted[2]["error_category"] is None
    assert attempted[2]["cleanup_status"] == "ok"
    first_fail = next(c for c in attempted[0]["checks"] if c["outcome"] == "fail")
    second_fail = next(c for c in attempted[1]["checks"] if c["outcome"] == "fail")
    assert first_fail["name"].startswith("document_presence:")
    assert second_fail["name"].startswith("document_digest:")
    for _attempt in attempted:
        assert _leftovers(str(run_id)) == {"containers": [], "networks": [], "volumes": []}
    body = finish(service, run_id, key="drill-fallback-finish-01", claim="verified")
    verdict = body["verdict"]
    assert body["status"] == "verified"
    assert verdict["answer"] == "yes"
    assert verdict["verified_snapshot"]["label"] == "day -2"
    assert verdict["recovery_point_age_hours"] == 48.0
    assert verdict["target_met"] is False
    assert verdict["beyond_target_hours"] == 24.0
    assert verdict["missing_invoice_count"] == 2
    detail = service.get_run_detail(run_id)
    failed_snapshot = detail["inventory"][2]
    assert failed_snapshot["label"] == "day -2"
    verified_id = failed_snapshot["id"]
    manifest = _manifest_for(settings, "standard", verified_id, 2)
    known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == manifest["known_invoice_id"])
    proof_row, proof_path = service.get_proof(run_id)
    proof_bytes = proof_path.read_bytes()
    assert proof_bytes.startswith(b"%PDF-1.4")
    assert len(proof_bytes) == known_doc["size"]
    assert proof_row["sha256"] == known_doc["sha256"]
    assert proof_row["filename"] == known_doc["filename"]
    assert _leftovers(str(run_id)) == {"containers": [], "networks": [], "volumes": []}


def test_clean_first_attempt(settings: Settings, database: Database) -> None:
    _require_docker_image("clawback-invoice-app:local")
    builder = FixtureBuilder(settings, database)
    builder.seed_scenario("clean", force=True)
    service, executor = _real_drill(settings, database)
    run_id = create_clean_run(service, scenario="clean", target_hours=24, key="drill-clean-run-01")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "drill-clean-attempt-01")
    assert attempt["outcome"] == "passed"
    assert attempt["error_category"] is None
    assert attempt["cleanup_status"] == "ok"
    assert all(c["outcome"] == "pass" for c in attempt["checks"])
    after = service.get_run_detail(run_id)
    assert len(after["attempts"]) == 1
    assert after["next"]["actions"][0]["action"] == "finish"
    body = finish(service, run_id, key="drill-clean-finish-01", claim="verified")
    verdict = body["verdict"]
    assert body["status"] == "verified"
    assert verdict["target_met"] is True
    assert verdict["recovery_point_age_hours"] == 0.0
    assert verdict["beyond_target_hours"] == 0.0
    assert verdict["missing_invoice_count"] == 0
    manifest = _manifest_for(settings, "clean", day0, 0)
    known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == manifest["known_invoice_id"])
    _proof_row, proof_path = service.get_proof(run_id)
    assert (
        proof_path.read_bytes()
        == (
            settings.fixtures_dir / "clean" / "day-00" / f"{UUID(day0)}" / "documents" / known_doc["filename"]
        ).read_bytes()
    )
    assert _leftovers(str(run_id)) == {"containers": [], "networks": [], "volumes": []}


def test_no_recoverable_snapshot(settings: Settings, database: Database) -> None:
    _require_docker_image("clawback-invoice-app:local")
    builder = FixtureBuilder(settings, database)
    builder.seed_scenario("exhausted", force=True)
    service, executor = _real_drill(settings, database)
    run_id = create_clean_run(service, scenario="exhausted", target_hours=24, key="drill-exhausted-run-01")
    outcomes: list[dict] = []
    for index in range(7):
        detail = service.get_run_detail(run_id)
        action = detail["next"]["actions"][0]
        if action["action"] != "attempt":
            break
        outcomes.append(
            request_attempt(
                service,
                executor,
                run_id,
                action["candidate_id"],
                action["reason_codes"][0],
                f"drill-exhausted-attempt-{index:02d}",
            )
        )
    assert len(outcomes) == 7
    assert all(a["outcome"] == "failed" for a in outcomes)
    assert len({a["error_category"] for a in outcomes}) >= 2
    detail = service.get_run_detail(run_id)
    assert detail["next"]["actions"][0]["action"] == "finish"
    body = finish(service, run_id, key="drill-exhausted-finish-01")
    verdict = body["verdict"]
    assert body["status"] == "exhausted"
    assert verdict["answer"] == "no"
    assert verdict["verified_snapshot"] is None
    assert verdict["recovery_point_age_hours"] is None
    assert verdict["missing_invoice_count"] is None
    assert verdict["target_met"] is None
    assert _leftovers(str(run_id)) == {"containers": [], "networks": [], "volumes": []}


def test_docker_unavailable_is_inconclusive(settings: Settings, database: Database) -> None:
    install_fake_scenario(settings, database, "clean")
    controller = make_controller(settings)
    controller.fail_mode = "docker_unavailable"
    service = RunService(settings, database, runtime_factory=controller)
    executor = executor_for(settings, database, controller)
    run_id = create_clean_run(service, scenario="clean", key="drill-nodocker-run-01")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    first = request_attempt(service, executor, run_id, day0, "newest_first", "drill-nodocker-attempt-01")
    assert first["outcome"] == "infra_error"
    assert first["error_category"] == "infra_unavailable"
    assert first["cleanup_status"] == "ok"
    second = request_attempt(service, executor, run_id, day0, "retry_infra_error", "drill-nodocker-attempt-02")
    assert second["outcome"] == "infra_error"
    assert second["retry"] == 1
    body = finish(service, run_id, key="drill-nodocker-finish-01")
    verdict = body["verdict"]
    assert body["status"] == "inconclusive"
    assert verdict["outcome"] == "inconclusive"
    assert verdict["answer"] == "unknown"
    assert verdict["recovery_point_age_hours"] is None
    assert verdict["missing_invoice_count"] is None
    assert verdict["measured"]["data_failures"] == 0
    failing = [c for c in second["checks"] if c["outcome"] == "fail"]
    assert failing and all(c["recommended_action"] for c in failing)


def _real_challenge_run(
    settings: Settings,
    database: Database,
    *,
    faults: list[dict[str, Any]] | None = None,
    seed: str | None = None,
    challenge_key: str,
    run_key: str,
) -> tuple[RunService, AttemptExecutor, UUID, str, dict[str, Any]]:
    service, executor = _real_drill(settings, database)
    if faults is None:
        request = CreateChallengeRequest(mode="random", seed=seed, operation_key=challenge_key)
    else:
        request = CreateChallengeRequest(
            mode="custom",
            faults=[CustomFaultInput(**item) for item in faults],
            operation_key=challenge_key,
        )
    status, body, _created = service.create_challenge(request)
    assert status == 201
    challenge_id = str(body["challenge"]["id"])
    run_status, run_body, _created_run = service.create_run(
        CreateRunRequest(challenge_id=UUID(challenge_id), target_hours=24, operation_key=run_key)
    )
    assert run_status == 201
    return service, executor, UUID(run_body["run"]["id"]), challenge_id, run_body


def test_real_blind_reconstruction_with_two_donors(settings: Settings, database: Database) -> None:
    _require_docker_image("clawback-invoice-app:local")
    builder = FixtureBuilder(settings, database)
    builder.seed_scenario("clean", force=True)
    service, executor, run_id, _challenge_id, run_body = _real_challenge_run(
        settings,
        database,
        seed="real-two-donor-001",
        challenge_key="real-ch-op-0001",
        run_key="real-ch-run-0001",
    )
    detail = run_body
    day0 = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["id"]
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "real-ch-attempt-0001")
    assert attempt["outcome"] == "failed"
    assert attempt["database_valid"] is True
    assert attempt["cleanup_status"] == "ok"
    failed_names = sorted(
        {
            str(check["name"]).split(":", 1)[1]
            for check in attempt["checks"]
            if check["outcome"] == "fail"
            and str(check["name"]).startswith(("document_presence:", "document_digest:", "document_size:"))
        }
    )
    assert len(failed_names) == 2
    day0_docs = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["documents"]
    mapping: list[MappingEntry] = []
    donor_days: list[str] = []
    for filename in failed_names:
        invoice_id = next(str(d["invoice_id"]) for d in day0_docs if str(d["filename"]) == filename)
        donor_found: str | None = None
        for day_index in range(1, 7):
            donor_id = next(str(s["id"]) for s in detail["inventory"] if int(s["day_index"]) == day_index)
            probe_status, probe_body, _created = service.create_probe(
                run_id,
                CreateProbeRequest(
                    base_snapshot_id=UUID(day0),
                    donor_snapshot_id=UUID(donor_id),
                    invoice_id=UUID(invoice_id),
                    reason_code="locate_donor_copy",
                    operation_key=f"real-ch-probe-{day_index}-{invoice_id[:8]}",
                ),
            )
            assert probe_status == 201
            if probe_body["probe"]["outcome"] == "valid":
                donor_found = donor_id
                donor_days.append(str(day_index))
                break
        assert donor_found is not None
        mapping.append(MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(donor_found)))
    assert len(set(donor_days)) == 2

    recon_status, recon_body, _created_recon, attempt_id = service.create_reconstruction(
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=mapping,
            reason_code="repair_missing_document",
            operation_key="real-ch-recon-0001",
        ),
    )
    assert recon_status == 202 and attempt_id is not None
    executor.execute(run_id, attempt_id)
    detail_after = service.get_run_detail(run_id)
    reconstruction = detail_after["reconstructions"][0]
    assert reconstruction["outcome"] == "passed", reconstruction
    assert reconstruction["cleanup_status"] == "ok"
    recon_attempt = next(a for a in detail_after["attempts"] if a["id"] == reconstruction["attempt_id"])
    assert recon_attempt["outcome"] == "passed"
    assert detail_after["proof"] is not None
    assert detail_after["proof"]["available"] is True
    assert detail_after["proof"]["recovery_basis"] == "reconstructed"
    proof_row, proof_path = service.get_proof(run_id)
    proof_bytes = proof_path.read_bytes()
    manifest_path = settings.manifests_dir / "clean" / "day-00" / f"{UUID(day0)}.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    proof_doc = next(d for d in manifest["documents"] if str(d["invoice_id"]) == proof_row["invoice_id"])
    assert proof_row["sha256"] == proof_doc["sha256"]
    assert sha256_bytes(proof_bytes) == proof_doc["sha256"]
    assert len(proof_bytes) == proof_doc["size"]

    body = finish(service, run_id, key="real-ch-finish-0001", claim="verified")
    assert body["status"] == "verified"
    verdict = body["verdict"]
    assert verdict["outcome"] == "verified"
    assert verdict["recovery_basis"] == "reconstructed"
    assert verdict["original_backup_verified"] is False
    assert verdict["reconstructed_backup_verified"] is True
    assert verdict["missing_invoice_count"] == 0
    assert verdict["verified_snapshot"]["label"] == "day 0"
    assert len(verdict["recovery"]["donors"]) == 2
    assert len({d["donor_label"] for d in verdict["recovery"]["donors"]}) == 2
    assert detail_after["inventory"][0]["verification"]["state"] == "failed"
    reveal = body["challenge"]["reveal"]
    assert reveal["commitment_verified"] is True
    day0_entries = [entry for entry in reveal["comparison"] if int(entry["injected_fault"]["day_index"]) == 0]
    assert len(day0_entries) == 2
    assert all(entry["observed"]["detected"] and entry["observed"]["repaired"] for entry in day0_entries)
    assert _leftovers(str(run_id)) == {"containers": [], "networks": [], "volumes": []}
    assert not (settings.challenges_dir / str(run_id)).exists()


def test_real_unique_pdf_unrecoverable(settings: Settings, database: Database) -> None:
    _require_docker_image("clawback-invoice-app:local")
    builder = FixtureBuilder(settings, database)
    builder.seed_scenario("clean", force=True)
    faults = [{"day_index": 0, "document": "INV-2026-0008", "fault_type": "missing_document"}]
    service, executor, run_id, _challenge_id, run_body = _real_challenge_run(
        settings,
        database,
        faults=faults,
        challenge_key="real-unique-ch-0001",
        run_key="real-unique-run-0001",
    )
    detail = run_body
    day0 = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["id"]
    day1 = next(s for s in detail["inventory"] if int(s["day_index"]) == 1)["id"]
    day0_docs = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["documents"]
    invoice_id = next(str(d["invoice_id"]) for d in day0_docs if str(d["invoice_number"]) == "INV-2026-0008")
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "real-unique-attempt-01")
    assert attempt["outcome"] == "failed"
    assert attempt["error_category"] == "missing_document"
    assert attempt["database_valid"] is True
    assert attempt["cleanup_status"] == "ok"
    probe_status, probe_body, _created = service.create_probe(
        run_id,
        CreateProbeRequest(
            base_snapshot_id=UUID(day0),
            donor_snapshot_id=UUID(day1),
            invoice_id=UUID(invoice_id),
            reason_code="locate_donor_copy",
            operation_key="real-unique-probe-01",
        ),
    )
    assert probe_status == 201
    assert probe_body["probe"]["outcome"] == "missing"
    mapping_error = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="real-unique-reconstruct-01",
        ),
    )
    assert mapping_error.status_code == 409
    assert mapping_error.code == "probe_invalid"
    body = finish(service, run_id, key="real-unique-finish-01")
    assert body["status"] == "incomplete"
    verdict = body["verdict"]
    assert verdict["outcome"] == "incomplete"
    assert verdict["answer"] == "no"
    assert verdict["verified_snapshot"] is None
    assert verdict["recovery_point_age_hours"] is None
    assert verdict["missing_invoice_count"] is None
    assert invoice_id in (verdict["unresolved_invoice_ids"] or [])
    assert any(item["filename"] == "INV-2026-0008.pdf" for item in verdict["unresolved_documents"])
    assert service.get_run_detail(run_id)["proof"] is None
    reveal = body["challenge"]["reveal"]
    assert reveal["commitment_verified"] is True
    entry = next(item for item in reveal["comparison"] if int(item["injected_fault"]["day_index"]) == 0)
    assert entry["observed"]["detected"] is True
    assert entry["observed"]["repaired"] is False
    assert _leftovers(str(run_id)) == {"containers": [], "networks": [], "volumes": []}
    assert not (settings.challenges_dir / str(run_id)).exists()


def test_real_broken_database_requires_older_base(settings: Settings, database: Database) -> None:
    _require_docker_image("clawback-invoice-app:local")
    builder = FixtureBuilder(settings, database)
    builder.seed_scenario("clean", force=True)
    faults = [{"day_index": 0, "document": "database", "fault_type": "damaged_dump"}]
    service, executor, run_id, _challenge_id, run_body = _real_challenge_run(
        settings,
        database,
        faults=faults,
        challenge_key="real-dbdamage-ch-0001",
        run_key="real-dbdamage-run-0001",
    )
    detail = run_body
    day0 = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["id"]
    day1 = next(s for s in detail["inventory"] if int(s["day_index"]) == 1)["id"]
    day0_docs = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["documents"]
    newest_invoice = next(str(d["invoice_id"]) for d in day0_docs if str(d["invoice_number"]) == "INV-2026-0008")
    failed_base = request_attempt(service, executor, run_id, day0, "newest_first", "real-dbdamage-attempt-01")
    assert failed_base["outcome"] == "failed"
    assert failed_base["error_category"] == "altered_dump"
    assert failed_base["database_valid"] is False
    assert failed_base["cleanup_status"] == "ok"
    recon_error = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(newest_invoice), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="real-dbdamage-reconstruct-01",
        ),
    )
    assert recon_error.status_code == 409
    assert recon_error.code == "base_database_invalid"
    older_attempt = request_attempt(service, executor, run_id, day1, "previous_failed", "real-dbdamage-attempt-02")
    assert older_attempt["outcome"] == "passed"
    assert older_attempt["cleanup_status"] == "ok"
    assert older_attempt["database_valid"] is True
    detail_after = service.get_run_detail(run_id)
    assert detail_after["proof"] is not None
    assert detail_after["proof"]["available"] is True
    assert detail_after["proof"]["recovery_basis"] == "original"
    body = finish(service, run_id, key="real-dbdamage-finish-01", claim="verified")
    assert body["status"] == "verified"
    verdict = body["verdict"]
    assert verdict["recovery_basis"] == "original"
    assert verdict["original_backup_verified"] is True
    assert verdict["reconstructed_backup_verified"] is False
    assert verdict["verified_snapshot"]["label"] == "day -1"
    assert verdict["recovery_point_age_hours"] == 24.0
    assert verdict["target_met"] is True
    assert verdict["invoices_in_reference"] == 8
    assert verdict["invoices_in_recovered"] == 7
    assert verdict["missing_invoice_count"] == 1
    assert verdict["missing_invoice_ids"] == [newest_invoice]
    base_state = next(s for s in detail_after["inventory"] if s["id"] == day0)["verification"]["state"]
    assert base_state == "failed"
    proof_row, proof_path = service.get_proof(run_id)
    manifest_path = settings.manifests_dir / "clean" / "day-01" / f"{UUID(day1)}.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    proof_doc = next(d for d in manifest["documents"] if str(d["invoice_id"]) == proof_row["invoice_id"])
    assert sha256_bytes(proof_path.read_bytes()) == proof_doc["sha256"]
    assert _leftovers(str(run_id)) == {"containers": [], "networks": [], "volumes": []}
    assert not (settings.challenges_dir / str(run_id)).exists()
