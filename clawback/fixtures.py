"""Deterministic synthetic invoice fixtures, PDFs, real dumps and manifests."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from clawback.config import Settings, ensure_state_dirs
from clawback.contracts import MANIFEST_SCHEMA_VERSION, REFERENCE_TIME, SCENARIOS
from clawback.store import Database, canonical_json, sha256_bytes, to_iso

# Deterministic UUID namespaces for the synthetic tenant.
CUSTOMER_NAMESPACE = UUID("6f1f7d5e-3a14-5c6a-9a10-2f8f0f6a0c01")
INVOICE_NAMESPACE = UUID("6f1f7d5e-3a14-5c6a-9a10-2f8f0f6a0c02")

CUSTOMERS: tuple[dict[str, Any], ...] = (
    {"key": "acme", "name": "Acme Demo Co", "email": "billing@acme-demo.example.invalid"},
    {"key": "harbor", "name": "Blue Harbor Labs", "email": "ap@blue-harbor.example.invalid"},
    {"key": "cedar", "name": "Cedar Ridge Studio", "email": "accounts@cedar-ridge.example.invalid"},
)

# (invoice number, creating snapshot day_index, customer index, total in integer cents)
INVOICE_PLAN: tuple[tuple[str, int, int, int], ...] = (
    ("INV-2026-0001", 6, 0, 125000),
    ("INV-2026-0002", 6, 1, 45000),
    ("INV-2026-0003", 5, 2, 89000),
    ("INV-2026-0004", 4, 0, 210000),
    ("INV-2026-0005", 3, 1, 67500),
    ("INV-2026-0006", 2, 2, 150000),
    ("INV-2026-0007", 1, 0, 32000),
    ("INV-2026-0008", 0, 1, 118000),
)

SNAPSHOT_DAYS = 7
_DOCKER_ID = re.compile(r"^[0-9a-f]{12,64}$")

SCENARIO_FAULTS: dict[str, dict[int, list[tuple[str, str]]]] = {
    "standard": {
        0: [("remove_document", "known")],
        1: [("replace_document", "known")],
    },
    "clean": {},
    "exhausted": {
        0: [("remove_document", "known")],
        1: [("replace_document", "known")],
        2: [("wrong_total", "known")],
        3: [("remove_document", "known")],
        4: [("replace_document", "known")],
        5: [("wrong_total", "known")],
        6: [("remove_document", "known")],
    },
}


def snapshot_uuid(scenario: str, day_index: int) -> UUID:
    return uuid5(INVOICE_NAMESPACE, f"clawback:{scenario}:day-{day_index}")


def snapshot_label(day_index: int) -> str:
    return "day 0" if day_index == 0 else f"day -{day_index}"


def capture_time(day_index: int) -> datetime:
    return REFERENCE_TIME - timedelta(days=day_index)


def synthetic_filename(number: str) -> str:
    return f"{number}.pdf"


def _invoice_id(number: str) -> UUID:
    return uuid5(INVOICE_NAMESPACE, f"invoice:{number}")


def _customer_id(key: str) -> UUID:
    return uuid5(CUSTOMER_NAMESPACE, f"customer:{key}")


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf_bytes(lines: list[str]) -> bytes:
    """Build a small deterministic, valid single-page PDF."""
    content = "BT\n/F1 12 Tf\n72 720 Td\n16 TL\n" + "".join(f"({_pdf_escape(line)}) Tj T*\n" for line in lines) + "ET\n"
    content_bytes = content.encode("latin-1")
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content_bytes)).encode("ascii") + b" >>\nstream\n" + content_bytes + b"endstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{index} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def build_invoice_pdf(number: str, customer_name: str, issued: date, total_cents: int) -> bytes:
    lines = [
        "SYNTHETIC INVOICE - NOT REAL CUSTOMER DATA",
        f"Invoice: {number}",
        f"Customer: {customer_name}",
        f"Issued: {issued.isoformat()}",
        f"Total: USD {total_cents / 100:.2f}",
        "Status: PAID",
    ]
    return build_pdf_bytes(lines)


def replace_pdf_bytes(original: bytes) -> bytes:
    """Produce different bytes with the same length (same-size digest fault)."""
    altered = original.replace(b"SYNTHETIC INVOICE", b"SYNTHETIC 1NVOICE", 1)
    if altered == original:
        marker = b"INVOICE"
        index = original.find(marker)
        if index < 0:
            raise ValueError("PDF does not contain expected marker")
        altered = original[:index] + b"1NVOICE" + original[index + len(marker) :]
    if len(altered) != len(original) or altered == original:
        raise ValueError("replacement PDF must keep length and change bytes")
    return altered


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _snapshot_records(day_index: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Trusted source records present at a snapshot, before any faults."""
    customers = [
        {
            "id": _customer_id(c["key"]),
            "name": c["name"],
            "email": c["email"],
            "created_at": REFERENCE_TIME - timedelta(days=30),
        }
        for c in CUSTOMERS
    ]
    invoices: list[dict[str, Any]] = []
    for number, created_day, customer_index, total_cents in INVOICE_PLAN:
        if created_day < day_index:
            continue
        created_at = capture_time(created_day)
        customer = CUSTOMERS[customer_index]
        invoices.append(
            {
                "id": _invoice_id(number),
                "customer_id": _customer_id(customer["key"]),
                "customer_name": customer["name"],
                "number": number,
                "issued_date": created_at.date(),
                "created_at": created_at,
                "total_cents": total_cents,
                "filename": synthetic_filename(number),
            }
        )
    return customers, invoices


