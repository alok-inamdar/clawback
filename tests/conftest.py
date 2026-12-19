"""Isolated fixtures, disposable control databases and in-process fakes for tests."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import warnings
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient

from clawback.api import create_app
from clawback.config import Settings, ensure_state_dirs
from clawback.contracts import (
    ApiError,
    CreateAttemptRequest,
    CreateChallengeRequest,
    CreateProbeRequest,
    CreateReconstructionRequest,
    CreateRunRequest,
    CustomFaultInput,
    FinishRunRequest,
    MappingEntry,
)
from clawback.fixtures import (
    SCENARIO_FAULTS,
    SNAPSHOT_DAYS,
    build_manifest,
    capture_time,
    replace_pdf_bytes,
    snapshot_label,
    snapshot_uuid,
)
from clawback.runs import RunService
from clawback.runtime import (
    AttemptContext,
    AttemptTimeout,
    CleanupError,
    DockerUnavailable,
    RestoreError,
)
from clawback.store import Database, canonical_json, sha256_bytes
from clawback.worker import AttemptExecutor

JsonDict = dict[str, Any]
TEST_TOKEN = "clawback-test-token-0123456789abcdef"


# ---------------------------------------------------------------- disposable control DB


def _run(
    args: list[str], env: dict[str, str] | None = None, timeout: float = 60.0
) -> subprocess.CompletedProcess[bytes]:
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(args, capture_output=True, env=full_env, timeout=timeout, check=False)


def _remove_test_container(name: str) -> None:
    try:
        result = _run(["docker", "rm", "-f", "-v", name], timeout=30.0)
    except (OSError, subprocess.SubprocessError) as exc:
        warnings.warn(
            f"Could not remove disposable test PostgreSQL container: {exc}",
            RuntimeWarning,
            stacklevel=2,
        )
        return
    if result.returncode != 0 and b"no such container" not in result.stderr.lower():
        warnings.warn(
            "Could not remove disposable test PostgreSQL container.",
            RuntimeWarning,
            stacklevel=2,
        )


@pytest.fixture(scope="session")
def pg_dsn() -> Iterator[str]:
    name = f"clawback-test-pg-{secrets.token_hex(5)}"
    password = secrets.token_hex(16)
    result = _run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "clawback.project=clawback",
            "--label",
            f"clawback.test={name}",
            "--memory",
            "384m",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_USER=postgres",
            "-e",
            "POSTGRES_DB=clawback",
            "-p",
            "127.0.0.1::5432",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,noexec,nosuid,size=192m",
            "postgres:16-alpine",
        ],
        env={"POSTGRES_PASSWORD": password},
        timeout=90.0,
    )
    if result.returncode != 0:
        pytest.skip("Docker is required to start a disposable control PostgreSQL for these tests.")
    try:
        port_result = _run(["docker", "port", name, "5432/tcp"], timeout=15.0)
        port_text = port_result.stdout.decode().strip().splitlines()[0]
        port = int(port_text.rsplit(":", 1)[1])
        dsn = f"postgresql://postgres:{password}@127.0.0.1:{port}/clawback"
        deadline = time.monotonic() + 60.0
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                with psycopg.connect(dsn, connect_timeout=2):
                    break
            except Exception as exc:
                last_error = exc
                time.sleep(0.3)
        else:
            raise RuntimeError("disposable control PostgreSQL did not become ready") from last_error
        yield dsn
    finally:
        _remove_test_container(name)


@pytest.fixture
def database(pg_dsn: str) -> Iterator[Database]:
    db = Database(pg_dsn)
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
    db.migrate()
    yield db


@pytest.fixture
def settings(tmp_path: Path, database: Database) -> Settings:
    state_dir = tmp_path / "state"
    token_file = tmp_path / "config" / "agent-token"
    token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    token_file.write_text(TEST_TOKEN + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    value = Settings(
        state_dir=state_dir,
        token_file=token_file,
        database_url=database.dsn,
        port=8765,
        rate_limit_requests=100000,
        web_dist_dir=tmp_path / "web-dist-missing",
    )
    ensure_state_dirs(value)
    return value


# ---------------------------------------------------------------- fake fixture inventory (no real pg_dump)


def install_fake_scenario(settings: Settings, database: Database, scenario: str) -> list[JsonDict]:
    """Write deterministic manifest/PDF/dump stand-ins for non-Docker tests."""
    fixtures_scenario = settings.fixtures_dir / scenario
    manifests_scenario = settings.manifests_dir / scenario
    for path in (fixtures_scenario, manifests_scenario):
        if path.exists():
            shutil.rmtree(path)
    rows: list[JsonDict] = []
    for day_index in range(SNAPSHOT_DAYS - 1, -1, -1):
        dump_bytes = b"PGDMP" + hashlib.sha256(f"{scenario}:{day_index}".encode()).digest() * 8
        manifest, documents = build_manifest(scenario, day_index, dump_bytes, "pg_dump (PostgreSQL) 16.14")
        faults = SCENARIO_FAULTS[scenario].get(day_index, [])
        known_id = manifest["known_invoice_id"]
        known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == known_id)
        filename = known_doc["filename"]
        if ("replace_document", "known") in faults:
            documents[filename] = replace_pdf_bytes(documents[filename])
        if ("remove_document", "known") in faults:
            documents.pop(filename, None)
        snapshot_id = snapshot_uuid(scenario, day_index)
        label = snapshot_label(day_index)
        day_slug = f"day-{day_index:02d}"
        fixture_rel = Path("fixtures") / scenario / day_slug / str(snapshot_id)
        docs_dir = settings.state_dir / fixture_rel / "documents"
        docs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (settings.state_dir / fixture_rel / "dump.pgcustom").write_bytes(dump_bytes)
        for doc_name, pdf in documents.items():
            (docs_dir / doc_name).write_bytes(pdf)
        manifest_rel = Path("manifests") / scenario / day_slug / f"{snapshot_id}.json"
        manifest_path = settings.state_dir / manifest_rel
        manifest_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        manifest_bytes = canonical_json(manifest)
        manifest_path.write_bytes(manifest_bytes)
        capture = capture_time(day_index)
        rows.append(
            {
                "id": str(snapshot_id),
                "scenario": scenario,
                "day_index": day_index,
                "label": label,
                "capture_time": capture,
                "manifest_path": manifest_rel.as_posix(),
                "manifest_digest": sha256_bytes(manifest_bytes),
                "dump_path": (fixture_rel / "dump.pgcustom").as_posix(),
                "dump_bytes": len(dump_bytes),
                "dump_sha256": sha256_bytes(dump_bytes),
                "documents_dir": (fixture_rel / "documents").as_posix(),
                "invoice_count": int(manifest["invoice_count"]),
                "total_cents": int(manifest["total_cents"]),
                "receipt_job_id": f"backup-{scenario}-{day_slug}-{str(snapshot_id)[:8]}",
                "receipt_status": "succeeded",
                "receipt_recorded_at": capture + timedelta(seconds=45),
                "pg_dump_version": "pg_dump (PostgreSQL) 16.14",
            }
        )
    with database.session() as conn:
        for row in rows:
            conn.execute(
                """
                INSERT INTO snapshots (
                    id, scenario, day_index, label, capture_time, manifest_path, manifest_digest,
                    dump_path, dump_bytes, dump_sha256, documents_dir, invoice_count, total_cents,
                    receipt_job_id, receipt_status, receipt_recorded_at, pg_dump_version
                ) VALUES (
                    %(id)s, %(scenario)s, %(day_index)s, %(label)s, %(capture_time)s,
                    %(manifest_path)s, %(manifest_digest)s, %(dump_path)s, %(dump_bytes)s, %(dump_sha256)s,
                    %(documents_dir)s, %(invoice_count)s, %(total_cents)s, %(receipt_job_id)s,
                    %(receipt_status)s, %(receipt_recorded_at)s, %(pg_dump_version)s
                )
                """,
                row,
            )
    return rows


@pytest.fixture
def seeded_settings(settings: Settings, database: Database) -> Settings:
    for scenario in ("standard", "clean", "exhausted"):
        install_fake_scenario(settings, database, scenario)
    return settings


# ---------------------------------------------------------------- fake Docker runtime


class RuntimeController:
    """Shared knobs for fake runtimes created by the service, worker and app."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings
        self.fail_mode: str | None = None
        self.cleanup_fail_remaining = 0
        self.orphan_cleanup_fails = False
        self.cleanup_scope_calls: list[tuple[str, str]] = []
        self.cleanup_orphan_calls: list[set[str]] = []
        self.instances: list[FakeRuntime] = []
        self.probe_deny_invoices: set[str] = set()
        self.probe_wrong_invoices: set[str] = set()

    def __call__(self) -> FakeRuntime:
        runtime = FakeRuntime(self)
        self.instances.append(runtime)
        return runtime


