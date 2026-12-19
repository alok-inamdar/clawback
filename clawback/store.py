"""PostgreSQL control store, UTC helpers, canonical hashing and redaction."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from clawback.config import Settings, load_token_if_present

JsonDict = dict[str, Any]

_PASSWORD_IN_URL = re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s]+)(@)", re.IGNORECASE)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|sentry[_-]?key|authorization|opencode_api_key)\b"
    r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def jsonable(value: Any) -> Any:
    """Convert psycopg row values into JSON-safe primitives."""
    if isinstance(value, datetime):
        return to_iso(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


class Redactor:
    """Scrubs the agent token, database credentials and common secret shapes."""

    def __init__(self, settings: Settings):
        secrets_list: list[str] = []
        token = load_token_if_present(settings.token_file)
        if token:
            secrets_list.append(token)
        match = _PASSWORD_IN_URL.search(settings.database_url)
        if match:
            secrets_list.append(match.group(2))
        self._secrets = tuple(sorted({s for s in secrets_list if s}, key=len, reverse=True))

    def text(self, value: str) -> str:
        result = value
        for secret in self._secrets:
            result = result.replace(secret, "[redacted]")
        result = _PASSWORD_IN_URL.sub(r"\1[redacted]\3", result)
        result = _BEARER.sub("Bearer [redacted]", result)
        result = _SECRET_ASSIGNMENT.sub(r"\1\2[redacted]", result)
        return result

    def obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {str(k): self.obj(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.obj(v) for v in value]
        if isinstance(value, tuple):
            return [self.obj(v) for v in value]
        return value


class Database:
    """Thin connection wrapper; every mutation runs in one explicit transaction."""

    def __init__(self, dsn: str):
        self.dsn = dsn

    @contextmanager
    def session(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        conn = psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)
        try:
            with conn.transaction():
                yield conn
        finally:
            conn.close()

    def migrate(self, sql_path: Path | None = None) -> None:
        path = sql_path or Path(__file__).resolve().parent.parent / "sql" / "control.sql"
        sql = path.read_text(encoding="utf-8")
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute(sql)

    def ping(self) -> bool:
        try:
            with self.session() as conn:
                row = conn.execute("SELECT 1 AS ok").fetchone()
                return bool(row and row["ok"] == 1)
        except psycopg.Error:
            return False


def append_event(
    conn: psycopg.Connection[dict[str, Any]],
    run_id: UUID,
    actor: str,
    kind: str,
    detail: str,
    redactor: Redactor,
    attempt_id: UUID | None = None,
    at: datetime | None = None,
) -> int:
    row = conn.execute(
        "SELECT coalesce(max(seq), 0) + 1 AS next_seq FROM events WHERE run_id = %s",
        (str(run_id),),
    ).fetchone()
    seq = int(row["next_seq"]) if row else 1
    safe_detail = redactor.text(detail)[:500]
    conn.execute(
        """
        INSERT INTO events (run_id, seq, at, actor, kind, detail, attempt_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            str(run_id),
            seq,
            at or utcnow(),
            actor,
            kind[:64],
            safe_detail,
            str(attempt_id) if attempt_id else None,
        ),
    )
    return seq


def append_action(
    conn: psycopg.Connection[dict[str, Any]],
    run_id: UUID,
    actor: str,
    action: str,
    detail: JsonDict,
    redactor: Redactor,
    at: datetime | None = None,
) -> int:
    row = conn.execute(
        "SELECT coalesce(max(seq), 0) + 1 AS next_seq FROM challenge_actions WHERE run_id = %s",
        (str(run_id),),
    ).fetchone()
    seq = int(row["next_seq"]) if row else 1
    safe_detail = redactor.obj(detail)
    conn.execute(
        """
        INSERT INTO challenge_actions (run_id, seq, at, actor, action, detail)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            str(run_id),
            seq,
            at or utcnow(),
            actor,
            action[:64],
            Jsonb(safe_detail),
        ),
    )
    return seq


def get_controller_state(conn: psycopg.Connection[dict[str, Any]]) -> JsonDict:
    row = conn.execute(
        "SELECT cleanup_blocked, cleanup_blocked_reason, cleanup_blocked_at FROM controller_state WHERE id = 1"
    ).fetchone()
    if not row:
        return {"cleanup_blocked": False, "cleanup_blocked_reason": None, "cleanup_blocked_at": None}
    return cast(JsonDict, jsonable(row))


def set_cleanup_blocked(
    conn: psycopg.Connection[dict[str, Any]],
    blocked: bool,
    reason: str | None,
    redactor: Redactor,
) -> None:
    safe_reason = redactor.text(reason)[:300] if reason else None
    conn.execute(
        """
        UPDATE controller_state
        SET cleanup_blocked = %s,
            cleanup_blocked_reason = %s,
            cleanup_blocked_at = CASE WHEN %s THEN now() ELSE NULL END,
            updated_at = now()
        WHERE id = 1
        """,
        (blocked, safe_reason, blocked),
    )


def insert_operation(
    conn: psycopg.Connection[dict[str, Any]],
    operation_key: str,
    kind: str,
    request_hash: str,
    run_id: UUID | None,
    status_code: int,
    response_body: JsonDict,
) -> None:
    conn.execute(
        """
        INSERT INTO operations (operation_key, kind, request_hash, run_id, status_code, response_body, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            operation_key,
            kind,
            request_hash,
            str(run_id) if run_id else None,
            status_code,
            Jsonb(response_body),
            utcnow(),
        ),
    )


def lookup_operation(
    conn: psycopg.Connection[dict[str, Any]],
    operation_key: str,
    kind: str,
    request_hash: str,
) -> tuple[int, JsonDict] | None:
    row = conn.execute(
        "SELECT kind, request_hash, status_code, response_body FROM operations WHERE operation_key = %s",
        (operation_key,),
    ).fetchone()
    if not row:
        return None
    if row["kind"] != kind or row["request_hash"] != request_hash:
        from clawback.contracts import ApiError

        raise ApiError(409, "operation_key_conflict", "Operation key was already used with different inputs.")
    return int(row["status_code"]), dict(row["response_body"])
