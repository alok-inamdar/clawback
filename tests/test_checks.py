"""Pure checks against trusted manifests and observations."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

from clawback.checks import (
    all_passed,
    check_database,
    check_documents,
    check_download,
    observe_documents,
    primary_error_category,
    verify_dump_file,
)
from clawback.fixtures import build_manifest, replace_pdf_bytes
from clawback.store import sha256_bytes


def _manifest_and_docs() -> tuple[dict, dict[str, bytes]]:
    dump = b"PGDMP" + b"trusted-dump-bytes" * 20
    manifest, docs = build_manifest("clean", 0, dump, "pg_dump (PostgreSQL) 16.14")
    return manifest, docs


def _write_docs(tmp_path: Path, docs: dict[str, bytes]) -> Path:
    directory = tmp_path / "documents"
    directory.mkdir()
    for filename, pdf in docs.items():
        (directory / filename).write_bytes(pdf)
    return directory


def _db_observation(manifest: dict) -> dict:
    return {
        "tables": ["customers", "documents", "invoices"],
        "customer_count": manifest["customer_count"],
        "invoice_count": manifest["invoice_count"],
        "total_cents": manifest["total_cents"],
        "invoices": [{"invoice_id": i["invoice_id"], "total_cents": i["total_cents"]} for i in manifest["invoices"]],
        "foreign_key_violations": 0,
        "documents": [{"invoice_id": d["invoice_id"], "filename": d["filename"]} for d in manifest["documents"]],
    }


def _probe(manifest: dict, docs: dict[str, bytes]) -> dict:
    known = manifest["known_invoice_id"]
    doc = next(d for d in manifest["documents"] if d["invoice_id"] == known)
    body = docs[doc["filename"]]
    return {
        "health_status": 200,
        "list_status": 200,
        "list_invoice_ids": [i["invoice_id"] for i in manifest["invoices"]],
        "download_status": 200,
        "download_invoice_id": known,
        "download_size": len(body),
        "download_sha256": sha256_bytes(body),
        "download_bytes_b64": base64.b64encode(body).decode("ascii"),
    }


def test_rejects_altered_dump(tmp_path: Path) -> None:
    manifest, _ = _manifest_and_docs()
    dump_path = tmp_path / "dump.pgcustom"
    original = b"PGDMP" + b"trusted-dump-bytes" * 20
    dump_path.write_bytes(original)
    good = verify_dump_file(dump_path, manifest["dump_bytes"], manifest["dump_sha256"])
    assert all_passed(good)
    dump_path.write_bytes(original[:-1] + b"X")
    altered = verify_dump_file(dump_path, manifest["dump_bytes"], manifest["dump_sha256"])
    assert not all_passed(altered)
    assert primary_error_category(altered) == "altered_dump"
    assert altered[0]["outcome"] == "fail"


def test_missing_pdf(tmp_path: Path) -> None:
    manifest, docs = _manifest_and_docs()
    known = manifest["known_invoice_id"]
    known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == known)
    docs.pop(known_doc["filename"])
    directory = _write_docs(tmp_path, docs)
    observations = observe_documents(manifest, directory)
    checks = check_documents(manifest, observations)
    assert not all_passed(checks)
    assert primary_error_category(checks) == "missing_document"
    presence = [c for c in checks if c["name"].startswith("document_presence:")]
    assert any(c["outcome"] == "fail" and "missing" in c["observed"] for c in presence)
    digest_checks = [c for c in checks if c["name"].startswith("document_digest:")]
    assert any(c["outcome"] == "skipped" for c in digest_checks)


def test_same_size_wrong_digest(tmp_path: Path) -> None:
    manifest, docs = _manifest_and_docs()
    known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == manifest["known_invoice_id"])
    filename = known_doc["filename"]
    docs[filename] = replace_pdf_bytes(docs[filename])
    directory = _write_docs(tmp_path, docs)
    observations = observe_documents(manifest, directory)
    checks = check_documents(manifest, observations)
    assert primary_error_category(checks) == "document_digest_mismatch"
    size_check = next(c for c in checks if c["name"] == f"document_size:{filename}")
    digest_check = next(c for c in checks if c["name"] == f"document_digest:{filename}")
    assert size_check["outcome"] == "pass"
    assert digest_check["outcome"] == "fail"
    assert "sha256:" in digest_check["expected"] and "sha256:" in digest_check["observed"]


def test_wrong_invoice_total() -> None:
    manifest, _ = _manifest_and_docs()
    observation = _db_observation(manifest)
    assert all_passed(check_database(manifest, observation))
    observation["total_cents"] = int(observation["total_cents"]) - 500
    observation["invoices"][0]["total_cents"] = int(observation["invoices"][0]["total_cents"]) - 500
    checks = check_database(manifest, observation)
    assert primary_error_category(checks) == "wrong_total"
    by_name = {c["name"]: c for c in checks}
    assert by_name["total_cents"]["outcome"] == "fail"
    assert by_name["invoice_totals_digest"]["outcome"] == "fail"
    assert by_name["document_mapping"]["outcome"] == "pass"


def test_orphan_reference() -> None:
    manifest, _ = _manifest_and_docs()
    observation = _db_observation(manifest)
    observation["foreign_key_violations"] = 1
    checks = check_database(manifest, observation)
    assert primary_error_category(checks) == "orphan_reference"
    check = next(c for c in checks if c["name"] == "foreign_keys")
    assert check["outcome"] == "fail"
    assert check["recommended_action"]


def test_download_mismatch() -> None:
    manifest, docs = _manifest_and_docs()
    probe = _probe(manifest, docs)
    good_checks, pdf = check_download(manifest, probe)
    assert all_passed(good_checks)
    assert pdf is not None
    known_doc = next(d for d in manifest["documents"] if d["invoice_id"] == manifest["known_invoice_id"])
    altered = replace_pdf_bytes(docs[known_doc["filename"]])
    probe["download_bytes_b64"] = base64.b64encode(altered).decode("ascii")
    probe["download_size"] = len(altered)
    probe["download_sha256"] = hashlib.sha256(altered).hexdigest()
    checks, returned_pdf = check_download(manifest, probe)
    assert not all_passed(checks)
    assert primary_error_category(checks) == "download_mismatch"
    assert returned_pdf is None


def test_missing_evidence() -> None:
    manifest, docs = _manifest_and_docs()
    assert primary_error_category(check_database(manifest, None)) == "missing_evidence"
    assert not all_passed(check_database(manifest, None))
    partial_probe = _probe(manifest, docs)
    partial_probe.pop("download_bytes_b64")
    checks, pdf = check_download(manifest, partial_probe)
    assert primary_error_category(checks) == "missing_evidence"
    assert pdf is None
    assert primary_error_category(check_documents(manifest, None)) == "missing_evidence"
    assert not all_passed(check_documents({"documents": []}, {}))
    assert not all_passed([])