class FakeRuntime:
    """In-memory, DB/PDF-accurate stand-in for DockerRuntime."""

    def __init__(self, controller: RuntimeController) -> None:
        self.controller = controller

    def check_available(self, deadline: float | None = None) -> str:
        if self.controller.fail_mode == "docker_unavailable":
            raise DockerUnavailable("docker_daemon_unavailable")
        return "fake-29.8.2"

    def create_network(self, ctx: AttemptContext) -> None:
        if self.controller.fail_mode == "timeout_restore":
            raise AttemptTimeout("attempt_deadline_exceeded")

    def create_volume(self, ctx: AttemptContext) -> None:
        return None

    def stage_files(self, ctx: AttemptContext) -> None:
        return None

    def start_postgres(self, ctx: AttemptContext, superuser_password: str) -> None:
        return None

    def wait_postgres(self, ctx: AttemptContext) -> None:
        return None

    def configure_database(self, ctx: AttemptContext, owner_password: str, app_password: str) -> None:
        return None

    def restore_dump(self, ctx: AttemptContext, owner_password: str) -> None:
        if self.controller.fail_mode == "restore_infra":
            raise RestoreError("restore_infrastructure_failed", infra=True, category="infra_unavailable")
        if self.controller.fail_mode == "restore_data":
            raise RestoreError("restore_command_failed", infra=False, category="restore_failed")
        return None

    def apply_readonly_grants(self, ctx: AttemptContext) -> None:
        return None

    def observe_database(self, ctx: AttemptContext) -> JsonDict:
        manifest = ctx.manifest
        invoices = [
            {"invoice_id": str(i["invoice_id"]), "total_cents": int(i["total_cents"])} for i in manifest["invoices"]
        ]
        total_cents = int(manifest["total_cents"])
        if manifest.get("scenario") == "exhausted" and int(manifest.get("day_index", -1)) in (2, 5):
            known_id = str(manifest["known_invoice_id"])
            for invoice in invoices:
                if invoice["invoice_id"] == known_id:
                    invoice["total_cents"] += 13700
            total_cents += 13700
        return {
            "tables": ["customers", "documents", "invoices"],
            "customer_count": int(manifest["customer_count"]),
            "invoice_count": int(manifest["invoice_count"]),
            "total_cents": total_cents,
            "invoices": invoices,
            "foreign_key_violations": 0,
            "documents": [
                {"invoice_id": str(d["invoice_id"]), "filename": str(d["filename"])} for d in manifest["documents"]
            ],
        }

    def start_app(self, ctx: AttemptContext, app_password: str) -> None:
        return None

    def run_probe(self, ctx: AttemptContext, known_invoice_id: str) -> JsonDict:
        manifest = ctx.manifest
        filename = None
        for doc in manifest["documents"]:
            if str(doc["invoice_id"]) == known_invoice_id:
                filename = str(doc["filename"])
                break
        body = b""
        status = 404
        if filename and known_invoice_id not in self.controller.probe_deny_invoices:
            path = ctx.staging_dir / "documents" / filename
            if path.is_file():
                body = path.read_bytes()
                status = 200
                if known_invoice_id in self.controller.probe_wrong_invoices and body:
                    body = body[:-1] + bytes([body[-1] ^ 0x01])
        return {
            "health_status": 200,
            "list_status": 200,
            "list_invoice_ids": [str(i["invoice_id"]) for i in manifest["invoices"]],
            "download_status": status,
            "download_invoice_id": known_invoice_id,
            "download_size": len(body),
            "download_sha256": hashlib.sha256(body).hexdigest(),
            "download_bytes_b64": base64.b64encode(body).decode("ascii"),
        }

    def cleanup_scope(self, run_id: UUID, attempt_id: UUID) -> JsonDict:
        key = (str(run_id), str(attempt_id))
        self.controller.cleanup_scope_calls.append(key)
        if self.controller.cleanup_fail_remaining > 0:
            self.controller.cleanup_fail_remaining -= 1
            raise CleanupError("simulated_cleanup_failure")
        return {"containers": 3, "networks": 1, "volumes": 1}

    def cleanup_orphans(self, active_run_ids: set[str]) -> JsonDict:
        self.controller.cleanup_orphan_calls.append(set(active_run_ids))
        if self.controller.orphan_cleanup_fails:
            raise CleanupError("simulated_orphan_cleanup_failure")
        return {"containers": 0, "networks": 0, "volumes": 0}


