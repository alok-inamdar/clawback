"""Docker command boundaries, scoped cleanup on timeout and cleanup blocking."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from conftest import (
    api_error,
    create_clean_run,
    executor_for,
    make_controller,
    request_attempt,
)

from clawback.config import Settings
from clawback.contracts import CreateAttemptRequest
from clawback.runs import RunService
from clawback.runtime import (
    AttemptContext,
    AttemptTimeout,
    CleanupError,
    CommandResult,
    DockerRuntime,
    IsolationError,
    build_stage_tar,
    resource_names,
)
from clawback.store import Database


def test_scoped_cleanup_on_timeout(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    controller.fail_mode = "timeout_restore"
    service = RunService(seeded_settings, database, runtime_factory=controller)
    executor = executor_for(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="clean", key="timeout-run-001")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    attempt = request_attempt(service, executor, run_id, day0, "newest_first", "timeout-attempt-01")
    assert attempt["outcome"] == "infra_error"
    assert attempt["error_category"] == "attempt_timeout"
    assert attempt["cleanup_status"] == "ok"
    assert controller.cleanup_scope_calls == [(str(run_id), str(attempt["id"]))]
    failed_check = next(c for c in attempt["checks"] if c["outcome"] == "fail")
    assert failed_check["error_category"] == "attempt_timeout"
    assert failed_check["recommended_action"]
    after = service.get_run_detail(run_id)
    action = after["next"]["actions"][0]
    assert action["action"] == "attempt"
    assert action["candidate_id"] == day0 and action["retry"] == 1
    assert after["inventory"][0]["verification"]["state"] == "infra_error"

    # Runtime-level check: cleanup commands carry all three scope labels and never prune.
    run_uuid = uuid4()
    attempt_uuid = uuid4()
    container_id = "a" * 64
    network_id = "b" * 64
    volume_name = f"clawback-{attempt_uuid.hex[:12]}-stage"
    commands: list[list[str]] = []
    state = {"containers": 1, "networks": 1, "volumes": 1}

    def runner(args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None) -> CommandResult:
        commands.append(args)
        if args[:2] == ["docker", "info"]:
            return CommandResult(0, b"29.8.2\n")
        if args[:2] == ["docker", "ps"]:
            if "-aq" in args and state["containers"] > 0:
                return CommandResult(0, (container_id + "\n").encode())
            return CommandResult(0, b"")
        if args[:2] == ["docker", "rm"]:
            state["containers"] = 0
            return CommandResult(0, b"")
        if args[:3] == ["docker", "network", "ls"]:
            if state["networks"] > 0:
                return CommandResult(0, (network_id + "\n").encode())
            return CommandResult(0, b"")
        if args[:3] == ["docker", "network", "rm"]:
            state["networks"] = 0
            return CommandResult(0, b"")
        if args[:3] == ["docker", "volume", "ls"]:
            if state["volumes"] > 0:
                return CommandResult(0, (volume_name + "\n").encode())
            return CommandResult(0, b"")
        if args[:3] == ["docker", "volume", "rm"]:
            state["volumes"] = 0
            return CommandResult(0, b"")
        return CommandResult(0, b"")

    runtime = DockerRuntime(seeded_settings, runner=runner)
    removed = runtime.cleanup_scope(run_uuid, attempt_uuid)
    assert removed == {"containers": 1, "networks": 1, "volumes": 1}
    joined = [" ".join(cmd) for cmd in commands]
    assert not any("prune" in line for line in joined)
    for line in joined:
        if "ps -aq" in line or "network ls -q" in line or "volume ls -q" in line:
            assert "label=clawback.project=clawback" in line
            assert f"label=clawback.run={run_uuid}" in line
            assert f"label=clawback.attempt={attempt_uuid}" in line
    assert ["docker", "rm", "-f", "-v", container_id] in commands
    for cmd in commands:
        if cmd[:2] == ["docker", "rm"]:
            assert "-v" in cmd
    assert ["docker", "network", "rm", network_id] in commands
    assert ["docker", "volume", "rm", volume_name] in commands

    def timing_out_runner(
        args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None
    ) -> CommandResult:
        raise subprocess.TimeoutExpired(args, timeout)

    timing_out_runtime = DockerRuntime(seeded_settings, runner=timing_out_runner)
    with pytest.raises(AttemptTimeout):
        timing_out_runtime.check_available()

    # Transient Docker timeouts during scoped cleanup must not strand labelled resources.
    transient = {"containers": 1, "networks": 1, "volumes": 1, "ps_timeouts": 1, "rm_timeouts": 1}
    transient_commands: list[list[str]] = []

    def transient_runner(
        args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None
    ) -> CommandResult:
        transient_commands.append(args)
        if args[:2] == ["docker", "ps"]:
            if transient["ps_timeouts"] > 0:
                transient["ps_timeouts"] -= 1
                raise subprocess.TimeoutExpired(args, timeout)
            if transient["containers"] > 0:
                return CommandResult(0, (container_id + "\n").encode())
            return CommandResult(0, b"")
        if args[:2] == ["docker", "rm"]:
            if transient["rm_timeouts"] > 0:
                transient["rm_timeouts"] -= 1
                raise subprocess.TimeoutExpired(args, timeout)
            transient["containers"] = 0
            return CommandResult(0, b"")
        if args[:3] == ["docker", "network", "ls"]:
            if transient["networks"] > 0:
                return CommandResult(0, (network_id + "\n").encode())
            return CommandResult(0, b"")
        if args[:3] == ["docker", "network", "rm"]:
            transient["networks"] = 0
            return CommandResult(0, b"")
        if args[:3] == ["docker", "volume", "ls"]:
            if transient["volumes"] > 0:
                return CommandResult(0, (volume_name + "\n").encode())
            return CommandResult(0, b"")
        if args[:3] == ["docker", "volume", "rm"]:
            transient["volumes"] = 0
            return CommandResult(0, b"")
        return CommandResult(0, b"")

    transient_runtime = DockerRuntime(seeded_settings, runner=transient_runner, sleep=lambda _delay: None)
    assert transient_runtime.cleanup_scope(run_uuid, attempt_uuid) == {
        "containers": 1,
        "networks": 1,
        "volumes": 1,
    }
    assert transient["ps_timeouts"] == 0 and transient["rm_timeouts"] == 0
    assert not any("prune" in " ".join(cmd) for cmd in transient_commands)
    for cmd in transient_commands:
        if cmd[:3] in (["docker", "network", "ls"], ["docker", "volume", "ls"]) or cmd[:2] == ["docker", "ps"]:
            assert "label=clawback.project=clawback" in " ".join(cmd)
            assert f"label=clawback.run={run_uuid}" in " ".join(cmd)
            assert f"label=clawback.attempt={attempt_uuid}" in " ".join(cmd)

    permanent_calls = {"count": 0}

    def always_timing_out_runner(
        args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None
    ) -> CommandResult:
        permanent_calls["count"] += 1
        raise subprocess.TimeoutExpired(args, timeout)

    permanent_runtime = DockerRuntime(
        seeded_settings, runner=always_timing_out_runner, sleep=lambda _delay: None
    )
    with pytest.raises(CleanupError):
        permanent_runtime.cleanup_scope(run_uuid, attempt_uuid)
    assert permanent_calls["count"] <= 3


def test_runtime_labels_follow_instance_name(settings: Settings, tmp_path: Path) -> None:
    custom = dataclasses.replace(settings, instance_name="clawback-sentry")
    run_id = uuid4()
    attempt_id = uuid4()
    stale_run_id = uuid4()
    stale_container = "a" * 64
    other_instance_container = "b" * 64
    staging = tmp_path / "stage"
    (staging / "documents").mkdir(parents=True)
    (staging / "dump.pgcustom").write_bytes(b"PGDMP-test")
    ctx = AttemptContext(
        run_id=run_id,
        attempt_id=attempt_id,
        staging_dir=staging,
        manifest={"known_invoice_id": str(uuid4())},
        deadline=10**9,
        names=resource_names(attempt_id),
    )
    commands: list[list[str]] = []
    state = {"cleanup_listed": False}

    def runner(args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None) -> CommandResult:
        commands.append(args)
        if args[:2] == ["docker", "info"]:
            return CommandResult(0, b"29.8.2\n")
        if args[:2] == ["docker", "ps"]:
            if state["cleanup_listed"] and f"label={custom.project_label}" in args:
                state["cleanup_listed"] = False
                return CommandResult(0, (stale_container + "\n" + other_instance_container + "\n").encode())
            return CommandResult(0, b"")
        if args[:4] == ["docker", "container", "inspect", stale_container]:
            labels_map = {"clawback.project": "clawback-sentry", "clawback.run": str(stale_run_id)}
            return CommandResult(0, json.dumps([{"Config": {"Labels": labels_map}, "Name": "/c"}]).encode())
        if args[:4] == ["docker", "container", "inspect", other_instance_container]:
            labels_map = {"clawback.project": "clawback", "clawback.run": str(stale_run_id)}
            return CommandResult(0, json.dumps([{"Config": {"Labels": labels_map}, "Name": "/c"}]).encode())
        if args[:2] == ["docker", "rm"]:
            return CommandResult(0, b"")
        if args[:3] == ["docker", "network", "create"]:
            return CommandResult(0, b"")
        if args[:3] == ["docker", "volume", "create"]:
            return CommandResult(0, b"")
        return CommandResult(0, b"")

    runtime = DockerRuntime(custom, runner=runner, disk_free_fn=lambda: 10**12)
    runtime.check_available()
    runtime.create_network(ctx)
    runtime.create_volume(ctx)
    state["cleanup_listed"] = True
    removed = runtime.cleanup_orphans(set())
    assert removed == {"containers": 1, "networks": 0, "volumes": 0}

    assert any(f"label={custom.project_label}" in cmd for cmd in commands)
    assert all("label=clawback.project=clawback" not in cmd for cmd in commands)
    create_network_cmd = next(cmd for cmd in commands if cmd[:3] == ["docker", "network", "create"])
    assert custom.project_label in create_network_cmd
    assert ["docker", "rm", "-f", "-v", stale_container] in commands
    assert all(other_instance_container not in cmd for cmd in commands if cmd[:2] == ["docker", "rm"])


def test_cleanup_failure_blocks_retry(seeded_settings: Settings, database: Database) -> None:
    controller = make_controller(seeded_settings)
    controller.cleanup_fail_remaining = 1
    service = RunService(seeded_settings, database, runtime_factory=controller)
    executor = executor_for(seeded_settings, database, controller)
    run_id = create_clean_run(service, scenario="standard", key="cleanup-run-0001")
    detail = service.get_run_detail(run_id)
    day0 = detail["inventory"][0]["id"]
    first = request_attempt(service, executor, run_id, day0, "newest_first", "cleanup-attempt-01")
    assert first["outcome"] == "infra_error"
    assert first["error_category"] == "cleanup_failed"
    assert first["cleanup_status"] == "failed"
    blocked = service.get_run_detail(run_id)
    assert blocked["cleanup_blocked"] is True
    assert blocked["next"]["actions"] == []
    assert blocked["next"]["blocked_reason"] == "cleanup_blocked"
    error = api_error(
        service.create_attempt,
        run_id,
        CreateAttemptRequest(
            candidate_id=UUID(day0), operation_key="cleanup-attempt-02", reason_code="retry_infra_error"
        ),
    )
    assert error.status_code == 409
    assert error.code == "cleanup_blocked"
    reconciled = service.reconcile_cleanup()
    assert reconciled["ok"] is True
    assert str(first["id"]) in reconciled["cleaned_attempt_ids"]
    unblocked = service.get_run_detail(run_id)
    assert unblocked["cleanup_blocked"] is False
    action = unblocked["next"]["actions"][0]
    assert action["action"] == "attempt"
    assert action["candidate_id"] == day0
    assert action["retry"] == 1
    retry = request_attempt(service, executor, run_id, day0, "retry_infra_error", "cleanup-attempt-02")
    assert retry["outcome"] == "failed"
    assert retry["error_category"] == "missing_document"
    assert retry["cleanup_status"] == "ok"


def test_no_host_ports_or_socket(settings: Settings, tmp_path: Path) -> None:
    run_id = uuid4()
    attempt_id = uuid4()
    staging = tmp_path / "stage"
    (staging / "documents").mkdir(parents=True)
    (staging / "dump.pgcustom").write_bytes(b"PGDMP-test")
    (staging / "documents" / "INV-2026-0001.pdf").write_bytes(b"%PDF-1.4 test")
    tar_bytes = build_stage_tar(staging)
    assert b"documents/INV-2026-0001.pdf" in tar_bytes

    names = resource_names(attempt_id)
    ctx = AttemptContext(
        run_id=run_id,
        attempt_id=attempt_id,
        staging_dir=staging,
        manifest={"known_invoice_id": str(uuid4())},
        deadline=10**9,
        names=names,
    )
    commands: list[list[str]] = []
    probe_payload = {
        "health_status": 200,
        "list_status": 200,
        "list_invoice_ids": [],
        "download_status": 404,
        "download_invoice_id": ctx.manifest["known_invoice_id"],
        "download_size": 0,
        "download_sha256": "",
        "download_bytes_b64": "",
    }

    def runner(args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None) -> CommandResult:
        commands.append(args)
        if args[:2] == ["docker", "info"]:
            return CommandResult(0, b"29.8.2\n")
        if "pg_isready" in args:
            return CommandResult(0, b"")
        if "invoice_app.py" in args and "probe" in args:
            return CommandResult(0, (json.dumps(probe_payload) + "\n").encode())
        return CommandResult(0, b"")

    runtime = DockerRuntime(settings, runner=runner)
    runtime.check_available()
    runtime.create_network(ctx)
    runtime.create_volume(ctx)
    runtime.stage_files(ctx)
    runtime.start_postgres(ctx, "superuserpassword0123456789abcdef")
    runtime.wait_postgres(ctx)
    runtime.configure_database(ctx, "ownerpassword0123456789abcdef", "apppassword0123456789abcdef")
    runtime.restore_dump(ctx, "ownerpassword0123456789abcdef")
    runtime.apply_readonly_grants(ctx)
    runtime.start_app(ctx, "apppassword0123456789abcdef")
    probe = runtime.run_probe(ctx, ctx.manifest["known_invoice_id"])
    assert probe["download_status"] == 404

    isready_cmd = next(cmd for cmd in commands if "pg_isready" in cmd)
    assert isready_cmd[isready_cmd.index("-h") + 1] == "127.0.0.1"
    assert isready_cmd[isready_cmd.index("-p") + 1] == "5432"
    run_commands = [cmd for cmd in commands if cmd[:2] == ["docker", "run"]]
    assert run_commands, "expected docker run commands"
    for cmd in run_commands:
        assert "-p" not in cmd and "--publish" not in cmd
        assert not any(arg.startswith("--publish=") for arg in cmd)
        assert "--privileged" not in cmd
        assert not any("docker.sock" in arg for arg in cmd)
        if "--network" in cmd:
            assert cmd[cmd.index("--network") + 1] != "host"
        for flag in ("--memory", "--cpus", "--pids-limit", "--security-opt"):
            assert flag in cmd, (flag, cmd)
        assert "no-new-privileges:true" in cmd
    network_cmd = next(cmd for cmd in commands if cmd[:3] == ["docker", "network", "create"])
    assert "--internal" in network_cmd
    network_cmd_text = " ".join(network_cmd)
    assert f"clawback.run={run_id}" in network_cmd_text
    assert f"clawback.attempt={attempt_id}" in network_cmd_text
    stage_cmd = next(cmd for cmd in run_commands if "tar" in cmd)
    assert cmd_network_is(stage_cmd, "none")
    restore_cmd = next(cmd for cmd in run_commands if "pg_restore" in cmd)
    assert "readonly" in restore_cmd[restore_cmd.index("--mount") + 1]
    assert cmd_network_is(restore_cmd, names.network)
    app_cmd = next(cmd for cmd in run_commands if cmd[-1] == settings.invoice_app_image)
    assert "--read-only" in app_cmd
    assert "readonly" in app_cmd[app_cmd.index("--mount") + 1]
    assert "PGUSER=clawback_app" in app_cmd
    assert not any("--env-file" in cmd for cmd in run_commands)
    with pytest.raises(IsolationError):
        runtime.check_isolation_boundaries(["docker", "run", "-p", "5432:5432", "postgres:16-alpine"])
    with pytest.raises(IsolationError):
        runtime.check_isolation_boundaries(
            ["docker", "run", "-v", "/var/run/docker.sock:/var/run/docker.sock", "alpine"]
        )
    with pytest.raises(IsolationError):
        runtime.check_isolation_boundaries(["docker", "run", "--network", "host", "alpine"])


def cmd_network_is(command: list[str], expected: str) -> bool:
    if "--network" not in command:
        return False
    return command[command.index("--network") + 1] == expected


def test_drill_containers_have_resource_and_privilege_limits(settings: Settings, tmp_path: Path) -> None:
    run_id = uuid4()
    attempt_id = uuid4()
    staging = tmp_path / "stage"
    (staging / "documents").mkdir(parents=True)
    (staging / "dump.pgcustom").write_bytes(b"PGDMP-test")
    (staging / "documents" / "INV-2026-0001.pdf").write_bytes(b"%PDF-1.4 test")
    ctx = AttemptContext(
        run_id=run_id,
        attempt_id=attempt_id,
        staging_dir=staging,
        manifest={"known_invoice_id": str(uuid4())},
        deadline=10**9,
        names=resource_names(attempt_id),
    )
    commands: list[list[str]] = []
    probe_payload = {
        "health_status": 200,
        "list_status": 200,
        "list_invoice_ids": [],
        "download_status": 404,
        "download_invoice_id": ctx.manifest["known_invoice_id"],
        "download_size": 0,
        "download_sha256": "",
        "download_bytes_b64": "",
    }

    def runner(args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None) -> CommandResult:
        commands.append(args)
        if args[:2] == ["docker", "info"]:
            return CommandResult(0, b"29.8.2\n")
        if args[:2] == ["docker", "ps"]:
            return CommandResult(0, b"")
        if "invoice_app.py" in args and "probe" in args:
            return CommandResult(0, (json.dumps(probe_payload) + "\n").encode())
        return CommandResult(0, b"")

    runtime = DockerRuntime(settings, runner=runner, disk_free_fn=lambda: 10**12)
    runtime.check_available()
    runtime.create_network(ctx)
    runtime.create_volume(ctx)
    runtime.stage_files(ctx)
    runtime.start_postgres(ctx, "superuserpassword0123456789abcdef")
    runtime.wait_postgres(ctx)
    runtime.configure_database(ctx, "ownerpassword0123456789abcdef", "apppassword0123456789abcdef")
    runtime.restore_dump(ctx, "ownerpassword0123456789abcdef")
    runtime.apply_readonly_grants(ctx)
    runtime.start_app(ctx, "apppassword0123456789abcdef")
    runtime.run_probe(ctx, ctx.manifest["known_invoice_id"])

    run_commands = [cmd for cmd in commands if cmd[:2] == ["docker", "run"]]
    assert len(run_commands) >= 5
    for cmd in run_commands:
        assert "--memory" in cmd and "--cpus" in cmd and "--pids-limit" in cmd, cmd
        memory = cmd[cmd.index("--memory") + 1]
        cpus = cmd[cmd.index("--cpus") + 1]
        pids = int(cmd[cmd.index("--pids-limit") + 1])
        assert memory.endswith("m") and int(memory[:-1]) <= 512, cmd
        assert float(cpus) <= 1.0, cmd
        assert pids <= 256, cmd
        assert "--cap-drop" in cmd and cmd[cmd.index("--cap-drop") + 1] == "ALL", cmd
        assert "--security-opt" in cmd and "no-new-privileges:true" in cmd, cmd
        assert f"clawback.run={run_id}" in cmd and f"clawback.attempt={attempt_id}" in cmd, cmd
        assert "-p" not in cmd and "--publish" not in cmd and "--privileged" not in cmd, cmd
        assert "--network" in cmd, cmd
    for cmd in run_commands:
        role = "probe" if "probe" in cmd else ""
        if "tar" in cmd:
            role = "stage"
        elif "pg_restore" in cmd:
            role = "restore"
        elif cmd[-1] == settings.invoice_app_image and not role:
            role = "app"
        elif cmd[-1] == settings.postgres_image and "pg_restore" not in cmd and "tar" not in cmd:
            role = "postgres"
        if role in ("stage", "app", "probe"):
            assert "--read-only" in cmd, (role, cmd)
    network_cmd = next(cmd for cmd in commands if cmd[:3] == ["docker", "network", "create"])
    assert "--internal" in network_cmd

    low_disk = DockerRuntime(
        settings, runner=runner, disk_free_fn=lambda: settings.live_min_free_disk_bytes - 1
    )
    with pytest.raises(IsolationError):
        low_disk.check_available()

    def crowded_runner(
        args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None
    ) -> CommandResult:
        if args[:2] == ["docker", "info"]:
            return CommandResult(0, b"29.8.2\n")
        if args[:2] == ["docker", "ps"]:
            return CommandResult(0, (("\n".join(["a" * 64] * (settings.max_labelled_containers + 1))) + "\n").encode())
        return CommandResult(0, b"")

    crowded = DockerRuntime(settings, runner=crowded_runner, disk_free_fn=lambda: 10**12)
    with pytest.raises(IsolationError):
        crowded.check_available()
