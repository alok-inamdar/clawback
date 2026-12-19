"""Deterministic manifests, PDF faults, real dumps and seven green receipts."""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta

import pytest

from clawback.config import Settings
from clawback.contracts import REFERENCE_TIME, SCENARIOS
from clawback.fixtures import (
    SCENARIO_FAULTS,
    SNAPSHOT_DAYS,
    FixtureBuilder,
    build_manifest,
    replace_pdf_bytes,
    snapshot_label,
)
from clawback.store import Database, canonical_json, sha256_bytes, to_iso


def _docker_available() -> bool:
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


@pytest.fixture
def real_docker() -> None:
    if not _docker_available():
        pytest.skip("Docker daemon is required for real fixture seeding tests.")


def test_manifest_precedes_faults() -> None:
    dump = b"PGDMP" + b"deterministic-dump-bytes" * 30
    manifest_before, documents_before = build_manifest("standard", 1, dump, "pg_dump (PostgreSQL) 16.14")
    manifest_again, documents_again = build_manifest("standard", 1, dump, "pg_dump (PostgreSQL) 16.14")
    assert manifest_before == manifest_again
    assert documents_before == documents_again
    assert manifest_before["capture_time"] == to_iso(REFERENCE_TIME - timedelta(days=1))
    assert manifest_before["reference_time"] == to_iso(REFERENCE_TIME)
    assert manifest_before["synthetic"] is True
    assert manifest_before["day_index"] == 1
    assert manifest_before["snapshot_label"] == snapshot_label(1)
    assert sum(i["total_cents"] for i in manifest_before["invoices"]) == manifest_before["total_cents"]
    assert isinstance(manifest_before["total_cents"], int)
    known_doc = next(d for d in manifest_before["documents"] if d["invoice_id"] == manifest_before["known_invoice_id"])
    original = documents_before[known_doc["filename"]]
    assert len(original) == known_doc["size"]
    assert sha256_bytes(original) == known_doc["sha256"]
    assert original.startswith(b"%PDF-1.4")
    altered = replace_pdf_bytes(original)
    assert len(altered) == len(original)
    assert sha256_bytes(altered) != known_doc["sha256"]
    manifest_after, _ = build_manifest("standard", 1, dump, "pg_dump (PostgreSQL) 16.14")
    assert canonical_json(manifest_after) == canonical_json(manifest_before)
    assert manifest_after["documents"] == manifest_before["documents"]
    assert snapshot_label(0) == "day 0"
    assert snapshot_label(2) == "day -2"


def test_seven_receipts(real_docker: None, settings: Settings, database: Database) -> None:
    builder = FixtureBuilder(settings, database)
    result = builder.seed_scenario("standard")
    assert result.snapshots == 7
    rows = builder.scenario_rows("standard")
    assert len(rows) == 7
    assert [int(r["day_index"]) for r in rows] == list(range(SNAPSHOT_DAYS))
    for row in rows:
        assert row["receipt_status"] == "succeeded"
        assert row["label"] == snapshot_label(int(row["day_index"]))
        assert row["capture_time"] == REFERENCE_TIME - timedelta(days=int(row["day_index"]))
        assert row["receipt_recorded_at"] > row["capture_time"]
        assert str(row["receipt_job_id"]).startswith("backup-standard-day-")
        dump_path = settings.state_dir / row["dump_path"]
        dump_bytes = dump_path.read_bytes()
        assert dump_bytes.startswith(b"PGDMP")
        assert len(dump_bytes) == int(row["dump_bytes"])
        assert sha256_bytes(dump_bytes) == row["dump_sha256"]
        manifest_path = settings.state_dir / row["manifest_path"]
        manifest_bytes = manifest_path.read_bytes()
        assert sha256_bytes(manifest_bytes) == row["manifest_digest"]
        assert manifest_path.parent != dump_path.parent
        manifest = json.loads(manifest_bytes)
        assert manifest["dump_sha256"] == row["dump_sha256"]
        assert manifest["invoice_count"] == row["invoice_count"]
        docs_dir = settings.state_dir / row["documents_dir"]
        faults = SCENARIO_FAULTS["standard"].get(int(row["day_index"]), [])
        known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == manifest["known_invoice_id"])
        candidate = docs_dir / known_doc["filename"]
        if ("remove_document", "known") in faults:
            assert not candidate.exists()
            assert known_doc["sha256"] in manifest_bytes.decode("utf-8")
        elif ("replace_document", "known") in faults:
            replaced = candidate.read_bytes()
            assert len(replaced) == known_doc["size"]
            assert sha256_bytes(replaced) != known_doc["sha256"]
            assert manifest["documents"] and known_doc["sha256"] != row["dump_sha256"]
        else:
            assert sha256_bytes(candidate.read_bytes()) == known_doc["sha256"]
    # Day 0 is newest, day -2 is intact and leaves a 48-hour gap.
    assert rows[0]["capture_time"] == REFERENCE_TIME
    assert rows[2]["capture_time"] == REFERENCE_TIME - timedelta(hours=48)


def test_clean_and_exhausted_scenarios(real_docker: None, settings: Settings, database: Database) -> None:
    assert set(SCENARIOS) == {"standard", "clean", "exhausted"}
    builder = FixtureBuilder(settings, database)
    clean = builder.seed_scenario("clean")
    assert clean.snapshots == 7
    clean_rows = builder.scenario_rows("clean")
    for row in clean_rows:
        manifest = json.loads((settings.state_dir / row["manifest_path"]).read_bytes())
        docs_dir = settings.state_dir / row["documents_dir"]
        for doc in manifest["documents"]:
            candidate = docs_dir / doc["filename"]
            assert candidate.is_file()
            assert candidate.stat().st_size == doc["size"]
            assert sha256_bytes(candidate.read_bytes()) == doc["sha256"]
    exhausted = builder.seed_scenario("exhausted")
    assert exhausted.snapshots == 7
    exhausted_rows = builder.scenario_rows("exhausted")
    assert len(exhausted_rows) == 7
    assert set(SCENARIO_FAULTS["exhausted"].keys()) == set(range(SNAPSHOT_DAYS))
    for row in exhausted_rows:
        assert row["receipt_status"] == "succeeded"
        day = int(row["day_index"])
        assert SCENARIO_FAULTS["exhausted"][day], "every exhausted snapshot must carry a deterministic fault"
        manifest = json.loads((settings.state_dir / row["manifest_path"]).read_bytes())
        assert sha256_bytes((settings.state_dir / row["manifest_path"]).read_bytes()) == row["manifest_digest"]
        known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == manifest["known_invoice_id"])
        candidate = settings.state_dir / row["documents_dir"] / known_doc["filename"]
        faults = SCENARIO_FAULTS["exhausted"][day]
        if ("remove_document", "known") in faults:
            assert not candidate.exists()
        if ("replace_document", "known") in faults:
            assert candidate.read_bytes() != b"" and sha256_bytes(candidate.read_bytes()) != known_doc["sha256"]
    # Clean and exhausted scenarios remain separate inventories.
    assert {r["id"] for r in clean_rows}.isdisjoint({r["id"] for r in exhausted_rows})