# ---------------------------------------------------------------- service / attempt helpers


def make_controller(settings: Settings) -> RuntimeController:
    return RuntimeController(settings)


def executor_for(settings: Settings, database: Database, controller: RuntimeController) -> AttemptExecutor:
    return AttemptExecutor(settings, database, runtime_factory=controller)


def request_attempt(
    service: RunService,
    executor: AttemptExecutor,
    run_id: UUID,
    candidate_id: str,
    reason_code: str,
    operation_key: str,
) -> JsonDict:
    status, body, created, attempt_id = service.create_attempt(
        run_id,
        CreateAttemptRequest(
            candidate_id=UUID(candidate_id),
            operation_key=operation_key,
            reason_code=reason_code,  # type: ignore[arg-type]
        ),
    )
    assert status == 202
    if created and attempt_id is not None:
        executor.execute(run_id, attempt_id)
    detail = service.get_run_detail(run_id)
    attempt = next(a for a in detail["attempts"] if str(a["id"]) == str(body["attempt_id"]))
    return attempt


def create_challenge(
    service: RunService,
    *,
    seed: str | None = None,
    faults: list[dict[str, Any]] | None = None,
    key: str = "challenge-op-0001",
) -> dict[str, Any]:
    mode = "custom" if faults is not None else "random"
    inputs = [CustomFaultInput(**item) for item in faults] if faults is not None else None
    request = CreateChallengeRequest(
        mode=mode,  # type: ignore[arg-type]
        seed=seed if faults is None else None,
        faults=inputs,
        operation_key=key,
    )
    status, body, _created = service.create_challenge(request)
    assert status == 201
    return dict(body["challenge"])