def build_manifest(
    scenario: str,
    day_index: int,
    dump_bytes: bytes,
    pg_dump_version: str,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Create the trusted manifest and deterministic PDFs from source records."""
    customers, invoices = _snapshot_records(day_index)
    documents: dict[str, bytes] = {}
    manifest_docs: list[dict[str, Any]] = []
    manifest_invoices: list[dict[str, Any]] = []
    for invoice in invoices:
        pdf = build_invoice_pdf(
            invoice["number"],
            invoice["customer_name"],
            invoice["issued_date"],
            invoice["total_cents"],
        )
        documents[invoice["filename"]] = pdf
        manifest_docs.append(
            {
                "invoice_id": str(invoice["id"]),
                "filename": invoice["filename"],
                "size": len(pdf),
                "sha256": sha256_bytes(pdf),
            }
        )
        manifest_invoices.append(
            {
                "invoice_id": str(invoice["id"]),
                "number": invoice["number"],
                "total_cents": invoice["total_cents"],
            }
        )
    known_invoice_id = str(invoices[-1]["id"])
    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "scenario": scenario,
        "day_index": day_index,
        "snapshot_label": snapshot_label(day_index),
        "synthetic": True,
        "capture_time": to_iso(capture_time(day_index)),
        "reference_time": to_iso(REFERENCE_TIME),
        "customer_count": len(customers),
        "invoice_count": len(invoices),
        "total_cents": sum(int(i["total_cents"]) for i in invoices),
        "invoices": manifest_invoices,
        "documents": manifest_docs,
        "known_invoice_id": known_invoice_id,
        "known_document": next(d["filename"] for d in manifest_docs if d["invoice_id"] == known_invoice_id),
        "dump_bytes": len(dump_bytes),
        "dump_sha256": sha256_bytes(dump_bytes),
        "pg_dump_version": pg_dump_version,
    }
    return manifest, documents


def _faults_for(scenario: str, day_index: int) -> list[tuple[str, str]]:
    return SCENARIO_FAULTS.get(scenario, {}).get(day_index, [])


def _apply_db_faults(
    scenario: str,
    day_index: int,
    customers: list[dict[str, Any]],
    invoices: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    adjusted: list[dict[str, Any]] = []
    faults = _faults_for(scenario, day_index)
    known_id = invoices[-1]["id"]
    for invoice in invoices:
        copy = dict(invoice)
        if ("wrong_total", "known") in faults and invoice["id"] == known_id:
            copy["total_cents"] = int(invoice["total_cents"]) + 13700
        adjusted.append(copy)
    return adjusted


def _state_sql(
    scenario: str,
    day_index: int,
    customers: list[dict[str, Any]],
    invoices: list[dict[str, Any]],
) -> bytes:
    db_invoices = _apply_db_faults(scenario, day_index, customers, invoices)
    statements: list[str] = [
        "BEGIN;",
        "DELETE FROM documents;",
        "DELETE FROM invoices;",
        "DELETE FROM customers;",
    ]
    for customer in customers:
        created = customer["created_at"].astimezone(UTC).isoformat()
        statements.append(
            "INSERT INTO customers (id, name, email, created_at) VALUES ("
            f"{_sql_quote(str(customer['id']))}, {_sql_quote(str(customer['name']))}, "
            f"{_sql_quote(str(customer['email']))}, {_sql_quote(created)});"
        )
    for invoice in db_invoices:
        created = invoice["created_at"].astimezone(UTC).isoformat()
        statements.append(
            "INSERT INTO invoices (id, customer_id, number, issued_date, currency, total_cents, created_at) VALUES ("
            f"{_sql_quote(str(invoice['id']))}, {_sql_quote(str(invoice['customer_id']))}, "
            f"{_sql_quote(str(invoice['number']))}, {_sql_quote(invoice['issued_date'].isoformat())}, "
            f"'USD', {int(invoice['total_cents'])}, {_sql_quote(created)});"
        )
    for invoice in db_invoices:
        created = invoice["created_at"].astimezone(UTC).isoformat()
        statements.append(
            "INSERT INTO documents (invoice_id, filename, created_at) VALUES ("
            f"{_sql_quote(str(invoice['id']))}, {_sql_quote(str(invoice['filename']))}, {_sql_quote(created)});"
        )
    statements.append("COMMIT;")
    return ("\n".join(statements) + "\n").encode("utf-8")


class FixtureSeedError(RuntimeError):
    pass


@dataclass(frozen=True)
class SeedResult:
    scenario: str
    snapshots: int
    snapshot_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"scenario": self.scenario, "snapshots": self.snapshots, "snapshot_ids": list(self.snapshot_ids)}


class FixtureBuilder:
    """Seeds scenarios using real pg_dump output from a disposable source database."""

    def __init__(self, settings: Settings, database: Database | None = None):
        self.settings = settings
        self.database = database or Database(settings.database_url)

    def _docker(
        self,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        input_bytes: bytes | None = None,
        timeout: float = 60.0,
    ) -> subprocess.CompletedProcess[bytes]:
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        try:
            return subprocess.run(
                ["docker", *args],
                input=input_bytes,
                capture_output=True,
                env=full_env,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise FixtureSeedError("Docker CLI not found; Docker is required to generate dumps.") from exc
        except subprocess.TimeoutExpired as exc:
            raise FixtureSeedError("Docker command timed out while generating fixtures.") from exc

    def _ensure_docker(self) -> None:
        result = self._docker(["info", "--format", "{{.ServerVersion}}"], timeout=15)
        if result.returncode != 0:
            raise FixtureSeedError("Docker daemon is unavailable; cannot generate fixture dumps.")

    def _start_source(self) -> tuple[str, str]:
        token = secrets.token_hex(8)
        name = f"clawback-fixture-{token}"
        password = secrets.token_hex(16)
        result = self._docker(
            [
                "run",
                "-d",
                "--name",
                name,
                "--label",
                self.settings.project_label,
                "--label",
                f"clawback.fixture={token}",
                "--network",
                "none",
                "--memory",
                "384m",
                "--cpus",
                "1",
                "--pids-limit",
                "256",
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
            ],
            env={"POSTGRES_PASSWORD": password},
            timeout=90,
        )
        if result.returncode != 0:
            raise FixtureSeedError("Failed to start disposable fixture source database.")
        deadline = time.monotonic() + 60.0
        try:
            while time.monotonic() < deadline:
                ready = self._docker(
                    ["exec", name, "pg_isready", "-h", "127.0.0.1", "-p", "5432", "-U", "postgres", "-q"],
                    timeout=5,
                )
                if ready.returncode == 0:
                    return name, token
                time.sleep(0.4)
        except FixtureSeedError:
            try:
                self._cleanup_source(token)
            except FixtureSeedError as cleanup_exc:
                raise FixtureSeedError(
                    "Disposable fixture source database readiness check failed and cleanup failed."
                ) from cleanup_exc
            raise
        try:
            self._cleanup_source(token)
        except FixtureSeedError as cleanup_exc:
            raise FixtureSeedError(
                "Disposable fixture source database did not become ready and cleanup failed."
            ) from cleanup_exc
        raise FixtureSeedError("Disposable fixture source database did not become ready.")

    def _cleanup_source(self, token: str) -> None:
        filters = [
            "--filter",
            f"label={self.settings.project_label}",
            "--filter",
            f"label=clawback.fixture={token}",
        ]
        listed = self._docker(["ps", "-aq", *filters], timeout=10)
        if listed.returncode != 0:
            raise FixtureSeedError("Failed to list disposable fixture source database for cleanup.")
        ids = [line.strip() for line in listed.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        if not ids:
            return
        if any(not _DOCKER_ID.match(container_id) for container_id in ids):
            raise FixtureSeedError("Unexpected fixture source container identifier during cleanup.")
        removed = self._docker(["rm", "-f", "-v", *ids], timeout=20)
        if removed.returncode != 0 and b"no such container" not in removed.stderr.lower():
            raise FixtureSeedError("Failed to remove disposable fixture source database.")
        remaining = self._docker(["ps", "-aq", *filters], timeout=10)
        if remaining.returncode != 0 or remaining.stdout.strip():
            raise FixtureSeedError("Disposable fixture source database cleanup is incomplete.")

    def _psql(self, name: str, sql: bytes, database: str = "postgres", timeout: float = 20) -> None:
        result = self._docker(
            [
                "exec",
                "-i",
                name,
                "psql",
                "-U",
                "postgres",
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-f",
                "-",
            ],
            input_bytes=sql,
            timeout=timeout,
        )
        if result.returncode != 0:
            raise FixtureSeedError("Fixture source database accepted no fixture SQL.")

    def _prepare_source(self, name: str) -> str:
        result = self._docker(
            [
                "exec",
                name,
                "psql",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-c",
                "CREATE DATABASE invoices_source",
            ],
            timeout=20,
        )
        if result.returncode != 0:
            raise FixtureSeedError("Failed to create disposable source database.")
        schema_path = self.settings.project_root / "sql" / "invoices.sql"
        self._psql(name, schema_path.read_bytes(), database="invoices_source")
        version_result = self._docker(["exec", name, "pg_dump", "--version"], timeout=10)
        if version_result.returncode != 0:
            raise FixtureSeedError("Failed to determine pg_dump version.")
        return version_result.stdout.decode("utf-8", "replace").strip()

    def _pg_dump(self, name: str) -> bytes:
        result = self._docker(
            [
                "exec",
                name,
                "pg_dump",
                "-U",
                "postgres",
                "-d",
                "invoices_source",
                "-Fc",
            ],
            timeout=60,
        )
        if result.returncode != 0 or not result.stdout.startswith(b"PGDMP"):
            raise FixtureSeedError("pg_dump did not produce a valid custom-format dump; receipt not recorded.")
        return result.stdout

    def _build_scenario_files(
        self, name: str, scenario: str, pg_dump_version: str, staging_root: Path
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for day_index in range(SNAPSHOT_DAYS - 1, -1, -1):
            customers, invoices = _snapshot_records(day_index)
            self._psql(name, _state_sql(scenario, day_index, customers, invoices), database="invoices_source")
            dump_bytes = self._pg_dump(name)
            manifest, documents = build_manifest(scenario, day_index, dump_bytes, pg_dump_version)
            snapshot_id = snapshot_uuid(scenario, day_index)
            label = snapshot_label(day_index)
            day_slug = f"day-{day_index:02d}"
            fixture_rel = Path("fixtures") / scenario / day_slug / str(snapshot_id)
            manifest_rel = Path("manifests") / scenario / day_slug / f"{snapshot_id}.json"

            fixture_dir = staging_root / fixture_rel
            docs_dir = fixture_dir / "documents"
            docs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            (fixture_dir / "dump.pgcustom").write_bytes(dump_bytes)
            os.chmod(fixture_dir / "dump.pgcustom", 0o600)

            faults = _faults_for(scenario, day_index)
            known_id = manifest["known_invoice_id"]
            known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == known_id)
            for filename, pdf in documents.items():
                candidate = pdf
                if filename == known_doc["filename"] and ("replace_document", "known") in faults:
                    candidate = replace_pdf_bytes(pdf)
                (docs_dir / filename).write_bytes(candidate)
                os.chmod(docs_dir / filename, 0o600)
            if ("remove_document", "known") in faults:
                (docs_dir / known_doc["filename"]).unlink(missing_ok=True)

            manifest_bytes = canonical_json(manifest)
            manifest_digest = sha256_bytes(manifest_bytes)
            manifest_path = staging_root / manifest_rel
            manifest_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            manifest_path.write_bytes(manifest_bytes)
            os.chmod(manifest_path, 0o600)

            capture = capture_time(day_index)
            rows.append(
                {
                    "id": snapshot_id,
                    "scenario": scenario,
                    "day_index": day_index,
                    "label": label,
                    "capture_time": capture,
                    "manifest_path": manifest_rel.as_posix(),
                    "manifest_digest": manifest_digest,
                    "dump_path": (fixture_rel / "dump.pgcustom").as_posix(),
                    "dump_bytes": len(dump_bytes),
                    "dump_sha256": sha256_bytes(dump_bytes),
                    "documents_dir": (fixture_rel / "documents").as_posix(),
                    "invoice_count": int(manifest["invoice_count"]),
                    "total_cents": int(manifest["total_cents"]),
                    "receipt_job_id": f"backup-{scenario}-{day_slug}-{str(snapshot_id)[:8]}",
                    "receipt_status": "succeeded",
                    "receipt_recorded_at": capture + timedelta(seconds=45),
                    "pg_dump_version": pg_dump_version,
                }
            )
        return rows

    def _persist_rows(self, rows: list[dict[str, Any]]) -> None:
        with self.database.session() as conn:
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
                    ON CONFLICT (scenario, day_index) DO UPDATE SET
                        id = EXCLUDED.id,
                        label = EXCLUDED.label,
                        capture_time = EXCLUDED.capture_time,
                        manifest_path = EXCLUDED.manifest_path,
                        manifest_digest = EXCLUDED.manifest_digest,
                        dump_path = EXCLUDED.dump_path,
                        dump_bytes = EXCLUDED.dump_bytes,
                        dump_sha256 = EXCLUDED.dump_sha256,
                        documents_dir = EXCLUDED.documents_dir,
                        invoice_count = EXCLUDED.invoice_count,
                        total_cents = EXCLUDED.total_cents,
                        receipt_job_id = EXCLUDED.receipt_job_id,
                        receipt_status = EXCLUDED.receipt_status,
                        receipt_recorded_at = EXCLUDED.receipt_recorded_at,
                        pg_dump_version = EXCLUDED.pg_dump_version
                    """,
                    row,
                )

    def seed_scenario(self, scenario: str, *, force: bool = False) -> SeedResult:
        if scenario not in SCENARIOS:
            raise ValueError(f"unsupported scenario: {scenario}")
        ensure_state_dirs(self.settings)
        if not force:
            existing = self.scenario_rows(scenario)
            if len(existing) == SNAPSHOT_DAYS and all(
                (self.settings.state_dir / r["dump_path"]).is_file()
                and (self.settings.state_dir / r["manifest_path"]).is_file()
                for r in existing
            ):
                ids = tuple(str(r["id"]) for r in sorted(existing, key=lambda x: int(x["day_index"])))
                return SeedResult(scenario=scenario, snapshots=len(ids), snapshot_ids=ids)

        self._ensure_docker()
        staging_root = self.settings.state_dir / f".seed-{scenario}-{secrets.token_hex(6)}"
        staging_root.mkdir(parents=True, mode=0o700)
        source_name: str | None = None
        token: str | None = None
        try:
            source_name, token = self._start_source()
            pg_dump_version = self._prepare_source(source_name)
            rows = self._build_scenario_files(source_name, scenario, pg_dump_version, staging_root)

            fixtures_dest = self.settings.fixtures_dir / scenario
            manifests_dest = self.settings.manifests_dir / scenario
            for dest in (fixtures_dest, manifests_dest):
                if dest.exists():
                    resolved = dest.resolve()
                    if not resolved.is_relative_to(self.settings.state_dir.resolve()):
                        raise FixtureSeedError("Refusing to replace fixture directory outside state dir.")
                    shutil.rmtree(resolved)
            fixtures_dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            manifests_dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(str(staging_root / "fixtures" / scenario), str(fixtures_dest))
            shutil.move(str(staging_root / "manifests" / scenario), str(manifests_dest))
            self._persist_rows(rows)
            ids = tuple(str(r["id"]) for r in sorted(rows, key=lambda x: int(x["day_index"])))
            return SeedResult(scenario=scenario, snapshots=len(ids), snapshot_ids=ids)
        finally:
            try:
                if source_name and token:
                    self._cleanup_source(token)
            finally:
                shutil.rmtree(staging_root, ignore_errors=True)

    def scenario_rows(self, scenario: str) -> list[dict[str, Any]]:
        with self.database.session() as conn:
            rows = conn.execute(
                "SELECT * FROM snapshots WHERE scenario = %s ORDER BY day_index ASC", (scenario,)
            ).fetchall()
            return [dict(r) for r in rows]

    def seed(self, scenarios: list[str], *, force: bool = False) -> list[SeedResult]:
        return [self.seed_scenario(s, force=force) for s in scenarios]
