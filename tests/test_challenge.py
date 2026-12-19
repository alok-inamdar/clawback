"""Blind challenge sealing, feasibility, hidden-map boundaries, choices, bounds and migration."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
from conftest import (
    TEST_TOKEN,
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
    run_clean_verified,
    start_challenge_run,
)
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

import clawback.cli as cli
import clawback.runs as runs_module
from clawback.challenge import verify_commitment
from clawback.config import Settings
from clawback.contracts import (
    CreateAttemptRequest,
    CreateProbeRequest,
    CreateReconstructionRequest,
    FinishRunRequest,
    MappingEntry,
)
from clawback.runs import RunService
from clawback.store import Database, sha256_file

AUTH = {"X-Clawback-Token": TEST_TOKEN}


def _service(settings: Settings, database: Database, controller: RuntimeController) -> tuple[RunService, Any]:
    service = RunService(settings, database, runtime_factory=controller)
    return service, executor_for(settings, database, controller)


def _copy_fingerprint(settings: Settings, run_id: UUID) -> dict[str, str]:
    root = settings.challenges_dir / str(run_id)
    fingerprint: dict[str, str] = {}
    for manifest_path in sorted((root / "manifests").rglob("*.json")):
        rel = manifest_path.relative_to(root).as_posix()
        fingerprint[rel] = sha256_file(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        day_dir = manifest_path.parent.name
        docs_dir = root / "fixtures" / day_dir / "documents"
        for doc in manifest["documents"]:
            path = docs_dir / doc["filename"]
            key = f"docs/{day_dir}/{doc['filename']}"
            fingerprint[key] = sha256_file(path) if path.is_file() else "MISSING"
        dump_path = root / "fixtures" / day_dir / "dump.pgcustom"
        fingerprint[f"dump/{day_dir}"] = sha256_file(dump_path)
    return fingerprint


def _clean_manifest_documents(settings: Settings, database: Database) -> dict[int, dict[str, tuple[str, int, str]]]:
    with database.session() as conn:
        rows = conn.execute(
            "SELECT day_index, manifest_path FROM snapshots WHERE scenario = 'clean' ORDER BY day_index ASC"
        ).fetchall()
    manifests: dict[int, dict[str, tuple[str, int, str]]] = {}
    for row in rows:
        manifest = json.loads((settings.state_dir / str(row["manifest_path"])).read_text(encoding="utf-8"))
        manifests[int(row["day_index"])] = {
            str(doc["invoice_id"]): (str(doc["filename"]), int(doc["size"]), str(doc["sha256"]))
            for doc in manifest["documents"]
        }
    assert sorted(manifests) == list(range(7))
    return manifests


def test_seed_replays_damage(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, _executor = _service(seeded_settings, database, controller)
    first = create_challenge(service, seed="replay-seed-0001", key="replay-ch-op-0001")
    second = create_challenge(service, seed="replay-seed-0001", key="replay-ch-op-0002")
    different = create_challenge(service, seed="replay-seed-0002", key="replay-ch-op-0003")
    assert first["commitment"] == second["commitment"]
    assert first["commitment"] != different["commitment"]
    assert first["id"] != second["id"]

    manifests = _clean_manifest_documents(seeded_settings, database)
    day0_documents = manifests[0]
    unique_day0_ids = {
        invoice_id
        for invoice_id in day0_documents
        if all(invoice_id not in manifests[day] for day in range(1, 7))
    }
    full_shared_ids = {
        invoice_id
        for invoice_id, identity in day0_documents.items()
        if all(manifests[day].get(invoice_id) == identity for day in range(1, 7))
    }
    assert unique_day0_ids
    assert full_shared_ids

    run_one, _body_one = start_challenge_run(service, first["id"], key="replay-run-key-0001")
    fingerprint_one = _copy_fingerprint(seeded_settings, run_one)
    assert len(fingerprint_one) > 0
    for day in range(7):
        assert any(
            fingerprint_one[f"docs/day-{day:02d}/{filename}"] != sha
            for filename, _size, sha in manifests[day].values()
        ), "every snapshot copy day must differ from pristine clean fixtures"

    interrupted = service.reconcile_on_startup()
    assert str(run_one) in interrupted["interrupted_run_ids"]
    assert not (seeded_settings.challenges_dir / str(run_one)).exists()

    run_two, _body_two = start_challenge_run(service, second["id"], key="replay-run-key-0002")
    fingerprint_two = _copy_fingerprint(seeded_settings, run_two)
    assert fingerprint_two == fingerprint_one

    observed_pairs: set[frozenset[str]] = set()
    observed_variable_target = False
    for index in range(20):
        created = create_challenge(
            service,
            seed=f"variation-seed-{index:03d}",
            key=f"variation-ch-op-{index:03d}",
        )
        with database.session() as conn:
            row = conn.execute(
                "SELECT sealed_plan FROM challenges WHERE id = %s", (created["id"],)
            ).fetchone()
        assert row is not None
        faults = list(dict(row["sealed_plan"])["faults"])
        by_day: dict[int, list[dict[str, Any]]] = {day: [] for day in range(7)}
        for fault in faults:
            day = int(fault["day_index"])
            invoice_id = str(fault["invoice_id"])
            filename = str(fault["filename"])
            assert str(fault["fault_type"]) in ("missing_document", "altered_document")
            assert filename == manifests[day][invoice_id][0]
            by_day[day].append(fault)
        assert all(by_day.values()), "every snapshot day must be damaged"
        assert len(by_day[0]) == 2
        day0_targets = {str(fault["invoice_id"]) for fault in by_day[0]}
        assert len(day0_targets) == 2
        assert day0_targets.isdisjoint(unique_day0_ids)
        affected = {
            day: {str(fault["invoice_id"]) for fault in by_day[day]}
            for day in range(7)
        }
        donor_sets: dict[str, set[int]] = {}
        for invoice_id in day0_targets:
            identity = day0_documents[invoice_id]
            donors = {
                day
                for day in range(1, 7)
                if manifests[day].get(invoice_id) == identity and invoice_id not in affected[day]
            }
            assert donors
            donor_sets[invoice_id] = donors
        first_target, second_target = sorted(day0_targets)
        assert donor_sets[first_target].isdisjoint(donor_sets[second_target])
        assert len(donor_sets[first_target] | donor_sets[second_target]) >= 2
        observed_pairs.add(frozenset(day0_targets))
        observed_variable_target = observed_variable_target or bool(day0_targets - full_shared_ids)
    assert len(observed_pairs) > 1, "seeded random challenges must vary damaged day-0 targets"
    assert observed_variable_target, "variable second targets not shared across all seven days must appear"


def test_seven_broken_require_two_donors(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    challenge = create_challenge(service, seed="two-donor-seed-01", key="two-donor-ch-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="two-donor-run-0001")
    detail = service.get_run_detail(run_id)
    for day_index in range(7):
        snapshot_id = challenge_snapshot_id(detail, day_index)
        attempt = request_attempt(
            service,
            executor,
            run_id,
            snapshot_id,
            "newest_first",
            f"two-donor-attempt-{day_index:02d}",
        )
        assert attempt["outcome"] == "failed"
        assert attempt["error_category"] in (
            "missing_document",
            "document_digest_mismatch",
            "document_size_mismatch",
        )
        assert attempt["database_valid"] is True
        failed = [c for c in attempt["checks"] if c["outcome"] == "fail"]
        assert failed, "every day must fail at least one deterministic check"

    detail = service.get_run_detail(run_id)
    assert len(detail["attempts"]) == 7
    day0_attempt = next(a for a in detail["attempts"] if a["snapshot_id"] == challenge_snapshot_id(detail, 0))
    failing_names: set[str] = set()
    for check in day0_attempt["checks"]:
        if check["outcome"] != "fail":
            continue
        name = str(check["name"])
        if name.startswith(("document_presence:", "document_digest:", "document_size:")):
            failing_names.add(name.split(":", 1)[1])
    assert len(failing_names) == 2

    day0_docs = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["documents"]
    day0_invoice_ids = {str(d["invoice_id"]) for d in day0_docs}
    older_invoice_ids = {
        str(d["invoice_id"])
        for snapshot in detail["inventory"]
        if int(snapshot["day_index"]) in range(1, 7)
        for d in snapshot["documents"]
    }
    unique_day0_filenames = {
        str(d["filename"]) for d in day0_docs if str(d["invoice_id"]) in day0_invoice_ids - older_invoice_ids
    }
    assert unique_day0_filenames
    assert failing_names.isdisjoint(unique_day0_filenames)
    target_invoices = [str(d["invoice_id"]) for d in day0_docs if str(d["filename"]) in failing_names]
    assert len(target_invoices) == 2
    donor_days_by_invoice: dict[str, set[int]] = {invoice_id: set() for invoice_id in target_invoices}
    for day_index in range(1, 7):
        donor_snapshot = challenge_snapshot_id(detail, day_index)
        for invoice_id in target_invoices:
            probe = probe_donor(
                service,
                run_id,
                challenge_snapshot_id(detail, 0),
                donor_snapshot,
                invoice_id,
                key=f"two-donor-probe-{day_index}-{invoice_id[:8]}",
            )
            if probe["outcome"] == "valid":
                donor_days_by_invoice[invoice_id].add(day_index)
    first_id, second_id = target_invoices
    assert donor_days_by_invoice[first_id], "each missing day-0 document needs a viable older donor"
    assert donor_days_by_invoice[second_id]
    assert donor_days_by_invoice[first_id].isdisjoint(donor_days_by_invoice[second_id])
    assert len(donor_days_by_invoice[first_id] | donor_days_by_invoice[second_id]) >= 2


def test_custom_fault_validation(app_client: tuple[TestClient, RuntimeController], database: Database) -> None:
    client, _controller = app_client

    def challenge_count() -> int:
        with database.session() as conn:
            row = conn.execute("SELECT count(*) AS total FROM challenges").fetchone()
            return int(row["total"]) if row else 0

    invalid_bodies: list[dict[str, Any]] = [
        {
            "mode": "custom",
            "faults": [{"day_index": 7, "document": "INV-2026-0001", "fault_type": "missing_document"}],
            "operation_key": "custom-invalid-01",
        },
        {
            "mode": "custom",
            "faults": [{"day_index": 0, "document": "INV-2026-0001", "fault_type": "unknown_type"}],
            "operation_key": "custom-invalid-02",
        },
        {
            "mode": "custom",
            "faults": [{"day_index": 0, "document": "INV-9999-9999", "fault_type": "missing_document"}],
            "operation_key": "custom-invalid-03",
        },
        {
            "mode": "custom",
            "faults": [
                {"day_index": 0, "document": "INV-2026-0001", "fault_type": "missing_document"},
                {"day_index": 0, "document": "INV-2026-0001", "fault_type": "altered_document"},
            ],
            "operation_key": "custom-invalid-04",
        },
        {
            "mode": "custom",
            "faults": [{"day_index": 0, "document": "INV-2026-0001", "fault_type": "damaged_dump"}],
            "operation_key": "custom-invalid-05",
        },
        {
            "mode": "custom",
            "faults": [{"day_index": 0, "document": "../../etc/passwd", "fault_type": "missing_document"}],
            "operation_key": "custom-invalid-06",
        },
        {
            "mode": "custom",
            "faults": [
                {"day_index": 0, "document": "INV-2026-0001", "fault_type": "missing_document"}
            ]
            * 65,
            "operation_key": "custom-invalid-07",
        },
        {
            "mode": "custom",
            "seed": "not-allowed-with-custom",
            "faults": [{"day_index": 0, "document": "INV-2026-0001", "fault_type": "missing_document"}],
            "operation_key": "custom-invalid-08",
        },
        {
            "mode": "random",
            "faults": [{"day_index": 0, "document": "INV-2026-0001", "fault_type": "missing_document"}],
            "operation_key": "custom-invalid-09",
        },
        {
            "mode": "custom",
            "faults": [],
            "operation_key": "custom-invalid-10",
        },
    ]
    for body in invalid_bodies:
        response = client.post("/api/challenges", json=body, headers=AUTH)
        assert response.status_code == 422, (body, response.text)
    assert challenge_count() == 0

    valid_body = {
        "mode": "custom",
        "faults": [
            {"day_index": 0, "document": "INV-2026-0001", "fault_type": "missing_document"},
            {"day_index": 1, "document": "INV-2026-0001", "fault_type": "altered_document"},
            {"day_index": 2, "document": "database", "fault_type": "damaged_dump"},
        ],
        "operation_key": "custom-valid-01",
    }
    response = client.post("/api/challenges", json=valid_body, headers=AUTH)
    assert response.status_code == 201, response.text
    payload = response.json()
    public = payload["challenge"]
    assert len(public["commitment"]) == 64
    text = json.dumps(payload)
    assert "seed" not in public
    assert "salt" not in public
    assert "faults" not in public
    assert "missing_document" not in text
    assert "damaged_dump" not in text
    assert challenge_count() == 1
    with database.session() as conn:
        faults = conn.execute("SELECT day_index, fault_type FROM challenge_faults ORDER BY day_index").fetchall()
        plan_row = conn.execute("SELECT sealed_plan FROM challenges").fetchone()
    assert [(int(f["day_index"]), f["fault_type"]) for f in faults] == [
        (0, "missing_document"),
        (1, "altered_document"),
        (2, "damaged_dump"),
    ]
    assert plan_row is not None
    assert len(plan_row["sealed_plan"]["faults"]) == 3


def test_commitment_reveal_and_tamper(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    seed = "commit-seed-0001"
    challenge = create_challenge(service, seed=seed, key="commit-ch-op-0001")
    assert len(challenge["commitment"]) == 64
    assert challenge["status"] == "sealed"
    with database.session() as conn:
        row = conn.execute("SELECT * FROM challenges WHERE id = %s", (challenge["id"],)).fetchone()
        assert row is not None
        salt = str(row["salt"])
        sealed_plan = dict(row["sealed_plan"])
        commitment = str(row["commitment"])
    assert verify_commitment(salt, sealed_plan, commitment) is True

    run_id, _started = start_challenge_run(service, challenge["id"], key="commit-run-key-0001")
    detail = service.get_run_detail(run_id)
    assert detail["challenge"]["status"] == "sealed"
    assert "reveal" not in detail["challenge"]
    public_before = service.get_challenge(UUID(challenge["id"]))["challenge"]
    assert "reveal" not in public_before
    day0 = challenge_snapshot_id(detail, 0)
    request_attempt(service, executor, run_id, day0, "newest_first", "commit-attempt-0001")

    status, body = service.finish_run(
        run_id,
        FinishRunRequest(operation_key="commit-finish-key-01"),
    )
    assert status == 200
    assert body["status"] == "incomplete"
    reveal = body["challenge"]["reveal"]
    assert reveal["commitment_verified"] is True
    assert reveal["seed"] == seed
    assert reveal["salt"] == salt
    assert reveal["commitment"] == commitment
    assert len(reveal["faults"]) == len(sealed_plan["faults"])
    assert len(reveal["comparison"]) == len(sealed_plan["faults"])
    assert verify_commitment(reveal["salt"], sealed_plan, reveal["commitment"]) is True
    day0_comparison = [c for c in reveal["comparison"] if int(c["injected_fault"]["day_index"]) == 0]
    assert day0_comparison and all(c["observed"]["detected"] for c in day0_comparison)
    assert all(
        not c["observed"]["detected"]
        for c in reveal["comparison"]
        if int(c["injected_fault"]["day_index"]) != 0
    )
    assert all(not c["observed"]["repaired"] for c in reveal["comparison"])
    detail_after = service.get_run_detail(run_id)
    assert detail_after["challenge"]["reveal"]["commitment_verified"] is True

    tampered = json.loads(json.dumps(sealed_plan))
    tampered["faults"][0]["fault_type"] = (
        "altered_document" if tampered["faults"][0]["fault_type"] == "missing_document" else "missing_document"
    )
    with database.session() as conn:
        conn.execute(
            "UPDATE challenges SET sealed_plan = %s WHERE id = %s",
            (Jsonb(tampered), challenge["id"]),
        )
    tampered_public = service.get_challenge(UUID(challenge["id"]))["challenge"]
    assert tampered_public["reveal"]["commitment_verified"] is False
    tampered_detail = service.get_run_detail(run_id)
    assert tampered_detail["challenge"]["reveal"]["commitment_verified"] is False


def _walk_keys(value: Any, keys: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            _walk_keys(item, keys)
    elif isinstance(value, list):
        for item in value:
            _walk_keys(item, keys)


def _run_cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    code = cli.main(list(args))
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1, captured.out
    payload = json.loads(lines[0])
    assert isinstance(payload, dict)
    return code, payload


def test_hidden_map_absent_from_agent_and_public_views(
    live_server: tuple[str, Settings, RuntimeController],
    database: Database,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _base, settings, _controller = live_server
    secret_seed = "hidden-seed-01234567"
    code, created = _run_cli(
        capsys,
        "challenge",
        "create",
        "--seed",
        secret_seed,
        "--operation-key",
        "hidden-challenge-op-01",
    )
    assert code == 0, created
    challenge = created["challenge"]
    challenge_id = challenge["id"]
    assert len(challenge["commitment"]) == 64
    assert secret_seed not in json.dumps(created)
    assert "salt" not in challenge
    assert "seed" not in challenge
    assert "faults" not in challenge

    with database.session() as conn:
        row = conn.execute("SELECT * FROM challenges WHERE id = %s", (challenge_id,)).fetchone()
        assert row is not None
        salt = str(row["salt"])
        assert salt != secret_seed

    code, started = _run_cli(
        capsys,
        "agent",
        "start",
        "--challenge",
        challenge_id,
        "--target-hours",
        "24",
        "--operation-key",
        "hidden-run-key-01",
    )
    assert code == 0, started
    run_id = started["run"]["id"]
    code, inspected = _run_cli(capsys, "agent", "inspect", "--run", run_id)
    assert code == 0, inspected
    code, reported = _run_cli(capsys, "agent", "report", "--run", run_id)
    assert code == 0, reported
    code, shown = _run_cli(capsys, "challenge", "show", "--id", challenge_id)
    assert code == 0, shown

    status, challenge_payload = cli._api_request(settings, "GET", f"/api/challenges/{challenge_id}")
    assert status == 200
    status, list_payload = cli._api_request(settings, "GET", "/api/challenges")
    assert status == 200
    status, detail_payload = cli._api_request(settings, "GET", f"/api/runs/{run_id}")
    assert status == 200
    status, report_payload = cli._api_request(settings, "GET", f"/api/runs/{run_id}/report")
    assert status == 200

    payloads = (
        created,
        started,
        inspected,
        reported,
        shown,
        challenge_payload,
        list_payload,
        detail_payload,
        report_payload,
    )
    combined = "\n".join(json.dumps(item) for item in payloads)
    assert secret_seed not in combined
    assert salt not in combined
    forbidden_keys: set[str] = set()
    for item in (
        created,
        started,
        inspected,
        reported,
        shown,
        challenge_payload,
        list_payload,
        detail_payload,
        report_payload,
    ):
        _walk_keys(item, forbidden_keys)
    for forbidden in ("seed", "salt", "faults", "sealed_plan", "reveal", "fault_type", "injected_fault"):
        assert forbidden not in forbidden_keys, forbidden
    assert '"faults"' not in combined
    assert "sealed_plan" not in combined


def test_operator_auth_and_idempotency(app_client: tuple[TestClient, RuntimeController]) -> None:
    client, _controller = app_client
    body = {"mode": "random", "seed": "auth-seed-0001", "operation_key": "auth-challenge-key-01"}
    missing = client.post("/api/challenges", json=body)
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    wrong = client.post("/api/challenges", json=body, headers={"X-Clawback-Token": "wrong-token-0123456789"})
    assert wrong.status_code == 401
    first = client.post("/api/challenges", json=body, headers=AUTH)
    assert first.status_code == 201, first.text
    second = client.post("/api/challenges", json=body, headers=AUTH)
    assert second.status_code == 201
    first_payload = first.json()
    second_payload = second.json()
    assert first_payload["challenge"]["id"] == second_payload["challenge"]["id"]
    assert first_payload["challenge"]["commitment"] == second_payload["challenge"]["commitment"]
    assert "seed" not in first_payload["challenge"]
    assert "salt" not in first_payload["challenge"]
    assert "faults" not in first_payload["challenge"]
    conflict = client.post(
        "/api/challenges",
        json={"mode": "random", "seed": "auth-seed-0002", "operation_key": "auth-challenge-key-01"},
        headers=AUTH,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "operation_key_conflict"
    extra = client.post(
        "/api/challenges",
        json={**body, "operation_key": "auth-challenge-key-02", "extra": "not-allowed"},
        headers=AUTH,
    )
    assert extra.status_code == 422
    same_seed_new_key = client.post(
        "/api/challenges",
        json={"mode": "random", "seed": "auth-seed-0001", "operation_key": "auth-challenge-key-03"},
        headers=AUTH,
    )
    assert same_seed_new_key.status_code == 201
    assert same_seed_new_key.json()["challenge"]["commitment"] == first_payload["challenge"]["commitment"]
    assert same_seed_new_key.json()["challenge"]["id"] != first_payload["challenge"]["id"]
    challenge_get = client.get(f"/api/challenges/{first_payload['challenge']['id']}")
    assert challenge_get.status_code == 200
    assert "reveal" not in challenge_get.json()["challenge"]
    root = client.get("/")
    assert "seed" not in root.text.lower()
    listed = client.get("/api/challenges")
    assert listed.status_code == 200
    assert TEST_TOKEN not in listed.text


def test_multiple_agent_choices(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    challenge = create_challenge(service, seed="choice-seed-0001", key="choice-ch-op-0001")
    run_id, started = start_challenge_run(service, challenge["id"], key="choice-run-key-0001")
    assert started["next"]["actions"] == []
    available = started["next"]["available"]
    assert len(available["base_attempts"]) == 7
    assert available["probes"]["remaining"] >= 1
    assert available["reconstructions"]["eligible_bases"] == []

    detail = service.get_run_detail(run_id)
    day3 = challenge_snapshot_id(detail, 3)
    day0 = challenge_snapshot_id(detail, 0)
    first_attempt = request_attempt(service, executor, run_id, day3, "operator_request", "choice-attempt-day3")
    assert first_attempt["outcome"] == "failed"
    assert first_attempt["database_valid"] is True
    detail = service.get_run_detail(run_id)
    remaining_ids = {c["snapshot_id"] for c in detail["next"]["available"]["base_attempts"]}
    assert day3 not in remaining_ids
    assert day0 in remaining_ids
    eligible_ids = {b["snapshot_id"] for b in detail["next"]["available"]["reconstructions"]["eligible_bases"]}
    assert day3 in eligible_ids

    second_attempt = request_attempt(service, executor, run_id, day0, "previous_failed", "choice-attempt-day0")
    assert second_attempt["outcome"] == "failed"
    assert second_attempt["database_valid"] is True
    detail = service.get_run_detail(run_id)
    assert detail["next"]["actions"] == []
    eligible_ids = {b["snapshot_id"] for b in detail["next"]["available"]["reconstructions"]["eligible_bases"]}
    assert {day3, day0} <= eligible_ids

    day0_attempt = next(a for a in detail["attempts"] if a["id"] == second_attempt["id"])
    failed_names: set[str] = set()
    for check in day0_attempt["checks"]:
        if check["outcome"] == "fail" and str(check["name"]).startswith(("document_presence:", "document_digest:")):
            failed_names.add(str(check["name"]).split(":", 1)[1])
    assert len(failed_names) == 2
    day0_docs = next(s for s in detail["inventory"] if int(s["day_index"]) == 0)["documents"]
    target_invoices = [str(d["invoice_id"]) for d in day0_docs if str(d["filename"]) in failed_names]
    assert len(target_invoices) == 2

    for day_index in range(1, 7):
        donor_snapshot = challenge_snapshot_id(detail, day_index)
        for invoice_id in target_invoices:
            probe_donor(
                service,
                run_id,
                day0,
                donor_snapshot,
                invoice_id,
                key=f"choice-probe-{day_index}-{invoice_id[:8]}",
                reason="compare_against_target",
            )
    detail = service.get_run_detail(run_id)
    probes = detail["probes"]
    assert len(probes) == 12
    outcomes = {p["outcome"] for p in probes}
    assert "valid" in outcomes
    assert outcomes & {"missing", "document_size_mismatch", "document_digest_mismatch"}
    valid_donors_by_invoice: dict[str, set[int]] = {invoice_id: set() for invoice_id in target_invoices}
    day_by_snapshot = {s["id"]: int(s["day_index"]) for s in detail["inventory"]}
    for probe in probes:
        if probe["outcome"] == "valid":
            valid_donors_by_invoice[probe["invoice_id"]].add(day_by_snapshot[probe["donor_snapshot_id"]])
    first_id, second_id = target_invoices
    assert valid_donors_by_invoice[first_id]
    assert valid_donors_by_invoice[second_id]
    assert valid_donors_by_invoice[first_id].isdisjoint(valid_donors_by_invoice[second_id])

    action_names = [item["action"] for item in detail["actions"]]
    assert "base_attempt" in action_names
    assert "base_result" in action_names
    assert "probe" in action_names
    seqs = [item["seq"] for item in detail["actions"]]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert all("solved" not in json.dumps(item).lower() for item in detail["actions"])


def test_bounds_and_interruption(
    seeded_settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    custom = [{"day_index": 0, "document": "INV-2026-0001", "fault_type": "missing_document"}]
    challenge = create_challenge(service, faults=custom, key="bounds-ch-op-0001")
    run_id, _started = start_challenge_run(service, challenge["id"], key="bounds-run-key-0001")
    detail = service.get_run_detail(run_id)
    day0 = challenge_snapshot_id(detail, 0)
    day1 = challenge_snapshot_id(detail, 1)
    day2 = challenge_snapshot_id(detail, 2)
    day3 = challenge_snapshot_id(detail, 3)
    invoice_id = str(challenge_doc(detail, 0, "INV-2026-0001")["invoice_id"])
    base_attempt = request_attempt(service, executor, run_id, day0, "newest_first", "bounds-attempt-day0")
    assert base_attempt["outcome"] == "failed"
    assert base_attempt["database_valid"] is True

    monkeypatch.setattr(runs_module, "MAX_PROBES_PER_RUN", 2)
    first_probe = probe_donor(service, run_id, day0, day1, invoice_id, key="bounds-probe-01")
    assert first_probe["outcome"] == "valid"
    duplicate_error = api_error(
        service.create_probe,
        run_id,
        CreateProbeRequest(
            base_snapshot_id=UUID(day0),
            donor_snapshot_id=UUID(day1),
            invoice_id=UUID(invoice_id),
            reason_code="locate_donor_copy",
            operation_key="bounds-probe-02",
        ),
    )
    assert duplicate_error.status_code == 409
    assert duplicate_error.code == "duplicate_probe"
    probe_donor(service, run_id, day0, day2, invoice_id, key="bounds-probe-03")
    limit_error = api_error(
        service.create_probe,
        run_id,
        CreateProbeRequest(
            base_snapshot_id=UUID(day0),
            donor_snapshot_id=UUID(day3),
            invoice_id=UUID(invoice_id),
            reason_code="locate_donor_copy",
            operation_key="bounds-probe-04",
        ),
    )
    assert limit_error.status_code == 409
    assert limit_error.code == "action_limit_reached"

    monkeypatch.setattr(runs_module, "MAX_RECONSTRUCTIONS_PER_RUN", 1)
    reconstruct_and_execute(
        service,
        executor,
        run_id,
        day0,
        [(invoice_id, day1)],
        key="bounds-reconstruct-01",
    )
    detail = service.get_run_detail(run_id)
    reconstruction = detail["reconstructions"][0]
    assert reconstruction["outcome"] == "passed"
    assert detail["inventory"][0]["verification"]["state"] == "failed"
    limit_recon = api_error(
        service.create_reconstruction,
        run_id,
        CreateReconstructionRequest(
            base_snapshot_id=UUID(day0),
            mapping=[MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(day1))],
            reason_code="repair_missing_document",
            operation_key="bounds-reconstruct-02",
        ),
    )
    assert limit_recon.status_code == 409
    assert limit_recon.code == "action_limit_reached"
    finish(service, run_id, key="bounds-finish-01")
    assert not (seeded_settings.challenges_dir / str(run_id)).exists()

    challenge_two = create_challenge(service, seed="interrupt-seed-0001", key="bounds-ch-op-0002")
    run_two, _started_two = start_challenge_run(service, challenge_two["id"], key="bounds-run-key-0002")
    detail_two = service.get_run_detail(run_two)
    day0_two = challenge_snapshot_id(detail_two, 0)
    status, accepted, created, attempt_id = service.create_attempt(
        run_two,
        CreateAttemptRequest(
            candidate_id=UUID(day0_two), operation_key="interrupt-attempt-01", reason_code="newest_first"
        ),
    )
    assert status == 202 and created is True and attempt_id is not None
    assert (seeded_settings.challenges_dir / str(run_two)).is_dir()
    reconciled = service.reconcile_on_startup()
    assert str(run_two) in reconciled["interrupted_run_ids"]
    detail_after = service.get_run_detail(run_two)
    assert detail_after["run"]["status"] == "interrupted"
    assert detail_after["verdict"]["outcome"] == "interrupted"
    interrupted_attempt = detail_after["attempts"][0]
    assert interrupted_attempt["outcome"] == "infra_error"
    assert interrupted_attempt["error_category"] == "interrupted"
    assert interrupted_attempt["cleanup_status"] == "ok"
    assert detail_after["challenge"]["status"] == "revealed"
    assert detail_after["challenge"]["reveal"]["commitment_verified"] is True
    assert not (seeded_settings.challenges_dir / str(run_two)).exists()


def test_existing_history_survives_migration(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, _old_run_id, old_body = run_clean_verified(seeded_settings, database, controller=controller)
    assert old_body["status"] == "verified"
    with database.session() as conn:
        old_run = dict(conn.execute("SELECT * FROM runs LIMIT 1").fetchone())  # type: ignore[arg-type]
        tables = ("snapshots", "runs", "run_snapshots", "attempts", "checks", "events", "operations", "proofs")
        counts_before = {
            table: int(conn.execute(f"SELECT count(*) AS total FROM {table}").fetchone()["total"])  # noqa: S608
            for table in tables
        }
        old_attempts = [dict(r) for r in conn.execute("SELECT * FROM attempts").fetchall()]
        old_verdict = dict(old_run["verdict"])
    database.migrate()
    database.migrate()
    with database.session() as conn:
        counts_after = {
            table: int(conn.execute(f"SELECT count(*) AS total FROM {table}").fetchone()["total"])  # noqa: S608
            for table in tables
        }
        migrated_run = dict(conn.execute("SELECT * FROM runs WHERE id = %s", (str(old_run["id"]),)).fetchone())  # type: ignore[arg-type]
        migrated_attempts = [dict(r) for r in conn.execute("SELECT * FROM attempts").fetchall()]
    assert counts_after == counts_before
    assert migrated_run["mode"] == "scenario"
    assert migrated_run["challenge_id"] is None
    assert migrated_run["verdict"] == old_verdict
    assert [a["kind"] for a in migrated_attempts] == [a["kind"] for a in old_attempts]
    assert all(a["kind"] == "base" for a in migrated_attempts)
    detail = service.get_run_detail(UUID(str(old_run["id"])))
    assert detail["run"]["mode"] == "scenario"
    assert detail["run"]["status"] == "verified"
    assert detail["verdict"]["answer"] == "yes"

    fresh_service = RunService(seeded_settings, database, runtime_factory=controller)
    challenge = create_challenge(fresh_service, seed="post-migration-01", key="migration-ch-op-001")
    run_id, body = start_challenge_run(fresh_service, challenge["id"], key="migration-run-key-01")
    assert body["run"]["mode"] == "challenge"
    assert body["challenge"]["id"] == challenge["id"]
    assert fresh_service.get_run_detail(UUID(str(old_run["id"])))["verdict"] == old_verdict
    assert fresh_service.get_run_detail(run_id)["run"]["mode"] == "challenge"