def start_challenge_run(
    service: RunService,
    challenge_id: str,
    *,
    key: str = "challenge-run-0001",
    target_hours: int = 24,
) -> tuple[UUID, dict[str, Any]]:
    status, body, _created = service.create_run(
        CreateRunRequest(
            challenge_id=UUID(challenge_id),
            target_hours=target_hours,
            operation_key=key,
        )
    )
    assert status == 201
    return UUID(body["run"]["id"]), body


def challenge_snapshot_id(detail: dict[str, Any], day_index: int) -> str:
    snapshot = next(s for s in detail["inventory"] if int(s["day_index"]) == day_index)
    return str(snapshot["id"])


def challenge_doc(detail: dict[str, Any], day_index: int, number: str) -> dict[str, Any]:
    snapshot = next(s for s in detail["inventory"] if int(s["day_index"]) == day_index)
    return next(d for d in snapshot["documents"] if str(d["invoice_number"]) == number)


def probe_donor(
    service: RunService,
    run_id: UUID,
    base_snapshot_id: str,
    donor_snapshot_id: str,
    invoice_id: str,
    *,
    key: str,
    reason: str = "locate_donor_copy",
) -> dict[str, Any]:
    status, body, _created = service.create_probe(
        run_id,
        CreateProbeRequest(
            base_snapshot_id=UUID(base_snapshot_id),
            donor_snapshot_id=UUID(donor_snapshot_id),
            invoice_id=UUID(invoice_id),
            reason_code=reason,  # type: ignore[arg-type]
            operation_key=key,
        ),
    )
    assert status == 201
    return dict(body["probe"])


