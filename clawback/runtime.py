"""Fixed Docker lifecycle for disposable, isolated recovery attempts.

Only argument arrays built here are passed to Docker. Attempts use a private
internal network, a labelled stage volume, fresh Postgres and invoice API
containers, and scoped label-based cleanup. No host ports are published and
no Docker socket is ever mounted.
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import subprocess
import tarfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from clawback.config import Settings, free_disk_bytes

JsonDict = dict[str, Any]

REQUIRED_TABLES = ("customers", "documents", "invoices")
_HEX_ID = re.compile(r"^[0-9a-f]{12,64}$")
_VOLUME_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_CONTAINER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")
_NETWORK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")
_MOUNT_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,160}$")
_FIXTURE_TOKEN = re.compile(r"^[0-9a-f]{16}$")


class RuntimeFailure(RuntimeError):
    """Base class for bounded infrastructure failures."""


class DockerUnavailable(RuntimeFailure):
    pass


class IsolationError(RuntimeFailure):
    pass


class AttemptTimeout(RuntimeFailure):
    pass


class ProbeTransportError(RuntimeFailure):
    pass


class CleanupError(RuntimeFailure):
    pass


class RestoreError(RuntimeFailure):
    def __init__(self, message: str, *, infra: bool, category: str):
        super().__init__(message)
        self.infra = infra
        self.category = category


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


Runner = Callable[[list[str], float, bytes | None, dict[str, str] | None], CommandResult]


def _validate_uuid(value: UUID | str) -> str:
    return str(UUID(str(value)))


@dataclass(frozen=True)
class ResourceNames:
    short: str
    network: str
    volume: str
    db: str
    stage: str
    restore: str
    app: str
    probe: str


def resource_names(attempt_id: UUID) -> ResourceNames:
    short = attempt_id.hex[:12]
    return ResourceNames(
        short=short,
        network=f"clawback-{short}-net",
        volume=f"clawback-{short}-stage",
        db=f"clawback-{short}-db",
        stage=f"clawback-{short}-stage-tool",
        restore=f"clawback-{short}-restore",
        app=f"clawback-{short}-app",
        probe=f"clawback-{short}-probe",
    )


@dataclass(frozen=True)
class AttemptContext:
    run_id: UUID
    attempt_id: UUID
    staging_dir: Path
    manifest: JsonDict
    deadline: float
    names: ResourceNames


def labels(run_id: UUID, attempt_id: UUID, project_label: str) -> list[str]:
    return [
        "--label",
        project_label,
        "--label",
        f"clawback.run={_validate_uuid(run_id)}",
        "--label",
        f"clawback.attempt={_validate_uuid(attempt_id)}",
    ]


def build_stage_tar(staging_dir: Path) -> bytes:
    """Pack selected dump and documents with world-readable modes for read-only mounts."""
    root = staging_dir.resolve()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        entries: list[tuple[Path, str]] = []
        for path in sorted(root.rglob("*")):
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                raise IsolationError("Staging path escaped attempt directory.")
            if resolved.is_symlink():
                raise IsolationError("Staging directory must not contain symlinks.")
            entries.append((resolved, path.relative_to(root).as_posix()))
        seen_dirs: set[str] = set()
        for resolved, arcname in entries:
            parent = str(Path(arcname).parent)
            if parent not in (".", "") and parent not in seen_dirs:
                parts = parent.split("/")
                for index in range(1, len(parts) + 1):
                    sub = "/".join(parts[:index])
                    if sub in seen_dirs:
                        continue
                    seen_dirs.add(sub)
                    info = tarfile.TarInfo(sub)
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.uid = 0
                    info.gid = 0
                    info.mtime = 0
                    archive.addfile(info)
            if resolved.is_dir():
                continue
            if not resolved.is_file():
                raise IsolationError("Staging directory contains a non-regular file.")
            data = resolved.read_bytes()
            info = tarfile.TarInfo(arcname)
            info.size = len(data)
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _default_runner(
    args: list[str], timeout: float, input_bytes: bytes | None, env: dict[str, str] | None
) -> CommandResult:
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    try:
        completed = subprocess.run(
            args,
            input=input_bytes,
            capture_output=True,
            env=full_env,
            timeout=max(0.05, timeout),
            check=False,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise DockerUnavailable("docker_cli_missing") from exc
    except subprocess.TimeoutExpired as exc:
        raise AttemptTimeout("docker_command_timeout") from exc
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


class DockerRuntime:
    """Owns every privileged Docker operation for the controller."""

    def __init__(
        self,
        settings: Settings,
        runner: Runner | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        disk_free_fn: Callable[[], int] | None = None,
    ):
        self.settings = settings
        self._runner = runner or _default_runner
        self._clock = clock
        self._sleep = sleep
        self._disk_free = disk_free_fn or (lambda: free_disk_bytes(settings.state_dir))

    def _run(
        self,
        args: list[str],
        *,
        deadline: float | None = None,
        timeout: float | None = None,
        input_bytes: bytes | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        self.check_isolation_boundaries(args)
        if deadline is not None:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise AttemptTimeout("attempt_deadline_exceeded")
            cap = remaining if timeout is None else min(timeout, remaining)
        else:
            cap = timeout if timeout is not None else self.settings.command_timeout_seconds
        try:
            return self._runner(["docker", *args], max(0.05, cap), input_bytes, env)
        except (AttemptTimeout, DockerUnavailable):
            raise
        except subprocess.TimeoutExpired as exc:
            raise AttemptTimeout("docker_command_timeout") from exc

    def check_available(self, deadline: float | None = None) -> str:
        result = self._run(
            ["info", "--format", "{{.ServerVersion}}"],
            deadline=deadline,
            timeout=12.0,
        )
        if result.returncode != 0:
            raise DockerUnavailable("docker_daemon_unavailable")
        version = result.stdout.decode("utf-8", "replace").strip()
        if not version:
            raise DockerUnavailable("docker_daemon_unavailable")
        if self._disk_free() < self.settings.live_min_free_disk_bytes:
            raise IsolationError("insufficient_free_disk")
        labelled = self._run(
            ["ps", "-aq", "--filter", f"label={self.settings.project_label}"],
            deadline=deadline,
            timeout=5.0,
        )
        if labelled.returncode != 0:
            raise DockerUnavailable("docker_daemon_unavailable")
        existing = [line for line in labelled.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        if len(existing) > self.settings.max_labelled_containers:
            raise IsolationError("too_many_labelled_containers")
        return version

    def _require(self, result: CommandResult, code: str, *, isolation: bool = False) -> CommandResult:
        if result.returncode != 0:
            if isolation:
                raise IsolationError(code)
            raise DockerUnavailable(code)
        return result

    def create_network(self, ctx: AttemptContext) -> None:
        names = ctx.names
        if not _NETWORK_NAME.match(names.network):
            raise IsolationError("invalid_network_name")
        args = [
            "network",
            "create",
            "--driver",
            "bridge",
            "--internal",
            *labels(ctx.run_id, ctx.attempt_id, self.settings.project_label),
            names.network,
        ]
        self._require(self._run(args, deadline=ctx.deadline), "network_create_failed", isolation=True)

    def create_volume(self, ctx: AttemptContext) -> None:
        names = ctx.names
        if not _VOLUME_NAME.match(names.volume):
            raise IsolationError("invalid_volume_name")
        args = [
            "volume",
            "create",
            *labels(ctx.run_id, ctx.attempt_id, self.settings.project_label),
            names.volume,
        ]
        self._require(self._run(args, deadline=ctx.deadline), "volume_create_failed", isolation=True)

    def stage_files(self, ctx: AttemptContext) -> None:
        names = ctx.names
        if not _CONTAINER_NAME.match(names.stage):
            raise IsolationError("invalid_stage_name")
        tar_bytes = build_stage_tar(ctx.staging_dir)
        args = [
            "run",
            "--rm",
            "-i",
            "--name",
            names.stage,
            *labels(ctx.run_id, ctx.attempt_id, self.settings.project_label),
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=8m",
            "--memory",
            "128m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "64",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CHOWN",
            "--cap-add",
            "DAC_OVERRIDE",
            "--cap-add",
            "FOWNER",
            "--security-opt",
            "no-new-privileges:true",
            "--mount",
            f"type=volume,source={names.volume},destination=/staging",
            self.settings.postgres_image,
            "tar",
            "-xf",
            "-",
            "-C",
            "/staging",
        ]
        self._require(
            self._run(args, deadline=ctx.deadline, input_bytes=tar_bytes),
            "stage_failed",
            isolation=True,
        )

    def start_postgres(self, ctx: AttemptContext, superuser_password: str) -> None:
        names = ctx.names
        if not _CONTAINER_NAME.match(names.db):
            raise IsolationError("invalid_db_name")
        args = [
            "run",
            "-d",
            "--name",
            names.db,
            *labels(ctx.run_id, ctx.attempt_id, self.settings.project_label),
            "--network",
            names.network,
            "--network-alias",
            "db",
            "--memory",
            "384m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "128",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CHOWN",
            "--cap-add",
            "DAC_OVERRIDE",
            "--cap-add",
            "FOWNER",
            "--cap-add",
            "SETGID",
            "--cap-add",
            "SETUID",
            "--security-opt",
            "no-new-privileges:true",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_USER=postgres",
            "-e",
            "POSTGRES_DB=postgres",
            "--tmpfs",
            "/var/run/postgresql:rw,noexec,nosuid,size=16m",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,noexec,nosuid,size=192m",
            self.settings.postgres_image,
        ]
        self._require(
            self._run(args, deadline=ctx.deadline, env={"POSTGRES_PASSWORD": superuser_password}),
            "postgres_start_failed",
        )

    def wait_postgres(self, ctx: AttemptContext) -> None:
        names = ctx.names
        while True:
            if self._clock() >= ctx.deadline:
                raise AttemptTimeout("postgres_ready_timeout")
            result = self._run(
                ["exec", names.db, "pg_isready", "-h", "127.0.0.1", "-p", "5432", "-U", "postgres", "-q"],
                deadline=ctx.deadline,
                timeout=3.0,
            )
            if result.returncode == 0:
                return
            self._sleep(0.3)

    def _exec_psql(
        self,
        ctx: AttemptContext,
        names: ResourceNames,
        *,
        database: str,
        sql: str,
        tuples_only: bool = False,
    ) -> CommandResult:
        args = [
            "exec",
            "-i",
            names.db,
            "psql",
            "-U",
            "postgres",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
        ]
        if tuples_only:
            args.append("-tA")
        args.extend(["-f", "-"])
        return self._run(args, deadline=ctx.deadline, input_bytes=sql.encode("utf-8"))

    def configure_database(self, ctx: AttemptContext, owner_password: str, app_password: str) -> None:
        names = ctx.names
        if not re.fullmatch(r"[A-Za-z0-9]{16,64}", owner_password) or not re.fullmatch(
            r"[A-Za-z0-9]{16,64}", app_password
        ):
            raise IsolationError("invalid_ephemeral_password")
        sql = "\n".join(
            [
                f"CREATE ROLE clawback_owner LOGIN PASSWORD '{owner_password}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;",
                f"CREATE ROLE clawback_app LOGIN PASSWORD '{app_password}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;",
                "CREATE DATABASE invoices OWNER clawback_owner;",
                "REVOKE ALL ON DATABASE invoices FROM PUBLIC;",
                "GRANT CONNECT ON DATABASE invoices TO clawback_owner;",
                "GRANT CONNECT ON DATABASE invoices TO clawback_app;",
            ]
        )
        result = self._exec_psql(ctx, names, database="postgres", sql=sql)
        self._require(result, "database_configure_failed", isolation=True)

    def restore_dump(self, ctx: AttemptContext, owner_password: str) -> None:
        names = ctx.names
        if not _CONTAINER_NAME.match(names.restore):
            raise IsolationError("invalid_restore_name")
        args = [
            "run",
            "--rm",
            "--name",
            names.restore,
            *labels(ctx.run_id, ctx.attempt_id, self.settings.project_label),
            "--network",
            names.network,
            "--memory",
            "256m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "128",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--mount",
            f"type=volume,source={names.volume},destination=/staging,readonly",
            "-e",
            "PGPASSWORD",
            "-e",
            "PGHOST=db",
            "-e",
            "PGPORT=5432",
            "-e",
            "PGDATABASE=invoices",
            "-e",
            "PGUSER=clawback_owner",
            self.settings.postgres_image,
            "pg_restore",
            "--no-owner",
            "--no-privileges",
            "--exit-on-error",
            "--single-transaction",
            "-d",
            "invoices",
            "/staging/dump.pgcustom",
        ]
        result = self._run(args, deadline=ctx.deadline, env={"PGPASSWORD": owner_password})
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", "replace").lower()
            infra_markers = (
                "could not connect",
                "connection refused",
                "connection to server",
                "no such container",
                "cannot connect",
                "docker daemon",
                "network",
                "i/o timeout",
                "context deadline",
            )
            if any(marker in stderr for marker in infra_markers):
                raise RestoreError("restore_infrastructure_failed", infra=True, category="infra_unavailable")
            raise RestoreError("restore_command_failed", infra=False, category="restore_failed")

    def apply_readonly_grants(self, ctx: AttemptContext) -> None:
        names = ctx.names
        sql = "\n".join(
            [
                "REVOKE ALL ON SCHEMA public FROM PUBLIC;",
                "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;",
                "GRANT USAGE ON SCHEMA public TO clawback_app;",
                "GRANT SELECT ON ALL TABLES IN SCHEMA public TO clawback_app;",
                "REVOKE CREATE ON SCHEMA public FROM clawback_app;",
            ]
        )
        result = self._exec_psql(ctx, names, database="invoices", sql=sql)
        if result.returncode != 0:
            raise RestoreError("readonly_grants_failed", infra=False, category="restore_failed")

    def _query_json(self, ctx: AttemptContext, names: ResourceNames, sql: str) -> Any:
        result = self._exec_psql(ctx, names, database="invoices", sql=sql + ";\n", tuples_only=True)
        if result.returncode != 0:
            raise DockerUnavailable("database_observation_failed")
        text = result.stdout.decode("utf-8", "replace").strip()
        return json.loads(text) if text else None

    def observe_database(self, ctx: AttemptContext) -> JsonDict:
        names = ctx.names
        tables_raw = self._query_json(
            ctx,
            names,
            "SELECT coalesce(json_agg(table_name ORDER BY table_name), '[]'::json) "
            "FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'",
        )
        tables = [str(t) for t in tables_raw] if isinstance(tables_raw, list) else []
        if any(t not in tables for t in REQUIRED_TABLES):
            return {"tables": tables}
        observation = self._query_json(
            ctx,
            names,
            """
            SELECT json_build_object(
                'tables', (SELECT coalesce(json_agg(table_name ORDER BY table_name), '[]'::json)
                           FROM information_schema.tables
                           WHERE table_schema = 'public' AND table_type = 'BASE TABLE'),
                'customer_count', (SELECT count(*) FROM customers),
                'invoice_count', (SELECT count(*) FROM invoices),
                'total_cents', (SELECT coalesce(sum(total_cents), 0) FROM invoices),
                'invoices', (SELECT coalesce(json_agg(json_build_object(
                    'invoice_id', id::text, 'total_cents', total_cents) ORDER BY id), '[]'::json)
                    FROM invoices),
                'foreign_key_violations', (
                    (SELECT count(*) FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id WHERE c.id IS NULL)
                    + (SELECT count(*) FROM documents d LEFT JOIN invoices i ON i.id = d.invoice_id WHERE i.id IS NULL)
                ),
                'documents', (SELECT coalesce(json_agg(json_build_object(
                    'invoice_id', invoice_id::text, 'filename', filename) ORDER BY invoice_id, filename), '[]'::json)
                    FROM documents)
            )
            """,
        )
        if not isinstance(observation, dict):
            raise DockerUnavailable("database_observation_failed")
        return observation

    def start_app(self, ctx: AttemptContext, app_password: str) -> None:
        names = ctx.names
        if not _CONTAINER_NAME.match(names.app):
            raise IsolationError("invalid_app_name")
        args = [
            "run",
            "-d",
            "--name",
            names.app,
            *labels(ctx.run_id, ctx.attempt_id, self.settings.project_label),
            "--network",
            names.network,
            "--network-alias",
            "app",
            "--memory",
            "192m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "64",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=16m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--mount",
            f"type=volume,source={names.volume},destination=/staging,readonly",
            "-e",
            "PGHOST=db",
            "-e",
            "PGPORT=5432",
            "-e",
            "PGDATABASE=invoices",
            "-e",
            "PGUSER=clawback_app",
            "-e",
            "PGPASSWORD",
            "-e",
            "CLAWBACK_DOCUMENTS_DIR=/staging/documents",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            self.settings.invoice_app_image,
        ]
        self._require(
            self._run(args, deadline=ctx.deadline, env={"PGPASSWORD": app_password}),
            "app_start_failed",
        )

    def run_probe(self, ctx: AttemptContext, known_invoice_id: str) -> JsonDict:
        names = ctx.names
        if not re.fullmatch(r"[0-9a-f-]{36}", known_invoice_id):
            raise IsolationError("invalid_invoice_id")
        args = [
            "run",
            "--rm",
            "--name",
            names.probe,
            *labels(ctx.run_id, ctx.attempt_id, self.settings.project_label),
            "--network",
            names.network,
            "--memory",
            "128m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "64",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=8m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            self.settings.invoice_app_image,
            "python",
            "invoice_app.py",
            "probe",
            known_invoice_id,
        ]
        result = self._run(args, deadline=ctx.deadline, timeout=45.0)
        if result.returncode != 0 or len(result.stdout) > 2 * 1024 * 1024:
            raise ProbeTransportError("probe_container_failed")
        lines = [line for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        if not lines:
            raise ProbeTransportError("probe_no_output")
        try:
            payload = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise ProbeTransportError("probe_invalid_output") from exc
        if not isinstance(payload, dict):
            raise ProbeTransportError("probe_invalid_output")
        if payload.get("transport_error"):
            raise ProbeTransportError(str(payload.get("transport_error"))[:80])
        return payload

    def _cleanup_command(
        self, args: list[str], *, timeout: float, deadline: float
    ) -> CommandResult:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise AttemptTimeout("cleanup_budget_exhausted")
        return self._run(args, timeout=min(timeout, remaining))

    def _list_ids(self, args: list[str], timeout: float, deadline: float) -> list[str]:
        result = self._cleanup_command(args, timeout=timeout, deadline=deadline)
        if result.returncode != 0:
            raise CleanupError("cleanup_list_failed")
        return [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]

    def _run_cleanup_passes(
        self, cleanup_once: Callable[[float, float], dict[str, int]]
    ) -> dict[str, int]:
        timeout = self.settings.cleanup_timeout_seconds
        deadline = self._clock() + timeout * 2.0
        last_error: CleanupError | None = None
        for attempt in range(3):
            try:
                return cleanup_once(timeout, deadline)
            except CleanupError as exc:
                last_error = exc
            except (AttemptTimeout, DockerUnavailable) as exc:
                last_error = CleanupError("cleanup_runtime_unavailable")
                last_error.__cause__ = exc
            remaining = deadline - self._clock()
            if attempt < 2 and remaining > 0:
                self._sleep(min(0.25, remaining))
        raise last_error or CleanupError("cleanup_runtime_unavailable")

    def _cleanup_scope_once(
        self, label_args: list[str], timeout: float, deadline: float
    ) -> dict[str, int]:
        removed = {"containers": 0, "networks": 0, "volumes": 0}
        containers = self._list_ids(["ps", "-aq", *label_args], timeout, deadline)
        for container_id in containers:
            if not _HEX_ID.match(container_id):
                raise CleanupError("unexpected_container_identifier")
        if containers:
            rm = self._cleanup_command(["rm", "-f", "-v", *containers], timeout=timeout, deadline=deadline)
            if rm.returncode != 0:
                raise CleanupError("container_remove_failed")
            removed["containers"] = len(containers)
        if self._list_ids(["ps", "-aq", *label_args], timeout, deadline):
            raise CleanupError("containers_remain_after_cleanup")

        networks = self._list_ids(["network", "ls", "-q", *label_args], timeout, deadline)
        for network_id in networks:
            if not _HEX_ID.match(network_id):
                raise CleanupError("unexpected_network_identifier")
        if networks:
            rm_net = self._cleanup_command(["network", "rm", *networks], timeout=timeout, deadline=deadline)
            if rm_net.returncode != 0:
                raise CleanupError("network_remove_failed")
            removed["networks"] = len(networks)
        if self._list_ids(["network", "ls", "-q", *label_args], timeout, deadline):
            raise CleanupError("networks_remain_after_cleanup")

        volumes = self._list_ids(["volume", "ls", "-q", *label_args], timeout, deadline)
        for volume_name in volumes:
            if not _VOLUME_NAME.match(volume_name):
                raise CleanupError("unexpected_volume_identifier")
        if volumes:
            rm_vol = self._cleanup_command(["volume", "rm", *volumes], timeout=timeout, deadline=deadline)
            if rm_vol.returncode != 0:
                raise CleanupError("volume_remove_failed")
            removed["volumes"] = len(volumes)
        if self._list_ids(["volume", "ls", "-q", *label_args], timeout, deadline):
            raise CleanupError("volumes_remain_after_cleanup")
        return removed

    def cleanup_scope(self, run_id: UUID, attempt_id: UUID) -> dict[str, int]:
        """Remove only resources carrying this project, run and attempt labels."""
        run_s = _validate_uuid(run_id)
        attempt_s = _validate_uuid(attempt_id)
        label_args = [
            "--filter",
            f"label={self.settings.project_label}",
            "--filter",
            f"label=clawback.run={run_s}",
            "--filter",
            f"label=clawback.attempt={attempt_s}",
        ]
        return self._run_cleanup_passes(
            lambda timeout, deadline: self._cleanup_scope_once(label_args, timeout, deadline)
        )

    def _inspect_run_label(self, kind: str, resource_id: str, timeout: float) -> str | None:
        result = self._run([kind, "inspect", resource_id], timeout=timeout)
        if result.returncode != 0:
            raise CleanupError(f"{kind}_inspect_failed")
        try:
            data = json.loads(result.stdout.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise CleanupError(f"{kind}_inspect_invalid") from exc
        if not isinstance(data, list) or not data:
            return None
        labels_map = data[0].get("Labels") if isinstance(data[0], dict) else None
        if not isinstance(labels_map, dict):
            config = data[0].get("Config") if isinstance(data[0], dict) else None
            if isinstance(config, dict) and isinstance(config.get("Labels"), dict):
                labels_map = config["Labels"]
        if isinstance(labels_map, dict):
            run_label = labels_map.get("clawback.run")
            return str(run_label) if run_label else None
        return None

    def _cleanup_orphans_once(
        self, active: set[str], timeout: float, deadline: float
    ) -> dict[str, int]:
        removed = {"containers": 0, "networks": 0, "volumes": 0}
        try:
            container_ids = self._list_ids(
                ["ps", "-aq", "--filter", f"label={self.settings.project_label}"], timeout, deadline
            )
            for container_id in container_ids:
                if not _HEX_ID.match(container_id):
                    raise CleanupError("unexpected_container_identifier")
                inspect = self._cleanup_command(
                    ["container", "inspect", container_id], timeout=timeout, deadline=deadline
                )
                if inspect.returncode != 0:
                    raise CleanupError("container_inspect_failed")
                data = json.loads(inspect.stdout.decode("utf-8", "replace"))
                entry = data[0] if isinstance(data, list) and data else {}
                config = entry.get("Config") if isinstance(entry, dict) else {}
                label_map = config.get("Labels") if isinstance(config, dict) else {}
                label_map = label_map if isinstance(label_map, dict) else {}
                if label_map.get("clawback.project") != self.settings.instance_name:
                    continue
                run_label = label_map.get("clawback.run")
                name = str(entry.get("Name", "")).lstrip("/") if isinstance(entry, dict) else ""
                if run_label:
                    if str(run_label) in active:
                        continue
                elif not (
                    isinstance(label_map.get("clawback.fixture"), str)
                    and _FIXTURE_TOKEN.fullmatch(str(label_map.get("clawback.fixture")))
                    and name == f"clawback-fixture-{label_map.get('clawback.fixture')}"
                ):
                    continue
                rm = self._cleanup_command(["rm", "-f", "-v", container_id], timeout=timeout, deadline=deadline)
                if rm.returncode != 0:
                    raise CleanupError("container_remove_failed")
                removed["containers"] += 1

            for kind, ls_args, rm_verb, key in (
                (
                    "network",
                    ["network", "ls", "-q", "--filter", f"label={self.settings.project_label}"],
                    "network",
                    "networks",
                ),
                (
                    "volume",
                    ["volume", "ls", "-q", "--filter", f"label={self.settings.project_label}"],
                    "volume",
                    "volumes",
                ),
            ):
                ids = self._list_ids(ls_args, timeout, deadline)
                for resource_id in ids:
                    if kind == "network" and not _HEX_ID.match(resource_id):
                        raise CleanupError("unexpected_network_identifier")
                    if kind == "volume" and not _VOLUME_NAME.match(resource_id):
                        raise CleanupError("unexpected_volume_identifier")
                    inspect = self._cleanup_command(
                        [kind, "inspect", resource_id], timeout=timeout, deadline=deadline
                    )
                    if inspect.returncode != 0:
                        raise CleanupError(f"{kind}_inspect_failed")
                    data = json.loads(inspect.stdout.decode("utf-8", "replace"))
                    entry = data[0] if isinstance(data, list) and data else {}
                    label_map = entry.get("Labels") if isinstance(entry, dict) else {}
                    label_map = label_map if isinstance(label_map, dict) else {}
                    if label_map.get("clawback.project") != self.settings.instance_name:
                        continue
                    run_label = label_map.get("clawback.run")
                    if run_label and str(run_label) in active:
                        continue
                    rm = self._cleanup_command(
                        [rm_verb, "rm", resource_id], timeout=timeout, deadline=deadline
                    )
                    if rm.returncode != 0:
                        raise CleanupError(f"{kind}_remove_failed")
                    removed[key] += 1
            return removed
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise CleanupError("cleanup_orphans_failed") from exc

    def cleanup_orphans(self, active_run_ids: set[str]) -> dict[str, int]:
        """Remove project-labelled resources that do not belong to an active run."""
        active = {_validate_uuid(r) for r in active_run_ids}
        return self._run_cleanup_passes(
            lambda timeout, deadline: self._cleanup_orphans_once(active, timeout, deadline)
        )

    def check_isolation_boundaries(self, args: list[str]) -> None:
        """Reject forbidden host exposure flags in any Docker argument array."""
        command = args[1:] if args[:1] == ["docker"] else args
        forbidden_tokens = ("/var/run/docker.sock", "docker.sock", "--network=host", "--net=host", "network host")
        joined = " ".join(args)
        if any(tok in joined for tok in forbidden_tokens):
            raise IsolationError("forbidden_docker_exposure")
        if command[:1] in (["run"], ["create"]):
            for token in command:
                if token in ("--privileged", "-p", "--publish") or token.startswith(
                    ("--privileged=", "--publish=", "-p=")
                ):
                    raise IsolationError("forbidden_docker_exposure")
            for index, token in enumerate(command):
                if token in ("--network", "--net") and index + 1 < len(command) and command[index + 1] == "host":
                    raise IsolationError("host_network_forbidden")


def ephemeral_password() -> str:
    return secrets.token_hex(24)
