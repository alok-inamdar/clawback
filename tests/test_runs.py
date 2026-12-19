"""Run state machine, retries, idempotency, overlap and reconciliation."""

from __future__ import annotations

from uuid import UUID

from conftest import (
    RuntimeController,
    api_error,
    create_clean_run,
    executor_for,
    finish,
    make_controller,
    request_attempt,
)

from clawback.config import Settings
from clawback.contracts import CreateAttemptRequest, CreateRunRequest
from clawback.runs import RunService
from clawback.store import Database


def _service(settings: Settings, database: Database, controller: RuntimeController) -> tuple[RunService, object]:
    service = RunService(settings, database, runtime_factory=controller)
    return service, executor_for(settings, database, controller)


def test_latest_pass_stops(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="clean", key="pass-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    older = detail["inventory"][1]["id"]
    first = request_attempt(service, executor, run_id, day0, "newest_first", "pass-attempt-01")
    assert first["outcome"] == "passed"
    assert first["cleanup_status"] == "ok"
    detail = service.get_run_detail(run_id)
    assert [a["action"] for a in detail["next"]["actions"]] == ["finish"]
    error = api_error(
        service.create_attempt,
        run_id,
        CreateAttemptRequest(candidate_id=UUID(older), operation_key="pass-attempt-02", reason_code="previous_failed"),
    )
    assert error.status_code == 409
    assert error.code == "run_not_attemptable"
    body = finish(service, run_id, key="pass-finish-001")
    verdict = body["verdict"]
    assert body["status"] == "verified"
    assert verdict["outcome"] == "verified"
    assert verdict["answer"] == "yes"
    assert verdict["verified_snapshot"]["label"] == "day 0"
    assert verdict["recovery_point_age_hours"] == 0.0
    assert verdict["target_met"] is True
    assert verdict["missing_invoice_count"] == 0


def test_rejects_skipped_candidate(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, _executor = _service(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="standard", key="skip-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    day_minus_1 = detail["inventory"][1]["id"]
    error = api_error(
        service.create_attempt,
        run_id,
        CreateAttemptRequest(
            candidate_id=UUID(day_minus_1), operation_key="skip-attempt-01", reason_code="previous_failed"
        ),
    )
    assert error.status_code == 409
    assert error.code == "candidate_out_of_order"
    after = service.get_run_detail(run_id)
    assert after["attempts"] == []
    assert after["next"]["actions"][0]["candidate_id"] == day0
    unknown = UUID("00000000-0000-4000-8000-000000000000")
    error_unknown = api_error(
        service.create_attempt,
        run_id,
        CreateAttemptRequest(candidate_id=unknown, operation_key="skip-attempt-02", reason_code="newest_first"),
    )
    assert error_unknown.status_code == 404
    assert error_unknown.code == "unknown_candidate"


def test_retry_once_then_inconclusive(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    controller.fail_mode = "docker_unavailable"
    service, executor = _service(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="clean", key="retry-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    first = request_attempt(service, executor, run_id, day0, "newest_first", "retry-attempt-01")
    assert first["outcome"] == "infra_error"
    assert first["error_category"] == "infra_unavailable"
    assert first["retry"] == 0
    assert first["cleanup_status"] == "ok"
    detail = service.get_run_detail(run_id)
    action = detail["next"]["actions"][0]
    assert action["action"] == "attempt"
    assert action["candidate_id"] == day0
    assert action["retry"] == 1
    assert action["reason_codes"] == ["retry_infra_error"]
    second = request_attempt(service, executor, run_id, day0, "retry_infra_error", "retry-attempt-02")
    assert second["outcome"] == "infra_error"
    assert second["retry"] == 1
    detail = service.get_run_detail(run_id)
    assert [a["action"] for a in detail["next"]["actions"]] == ["finish"]
    error = api_error(
        service.create_attempt,
        run_id,
        CreateAttemptRequest(
            candidate_id=UUID(day0), operation_key="retry-attempt-03", reason_code="retry_infra_error"
        ),
    )
    assert error.status_code == 409
    body = finish(service, run_id, key="retry-finish-01")
    assert body["status"] == "inconclusive"
    verdict = body["verdict"]
    assert verdict["outcome"] == "inconclusive"
    assert verdict["answer"] == "unknown"
    assert verdict["recovery_point_age_hours"] is None
    assert verdict["missing_invoice_count"] is None
    assert verdict["target_met"] is None
    assert verdict["measured"]["infrastructure_failures"] == 2


def test_exhaustion_has_no_age(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="exhausted", key="exhaust-run-01")
    for index in range(7):
        detail = service.get_run_detail(run_id)
        action = detail["next"]["actions"][0]
        if action["action"] != "attempt":
            break
        request_attempt(
            service,
            executor,
            run_id,
            action["candidate_id"],
            action["reason_codes"][0],
            f"exhaust-attempt-{index:02d}",
        )
    detail = service.get_run_detail(run_id)
    assert len(detail["attempts"]) == 7
    assert all(a["outcome"] == "failed" for a in detail["attempts"])
    assert detail["next"]["actions"][0]["action"] == "finish"
    body = finish(service, run_id, key="exhaust-finish-01")
    verdict = body["verdict"]
    assert body["status"] == "exhausted"
    assert verdict["outcome"] == "exhausted"
    assert verdict["answer"] == "no"
    assert verdict["verified_snapshot"] is None
    assert verdict["recovery_point_age_hours"] is None
    assert verdict["missing_invoice_count"] is None
    assert verdict["missing_invoice_ids"] is None
    assert verdict["target_met"] is None
    assert verdict["beyond_target_hours"] is None
    assert len(verdict["findings"]) >= 7
    assert all(f["recommended_action"] for f in verdict["findings"])
    assert "not confirmed data loss" in verdict["summary"].lower()


def test_verified_but_outside_target(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="standard", target_hours=24, key="target-run-001")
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
                f"target-attempt-{index:02d}",
            )
        )
    assert len(outcomes) == 3
    assert outcomes[0]["error_category"] == "missing_document"
    assert outcomes[1]["error_category"] == "document_digest_mismatch"
    assert outcomes[2]["outcome"] == "passed"
    body = finish(service, run_id, key="target-finish-01", claim="verified")
    verdict = body["verdict"]
    assert body["status"] == "verified"
    assert verdict["answer"] == "yes"
    assert verdict["verified_snapshot"]["label"] == "day -2"
    assert verdict["recovery_point_age_hours"] == 48.0
    assert verdict["target_met"] is False
    assert verdict["beyond_target_hours"] == 24.0
    assert verdict["missing_invoice_count"] == 2
    assert len(verdict["missing_invoice_ids"]) == 2
    checks = {f["check"] for f in verdict["findings"]}
    assert "recovery_point_target" in checks
    assert any(c.startswith("document_presence:") for c in checks)
    assert any(c.startswith("document_digest:") for c in checks)
    assert all(f["recommended_action"] for f in verdict["findings"])
    assert verdict["measured"]["attempts_total"] == 3
    assert len(verdict["measured"]["attempt_elapsed_ms"]) == 3
    assert verdict["measured"]["real_outage_recovery_estimate"] is None


def test_overlap_rejected(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, _executor = _service(seeded_settings, database, controller)
    create_clean_run(service, scenario="clean", key="overlap-run-01")
    error = api_error(
        service.create_run,
        CreateRunRequest(scenario="standard", target_hours=24, operation_key="overlap-run-02"),
    )
    assert error.status_code == 409
    assert error.code == "run_already_active"


def test_replay_is_idempotent(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, executor = _service(seeded_settings, database, controller)
    request = CreateRunRequest(scenario="clean", target_hours=24, operation_key="replay-run-key-1")
    status1, body1, created1 = service.create_run(request)
    status2, body2, created2 = service.create_run(request)
    assert (status1, created1) == (201, True)
    assert (status2, created2) == (201, False)
    assert body1["run"]["id"] == body2["run"]["id"]
    conflict = api_error(
        service.create_run,
        CreateRunRequest(scenario="standard", target_hours=24, operation_key="replay-run-key-1"),
    )
    assert conflict.status_code == 409
    assert conflict.code == "operation_key_conflict"
    run_id = UUID(body1["run"]["id"])
    candidate = body1["inventory"][0]["id"]
    attempt_request = CreateAttemptRequest(
        candidate_id=UUID(candidate), operation_key="replay-attempt-1", reason_code="newest_first"
    )
    status3, attempt1, created3, attempt_id = service.create_attempt(run_id, attempt_request)
    assert status3 == 202 and created3 is True and attempt_id is not None
    executor.execute(run_id, attempt_id)
    status4, attempt2, created4, replay_attempt_id = service.create_attempt(run_id, attempt_request)
    assert (status4, created4, replay_attempt_id) == (202, False, None)
    assert attempt1["attempt_id"] == attempt2["attempt_id"]
    detail = service.get_run_detail(run_id)
    assert len(detail["attempts"]) == 1
    attempt_conflict = api_error(
        service.create_attempt,
        run_id,
        CreateAttemptRequest(
            candidate_id=UUID(candidate), operation_key="replay-attempt-1", reason_code="previous_failed"
        ),
    )
    assert attempt_conflict.status_code == 409
    assert attempt_conflict.code == "operation_key_conflict"


def test_interruption_reconciled(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    service, _executor = _service(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="clean", key="interrupt-run-01")
    detail = service.get_run_detail(run_id)
    candidate = detail["inventory"][0]["id"]
    status, body, created, _attempt_id = service.create_attempt(
        run_id,
        CreateAttemptRequest(
            candidate_id=UUID(candidate), operation_key="interrupt-attempt-01", reason_code="newest_first"
        ),
    )
    assert status == 202 and created is True and body["status"] == "accepted"
    result = service.reconcile_on_startup()
    assert result["interrupted_run_ids"] == [str(run_id)]
    assert result["cleanup"]["ok"] is True
    assert result["cleanup_blocked"] is False
    assert controller.cleanup_orphan_calls == [set()]
    after = service.get_run_detail(run_id)
    assert after["run"]["status"] == "interrupted"
    assert after["verdict"]["outcome"] == "interrupted"
    assert after["verdict"]["answer"] == "unknown"
    assert after["attempts"][0]["outcome"] == "infra_error"
    assert after["attempts"][0]["error_category"] == "interrupted"
    assert after["cleanup_blocked"] is False
    new_run = create_clean_run(service, scenario="clean", key="interrupt-run-02")
    assert str(new_run) != str(run_id)
    assert service.get_run_detail(new_run)["run"]["status"] == "queued"