def reconstruct_and_execute(
    service: RunService,
    executor: AttemptExecutor,
    run_id: UUID,
    base_snapshot_id: str,
    mapping: list[tuple[str, str]],
    *,
    key: str,
    reason: str = "repair_missing_document",
) -> dict[str, Any]:
    request = CreateReconstructionRequest(
        base_snapshot_id=UUID(base_snapshot_id),
        mapping=[
            MappingEntry(invoice_id=UUID(invoice_id), donor_snapshot_id=UUID(donor_snapshot_id))
            for invoice_id, donor_snapshot_id in mapping
        ],
        reason_code=reason,  # type: ignore[arg-type]
        operation_key=key,
    )
    status, payload, created, attempt_id = service.create_reconstruction(run_id, request)
    assert status == 202
    if created and attempt_id is not None:
        executor.execute(run_id, attempt_id)
    return dict(payload)


def create_clean_run(
    service: RunService, scenario: str = "clean", target_hours: int = 24, key: str = "run-op-0001"
) -> UUID:
    status, body, _ = service.create_run(
        CreateRunRequest(scenario=scenario, target_hours=target_hours, operation_key=key)  # type: ignore[arg-type]
    )
    assert status == 201
    return UUID(body["run"]["id"])


def finish(service: RunService, run_id: UUID, key: str = "finish-op-0001", claim: str | None = None) -> JsonDict:
    status, body = service.finish_run(
        run_id,
        FinishRunRequest(operation_key=key, claimed_status=claim),  # type: ignore[arg-type]
    )
    assert status == 200
    return body


def run_clean_verified(
    settings: Settings,
    database: Database,
    controller: RuntimeController | None = None,
    scenario: str = "clean",
    target_hours: int = 24,
) -> tuple[RunService, UUID, JsonDict]:
    controller = controller or make_controller(settings)
    service = RunService(settings, database, runtime_factory=controller)
    executor = executor_for(settings, database, controller)
    run_id = create_clean_run(service, scenario=scenario, target_hours=target_hours, key="clean-run-op-01")
    detail = service.get_run_detail(run_id)
    candidate = detail["next"]["actions"][0]["candidate_id"]
    request_attempt(service, executor, run_id, candidate, "newest_first", "clean-attempt-01")
    body = finish(service, run_id, key="clean-finish-01")
    return service, run_id, body


# ---------------------------------------------------------------- HTTP and live-server helpers


def client_for(app: Any) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8765")


@pytest.fixture
def app_client(seeded_settings: Settings, database: Database) -> Iterator[tuple[TestClient, RuntimeController]]:
    controller = make_controller(seeded_settings)
    app = create_app(seeded_settings, runtime_factory=controller)
    with client_for(app) as client:
        yield client, controller


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def live_server(
    seeded_settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, Settings, RuntimeController]]:
    import uvicorn

    controller = make_controller(seeded_settings)
    app = create_app(seeded_settings, runtime_factory=controller)
    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        access_log=False,
        log_level="error",
        lifespan="on",
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("test controller did not start")
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("CLAWBACK_API_URL", base)
    monkeypatch.setenv("CLAWBACK_TOKEN_FILE", str(seeded_settings.token_file))
    monkeypatch.setenv("CLAWBACK_STATE_DIR", str(seeded_settings.state_dir))
    monkeypatch.setenv("CLAWBACK_DATABASE_URL", seeded_settings.database_url)
    try:
        yield base, seeded_settings, controller
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


def api_error(callable_obj: Any, *args: Any, **kwargs: Any) -> ApiError:
    try:
        callable_obj(*args, **kwargs)
    except ApiError as exc:
        return exc
    raise AssertionError("expected ApiError")
