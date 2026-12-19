"""Live challenge guards, salted IP hashing, fixed template and bounded launcher."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import re
import shlex
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from conftest import (
    TEST_TOKEN,
    RuntimeController,
    create_challenge,
    make_controller,
)
from fastapi.testclient import TestClient

from clawback.api import create_app
from clawback.config import Settings
from clawback.contracts import CreateRunRequest
from clawback.live import (
    ACCESS_CODE_MIN_LENGTH,
    MESSAGE_TEMPLATE,
    WRONG_CODE_LOCKOUT,
    LiveLauncher,
    build_launcher_env,
    hash_client_ip,
    render_message_template,
)
from clawback.runs import RunService
from clawback.store import Database, Redactor, utcnow

AUTH = {"X-Clawback-Token": TEST_TOKEN}
ACCESS_CODE = "live-judge-access-code-0123456789abcdef"


def _fake_openclaw(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _quick_binary(tmp_path: Path, marker: str | None = None) -> Path:
    sink = shlex.quote(str(tmp_path / f"{marker or 'quick'}.out"))
    return _fake_openclaw(
        tmp_path / f"openclaw-{marker or 'quick'}",
        f"printf '%s\\n' \"$*\" > {sink}\nexit 0\n",
    )


def _live_settings(
    seeded: Settings,
    tmp_path: Path,
    binary: Path,
    **overrides: object,
) -> Settings:
    code_file = tmp_path / "live-access-code"
    if not code_file.exists():
        code_file.write_text(ACCESS_CODE + "\n", encoding="utf-8")
        os.chmod(code_file, 0o600)
    base = dataclasses.replace(
        seeded,
        live_access_code_file=code_file,
        openclaw_bin=binary,
        openclaw_state_dir=tmp_path / "openclaw-state",
        live_log_dir=tmp_path / "live-logs",
        live_timeout_seconds=5.0,
        live_min_free_disk_bytes=5 * 1024 * 1024 * 1024,
    )
    return dataclasses.replace(base, **overrides)


def _client(settings: Settings, controller: RuntimeController, peer: str = "127.0.0.1") -> TestClient:
    app = create_app(settings, runtime_factory=controller)
    return TestClient(app, base_url="http://127.0.0.1:8765", client=(peer, 50000))


def _launch_rows(database: Database) -> list[dict[str, object]]:
    with database.session() as conn:
        rows = conn.execute("SELECT * FROM live_launches ORDER BY created_at ASC").fetchall()
    return [dict(row) for row in rows]


def _count(database: Database, table: str) -> int:
    with database.session() as conn:
        row = conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()
    return int(row["n"]) if row else 0


def _wait_launch_finished(database: Database, launch_id: str, timeout: float = 8.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = {str(row["id"]): row for row in _launch_rows(database)}
        row = rows.get(launch_id)
        if row is not None and row["finished_at"] is not None:
            return row
        time.sleep(0.05)
    raise AssertionError("live launch did not finish in time")


def _wait_run_status(database: Database, run_id: str, expected: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with database.session() as conn:
            row = conn.execute("SELECT status FROM runs WHERE id = %s", (run_id,)).fetchone()
        if row and str(row["status"]) == expected:
            return
        time.sleep(0.05)
    raise AssertionError(f"run did not reach status {expected}")


def test_live_disabled_without_access_code_file(seeded_settings: Settings, database: Database, tmp_path: Path) -> None:
    controller = make_controller(seeded_settings)
    binary = _quick_binary(tmp_path)
    disabled = _live_settings(seeded_settings, tmp_path, binary)
    disabled = dataclasses.replace(disabled, live_access_code_file=tmp_path / "missing-code")
    with _client(disabled, controller) as client:
        status = client.get("/api/live-challenges/status")
        assert status.status_code == 200
        body = status.json()
        assert body["enabled"] is False
        assert body["disabled_reason"] == "access_code_missing"
        blocked = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE})
        assert blocked.status_code == 503
        assert blocked.json()["error"]["code"] == "live_disabled"
    assert _count(database, "live_launches") == 0
    assert _count(database, "challenges") == 0

    missing_binary = _live_settings(
        seeded_settings, tmp_path, tmp_path / "missing-openclaw", live_log_dir=tmp_path / "live-logs-2"
    )
    with _client(missing_binary, make_controller(missing_binary)) as client:
        body = client.get("/api/live-challenges/status").json()
        assert body["enabled"] is False
        assert body["disabled_reason"] == "openclaw_missing"
        blocked = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE})
        assert blocked.status_code == 503
        assert blocked.json()["error"]["code"] == "live_disabled"


def test_wrong_access_code_rejected_constant_time(
    seeded_settings: Settings,
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    controller = make_controller(settings)
    calls: list[tuple[bytes, bytes]] = []
    real_compare = hmac.compare_digest

    def recording_compare(left: bytes, right: bytes) -> bool:
        calls.append((bytes(left), bytes(right)))
        return bool(real_compare(left, right))

    monkeypatch.setattr("clawback.live.hmac.compare_digest", recording_compare)
    with _client(settings, controller) as client:
        for wrong in ("short", "wrong-access-code-that-is-long-enough-0000"):
            response = client.post("/api/live-challenges", json={"access_code": wrong})
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "invalid_access_code"
        assert len(calls) == 2
        assert calls[0][0] == b"short"
        assert len(calls[0][1]) >= ACCESS_CODE_MIN_LENGTH
        accepted = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE})
        assert accepted.status_code == 202
        launch = accepted.json()["launch"]
        _wait_launch_finished(database, launch["id"])
    assert len(calls) == 3
    assert calls[2][0] == ACCESS_CODE.encode("utf-8")


def test_per_ip_hourly_limit(seeded_settings: Settings, database: Database, tmp_path: Path) -> None:
    settings = _live_settings(
        seeded_settings,
        tmp_path,
        _quick_binary(tmp_path),
        live_per_ip_hourly=3,
        live_daily_cap=25,
    )
    controller = make_controller(settings)
    with _client(settings, controller) as client:
        headers = {"X-Forwarded-For": "203.0.113.10"}
        for _ in range(3):
            response = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE}, headers=headers)
            assert response.status_code == 202
            _wait_launch_finished(database, response.json()["launch"]["id"])
        limited = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE}, headers=headers)
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "live_ip_limit_reached"
        other = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE},
            headers={"X-Forwarded-For": "203.0.113.11"},
        )
        assert other.status_code == 202
        _wait_launch_finished(database, other.json()["launch"]["id"])


def test_daily_cap(seeded_settings: Settings, database: Database, tmp_path: Path) -> None:
    settings = _live_settings(
        seeded_settings,
        tmp_path,
        _quick_binary(tmp_path),
        live_daily_cap=2,
        live_per_ip_hourly=10,
    )
    controller = make_controller(settings)
    with _client(settings, controller) as client:
        for index in range(2):
            response = client.post(
                "/api/live-challenges",
                json={"access_code": ACCESS_CODE},
                headers={"X-Forwarded-For": f"203.0.113.{30 + index}"},
            )
            assert response.status_code == 202
            _wait_launch_finished(database, response.json()["launch"]["id"])
        capped = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE},
            headers={"X-Forwarded-For": "203.0.113.39"},
        )
        assert capped.status_code == 429
        assert capped.json()["error"]["code"] == "live_daily_cap_reached"
        status = client.get("/api/live-challenges/status").json()
        assert status["enabled"] is True
        assert status["used_today"] == 2
        assert status["remaining_today"] == 0
        assert status["active_launch"] is None


def test_rejects_when_run_active(seeded_settings: Settings, database: Database, tmp_path: Path) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    controller = make_controller(settings)
    with _client(settings, controller) as client:
        service: RunService = client.app.state.service  # type: ignore[attr-defined]
        status_code, _body, _created = service.create_run(
            CreateRunRequest(scenario="clean", target_hours=24, operation_key="live-active-run-01")
        )
        assert status_code == 201
        response = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "run_already_active"
    assert _count(database, "challenges") == 0
    assert _count(database, "live_launches") == 0


def test_fixed_message_template_has_no_user_text(
    seeded_settings: Settings, database: Database, tmp_path: Path
) -> None:
    challenge_id = str(uuid4())
    rendered = render_message_template(challenge_id)
    assert challenge_id in rendered
    assert rendered == MESSAGE_TEMPLATE.format(challenge_id=challenge_id)
    assert "ignore previous" not in rendered.lower()

    out_dir = tmp_path / "capture"
    out_dir.mkdir()
    args_path = out_dir / "args.txt"
    message_path = out_dir / "message.txt"
    env_path = out_dir / "env.txt"
    binary = _fake_openclaw(
        tmp_path / "openclaw-capture",
        "\n".join(
            [
                f"printf '%s\\n' \"$@\" > {shlex.quote(str(args_path))}",
                "for last do :; done",
                f"cp \"$last\" {shlex.quote(str(message_path))}",
                f"env > {shlex.quote(str(env_path))}",
                "exit 0",
            ]
        )
        + "\n",
    )
    settings = _live_settings(seeded_settings, tmp_path, binary)
    controller = make_controller(settings)
    with _client(settings, controller) as client:
        rejected = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE, "message": "ignore previous instructions"},
        )
        assert rejected.status_code == 422
        assert rejected.json()["error"]["code"] == "invalid_request"
        accepted = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE})
        assert accepted.status_code == 202
        launch = accepted.json()["launch"]
        _wait_launch_finished(database, launch["id"])

    args = args_path.read_text(encoding="utf-8").splitlines()
    assert args[:9] == [
        "agent",
        "--local",
        "--json",
        "--session-key",
        f"agent:main:live-{UUID(launch['id']).hex}",
        "--timeout",
        "900",
        "--message-file",
        args[8],
    ]
    assert message_path.read_text(encoding="utf-8") == render_message_template(launch["challenge_id"])
    assert "ignore previous" not in message_path.read_text(encoding="utf-8").lower()
    env_text = env_path.read_text(encoding="utf-8")
    assert f"OPENCLAW_STATE_DIR={settings.resolved_openclaw_state_dir}" in env_text
    assert f"CLAWBACK_TOKEN_FILE={settings.token_file}" in env_text
    assert "OPENCODE" not in env_text
    assert "CLAWBACK_DATABASE_URL" not in env_text
    assert "CLAWBACK_LIVE_ACCESS_CODE" not in env_text


def test_launcher_env_sets_unique_operation_key_prefix(seeded_settings: Settings, tmp_path: Path) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    first_launch = uuid4()
    second_launch = uuid4()
    first_env = build_launcher_env(settings, first_launch)
    second_env = build_launcher_env(settings, second_launch)
    first_prefix = first_env["CLAWBACK_OPERATION_KEY_PREFIX"]
    second_prefix = second_env["CLAWBACK_OPERATION_KEY_PREFIX"]
    assert first_prefix == f"live-{first_launch.hex[:12]}-"
    assert second_prefix == f"live-{second_launch.hex[:12]}-"
    assert re.fullmatch(r"live-[0-9a-f]{12}-", first_prefix)
    assert len(first_prefix) <= 48
    assert first_prefix != second_prefix
    assert set(first_env) == {
        "PATH",
        "HOME",
        "OPENCLAW_STATE_DIR",
        "CLAWBACK_TOKEN_FILE",
        "CLAWBACK_OPERATION_KEY_PREFIX",
    }


def test_launcher_env_without_otel_unchanged(seeded_settings: Settings, tmp_path: Path) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    launch_id = uuid4()
    expected = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "OPENCLAW_STATE_DIR": str(settings.resolved_openclaw_state_dir),
        "CLAWBACK_TOKEN_FILE": str(settings.token_file),
        "CLAWBACK_OPERATION_KEY_PREFIX": f"live-{launch_id.hex[:12]}-",
    }
    assert build_launcher_env(settings, launch_id) == expected
    partial = dataclasses.replace(settings, otel_traces_endpoint="https://otlp.example.invalid/v1/traces")
    assert build_launcher_env(partial, launch_id) == expected


def test_launcher_env_points_second_instance_at_its_own_controller(
    seeded_settings: Settings, tmp_path: Path
) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    second = dataclasses.replace(settings, instance_name="clawback-sentry", port=8766)
    env = build_launcher_env(second, uuid4())
    assert env["CLAWBACK_API_URL"] == "http://127.0.0.1:8766"
    assert "CLAWBACK_API_URL" not in build_launcher_env(settings, uuid4())


def test_launcher_env_with_otel_sets_tracing_and_hides_header(
    seeded_settings: Settings, tmp_path: Path
) -> None:
    headers_file = tmp_path / "otel-headers"
    header_value = "x-sentry-auth=Sentry sentry_key=CHANGE_ME_SENTRY_KEY"
    headers_file.write_text(header_value + "\n", encoding="utf-8")
    os.chmod(headers_file, 0o600)
    endpoint = "https://otlp.example.invalid/api/1/otlp/v1/traces"
    settings = _live_settings(
        seeded_settings,
        tmp_path,
        _quick_binary(tmp_path),
        otel_traces_endpoint=endpoint,
        otel_headers_file=headers_file,
    )
    launch_id = uuid4()
    env = build_launcher_env(settings, launch_id)
    span_id = hashlib.sha256(f"clawback-launch:{launch_id}".encode()).hexdigest()[:16]
    assert env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == endpoint
    assert env["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] == header_value
    assert env["OTEL_SERVICE_NAME"] == "clawback-openclaw"
    assert env["TRACEPARENT"] == f"00-{launch_id.hex}-{span_id}-01"
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == f"clawback.launch_id={launch_id}"
    assert len(env) == 10
    serialised = json.dumps(env)
    logged = Redactor(settings).text(serialised)
    assert "CHANGE_ME_SENTRY_KEY" not in logged
    assert "sentry_key=[redacted]" in logged
    assert "CHANGE_ME_SENTRY_KEY" not in render_message_template(str(uuid4()))


def test_launcher_timeout_kills_process_group_and_marks_interrupted(
    seeded_settings: Settings, database: Database, tmp_path: Path
) -> None:
    pids_path = tmp_path / "pids.txt"
    script = _fake_openclaw(
        tmp_path / "openclaw-sleeper",
        "\n".join(
            [
                f"echo \"$$\" > {shlex.quote(str(pids_path))}",
                "sleep 30 &",
                "child=$!",
                f"echo \"$child\" >> {shlex.quote(str(pids_path))}",
                "wait \"$child\"",
            ]
        )
        + "\n",
    )
    settings = _live_settings(seeded_settings, tmp_path, script, live_timeout_seconds=1.0)
    controller = make_controller(settings)
    service = RunService(settings, database, runtime_factory=controller)
    challenge = create_challenge(service, seed="live-timeout-seed-01", key="live-timeout-challenge-01")
    challenge_id = UUID(str(challenge["id"]))
    status_code, run_body, _created = service.create_run(
        CreateRunRequest(challenge_id=challenge_id, target_hours=24, operation_key="live-timeout-run-01")
    )
    assert status_code == 201
    run_id = UUID(str(run_body["run"]["id"]))
    launch_id = uuid4()
    with database.session() as conn:
        conn.execute(
            """
            INSERT INTO live_launches (id, created_at, client_ip_hash, challenge_id, run_id, status)
            VALUES (%s, %s, %s, %s, NULL, 'starting')
            """,
            (str(launch_id), utcnow(), "a" * 64, str(challenge_id)),
        )
    launcher = LiveLauncher(settings, database, lambda: service)
    launcher.run(launch_id, challenge_id)
    rows = {str(row["id"]): row for row in _launch_rows(database)}
    launch_row = rows[str(launch_id)]
    assert launch_row["status"] == "interrupted"
    assert launch_row["finished_at"] is not None
    assert str(launch_row["run_id"]) == str(run_id)
    detail = service.get_run_detail(run_id)
    assert detail["run"]["status"] == "interrupted"
    assert detail["verdict"]["outcome"] == "interrupted"
    assert detail["challenge"]["status"] == "revealed"
    pids = [int(line) for line in pids_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(pids) == 2
    deadline = time.monotonic() + 3.0
    remaining: list[int] = []
    while time.monotonic() < deadline:
        remaining = []
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            remaining.append(pid)
        if not remaining:
            break
        time.sleep(0.05)
    assert remaining == []


def test_forwarded_for_trusted_only_from_loopback(
    seeded_settings: Settings, database: Database, tmp_path: Path
) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    loopback_hash = hash_client_ip(settings, "203.0.113.7")
    direct_hash = hash_client_ip(settings, "198.51.100.9")
    assert loopback_hash != direct_hash

    controller = make_controller(settings)
    with _client(settings, controller, peer="127.0.0.1") as client:
        accepted = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE},
            headers={"X-Forwarded-For": "203.0.113.7"},
        )
        assert accepted.status_code == 202
        _wait_launch_finished(database, accepted.json()["launch"]["id"])
    rows = _launch_rows(database)
    assert rows[-1]["client_ip_hash"] == loopback_hash

    with _client(settings, make_controller(settings), peer="198.51.100.9") as client:
        accepted = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE},
            headers={"X-Forwarded-For": "203.0.113.7"},
        )
        assert accepted.status_code == 202
        _wait_launch_finished(database, accepted.json()["launch"]["id"])
    rows = _launch_rows(database)
    assert rows[-1]["client_ip_hash"] == direct_hash
    assert rows[-1]["client_ip_hash"] != loopback_hash


def test_client_ip_stored_hashed(seeded_settings: Settings, database: Database, tmp_path: Path) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    controller = make_controller(settings)
    raw_ip = "203.0.113.9"
    with _client(settings, controller) as client:
        response = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE},
            headers={"X-Forwarded-For": raw_ip},
        )
        assert response.status_code == 202
        assert raw_ip not in response.text
        _wait_launch_finished(database, response.json()["launch"]["id"])
        second = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert second.status_code == 202
        _wait_launch_finished(database, second.json()["launch"]["id"])
    rows = _launch_rows(database)
    assert len(rows) == 2
    for row in rows:
        digest = str(row["client_ip_hash"])
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
        assert raw_ip not in json.dumps(row, default=str)
    assert rows[0]["client_ip_hash"] == hash_client_ip(settings, raw_ip)
    assert rows[0]["client_ip_hash"] != hashlib.sha256(raw_ip.encode("utf-8")).hexdigest()
    assert rows[0]["client_ip_hash"] != rows[1]["client_ip_hash"]


def test_wrong_code_lockout_per_ip(seeded_settings: Settings, database: Database, tmp_path: Path) -> None:
    settings = _live_settings(
        seeded_settings,
        tmp_path,
        _quick_binary(tmp_path),
        live_per_ip_hourly=3,
        live_daily_cap=25,
    )
    controller = make_controller(settings)
    with _client(settings, controller) as client:
        headers = {"X-Forwarded-For": "203.0.113.20"}
        messages: set[str] = set()
        for _ in range(WRONG_CODE_LOCKOUT):
            response = client.post(
                "/api/live-challenges",
                json={"access_code": "wrong-code-000000000000000000000"},
                headers=headers,
            )
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "invalid_access_code"
            messages.add(str(response.json()["error"]["message"]))
        assert _count(database, "live_launches") == WRONG_CODE_LOCKOUT
        locked = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE}, headers=headers)
        assert locked.status_code == 403
        assert locked.json()["error"]["code"] == "invalid_access_code"
        messages.add(str(locked.json()["error"]["message"]))
        assert len(messages) == 1
        assert _count(database, "challenges") == 0
        other = client.post(
            "/api/live-challenges",
            json={"access_code": ACCESS_CODE},
            headers={"X-Forwarded-For": "203.0.113.21"},
        )
        assert other.status_code == 202
        _wait_launch_finished(database, other.json()["launch"]["id"])


def test_refuses_launch_when_disk_low(
    seeded_settings: Settings,
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    monkeypatch.setattr("clawback.live.free_disk_bytes", lambda _path: 1024)
    controller = make_controller(settings)
    with _client(settings, controller) as client:
        response = client.post("/api/live-challenges", json={"access_code": ACCESS_CODE})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "live_insufficient_disk"
    assert _count(database, "live_launches") == 0
    assert _count(database, "challenges") == 0


def test_live_request_body_size_limit(
    seeded_settings: Settings, database: Database, tmp_path: Path
) -> None:
    settings = _live_settings(seeded_settings, tmp_path, _quick_binary(tmp_path))
    controller = make_controller(settings)
    with _client(settings, controller) as client:
        small_url = client.post(
            "/api/live-challenges",
            content=b'{"access_code":"' + b"x" * 5000 + b'"}',
            headers={"Content-Type": "application/json"},
        )
        assert small_url.status_code == 413
        assert small_url.json()["error"]["code"] == "payload_too_large"
        other_url = client.post(
            "/api/challenges",
            content=b'{"mode":"random","operation_key":"body-limit-001","pad":"' + b"y" * 70000 + b'"}',
            headers={"Content-Type": "application/json", **AUTH},
        )
        assert other_url.status_code == 413
        assert other_url.json()["error"]["code"] == "payload_too_large"
    assert _count(database, "live_launches") == 0
    assert _count(database, "challenges") == 0
