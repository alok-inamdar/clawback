"""Controller HTTP boundaries, auth, proof scoping, redaction and rate limits."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from uuid import UUID

from conftest import (
    TEST_TOKEN,
    RuntimeController,
    client_for,
    create_clean_run,
    executor_for,
    make_controller,
    request_attempt,
    run_clean_verified,
)
from fastapi.testclient import TestClient

from clawback.api import create_app
from clawback.config import Settings
from clawback.contracts import FinishRunRequest
from clawback.store import Database

AUTH = {"X-Clawback-Token": TEST_TOKEN}


def _create_run(client: TestClient, key: str = "api-run-key-001", scenario: str = "clean") -> dict:
    response = client.post(
        "/api/runs",
        json={"scenario": scenario, "target_hours": 24, "operation_key": key},
        headers=AUTH,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_mutation_requires_token(app_client: tuple[TestClient, RuntimeController]) -> None:
    client, _controller = app_client
    body = {"scenario": "clean", "target_hours": 24, "operation_key": "api-token-key-01"}
    missing = client.post("/api/runs", json=body)
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "unauthorized"
    wrong = client.post("/api/runs", json=body, headers={"X-Clawback-Token": "not-the-token-0123456789"})
    assert wrong.status_code == 401
    ok = client.post("/api/runs", json=body, headers=AUTH)
    assert ok.status_code == 201
    assert ok.json()["run"]["status"] == "queued"


def test_rejects_foreign_origin(app_client: tuple[TestClient, RuntimeController]) -> None:
    client, _controller = app_client
    good = client.get("/api/snapshots", headers={"Origin": "http://127.0.0.1:8765"})
    assert good.status_code == 200
    foreign = client.get("/api/snapshots", headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    assert foreign.json()["error"]["code"] == "invalid_origin"
    null_origin = client.get("/api/snapshots", headers={"Origin": "null"})
    assert null_origin.status_code == 403
    bad_host = client.get("/api/snapshots", headers={"Host": "evil.example"})
    assert bad_host.status_code == 403
    assert bad_host.json()["error"]["code"] == "invalid_host"
    cross_site = client.get("/api/snapshots", headers={"Sec-Fetch-Site": "cross-site"})
    assert cross_site.status_code == 403
    assert "access-control-allow-origin" not in good.headers
    assert good.headers["cache-control"] == "no-store"
    assert good.headers["x-content-type-options"] == "nosniff"


def test_rejects_path_input(app_client: tuple[TestClient, RuntimeController]) -> None:
    client, _controller = app_client
    run = _create_run(client, key="api-path-run-01")["run"]
    run_id = run["id"]
    base = {"operation_key": "api-path-attempt-01", "reason_code": "newest_first"}
    for candidate in ("../../etc/passwd", "http://evil.example/snapshot", "/etc/passwd", "not-a-uuid"):
        response = client.post(
            f"/api/runs/{run_id}/attempts",
            json={**base, "candidate_id": candidate},
            headers=AUTH,
        )
        assert response.status_code == 422, (candidate, response.text)
        assert response.json()["error"]["code"] == "invalid_request"
    extra = client.post(
        f"/api/runs/{run_id}/attempts",
        json={**base, "candidate_id": "00000000-0000-4000-8000-000000000000", "url": "http://evil.example"},
        headers=AUTH,
    )
    assert extra.status_code == 422
    extra_query = client.get(f"/api/runs/{run_id}?download=http://evil.example")
    assert extra_query.status_code == 422
    bad_id = client.get("/api/runs/../../etc/passwd")
    assert bad_id.status_code in (404, 422)
    assert bad_id.headers["content-type"].startswith("application/json")
    unknown = client.get("/api/unknown")
    assert unknown.status_code == 404


def test_proof_scoped_to_run(
    seeded_settings: Settings,
    database: Database,
    app_client: tuple[TestClient, RuntimeController],
) -> None:
    client, controller = app_client
    settings = seeded_settings
    service = client.app.state.service  # type: ignore[attr-defined]
    executor = executor_for(settings, database, controller)
    run_id = create_clean_run(service, scenario="clean", key="api-proof-run-01")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "api-proof-attempt-01")
    assert attempt["outcome"] == "passed"
    status, body = service.finish_run(
        run_id, FinishRunRequest(operation_key="api-proof-finish-01", claimed_status="verified")
    )
    assert status == 200 and body["status"] == "verified"
    manifest_path = settings.manifests_dir / "clean" / "day-00" / f"{UUID(day0)}.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == manifest["known_invoice_id"])
    expected_pdf = (
        settings.fixtures_dir / "clean" / "day-00" / f"{UUID(day0)}" / "documents" / known_doc["filename"]
    ).read_bytes()
    response = client.get(f"/api/runs/{run_id}/proof")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == expected_pdf
    other = _create_run(client, key="api-proof-run-02", scenario="standard")["run"]["id"]
    other_response = client.get(f"/api/runs/{other}/proof")
    assert other_response.status_code == 404
    assert other_response.json()["error"]["code"] == "proof_not_available"
    unknown = client.get("/api/runs/00000000-0000-4000-8000-000000000000/proof")
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "run_not_found"


def test_reports_redact_secrets(
    seeded_settings: Settings,
    database: Database,
    app_client: tuple[TestClient, RuntimeController],
) -> None:
    client, _controller = app_client
    service = client.app.state.service  # type: ignore[attr-defined]
    run_id = create_clean_run(service, scenario="clean", key="api-redact-run-01")
    secret_detail = (
        f"token={TEST_TOKEN} password=hunter2 "
        "postgresql://clawback:clawback_local_dev@127.0.0.1:55432/clawback "
        "Bearer abc.def.ghi OPENCODE_API_KEY=sk-test-should-not-leak"
    )
    with database.session() as conn:
        conn.execute(
            "INSERT INTO events (run_id, seq, at, actor, kind, detail) "
            "VALUES (%s, 999, now(), 'controller', 'leak_test', %s)",
            (str(run_id), secret_detail),
        )
    response = client.get(f"/api/runs/{run_id}/report")
    assert response.status_code == 200
    text = response.text
    for forbidden in (TEST_TOKEN, "hunter2", "clawback_local_dev", "abc.def.ghi", "sk-test-should-not-leak"):
        assert forbidden not in text
    assert "[redacted]" in text
    report = response.json()
    assert report["schema_version"] == "clawback.report.v1"
    assert report["synthetic"] is True
    assert report["redaction"]


def test_rate_limit(settings: Settings, seeded_settings: Settings) -> None:
    controller = RuntimeController(settings)
    limited = dataclasses.replace(
        settings,
        rate_limit_requests=3,
        rate_limit_window_seconds=60.0,
    )
    controller.settings = limited
    app = create_app(limited, runtime_factory=controller)
    with client_for(app) as client:
        statuses = [client.get("/api/health").status_code for _ in range(3)]
        assert statuses == [200, 200, 200]
        blocked = client.get("/api/health")
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "rate_limited"
        assert int(blocked.headers["retry-after"]) >= 1


def test_public_get_responses_leak_no_paths_tokens_or_ips(
    seeded_settings: Settings,
    database: Database,
    tmp_path: Path,
) -> None:
    controller = make_controller(seeded_settings)
    _service, run_id, _body = run_clean_verified(seeded_settings, database, controller)
    app = create_app(seeded_settings, runtime_factory=controller)
    raw_ip = "203.0.113.55"
    paths = [
        "/api/health",
        "/api/snapshots?scenario=clean",
        "/api/challenges",
        "/api/runs",
        f"/api/runs/{run_id}",
        f"/api/runs/{run_id}/report",
        "/api/live-challenges/status",
    ]
    with client_for(app) as client:
        for path in paths:
            response = client.get(path, headers={"X-Forwarded-For": raw_ip})
            assert response.status_code == 200, (path, response.text)
            text = response.text
            assert TEST_TOKEN not in text, path
            assert raw_ip not in text, path
            assert str(seeded_settings.state_dir) not in text, path
            assert str(tmp_path) not in text, path
            assert str(Path.home()) not in text, path
            assert "/srv/" not in text and "/var/lib/" not in text, path
            assert "postgresql://" not in text, path
            assert "clawback_local_dev" not in text, path
            assert "password" not in text.lower(), path
            assert "secret-token" not in text, path


def test_public_hostname_allowed_by_host_origin_checks(
    seeded_settings: Settings,
    database: Database,
) -> None:
    public_host = "clawback.130-210-88-87.sslip.io"
    settings = dataclasses.replace(seeded_settings, public_hostname=public_host)
    controller = make_controller(settings)
    app = create_app(settings, runtime_factory=controller)
    with client_for(app) as client:
        allowed = client.get(
            "/api/health",
            headers={"Host": public_host, "Origin": f"https://{public_host}"},
        )
        assert allowed.status_code == 200
        wrong_scheme = client.get(
            "/api/health",
            headers={"Host": public_host, "Origin": f"http://{public_host}"},
        )
        assert wrong_scheme.status_code == 403
        assert wrong_scheme.json()["error"]["code"] == "invalid_origin"
        foreign_host = client.get(
            "/api/health",
            headers={"Host": "other.example", "Origin": f"https://{public_host}"},
        )
        assert foreign_host.status_code == 403
        assert foreign_host.json()["error"]["code"] == "invalid_host"
        no_origin = client.get("/api/health", headers={"Host": public_host})
        assert no_origin.status_code == 200
        assert public_host in settings.allowed_hostnames
        assert f"https://{public_host}" in settings.allowed_origins
        assert settings.host == "127.0.0.1"


def test_operator_endpoints_still_require_token_with_public_hostname(
    seeded_settings: Settings,
    database: Database,
) -> None:
    public_host = "clawback.130-210-88-87.sslip.io"
    settings = dataclasses.replace(seeded_settings, public_hostname=public_host)
    controller = make_controller(settings)
    app = create_app(settings, runtime_factory=controller)
    body = {"mode": "random", "operation_key": "public-host-challenge-01"}
    headers = {"Host": public_host, "Origin": f"https://{public_host}"}
    with client_for(app) as client:
        missing = client.post("/api/challenges", json=body, headers=headers)
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "unauthorized"
        wrong = client.post(
            "/api/challenges",
            json=body,
            headers={**headers, "X-Clawback-Token": "not-the-token-0123456789"},
        )
        assert wrong.status_code == 401
        authorized = client.post("/api/challenges", json=body, headers={**headers, **AUTH})
        assert authorized.status_code == 201
